from datetime import timedelta

import pytest
from django.core import mail
from django.db import transaction
from django.test import TransactionTestCase
from django.urls import reverse
from django.utils import timezone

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
    verify_student_eligibility,
)
from apps.core.models import Institution
from apps.exchange.models import (
    ExchangeProposal,
    ExchangeRequest,
    Notification,
    PolicyRule,
    ProposalParticipant,
)
from apps.exchange.notifications import dispatch_notification
from apps.exchange.services import (
    activate_exchange_proposal,
    approve_and_execute_exchange_proposal,
    approve_and_execute_vacant_transfer,
    create_exchange_request,
    decide_exchange_proposal,
    expire_exchange_requests,
    notify_pending_and_overdue_approvals,
    reject_vacant_transfer,
    respond_to_proposal,
    run_exchange_matching,
    update_exchange_request,
    update_institution_exchange_policy,
    withdraw_exchange_request,
)
from apps.exchange.tasks import notify_overdue_approvals_task
from apps.hostels.models import (
    Bed,
    Block,
    Floor,
    Hostel,
    OperationalStatus,
    Room,
    WardenAssignment,
)
from apps.hostels.services import (
    assign_student_to_bed,
    release_student_occupancy,
    update_bed_status,
)


def _configure_policies(institution):
    defaults = {
        PolicyRule.Key.COOLING_OFF_DAYS: 0,
        PolicyRule.Key.REQUEST_VALIDITY_DAYS: 30,
        PolicyRule.Key.REQUIRE_FEE_CLEARANCE: False,
        PolicyRule.Key.REQUIRE_NO_DISCIPLINARY_HOLD: False,
        PolicyRule.Key.PROPOSAL_ACCEPTANCE_WINDOW_HOURS: 48,
        PolicyRule.Key.MAX_CYCLE_LENGTH: 5,
    }
    for key, val in defaults.items():
        PolicyRule.objects.update_or_create(
            institution=institution,
            key=key,
            defaults={"value": {"value": val}, "is_active": True},
        )


