import io
from datetime import timedelta
from decimal import Decimal

import pytest
from django.core import mail
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.management import call_command
from django.db import transaction
from django.test import TransactionTestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.forms import StudentCreateForm
from apps.accounts.models import StudentEligibilityAuditLog, User
from apps.accounts.permissions import (
    can_edit_student_fee_disciplinary,
    can_view_dean_eligibility_oversight,
    can_view_student_eligibility_staff,
)
from apps.accounts.services import (
    ROLE_CHIEF_WARDEN,
    ROLE_DEAN,
    ROLE_HOSTEL_ADMIN,
    ROLE_STUDENT,
    ROLE_SYSADMIN,
    ROLE_WARDEN,
    create_student_account,
    create_user_with_role,
    ensure_roles_exist,
    initialize_existing_student_eligibility,
    process_csv_student_import,
    update_student_fee_disciplinary_status,
    validate_csv_student_import,
)
from apps.exchange.eligibility import (
    ExternalStatusResult,
    check_student_exchange_eligibility,
)
from apps.exchange.models import (
    ExchangeProposal,
    ExchangeRequest,
    Notification,
    PolicyRule,
    ProposalParticipant,
    TransferRecord,
)
from apps.exchange.services import (
    activate_exchange_proposal,
    approve_and_execute_exchange_proposal,
    approve_and_execute_vacant_transfer,
    create_exchange_request,
    decide_exchange_proposal,
    execute_exchange_transfer,
    respond_to_proposal,
)
from apps.hostels.models import (
    Bed,
    Block,
    Floor,
    Hostel,
    OperationalStatus,
    Room,
    StudentOccupancy,
    WardenAssignment,
)
from apps.hostels.services import assign_student_to_bed


class _MockExternalClearedAdapter:
    def check_fee_status(self, student):
        return ExternalStatusResult(
            available=True,
            eligible=True,
            reason="External ledger reports cleared.",
            status="cleared",
        )

    def check_disciplinary_status(self, student):
        return ExternalStatusResult(
            available=True,
            eligible=True,
            reason="External conduct API reports cleared.",
            status="cleared",
        )


def _setup_policies(
    institution,
    *,
    require_fee_clearance: bool = True,
    require_no_disciplinary_hold: bool = True,
):
    defaults = {
        PolicyRule.Key.COOLING_OFF_DAYS: 0,
        PolicyRule.Key.REQUEST_VALIDITY_DAYS: 30,
        PolicyRule.Key.REQUIRE_FEE_CLEARANCE: require_fee_clearance,
        PolicyRule.Key.REQUIRE_NO_DISCIPLINARY_HOLD: require_no_disciplinary_hold,
        PolicyRule.Key.PROPOSAL_ACCEPTANCE_WINDOW_HOURS: 48,
        PolicyRule.Key.MAX_CYCLE_LENGTH: 5,
    }
    for key, value in defaults.items():
        PolicyRule.objects.update_or_create(
            institution=institution,
            key=key,
            defaults={"value": {"value": value}, "is_active": True},
        )


def _setup_two_hostels(institution, roles):
    warden_a = create_user_with_role(
        email="warden.hostela@apex.test",
        full_name="Warden Alpha",
        role_name=ROLE_WARDEN,
        institution=institution,
        password="TestPassword123!",
    )
    warden_b = create_user_with_role(
        email="warden.hostelb@apex.test",
        full_name="Warden Beta",
        role_name=ROLE_WARDEN,
        institution=institution,
        password="TestPassword123!",
    )
    hostel_a = Hostel.objects.create(
        institution=institution,
        name="Boys Hostel Alpha",
        code="BHA-01",
        resident_category=Hostel.ResidentCategory.MALE,
        status=Hostel.Status.ACTIVE,
    )
    hostel_b = Hostel.objects.create(
        institution=institution,
        name="Boys Hostel Beta",
        code="BHB-01",
        resident_category=Hostel.ResidentCategory.MALE,
        status=Hostel.Status.ACTIVE,
    )
    WardenAssignment.objects.create(warden=warden_a, hostel=hostel_a, is_primary=True)
    WardenAssignment.objects.create(warden=warden_b, hostel=hostel_b, is_primary=True)

    blk_a = Block.objects.create(hostel=hostel_a, name="Block A", code="BA")
    flr_a = Floor.objects.create(block=blk_a, floor_number=1, floor_label="Floor 1")
    room_a1 = Room.objects.create(floor=flr_a, room_number="101", room_type=Room.RoomType.DOUBLE)
    bed_a1 = Bed.objects.create(room=room_a1, bed_label="Bed A", operational_status=OperationalStatus.IN_SERVICE)
    bed_a2 = Bed.objects.create(room=room_a1, bed_label="Bed B", operational_status=OperationalStatus.IN_SERVICE)
    bed_a3 = Bed.objects.create(
        room=Room.objects.create(floor=flr_a, room_number="102", room_type=Room.RoomType.SINGLE),
        bed_label="Bed A",
        operational_status=OperationalStatus.IN_SERVICE,
    )

    blk_b = Block.objects.create(hostel=hostel_b, name="Block B", code="BB")
    flr_b = Floor.objects.create(block=blk_b, floor_number=1, floor_label="Floor 1")
    room_b1 = Room.objects.create(floor=flr_b, room_number="201", room_type=Room.RoomType.DOUBLE)
    bed_b1 = Bed.objects.create(room=room_b1, bed_label="Bed A", operational_status=OperationalStatus.IN_SERVICE)

    return {
        "warden_a": warden_a,
        "warden_b": warden_b,
        "hostel_a": hostel_a,
        "hostel_b": hostel_b,
        "bed_a1": bed_a1,
        "bed_a2": bed_a2,
        "bed_a3": bed_a3,
        "bed_b1": bed_b1,
    }


