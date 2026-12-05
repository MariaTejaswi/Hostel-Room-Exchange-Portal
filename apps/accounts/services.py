import logging
import csv
import io
import uuid
from decimal import Decimal, InvalidOperation
from django.db import transaction
from django.contrib.auth.models import Group
from django.core.exceptions import ValidationError, PermissionDenied
from django.core.validators import validate_email
from django.contrib.auth.tokens import default_token_generator
from django.urls import reverse
from django.utils import timezone
from django.utils.http import urlsafe_base64_encode, urlsafe_base64_decode
from django.utils.encoding import force_bytes, force_str
from django.contrib.auth.password_validation import validate_password
from django.core.mail import send_mail
from django.conf import settings
from apps.core.models import AuditLog, Institution
from apps.hostels.models import Hostel
from .models import StudentEligibilityAuditLog, User, EligibilityVerificationRecord
from .permissions import (
    can_edit_student_fee_disciplinary,
    can_manage_student_accounts,
    can_verify_residential_eligibility,
    get_student_authoritative_hostel,
)

logger = logging.getLogger(__name__)

# Standard Role Names
ROLE_STUDENT = "Student"
ROLE_WARDEN = "Warden"
ROLE_CHIEF_WARDEN = "Chief Warden"
ROLE_HOSTEL_ADMIN = "Hostel Administrator"
ROLE_DEAN = "Dean of Student Welfare"
ROLE_SYSADMIN = "System Administrator"

ALL_ROLES = [
    ROLE_STUDENT,
    ROLE_WARDEN,
    ROLE_CHIEF_WARDEN,
    ROLE_HOSTEL_ADMIN,
    ROLE_DEAN,
    ROLE_SYSADMIN,
]

DEFAULT_STUDENT_PASSWORD = "RoomLoop2026!"


def _normalize_academic_year(year_val: str) -> str:
    """Normalize freeform or abbreviation strings to User.AcademicYear choices."""
    if not year_val:
        return ""
    y = year_val.strip().lower()
    mapping = {
        "1": User.AcademicYear.YEAR_1,
        "1st": User.AcademicYear.YEAR_1,
        "1st year": User.AcademicYear.YEAR_1,
        "first_year": User.AcademicYear.YEAR_1,
        "first year": User.AcademicYear.YEAR_1,
        "year 1": User.AcademicYear.YEAR_1,
        "year_1": User.AcademicYear.YEAR_1,
        "2": User.AcademicYear.YEAR_2,
        "2nd": User.AcademicYear.YEAR_2,
        "2nd year": User.AcademicYear.YEAR_2,
        "second_year": User.AcademicYear.YEAR_2,
        "second year": User.AcademicYear.YEAR_2,
        "year 2": User.AcademicYear.YEAR_2,
        "year_2": User.AcademicYear.YEAR_2,
        "3": User.AcademicYear.YEAR_3,
        "3rd": User.AcademicYear.YEAR_3,
        "3rd year": User.AcademicYear.YEAR_3,
        "third_year": User.AcademicYear.YEAR_3,
        "third year": User.AcademicYear.YEAR_3,
        "year 3": User.AcademicYear.YEAR_3,
        "year_3": User.AcademicYear.YEAR_3,
        "4": User.AcademicYear.YEAR_4,
        "4th": User.AcademicYear.YEAR_4,
        "4th year": User.AcademicYear.YEAR_4,
        "fourth_year": User.AcademicYear.YEAR_4,
        "fourth year": User.AcademicYear.YEAR_4,
        "year 4": User.AcademicYear.YEAR_4,
        "year_4": User.AcademicYear.YEAR_4,
        "5": User.AcademicYear.YEAR_5,
        "5th": User.AcademicYear.YEAR_5,
        "5th year": User.AcademicYear.YEAR_5,
        "fifth_year": User.AcademicYear.YEAR_5,
        "fifth year": User.AcademicYear.YEAR_5,
        "year 5": User.AcademicYear.YEAR_5,
        "year_5": User.AcademicYear.YEAR_5,
        "pg": User.AcademicYear.POSTGRAD,
        "postgrad": User.AcademicYear.POSTGRAD,
        "post-graduate": User.AcademicYear.POSTGRAD,
        "postgraduate": User.AcademicYear.POSTGRAD,
        "mtech": User.AcademicYear.POSTGRAD,
        "m.tech": User.AcademicYear.POSTGRAD,
        "msc": User.AcademicYear.POSTGRAD,
        "m.sc": User.AcademicYear.POSTGRAD,
        "research": User.AcademicYear.RESEARCH,
        "research scholar": User.AcademicYear.RESEARCH,
        "research_scholar": User.AcademicYear.RESEARCH,
        "phd": User.AcademicYear.RESEARCH,
        "ph.d": User.AcademicYear.RESEARCH,
        "other": User.AcademicYear.OTHER,
    }
    if y in mapping:
        return mapping[y]
    if year_val in User.AcademicYear.values:
        return year_val
    return User.AcademicYear.OTHER


def ensure_roles_exist():
    """Ensure all core Django groups exist."""
    groups = {}
    for role_name in ALL_ROLES:
        group, _ = Group.objects.get_or_create(name=role_name)
        groups[role_name] = group
    return groups


@transaction.atomic
def create_user_with_role(
    *,
    email: str,
    full_name: str,
    role_name: str,
    institution: Institution | None = None,
    password: str | None = None,
    registration_number: str | None = None,
    phone_number: str = "",
    residential_eligibility: str = User.ResidentialEligibility.UNVERIFIED,
    is_staff: bool = False,
    acting_user: User | None = None,
    ip_address: str | None = None,
) -> User:
    """Create a user, assign them to their designated Group, and record an audit log."""
    email = email.strip().lower()
    if role_name not in ALL_ROLES:
        raise ValueError(f"Invalid role name: {role_name}")

    if role_name == ROLE_STUDENT and not registration_number:
        raise ValueError("Students must have a registration number.")

    user = User(
        email=email,
        full_name=full_name.strip(),
        institution=institution,
        registration_number=registration_number.strip().upper() if registration_number else None,
        phone_number=phone_number.strip(),
        residential_eligibility=residential_eligibility,
        is_staff=is_staff or role_name in (ROLE_SYSADMIN, ROLE_HOSTEL_ADMIN),
    )
    if password:
        user.set_password(password)
    else:
        user.set_unusable_password()

    user.full_clean()
    user.save()

    # Assign group
    group, _ = Group.objects.get_or_create(name=role_name)
    user.groups.add(group)

    # Audit log
    AuditLog.objects.create(
        acting_user=acting_user,
        institution=institution,
        action="USER_CREATED",
        target_type="User",
        target_id=str(user.id),
        change_summary=f"Created user {user.email} with role {role_name}",
        ip_address=ip_address,
    )

    return user