def _setup_two_hostels_env(institution):
    ensure_roles_exist()
    sysadmin = create_user_with_role(
        email="notif.sysadmin@apex.test",
        full_name="Notif Sysadmin",
        role_name=ROLE_SYSADMIN,
        institution=institution,
        password="TestPassword123!",
        is_staff=True,
    )
    hostel_admin = create_user_with_role(
        email="notif.hadmin@apex.test",
        full_name="Notif Hostel Admin",
        role_name=ROLE_HOSTEL_ADMIN,
        institution=institution,
        password="TestPassword123!",
        is_staff=True,
    )
    warden_a = create_user_with_role(
        email="notif.wardena@apex.test",
        full_name="Warden Alpha",
        role_name=ROLE_WARDEN,
        institution=institution,
        password="TestPassword123!",
    )
    warden_b = create_user_with_role(
        email="notif.wardenb@apex.test",
        full_name="Warden Beta",
        role_name=ROLE_WARDEN,
        institution=institution,
        password="TestPassword123!",
    )
    chief_warden = create_user_with_role(
        email="notif.chief@apex.test",
        full_name="Chief Warden",
        role_name=ROLE_CHIEF_WARDEN,
        institution=institution,
        password="TestPassword123!",
    )
    dean = create_user_with_role(
        email="notif.dean@apex.test",
        full_name="Dean Welfare",
        role_name=ROLE_DEAN,
        institution=institution,
        password="TestPassword123!",
    )

    h_a = Hostel.objects.create(
        institution=institution,
        name="Hostel Alpha",
        code="H-ALP",
        resident_category=Hostel.ResidentCategory.MALE,
    )
    h_b = Hostel.objects.create(
        institution=institution,
        name="Hostel Beta",
        code="H-BET",
        resident_category=Hostel.ResidentCategory.MALE,
    )
    WardenAssignment.objects.create(warden=warden_a, hostel=h_a, is_primary=True)
    WardenAssignment.objects.create(warden=warden_b, hostel=h_b, is_primary=True)

    blk_a = Block.objects.create(hostel=h_a, name="Block A", code="BA")
    flr_a = Floor.objects.create(block=blk_a, floor_number=1, floor_label="Floor 1")
    rm_a = Room.objects.create(floor=flr_a, room_number="101", room_type=Room.RoomType.DOUBLE)
    bed_a1 = Bed.objects.create(room=rm_a, bed_label="Bed A", operational_status=OperationalStatus.IN_SERVICE)
    bed_a2 = Bed.objects.create(room=rm_a, bed_label="Bed B", operational_status=OperationalStatus.IN_SERVICE)
    bed_a3 = Bed.objects.create(
        room=Room.objects.create(floor=flr_a, room_number="102", room_type=Room.RoomType.DOUBLE),
        bed_label="Bed A",
        operational_status=OperationalStatus.IN_SERVICE,
    )

    blk_b = Block.objects.create(hostel=h_b, name="Block B", code="BB")
    flr_b = Floor.objects.create(block=blk_b, floor_number=1, floor_label="Floor 1")
    rm_b = Room.objects.create(floor=flr_b, room_number="201", room_type=Room.RoomType.DOUBLE)
    bed_b1 = Bed.objects.create(room=rm_b, bed_label="Bed A", operational_status=OperationalStatus.IN_SERVICE)

    students = []
    for idx in range(1, 4):
        st = create_student_account(
            acting_user=sysadmin,
            full_name=f"Student {idx}",
            registration_number=f"NREG-0{idx}",
            email=f"nstudent{idx}@apex.test",
            claimed_residential_category="male",
            outstanding_fee_amount="0.00",
            disciplinary_hold_active=False,
        )
        verify_student_eligibility(
            acting_user=hostel_admin,
            student=st,
            new_eligibility="male",
            reason="Verified for hostel accommodation.",
        )
        students.append(st)

    assign_student_to_bed(student=students[0], bed=bed_a1, created_by=warden_a)
    assign_student_to_bed(student=students[1], bed=bed_a2, created_by=warden_a)
    assign_student_to_bed(student=students[2], bed=bed_b1, created_by=warden_b)

    return {
        "sysadmin": sysadmin,
        "hostel_admin": hostel_admin,
        "warden_a": warden_a,
        "warden_b": warden_b,
        "chief_warden": chief_warden,
        "dean": dean,
        "h_a": h_a,
        "h_b": h_b,
        "bed_a1": bed_a1,
        "bed_a2": bed_a2,
        "bed_a3": bed_a3,
        "bed_b1": bed_b1,
        "students": students,
    }


