import logging
from datetime import timedelta
from time import perf_counter
from uuid import UUID

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db.models import Q, Count
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from apps.core.models import AuditLog
from apps.hostels.models import (
    Bed,
    Block,
    Floor,
    Hostel,
    OperationalStatus,
    Room,
    StudentOccupancy,
)

from .eligibility import check_student_exchange_eligibility
from .forms import (
    ExchangePolicySettingsForm,
    ExchangeReportFilterForm,
    ExchangeRequestForm,
)
from .models import (
    Approval,
    ExchangeProposal,
    ExchangeRequest,
    Notification,
    PolicyRule,
    ProposalParticipant,
    TransferRecord,
)
from .notifications import resolve_notification_target_url
from .selectors import (
    can_user_decide_proposal,
    can_user_decide_vacant_transfer,
    get_approval_proposal_detail,
    get_approvals_queryset,
    get_eligible_blocks_for_hostel,
    get_eligible_floors_for_block,
    get_eligible_hostels_for_exchange,
    get_floor_room_summaries_for_exchange,
    get_pending_approvals_count,
    get_pending_vacant_transfers_count,
    get_room_bed_details_for_exchange,
    get_student_exchange_requests,
    get_student_proposal,
    get_student_proposals,
    get_student_target_beds,
    get_student_target_rooms,
    get_vacant_transfer_detail,
    get_vacant_transfers_queryset,
)
from .services import (
    approve_and_execute_vacant_transfer,
    create_exchange_request,
    decide_exchange_proposal,
    expire_single_proposal,
    get_institution_exchange_policies,
    reject_vacant_transfer,
    respond_to_proposal,
    schedule_institution_matching,
    update_exchange_request,
    update_institution_exchange_policy,
    withdraw_exchange_request,
)
from .reporting import (
    build_exchange_report,
    get_exchange_audit_queryset,
    get_exchange_report_hostels,
    get_exchange_report_scope,
    get_report_transfer_queryset,
    make_report_window,
)

logger = logging.getLogger(__name__)


def _require_student(request):
    if not request.user.is_student_role:
        raise PermissionDenied("Only students can manage exchange requests.")


def _validation_messages(error):
    if hasattr(error, "error_list"):
        return [
            message.message if hasattr(message, "message") else str(message)
            for message in error.error_list
        ]
    return [str(error)]


def _bed_browser_context(request, student, form, instance=None):
    """
    Build the database-backed hostel/block/floor/room browser state.
    Lightweight, scoped to student's institution and eligibility.
    Avoids full eligible-bed-ID materialization in memory.
    """
    current_occupancy = (
        StudentOccupancy.objects.filter(
            student=student,
            status=StudentOccupancy.OccupancyStatus.ACTIVE,
        )
        .select_related("bed__room__floor__block__hostel")
        .first()
    )

    selected_bed = None
    selected_bed_id = (
        request.POST.get("preferred_bed")
        or request.GET.get("bed_id")
        or (getattr(instance, "preferred_bed_id", None) if instance else None)
        or getattr(form.instance, "preferred_bed_id", None)
    )
    if selected_bed_id:
        selected_bed = (
            Bed.objects.filter(
                id=selected_bed_id,
                room__floor__block__hostel__institution=student.institution,
                room__floor__block__hostel__status=Hostel.Status.ACTIVE,
                room__floor__block__hostel__resident_category=student.residential_eligibility,
            )
            .select_related("room__floor__block__hostel")
            .first()
        )

    hostels = getattr(form, "eligible_hostels_cache", None)
    if hostels is None:
        hostels = list(get_eligible_hostels_for_exchange(student))
    selected_hostel_id = (
        request.GET.get("hostel_id")
        or (selected_bed.room.floor.block.hostel_id if selected_bed else None)
        or (getattr(instance, "preferred_hostel_id", None) if instance else None)
    )
    selected_hostel = (
        next((h for h in hostels if str(h.id) == str(selected_hostel_id)), None)
        if selected_hostel_id
        else None
    )
    if not selected_hostel and hostels:
        selected_hostel = hostels[0]

    blocks = (
        list(get_eligible_blocks_for_hostel(student, selected_hostel.id))
        if selected_hostel
        else []
    )
    selected_block_id = (
        request.GET.get("block_id")
        or (selected_bed.room.floor.block_id if selected_bed else None)
        or (getattr(instance, "preferred_block_id", None) if instance else None)
    )
    selected_block = (
        next((b for b in blocks if str(b.id) == str(selected_block_id)), None)
        if selected_block_id
        else None
    )
    if not selected_block and blocks:
        selected_block = blocks[0]

    floors = (
        list(get_eligible_floors_for_block(student, selected_block.id))
        if selected_block
        else []
    )
    selected_floor_id = (
        request.GET.get("floor_id")
        or (selected_bed.room.floor_id if selected_bed else None)
        or (getattr(instance, "preferred_floor_id", None) if instance else None)
    )
    selected_floor = (
        next((f for f in floors if str(f.id) == str(selected_floor_id)), None)
        if selected_floor_id
        else None
    )
    if not selected_floor and floors:
        selected_floor = floors[0]

    current_bed_id = current_occupancy.bed_id if current_occupancy else None
    room_summaries = []
    if selected_floor:
        room_summaries = get_floor_room_summaries_for_exchange(
            student,
            selected_floor.id,
            current_bed_id=current_bed_id,
        )

    selected_room_id = request.GET.get("room_id")
    if not selected_room_id and selected_bed:
        selected_room_id = selected_bed.room_id
    elif not selected_room_id and len(room_summaries) == 1:
        selected_room_id = room_summaries[0]["id"]

    initial_room_details = None
    if selected_room_id:
        initial_room_details = get_room_bed_details_for_exchange(
            student,
            selected_room_id,
            current_bed_id=current_bed_id,
        )

    initial_mode = "specific_bed"
    if instance and not instance.preferred_bed and (
        instance.preferred_hostel or instance.preferred_room_type or instance.preferred_occupancy_category
    ):
        initial_mode = "preferences"

    return {
        "current_occupancy": current_occupancy,
        "browser_hostels": hostels,
        "browser_blocks": blocks,
        "browser_floors": floors,
        "room_summaries": room_summaries,
        "selected_hostel": selected_hostel,
        "selected_block": selected_block,
        "selected_floor": selected_floor,
        "selected_room_id": str(selected_room_id) if selected_room_id else "",
        "selected_bed": selected_bed,
        "selected_bed_id": str(selected_bed.id) if selected_bed else "",
        "initial_room_details": initial_room_details,
        "initial_mode": initial_mode,
    }


# =========================================================================
# Lightweight AJAX Endpoints for Dynamic Exchange Browser
# =========================================================================

@login_required
@require_GET
def api_exchange_blocks(request, hostel_id):
    _require_student(request)
    blocks = get_eligible_blocks_for_hostel(request.user, hostel_id)
    return JsonResponse({
        "blocks": [{"id": str(b.id), "name": b.name, "code": b.code} for b in blocks]
    })


@login_required
@require_GET
def api_exchange_floors(request, block_id):
    _require_student(request)
    floors = get_eligible_floors_for_block(request.user, block_id)
    return JsonResponse({
        "floors": [
            {
                "id": str(f.id),
                "floor_number": f.floor_number,
                "floor_label": f.floor_label,
            }
            for f in floors
        ]
    })