def _create_verified_student(
    sysadmin,
    *,
    name,
    reg_no,
    email,
    fee="0.00",
    hold=False,
    hold_reason="",
):
    student = create_student_account(
        acting_user=sysadmin,
        full_name=name,
        registration_number=reg_no,
        email=email,
        claimed_residential_category=User.ClaimedResidentialCategory.MALE,
        outstanding_fee_amount=fee,
        disciplinary_hold_active=hold,
        disciplinary_hold_reason=hold_reason,
    )
    student.residential_eligibility = User.ResidentialEligibility.MALE
    student.save(update_fields=["residential_eligibility"])
    return student


@pytest.mark.django_db
def test_initialization_sets_missing_defaults_preserves_exceptions_and_is_repeatable(
    institution, dean_user, sysadmin_user, warden_user, hostel_setup
):
    # Legacy/uninitialized students created prior to the feature
    s_uninit = create_user_with_role(
        email="legacy.uninit@apex.test",
        full_name="Legacy Uninitialized",
        role_name=ROLE_STUDENT,
        institution=institution,
        password="TestPassword123!",
        registration_number="LEG-001",
        residential_eligibility=User.ResidentialEligibility.MALE,
    )
    occ = assign_student_to_bed(student=s_uninit, bed=hostel_setup["bed_a"], created_by=warden_user)

    # Pre-existing real dues & active hold must NEVER be overwritten
    s_dues = create_user_with_role(
        email="legacy.dues@apex.test",
        full_name="Legacy Dues Student",
        role_name=ROLE_STUDENT,
        institution=institution,
        password="TestPassword123!",
        registration_number="LEG-002",
        residential_eligibility=User.ResidentialEligibility.MALE,
    )
    s_dues.outstanding_fee_amount = Decimal("4200.50")
    s_dues.disciplinary_hold_active = False
    s_dues.save(update_fields=["outstanding_fee_amount", "disciplinary_hold_active"])

    s_hold = create_user_with_role(
        email="legacy.hold@apex.test",
        full_name="Legacy Hold Student",
        role_name=ROLE_STUDENT,
        institution=institution,
        password="TestPassword123!",
        registration_number="LEG-003",
        residential_eligibility=User.ResidentialEligibility.MALE,
    )
    s_hold.outstanding_fee_amount = Decimal("0.00")
    s_hold.disciplinary_hold_active = True
    s_hold.disciplinary_hold_reason = "CONFIDENTIAL CASE-2026-99"
    s_hold.save(update_fields=["outstanding_fee_amount", "disciplinary_hold_active", "disciplinary_hold_reason"])

    # Dry-run writes nothing
    dry_summary = initialize_existing_student_eligibility(acting_user=sysadmin_user, dry_run=True)
    assert dry_summary["dry_run"] is True
    assert dry_summary["students_initialized"] == 1
    assert dry_summary["preserved_exception_count"] == 2
    s_uninit.refresh_from_db()
    assert s_uninit.outstanding_fee_amount is None
    assert s_uninit.disciplinary_hold_active is None

    # Real run via management command initializes s_uninit and preserves exceptions
    out = io.StringIO()
    call_command("initialize_student_eligibility", stdout=out)
    stdout_text = out.getvalue()
    assert "Students initialized: 1" in stdout_text
    assert "Preserved exceptions (existing dues > 0 or active hold): 2" in stdout_text

    s_uninit.refresh_from_db()
    s_dues.refresh_from_db()
    s_hold.refresh_from_db()
    assert s_uninit.outstanding_fee_amount == Decimal("0.00")
    assert s_uninit.disciplinary_hold_active is False
    assert s_uninit.fee_status_display == "No outstanding dues"
    assert s_uninit.disciplinary_hold_display == "Inactive"
    assert s_dues.outstanding_fee_amount == Decimal("4200.50")
    assert s_dues.fee_status_display == "Outstanding dues: ₹4200.50"
    assert s_hold.disciplinary_hold_active is True
    assert s_hold.disciplinary_hold_display == "Active"
    assert s_hold.disciplinary_hold_reason == "CONFIDENTIAL CASE-2026-99"

    # Existing occupancy preserved intact
    occ.refresh_from_db()
    assert occ.status == StudentOccupancy.OccupancyStatus.ACTIVE

    # Initialization audit logs recorded accurately as administrative default
    init_audits = StudentEligibilityAuditLog.objects.filter(
        student=s_uninit,
        source=StudentEligibilityAuditLog.Source.INITIALIZATION,
    )
    assert init_audits.count() == 2
    assert any("not a verified payment clearance" in a.change_reason.lower() for a in init_audits)

    # One concise batch notification sent to Dean (no per-student spam or sensitive narrative)
    dean_notifs = Notification.objects.filter(
        recipient=dean_user,
        notification_type=Notification.NotificationType.ELIGIBILITY_ALERT,
    )
    assert dean_notifs.count() == 1
    assert "CONFIDENTIAL CASE-2026-99" not in dean_notifs.first().message

    # Repeat run is idempotent: 0 newly initialized
    second_summary = initialize_existing_student_eligibility(acting_user=sysadmin_user, dry_run=False)
    assert second_summary["students_initialized"] == 0
    assert second_summary["preserved_exception_count"] == 2
    assert dean_notifs.count() == 1


