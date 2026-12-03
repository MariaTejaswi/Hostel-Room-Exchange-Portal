"""
Centralized Role and Permission Authorization Rules for RoomLoop.

Defines business authority boundaries for the six system roles:
1. Student
2. Warden
3. Chief Warden
4. Hostel Administrator
5. Dean of Student Welfare
6. System Administrator

Key Rules:
- Infrastructure Mutation: Dean and Hostel Administrator ONLY.
  Chief Warden retains oversight, metrics, and escalation responsibility WITHOUT infrastructure mutation.
- Operational Bed Allocation & Release: Destination Warden (routine) and Chief Warden (escalations).
  Hostel Administrator is DENIED routine allocations; emergency relocation is deferred to a dedicated workflow.
  Dean of Student Welfare and System Administrator are STRICTLY FORBIDDEN from allocating or releasing beds.
  Generic is_superuser or is_staff flags DO NOT grant business allocation or infrastructure authority.
"""

import logging
from apps.accounts.models import User
from apps.hostels.models import Hostel, Bed, StudentOccupancy, WardenAssignment

logger = logging.getLogger(__name__)


def can_manage_infrastructure(user: User) -> bool:
    """
    Check if user is authorized to create, configure, or edit hostel infrastructure.
    Authorized: Dean of Student Welfare, Hostel Administrator.
    Forbidden: Chief Warden (oversight/escalation only, no infrastructure mutation),
               Student, Warden (routine only), System Administrator (technical only).
    Note: Neither is_superuser nor is_staff grants infrastructure mutation authority.
    """
    if not user.is_authenticated:
        return False

    # Block accounts whose business role explicitly prohibits infrastructure mutation
    if user.is_sysadmin_role or user.is_student_role or user.is_warden_role or user.is_chief_warden_role:
        return False

    return user.is_dean_role or user.is_hostel_admin_role


def can_edit_hostel(user: User, hostel: Hostel) -> bool:
    """
    Check if user can edit a specific hostel.
    Authorized: Dean of Student Welfare, Hostel Administrator.
    Forbidden: Chief Warden, Warden, Student, System Administrator.
    Must belong to the same institution.
    """
    if not can_manage_infrastructure(user):
        return False
    if user.institution and hostel.institution_id != user.institution.id:
        return False
    return True


def can_manage_rooms(user: User, hostel: Hostel | None = None) -> bool:
    """
    Check if user can add or edit rooms in a hostel.
    Authorized: Dean of Student Welfare, Hostel Administrator.
    Forbidden: Chief Warden, Warden, Student, System Administrator.
    """
    if not can_manage_infrastructure(user):
        return False
    if hostel and user.institution and hostel.institution_id != user.institution.id:
        return False
    return True


def can_assign_occupancy(user: User, bed: Bed | None = None) -> bool:
    """
    Check if user can allocate a student to a bed in the routine allocation workflow.
    
    Authority Boundaries:
    - Warden: Authorized ONLY for beds in their assigned hostels (routine allocation).
    - Chief Warden: Authorized for institutional escalations and exceptions.
    - Hostel Administrator: STRICTLY DENIED routine allocations. Emergency relocation
      with mandatory audit & justification is deferred. Generic endpoints cannot be used.
    - Dean of Student Welfare: STRICTLY FORBIDDEN (Executive policy & infrastructure only).
      Cannot gain allocation authority through is_superuser or is_staff.
    - System Administrator: STRICTLY FORBIDDEN (Technical administration only).
      Cannot gain allocation authority through is_superuser or is_staff.
    - Student: STRICTLY FORBIDDEN.
    """
    if not user.is_authenticated:
        return False

    # Explicitly forbidden roles
    if (
        user.is_dean_role
        or user.is_sysadmin_role
        or user.is_student_role
        or user.is_hostel_admin_role
    ):
        return False

    # Allocation authority strictly requires operational staff role (Warden or Chief Warden).
    # Generic superusers or staff without operational role cannot allocate beds.
    if not (user.is_warden_role or user.is_chief_warden_role):
        return False

    # Chief Warden has institutional escalation authority
    if user.is_chief_warden_role:
        if bed and user.institution:
            return bed.room.floor.block.hostel.institution_id == user.institution.id
        return True

    # Warden has routine allocation authority ONLY within assigned hostels
    if user.is_warden_role:
        if bed is not None:
            hostel = bed.room.floor.block.hostel
            return WardenAssignment.objects.filter(warden=user, hostel=hostel).exists()
        # General permission check: warden must have at least one assigned hostel
        return WardenAssignment.objects.filter(warden=user).exists()

    return False