@login_required
@require_GET
def api_exchange_floor_rooms(request, floor_id):
    _require_student(request)
    rooms = get_floor_room_summaries_for_exchange(request.user, floor_id)
    return JsonResponse({"rooms": rooms})


@login_required
@require_GET
def api_exchange_room_beds(request, room_id):
    _require_student(request)
    data = get_room_bed_details_for_exchange(request.user, room_id)
    if not data:
        raise Http404("Room not found or not eligible for exchange.")
    return JsonResponse(data)


# =========================================================================
# Views
# =========================================================================

@login_required
def exchange_request_list_view(request):
    _require_student(request)
    return render(
        request,
        "exchange/request_list.html",
        {
            "exchange_requests": get_student_exchange_requests(request.user),
            "active_nav": "exchange",
        },
    )


@login_required
def exchange_notifications_view(request):
    """View notifications for the authenticated user across any profile or role."""
    filter_mode = (request.GET.get("filter") or "").strip().lower()
    category_filter = (request.GET.get("category") or "").strip().lower()

    base_qs = (
        Notification.objects.filter(recipient=request.user)
        .select_related("exchange_request", "proposal")
        .order_by("-created_at")
    )
    if filter_mode == "unread":
        base_qs = base_qs.filter(read_at__isnull=True)
    if category_filter and category_filter in Notification.Category.values:
        base_qs = base_qs.filter(category=category_filter)

    notifications = list(base_qs)
    for notif in notifications:
        notif.resolved_target_url = resolve_notification_target_url(notif, request.user)

    return render(
        request,
        "exchange/notifications.html",
        {
            "notifications": notifications,
            "active_filter": filter_mode,
            "active_category": category_filter,
            "notification_categories": Notification.Category.choices,
            "active_nav": "notifications",
        },
    )


def _serialize_notification(notif: Notification, user) -> dict:
    return {
        "id": str(notif.id),
        "title": notif.display_title,
        "message": notif.message,
        "notification_type": notif.notification_type,
        "notification_type_display": notif.get_notification_type_display(),
        "category": notif.category or "general",
        "is_read": notif.read_at is not None,
        "read_at": notif.read_at.isoformat() if notif.read_at else None,
        "created_at": notif.created_at.isoformat(),
        "created_at_display": timezone.localtime(notif.created_at).strftime("%b %d, %H:%M"),
        "target_url": resolve_notification_target_url(notif, user),
        "open_url": reverse("exchange:notification_open", kwargs={"pk": notif.id}),
        "related_object_type": notif.related_object_type or "",
        "related_object_id": notif.related_object_id or "",
    }


@login_required
@require_GET
def api_notifications_list_view(request):
    """Fetch recent notifications and accurate unread count for the authenticated user."""
    try:
        limit = int(request.GET.get("limit", 10))
    except (TypeError, ValueError):
        limit = 10
    limit = min(max(limit, 1), 50)

    unread_only = (request.GET.get("unread_only") or "").strip().lower() in ("1", "true", "yes")
    qs = (
        Notification.objects.filter(recipient=request.user)
        .select_related("exchange_request", "proposal")
        .order_by("-created_at")
    )
    if unread_only:
        qs = qs.filter(read_at__isnull=True)

    items = list(qs[:limit])
    unread_count = Notification.objects.filter(
        recipient=request.user,
        read_at__isnull=True,
    ).count()

    return JsonResponse(
        {
            "status": "ok",
            "unread_count": unread_count,
            "notifications": [_serialize_notification(n, request.user) for n in items],
        }
    )


@login_required
@require_GET
def api_notifications_unread_count_view(request):
    """Fetch accurate unread notification count for the authenticated user."""
    unread_count = Notification.objects.filter(
        recipient=request.user,
        read_at__isnull=True,
    ).count()
    return JsonResponse({"status": "ok", "unread_count": unread_count})


@login_required
@require_GET
def notification_open_view(request, pk):
    """Mark an owned notification as read and safely navigate to its authorized destination."""
    notif = (
        Notification.objects.select_related("exchange_request", "proposal")
        .filter(id=pk)
        .first()
    )
    if notif is None:
        raise Http404("Notification not found.")
    if notif.recipient_id != request.user.id:
        raise PermissionDenied("You cannot access another user's notification.")

    if notif.read_at is None:
        notif.read_at = timezone.now()
        notif.save(update_fields=["read_at", "updated_at"])

    dest_url = resolve_notification_target_url(notif, request.user)
    if not dest_url or not dest_url.startswith("/"):
        dest_url = reverse("exchange:notifications")
    return redirect(dest_url)


@login_required
@require_POST
def mark_notifications_read_view(request):
    """Mark a specific notification or all user notifications as read."""
    notif_id = (request.POST.get("notification_id") or "").strip()
    now = timezone.now()
    if notif_id:
        try:
            notif_uuid = UUID(notif_id)
        except (TypeError, ValueError):
            raise Http404("Notification not found.")
        if Notification.objects.filter(id=notif_uuid).exclude(recipient=request.user).exists():
            raise PermissionDenied("You cannot modify another user's notification.")
        Notification.objects.filter(
            id=notif_uuid,
            recipient=request.user,
            read_at__isnull=True,
        ).update(read_at=now, updated_at=now)
    else:
        Notification.objects.filter(
            recipient=request.user, read_at__isnull=True
        ).update(read_at=now, updated_at=now)

    if (
        request.headers.get("x-requested-with") == "XMLHttpRequest"
        or "application/json" in request.headers.get("Accept", "")
    ):
        unread_count = Notification.objects.filter(
            recipient=request.user, read_at__isnull=True
        ).count()
        return JsonResponse({"status": "ok", "unread_count": unread_count})

    next_url = request.POST.get("next") or request.META.get("HTTP_REFERER")
    if next_url and next_url.startswith("/") and not next_url.startswith("//"):
        return redirect(next_url)
    return redirect("exchange:notifications")


@login_required
@require_POST
def dismiss_notifications_view(request):
    """Delete/dismiss an owned notification or clear already-read notifications."""
    notif_id = (request.POST.get("notification_id") or "").strip()
    clear_read = (request.POST.get("clear_read") or "").strip().lower() in ("1", "true", "yes")

    if notif_id:
        try:
            notif_uuid = UUID(notif_id)
        except (TypeError, ValueError):
            raise Http404("Notification not found.")
        if Notification.objects.filter(id=notif_uuid).exclude(recipient=request.user).exists():
            raise PermissionDenied("You cannot dismiss another user's notification.")
        Notification.objects.filter(id=notif_uuid, recipient=request.user).delete()
    elif clear_read:
        Notification.objects.filter(recipient=request.user, read_at__isnull=False).delete()

    if (
        request.headers.get("x-requested-with") == "XMLHttpRequest"
        or "application/json" in request.headers.get("Accept", "")
    ):
        unread_count = Notification.objects.filter(
            recipient=request.user, read_at__isnull=True
        ).count()
        return JsonResponse({"status": "ok", "unread_count": unread_count})

    next_url = request.POST.get("next") or request.META.get("HTTP_REFERER")
    if next_url and next_url.startswith("/") and not next_url.startswith("//"):
        return redirect(next_url)
    return redirect("exchange:notifications")