@pytest.mark.django_db
def test_student_creation_and_csv_import_require_explicit_valid_eligibility_fields(
    sysadmin_user, institution, dean_user
):
    # Form must NOT silently default fee or disciplinary status
    unbound_form = StudentCreateForm(institution=institution)
    assert unbound_form.fields["outstanding_fee_amount"].required is True
    assert unbound_form.fields["disciplinary_hold_status"].required is True

    incomplete_form = StudentCreateForm(
        data={
            "full_name": "Missing Eligibility",
            "registration_number": "REQ-001",
            "email": "missing@apex.test",
            "claimed_residential_category": "male",
        },
        institution=institution,
    )
    assert not incomplete_form.is_valid()
    assert "outstanding_fee_amount" in incomplete_form.errors
    assert "disciplinary_hold_status" in incomplete_form.errors

    # Service rejects missing, negative, invalid decimal, and active hold without reason
    with pytest.raises(ValidationError):
        create_student_account(
            acting_user=sysadmin_user,
            full_name="No Fee Student",
            registration_number="REQ-002",
            email="nofee@apex.test",
            disciplinary_hold_active=False,
        )
    with pytest.raises(ValidationError):
        create_student_account(
            acting_user=sysadmin_user,
            full_name="Neg Fee Student",
            registration_number="REQ-003",
            email="negfee@apex.test",
            outstanding_fee_amount="-10.00",
            disciplinary_hold_active=False,
        )
    with pytest.raises(ValidationError):
        create_student_account(
            acting_user=sysadmin_user,
            full_name="Hold No Reason",
            registration_number="REQ-004",
            email="holdnoreason@apex.test",
            outstanding_fee_amount="0.00",
            disciplinary_hold_active=True,
            disciplinary_hold_reason="",
        )

    # CSV missing columns rejected
    bad_headers_csv = "full_name,registration_number,email\nAlex,R1,alex@apex.test\n"
    with pytest.raises(ValidationError, match="Missing required CSV column"):
        validate_csv_student_import(sysadmin_user, io.StringIO(bad_headers_csv))

    # Row-level CSV rejections & valid batch import
    csv_payload = (
        "full_name,registration_number,email,outstanding_fee_amount,disciplinary_hold_active,disciplinary_hold_reason\n"
        "Valid Clear,CSV-101,csv.clear@apex.test,0.00,inactive,\n"
        "Valid Dues,CSV-102,csv.dues@apex.test,1200.50,inactive,\n"
        "Bad Neg Fee,CSV-103,csv.neg@apex.test,-50.00,inactive,\n"
        "Bad Decimal,CSV-104,csv.dec@apex.test,abc,inactive,\n"
        "Missing Hold,CSV-105,csv.nohold@apex.test,0.00,,\n"
        "Active No Reason,CSV-106,csv.noreason@apex.test,0.00,active,\n"
    )
    preview = validate_csv_student_import(sysadmin_user, io.StringIO(csv_payload))
    assert preview["valid_count"] == 2
    assert preview["error_count"] == 4
    assert not User.objects.filter(email="csv.neg@apex.test").exists()
    assert not User.objects.filter(email="csv.noreason@apex.test").exists()

    created_count, errs = process_csv_student_import(acting_user=sysadmin_user, rows=preview["valid_rows"])
    assert created_count == 2
    assert errs == []
    s_dues = User.objects.get(email="csv.dues@apex.test")
    assert s_dues.outstanding_fee_amount == Decimal("1200.50")
    assert s_dues.disciplinary_hold_active is False

    # Batch summary notification sent once to Dean (not 2 individual alerts)
    batch_notifs = Notification.objects.filter(
        recipient=dean_user,
        notification_type=Notification.NotificationType.ELIGIBILITY_ALERT,
    )
    assert batch_notifs.count() == 1
    assert "2 student record(s)" in batch_notifs.first().message