@pytest.mark.django_db
def test_request_lifecycle_notifications_create_update_withdraw_expire_and_vacant_transfer(institution):
    _configure_policies(institution)
    env = _setup_two_hostels_env(institution)
    s1 = env["students"][0]
    warden_a = env["warden_a"]
    warden_b = env["warden_b"]

    # 1. Student creates open exchange request -> Student + assigned Warden A + Hostel Admin notified; unassigned Warden B NOT notified
    Notification.objects.all().delete()
    req = create_exchange_request(
        student=s1,
        data={"preferred_bed": env["bed_a2"], "reason": "Prefer moving to Bed B."},
        direct_invitation=False,
    )
    assert Notification.objects.filter(
        recipient=s1,
        exchange_request=req,
        notification_type=Notification.NotificationType.REQUEST_CREATED,
    ).exists()
    assert Notification.objects.filter(
        recipient=warden_a,
        exchange_request=req,
        notification_type=Notification.NotificationType.REQUEST_CREATED,
    ).exists()
    assert not Notification.objects.filter(recipient=warden_b, exchange_request=req).exists()

    # 2. Student updates request -> Student + assigned Warden A notified
    Notification.objects.all().delete()
    req = update_exchange_request(
        exchange_request=req,
        student=s1,
        data={"preferred_hostel": env["h_a"], "reason": "Updated preference reason."},
    )
    assert Notification.objects.filter(
        recipient=s1,
        exchange_request=req,
        notification_type=Notification.NotificationType.REQUEST_UPDATED,
    ).exists()
    assert Notification.objects.filter(
        recipient=warden_a,
        exchange_request=req,
        notification_type=Notification.NotificationType.REQUEST_UPDATED,
    ).exists()

    # 3. Student withdraws request -> Student + relevant reviewers notified
    Notification.objects.all().delete()
    withdraw_exchange_request(exchange_request=req, student=s1)
    assert Notification.objects.filter(
        recipient=s1,
        exchange_request=req,
        notification_type=Notification.NotificationType.REQUEST_WITHDRAWN,
    ).exists()
    assert Notification.objects.filter(
        recipient=warden_a,
        exchange_request=req,
        notification_type=Notification.NotificationType.REQUEST_WITHDRAWN,
    ).exists()

    # 4. Vacant-bed transfer request -> responsible authority (Warden A for same-hostel) notified immediately
    Notification.objects.all().delete()
    vt_req = create_exchange_request(
        student=s1,
        data={"preferred_bed": env["bed_a3"], "reason": "Move to vacant Room 102 Bed A."},
    )
    assert vt_req.status == ExchangeRequest.Status.PENDING_APPROVAL
    assert Notification.objects.filter(
        recipient=warden_a,
        exchange_request=vt_req,
        notification_type=Notification.NotificationType.APPROVAL_UPDATED,
    ).exists()

    # Reject vacant transfer -> Student receives rejection notification
    reject_vacant_transfer(request_id=vt_req.id, actor=warden_a, remarks="Maintenance scheduled.")
    assert Notification.objects.filter(
        recipient=s1,
        exchange_request=vt_req,
        notification_type=Notification.NotificationType.APPROVAL_UPDATED,
        message__icontains="rejected",
    ).exists()

    # Approve & execute a new vacant transfer -> Student + Hostel Admin notified TRANSFER_COMPLETED
    vt_req2 = create_exchange_request(
        student=s1,
        data={"preferred_bed": env["bed_a3"], "reason": "Re-submit vacant transfer."},
    )
    Notification.objects.all().delete()
    approve_and_execute_vacant_transfer(request_id=vt_req2.id, actor=warden_a, remarks="Cleared.")
    assert Notification.objects.filter(
        recipient=s1,
        exchange_request=vt_req2,
        notification_type=Notification.NotificationType.TRANSFER_COMPLETED,
    ).exists()
    assert Notification.objects.filter(
        recipient=env["hostel_admin"],
        exchange_request=vt_req2,
        notification_type=Notification.NotificationType.TRANSFER_COMPLETED,
    ).exists()

    # 5. Expiry notification
    exp_req = create_exchange_request(
        student=s1,
        data={"preferred_hostel": env["h_b"], "reason": "Checking expiry notifications."},
    )
    now = timezone.now()
    ExchangeRequest.objects.filter(pk=exp_req.pk).update(
        created_at=now - timedelta(days=40),
        expires_at=now - timedelta(days=2),
    )
    Notification.objects.all().delete()
    expired_cnt, _ = expire_exchange_requests(institution=institution, now=now)
    assert expired_cnt == 1
    assert Notification.objects.filter(
        recipient=s1,
        exchange_request=exp_req,
        notification_type=Notification.NotificationType.REQUEST_EXPIRED,
    ).count() == 1


