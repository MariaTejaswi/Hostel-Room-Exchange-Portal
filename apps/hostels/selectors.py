import logging
from django.db.models import Subquery, OuterRef, Count, Q, F, Value, IntegerField
from django.db.models.functions import Coalesce
from django.core.paginator import Paginator
from apps.accounts.models import User
from .models import (
    Hostel,
    Block,
    Floor,
    Room,
    Bed,
    WardenAssignment,
    StudentOccupancy,
    OperationalStatus,
)

logger = logging.getLogger(__name__)


def get_warden_assigned_hostel_ids(user: User) -> list[int]:
    """Return list of hostel IDs assigned to the warden with per-request caching."""
    if not user or not user.is_authenticated:
        return []
    if hasattr(user, "_cached_assigned_hostel_ids"):
        return user._cached_assigned_hostel_ids
    assigned_ids = list(
        WardenAssignment.objects.filter(warden=user).values_list("hostel_id", flat=True)
    )
    user._cached_assigned_hostel_ids = assigned_ids
    return assigned_ids


def get_warden_assigned_hostels(user: User):
    """Return QuerySet of hostels assigned to the warden."""
    if not user or not user.is_authenticated:
        return Hostel.objects.none()
    return Hostel.objects.filter(
        assigned_wardens__warden=user,
        institution=user.institution,
    ).distinct()


def get_hostel_queryset_with_stats(institution=None, user=None):
    """
    Fetch hostels with real aggregate database statistics using correlated subqueries
    to prevent Cartesian join inflation:
    - total_rooms: active rooms in active floors and blocks
    - total_beds: total active bed capacity in active rooms/floors/blocks
    - total_inventory_beds: all physical bed records (including historical/deactivated)
    - occupied_beds: active beds currently holding an active student occupancy
    - maintenance_beds: active beds currently in MAINTENANCE status
    - available_beds / available_operational_beds: allocatable in-service beds with no active occupancy
    """
    qs = Hostel.objects.all().select_related("institution")

    if institution:
        qs = qs.filter(institution=institution)

    # Scoping for wardens: strictly assigned hostels
    if user and user.is_warden_role:
        assigned_hostel_ids = get_warden_assigned_hostel_ids(user)
        qs = qs.filter(id__in=assigned_hostel_ids)

    active_occupant_bed_ids = StudentOccupancy.objects.filter(
        status=StudentOccupancy.OccupancyStatus.ACTIVE
    ).values("bed_id")

    # Correlated subqueries against OuterRef("pk") of Hostel
    sub_total_floors = Subquery(
        Floor.objects.filter(
            is_active=True,
            block__is_active=True,
            block__hostel=OuterRef("pk"),
        )
        .values("block__hostel")
        .annotate(c=Count("id"))
        .values("c"),
        output_field=IntegerField(),
    )

    sub_total_rooms = Subquery(
        Room.objects.filter(
            is_active=True,
            floor__is_active=True,
            floor__block__is_active=True,
            floor__block__hostel=OuterRef("pk"),
        )
        .values("floor__block__hostel")
        .annotate(c=Count("id"))
        .values("c"),
        output_field=IntegerField(),
    )

    sub_active_capacity = Subquery(
        Bed.objects.filter(
            is_active=True,
            room__is_active=True,
            room__floor__is_active=True,
            room__floor__block__is_active=True,
            room__floor__block__hostel=OuterRef("pk"),
        )
        .values("room__floor__block__hostel")
        .annotate(c=Count("id"))
        .values("c"),
        output_field=IntegerField(),
    )

    sub_total_inventory = Subquery(
        Bed.objects.filter(
            room__floor__block__hostel=OuterRef("pk"),
        )
        .values("room__floor__block__hostel")
        .annotate(c=Count("id"))
        .values("c"),
        output_field=IntegerField(),
    )

    sub_occupied_beds = Subquery(
        Bed.objects.filter(
            is_active=True,
            room__is_active=True,
            room__floor__is_active=True,
            room__floor__block__is_active=True,
            room__floor__block__hostel=OuterRef("pk"),
            id__in=active_occupant_bed_ids,
        )
        .values("room__floor__block__hostel")
        .annotate(c=Count("id"))
        .values("c"),
        output_field=IntegerField(),
    )

    sub_maintenance_beds = Subquery(
        Bed.objects.filter(
            is_active=True,
            room__is_active=True,
            room__floor__is_active=True,
            room__floor__block__is_active=True,
            room__floor__block__hostel=OuterRef("pk"),
            operational_status=OperationalStatus.MAINTENANCE,
        )
        .values("room__floor__block__hostel")
        .annotate(c=Count("id"))
        .values("c"),
        output_field=IntegerField(),
    )

    sub_available_beds = Subquery(
        Bed.objects.filter(
            is_active=True,
            operational_status=OperationalStatus.IN_SERVICE,
            room__is_active=True,
            room__operational_status=OperationalStatus.IN_SERVICE,
            room__floor__is_active=True,
            room__floor__block__is_active=True,
            room__floor__block__hostel=OuterRef("pk"),
            room__floor__block__hostel__status=Hostel.Status.ACTIVE,
        )
        .exclude(id__in=active_occupant_bed_ids)
        .values("room__floor__block__hostel")
        .annotate(c=Count("id"))
        .values("c"),
        output_field=IntegerField(),
    )

    qs = qs.annotate(
        total_floors=Coalesce(sub_total_floors, Value(0)),
        total_rooms=Coalesce(sub_total_rooms, Value(0)),
        total_beds=Coalesce(sub_active_capacity, Value(0)),
        total_inventory_beds=Coalesce(sub_total_inventory, Value(0)),
        occupied_beds=Coalesce(sub_occupied_beds, Value(0)),
        maintenance_beds=Coalesce(sub_maintenance_beds, Value(0)),
        available_beds=Coalesce(sub_available_beds, Value(0)),
        available_operational_beds=Coalesce(sub_available_beds, Value(0)),
    )
    return qs