@login_required
def exchange_request_create_view(request):
    _require_student(request)
    if request.method == "POST":
        form = ExchangeRequestForm(request.POST, student=request.user)
        if form.is_valid():
            try:
                is_direct = bool(form.cleaned_data.get("direct_invitation")) or (
                    request.POST.get("direct_invitation") in ("true", "1", "on")
                )
                create_exchange_request(
                    student=request.user,
                    data=form.cleaned_data,
                    ip_address=request.META.get("REMOTE_ADDR"),
                    direct_invitation=is_direct,
                )
                if is_direct:
                    messages.success(request, "Your direct exchange invitation was sent.")
                else:
                    messages.success(request, "Your exchange request was created.")
                return redirect("exchange:request_list")
            except ValidationError as error:
                for message in _validation_messages(error):
                    form.add_error(None, message)
            except Exception as error:
                logger.exception("Unexpected error creating exchange request: %s", error)
                form.add_error(None, f"An unexpected error occurred while creating your request: {error}")
    else:
        form = ExchangeRequestForm(student=request.user)
    browser_context = _bed_browser_context(request, request.user, form)
    eligibility_report = check_student_exchange_eligibility(
        student=request.user,
        occupancy=browser_context.get("current_occupancy"),
    )
    return render(
        request,
        "exchange/request_form.html",
        {
            "form": form,
            "page_title": "Create Exchange Request",
            "active_nav": "exchange",
            "eligibility_report": eligibility_report,
            **browser_context,
        },
    )


@login_required
def exchange_request_detail_view(request, pk):
    _require_student(request)
    exchange_request = get_object_or_404(
        get_student_exchange_requests(request.user),
        pk=pk,
    )

    if request.method == "POST" and request.POST.get("action") == "refresh_matching":
        if (
            exchange_request.request_type == ExchangeRequest.RequestType.EXCHANGE
            and exchange_request.status == ExchangeRequest.Status.OPEN
        ):
            from .services import run_institution_matching
            job = run_institution_matching(
                institution_id=exchange_request.institution_id,
                trigger_reason="manual_refresh",
                trigger_request_id=exchange_request.id,
            )
            exchange_request.refresh_from_db()
            if exchange_request.status == ExchangeRequest.Status.MATCHED or job.proposals_activated_count > 0:
                messages.success(request, "Matching evaluation complete: Compatible exchange proposal discovered!")
            else:
                messages.info(request, "Matching evaluation complete. No compatible exchange cycle found at this time.")
        return redirect("exchange:request_detail", pk=pk)

    now = timezone.now()
    is_expired = bool(exchange_request.expires_at and exchange_request.expires_at <= now)
    has_active_proposal = exchange_request.proposal_participations.filter(is_active_reservation=True).exists()
    can_edit = exchange_request.status == ExchangeRequest.Status.OPEN and not is_expired and not has_active_proposal
    can_withdraw = (
        exchange_request.status in (ExchangeRequest.Status.OPEN, ExchangeRequest.Status.PENDING_APPROVAL)
        and not is_expired
        and not has_active_proposal
    )

    active_proposal = None
    if exchange_request.request_type == ExchangeRequest.RequestType.EXCHANGE:
        active_part = (
            exchange_request.proposal_participations.filter(
                proposal__status__in=[
                    ExchangeProposal.Status.PENDING_ACCEPTANCE,
                    ExchangeProposal.Status.ACCEPTED,
                    ExchangeProposal.Status.PENDING_APPROVAL,
                    ExchangeProposal.Status.APPROVED,
                ]
            )
            .select_related("proposal")
            .order_by("-proposal__created_at")
            .first()
        )
        if active_part:
            active_proposal = active_part.proposal

    # Section 9 check: open exchange request whose target bed happens to be vacant
    is_target_bed_vacant = False
    reconfirmation_needed = False
    reconfirmation_message = ""
    if (
        exchange_request.request_type == ExchangeRequest.RequestType.EXCHANGE
        and exchange_request.status == ExchangeRequest.Status.OPEN
        and exchange_request.preferred_bed
        and exchange_request.preferred_bed.is_active
        and exchange_request.preferred_bed.operational_status == OperationalStatus.IN_SERVICE
    ):
        is_target_bed_vacant = not StudentOccupancy.objects.filter(
            bed=exchange_request.preferred_bed,
            status=StudentOccupancy.OccupancyStatus.ACTIVE,
        ).exists()

        if not is_target_bed_vacant:
            if request.method == "POST" and request.POST.get("action") == "activate_direct":
                from .services import activate_direct_occupied_bed_request
                activated, msg, prop = activate_direct_occupied_bed_request(exchange_request=exchange_request, now=now)
                if activated and prop:
                    exchange_request.refresh_from_db()
                    active_proposal = prop
                elif not activated:
                    reconfirmation_needed = True
                    reconfirmation_message = msg

    # Durable transfer record if completed
    transfer_record = None
    if exchange_request.status == ExchangeRequest.Status.COMPLETED:
        transfer_record = TransferRecord.objects.filter(exchange_request=exchange_request).first()

    latest_approval = exchange_request.approvals.order_by("-decided_at", "-created_at").first()

    required_authority_label = "Assigned Hostel Warden"
    if exchange_request.preferred_bed:
        source_h = exchange_request.current_occupancy.bed.room.floor.block.hostel
        dest_h = exchange_request.preferred_bed.room.floor.block.hostel
        if source_h.id != dest_h.id:
            required_authority_label = "Chief Warden (Cross-Hostel)"

    return render(
        request,
        "exchange/request_detail.html",
        {
            "exchange_request": exchange_request,
            "can_modify": can_edit,
            "can_edit": can_edit,
            "can_withdraw": can_withdraw,
            "is_expired": is_expired,
            "has_active_proposal": has_active_proposal,
            "active_proposal": active_proposal,
            "is_target_bed_vacant": is_target_bed_vacant,
            "reconfirmation_needed": reconfirmation_needed,
            "reconfirmation_message": reconfirmation_message,
            "transfer_record": transfer_record,
            "latest_approval": latest_approval,
            "required_authority_label": required_authority_label,
            "active_nav": "exchange",
        },
    )


@login_required
def exchange_request_edit_view(request, pk):
    _require_student(request)
    exchange_request = get_object_or_404(
        get_student_exchange_requests(request.user),
        pk=pk,
    )
    if request.method == "POST":
        form = ExchangeRequestForm(
            request.POST,
            instance=exchange_request,
            student=request.user,
        )
        if form.is_valid():
            try:
                update_exchange_request(
                    exchange_request=exchange_request,
                    student=request.user,
                    data=form.cleaned_data,
                    ip_address=request.META.get("REMOTE_ADDR"),
                )
                messages.success(request, "Your exchange request was updated.")
                return redirect("exchange:request_detail", pk=exchange_request.pk)
            except ValidationError as error:
                for message in _validation_messages(error):
                    form.add_error(None, message)
            except Exception as error:
                logger.exception("Unexpected error creating exchange request: %s", error)
                form.add_error(None, f"An unexpected error occurred while creating your request: {error}")
    else:
        form = ExchangeRequestForm(
            instance=exchange_request,
            student=request.user,
        )
    browser_context = _bed_browser_context(
        request, request.user, form, instance=exchange_request
    )
    eligibility_report = check_student_exchange_eligibility(
        student=request.user,
        occupancy=browser_context.get("current_occupancy"),
    )
    return render(
        request,
        "exchange/request_form.html",
        {
            "form": form,
            "exchange_request": exchange_request,
            "page_title": "Edit Exchange Request",
            "active_nav": "exchange",
            "eligibility_report": eligibility_report,
            **browser_context,
        },
    )