def _parse_fee_amount(raw_value) -> Decimal:
    """Validate and normalize a non-negative 2-decimal fee amount without silent defaults."""
    if raw_value is None or (isinstance(raw_value, str) and not raw_value.strip()):
        raise ValidationError({"outstanding_fee_amount": "Outstanding fee amount must be explicitly entered (enter 0.00 for no dues)."})

    raw_str = str(raw_value).strip()
    try:
        dec = Decimal(raw_str)
    except (InvalidOperation, ValueError, TypeError):
        raise ValidationError({"outstanding_fee_amount": f"Invalid fee amount '{raw_value}'. Provide a valid non-negative decimal."})

    if not dec.is_finite():
        raise ValidationError({"outstanding_fee_amount": "Fee amount must be a finite number."})
    if dec < Decimal("0.00"):
        raise ValidationError({"outstanding_fee_amount": "Outstanding fee amount cannot be negative."})

    exponent = dec.as_tuple().exponent
    if isinstance(exponent, int) and exponent < -2:
        raise ValidationError({"outstanding_fee_amount": "Fee amount cannot have more than 2 decimal places."})

    return dec.quantize(Decimal("0.01"))


def _parse_disciplinary_hold(raw_value) -> bool:
    """Validate explicit disciplinary hold status without silent defaults."""
    if isinstance(raw_value, bool):
        return raw_value
    if raw_value is None or (isinstance(raw_value, str) and not raw_value.strip()):
        raise ValidationError({"disciplinary_hold_active": "Disciplinary hold status must be explicitly set to Active or Inactive."})

    norm = str(raw_value).strip().lower()
    if norm in ("active", "true", "yes", "1"):
        return True
    if norm in ("inactive", "false", "no", "0"):
        return False
    raise ValidationError({"disciplinary_hold_active": f"Invalid disciplinary hold status '{raw_value}'. Expected 'active' or 'inactive'."})


def _validate_fee_and_disciplinary_inputs(
    *,
    outstanding_fee_amount,
    disciplinary_hold_active,
    disciplinary_hold_reason: str = "",
) -> tuple[Decimal, bool, str]:
    """Validate fee amount, hold flag, and mandatory hold reason when active."""
    fee_amount = _parse_fee_amount(outstanding_fee_amount)
    hold_active = _parse_disciplinary_hold(disciplinary_hold_active)
    reason_clean = (disciplinary_hold_reason or "").strip()

    if hold_active and not reason_clean:
        raise ValidationError({
            "disciplinary_hold_reason": "A disciplinary reason or reference is required when activating a disciplinary hold."
        })
    if not hold_active:
        reason_clean = ""

    return fee_amount, hold_active, reason_clean


def _format_fee_audit_value(amount: Decimal | None) -> str:
    if amount is None:
        return "uninitialized"
    return f"{Decimal(amount):.2f}"


def _format_hold_audit_value(hold_active: bool | None) -> str:
    if hold_active is None:
        return "uninitialized"
    return "Active" if hold_active else "Inactive"


def _record_eligibility_audit(
    *,
    student: User,
    institution: Institution,
    hostel: Hostel | None,
    field_changed: str,
    previous_value: str,
    new_value: str,
    change_reason: str,
    acting_user: User | None,
    acting_role: str,
    source: str,
    batch_id=None,
    ip_address: str | None = None,
    timestamp=None,
) -> StudentEligibilityAuditLog:
    """Create one immutable eligibility audit entry capturing historical actor identity and role."""
    timestamp = timestamp or timezone.now()
    return StudentEligibilityAuditLog.objects.create(
        student=student,
        institution=institution,
        hostel=hostel,
        field_changed=field_changed,
        previous_value=previous_value,
        new_value=new_value,
        change_reason=change_reason.strip(),
        acting_user=acting_user,
        acting_user_name=acting_user.full_name if acting_user else "System Initialization",
        acting_user_email=acting_user.email if acting_user else "",
        acting_role=acting_role,
        source=source,
        batch_id=batch_id,
        ip_address=ip_address,
        timestamp=timestamp,
    )


@transaction.atomic
def create_student_account(
    *,
    acting_user: User,
    full_name: str,
    registration_number: str,
    email: str,
    department: str = "",
    program: str = "",
    academic_year: str = "",
    phone_number: str = "",
    claimed_residential_category: str = User.ClaimedResidentialCategory.UNSPECIFIED,
    outstanding_fee_amount=None,
    disciplinary_hold_active=None,
    disciplinary_hold_reason: str = "",
    audit_source: str = StudentEligibilityAuditLog.Source.STUDENT_CREATION,
    batch_id=None,
    ip_address: str | None = None,
) -> User:
    """
    Create a new student account scoped to the acting System Administrator's institution.
    Requires explicit outstanding_fee_amount and disciplinary_hold_active values.
    """
    if not can_manage_student_accounts(acting_user):
        raise PermissionDenied("Only authorized System Administrators can create student accounts.")

    institution = acting_user.institution
    if not institution:
        raise ValidationError("System Administrator must be associated with an institution to manage student accounts.")

    full_name = full_name.strip()
    if len(full_name) < 2:
        raise ValidationError({"full_name": "Full name must be at least 2 characters long."})

    email = email.strip().lower()
    try:
        validate_email(email)
    except ValidationError:
        raise ValidationError({"email": "Enter a valid email address."})

    registration_number = registration_number.strip().upper()
    if not registration_number:
        raise ValidationError({"registration_number": "Registration number is required for students."})

    # Validate required explicit fee & disciplinary inputs before creating user
    fee_amount, hold_active, hold_reason = _validate_fee_and_disciplinary_inputs(
        outstanding_fee_amount=outstanding_fee_amount,
        disciplinary_hold_active=disciplinary_hold_active,
        disciplinary_hold_reason=disciplinary_hold_reason,
    )

    # Uniqueness checks
    if User.objects.filter(email=email).exists():
        raise ValidationError({"email": "An account with this email address already exists."})

    if User.objects.filter(institution=institution, registration_number=registration_number).exists():
        raise ValidationError({"registration_number": "A student with this registration number already exists in your institution."})

    # Normalize academic year
    academic_year = _normalize_academic_year(academic_year)

    # Validate claimed residential category choice if provided
    if claimed_residential_category and claimed_residential_category not in User.ClaimedResidentialCategory.values:
        claimed_residential_category = User.ClaimedResidentialCategory.UNSPECIFIED

    now = timezone.now()
    user = User(
        email=email,
        full_name=full_name,
        institution=institution,
        registration_number=registration_number,
        department=department.strip(),
        program=program.strip(),
        academic_year=academic_year,
        phone_number=phone_number.strip(),
        claimed_residential_category=claimed_residential_category,
        residential_eligibility=User.ResidentialEligibility.UNVERIFIED,
        outstanding_fee_amount=fee_amount,
        disciplinary_hold_active=hold_active,
        disciplinary_hold_reason=hold_reason,
        eligibility_status_updated_at=now,
        eligibility_status_updated_by=acting_user,
        eligibility_version=1,
        is_staff=False,
        is_superuser=False,
        account_status=User.AccountStatus.ACTIVE,
        is_active=True,
    )
    user.set_password(DEFAULT_STUDENT_PASSWORD)
    user.full_clean()
    user.save()

    # Assign to Student group
    group, _ = Group.objects.get_or_create(name=ROLE_STUDENT)
    user.groups.add(group)

    actor_role = acting_user.primary_role
    source_note = (
        "Initial student provisioning via CSV import."
        if audit_source == StudentEligibilityAuditLog.Source.CSV_IMPORT
        else "Initial student account provisioning."
    )
    _record_eligibility_audit(
        student=user,
        institution=institution,
        hostel=None,
        field_changed=StudentEligibilityAuditLog.FieldChanged.OUTSTANDING_FEE_AMOUNT,
        previous_value="uninitialized",
        new_value=_format_fee_audit_value(fee_amount),
        change_reason=source_note,
        acting_user=acting_user,
        acting_role=actor_role,
        source=audit_source,
        batch_id=batch_id,
        ip_address=ip_address,
        timestamp=now,
    )
    _record_eligibility_audit(
        student=user,
        institution=institution,
        hostel=None,
        field_changed=StudentEligibilityAuditLog.FieldChanged.DISCIPLINARY_HOLD_ACTIVE,
        previous_value="uninitialized",
        new_value=_format_hold_audit_value(hold_active),
        change_reason=source_note,
        acting_user=acting_user,
        acting_role=actor_role,
        source=audit_source,
        batch_id=batch_id,
        ip_address=ip_address,
        timestamp=now,
    )
    if hold_active and hold_reason:
        _record_eligibility_audit(
            student=user,
            institution=institution,
            hostel=None,
            field_changed=StudentEligibilityAuditLog.FieldChanged.DISCIPLINARY_HOLD_REASON,
            previous_value="",
            new_value="[Recorded in restricted staff audit]",
            change_reason=hold_reason,
            acting_user=acting_user,
            acting_role=actor_role,
            source=audit_source,
            batch_id=batch_id,
            ip_address=ip_address,
            timestamp=now,
        )

    # Log creation event in AuditLog without leaking confidential disciplinary narrative
    AuditLog.objects.create(
        acting_user=acting_user,
        institution=institution,
        action="STUDENT_CREATED",
        target_type="User",
        target_id=str(user.id),
        change_summary=(
            f"Created student account {user.full_name} ({user.email}, Reg: {user.registration_number}, "
            f"Dept: '{user.department or 'N/A'}', Claimed: '{user.get_claimed_residential_category_display()}', "
            f"Fees: ₹{fee_amount:.2f}, Disciplinary Hold: {'Active' if hold_active else 'Inactive'})"
        ),
        ip_address=ip_address,
    )

    return user