def get_room_inventory_queryset(
    institution=None,
    hostel_id=None,
    block_id=None,
    floor_id=None,
    room_type=None,
    operational_status=None,
    search_query=None,
    availability=None,
    user=None,
):
    """
    Filterable, searchable room inventory queryset with bed and occupancy annotations.
    Uses correlated subqueries on room primary keys to prevent join inflation.
    """
    qs = (
        Room.objects.filter(is_active=True)
        .select_related("floor__block__hostel__institution")
        .prefetch_related("beds", "beds__occupancies", "beds__occupancies__student")
    )

    if institution:
        qs = qs.filter(floor__block__hostel__institution=institution)

    if user and user.is_warden_role:
        assigned_hostels = get_warden_assigned_hostel_ids(user)
        qs = qs.filter(floor__block__hostel_id__in=assigned_hostels)

    if hostel_id:
        qs = qs.filter(floor__block__hostel_id=hostel_id)
    if block_id:
        qs = qs.filter(floor__block_id=block_id)
    if floor_id:
        qs = qs.filter(floor_id=floor_id)
    if room_type:
        qs = qs.filter(room_type=room_type)
    if operational_status:
        qs = qs.filter(operational_status=operational_status)
    if search_query:
        qs = qs.filter(
            Q(room_number__icontains=search_query)
            | Q(floor__block__name__icontains=search_query)
            | Q(floor__block__hostel__name__icontains=search_query)
        )

    active_occupant_bed_ids = StudentOccupancy.objects.filter(
        status=StudentOccupancy.OccupancyStatus.ACTIVE
    ).values("bed_id")

    sub_room_beds = Subquery(
        Bed.objects.filter(is_active=True, room=OuterRef("pk"))
        .values("room")
        .annotate(c=Count("id"))
        .values("c"),
        output_field=IntegerField(),
    )
    sub_room_occupied = Subquery(
        Bed.objects.filter(is_active=True, room=OuterRef("pk"), id__in=active_occupant_bed_ids)
        .values("room")
        .annotate(c=Count("id"))
        .values("c"),
        output_field=IntegerField(),
    )

    qs = qs.annotate(
        total_beds_count=Coalesce(sub_room_beds, Value(0)),
        occupied_beds_count=Coalesce(sub_room_occupied, Value(0)),
    )

    if availability == "vacant":
        qs = qs.filter(occupied_beds_count__lt=F("total_beds_count"))
    elif availability == "full":
        qs = qs.filter(occupied_beds_count__gte=F("total_beds_count"), total_beds_count__gt=0)

    return qs


def get_student_active_occupancy(student: User):
    """Return the currently active occupancy record for a student, if any."""
    return (
        StudentOccupancy.objects.filter(
            student=student,
            status=StudentOccupancy.OccupancyStatus.ACTIVE,
        )
        .select_related(
            "bed__room__floor__block__hostel__institution",
            "bed__room",
            "institution",
        )
        .first()
    )


def get_student_verified_eligibility(user: User | None) -> str | None:
    """
    Return the authoritative verified residential eligibility for a student.
    Returns 'male', 'female', or None if unverified.
    Strictly enforces that eligibility is NOT inferred from current occupancy,
    student names, or arbitrary guesses.
    """
    if not user or not user.is_authenticated:
        return None
    eligibility = getattr(user, "residential_eligibility", None)
    if eligibility in [Hostel.ResidentCategory.MALE, Hostel.ResidentCategory.FEMALE]:
        return eligibility
    return None


def get_eligible_unallocated_students(institution, required_category: str | None = None):
    """
    Return active students within the institution who currently do NOT have an active bed assignment,
    optionally filtered by their verified residential eligibility.
    """
    active_occupant_ids = StudentOccupancy.objects.filter(
        institution=institution,
        status=StudentOccupancy.OccupancyStatus.ACTIVE,
    ).values_list("student_id", flat=True)

    qs = (
        User.objects.filter(
            institution=institution,
            is_active=True,
            groups__name="Student",
        )
        .exclude(id__in=active_occupant_ids)
        .exclude(residential_eligibility=User.ResidentialEligibility.UNVERIFIED)
        .order_by("full_name")
    )
    if required_category:
        qs = qs.filter(residential_eligibility=required_category)
    return qs


def get_vacant_beds(institution, hostel_id=None, user=None):
    """Return in-service beds that have no active occupant in active hierarchy."""
    occupied_bed_ids = StudentOccupancy.objects.filter(
        institution=institution,
        status=StudentOccupancy.OccupancyStatus.ACTIVE,
    ).values_list("bed_id", flat=True)

    qs = (
        Bed.objects.filter(
            is_active=True,
            operational_status=OperationalStatus.IN_SERVICE,
            room__is_active=True,
            room__operational_status=OperationalStatus.IN_SERVICE,
            room__floor__is_active=True,
            room__floor__block__is_active=True,
            room__floor__block__hostel__status=Hostel.Status.ACTIVE,
            room__floor__block__hostel__institution=institution,
        )
        .exclude(id__in=occupied_bed_ids)
        .select_related("room__floor__block__hostel")
        .order_by("room__floor__block__hostel__name", "room__room_number", "bed_label")
    )

    if user and user.is_warden_role:
        assigned_hostels = get_warden_assigned_hostel_ids(user)
        qs = qs.filter(room__floor__block__hostel_id__in=assigned_hostels)

    if hostel_id:
        qs = qs.filter(room__floor__block__hostel_id=hostel_id)
    return qs