@login_required
@require_POST
def exchange_request_withdraw_view(request, pk):
    _require_student(request)
    exchange_request = get_object_or_404(
        get_student_exchange_requests(request.user),
        pk=pk,
    )
    try:
        withdraw_exchange_request(
            exchange_request=exchange_request,
            student=request.user,
            ip_address=request.META.get("REMOTE_ADDR"),
        )
        messages.success(request, "Your exchange request was withdrawn.")
    except ValidationError as error:
        messages.error(request, "; ".join(_validation_messages(error)))
    return redirect("exchange:request_detail", pk=pk)


# =========================================================================
# Multi-Party Exchange Proposal Views (Student Facing)
# =========================================================================

@login_required
def proposal_list_view(request):
    _require_student(request)
    now = timezone.now()
    proposals = get_student_proposals(request.user)

    proposal_cards = []
    for proposal in proposals:
        if (
            proposal.status == ExchangeProposal.Status.PENDING_ACCEPTANCE
            and proposal.expires_at
            and proposal.expires_at <= now
        ):
            expire_single_proposal(proposal, now=now)
            proposal.refresh_from_db()

        my_part = next((p for p in proposal.participants.all() if p.student_id == request.user.id), None)
        accepted_count = sum(
            1 for p in proposal.participants.all()
            if p.response_status == ProposalParticipant.ResponseStatus.ACCEPTED
        )
        total_count = proposal.cycle_length
        is_expired = proposal.status == ExchangeProposal.Status.EXPIRED or bool(
            proposal.expires_at and proposal.expires_at <= now
        )
        can_respond = (
            proposal.status == ExchangeProposal.Status.PENDING_ACCEPTANCE
            and my_part is not None
            and my_part.response_status == ProposalParticipant.ResponseStatus.PENDING
            and not is_expired
        )
        other_part = next((p for p in proposal.participants.all() if p.student_id != request.user.id), None)
        sender_name = other_part.student.full_name if other_part else None
        proposal_cards.append({
            "proposal": proposal,
            "my_participation": my_part,
            "sender_name": sender_name,
            "other_participation": other_part,
            "accepted_count": accepted_count,
            "total_count": total_count,
            "is_expired": is_expired,
            "can_respond": can_respond,
            "cycle_label": "Direct Swap (2 students)" if total_count == 2 else f"{total_count}-Party Rotation Cycle",
        })

    return render(
        request,
        "exchange/proposal_list.html",
        {
            "proposal_cards": proposal_cards,
            "active_nav": "proposals",
        },
    )


@login_required
def proposal_detail_view(request, pk):
    _require_student(request)
    now = timezone.now()
    proposal = get_student_proposal(request.user, pk)
    if not proposal:
        raise Http404("Proposal not found.")

    if (
        proposal.status == ExchangeProposal.Status.PENDING_ACCEPTANCE
        and proposal.expires_at
        and proposal.expires_at <= now
    ):
        expire_single_proposal(proposal, now=now)
        proposal = get_student_proposal(request.user, pk)

    my_part = next((p for p in proposal.participants.all() if p.student_id == request.user.id), None)
    if not my_part:
        raise PermissionDenied("You are not an authorized participant in this exchange proposal.")

    participants = list(proposal.participants.all().order_by("sequence_order"))
    accepted_count = sum(
        1 for p in participants
        if p.response_status == ProposalParticipant.ResponseStatus.ACCEPTED
    )
    total_count = proposal.cycle_length
    is_expired = proposal.status == ExchangeProposal.Status.EXPIRED or bool(
        proposal.expires_at and proposal.expires_at <= now
    )
    can_respond = (
        proposal.status == ExchangeProposal.Status.PENDING_ACCEPTANCE
        and my_part.response_status == ProposalParticipant.ResponseStatus.PENDING
        and not is_expired
    )

    other_part = next((p for p in participants if p.student_id != request.user.id), None)
    sender_name = other_part.student.full_name if other_part else None
    is_sender = (my_part.sequence_order == 0)

    # Build cycle rotation cards with strict zero PII leakage:
    # No student email, phone number, or disciplinary/fee hold information.
    cycle_steps = []
    for p in participants:
        is_me = p.student_id == request.user.id
        label = "You (Your Request)" if is_me else f"Participant {p.sequence_order + 1}"
        cycle_steps.append({
            "is_me": is_me,
            "label": label,
            "response_status": p.response_status,
            "response_status_display": p.get_response_status_display(),
            "responded_at": p.responded_at,
            "current_hostel": p.current_occupancy.bed.room.floor.block.hostel.name,
            "current_room": p.current_occupancy.bed.room.room_number,
            "current_bed": p.current_occupancy.bed.bed_label,
            "proposed_hostel": p.proposed_bed.room.floor.block.hostel.name,
            "proposed_room": p.proposed_bed.room.room_number,
            "proposed_bed": p.proposed_bed.bed_label,
        })

    progress_percent = int((accepted_count / total_count) * 100) if total_count > 0 else 0

    return render(
        request,
        "exchange/proposal_detail.html",
        {
            "proposal": proposal,
            "my_participation": my_part,
            "other_participation": other_part,
            "sender_name": sender_name,
            "is_sender": is_sender,
            "cycle_steps": cycle_steps,
            "accepted_count": accepted_count,
            "total_count": total_count,
            "progress_percent": progress_percent,
            "is_expired": is_expired,
            "can_respond": can_respond,
            "cycle_label": "Direct Swap (2 students)" if total_count == 2 else f"{total_count}-Party Rotation Cycle",
            "active_nav": "proposals",
        },
    )


@login_required
@require_POST
def proposal_respond_view(request, pk):
    _require_student(request)
    action = request.POST.get("action", "").strip().lower()
    if action not in ("accept", "decline"):
        messages.error(request, "Invalid response action.")
        return redirect("exchange:proposal_detail", pk=pk)

    try:
        participant, proposal = respond_to_proposal(
            proposal_id=pk,
            student=request.user,
            action=action,
            ip_address=request.META.get("REMOTE_ADDR"),
        )
        if action == "accept":
            messages.success(request, "You have accepted the room exchange proposal.")
        else:
            messages.info(request, "You have declined the room exchange proposal. The proposal has been cancelled.")
    except (ValidationError, PermissionDenied) as exc:
        for msg in _validation_messages(exc):
            messages.error(request, msg)

    return redirect("exchange:proposal_detail", pk=pk)