@transaction.atomic
def update_student_account(
    *,
    acting_user: User,
    student: User,
    full_name: str,
    registration_number: str,
    department: str = "",
    program: str = "",
    academic_year: str = "",
    phone_number: str = "",
    claimed_residential_category: str = User.ClaimedResidentialCategory.UNSPECIFIED,
    change_reason: str = "",
    ip_address: str | None = None,
) -> User:
    """
    Safely edit administrative student account fields.
    Does NOT permit promoting role, modifying staff flags, moving institution,
    altering verified eligibility, or mutating occupancy.
    """
    if not can_manage_student_accounts(acting_user):
        raise PermissionDenied("Only authorized System Administrators can edit student accounts.")

    if student.institution_id != acting_user.institution_id:
        raise PermissionDenied("You cannot edit student accounts belonging to another institution.")

    if not student.is_student_role:
        raise ValidationError("Target user is not a Student account.")

    full_name = full_name.strip()
    if len(full_name) < 2:
        raise ValidationError({"full_name": "Full name must be at least 2 characters long."})

    registration_number = registration_number.strip().upper()
    if not registration_number:
        raise ValidationError({"registration_number": "Registration number cannot be empty."})

    # Check registration number uniqueness within institution if changed
    if registration_number != student.registration_number:
        if User.objects.filter(institution=acting_user.institution, registration_number=registration_number).exclude(id=student.id).exists():
            raise ValidationError({"registration_number": "Another student with this registration number already exists in your institution."})

    # Reason required if identity fields (name or reg number) change
    identity_changed = (full_name != student.full_name) or (registration_number != student.registration_number)
    if identity_changed and (not change_reason or len(change_reason.strip()) < 5):
        raise ValidationError({"change_reason": "A documented reason (minimum 5 characters) is required when updating student identity or registration number."})

    academic_year = _normalize_academic_year(academic_year)

    if claimed_residential_category and claimed_residential_category not in User.ClaimedResidentialCategory.values:
        claimed_residential_category = User.ClaimedResidentialCategory.UNSPECIFIED

    changes = []
    if full_name != student.full_name:
        changes.append(f"Name: '{student.full_name}' -> '{full_name}'")
        student.full_name = full_name
    if registration_number != student.registration_number:
        changes.append(f"Reg No: '{student.registration_number}' -> '{registration_number}'")
        student.registration_number = registration_number
    if department.strip() != student.department:
        changes.append(f"Dept: '{student.department}' -> '{department.strip()}'")
        student.department = department.strip()
    if program.strip() != student.program:
        changes.append(f"Program: '{student.program}' -> '{program.strip()}'")
        student.program = program.strip()
    if academic_year != student.academic_year:
        changes.append(f"Year: '{student.academic_year}' -> '{academic_year}'")
        student.academic_year = academic_year
    if phone_number.strip() != student.phone_number:
        changes.append(f"Phone: '{student.phone_number}' -> '{phone_number.strip()}'")
        student.phone_number = phone_number.strip()
    if claimed_residential_category != student.claimed_residential_category:
        changes.append(f"Claimed Category: '{student.claimed_residential_category}' -> '{claimed_residential_category}'")
        student.claimed_residential_category = claimed_residential_category

    student.full_clean()
    student.save()

    if changes:
        reason_suffix = f" (Reason: {change_reason.strip()})" if change_reason else ""
        AuditLog.objects.create(
            acting_user=acting_user,
            institution=acting_user.institution,
            action="STUDENT_UPDATED",
            target_type="User",
            target_id=str(student.id),
            change_summary=f"Updated student {student.email}: {', '.join(changes)}{reason_suffix}",
            ip_address=ip_address,
        )

    return student


@transaction.atomic
def set_student_account_status(
    *,
    acting_user: User,
    student: User,
    is_active: bool,
    reason: str,
    ip_address: str | None = None,
) -> tuple[User, str | None]:
    """
    Activate or deactivate a student account.
    Deactivation blocks future sign-in but preserves all occupancy, request history,
    and audit trails. Warns administrator if active bed allocation exists.
    """
    if not can_manage_student_accounts(acting_user):
        raise PermissionDenied("Only authorized System Administrators can activate or deactivate student accounts.")

    if student.institution_id != acting_user.institution_id:
        raise PermissionDenied("You cannot modify students from another institution.")

    if not student.is_student_role:
        raise ValidationError("Target user is not a Student account.")

    reason = reason.strip()
    if not is_active and len(reason) < 5:
        raise ValidationError({"reason": "A documented reason (minimum 5 characters) is required to deactivate a student account."})

    warning_msg = None
    if not is_active:
        active_occ = student.current_occupancy
        if active_occ:
            hostel = active_occ.bed.room.floor.block.hostel
            warning_msg = (
                f"Notice: Student currently has an active bed allocation in {hostel.name} "
                f"(Room {active_occ.bed.room.room_number}, Bed {active_occ.bed.bed_label}). "
                "Account deactivation prevents login access but does not release the physical bed. "
                "The allocation remains recorded in the hostel roster."
            )
        student.is_active = False
        student.account_status = User.AccountStatus.INACTIVE
        action = "STUDENT_DEACTIVATED"
        summary = f"Deactivated student account {student.email}. Reason: {reason}"
    else:
        student.is_active = True
        student.account_status = User.AccountStatus.ACTIVE
        action = "STUDENT_ACTIVATED"
        summary = f"Reactivated student account {student.email}. Reason: {reason or 'Administrative reactivation'}"

    student.save(update_fields=["is_active", "account_status", "updated_at"])

    AuditLog.objects.create(
        acting_user=acting_user,
        institution=acting_user.institution,
        action=action,
        target_type="User",
        target_id=str(student.id),
        change_summary=summary,
        ip_address=ip_address,
    )

    from apps.exchange.models import Notification
    from apps.exchange.notifications import (
        dispatch_bulk_notifications,
        get_hostel_warden_recipients,
        get_institution_role_recipients,
    )

    active_hostel = get_student_authoritative_hostel(student)
    staff_recipients = get_institution_role_recipients(
        acting_user.institution,
        ["System Administrator"],
        exclude_user_ids={acting_user.id},
    )
    if not is_active and active_hostel is not None:
        staff_recipients.extend(
            get_hostel_warden_recipients(
                acting_user.institution,
                {active_hostel.id},
                exclude_user_ids={acting_user.id},
            )
        )
        staff_recipients.extend(
            get_institution_role_recipients(
                acting_user.institution,
                ["Hostel Administrator"],
                exclude_user_ids={acting_user.id},
            )
        )
    dispatch_bulk_notifications(
        recipients=staff_recipients,
        notification_type=Notification.NotificationType.SYSTEM_ALERT,
        title="Student Account Status Updated",
        message=f"Student account {student.full_name} ({student.email}) was {'reactivated' if is_active else 'deactivated'} by {acting_user.full_name}.",
        related_object_type="User",
        related_object_id=str(student.id),
        dedup_window_seconds=2,
    )

    return student, warning_msg