# Custom Hostel Builder Selectors
def get_hostel_builder_initial_data(hostel: Hostel | None = None) -> dict:
    """
    Serialize hostel hierarchy for the interactive Custom Hostel Builder.
    If hostel is None, returns an empty template with a default block.
    """
    if hostel is None:
        return {
            "id": None,
            "name": "",
            "code": "",
            "resident_category": Hostel.ResidentCategory.MALE,
            "address": "",
            "description": "",
            "status": Hostel.Status.ACTIVE,
            "initial_updated_at": "",
            "change_reason": "",
            "blocks": [
                {
                    "id": None,
                    "name": "Main Block",
                    "code": "BLK-M",
                    "description": "Primary Residential Wing",
                    "is_active": True,
                    "floors": [
                        {
                            "id": None,
                            "floor_number": 1,
                            "floor_label": "1st Floor",
                            "is_active": True,
                            "rooms": [],
                        }
                    ],
                }
            ],
        }

    # Fetch existing hostel with full active hierarchy
    blocks_data = []
    blocks = (
        Block.objects.filter(hostel=hostel, is_active=True)
        .prefetch_related(
            "floors",
            "floors__rooms",
            "floors__rooms__beds",
            "floors__rooms__beds__occupancies",
            "floors__rooms__beds__occupancies__student",
        )
        .order_by("name")
    )

    for block in blocks:
        floors_data = []
        for floor in block.floors.filter(is_active=True).order_by("floor_number"):
            rooms_data = []
            for room in floor.rooms.filter(is_active=True).order_by("room_number"):
                beds_data = []
                for bed in room.beds.filter(is_active=True).order_by("bed_label"):
                    active_occ = bed.occupancies.filter(status=StudentOccupancy.OccupancyStatus.ACTIVE).first()
                    beds_data.append({
                        "id": bed.id,
                        "bed_label": bed.bed_label,
                        "operational_status": bed.operational_status,
                        "is_active": bed.is_active,
                        "is_occupied": active_occ is not None,
                        "occupant_name": active_occ.student.full_name if active_occ else None,
                        "occupant_reg_no": active_occ.student.registration_number if active_occ else None,
                    })

                rooms_data.append({
                    "id": room.id,
                    "room_number": room.room_number,
                    "room_type": room.room_type,
                    "occupancy_category": room.occupancy_category,
                    "operational_status": room.operational_status,
                    "is_active": room.is_active,
                    "beds": beds_data,
                })

            floors_data.append({
                "id": floor.id,
                "floor_number": floor.floor_number,
                "floor_label": floor.floor_label,
                "is_active": floor.is_active,
                "rooms": rooms_data,
            })

        blocks_data.append({
            "id": block.id,
            "name": block.name,
            "code": block.code,
            "description": block.description,
            "is_active": block.is_active,
            "floors": floors_data,
        })

    return {
        "id": hostel.id,
        "name": hostel.name,
        "code": hostel.code,
        "resident_category": hostel.resident_category,
        "address": hostel.address,
        "description": hostel.description,
        "status": hostel.status,
        "initial_updated_at": hostel.updated_at.isoformat() if hostel.updated_at else "",
        "change_reason": "",
        "blocks": blocks_data,
    }


def calculate_configuration_metrics(config_data: dict) -> dict:
    """
    Calculate live metrics and review breakdown from a submitted or drafted builder payload.
    Ensures preview counts match persisted results exactly.
    """
    blocks = config_data.get("blocks", [])
    total_blocks = len([b for b in blocks if b.get("is_active", True)])
    total_floors = 0
    total_rooms = 0
    total_beds = 0
    available_beds = 0
    maintenance_beds = 0
    floor_breakdown = []

    for block in blocks:
        if not block.get("is_active", True):
            continue
        for floor in block.get("floors", []):
            if not floor.get("is_active", True):
                continue
            total_floors += 1
            floor_rooms = [r for r in floor.get("rooms", []) if r.get("is_active", True)]
            floor_room_count = len(floor_rooms)
            floor_bed_count = 0
            for r in floor_rooms:
                for bd in r.get("beds", []):
                    if not bd.get("is_active", True):
                        continue
                    floor_bed_count += 1
                    status = bd.get("operational_status", OperationalStatus.IN_SERVICE)
                    if status == OperationalStatus.MAINTENANCE:
                        maintenance_beds += 1
                    elif status == OperationalStatus.IN_SERVICE:
                        available_beds += 1

            total_rooms += floor_room_count
            total_beds += floor_bed_count

            floor_breakdown.append({
                "block_name": block.get("name", "Block"),
                "floor_label": floor.get("floor_label", f"Floor {floor.get('floor_number')}"),
                "rooms_count": floor_room_count,
                "beds_count": floor_bed_count,
                "room_numbers": [r.get("room_number") for r in floor_rooms],
            })

    return {
        "total_blocks": total_blocks,
        "total_floors": total_floors,
        "total_rooms": total_rooms,
        "total_beds": total_beds,
        "total_capacity": total_beds,
        "available_beds": available_beds,
        "maintenance_beds": maintenance_beds,
        "floor_breakdown": floor_breakdown,
    }