def can_release_occupancy(user: User, occupancy: StudentOccupancy | None = None) -> bool:
    """
    Check if user can release an active student occupancy in routine workflow.
    
    Authority Boundaries:
    - Warden: Authorized ONLY within assigned hostels.
    - Chief Warden: Authorized for institutional escalations/exceptions.
    - Hostel Administrator: STRICTLY DENIED routine releases. Emergency relocation deferred.
    - Dean of Student Welfare: STRICTLY FORBIDDEN. Cannot gain authority through superuser/staff flags.
    - System Administrator: STRICTLY FORBIDDEN. Cannot gain authority through superuser/staff flags.
    - Student: STRICTLY FORBIDDEN.
    """
    if not user.is_authenticated:
        return False

    if (
        user.is_dean_role
        or user.is_sysadmin_role
        or user.is_student_role
        or user.is_hostel_admin_role
    ):
        return False

    if not (user.is_warden_role or user.is_chief_warden_role):
        return False

    if user.is_chief_warden_role:
        if occupancy and user.institution:
            return occupancy.institution_id == user.institution.id
        return True

    if user.is_warden_role:
        if occupancy is not None:
            hostel = occupancy.bed.room.floor.block.hostel
            return WardenAssignment.objects.filter(warden=user, hostel=hostel).exists()
        return WardenAssignment.objects.filter(warden=user).exists()

    return False


def can_update_bed_status(user: User, bed: Bed | None = None) -> bool:
    """
    Check if user can change bed operational status (e.g. Under Maintenance, In Service).
    Authorized: Dean, Hostel Administrator, assigned Warden.
    Forbidden: Chief Warden (no infrastructure mutation), Student, System Administrator.
    """
    if not user.is_authenticated:
        return False

    if user.is_student_role or user.is_sysadmin_role or user.is_chief_warden_role:
        return False

    if user.is_dean_role or user.is_hostel_admin_role:
        if bed and user.institution:
            return bed.room.floor.block.hostel.institution_id == user.institution.id
        return True

    if user.is_warden_role:
        if bed is not None:
            hostel = bed.room.floor.block.hostel
            return WardenAssignment.objects.filter(warden=user, hostel=hostel).exists()
        return WardenAssignment.objects.filter(warden=user).exists()

    return False


def can_view_occupancy_roster(user: User) -> bool:
    """
    Check if user can view the occupancy roster.
    Authorized: Staff roles (Warden, Chief Warden, Hostel Admin, Dean, Sysadmin for audit).
    Forbidden: Student (students can only see their own occupancy).
    """
    if not user.is_authenticated:
        return False
    return not user.is_student_role


def can_manage_student_accounts(user: User) -> bool:
    """
    Check if user is authorized to create, import, edit administrative details,
    activate/deactivate student accounts, or initiate password reset for students.
    Authorized: System Administrator with institution context ONLY.
    Forbidden: Student, Warden, Chief Warden, Hostel Administrator, Dean of Student Welfare.
    Note: Generic is_staff or is_superuser flags do NOT bypass this business role requirement.
    """
    if not user.is_authenticated or not getattr(user, "institution", None):
        return False

    # Block non-sysadmin roles explicitly
    if (
        user.is_student_role
        or user.is_warden_role
        or user.is_chief_warden_role
        or user.is_hostel_admin_role
        or user.is_dean_role
    ):
        return False

    return user.is_sysadmin_role


def can_verify_residential_eligibility(user: User) -> bool:
    """
    Check if user is authorized to review pending residential claims and establish
    authoritative residential eligibility (Boys' / Girls' hostel eligibility).
    Authorized: Hostel Administrator with institution context ONLY.
    Forbidden: System Administrator, Student, Warden, Chief Warden, Dean of Student Welfare.
    Note: Generic is_staff or is_superuser flags do NOT bypass this business role requirement.
    """
    if not user.is_authenticated or not getattr(user, "institution", None):
        return False

    # Block non-hostel-admin roles explicitly
    if (
        user.is_student_role
        or user.is_warden_role
        or user.is_chief_warden_role
        or user.is_dean_role
        or user.is_sysadmin_role
    ):
        return False

    return user.is_hostel_admin_role