def initiate_student_password_setup(
    *,
    acting_user: User,
    student: User,
    request=None,
    ip_address: str | None = None,
) -> str:
    """
    Initiate first-time password setup or administrative password reset.
    Compatible with accounts initialized with unusable passwords.
    """
    if not can_manage_student_accounts(acting_user):
        raise PermissionDenied("Only authorized System Administrators can initiate password setups.")

    if student.institution_id != acting_user.institution_id:
        raise PermissionDenied("You cannot initiate password reset for students in another institution.")

    uid = urlsafe_base64_encode(force_bytes(student.pk))
    token = default_token_generator.make_token(student)
    setup_path = f"/accounts/password-setup/{uid}/{token}/"

    setup_url = request.build_absolute_uri(setup_path) if request else setup_path

    subject = "RoomLoop — Set Up Your University Accommodation Password"
    message = (
        f"Hello {student.full_name},\n\n"
        f"Your university student accommodation account has been created on RoomLoop ({student.institution.name if student.institution else 'University Portal'}).\n\n"
        f"Please click the link below to set your account password and complete your registration:\n"
        f"{setup_url}\n\n"
        "This link is uniquely tied to your account and will expire after use.\n\n"
        "Regards,\nRoomLoop Accommodation Office"
    )

    send_mail(
        subject=subject,
        message=message,
        from_email=settings.DEFAULT_FROM_EMAIL if hasattr(settings, "DEFAULT_FROM_EMAIL") else "noreply@roomloop.internal",
        recipient_list=[student.email],
        fail_silently=False,
    )

    AuditLog.objects.create(
        acting_user=acting_user,
        institution=acting_user.institution,
        action="PASSWORD_RESET_INITIATED",
        target_type="User",
        target_id=str(student.id),
        change_summary=f"Initiated password setup for student {student.email}",
        ip_address=ip_address,
    )

    return setup_url


@transaction.atomic
def complete_student_password_setup(
    *,
    token: str,
    new_password: str,
    uidb64: str | None = None,
    student: User | None = None,
    ip_address: str | None = None,
) -> User:
    """
    Validate setup token and set new password on unusable or existing accounts.
    """
    if student is not None:
        user = student
    elif uidb64:
        try:
            uid = force_str(urlsafe_base64_decode(uidb64))
            user = User.objects.get(pk=uid)
        except (TypeError, ValueError, OverflowError, User.DoesNotExist):
            raise ValidationError("Invalid password setup link.")
    else:
        raise ValidationError("Student or uidb64 is required.")

    if not default_token_generator.check_token(user, token):
        raise ValidationError("This password setup link is invalid or has expired. Please request a new link.")

    validate_password(new_password, user)
    user.set_password(new_password)
    user.account_status = User.AccountStatus.ACTIVE
    user.is_active = True
    user.save(update_fields=["password", "account_status", "is_active", "updated_at"])

    AuditLog.objects.create(
        acting_user=user,
        institution=user.institution,
        action="PASSWORD_SET",
        target_type="User",
        target_id=str(user.id),
        change_summary=f"Password successfully established for user {user.email}",
        ip_address=ip_address,
    )

    return user


@transaction.atomic
def verify_student_eligibility(
    *,
    acting_user: User,
    student: User,
    new_eligibility: str,
    reason: str,
    ip_address: str | None = None,
) -> tuple[User, EligibilityVerificationRecord]:
    """
    Authoritative residential eligibility transition performed by Hostel Administrator.
    Validates institution scope, safety conflicts with active occupancies or exchange requests,
    and records immutable verification audit records.
    """
    if not can_verify_residential_eligibility(acting_user):
        raise PermissionDenied("Only authorized Hostel Administrators can verify residential eligibility.")

    if student.institution_id != acting_user.institution_id:
        raise PermissionDenied("You cannot verify students outside your institution.")

    if not student.is_student_role:
        raise ValidationError("Target account is not a student.")

    valid_choices = [
        User.ResidentialEligibility.MALE,
        User.ResidentialEligibility.FEMALE,
        User.ResidentialEligibility.UNVERIFIED,
    ]
    if new_eligibility not in valid_choices:
        raise ValidationError(f"Invalid eligibility option. Allowed: {valid_choices}")

    reason = reason.strip()
    if len(reason) < 5:
        raise ValidationError({"reason": "A documented verification reference or reason (minimum 5 characters) is required."})

    # Safety conflict check 1: Active bed allocation in an opposite-gender hostel
    active_occ = student.current_occupancy
    if active_occ:
        hostel = active_occ.bed.room.floor.block.hostel
        hostel_cat = hostel.resident_category
        if new_eligibility != User.ResidentialEligibility.UNVERIFIED and hostel_cat in [Hostel.ResidentCategory.MALE, Hostel.ResidentCategory.FEMALE]:
            if new_eligibility != hostel_cat:
                raise ValidationError(
                    f"Conflict: Student holds an active bed allocation in '{hostel.name}' ({hostel.get_resident_category_display()}). "
                    f"Changing verified eligibility to '{new_eligibility}' is blocked while this allocation is active. "
                    "The assigned warden must release the current bed before eligibility can be reassigned."
                )

    # Safety conflict check 2: In-flight room exchange requests
    try:
        from apps.exchange.models import ExchangeRequest
        open_requests = ExchangeRequest.objects.filter(
            student=student,
            status__in=[
                ExchangeRequest.Status.OPEN,
                ExchangeRequest.Status.MATCHED,
            ],
        )
        if open_requests.exists():
            raise ValidationError(
                "Conflict: Student has unresolved or pending room exchange requests. "
                "Active exchange requests must be finalized or cancelled before modifying residential eligibility."
            )
    except ImportError:
        pass

    previous_eligibility = student.residential_eligibility
    student.residential_eligibility = new_eligibility
    student.save(update_fields=["residential_eligibility", "updated_at"])

    record = EligibilityVerificationRecord.objects.create(
        student=student,
        institution=acting_user.institution,
        previous_eligibility=previous_eligibility,
        new_eligibility=new_eligibility,
        verifier=acting_user,
        reason=reason,
    )

    AuditLog.objects.create(
        acting_user=acting_user,
        institution=acting_user.institution,
        action="ELIGIBILITY_VERIFIED",
        target_type="User",
        target_id=str(student.id),
        change_summary=(
            f"Verified residential eligibility for {student.full_name} ({student.registration_number}): "
            f"'{previous_eligibility}' -> '{new_eligibility}'. Reference/Reason: {reason}"
        ),
        ip_address=ip_address,
    )

    from apps.exchange.models import Notification
    from apps.exchange.notifications import dispatch_notification

    dispatch_notification(
        recipient=student,
        notification_type=Notification.NotificationType.ELIGIBILITY_ALERT,
        title="Residential Eligibility Updated",
        message=(
            f"Your residential eligibility status has been updated to "
            f"{student.get_residential_eligibility_display()} by {acting_user.full_name}."
        ),
        related_object_type="User",
        related_object_id=str(student.id),
        target_url=reverse("accounts:profile"),
        dedup_window_seconds=2,
    )

    return student, record