# Role-Specific Dashboard Context Selectors
def get_student_dashboard_context(user: User) -> dict:
    occupancy = get_student_active_occupancy(user)
    room_beds = []
    if occupancy:
        room_beds = list(
            Bed.objects.filter(room_id=occupancy.bed.room_id, is_active=True)
            .order_by("bed_label", "id")
        )
        occupied_bed_ids = set(
            StudentOccupancy.objects.filter(
                bed_id__in=[bed.id for bed in room_beds],
                status=StudentOccupancy.OccupancyStatus.ACTIVE,
            ).values_list("bed_id", flat=True)
        )
        for bed in room_beds:
            bed.is_current_student_bed = bed.id == occupancy.bed_id
            bed.has_active_occupancy = bed.id in occupied_bed_ids
    history = (
        StudentOccupancy.objects.filter(student=user)
        .exclude(status=StudentOccupancy.OccupancyStatus.ACTIVE)
        .select_related("bed__room__floor__block__hostel")
        .order_by("-start_date")[:5]
    )
    return {
        "current_occupancy": occupancy,
        "dashboard_room_beds": room_beds,
        "occupancy_history": history,
        "student": user,
    }


def get_hostels_with_dashboard_stats(
    institution=None,
    user=None,
    *,
    status_filter=None,
    category_filter=None,
    search_query=None,
    include_floors: bool = False,
) -> list[Hostel]:
    """
    Fetch hostels with active rooms, bed capacity, occupied, maintenance, and
    available counts using 3 flat GROUP BY queries instead of 7 correlated subqueries.
    """
    qs = Hostel.objects.all().select_related("institution")

    if institution:
        qs = qs.filter(institution=institution)

    if user and user.is_warden_role:
        assigned_hostel_ids = get_warden_assigned_hostel_ids(user)
        qs = qs.filter(id__in=assigned_hostel_ids)

    if category_filter in [Hostel.ResidentCategory.MALE, Hostel.ResidentCategory.FEMALE]:
        qs = qs.filter(resident_category=category_filter)
    if status_filter:
        qs = qs.filter(status=status_filter)
    if search_query:
        qs = qs.filter(
            Q(name__icontains=search_query) | Q(code__icontains=search_query)
        )

    hostels = list(qs)
    if not hostels:
        return hostels

    hostel_ids = [h.id for h in hostels]

    floor_counts = (
        dict(
            Floor.objects.filter(
                is_active=True,
                block__is_active=True,
                block__hostel_id__in=hostel_ids,
            )
            .values("block__hostel_id")
            .annotate(c=Count("id"))
            .values_list("block__hostel_id", "c")
        )
        if include_floors
        else {}
    )

    room_counts = dict(
        Room.objects.filter(
            is_active=True,
            floor__is_active=True,
            floor__block__is_active=True,
            floor__block__hostel_id__in=hostel_ids,
        )
        .values("floor__block__hostel_id")
        .annotate(c=Count("id"))
        .values_list("floor__block__hostel_id", "c")
    )

    bed_rows = (
        Bed.objects.filter(
            is_active=True,
            room__is_active=True,
            room__floor__is_active=True,
            room__floor__block__is_active=True,
            room__floor__block__hostel_id__in=hostel_ids,
        )
        .values("room__floor__block__hostel_id")
        .annotate(
            total_beds=Count("id"),
            maintenance_beds=Count("id", filter=Q(operational_status=OperationalStatus.MAINTENANCE)),
            in_service_beds=Count(
                "id",
                filter=Q(
                    operational_status=OperationalStatus.IN_SERVICE,
                    room__operational_status=OperationalStatus.IN_SERVICE,
                    room__floor__block__hostel__status=Hostel.Status.ACTIVE,
                ),
            ),
        )
    )
    bed_stats_by_hostel = {row["room__floor__block__hostel_id"]: row for row in bed_rows}

    occ_rows = (
        StudentOccupancy.objects.filter(
            status=StudentOccupancy.OccupancyStatus.ACTIVE,
            bed__is_active=True,
            bed__room__is_active=True,
            bed__room__floor__is_active=True,
            bed__room__floor__block__is_active=True,
            bed__room__floor__block__hostel_id__in=hostel_ids,
        )
        .values("bed__room__floor__block__hostel_id")
        .annotate(
            occupied_beds=Count("id"),
            occupied_in_service=Count(
                "id",
                filter=Q(
                    bed__operational_status=OperationalStatus.IN_SERVICE,
                    bed__room__operational_status=OperationalStatus.IN_SERVICE,
                    bed__room__floor__block__hostel__status=Hostel.Status.ACTIVE,
                ),
            ),
        )
    )
    occ_stats_by_hostel = {row["bed__room__floor__block__hostel_id"]: row for row in occ_rows}

    for h in hostels:
        b_stat = bed_stats_by_hostel.get(h.id) or {}
        o_stat = occ_stats_by_hostel.get(h.id) or {}
        h.total_floors = floor_counts.get(h.id, 0)
        h.total_rooms = room_counts.get(h.id, 0)
        h.total_beds = b_stat.get("total_beds", 0)
        h.maintenance_beds = b_stat.get("maintenance_beds", 0)
        h.occupied_beds = o_stat.get("occupied_beds", 0)
        in_service = b_stat.get("in_service_beds", 0)
        occ_in_service = o_stat.get("occupied_in_service", 0)
        h.available_beds = max(0, in_service - occ_in_service)
        h.available_operational_beds = h.available_beds
        h.occupancy_rate = round((h.occupied_beds / h.total_beds * 100), 1) if h.total_beds > 0 else 0

    return hostels