@pytest.mark.django_db
def test_multi_party_cycle_and_chief_warden_cross_hostel_transfer_notifications(institution):
    _configure_policies(institution)
    env = _setup_two_hostels_env(institution)
    s1, s2, s3 = env["students"]

    # 3-way cross-hostel cycle: s1 (Alpha a1) -> a2 (s2) -> b1 (s3) -> a1 (s1)
    create_exchange_request(
        student=s1,
        data={"preferred_bed": env["bed_a2"], "reason": "Cycle step 1"},
        direct_invitation=False,
    )
    create_exchange_request(
        student=s2,
        data={"preferred_bed": env["bed_b1"], "reason": "Cycle step 2"},
        direct_invitation=False,
    )
    create_exchange_request(
        student=s3,
        data={"preferred_bed": env["bed_a1"], "reason": "Cycle step 3"},
        direct_invitation=False,
    )

    Notification.objects.all().delete()
    res = run_exchange_matching(institution=institution, persist_candidates=True)
    assert res.metrics.total_candidates >= 1
    draft = ExchangeProposal.objects.filter(institution=institution, status=ExchangeProposal.Status.DRAFT).first()
    prop = activate_exchange_proposal(proposal_id=draft.id)

    # All 3 participants receive ACCEPTANCE_REQUIRED
    assert Notification.objects.filter(
        proposal=prop,
        notification_type=Notification.NotificationType.ACCEPTANCE_REQUIRED,
    ).count() == 3

    # Participant 1 accepts -> others receive ACCEPTANCE_UPDATED
    respond_to_proposal(proposal_id=prop.id, student=s1, action="accept")
    assert Notification.objects.filter(
        recipient=s2,
        proposal=prop,
        notification_type=Notification.NotificationType.ACCEPTANCE_UPDATED,
    ).exists()

    # Partial then unanimous acceptance -> Chief Warden receives pending approval; Wardens do NOT get APPROVAL_UPDATED
    respond_to_proposal(proposal_id=prop.id, student=s2, action="accept")
    respond_to_proposal(proposal_id=prop.id, student=s3, action="accept")
    assert Notification.objects.filter(
        recipient=env["chief_warden"],
        proposal=prop,
        notification_type=Notification.NotificationType.APPROVAL_UPDATED,
    ).exists()
    assert not Notification.objects.filter(
        recipient=env["warden_a"],
        proposal=prop,
        notification_type=Notification.NotificationType.APPROVAL_UPDATED,
    ).exists()

    # Chief Warden approves & executes cross-hostel cycle ->
    # All 3 students + involved Wardens (Alpha & Beta) + Hostel Admin + Dean receive TRANSFER_COMPLETED!
    Notification.objects.all().delete()
    approve_and_execute_exchange_proposal(
        proposal_id=prop.id,
        actor=env["chief_warden"],
        remarks="Cross-hostel cycle executed.",
    )
    for recipient in [s1, s2, s3, env["warden_a"], env["warden_b"], env["hostel_admin"], env["dean"]]:
        assert Notification.objects.filter(
            recipient=recipient,
            proposal=prop,
            notification_type=Notification.NotificationType.TRANSFER_COMPLETED,
        ).exists()