@login_required
def exchange_policy_settings_view(request):
    """Hostel Administrator policy configuration view."""
    if not getattr(request.user, "is_hostel_admin_role", False):
        raise PermissionDenied("Only Hostel Administrators can manage exchange policy rules.")

    institution = getattr(request.user, "institution", None)
    if not institution:
        raise PermissionDenied("Your account is not associated with an institution.")

    if request.method == "POST":
        form = ExchangePolicySettingsForm(request.POST)
        if form.is_valid():
            ip = request.META.get("REMOTE_ADDR")
            cd = form.cleaned_data
            try:
                update_institution_exchange_policy(
                    acting_user=request.user,
                    institution=institution,
                    key=PolicyRule.Key.COOLING_OFF_DAYS,
                    value=cd["cooling_off_days"],
                    ip_address=ip,
                )
                update_institution_exchange_policy(
                    acting_user=request.user,
                    institution=institution,
                    key=PolicyRule.Key.REQUEST_VALIDITY_DAYS,
                    value=cd["request_validity_days"],
                    ip_address=ip,
                )
                update_institution_exchange_policy(
                    acting_user=request.user,
                    institution=institution,
                    key=PolicyRule.Key.MAX_CYCLE_LENGTH,
                    value=cd["maximum_chain_length"],
                    ip_address=ip,
                )
                if cd.get("proposal_acceptance_window_hours") is not None:
                    update_institution_exchange_policy(
                        acting_user=request.user,
                        institution=institution,
                        key=PolicyRule.Key.PROPOSAL_ACCEPTANCE_WINDOW_HOURS,
                        value=cd["proposal_acceptance_window_hours"],
                        ip_address=ip,
                    )
                update_institution_exchange_policy(
                    acting_user=request.user,
                    institution=institution,
                    key=PolicyRule.Key.REQUIRE_FEE_CLEARANCE,
                    value=cd["require_fee_clearance"],
                    ip_address=ip,
                )
                update_institution_exchange_policy(
                    acting_user=request.user,
                    institution=institution,
                    key=PolicyRule.Key.REQUIRE_NO_DISCIPLINARY_HOLD,
                    value=cd["require_no_disciplinary_hold"],
                    ip_address=ip,
                )
                messages.success(request, "Exchange policies have been successfully updated.")
                return redirect("exchange:policy_settings")
            except ValidationError as error:
                for msg in _validation_messages(error):
                    form.add_error(None, msg)
    else:
        policies = get_institution_exchange_policies(institution)
        initial_data = {}
        if policies.get(PolicyRule.Key.COOLING_OFF_DAYS) is not None:
            initial_data["cooling_off_days"] = policies[PolicyRule.Key.COOLING_OFF_DAYS]
        if policies.get(PolicyRule.Key.REQUEST_VALIDITY_DAYS) is not None:
            initial_data["request_validity_days"] = policies[PolicyRule.Key.REQUEST_VALIDITY_DAYS]
        initial_data["maximum_chain_length"] = policies[PolicyRule.Key.MAX_CYCLE_LENGTH]
        if policies.get(PolicyRule.Key.PROPOSAL_ACCEPTANCE_WINDOW_HOURS) is not None:
            initial_data["proposal_acceptance_window_hours"] = policies[PolicyRule.Key.PROPOSAL_ACCEPTANCE_WINDOW_HOURS]
        if policies.get(PolicyRule.Key.REQUIRE_FEE_CLEARANCE) is not None:
            initial_data["require_fee_clearance"] = policies[PolicyRule.Key.REQUIRE_FEE_CLEARANCE]
        if policies.get(PolicyRule.Key.REQUIRE_NO_DISCIPLINARY_HOLD) is not None:
            initial_data["require_no_disciplinary_hold"] = policies[PolicyRule.Key.REQUIRE_NO_DISCIPLINARY_HOLD]

        form = ExchangePolicySettingsForm(initial=initial_data)

    recent_audits = (
        AuditLog.objects.filter(
            institution=institution,
            target_type="PolicyRule",
        )
        .select_related("acting_user")
        .order_by("-timestamp")[:10]
    )

    policies = get_institution_exchange_policies(institution)
    all_configured = all(v is not None for v in policies.values())

    return render(
        request,
        "exchange/policy_settings.html",
        {
            "form": form,
            "recent_audits": recent_audits,
            "all_configured": all_configured,
            "active_nav": "exchange_policies",
            "page_title": "Exchange Policy Settings",
        },
    )


# =========================================================================
# Module M5: Exchange Approval Workflow Views (Warden, Chief Warden, Dean)
# =========================================================================

@login_required
def exchange_approval_list_view(request):
    """Authority approval queue for exchange proposals and vacant-bed transfer requests."""
    user = request.user
    is_w = getattr(user, "is_warden_role", False)
    is_cw = getattr(user, "is_chief_warden_role", False)
    is_dean = getattr(user, "is_dean_role", False)

    if not (is_w or is_cw or is_dean):
        raise PermissionDenied("You do not have permission to access exchange approvals.")

    queue_filter = request.GET.get("queue", "all").strip().lower()
    status_filter = request.GET.get("status", "pending_approval").strip().lower()
    search_query = request.GET.get("q", "").strip()
    hostel_filter = request.GET.get("hostel", "").strip()

    proposals_base = get_approvals_queryset(user)
    transfers_base = get_vacant_transfers_queryset(user)

    # Consolidated metrics calculation in 2 queries instead of 8 separate count queries
    prop_stats = proposals_base.aggregate(
        pending=Count("id", filter=Q(status=ExchangeProposal.Status.PENDING_APPROVAL)),
        approved=Count("id", filter=Q(status=ExchangeProposal.Status.APPROVED)),
        rejected=Count("id", filter=Q(status=ExchangeProposal.Status.REJECTED)),
        total=Count("id"),
    )
    prop_pending = prop_stats["pending"]
    prop_approved = prop_stats["approved"]
    prop_rejected = prop_stats["rejected"]
    prop_total = prop_stats["total"]

    trans_stats = transfers_base.aggregate(
        pending=Count("id", filter=Q(status=ExchangeRequest.Status.PENDING_APPROVAL)),
        approved=Count("id", filter=Q(status=ExchangeRequest.Status.COMPLETED)),
        rejected=Count("id", filter=Q(status=ExchangeRequest.Status.REJECTED)),
        total=Count("id"),
    )
    trans_pending = trans_stats["pending"]
    trans_approved = trans_stats["approved"]
    trans_rejected = trans_stats["rejected"]
    trans_total = trans_stats["total"]

    if queue_filter == "transfers":
        pending_count = trans_pending
        approved_count = trans_approved
        rejected_count = trans_rejected
        total_count = trans_total
    elif queue_filter == "exchanges":
        pending_count = prop_pending
        approved_count = prop_approved
        rejected_count = prop_rejected
        total_count = prop_total
    else:
        pending_count = prop_pending + trans_pending
        approved_count = prop_approved + trans_approved
        rejected_count = prop_rejected + trans_rejected
        total_count = prop_total + trans_total

    # Proposals filtering
    prop_qs = proposals_base
    if status_filter and status_filter != "all":
        valid_statuses = {
            "pending_approval": ExchangeProposal.Status.PENDING_APPROVAL,
            "approved": ExchangeProposal.Status.APPROVED,
            "rejected": ExchangeProposal.Status.REJECTED,
        }
        if status_filter in valid_statuses:
            prop_qs = prop_qs.filter(status=valid_statuses[status_filter])
        else:
            prop_qs = prop_qs.none()
    if search_query:
        prop_qs = prop_qs.filter(
            Q(id__icontains=search_query)
            | Q(participants__student__full_name__icontains=search_query)
            | Q(participants__student__email__icontains=search_query)
            | Q(participants__student__registration_number__icontains=search_query)
        ).distinct()
    if hostel_filter:
        try:
            h_id = int(hostel_filter)
            prop_qs = prop_qs.filter(
                participants__current_occupancy__bed__room__floor__block__hostel_id=h_id
            ).distinct()
        except (ValueError, TypeError):
            pass

    # Transfers filtering
    trans_qs = transfers_base
    if status_filter and status_filter != "all":
        valid_t_statuses = {
            "pending_approval": ExchangeRequest.Status.PENDING_APPROVAL,
            "approved": ExchangeRequest.Status.COMPLETED,
            "rejected": ExchangeRequest.Status.REJECTED,
        }
        if status_filter in valid_t_statuses:
            trans_qs = trans_qs.filter(status=valid_t_statuses[status_filter])
        else:
            trans_qs = trans_qs.none()
    if search_query:
        trans_qs = trans_qs.filter(
            Q(id__icontains=search_query)
            | Q(student__full_name__icontains=search_query)
            | Q(student__email__icontains=search_query)
            | Q(student__registration_number__icontains=search_query)
            | Q(reason__icontains=search_query)
        ).distinct()
    if hostel_filter:
        try:
            h_id = int(hostel_filter)
            trans_qs = trans_qs.filter(
                Q(current_occupancy__bed__room__floor__block__hostel_id=h_id)
                | Q(preferred_bed__room__floor__block__hostel_id=h_id)
            ).distinct()
        except (ValueError, TypeError):
            pass

    items = []
    if queue_filter in ("all", "exchanges"):
        for p in prop_qs:
            can_decide, _ = can_user_decide_proposal(user, p)
            items.append({
                "type": "proposal",
                "obj": p,
                "id": str(p.id),
                "created_at": p.created_at,
                "is_vacant_transfer": False,
                "is_cross_hostel": p.is_cross_hostel,
                "scope_hostel": p.scope_hostel,
                "status": p.status,
                "status_display": "Approved & Executed" if p.status == ExchangeProposal.Status.COMPLETED else p.get_status_display(),
                "cycle_length": p.cycle_length,
                "participants": list(p.participants.all()),
                "can_decide": can_decide,
            })

    if queue_filter in ("all", "transfers"):
        for t in trans_qs:
            src_hostel = t.current_occupancy.bed.room.floor.block.hostel
            dest_hostel = t.preferred_bed.room.floor.block.hostel if t.preferred_bed else None
            is_cross = dest_hostel and (src_hostel.id != dest_hostel.id)
            can_decide, _ = can_user_decide_vacant_transfer(user, t)
            items.append({
                "type": "transfer",
                "obj": t,
                "id": str(t.id),
                "created_at": t.submitted_at or t.created_at,
                "is_vacant_transfer": True,
                "is_cross_hostel": is_cross,
                "scope_hostel": src_hostel,
                "status": t.status,
                "status_display": "Approved (Transfer Executed)" if t.status == ExchangeRequest.Status.COMPLETED else t.get_status_display(),
                "cycle_length": 1,
                "student": t.student,
                "source_hostel": src_hostel,
                "source_bed": t.current_occupancy.bed,
                "dest_hostel": dest_hostel,
                "dest_bed": t.preferred_bed,
                "can_decide": can_decide,
            })

    items.sort(key=lambda x: x["created_at"], reverse=True)

    paginator = Paginator(items, 15)
    page_number = request.GET.get("page")
    page_obj = paginator.get_page(page_number)

    filter_hostels = Hostel.objects.none()
    if (is_dean or is_cw) and getattr(user, "institution", None):
        filter_hostels = Hostel.objects.filter(institution=user.institution, status=Hostel.Status.ACTIVE).order_by("name")

    context = {
        "page_obj": page_obj,
        "queue_filter": queue_filter,
        "status_filter": status_filter,
        "search_query": search_query,
        "hostel_filter": hostel_filter,
        "pending_count": pending_count,
        "approved_count": approved_count,
        "rejected_count": rejected_count,
        "total_count": total_count,
        "prop_pending": prop_pending,
        "trans_pending": trans_pending,
        "filter_hostels": filter_hostels,
        "is_dean": is_dean,
        "is_chief_warden": is_cw,
        "is_warden": is_w,
        "active_nav": "exchange_approvals",
    }
    return render(request, "exchange/approval_list.html", context)