def get_warden_dashboard_context(user: User) -> dict:
    from django.db.models import Prefetch
    from django.urls import reverse
    from apps.core.models import AuditLog
    from apps.exchange.models import ExchangeProposal, ExchangeRequest, ProposalParticipant
    from apps.exchange.selectors import (
        _get_approvals_base_queryset,
        _get_vacant_transfers_base_queryset,
        get_pending_approvals_count,
    )

    hostels = get_hostels_with_dashboard_stats(institution=user.institution, user=user)

    total_rooms = sum(h.total_rooms for h in hostels)
    total_beds = sum(h.total_beds for h in hostels)
    occupied_beds = sum(h.occupied_beds for h in hostels)
    available_beds = sum(h.available_beds for h in hostels)
    maintenance_beds = sum(h.maintenance_beds for h in hostels)
    occupancy_pct = round((occupied_beds / total_beds * 100), 1) if total_beds > 0 else 0
    vacant_pct = round((available_beds / total_beds * 100), 1) if total_beds > 0 else 0
    occupied_bar_pct = (
        max(8, min(100, round((occupied_beds / total_beds) * 100)))
        if total_beds > 0 and occupied_beds > 0
        else 0
    )
    vacant_bar_pct = (
        max(8, min(100, round((available_beds / total_beds) * 100)))
        if total_beds > 0 and available_beds > 0
        else 0
    )

    assigned_hostel_ids = [h.id for h in hostels]
    recent_occupancies = (
        list(
            StudentOccupancy.objects.filter(
                bed__room__floor__block__hostel_id__in=assigned_hostel_ids,
                status=StudentOccupancy.OccupancyStatus.ACTIVE,
            )
            .select_related("student", "bed__room__floor__block__hostel", "bed__room")
            .order_by("-created_at")[:10]
        )
        if assigned_hostel_ids
        else []
    )

    # Scoped reviews awaiting warden approval (same-hostel only)
    pending_proposals_qs = _get_approvals_base_queryset(user).filter(
        status=ExchangeProposal.Status.PENDING_APPROVAL
    )
    pending_transfers_qs = _get_vacant_transfers_base_queryset(user).filter(
        status=ExchangeRequest.Status.PENDING_APPROVAL
    )
    pending_reviews_count = get_pending_approvals_count(user) + pending_transfers_qs.values("id").count()

    ordered_participants_prefetch = Prefetch(
        "participants",
        queryset=ProposalParticipant.objects.select_related("student").order_by("sequence_order"),
    )
    recent_proposals = list(
        pending_proposals_qs.prefetch_related(ordered_participants_prefetch).order_by("-created_at")[:5]
    )
    recent_transfers = list(
        pending_transfers_qs.select_related("student").order_by("-submitted_at", "-created_at")[:5]
    )

    review_items = []
    for prop in recent_proposals:
        participants = list(prop.participants.all())
        student_name = participants[0].student.full_name if participants else "Student"
        student_reg = participants[0].student.registration_number if participants else ""
        student_initials = student_name[:2].upper()
        req_type = "Direct Swap (2-Way)" if prop.cycle_length == 2 else f"{prop.cycle_length}-Party Cycle"
        review_items.append({
            "id": prop.id,
            "is_vacant_transfer": False,
            "student_name": student_name,
            "student_reg": student_reg,
            "student_initials": student_initials,
            "request_type": req_type,
            "status": "Pending Review",
            "url": reverse("exchange:approval_detail", kwargs={"pk": prop.id}),
            "created_at": prop.created_at,
        })

    for trans in recent_transfers:
        s_name = trans.student.full_name if trans.student else "Student"
        s_reg = trans.student.registration_number if trans.student else ""
        review_items.append({
            "id": trans.id,
            "is_vacant_transfer": True,
            "student_name": s_name,
            "student_reg": s_reg,
            "student_initials": s_name[:2].upper(),
            "request_type": "Vacant-bed Transfer",
            "status": "Pending Review",
            "url": reverse("exchange:transfer_approval_detail", kwargs={"pk": trans.id}),
            "created_at": trans.submitted_at or trans.created_at,
        })

    review_items.sort(key=lambda x: x["created_at"], reverse=True)
    recent_reviews = review_items[:5]

    recent_activities = []
    if assigned_hostel_ids:
        audit_rows = list(
            AuditLog.objects.filter(
                institution_id=user.institution_id,
                acting_user=user,
                target_type__in=[
                    "ExchangeProposal",
                    "ExchangeRequest",
                    "StudentOccupancy",
                    "Bed",
                    "TransferRecord",
                ],
            )
            .only("action", "change_summary", "timestamp", "target_type")
            .order_by("-timestamp")[:4]
        )
        for log in audit_rows:
            action_upper = (log.action or "").upper()
            if "APPROVED" in action_upper or "EXECUTED" in action_upper or "ASSIGNED" in action_upper:
                tone = "success"
            elif "REJECTED" in action_upper or "RELEASED" in action_upper:
                tone = "warning"
            else:
                tone = "brand"
            recent_activities.append({
                "title": log.change_summary or log.action.replace("_", " ").title(),
                "subtitle": log.action.replace("_", " ").title(),
                "timestamp": log.timestamp,
                "tone": tone,
            })

    return {
        "hostels": hostels,
        "primary_hostel": hostels[0] if hostels else None,
        "has_multiple_hostels": len(hostels) > 1,
        "total_rooms": total_rooms,
        "total_beds": total_beds,
        "occupied_beds": occupied_beds,
        "available_beds": available_beds,
        "vacant_beds": available_beds,
        "available_operational_beds": available_beds,
        "maintenance_beds": maintenance_beds,
        "occupancy_pct": occupancy_pct,
        "vacant_pct": vacant_pct,
        "occupied_bar_pct": occupied_bar_pct,
        "vacant_bar_pct": vacant_bar_pct,
        "pending_reviews_count": pending_reviews_count,
        "recent_reviews": recent_reviews,
        "recent_activities": recent_activities,
        "recent_occupancies": recent_occupancies,
        "recent_allocations": recent_occupancies[:5],
    }