@pytest.mark.django_db
def test_permission_matrix_views_services_unallocated_and_no_destination_inference(
    client, institution, other_institution, roles, sysadmin_user, admin_user, chief_warden_user, dean_user
):
    env = _setup_two_hostels(institution, roles)
    _setup_policies(institution, require_fee_clearance=True, require_no_disciplinary_hold=True)

    # 1. Unallocated student: Warden DENIED, Sysadmin ALLOWED until allocated
    unallocated_student = _create_verified_student(
        sysadmin_user, name="Unallocated Student", reg_no="UNALL-01", email="unalloc@apex.test"
    )
    assert can_edit_student_fee_disciplinary(sysadmin_user, unallocated_student)[0] is True
    assert can_edit_student_fee_disciplinary(env["warden_a"], unallocated_student)[0] is False
    assert can_edit_student_fee_disciplinary(dean_user, unallocated_student)[0] is False
    assert can_edit_student_fee_disciplinary(chief_warden_user, unallocated_student)[0] is False
    assert can_edit_student_fee_disciplinary(admin_user, unallocated_student)[0] is False
    assert can_edit_student_fee_disciplinary(unallocated_student, unallocated_student)[0] is False

    # Sysadmin updates unallocated student via direct POST
    client.force_login(sysadmin_user)
    edit_url = reverse("accounts:student_eligibility_edit", kwargs={"pk": unallocated_student.id})
    resp = client.post(
        edit_url,
        {
            "expected_version": unallocated_student.eligibility_version,
            "outstanding_fee_amount": "350.00",
            "disciplinary_hold_status": "inactive",
            "disciplinary_hold_reason": "",
            "change_reason": "Pre-allocation hostel deposit balance adjustment.",
        },
    )
    assert resp.status_code == 302
    unallocated_student.refresh_from_db()
    assert unallocated_student.outstanding_fee_amount == Decimal("350.00")

    # 2. Allocated student in Hostel A who requests destination bed in Hostel B:
    # Assigned Warden A ALLOWED; Warden B DENIED (destination bed NEVER grants scope!)
    # Sysadmin, Dean, Chief Warden, Hostel Admin, Self, Cross-Institution all DENIED.
    allocated_student = _create_verified_student(
        sysadmin_user, name="Hostel A Resident", reg_no="RES-A01", email="resa@apex.test"
    )
    assign_student_to_bed(student=allocated_student, bed=env["bed_a1"], created_by=env["warden_a"])
    create_exchange_request(
        student=allocated_student,
        data={"preferred_bed": env["bed_b1"], "reason": "Prefer moving to Hostel Beta block."},
    )

    assert can_edit_student_fee_disciplinary(env["warden_a"], allocated_student)[0] is True
    assert can_edit_student_fee_disciplinary(env["warden_b"], allocated_student)[0] is False
    assert can_edit_student_fee_disciplinary(sysadmin_user, allocated_student)[0] is False

    other_warden = create_user_with_role(
        email="warden.other@other.test",
        full_name="Other Institution Warden",
        role_name=ROLE_WARDEN,
        institution=other_institution,
        password="TestPassword123!",
    )

    alloc_edit_url = reverse("accounts:student_eligibility_edit", kwargs={"pk": allocated_student.id})
    for forbidden_user in [
        allocated_student,
        env["warden_b"],
        sysadmin_user,
        dean_user,
        chief_warden_user,
        admin_user,
        other_warden,
    ]:
        client.force_login(forbidden_user)
        assert client.get(alloc_edit_url).status_code in (403, 404)
        assert (
            client.post(
                alloc_edit_url,
                {
                    "expected_version": allocated_student.eligibility_version,
                    "outstanding_fee_amount": "999.00",
                    "disciplinary_hold_status": "inactive",
                    "disciplinary_hold_reason": "",
                    "change_reason": "Unauthorized modification attempt.",
                },
            ).status_code
            in (403, 404)
        )
        with pytest.raises(PermissionDenied):
            update_student_fee_disciplinary_status(
                acting_user=forbidden_user,
                student=allocated_student,
                outstanding_fee_amount="999.00",
                disciplinary_hold_active=False,
                change_reason="Unauthorized service call.",
            )

    # Assigned Warden A succeeds cleanly via POST
    client.force_login(env["warden_a"])
    resp_ok = client.post(
        alloc_edit_url,
        {
            "expected_version": allocated_student.eligibility_version,
            "outstanding_fee_amount": "750.00",
            "disciplinary_hold_status": "active",
            "disciplinary_hold_reason": "CONFIDENTIAL-PROC-778: Late lab fee & warning notice.",
            "change_reason": "Added verified dues and proctorial disciplinary hold.",
        },
    )
    assert resp_ok.status_code == 302
    allocated_student.refresh_from_db()
    assert allocated_student.outstanding_fee_amount == Decimal("750.00")
    assert allocated_student.disciplinary_hold_active is True

    # Student self-profile displays Exchange Eligibility WITHOUT edit button or confidential reason!
    client.force_login(allocated_student)
    prof_html = client.get(reverse("accounts:profile")).content.decode()
    assert "Exchange Eligibility" in prof_html
    assert "Outstanding dues: ₹750.00" in prof_html
    assert "Active" in prof_html
    assert "CONFIDENTIAL-PROC-778" not in prof_html
    assert "Update Fee &amp; Disciplinary Status" not in prof_html