@login_required
def exchange_approval_detail_view(request, pk):
    """Detailed view for reviewing a proposal awaiting approval or decided."""
    user = request.user
    is_w = getattr(user, "is_warden_role", False)
    is_cw = getattr(user, "is_chief_warden_role", False)
    is_dean = getattr(user, "is_dean_role", False)

    if not (is_w or is_cw or is_dean):
        raise PermissionDenied("You do not have permission to access exchange approvals.")

    proposal = get_approval_proposal_detail(user, pk)
    if not proposal:
        raise Http404("Proposal not found or access restricted.")

    can_decide, cant_decide_reason = can_user_decide_proposal(user, proposal)

    participants = list(
        proposal.participants.select_related(
            "student",
            "current_occupancy__bed__room__floor__block__hostel",
            "proposed_bed__room__floor__block__hostel",
            "exchange_request",
        ).order_by("sequence_order")
    )

    # Build rotation cycle display steps
    cycle_steps = []
    total_p = len(participants)
    for i, p in enumerate(participants):
        next_p = participants[(i + 1) % total_p]
        cycle_steps.append({
            "participant": p,
            "from_occupancy": p.current_occupancy,
            "to_bed": p.proposed_bed,
            "destination_student": next_p.student,
        })

    # Approvals history
    approvals = list(
        proposal.approvals.select_related("authority_user", "scope_hostel").order_by("-decided_at", "-created_at")
    )
    latest_approval = approvals[0] if approvals else None

    # Audit history for this proposal
    audit_logs = (
        AuditLog.objects.filter(
            institution=user.institution,
            target_id=str(proposal.id),
        )
        .select_related("acting_user")
        .order_by("timestamp")
    )

    hostel_approval_statuses = []

    context = {
        "proposal": proposal,
        "participants": participants,
        "cycle_steps": cycle_steps,
        "can_decide": can_decide,
        "cant_decide_reason": cant_decide_reason,
        "approvals": approvals,
        "latest_approval": latest_approval,
        "hostel_approval_statuses": hostel_approval_statuses,
        "audit_logs": audit_logs,
        "transfer_records": list(
            proposal.transfer_records.select_related(
                "student",
                "previous_room__floor__block__hostel",
                "previous_bed",
                "new_room__floor__block__hostel",
                "new_bed",
            ).order_by("transferred_at", "id")
        ),
        "is_dean": is_dean,
        "is_chief_warden": is_cw,
        "is_warden": is_w,
        "active_nav": "exchange_approvals",
    }
    return render(request, "exchange/approval_detail.html", context)


@login_required
@require_POST
def exchange_approval_decide_view(request, pk):
    """Handle authority decision (Approve / Reject) with remarks."""
    user = request.user
    is_w = getattr(user, "is_warden_role", False)
    is_cw = getattr(user, "is_chief_warden_role", False)

    if not (is_w or is_cw):
        raise PermissionDenied("You do not have authority to decide exchange proposals.")

    decision = request.POST.get("decision", "").strip().lower()
    remarks = request.POST.get("remarks", "").strip()

    if decision not in ("approved", "rejected"):
        messages.error(request, "Invalid decision value.")
        return redirect("exchange:approval_detail", pk=pk)

    if decision == "rejected" and not remarks:
        messages.error(request, "Remarks are mandatory when rejecting an exchange proposal.")
        return redirect("exchange:approval_detail", pk=pk)

    try:
        approval, proposal = decide_exchange_proposal(
            proposal_id=pk,
            actor=user,
            decision=decision,
            remarks=remarks,
            ip_address=request.META.get("REMOTE_ADDR"),
            auto_execute=True,
        )
        if decision == "approved":
            messages.success(
                request,
                f"Exchange proposal #{str(proposal.id)[:8]} approved successfully. Room transfers executed.",
            )
        else:
            messages.success(
                request,
                f"Exchange proposal #{str(proposal.id)[:8]} has been rejected. Participants have been notified.",
            )
    except ValidationError as exc:
        for msg in _validation_messages(exc):
            messages.error(request, msg)
    except PermissionDenied as exc:
        messages.error(request, str(exc))

    return redirect("exchange:approval_detail", pk=pk)