def get_student_authoritative_hostel(student: User) -> Hostel | None:
    """
    Resolve a student's authoritative hostel exclusively from their active occupancy.
    Never infers hostel scope from requested destination beds or unverified claims.
    """
    if not student or not getattr(student, "pk", None):
        return None
    occ = (
        StudentOccupancy.objects.filter(
            student_id=student.pk,
            status=StudentOccupancy.OccupancyStatus.ACTIVE,
        )
        .select_related("bed__room__floor__block__hostel")
        .first()
    )
    if occ:
        return occ.bed.room.floor.block.hostel
    return None


def can_edit_student_fee_disciplinary(actor: User, student: User) -> tuple[bool, str]:
    """
    Determine whether `actor` may edit `student`'s outstanding fee or disciplinary hold.

    Authority Rules:
    - Students cannot edit their own fee or disciplinary status.
    - Dean, Chief Warden, and Hostel Administrator do NOT hold fee/hold edit authority.
    - Allocated students: ONLY an assigned Warden of the student's actively allocated
      hostel may edit. (Never inferred from a requested destination bed.)
    - Unallocated students: No pre-allocation hostel assignment exists, so maintenance
      remains with the existing student-management authority (System Administrator)
      until a valid hostel allocation exists.
    - Strictly institution-scoped.
    """
    if not actor or not actor.is_authenticated or not getattr(actor, "institution_id", None):
        return False, "Authentication with institutional context is required."
    if not actor.is_active:
        return False, "Inactive user accounts cannot perform updates."
    if not student or not getattr(student, "pk", None):
        return False, "Target student account was not found."
    if actor.institution_id != student.institution_id:
        return False, "You cannot manage students belonging to another institution."
    if not student.is_student_role:
        return False, "Fee and disciplinary eligibility applies only to Student accounts."
    if actor.pk == student.pk or actor.is_student_role:
        return False, "Students cannot edit their own fee amount or disciplinary hold."

    if actor.is_dean_role or actor.is_chief_warden_role or actor.is_hostel_admin_role:
        return (
            False,
            "Your role does not have permission to edit student fee or disciplinary status.",
        )

    active_hostel = get_student_authoritative_hostel(student)
    if active_hostel is not None:
        if actor.is_warden_role:
            from apps.hostels.selectors import get_warden_assigned_hostel_ids

            if active_hostel.id in get_warden_assigned_hostel_ids(actor):
                return True, ""
            return (
                False,
                f"You are not assigned to supervise '{active_hostel.name}'.",
            )
        if actor.is_sysadmin_role:
            return (
                False,
                "This student holds an active hostel allocation and must be updated by their assigned Hostel Warden.",
            )
        return False, "You are not authorized to update student fee or disciplinary status."

    # Student is currently unallocated; retain maintenance with existing student-management authority.
    if actor.is_warden_role:
        return (
            False,
            "This student has no active hostel allocation; Wardens may only update residents allocated to their assigned hostels.",
        )
    if can_manage_student_accounts(actor):
        return True, ""
    return False, "You are not authorized to update unallocated student fee or disciplinary status."


def can_view_student_eligibility_staff(actor: User, student: User) -> tuple[bool, str]:
    """
    Check if a staff authority may view a student's detailed staff profile (including
    disciplinary hold references).
    """
    if not actor or not actor.is_authenticated or not getattr(actor, "institution_id", None):
        return False, "Authentication with institutional context is required."
    if not student or actor.institution_id != student.institution_id:
        return False, "You cannot view student records from another institution."
    if not student.is_student_role or actor.is_student_role:
        return False, "Access restricted to authorized staff."

    if (
        actor.is_dean_role
        or actor.is_chief_warden_role
        or actor.is_hostel_admin_role
        or can_manage_student_accounts(actor)
    ):
        return True, ""

    if actor.is_warden_role:
        active_hostel = get_student_authoritative_hostel(student)
        if active_hostel is not None:
            from apps.hostels.selectors import get_warden_assigned_hostel_ids

            if active_hostel.id in get_warden_assigned_hostel_ids(actor):
                return True, ""
        return (
            False,
            "Wardens may only inspect students actively allocated to their assigned hostels.",
        )

    return False, "Access restricted to authorized staff."


def can_view_dean_eligibility_oversight(actor: User) -> bool:
    """
    Check whether actor may access the institution-wide read-only Dean eligibility audit screen.
    """
    if not actor or not actor.is_authenticated or not getattr(actor, "institution_id", None):
        return False
    return actor.is_dean_role