@pytest.mark.django_db
def test_immutable_audit_preserves_historical_role_and_prevents_tampering(
    institution, roles, sysadmin_user, warden_user, hostel_setup
):
    student = _create_verified_student(
        sysadmin_user, name="Audit Student", reg_no="AUD-01", email="aud@apex.test"
    )
    assign_student_to_bed(student=student, bed=hostel_setup["bed_a"], created_by=warden_user)

    _, audits, _ = update_student_fee_disciplinary_status(
        acting_user=warden_user,
        student=student,
        outstanding_fee_amount="150.00",
        disciplinary_hold_active=False,
        change_reason="Hostel damage recovery charge assessed.",
    )
    audit = audits[0]
    assert audit.acting_role == ROLE_WARDEN
    assert audit.acting_user_name == warden_user.full_name
    assert audit.previous_value == "0.00"
    assert audit.new_value == "150.00"

    # Change actor's current role later -> stored historical role remains Warden!
    warden_user.groups.clear()
    dean_group = roles[ROLE_DEAN]
    warden_user.groups.add(dean_group)
    audit.refresh_from_db()
    assert audit.acting_role == ROLE_WARDEN

    # Immutable: cannot edit or delete
    with pytest.raises(ValidationError, match="immutable"):
        audit.new_value = "0.00"
        audit.save()
    with pytest.raises(ValidationError, match="immutable"):
        audit.delete()


class TransactionNotificationAndConcurrencyTests(TransactionTestCase):
    """Uses real transactions to verify transaction.on_commit delivery, rollback isolation, and concurrency."""

    def setUp(self):
        ensure_roles_exist()
        from apps.core.models import Institution

        self.inst = Institution.objects.create(
            code="TX-UNIV",
            name="Tx University",
            contact_email="tx@univ.test",
            is_active=True,
        )
        _setup_policies(self.inst, require_fee_clearance=True, require_no_disciplinary_hold=True)
        self.sysadmin = create_user_with_role(
            email="tx.sysadmin@univ.test",
            full_name="Tx Sysadmin",
            role_name=ROLE_SYSADMIN,
            institution=self.inst,
            password="TestPassword123!",
            is_staff=True,
        )
        self.warden = create_user_with_role(
            email="tx.warden@univ.test",
            full_name="Tx Warden",
            role_name=ROLE_WARDEN,
            institution=self.inst,
            password="TestPassword123!",
        )
        self.dean = create_user_with_role(
            email="tx.dean@univ.test",
            full_name="Tx Dean",
            role_name=ROLE_DEAN,
            institution=self.inst,
            password="TestPassword123!",
        )
        hostel = Hostel.objects.create(
            institution=self.inst,
            name="Tx Boys Hostel",
            code="TXB-01",
            resident_category=Hostel.ResidentCategory.MALE,
            status=Hostel.Status.ACTIVE,
        )
        WardenAssignment.objects.create(warden=self.warden, hostel=hostel, is_primary=True)
        blk = Block.objects.create(hostel=hostel, name="B1", code="B1")
        flr = Floor.objects.create(block=blk, floor_number=1, floor_label="1st Floor")
        rm = Room.objects.create(floor=flr, room_number="101", room_type=Room.RoomType.DOUBLE)
        self.bed_a = Bed.objects.create(room=rm, bed_label="Bed A", operational_status=OperationalStatus.IN_SERVICE)
        self.bed_b = Bed.objects.create(room=rm, bed_label="Bed B", operational_status=OperationalStatus.IN_SERVICE)
        self.student = _create_verified_student(
            self.sysadmin, name="Tx Student", reg_no="TX-S1", email="tx.s1@univ.test"
        )
        assign_student_to_bed(student=self.student, bed=self.bed_a, created_by=self.warden)

    def test_dean_notification_on_commit_none_on_rollback_and_optimistic_concurrency(self):
        mail.outbox.clear()

        # Rolled-back outer transaction creates ZERO notifications and ZERO emails
        with pytest.raises(RuntimeError, match="forced rollback"):
            with transaction.atomic():
                update_student_fee_disciplinary_status(
                    acting_user=self.warden,
                    student=self.student,
                    outstanding_fee_amount="500.00",
                    disciplinary_hold_active=True,
                    disciplinary_hold_reason="SECRET CASE ROLLBACK-99",
                    change_reason="Testing rollback behavior.",
                )
                raise RuntimeError("forced rollback")

        assert Notification.objects.filter(recipient=self.dean).count() == 0
        assert len(mail.outbox) == 0

        # Committed update triggers in-app notification + post-commit email without leaking secret narrative
        self.student.refresh_from_db()
        v0 = self.student.eligibility_version
        updated, audits, _ = update_student_fee_disciplinary_status(
            acting_user=self.warden,
            student=self.student,
            outstanding_fee_amount="500.00",
            disciplinary_hold_active=True,
            disciplinary_hold_reason="SECRET CASE LIVE-42",
            change_reason="Verified hostel fine & conduct warning.",
            expected_version=v0,
        )
        notifs = Notification.objects.filter(
            recipient=self.dean,
            notification_type=Notification.NotificationType.ELIGIBILITY_ALERT,
        )
        assert notifs.count() == 1
        notif_msg = notifs.first().message
        assert "SECRET CASE LIVE-42" not in notif_msg
        assert str(audits[0].id) in notifs.first().target_url
        assert len(mail.outbox) == 1
        assert "SECRET CASE LIVE-42" not in mail.outbox[0].body

        # Stale expected_version rejects concurrent overwrite cleanly
        with pytest.raises(ValidationError, match="modified concurrently"):
            update_student_fee_disciplinary_status(
                acting_user=self.warden,
                student=updated,
                outstanding_fee_amount="0.00",
                disciplinary_hold_active=False,
                change_reason="Stale concurrent submission attempt.",
                expected_version=v0,
            )