def get_chief_warden_dashboard_context(user: User) -> dict:
    from django.urls import reverse
    from apps.exchange.selectors import _get_approvals_base_queryset, get_pending_approvals_count
    from apps.exchange.models import ExchangeProposal

    hostels = get_hostels_with_dashboard_stats(institution=user.institution)

    total_hostels = len(hostels)
    total_rooms = sum(h.total_rooms for h in hostels)
    total_beds = sum(h.total_beds for h in hostels)
    occupied_beds = sum(h.occupied_beds for h in hostels)
    available_beds = sum(h.available_beds for h in hostels)
    maintenance_beds = sum(h.maintenance_beds for h in hostels)
    occupancy_pct = round((occupied_beds / total_beds * 100), 1) if total_beds > 0 else 0

    # Cross-hostel proposals awaiting chief warden approval
    cross_proposals_qs = _get_approvals_base_queryset(user).filter(
        status=ExchangeProposal.Status.PENDING_APPROVAL
    )
    cross_hostel_requests_count = get_pending_approvals_count(user)

    cross_hostel_reviews = []
    recent_cross_proposals = list(
        cross_proposals_qs.prefetch_related(
            "participants__student",
            "participants__current_occupancy__bed__room__floor__block__hostel",
            "participants__proposed_bed__room__floor__block__hostel",
        )
        .order_by("-created_at")[:5]
    )
    for prop in recent_cross_proposals:
        participants = list(prop.participants.all())
        if participants:
            p1 = participants[0]
            student_name = p1.student.full_name
            src_h = (
                f"{p1.current_occupancy.bed.room.floor.block.hostel.name} ({p1.current_occupancy.bed.room.room_number}-{p1.current_occupancy.bed.bed_label})"
                if p1.current_occupancy and getattr(p1.current_occupancy, "bed", None)
                else "Source Hostel"
            )
            dst_h = (
                f"{p1.proposed_bed.room.floor.block.hostel.name} ({p1.proposed_bed.room.room_number}-{p1.proposed_bed.bed_label})"
                if p1.proposed_bed
                else "Destination Hostel"
            )
        else:
            student_name = "Student"
            src_h = "Hostel A"
            dst_h = "Hostel B"

        cross_hostel_reviews.append({
            "id": prop.id,
            "student_name": student_name,
            "request_type": "Room swap" if prop.cycle_length == 2 else f"{prop.cycle_length}-Party Cycle",
            "source_hostel": src_h,
            "destination_hostel": dst_h,
            "url": reverse("exchange:approval_detail", kwargs={"pk": prop.id}),
        })

    # Sort top 5 hostels by occupancy rate for the visual progress chart
    top_hostels = sorted(hostels, key=lambda h: h.occupancy_rate, reverse=True)[:5]

    return {
        "hostels": hostels,
        "top_hostels": top_hostels,
        "total_hostels": total_hostels,
        "total_rooms": total_rooms,
        "total_beds": total_beds,
        "occupied_beds": occupied_beds,
        "available_beds": available_beds,
        "available_operational_beds": available_beds,
        "maintenance_beds": maintenance_beds,
        "occupancy_pct": occupancy_pct,
        "cross_hostel_requests_count": cross_hostel_requests_count,
        "cross_hostel_reviews": cross_hostel_reviews,
        "escalations_count": 0,
    }