@login_required
def exchange_vacant_transfer_approval_detail_view(request, pk):
    """Detailed view for reviewing a vacant-bed transfer request awaiting approval or decided."""
    user = request.user
    is_w = getattr(user, "is_warden_role", False)
    is_cw = getattr(user, "is_chief_warden_role", False)
    is_dean = getattr(user, "is_dean_role", False)

    if not (is_w or is_cw or is_dean):
        raise PermissionDenied("You do not have permission to access transfer approvals.")

    transfer_request = get_vacant_transfer_detail(user, pk)
    if not transfer_request:
        raise Http404("Transfer request not found or access restricted.")

    can_decide, cant_decide_reason = can_user_decide_vacant_transfer(user, transfer_request)

    student = transfer_request.student
    current_occupancy = transfer_request.current_occupancy
    preferred_bed = transfer_request.preferred_bed

    # Live vacancy check of destination bed
    is_dest_vacant = False
    dest_operational = False
    if preferred_bed:
        dest_operational = (
            preferred_bed.is_active
            and preferred_bed.operational_status == OperationalStatus.IN_SERVICE
            and preferred_bed.room.is_active
            and preferred_bed.room.operational_status == OperationalStatus.IN_SERVICE
        )
        is_dest_vacant = dest_operational and not StudentOccupancy.objects.filter(
            bed=preferred_bed,
            status=StudentOccupancy.OccupancyStatus.ACTIVE,
        ).exists()

    # Eligibility evaluation
    eligibility_report = check_student_exchange_eligibility(
        student=student,
        occupancy=current_occupancy,
    )

    # Source and destination hostels
    source_hostel = current_occupancy.bed.room.floor.block.hostel
    dest_hostel = preferred_bed.room.floor.block.hostel if preferred_bed else None
    is_cross_hostel = dest_hostel and (source_hostel.id != dest_hostel.id)

    # Approvals & Audit logs
    approvals = list(
        transfer_request.approvals.select_related("authority_user", "scope_hostel").order_by("-decided_at", "-created_at")
    )
    latest_approval = approvals[0] if approvals else None

    audit_logs = (
        AuditLog.objects.filter(
            institution=user.institution,
            target_id=str(transfer_request.id),
        )
        .select_related("acting_user")
        .order_by("timestamp")
    )

    # Check for transfer record if completed
    transfer_record = TransferRecord.objects.filter(exchange_request=transfer_request).first()

    context = {
        "transfer_request": transfer_request,
        "student": student,
        "current_occupancy": current_occupancy,
        "preferred_bed": preferred_bed,
        "source_hostel": source_hostel,
        "dest_hostel": dest_hostel,
        "is_cross_hostel": is_cross_hostel,
        "is_dest_vacant": is_dest_vacant,
        "dest_operational": dest_operational,
        "eligibility_report": eligibility_report,
        "can_decide": can_decide,
        "cant_decide_reason": cant_decide_reason,
        "approvals": approvals,
        "latest_approval": latest_approval,
        "transfer_record": transfer_record,
        "audit_logs": audit_logs,
        "is_dean": is_dean,
        "is_chief_warden": is_cw,
        "is_warden": is_w,
        "active_nav": "exchange_approvals",
    }
    return render(request, "exchange/transfer_approval_detail.html", context)


@login_required
@require_POST
def exchange_vacant_transfer_approval_decide_view(request, pk):
    """Handle authority decision (Approve & Execute / Reject) on a vacant-bed transfer."""
    user = request.user
    is_w = getattr(user, "is_warden_role", False)
    is_cw = getattr(user, "is_chief_warden_role", False)

    if not (is_w or is_cw):
        raise PermissionDenied("You do not have authority to decide transfer requests.")

    decision = request.POST.get("decision", "").strip().lower()
    remarks = request.POST.get("remarks", "").strip()

    if decision not in ("approved", "rejected"):
        messages.error(request, "Invalid decision value.")
        return redirect("exchange:transfer_approval_detail", pk=pk)

    if decision == "rejected" and not remarks:
        messages.error(request, "Remarks are mandatory when rejecting a transfer request.")
        return redirect("exchange:transfer_approval_detail", pk=pk)

    try:
        if decision == "approved":
            approval, transfer_record = approve_and_execute_vacant_transfer(
                request_id=pk,
                actor=user,
                remarks=remarks,
                ip_address=request.META.get("REMOTE_ADDR"),
            )
            messages.success(
                request,
                f"Transfer request approved and executed successfully. "
                f"Student {transfer_record.student.full_name} is now allocated to {transfer_record.destination_hostel_name}, "
                f"Room {transfer_record.destination_room_number}, Bed {transfer_record.destination_bed_label}.",
            )
        else:
            approval, req = reject_vacant_transfer(
                request_id=pk,
                actor=user,
                remarks=remarks,
                ip_address=request.META.get("REMOTE_ADDR"),
            )
            messages.success(
                request,
                f"Transfer request for {req.student.full_name} has been rejected. Student's current room allocation is unchanged.",
            )
    except ValidationError as exc:
        for msg in _validation_messages(exc):
            messages.error(request, msg)
    except PermissionDenied as exc:
        messages.error(request, str(exc))

    return redirect("exchange:transfer_approval_detail", pk=pk)


@login_required
def transfer_letter_view(request, pk):
    """
    Render or download the official RoomLoop Accommodation Transfer Order / Confirmation Letter.
    Generates genuine PDF-1.4 binary when format=pdf is requested.
    Accessible by:
    - The transferred student.
    - Wardens, Chief Wardens, Deans, and Hostel Administrators of the institution.
    """
    user = request.user
    transfer_record = (
        TransferRecord.objects.filter(Q(id=pk) | Q(exchange_request_id=pk))
        .select_related(
            "student",
            "institution",
            "approval__authority_user",
            "previous_room__floor__block__hostel",
            "previous_bed",
            "new_room__floor__block__hostel",
            "new_bed",
            "approved_by",
            "proposal",
            "exchange_request",
        )
        .first()
    )
    if not transfer_record:
        raise Http404("Transfer record not found.")

    is_owner = (user.id == transfer_record.student_id)
    is_staff = (
        user.institution_id == transfer_record.institution_id
        and (
            getattr(user, "is_warden_role", False)
            or getattr(user, "is_chief_warden_role", False)
            or getattr(user, "is_dean_role", False)
            or getattr(user, "is_hostel_admin_role", False)
        )
    )

    if not (is_owner or is_staff):
        raise PermissionDenied("You do not have permission to view this transfer document.")

    download_format = (request.GET.get("format") or request.GET.get("download") or "").strip().lower()

    if download_format == "pdf":
        from .documents import generate_transfer_letter_pdf

        pdf_bytes = generate_transfer_letter_pdf(transfer_record)
        safe_reg = getattr(transfer_record.student, "registration_number", "student") or "student"
        response = HttpResponse(pdf_bytes, content_type="application/pdf")
        response["Content-Disposition"] = f'attachment; filename="transfer_order_{safe_reg}_{str(transfer_record.id)[:8]}.pdf"'
        return response

    context = {
        "transfer": transfer_record,
        "student": transfer_record.student,
        "institution": transfer_record.institution,
        "approval": transfer_record.approval,
        "now": timezone.now(),
    }

    response = render(request, "exchange/transfer_letter.html", context)
    if download_format in ("html", "download", "1", "true"):
        safe_reg = getattr(transfer_record.student, "registration_number", "student") or "student"
        response["Content-Disposition"] = f'attachment; filename="transfer_letter_{safe_reg}.html"'
    return response