@pytest.mark.django_db
def test_overdue_approval_reminders_inventory_policy_and_deduplication(institution):
    _configure_policies(institution)
    env = _setup_two_hostels_env(institution)
    s1 = env["students"][0]
    warden_a = env["warden_a"]

    # Overdue vacant transfer (> 24h) -> notify_pending_and_overdue_approvals alerts authority once/day
    vt = create_exchange_request(
        student=s1,
        data={"preferred_bed": env["bed_a3"], "reason": "Stale approval test"},
    )
    now = timezone.now()
    ExchangeRequest.objects.filter(pk=vt.pk).update(submitted_at=now - timedelta(hours=30))
    Notification.objects.all().delete()
    dispatched = notify_pending_and_overdue_approvals(institution=institution, now=now)
    assert dispatched >= 1
    assert Notification.objects.filter(
        recipient=warden_a,
        exchange_request=vt,
        title="Pending Vacant Transfer Reminder",
    ).count() == 1
    # Repeated run same day is deduplicated
    assert notify_pending_and_overdue_approvals(institution=institution, now=now) == 0
    assert notify_overdue_approvals_task()["status"] == "success"

    # Bed status update -> Warden & Hostel Admin receive INVENTORY_UPDATED
    Notification.objects.all().delete()
    update_bed_status(
        bed=env["bed_a3"],
        new_status=OperationalStatus.MAINTENANCE,
        acting_user=env["hostel_admin"],
    )
    assert Notification.objects.filter(
        recipient=warden_a,
        notification_type=Notification.NotificationType.INVENTORY_UPDATED,
    ).exists()

    # Policy change -> Chief Warden, Warden, Dean, SysAdmin receive SYSTEM_ALERT
    Notification.objects.all().delete()
    update_institution_exchange_policy(
        institution=institution,
        key=PolicyRule.Key.REQUEST_VALIDITY_DAYS,
        value=21,
        acting_user=env["hostel_admin"],
    )
    for user in [warden_a, env["chief_warden"], env["dean"], env["sysadmin"]]:
        assert Notification.objects.filter(
            recipient=user,
            notification_type=Notification.NotificationType.SYSTEM_ALERT,
        ).exists()

    # Occupancy release -> Student + Hostel Admin notified
    Notification.objects.all().delete()
    occ = s1.current_occupancy
    release_student_occupancy(
        occupancy_id=occ.id,
        release_reason="Graduating semester checkout.",
        acting_user=warden_a,
    )
    assert Notification.objects.filter(
        recipient=s1,
        notification_type=Notification.NotificationType.INVENTORY_UPDATED,
    ).exists()
    assert Notification.objects.filter(
        recipient=env["hostel_admin"],
        notification_type=Notification.NotificationType.INVENTORY_UPDATED,
    ).exists()


@pytest.mark.django_db
def test_api_endpoints_permissions_ordering_open_dismiss_and_all_6_dashboards(client, institution):
    _configure_policies(institution)
    env = _setup_two_hostels_env(institution)
    s1, s2, _ = env["students"]

    # Create a direct proposal so s2 has an actionable proposal notification
    req = create_exchange_request(
        student=s1,
        data={"preferred_bed": env["bed_a2"], "reason": "Direct test"},
    )
    prop = ExchangeProposal.objects.get(institution=institution)

    # All 6 dashboards include universal notification bell + API attributes
    dashboards = [
        (s2, "accounts:dashboard_student"),
        (env["warden_a"], "accounts:dashboard_warden"),
        (env["chief_warden"], "accounts:dashboard_chief_warden"),
        (env["hostel_admin"], "accounts:dashboard_admin"),
        (env["dean"], "accounts:dashboard_dean"),
        (env["sysadmin"], "accounts:dashboard_sysadmin"),
    ]
    for user_obj, url_name in dashboards:
        client.force_login(user_obj)
        resp = client.get(reverse(url_name))
        assert resp.status_code == 200
        html = resp.content.decode()
        assert 'id="notification-bell-container"' in html
        assert reverse("exchange:notifications_api") in html

    # Student 2 checks JSON API: latest first, accurate unread_count, validated proposal target_url
    client.force_login(s2)
    extra_notif = dispatch_notification(
        recipient=s2,
        notification_type=Notification.NotificationType.SYSTEM_ALERT,
        title="Newest Alert",
        message="Latest portal update.",
    )
    api_resp = client.get(reverse("exchange:notifications_api"))
    assert api_resp.status_code == 200
    payload = api_resp.json()
    assert payload["status"] == "ok"
    assert payload["unread_count"] >= 2
    assert payload["notifications"][0]["id"] == str(extra_notif.id)

    count_resp = client.get(reverse("exchange:notifications_unread_count_api"))
    assert count_resp.status_code == 200
    assert count_resp.json()["unread_count"] == payload["unread_count"]

    # Click-to-open marks notification as read & redirects cleanly to authorized destination
    prop_notif = Notification.objects.filter(recipient=s2, proposal=prop).first()
    assert prop_notif is not None and prop_notif.read_at is None
    open_resp = client.get(reverse("exchange:notification_open", kwargs={"pk": prop_notif.id}))
    assert open_resp.status_code == 302
    assert open_resp["Location"] == reverse("exchange:proposal_detail", kwargs={"pk": prop.id})
    prop_notif.refresh_from_db()
    assert prop_notif.read_at is not None

    # Security: Student 1 CANNOT open, mark read, or dismiss Student 2's notification
    client.force_login(s1)
    assert client.get(reverse("exchange:notification_open", kwargs={"pk": extra_notif.id})).status_code == 403
    assert client.post(
        reverse("exchange:notifications_mark_read"),
        {"notification_id": str(extra_notif.id)},
    ).status_code == 403
    assert client.post(
        reverse("exchange:notifications_dismiss"),
        {"notification_id": str(extra_notif.id)},
    ).status_code == 403

    # Dismiss owned read notification works cleanly
    client.force_login(s2)
    dismiss_resp = client.post(
        reverse("exchange:notifications_dismiss"),
        {"notification_id": str(prop_notif.id)},
        HTTP_X_REQUESTED_WITH="XMLHttpRequest",
    )
    assert dismiss_resp.status_code == 200
    assert not Notification.objects.filter(id=prop_notif.id).exists()

    # Mark all read sets unread count to 0
    mark_all = client.post(
        reverse("exchange:notifications_mark_read"),
        {},
        HTTP_X_REQUESTED_WITH="XMLHttpRequest",
    )
    assert mark_all.status_code == 200
    assert mark_all.json()["unread_count"] == 0
    assert req is not None