def validate_csv_student_import(acting_user: User, file_obj) -> dict:
    """
    Parse and validate a student import CSV without writing changes to the database.
    Returns structured preview statistics and categorized rows.
    """
    if not can_manage_student_accounts(acting_user):
        raise PermissionDenied("Only authorized System Administrators can import student rosters.")

    institution = acting_user.institution
    if not institution:
        raise ValidationError("Actor must be associated with an institution.")

    if file_obj is None:
        raise ValidationError("No file selected.")

    if hasattr(file_obj, "seek"):
        try:
            file_obj.seek(0)
        except (OSError, io.UnsupportedOperation):
            pass

    content = file_obj.read()
    if isinstance(content, bytes):
        if not content or not content.strip():
            raise ValidationError("Uploaded file is empty.")
        if b"\x00" in content:
            raise ValidationError("Unsupported file format. Please upload a valid UTF-8 CSV file.")
        try:
            content = content.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            logger.warning("Rejected non-UTF-8 CSV upload by user_id=%s: %s", acting_user.pk, exc)
            raise ValidationError(
                "Unsupported file encoding. Please upload a valid UTF-8 encoded CSV file."
            ) from exc
    elif isinstance(content, str):
        content = content.lstrip("\ufeff")
        if not content or not content.strip():
            raise ValidationError("Uploaded file is empty.")
    else:
        raise ValidationError("Unsupported file format.")

    rows_iter = enumerate(csv.reader(io.StringIO(content, newline="")), start=1)
    header_row = None
    for _, raw_cells in rows_iter:
        if any(cell.strip() for cell in raw_cells):
            header_row = raw_cells
            break

    if header_row is None:
        raise ValidationError("Uploaded file is empty.")

    header_index_map: dict[str, int] = {}
    for idx, raw_header in enumerate(header_row):
        clean_header = (raw_header or "").replace("\ufeff", "").strip().lower()
        if clean_header and clean_header not in header_index_map:
            header_index_map[clean_header] = idx

    if not header_index_map:
        raise ValidationError("The uploaded CSV file is empty or missing headers.")

    required_fields = [
        "full_name",
        "registration_number",
        "email",
        "outstanding_fee_amount",
        "disciplinary_hold_active",
    ]
    missing_headers = [req for req in required_fields if req not in header_index_map]
    if missing_headers:
        missing_str = ", ".join(missing_headers)
        raise ValidationError(
            f"Missing required headers: {missing_str}. "
            "(Missing required CSV column(s). Required headers: "
            "full_name, registration_number, email, outstanding_fee_amount, disciplinary_hold_active)"
        )

    valid_rows = []
    duplicate_rows = []
    error_rows = []

    seen_emails_in_file = set()
    seen_regs_in_file = set()

    # Pre-fetch existing emails and reg numbers in institution (case-normalized)
    existing_emails = {
        e.strip().lower()
        for e in User.objects.values_list("email", flat=True)
        if e
    }
    existing_regs = {
        r.strip().upper()
        for r in (
            User.objects.filter(institution=institution)
            .exclude(registration_number__isnull=True)
            .exclude(registration_number="")
            .values_list("registration_number", flat=True)
        )
        if r
    }

    data_row_count = 0
    for row_index, raw_cells in rows_iter:
        # Ignore blank or whitespace-only rows cleanly
        if not any(cell.strip() for cell in raw_cells):
            continue

        data_row_count += 1
        if data_row_count > 500:
            raise ValidationError(
                "CSV import is limited to a maximum of 500 student records per upload."
            )

        # Map case-insensitive normalized keys by header column index
        row = {
            col_name: (raw_cells[idx].strip() if idx < len(raw_cells) else "")
            for col_name, idx in header_index_map.items()
        }

        full_name = row.get("full_name", "").strip()
        reg_no = row.get("registration_number", "").strip().upper()
        email = row.get("email", "").strip().lower()
        dept = row.get("department", "").strip()
        program = row.get("program", "").strip()
        year = _normalize_academic_year(row.get("academic_year", ""))
        phone = row.get("phone_number", "").strip()
        raw_claimed = row.get("claimed_residential_category", "").strip().lower()
        raw_fee = row.get("outstanding_fee_amount", "").strip()
        raw_hold = row.get("disciplinary_hold_active", "").strip()
        raw_hold_reason = row.get("disciplinary_hold_reason", "").strip()

        claimed_invalid = False
        # Map claimed category aliases
        if raw_claimed in ("male", "boy", "boys", "boys' hostel", "boys hostel"):
            claimed = User.ClaimedResidentialCategory.MALE
        elif raw_claimed in ("female", "girl", "girls", "girls' hostel", "girls hostel"):
            claimed = User.ClaimedResidentialCategory.FEMALE
        elif raw_claimed in ("", "unspecified"):
            claimed = User.ClaimedResidentialCategory.UNSPECIFIED
        else:
            claimed = User.ClaimedResidentialCategory.UNSPECIFIED
            claimed_invalid = True

        parsed_data = {
            "row_index": row_index,
            "row_number": row_index,
            "full_name": full_name,
            "registration_number": reg_no,
            "email": email,
            "department": dept,
            "program": program,
            "academic_year": year,
            "phone_number": phone,
            "claimed_residential_category": claimed,
            "outstanding_fee_amount": raw_fee,
            "disciplinary_hold_active": raw_hold,
            "disciplinary_hold_reason": raw_hold_reason,
        }

        # Validate required and conditional fields
        errors = []
        if len(full_name) < 2:
            errors.append(f"Full name must be at least 2 characters long at row {row_index}.")

        if not email:
            errors.append(f"Email address is required at row {row_index}.")
        else:
            try:
                validate_email(email)
            except ValidationError:
                errors.append(f"Invalid email address '{email}' at row {row_index}.")

        if not reg_no:
            errors.append(f"Registration number is required at row {row_index}.")

        if claimed_invalid:
            errors.append(
                f"Invalid claimed residential category '{row.get('claimed_residential_category', '')}' at row {row_index}. "
                "Expected 'male', 'female', or 'unspecified'."
            )

        parsed_fee = None
        parsed_hold = None
        try:
            parsed_fee = _parse_fee_amount(raw_fee)
            parsed_data["outstanding_fee_amount"] = f"{parsed_fee:.2f}"
        except ValidationError as exc:
            if not raw_fee:
                errors.append(f"Missing fee amount at row {row_index}. Enter 0.00 for no dues.")
            else:
                errors.append(
                    f"Invalid fee amount at row {row_index}: {'; '.join(exc.messages)}"
                )

        try:
            parsed_hold = _parse_disciplinary_hold(raw_hold)
            parsed_data["disciplinary_hold_active"] = parsed_hold
        except ValidationError:
            if not raw_hold:
                errors.append(
                    f"Missing disciplinary status at row {row_index}. Expected 'active' or 'inactive'."
                )
            else:
                errors.append(
                    f"Invalid disciplinary status at row {row_index} ('{raw_hold}'). Expected 'active' or 'inactive'."
                )

        if parsed_hold is True and not raw_hold_reason:
            errors.append(
                f"Missing disciplinary hold reason at row {row_index} (required when disciplinary_hold_active is Active)."
            )
        elif parsed_hold is False:
            parsed_data["disciplinary_hold_reason"] = ""

        if errors:
            parsed_data["errors"] = errors
            error_rows.append(parsed_data)
            continue

        # In-file duplicate checks
        is_dup_in_file = False
        dup_reasons = []
        if email in seen_emails_in_file:
            is_dup_in_file = True
            dup_reasons.append(f"Duplicate email address '{email}' in this CSV file at row {row_index}.")
        if reg_no in seen_regs_in_file:
            is_dup_in_file = True
            dup_reasons.append(f"Duplicate registration number '{reg_no}' in this CSV file at row {row_index}.")

        if is_dup_in_file:
            parsed_data["reason"] = "; ".join(dup_reasons)
            duplicate_rows.append(parsed_data)
            continue

        seen_emails_in_file.add(email)
        seen_regs_in_file.add(reg_no)

        # Database duplicate checks
        is_dup_db = False
        db_dup_reasons = []
        if email in existing_emails:
            is_dup_db = True
            db_dup_reasons.append(f"Duplicate email address: account '{email}' already exists in database.")
        if reg_no in existing_regs:
            is_dup_db = True
            db_dup_reasons.append(f"Duplicate registration number: '{reg_no}' already exists in your institution.")

        if is_dup_db:
            parsed_data["reason"] = "; ".join(db_dup_reasons)
            duplicate_rows.append(parsed_data)
            continue

        valid_rows.append(parsed_data)

    total_count = len(valid_rows) + len(duplicate_rows) + len(error_rows)
    if total_count == 0:
        raise ValidationError("The uploaded CSV file contains no student records.")

    return {
        "total_rows": total_count,
        "valid_count": len(valid_rows),
        "duplicate_count": len(duplicate_rows),
        "error_count": len(error_rows),
        "valid_rows": valid_rows,
        "duplicate_rows": duplicate_rows,
        "error_rows": error_rows,
    }