def _format_admin_policy_summary(institution) -> dict:
    """Fetch live configured policy summary labels for Hostel Administrator dashboard."""
    if not institution:
        return {
            "request_validity_days": None,
            "cooling_off_days": None,
            "max_cycle_length": None,
            "proposal_acceptance_window_hours": None,
            "request_validity_label": "Not configured",
            "cooling_off_label": "Not configured",
            "max_cycle_length_label": "Not configured",
            "proposal_window_label": "Not configured",
        }
    from apps.exchange.eligibility import get_configured_policy_values
    from apps.exchange.models import PolicyRule

    vals = get_configured_policy_values(
        institution,
        keys=(
            PolicyRule.Key.REQUEST_VALIDITY_DAYS,
            PolicyRule.Key.COOLING_OFF_DAYS,
            PolicyRule.Key.MAX_CYCLE_LENGTH,
            PolicyRule.Key.PROPOSAL_ACCEPTANCE_WINDOW_HOURS,
        ),
    )

    def _fmt_unit(raw_val, singular: str, plural: str) -> str:
        if raw_val is None or raw_val == "":
            return "Not configured"
        try:
            num = int(raw_val)
            return f"{num} {singular if num == 1 else plural}"
        except (TypeError, ValueError):
            return str(raw_val)

    req_days = vals.get(PolicyRule.Key.REQUEST_VALIDITY_DAYS)
    cool_days = vals.get(PolicyRule.Key.COOLING_OFF_DAYS)
    max_cycle = vals.get(PolicyRule.Key.MAX_CYCLE_LENGTH)
    prop_hours = vals.get(PolicyRule.Key.PROPOSAL_ACCEPTANCE_WINDOW_HOURS)

    return {
        "request_validity_days": req_days,
        "cooling_off_days": cool_days,
        "max_cycle_length": max_cycle,
        "proposal_acceptance_window_hours": prop_hours,
        "request_validity_label": _fmt_unit(req_days, "day", "days"),
        "cooling_off_label": _fmt_unit(cool_days, "day", "days"),
        "max_cycle_length_label": _fmt_unit(max_cycle, "student", "students"),
        "proposal_window_label": _fmt_unit(prop_hours, "hour", "hours"),
    }


def get_admin_dashboard_context(user: User) -> dict:
    institution = user.institution
    hostels = get_hostels_with_dashboard_stats(institution=institution)

    total_hostels = len(hostels)
    total_blocks = Block.objects.filter(hostel__institution=institution, is_active=True).count() if institution else Block.objects.filter(is_active=True).count()
    total_rooms = sum(h.total_rooms for h in hostels)
    total_beds = sum(h.total_beds for h in hostels)
    occupied_beds = sum(h.occupied_beds for h in hostels)
    available_beds = sum(h.available_beds for h in hostels)
    maintenance_beds = sum(h.maintenance_beds for h in hostels)
    occupancy_pct = round((occupied_beds / total_beds * 100), 1) if total_beds > 0 else 0

    boys_hostels = [h for h in hostels if h.resident_category == "male"]
    girls_hostels = [h for h in hostels if h.resident_category == "female"]
    boys_hostels_count = len(boys_hostels)
    girls_hostels_count = len(girls_hostels)

    primary_male_hostel = boys_hostels[0] if boys_hostels else (hostels[0] if hostels else None)
    primary_female_hostel = girls_hostels[0] if girls_hostels else None

    recent_occupancies_qs = (
        StudentOccupancy.objects.all()
        .select_related("student", "bed__room__floor__block__hostel")
    )
    if institution:
        recent_occupancies_qs = recent_occupancies_qs.filter(institution=institution)
    recent_occupancies = recent_occupancies_qs.order_by("-created_at")[:8]
    policy_summary = _format_admin_policy_summary(institution)

    return {
        "hostels": hostels,
        "total_hostels": total_hostels,
        "total_blocks": total_blocks,
        "total_rooms": total_rooms,
        "total_beds": total_beds,
        "occupied_beds": occupied_beds,
        "available_beds": available_beds,
        "available_operational_beds": available_beds,
        "maintenance_beds": maintenance_beds,
        "occupancy_pct": occupancy_pct,
        "boys_hostels_count": boys_hostels_count,
        "girls_hostels_count": girls_hostels_count,
        "primary_male_hostel": primary_male_hostel,
        "primary_female_hostel": primary_female_hostel,
        "recent_occupancies": recent_occupancies,
        **policy_summary,
    }


def get_dean_dashboard_context(user: User) -> dict:
    """Read-only executive analytics for Dean."""
    institution = user.institution
    hostels = get_hostels_with_dashboard_stats(institution=institution)

    total_hostels = len(hostels)
    total_rooms = sum(h.total_rooms for h in hostels)
    total_beds = sum(h.total_beds for h in hostels)
    occupied_beds = sum(h.occupied_beds for h in hostels)
    available_beds = sum(h.available_beds for h in hostels)
    maintenance_beds = sum(h.maintenance_beds for h in hostels)
    occupancy_pct = round((occupied_beds / total_beds * 100), 1) if total_beds > 0 else 0

    return {
        "hostels": hostels,
        "total_hostels": total_hostels,
        "total_rooms": total_rooms,
        "total_beds": total_beds,
        "occupied_beds": occupied_beds,
        "available_beds": available_beds,
        "available_operational_beds": available_beds,
        "maintenance_beds": maintenance_beds,
        "occupancy_pct": occupancy_pct,
    }