@login_required
def exchange_my_transfers_view(request):
    """
    List completed room transfers and downloadable official transfer orders.
    - Students see their own completed transfers.
    - Wardens, Chief Wardens, Deans see institution-wide completed transfers.
    """
    user = request.user
    is_student = getattr(user, "is_student_role", False)
    is_staff = (
        getattr(user, "is_warden_role", False)
        or getattr(user, "is_chief_warden_role", False)
        or getattr(user, "is_dean_role", False)
        or getattr(user, "is_hostel_admin_role", False)
    )

    if is_student:
        transfers_qs = TransferRecord.objects.filter(student=user)
    elif is_staff:
        transfers_qs = TransferRecord.objects.filter(institution=user.institution)
    else:
        raise PermissionDenied("You do not have access to transfer records.")

    search_query = request.GET.get("q", "").strip()
    if search_query:
        transfers_qs = transfers_qs.filter(
            Q(student__first_name__icontains=search_query)
            | Q(student__last_name__icontains=search_query)
            | Q(student__registration_number__icontains=search_query)
            | Q(source_hostel_name__icontains=search_query)
            | Q(destination_hostel_name__icontains=search_query)
            | Q(source_room_number__icontains=search_query)
            | Q(destination_room_number__icontains=search_query)
        )

    transfers = list(
        transfers_qs.select_related(
            "student",
            "institution",
            "approval__authority_user",
            "previous_room__floor__block__hostel",
            "previous_bed",
            "new_room__floor__block__hostel",
            "new_bed",
            "approved_by",
            "proposal",
            "exchange_request",
        ).order_by("-transferred_at")
    )

    context = {
        "transfers": transfers,
        "is_student": is_student,
        "is_staff": is_staff,
        "search_query": search_query,
        "active_nav": "my_transfers",
    }
    return render(request, "exchange/transfer_list.html", context)


_AUDIT_STAFF_ACTIONS = {
    "EXCHANGE_POLICY_UPDATED",
    "EXCHANGE_PROPOSAL_APPROVED",
    "EXCHANGE_PROPOSAL_REJECTED",
    "EXCHANGE_TRANSFER_EXECUTED",
    "VACANT_TRANSFER_EXECUTED",
    "VACANT_TRANSFER_REJECTED",
}


def _uuid_target_ids(entries, target_type):
    values = set()
    for entry in entries:
        if entry.target_type != target_type:
            continue
        try:
            values.add(UUID(entry.target_id))
        except (TypeError, ValueError, AttributeError):
            continue
    return values


def _prepare_report_audit_entries(user, entries):
    """Add privacy-safe labels and only selector-authorized detail links."""
    proposal_ids = _uuid_target_ids(entries, "ExchangeProposal")
    request_ids = _uuid_target_ids(entries, "ExchangeRequest")
    visible_proposal_ids = set()
    if proposal_ids:
        visible_proposal_ids = set(
            get_approvals_queryset(user)
            .filter(id__in=proposal_ids)
            .values_list("id", flat=True)
        )
    visible_request_ids = set()
    if request_ids:
        visible_request_ids = set(
            get_vacant_transfers_queryset(user)
            .filter(id__in=request_ids)
            .values_list("id", flat=True)
        )

    for entry in entries:
        entry.action_label = entry.action.replace("_", " ").title()
        entry.target_reference = f"{entry.target_type} #{entry.target_id[:8]}"
        if entry.acting_user_id is None:
            entry.actor_label = "System workflow"
        elif entry.action in _AUDIT_STAFF_ACTIONS:
            entry.actor_label = entry.acting_user.full_name
        else:
            entry.actor_label = "Workflow participant"

        entry.detail_url = None
        try:
            target_id = UUID(entry.target_id)
        except (TypeError, ValueError, AttributeError):
            continue
        if entry.target_type == "ExchangeProposal" and target_id in visible_proposal_ids:
            entry.detail_url = reverse(
                "exchange:approval_detail",
                kwargs={"pk": target_id},
            )
        elif entry.target_type == "ExchangeRequest" and target_id in visible_request_ids:
            entry.detail_url = reverse(
                "exchange:transfer_approval_detail",
                kwargs={"pk": target_id},
            )


@login_required
@require_GET
def exchange_reports_view(request):
    """P04 M7 read-only exchange reports and scoped audit visibility."""
    started_at = perf_counter()
    user = request.user
    scope = get_exchange_report_scope(user)
    allowed_hostels = get_exchange_report_hostels(user)
    today = timezone.localdate()
    defaults = {
        "start_date": today - timedelta(days=29),
        "end_date": today,
    }

    if request.GET:
        form = ExchangeReportFilterForm(
            request.GET,
            allowed_hostels=allowed_hostels,
        )
    else:
        form = ExchangeReportFilterForm(
            initial=defaults,
            allowed_hostels=allowed_hostels,
        )

    report = None
    audit_page = None
    movement_page = None
    filter_query = ""
    active_hostel = None

    form_is_valid = form.is_valid() if form.is_bound else True
    if form_is_valid:
        start_date = (
            form.cleaned_data["start_date"] if form.is_bound else defaults["start_date"]
        )
        end_date = (
            form.cleaned_data["end_date"] if form.is_bound else defaults["end_date"]
        )
        active_hostel = form.cleaned_data.get("hostel") if form.is_bound else None
        window = make_report_window(start_date, end_date)
        hostel_id = active_hostel.id if active_hostel else None
        report = build_exchange_report(
            user=user,
            window=window,
            hostel_id=hostel_id,
        )

        audit_queryset = get_exchange_audit_queryset(
            user=user,
            window=window,
            hostel_id=hostel_id,
        )
        audit_page = Paginator(audit_queryset, 12).get_page(
            request.GET.get("audit_page")
        )
        _prepare_report_audit_entries(user, list(audit_page.object_list))

        movement_queryset = get_report_transfer_queryset(
            user=user,
            window=window,
            hostel_id=hostel_id,
        )
        movement_page = Paginator(movement_queryset, 10).get_page(
            request.GET.get("movement_page")
        )

        filter_parameters = request.GET.copy()
        filter_parameters["start_date"] = start_date.isoformat()
        filter_parameters["end_date"] = end_date.isoformat()
        if active_hostel:
            filter_parameters["hostel"] = str(active_hostel.id)
        else:
            filter_parameters.pop("hostel", None)
        filter_parameters.pop("audit_page", None)
        filter_parameters.pop("movement_page", None)
        filter_query = filter_parameters.urlencode()

    elapsed_ms = (perf_counter() - started_at) * 1000
    response = render(
        request,
        "exchange/reports.html",
        {
            "active_nav": "exchange_reports",
            "page_title": "Reports & Analytics",
            "scope": scope,
            "form": form,
            "report": report,
            "audit_page": audit_page,
            "movement_page": movement_page,
            "active_hostel": active_hostel,
            "filter_query": filter_query,
            "report_elapsed_ms": elapsed_ms,
        },
    )
    response["Server-Timing"] = f"exchange-report;dur={elapsed_ms:.2f}"
    return response