@transaction.atomic
def process_csv_student_import(
    *,
    acting_user: User,
    rows: list[dict],
    ip_address: str | None = None,
) -> tuple[int, list[str]]:
    """
    Commit a validated batch of student accounts transactionally.
    Re-validates each record against database in real time to eliminate race conditions.
    Sends a concise batch summary notification to institutional Deans without leaking
    confidential disciplinary narratives.
    """
    if not can_manage_student_accounts(acting_user):
        raise PermissionDenied("Only authorized System Administrators can commit student imports.")

    created_count = 0
    errors = []
    batch_id = uuid.uuid4()

    for row in rows:
        try:
            with transaction.atomic():
                create_student_account(
                    acting_user=acting_user,
                    full_name=row["full_name"],
                    registration_number=row["registration_number"],
                    email=row["email"],
                    department=row.get("department", ""),
                    program=row.get("program", ""),
                    academic_year=row.get("academic_year", ""),
                    phone_number=row.get("phone_number", ""),
                    claimed_residential_category=row.get("claimed_residential_category", User.ClaimedResidentialCategory.UNSPECIFIED),
                    outstanding_fee_amount=row.get("outstanding_fee_amount"),
                    disciplinary_hold_active=row.get("disciplinary_hold_active"),
                    disciplinary_hold_reason=row.get("disciplinary_hold_reason", ""),
                    audit_source=StudentEligibilityAuditLog.Source.CSV_IMPORT,
                    batch_id=batch_id,
                    ip_address=ip_address,
                )
            created_count += 1
        except ValidationError as e:
            msg = f"Row {row.get('row_number', row.get('row_index', '?'))} ({row.get('email', '?')}): {'; '.join(e.messages)}"
            errors.append(msg)
        except Exception:
            row_num = row.get("row_number", row.get("row_index", "?"))
            logger.exception(
                "Unexpected error provisioning student CSV row %s for batch=%s",
                row_num,
                batch_id,
            )
            errors.append(
                f"Row {row_num} ({row.get('email', '?')}): Could not provision student account due to a conflicting or invalid record."
            )

    AuditLog.objects.create(
        acting_user=acting_user,
        institution=acting_user.institution,
        action="STUDENT_IMPORT_COMPLETED",
        target_type="User",
        target_id="BATCH",
        change_summary=f"Imported {created_count} student accounts from CSV batch {batch_id}",
        ip_address=ip_address,
    )

    if created_count > 0:
        from apps.exchange.notifications import dispatch_dean_eligibility_alerts

        now_str = timezone.localtime(timezone.now()).strftime("%Y-%m-%d %H:%M")
        target_url = f"{reverse('accounts:dean_eligibility_audit_list')}?batch_id={batch_id}"
        dispatch_dean_eligibility_alerts(
            institution=acting_user.institution,
            message=(
                f"CSV student import batch completed by {acting_user.full_name} ({acting_user.primary_role}) "
                f"at {now_str}: {created_count} student record(s) provisioned with initial fee and disciplinary eligibility records."
            ),
            target_url=target_url,
        )

    return created_count, errors