def _aggregate_capacity_totals(*, institution=None, assigned_hostel_ids=None) -> dict:
    """Compute scalar room, bed, occupied, and available counts without per-hostel lists."""
    hostel_filter = Q()
    if institution:
        hostel_filter &= Q(institution=institution)
    if assigned_hostel_ids is not None:
        if not assigned_hostel_ids:
            return {
                "total_hostels": 0,
                "total_rooms": 0,
                "total_beds": 0,
                "occupied_beds": 0,
                "available_beds": 0,
                "occupancy_pct": 0,
            }
        hostel_filter &= Q(id__in=assigned_hostel_ids)

    total_hostels = Hostel.objects.filter(hostel_filter).count()
    if total_hostels == 0:
        return {
            "total_hostels": 0,
            "total_rooms": 0,
            "total_beds": 0,
            "occupied_beds": 0,
            "available_beds": 0,
            "occupancy_pct": 0,
        }

    room_hostel_filter = Q(
        is_active=True,
        floor__is_active=True,
        floor__block__is_active=True,
    )
    bed_hostel_filter = Q(
        is_active=True,
        room__is_active=True,
        room__floor__is_active=True,
        room__floor__block__is_active=True,
    )
    occ_hostel_filter = Q(
        status=StudentOccupancy.OccupancyStatus.ACTIVE,
        bed__is_active=True,
        bed__room__is_active=True,
        bed__room__floor__is_active=True,
        bed__room__floor__block__is_active=True,
    )
    if institution:
        room_hostel_filter &= Q(floor__block__hostel__institution=institution)
        bed_hostel_filter &= Q(room__floor__block__hostel__institution=institution)
        occ_hostel_filter &= Q(bed__room__floor__block__hostel__institution=institution)
    if assigned_hostel_ids is not None:
        room_hostel_filter &= Q(floor__block__hostel_id__in=assigned_hostel_ids)
        bed_hostel_filter &= Q(room__floor__block__hostel_id__in=assigned_hostel_ids)
        occ_hostel_filter &= Q(bed__room__floor__block__hostel_id__in=assigned_hostel_ids)

    total_rooms = Room.objects.filter(room_hostel_filter).count()
    bed_agg = Bed.objects.filter(bed_hostel_filter).aggregate(
        total_beds=Count("id"),
        in_service_beds=Count(
            "id",
            filter=Q(
                operational_status=OperationalStatus.IN_SERVICE,
                room__operational_status=OperationalStatus.IN_SERVICE,
                room__floor__block__hostel__status=Hostel.Status.ACTIVE,
            ),
        ),
    )
    occ_agg = StudentOccupancy.objects.filter(occ_hostel_filter).aggregate(
        occupied_beds=Count("id"),
        occupied_in_service=Count(
            "id",
            filter=Q(
                bed__operational_status=OperationalStatus.IN_SERVICE,
                bed__room__operational_status=OperationalStatus.IN_SERVICE,
                bed__room__floor__block__hostel__status=Hostel.Status.ACTIVE,
            ),
        ),
    )

    total_beds = bed_agg["total_beds"] or 0
    occupied_beds = occ_agg["occupied_beds"] or 0
    in_service = bed_agg["in_service_beds"] or 0
    occ_in_service = occ_agg["occupied_in_service"] or 0
    available_beds = max(0, in_service - occ_in_service)
    occupancy_pct = round((occupied_beds / total_beds * 100), 1) if total_beds > 0 else 0

    return {
        "total_hostels": total_hostels,
        "total_rooms": total_rooms,
        "total_beds": total_beds,
        "occupied_beds": occupied_beds,
        "available_beds": available_beds,
        "occupancy_pct": occupancy_pct,
    }


def get_role_dashboard_stats(user: User) -> dict:
    """Lightweight metrics-only stats helper for /dashboard/api/stats/ across staff roles."""
    from apps.accounts.selectors import get_pending_eligibility_count
    from apps.exchange.models import ExchangeRequest
    from apps.exchange.selectors import (
        _get_vacant_transfers_base_queryset,
        get_pending_approvals_count,
    )

    if user.is_warden_role:
        assigned_hostel_ids = get_warden_assigned_hostel_ids(user)
        cap = _aggregate_capacity_totals(
            institution=user.institution,
            assigned_hostel_ids=assigned_hostel_ids,
        )
        pending_transfers = (
            _get_vacant_transfers_base_queryset(user)
            .filter(status=ExchangeRequest.Status.PENDING_APPROVAL)
            .count()
        )
        return {
            "vacant_beds": cap["available_beds"],
            "pending_reviews_count": get_pending_approvals_count(user) + pending_transfers,
            "occupied_beds": cap["occupied_beds"],
            "occupancy_pct": cap["occupancy_pct"],
            "total_beds": cap["total_beds"],
            "total_rooms": cap["total_rooms"],
        }

    cap = _aggregate_capacity_totals(institution=user.institution)
    if user.is_chief_warden_role:
        return {
            "total_hostels": cap["total_hostels"],
            "total_beds": cap["total_beds"],
            "occupied_beds": cap["occupied_beds"],
            "available_beds": cap["available_beds"],
            "occupancy_pct": cap["occupancy_pct"],
            "cross_hostel_requests_count": get_pending_approvals_count(user),
        }
    if user.is_hostel_admin_role:
        policy_summary = _format_admin_policy_summary(user.institution)
        return {
            "total_hostels": cap["total_hostels"],
            "total_rooms": cap["total_rooms"],
            "total_beds": cap["total_beds"],
            "occupied_beds": cap["occupied_beds"],
            "available_beds": cap["available_beds"],
            "occupancy_pct": cap["occupancy_pct"],
            "pending_eligibility_count": get_pending_eligibility_count(user.institution),
            "request_validity_label": policy_summary["request_validity_label"],
            "cooling_off_label": policy_summary["cooling_off_label"],
            "max_cycle_length_label": policy_summary["max_cycle_length_label"],
            "proposal_window_label": policy_summary["proposal_window_label"],
        }
    if user.is_dean_role:
        return {
            "total_hostels": cap["total_hostels"],
            "total_rooms": cap["total_rooms"],
            "total_beds": cap["total_beds"],
            "occupied_beds": cap["occupied_beds"],
            "available_beds": cap["available_beds"],
            "occupancy_pct": cap["occupancy_pct"],
        }
    return {}