class NotificationTransactionRollbackTests(TransactionTestCase):
    """Verify rolled-back transactions generate ZERO DB notifications or emails."""

    def setUp(self):
        ensure_roles_exist()
        self.inst = Institution.objects.create(
            code="NOTIF-TX",
            name="Tx Notif University",
            contact_email="txnotif@univ.test",
            is_active=True,
        )
        _configure_policies(self.inst)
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
        self.hostel = Hostel.objects.create(
            institution=self.inst,
            name="Tx Hostel",
            code="TX-H1",
            resident_category=Hostel.ResidentCategory.MALE,
        )
        WardenAssignment.objects.create(warden=self.warden, hostel=self.hostel, is_primary=True)
        blk = Block.objects.create(hostel=self.hostel, name="B1", code="B1")
        flr = Floor.objects.create(block=blk, floor_number=1, floor_label="1F")
        rm = Room.objects.create(floor=flr, room_number="101", room_type=Room.RoomType.DOUBLE)
        self.bed_a = Bed.objects.create(room=rm, bed_label="Bed A", operational_status=OperationalStatus.IN_SERVICE)
        self.bed_b = Bed.objects.create(room=rm, bed_label="Bed B", operational_status=OperationalStatus.IN_SERVICE)
        self.student = create_student_account(
            acting_user=self.sysadmin,
            full_name="Tx Student",
            registration_number="TX-101",
            email="tx.student@univ.test",
            outstanding_fee_amount="0.00",
            disciplinary_hold_active=False,
        )
        self.student.residential_eligibility = "male"
        self.student.save(update_fields=["residential_eligibility"])
        assign_student_to_bed(student=self.student, bed=self.bed_a, created_by=self.warden)

    def test_rolled_back_exchange_creates_zero_notifications_or_emails(self):
        Notification.objects.all().delete()
        mail.outbox.clear()

        with pytest.raises(RuntimeError, match="abort tx"):
            with transaction.atomic():
                create_exchange_request(
                    student=self.student,
                    data={"preferred_bed": self.bed_b, "reason": "Should rollback cleanly."},
                )
                raise RuntimeError("abort tx")

        assert Notification.objects.count() == 0
        assert len(mail.outbox) == 0

        # Committed request succeeds cleanly even without Celery/Redis broker running
        req = create_exchange_request(
            student=self.student,
            data={"preferred_bed": self.bed_b, "reason": "Committed vacant transfer."},
        )
        assert Notification.objects.filter(recipient=self.student, exchange_request=req).exists()
        assert Notification.objects.filter(recipient=self.warden, exchange_request=req).exists()
        assert len(mail.outbox) >= 1