@transaction.atomic
def update_student_fee_disciplinary_status(
    *,
    acting_user: User,
    student: User,
    outstanding_fee_amount,
    disciplinary_hold_active,
    disciplinary_hold_reason: str = "",
    change_reason: str = "",
    expected_version: int | None = None,
    ip_address: str | None = None,
) -> tuple[User, list[StudentEligibilityAuditLog], list]:
    """
    Atomically update a student's outstanding fee amount and disciplinary hold status.

    Enforces:
    - Warden assigned-hostel scope (derived strictly from active allocation), or
      existing student-management authority only when unallocated.
    - Explicit optimistic concurrency control (`expected_version`) under row lock.
    - Mandatory documented `change_reason` (>= 5 characters).
    - Atomic immutable `StudentEligibilityAuditLog` entries + sanitized `AuditLog`.
    - Immediate reservation cleanup if the updated status blocks active non-completed proposals.
    - Dean in-app oversight alert + post-commit email dispatch.
    """
    locked_student = User.objects.select_for_update().get(pk=student.pk)

    allowed, denial_reason = can_edit_student_fee_disciplinary(acting_user, locked_student)
    if not allowed:
        raise PermissionDenied(denial_reason)

    if expected_version is not None and int(expected_version) != locked_student.eligibility_version:
        raise ValidationError(
            "This student's eligibility record was modified concurrently by another authority. "
            "Refresh the page and review the current values before submitting again."
        )

    reason_clean = (change_reason or "").strip()
    if len(reason_clean) < 5:
        raise ValidationError({
            "change_reason": "A documented change reason (minimum 5 characters) is required for every fee or disciplinary hold update."
        })

    new_fee, new_hold, new_hold_reason = _validate_fee_and_disciplinary_inputs(
        outstanding_fee_amount=outstanding_fee_amount,
        disciplinary_hold_active=disciplinary_hold_active,
        disciplinary_hold_reason=disciplinary_hold_reason,
    )

    old_fee = locked_student.outstanding_fee_amount
    old_hold = locked_student.disciplinary_hold_active
    old_hold_reason = (locked_student.disciplinary_hold_reason or "").strip()

    fee_changed = old_fee != new_fee
    hold_changed = old_hold != new_hold
    hold_reason_changed = old_hold_reason != new_hold_reason

    if not (fee_changed or hold_changed or hold_reason_changed):
        raise ValidationError("No changes were detected in the student's fee or disciplinary status.")

    now = timezone.now()
    active_hostel = get_student_authoritative_hostel(locked_student)
    actor_role = acting_user.primary_role

    locked_student.outstanding_fee_amount = new_fee
    locked_student.disciplinary_hold_active = new_hold
    locked_student.disciplinary_hold_reason = new_hold_reason
    locked_student.eligibility_status_updated_at = now
    locked_student.eligibility_status_updated_by = acting_user
    locked_student.eligibility_version = (locked_student.eligibility_version or 0) + 1
    locked_student.save(
        update_fields=[
            "outstanding_fee_amount",
            "disciplinary_hold_active",
            "disciplinary_hold_reason",
            "eligibility_status_updated_at",
            "eligibility_status_updated_by",
            "eligibility_version",
            "updated_at",
        ]
    )

    if student is not locked_student:
        student.outstanding_fee_amount = locked_student.outstanding_fee_amount
        student.disciplinary_hold_active = locked_student.disciplinary_hold_active
        student.disciplinary_hold_reason = locked_student.disciplinary_hold_reason
        student.eligibility_status_updated_at = locked_student.eligibility_status_updated_at
        student.eligibility_status_updated_by_id = locked_student.eligibility_status_updated_by_id
        student.eligibility_version = locked_student.eligibility_version

    audits: list[StudentEligibilityAuditLog] = []
    change_types: list[str] = []

    if fee_changed:
        change_types.append(f"Outstanding Fee ({_format_fee_audit_value(old_fee)} -> {_format_fee_audit_value(new_fee)})")
        audits.append(
            _record_eligibility_audit(
                student=locked_student,
                institution=locked_student.institution,
                hostel=active_hostel,
                field_changed=StudentEligibilityAuditLog.FieldChanged.OUTSTANDING_FEE_AMOUNT,
                previous_value=_format_fee_audit_value(old_fee),
                new_value=_format_fee_audit_value(new_fee),
                change_reason=reason_clean,
                acting_user=acting_user,
                acting_role=actor_role,
                source=StudentEligibilityAuditLog.Source.MANUAL_UPDATE,
                ip_address=ip_address,
                timestamp=now,
            )
        )

    if hold_changed:
        change_types.append(f"Disciplinary Hold ({_format_hold_audit_value(old_hold)} -> {_format_hold_audit_value(new_hold)})")
        audits.append(
            _record_eligibility_audit(
                student=locked_student,
                institution=locked_student.institution,
                hostel=active_hostel,
                field_changed=StudentEligibilityAuditLog.FieldChanged.DISCIPLINARY_HOLD_ACTIVE,
                previous_value=_format_hold_audit_value(old_hold),
                new_value=_format_hold_audit_value(new_hold),
                change_reason=reason_clean,
                acting_user=acting_user,
                acting_role=actor_role,
                source=StudentEligibilityAuditLog.Source.MANUAL_UPDATE,
                ip_address=ip_address,
                timestamp=now,
            )
        )

    if hold_reason_changed:
        if not hold_changed:
            change_types.append("Disciplinary Reference Updated")
        audits.append(
            _record_eligibility_audit(
                student=locked_student,
                institution=locked_student.institution,
                hostel=active_hostel,
                field_changed=StudentEligibilityAuditLog.FieldChanged.DISCIPLINARY_HOLD_REASON,
                previous_value="[Restricted]" if old_hold_reason else "",
                new_value="[Recorded in restricted staff audit]" if new_hold_reason else "[Cleared]",
                change_reason=new_hold_reason or reason_clean,
                acting_user=acting_user,
                acting_role=actor_role,
                source=StudentEligibilityAuditLog.Source.MANUAL_UPDATE,
                ip_address=ip_address,
                timestamp=now,
            )
        )

    # Sanitized AuditLog (never contains sensitive disciplinary_hold_reason narrative)
    AuditLog.objects.create(
        acting_user=acting_user,
        institution=locked_student.institution,
        action="STUDENT_ELIGIBILITY_UPDATED",
        target_type="User",
        target_id=str(locked_student.id),
        change_summary=(
            f"Updated exchange eligibility for {locked_student.full_name} ({locked_student.registration_number or locked_student.email}): "
            f"{'; '.join(change_types)}. Reason: {reason_clean}"
        ),
        ip_address=ip_address,
    )

    # Re-evaluate against configured policies; clean up any active non-completed proposals if blocked.
    from apps.exchange.eligibility import check_student_exchange_eligibility
    from apps.exchange.models import ExchangeProposal, ProposalParticipant
    from apps.exchange.services import cancel_proposal_for_ineligibility_locked
    from apps.exchange.notifications import dispatch_dean_eligibility_alerts

    eligibility_report = check_student_exchange_eligibility(
        student=locked_student,
        today=now.date(),
    )
    cancelled_proposals = []
    if not eligibility_report.is_eligible:
        active_prop_ids = list(
            ProposalParticipant.objects.filter(
                student=locked_student,
                is_active_reservation=True,
                proposal__status__in=[
                    ExchangeProposal.Status.DRAFT,
                    ExchangeProposal.Status.PENDING_ACCEPTANCE,
                    ExchangeProposal.Status.ACCEPTED,
                    ExchangeProposal.Status.PENDING_APPROVAL,
                    ExchangeProposal.Status.APPROVED,
                ],
            )
            .values_list("proposal_id", flat=True)
            .distinct()
        )
        if active_prop_ids:
            locked_props = list(
                ExchangeProposal.objects.select_for_update()
                .filter(id__in=active_prop_ids)
                .order_by("id")
            )
            block_summary = "; ".join(eligibility_report.reasons)
            for prop in locked_props:
                if cancel_proposal_for_ineligibility_locked(
                    locked_proposal=prop,
                    reason_message=block_summary,
                    actor=acting_user,
                    now=now,
                    ip_address=ip_address,
                ):
                    cancelled_proposals.append(prop)

    # Notify Dean recipients in same institution with sanitized alert and audit detail link
    primary_audit = audits[0]
    student_ref = f"{locked_student.full_name} ({locked_student.registration_number or locked_student.email})"
    change_label = "; ".join(change_types)
    now_str = timezone.localtime(now).strftime("%Y-%m-%d %H:%M")
    detail_url = reverse("accounts:dean_eligibility_audit_detail", kwargs={"pk": primary_audit.id})
    dispatch_dean_eligibility_alerts(
        institution=locked_student.institution,
        message=(
            f"Student {student_ref}: {change_label} updated by "
            f"{acting_user.full_name} ({actor_role}) at {now_str}."
        ),
        target_url=detail_url,
    )

    return locked_student, audits, cancelled_proposals