@pytest.mark.django_db
def test_policy_transitions_cleanup_precedence_and_completed_immutability(
    institution, sysadmin_user, warden_user, chief_warden_user, dean_user, hostel_setup
):
    # Setup: Hostel A with bed_a, bed_b, bed_c
    bed_c = Bed.objects.create(
        room=hostel_setup["room"],
        bed_label="Bed C",
        operational_status=OperationalStatus.IN_SERVICE,
    )
    s1 = _create_verified_student(sysadmin_user, name="Student One", reg_no="TR-01", email="tr1@apex.test")
    s2 = _create_verified_student(sysadmin_user, name="Student Two", reg_no="TR-02", email="tr2@apex.test")
    assign_student_to_bed(student=s1, bed=hostel_setup["bed_a"], created_by=warden_user)
    assign_student_to_bed(student=s2, bed=hostel_setup["bed_b"], created_by=warden_user)

    # 1. Policy-off allows exchange request even when dues/hold exist
    _setup_policies(institution, require_fee_clearance=False, require_no_disciplinary_hold=False)
    update_student_fee_disciplinary_status(
        acting_user=warden_user,
        student=s1,
        outstanding_fee_amount="900.00",
        disciplinary_hold_active=True,
        disciplinary_hold_reason="SECRET-TR-HOLD",
        change_reason="Dues & hold while policies off.",
    )
    req1_off = create_exchange_request(
        student=s1,
        data={"preferred_bed": bed_c, "reason": "Request allowed when clearance policy disabled."},
    )
    assert req1_off.status == ExchangeRequest.Status.PENDING_APPROVAL
    req1_off.delete()

    # 2. Policy-on blocks request creation, AND external cleared adapter cannot override known local block!
    _setup_policies(institution, require_fee_clearance=True, require_no_disciplinary_hold=True)
    with pytest.raises(ValidationError, match="Outstanding dues: ₹900.00"):
        create_exchange_request(
            student=s1,
            data={"preferred_bed": bed_c, "reason": "Blocked by policy + local dues."},
            status_adapter=_MockExternalClearedAdapter(),
        )

    # Clear s1 cleanly; create requests & activate proposal between s1 and s2
    update_student_fee_disciplinary_status(
        acting_user=warden_user,
        student=s1,
        outstanding_fee_amount="0.00",
        disciplinary_hold_active=False,
        change_reason="Administrative clearance updated after hostel check.",
    )
    r1 = create_exchange_request(
        student=s1,
        data={"preferred_bed": hostel_setup["bed_b"], "reason": "Want bed B swap."},
        direct_invitation=False,
    )
    r2 = create_exchange_request(
        student=s2,
        data={"preferred_bed": hostel_setup["bed_a"], "reason": "Want bed A swap."},
        direct_invitation=False,
    )

    # Draft activation fails cleanly if a participant becomes blocked before activation
    draft = ExchangeProposal.objects.create(
        institution=institution,
        status=ExchangeProposal.Status.DRAFT,
        cycle_length=2,
        cycle_signature="demo-draft-elig",
        expires_at=timezone.now() + timedelta(days=5),
    )
    ProposalParticipant.objects.create(
        proposal=draft,
        exchange_request=r1,
        student=s1,
        current_occupancy=r1.current_occupancy,
        proposed_bed=hostel_setup["bed_b"],
        sequence_order=0,
        is_active_reservation=False,
    )
    ProposalParticipant.objects.create(
        proposal=draft,
        exchange_request=r2,
        student=s2,
        current_occupancy=r2.current_occupancy,
        proposed_bed=hostel_setup["bed_a"],
        sequence_order=1,
        is_active_reservation=False,
    )

    update_student_fee_disciplinary_status(
        acting_user=warden_user,
        student=s1,
        outstanding_fee_amount="300.00",
        disciplinary_hold_active=False,
        change_reason="Library balance added prior to activation.",
    )
    with pytest.raises(ValidationError, match="no longer eligible"):
        activate_exchange_proposal(proposal_id=draft.id)
    assert ProposalParticipant.objects.filter(is_active_reservation=True).count() == 0

    # Clear dues & activate cleanly -> both accept -> move to PENDING_APPROVAL
    update_student_fee_disciplinary_status(
        acting_user=warden_user,
        student=s1,
        outstanding_fee_amount="0.00",
        disciplinary_hold_active=False,
        change_reason="Cleared library balance.",
    )
    prop = activate_exchange_proposal(proposal_id=draft.id)
    assert prop.status == ExchangeProposal.Status.PENDING_ACCEPTANCE
    respond_to_proposal(proposal_id=prop.id, student=s1, action="accept")
    respond_to_proposal(proposal_id=prop.id, student=s2, action="accept")
    prop.refresh_from_db()
    assert prop.status == ExchangeProposal.Status.PENDING_APPROVAL

    # Inject blocking status directly without using service cleanup first to verify
    # decide_exchange_proposal ALSO refuses approval AND cleans up reservations!
    User.objects.filter(pk=s1.pk).update(disciplinary_hold_active=True, disciplinary_hold_reason="CONFID-123")
    with pytest.raises(ValidationError, match="no longer eligible"):
        decide_exchange_proposal(
            proposal_id=prop.id,
            actor=warden_user,
            decision="approve",
            remarks="Attempting approval while blocked.",
        )
    prop.refresh_from_db()
    r1.refresh_from_db()
    r2.refresh_from_db()
    assert prop.status == ExchangeProposal.Status.CANCELLED
    assert ProposalParticipant.objects.filter(proposal=prop, is_active_reservation=True).count() == 0
    assert r1.status == ExchangeRequest.Status.OPEN
    assert r2.status == ExchangeRequest.Status.OPEN

    # Now test execution revalidation: clear s1, create new proposal -> approve WITHOUT execute -> block s1 -> execute fails & cleans up!
    User.objects.filter(pk=s1.pk).update(disciplinary_hold_active=False, disciplinary_hold_reason="")
    prop2 = ExchangeProposal.objects.create(
        institution=institution,
        status=ExchangeProposal.Status.DRAFT,
        cycle_length=2,
        cycle_signature="demo-exec-elig",
        expires_at=timezone.now() + timedelta(days=5),
    )
    ProposalParticipant.objects.create(
        proposal=prop2,
        exchange_request=r1,
        student=s1,
        current_occupancy=r1.current_occupancy,
        proposed_bed=hostel_setup["bed_b"],
        sequence_order=0,
        is_active_reservation=False,
    )
    ProposalParticipant.objects.create(
        proposal=prop2,
        exchange_request=r2,
        student=s2,
        current_occupancy=r2.current_occupancy,
        proposed_bed=hostel_setup["bed_a"],
        sequence_order=1,
        is_active_reservation=False,
    )
    activate_exchange_proposal(proposal_id=prop2.id)
    respond_to_proposal(proposal_id=prop2.id, student=s1, action="accept")
    respond_to_proposal(proposal_id=prop2.id, student=s2, action="accept")
    decide_exchange_proposal(proposal_id=prop2.id, actor=warden_user, decision="approve", auto_execute=False)

    User.objects.filter(pk=s1.pk).update(outstanding_fee_amount=Decimal("650.00"))
    with pytest.raises(ValidationError, match="Outstanding dues: ₹650.00"):
        execute_exchange_transfer(proposal_id=prop2.id, actor=warden_user)
    prop2.refresh_from_db()
    assert prop2.status == ExchangeProposal.Status.CANCELLED
    assert ProposalParticipant.objects.filter(proposal=prop2, is_active_reservation=True).count() == 0

    # Finally: Clear dues, complete exchange, then add dues later -> completed exchange is NEVER reversed!
    User.objects.filter(pk=s1.pk).update(outstanding_fee_amount=Decimal("0.00"))
    r1.refresh_from_db()
    r2.refresh_from_db()
    prop3 = ExchangeProposal.objects.create(
        institution=institution,
        status=ExchangeProposal.Status.DRAFT,
        cycle_length=2,
        cycle_signature="demo-complete-elig",
        expires_at=timezone.now() + timedelta(days=5),
    )
    ProposalParticipant.objects.create(
        proposal=prop3,
        exchange_request=r1,
        student=s1,
        current_occupancy=r1.current_occupancy,
        proposed_bed=hostel_setup["bed_b"],
        sequence_order=0,
        is_active_reservation=False,
    )
    ProposalParticipant.objects.create(
        proposal=prop3,
        exchange_request=r2,
        student=s2,
        current_occupancy=r2.current_occupancy,
        proposed_bed=hostel_setup["bed_a"],
        sequence_order=1,
        is_active_reservation=False,
    )
    activate_exchange_proposal(proposal_id=prop3.id)
    respond_to_proposal(proposal_id=prop3.id, student=s1, action="accept")
    respond_to_proposal(proposal_id=prop3.id, student=s2, action="accept")
    _, prop3, recs = approve_and_execute_exchange_proposal(proposal_id=prop3.id, actor=warden_user)
    assert prop3.status == ExchangeProposal.Status.COMPLETED
    assert len(recs) == 2

    # Post-completion dues do NOT reverse completed exchange
    update_student_fee_disciplinary_status(
        acting_user=warden_user,
        student=s1,
        outstanding_fee_amount="1500.00",
        disciplinary_hold_active=True,
        disciplinary_hold_reason="CONFID-POST-COMPLETE",
        change_reason="Post-completion semester fee posted.",
    )
    prop3.refresh_from_db()
    assert prop3.status == ExchangeProposal.Status.COMPLETED
    assert TransferRecord.objects.filter(proposal=prop3).count() == 2
    assert s1.current_occupancy.bed_id == hostel_setup["bed_b"].id