def initialize_existing_student_eligibility(
    *,
    acting_user: User | None = None,
    dry_run: bool = False,
    notify_dean: bool = True,
) -> dict:
    """
    Safely and repeatably initialize student records lacking authoritative fee or
    disciplinary status to administrative defaults (`0.00`, `Inactive`).

    - Never overwrites existing non-null dues or disciplinary hold records.
    - Reports pre-existing recorded dues (> 0.00) and active holds as preserved exceptions.
    - Preserves all accounts, allocations, requests, and occupancy history.
    - Sends one concise batch notification per institution to active Deans (never per-student spam).
    """
    student_ids = list(
        User.objects.filter(groups__name=ROLE_STUDENT)
        .values_list("id", flat=True)
        .distinct()
        .order_by("id")
    )
    now = timezone.now()
    batch_id = uuid.uuid4()
    actor_role = acting_user.primary_role if acting_user else "System Initialization"

    summary = {
        "dry_run": dry_run,
        "batch_id": str(batch_id),
        "total_students_scanned": len(student_ids),
        "students_initialized": 0,
        "fees_initialized": 0,
        "holds_initialized": 0,
        "already_initialized": 0,
        "preserved_exceptions": [],
    }
    institution_batch_counts: dict[int, tuple[Institution, int]] = {}

    with transaction.atomic():
        locked_students = list(
            User.objects.select_for_update()
            .filter(id__in=student_ids)
            .order_by("email")
        )
        inst_map = Institution.objects.in_bulk(
            {s.institution_id for s in locked_students if s.institution_id}
        )
        from apps.hostels.models import StudentOccupancy

        active_hostel_map = {
            occ.student_id: occ.bed.room.floor.block.hostel
            for occ in StudentOccupancy.objects.filter(
                student_id__in=student_ids,
                status=StudentOccupancy.OccupancyStatus.ACTIVE,
            ).select_related("bed__room__floor__block__hostel")
        }

        for student in locked_students:
            student_inst = inst_map.get(student.institution_id) if student.institution_id else None
            has_preexisting_fee = student.outstanding_fee_amount is not None
            has_preexisting_hold = student.disciplinary_hold_active is not None

            is_preserved_exception = (
                (has_preexisting_fee and student.outstanding_fee_amount > Decimal("0.00"))
                or (has_preexisting_hold and bool(student.disciplinary_hold_active))
            )
            if is_preserved_exception:
                summary["preserved_exceptions"].append(
                    {
                        "student_id": str(student.id),
                        "full_name": student.full_name,
                        "registration_number": student.registration_number or "",
                        "email": student.email,
                        "outstanding_fee_amount": (
                            f"{student.outstanding_fee_amount:.2f}"
                            if student.outstanding_fee_amount is not None
                            else "uninitialized"
                        ),
                        "disciplinary_hold_active": student.disciplinary_hold_active,
                    }
                )

            init_fee = not has_preexisting_fee
            init_hold = not has_preexisting_hold

            if not init_fee and not init_hold:
                summary["already_initialized"] += 1
                continue

            summary["students_initialized"] += 1
            if init_fee:
                summary["fees_initialized"] += 1
            if init_hold:
                summary["holds_initialized"] += 1

            if student_inst:
                _, prev_cnt = institution_batch_counts.get(student.institution_id, (student_inst, 0))
                institution_batch_counts[student.institution_id] = (student_inst, prev_cnt + 1)

            if dry_run:
                continue

            update_fields = ["eligibility_status_updated_at", "eligibility_version", "updated_at"]
            if init_fee:
                student.outstanding_fee_amount = Decimal("0.00")
                update_fields.append("outstanding_fee_amount")
            if init_hold:
                student.disciplinary_hold_active = False
                update_fields.append("disciplinary_hold_active")

            student.eligibility_status_updated_at = now
            student.eligibility_status_updated_by = acting_user
            if acting_user is not None:
                update_fields.append("eligibility_status_updated_by")
            student.eligibility_version = (student.eligibility_version or 0) + 1
            student.save(update_fields=update_fields)

            active_hostel = active_hostel_map.get(student.id)
            if init_fee:
                _record_eligibility_audit(
                    student=student,
                    institution=student_inst,
                    hostel=active_hostel,
                    field_changed=StudentEligibilityAuditLog.FieldChanged.OUTSTANDING_FEE_AMOUNT,
                    previous_value="uninitialized",
                    new_value="0.00",
                    change_reason=(
                        "Administrative default initialization for existing student record "
                        "without prior fee data (not a verified payment clearance)."
                    ),
                    acting_user=acting_user,
                    acting_role=actor_role,
                    source=StudentEligibilityAuditLog.Source.INITIALIZATION,
                    batch_id=batch_id,
                    timestamp=now,
                )
            if init_hold:
                _record_eligibility_audit(
                    student=student,
                    institution=student_inst,
                    hostel=active_hostel,
                    field_changed=StudentEligibilityAuditLog.FieldChanged.DISCIPLINARY_HOLD_ACTIVE,
                    previous_value="uninitialized",
                    new_value="Inactive",
                    change_reason=(
                        "Administrative default initialization for existing student record "
                        "without prior disciplinary hold data (not a disciplinary investigation)."
                    ),
                    acting_user=acting_user,
                    acting_role=actor_role,
                    source=StudentEligibilityAuditLog.Source.INITIALIZATION,
                    batch_id=batch_id,
                    timestamp=now,
                )

        if not dry_run and notify_dean and institution_batch_counts:
            from apps.exchange.notifications import dispatch_dean_eligibility_alerts

            now_str = timezone.localtime(now).strftime("%Y-%m-%d %H:%M")
            batch_url = f"{reverse('accounts:dean_eligibility_audit_list')}?batch_id={batch_id}"
            for inst, count in institution_batch_counts.values():
                if inst and count > 0:
                    dispatch_dean_eligibility_alerts(
                        institution=inst,
                        message=(
                            f"Administrative eligibility initialization completed at {now_str}: "
                            f"{count} student record(s) initialized with default zero dues / inactive hold "
                            "(not payment clearance or disciplinary review)."
                        ),
                        target_url=batch_url,
                    )

    summary["preserved_exception_count"] = len(summary["preserved_exceptions"])
    return summary


@transaction.atomic
def update_user_profile(
    *,
    user: User,
    full_name: str,
    phone_number: str,
    avatar=None,
    acting_user: User | None = None,
    ip_address: str | None = None,
) -> User:
    """Update editable profile fields for a user."""
    old_name = user.full_name
    old_phone = user.phone_number

    user.full_name = full_name.strip()
    user.phone_number = phone_number.strip()
    if avatar:
        user.avatar = avatar

    user.full_clean()
    user.save(update_fields=["full_name", "phone_number", "avatar", "updated_at"])

    AuditLog.objects.create(
        acting_user=acting_user or user,
        institution=user.institution,
        action="PROFILE_UPDATED",
        target_type="User",
        target_id=str(user.id),
        change_summary=f"Updated profile: Name ('{old_name}' -> '{user.full_name}'), Phone ('{old_phone}' -> '{user.phone_number}')",
        ip_address=ip_address,
    )

    return user