@pytest.mark.django_db
def test_dean_oversight_screen_filtering_privacy_and_end_to_end_demo(
    client, institution, other_institution, roles, sysadmin_user, warden_user, dean_user, hostel_setup
):
    _setup_policies(institution, require_fee_clearance=True, require_no_disciplinary_hold=True)
    bed_c = Bed.objects.create(
        room=hostel_setup["room"],
        bed_label="Bed C",
        operational_status=OperationalStatus.IN_SERVICE,
    )
    student = _create_verified_student(
        sysadmin_user, name="Demo Student", reg_no="DEMO-S1", email="demo.s1@apex.test"
    )
    assign_student_to_bed(student=student, bed=hostel_setup["bed_a"], created_by=warden_user)

    # 1. Warden adds dues -> exchange becomes blocked -> Dean receives oversight alert
    update_student_fee_disciplinary_status(
        acting_user=warden_user,
        student=student,
        outstanding_fee_amount="2500.00",
        disciplinary_hold_active=False,
        change_reason="Semester hostel mess fee dues pending.",
    )
    report_blocked = check_student_exchange_eligibility(student=student)
    assert report_blocked.is_eligible is False
    assert any("Outstanding dues: ₹2500.00" in r for r in report_blocked.reasons)

    with pytest.raises(ValidationError, match="Outstanding dues: ₹2500.00"):
        create_exchange_request(
            student=student,
            data={"preferred_bed": bed_c, "reason": "Blocked while dues remain."},
        )

    dean_alert = Notification.objects.filter(
        recipient=dean_user,
        notification_type=Notification.NotificationType.ELIGIBILITY_ALERT,
    ).order_by("-created_at").first()
    assert dean_alert is not None
    assert "DEMO-S1" in dean_alert.message
    assert warden_user.full_name in dean_alert.message

    # 2. Warden clears dues with a reason -> eligibility is recalculated & vacant transfer succeeds
    update_student_fee_disciplinary_status(
        acting_user=warden_user,
        student=student,
        outstanding_fee_amount="0.00",
        disciplinary_hold_active=False,
        change_reason="Receipt #REC-8841 verified at accounts office.",
    )
    student.refresh_from_db()
    report_cleared = check_student_exchange_eligibility(student=student)
    assert report_cleared.is_eligible is True
    assert student.fee_status_display == "No outstanding dues"

    vacant_req = create_exchange_request(
        student=student,
        data={"preferred_bed": bed_c, "reason": "Dues cleared, transferring to Bed C."},
    )
    assert vacant_req.status == ExchangeRequest.Status.PENDING_APPROVAL
    approval, tr_rec = approve_and_execute_vacant_transfer(
        request_id=vacant_req.id,
        actor=warden_user,
        remarks="Approved after dues clearance.",
    )
    assert approval.decision == "approved"
    assert tr_rec.new_bed_id == bed_c.id

    # 3. Dean oversight screen: read-only, strictly Dean-only, supports filters + audit detail link
    oversight_url = reverse("accounts:dean_eligibility_audit_list")
    assert can_view_dean_eligibility_oversight(dean_user) is True
    for non_dean in [student, warden_user, sysadmin_user]:
        assert can_view_dean_eligibility_oversight(non_dean) is False
        client.force_login(non_dean)
        assert client.get(oversight_url).status_code == 403

    client.force_login(dean_user)
    resp_all = client.get(oversight_url)
    assert resp_all.status_code == 200
    html_all = resp_all.content.decode()
    assert "Student Fee &amp; Disciplinary Audit Log" in html_all
    assert "Demo Student" in html_all
    assert "2500.00" in html_all

    # Filter by student, hostel, date, and field_changed
    today_str = timezone.localdate().isoformat()
    resp_filtered = client.get(
        oversight_url,
        {
            "q": "DEMO-S1",
            "hostel": str(hostel_setup["hostel"].id),
            "field_changed": StudentEligibilityAuditLog.FieldChanged.OUTSTANDING_FEE_AMOUNT,
            "start_date": today_str,
            "end_date": today_str,
        },
    )
    assert resp_filtered.status_code == 200
    assert resp_filtered.context["page_obj"].paginator.count >= 2

    # Secure detail link from Dean alert works cleanly
    detail_resp = client.get(dean_alert.target_url)
    assert detail_resp.status_code == 200
    assert "Semester hostel mess fee dues pending." in detail_resp.content.decode()
