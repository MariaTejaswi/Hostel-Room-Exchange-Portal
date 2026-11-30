import pytest
from django.urls import reverse
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.db import connection

from apps.accounts.models import User
from apps.accounts.services import (
    create_user_with_role,
    ROLE_STUDENT,
    ROLE_WARDEN,
    ROLE_CHIEF_WARDEN,
    ROLE_HOSTEL_ADMIN,
    ROLE_DEAN,
    ROLE_SYSADMIN,
)
from apps.hostels.models import Hostel, WardenAssignment
from apps.core.models import AuditLog


@pytest.fixture
def test_users(institution, roles):
    """Seed all 6 role users for performance and auth testing."""
    users = {}
    role_specs = [
        ("student_p5@apex.test", "Student P5", ROLE_STUDENT, "REG-P5-01"),
        ("warden_p5@apex.test", "Warden P5", ROLE_WARDEN, None),
        ("cw_p5@apex.test", "Chief Warden P5", ROLE_CHIEF_WARDEN, None),
        ("admin_p5@apex.test", "Hostel Admin P5", ROLE_HOSTEL_ADMIN, None),
        ("dean_p5@apex.test", "Dean P5", ROLE_DEAN, None),
        ("sysadmin_p5@apex.test", "SysAdmin P5", ROLE_SYSADMIN, None),
    ]
    for email, name, r_name, reg in role_specs:
        u = User.objects.filter(email=email).first()
        if not u:
            u = create_user_with_role(
                email=email,
                full_name=name,
                role_name=r_name,
                institution=institution,
                password="TestPassword123!",
                registration_number=reg,
                residential_eligibility=User.ResidentialEligibility.MALE if r_name == ROLE_STUDENT else User.ResidentialEligibility.UNVERIFIED,
                is_staff=r_name in [ROLE_HOSTEL_ADMIN, ROLE_SYSADMIN],
            )
            if r_name == ROLE_SYSADMIN:
                u.is_superuser = True
                u.save()
        users[r_name] = u
    return users


@pytest.mark.django_db
def test_successful_login_and_redirect_all_six_roles(client, test_users):
    """Verify that all six roles successfully authenticate and redirect to their exact dashboards."""
    expected_dashboards = {
        ROLE_STUDENT: "/dashboard/student/",
        ROLE_WARDEN: "/dashboard/warden/",
        ROLE_CHIEF_WARDEN: "/dashboard/chief-warden/",
        ROLE_HOSTEL_ADMIN: "/dashboard/admin/",
        ROLE_DEAN: "/dashboard/dean/",
        ROLE_SYSADMIN: "/dashboard/sysadmin/",
    }

    for role_name, user in test_users.items():
        resp = client.post(
            reverse("accounts:login"),
            {"email": user.email, "password": "TestPassword123!"},
            follow=True,
        )
        assert resp.status_code == 200
        assert resp.wsgi_request.user.is_authenticated
        assert resp.wsgi_request.user.email == user.email
        assert expected_dashboards[role_name] in resp.redirect_chain[0][0]
        client.logout()


@pytest.mark.django_db
def test_all_dashboards_hide_stale_phase_and_soon_labels(test_users):
    """Completed functionality must not be presented as a future phase."""
    dashboard_urls = {
        ROLE_STUDENT: reverse("accounts:dashboard_student"),
        ROLE_WARDEN: reverse("accounts:dashboard_warden"),
        ROLE_CHIEF_WARDEN: reverse("accounts:dashboard_chief_warden"),
        ROLE_HOSTEL_ADMIN: reverse("accounts:dashboard_admin"),
        ROLE_DEAN: reverse("accounts:dashboard_dean"),
        ROLE_SYSADMIN: reverse("accounts:dashboard_sysadmin"),
    }

    for role_name, url in dashboard_urls.items():
        role_client = Client()
        role_client.force_login(test_users[role_name])
        response = role_client.get(url)

        assert response.status_code == 200
        rendered_html = response.content.decode()
        assert "Phase 1" not in rendered_html
        assert "Phase 2" not in rendered_html
        assert ">Soon<" not in rendered_html.replace(" ", "")


@pytest.mark.django_db
def test_unauthorized_dashboard_access_denied(client, test_users):
    """Verify that unauthorized roles are forbidden from accessing restricted dashboards."""
    student = test_users[ROLE_STUDENT]
    client.force_login(student)

    restricted_urls = [
        reverse("accounts:dashboard_warden"),
        reverse("accounts:dashboard_chief_warden"),
        reverse("accounts:dashboard_admin"),
        reverse("accounts:dashboard_dean"),
        reverse("accounts:dashboard_sysadmin"),
        reverse("accounts:student_list"),
        reverse("accounts:eligibility_verification_list"),
    ]

    for url in restricted_urls:
        resp = client.get(url)
        # Expect HTTP 403 Forbidden
        assert resp.status_code == 403, f"Expected 403 for Student on {url}, got {resp.status_code}"


@pytest.mark.django_db
def test_user_role_instance_caching_isolation(institution, roles):
    """Verify that primary_role caching remains isolated per user instance and cannot leak across roles."""
    u1 = create_user_with_role(
        email="iso1@apex.test", full_name="User 1", role_name=ROLE_STUDENT, institution=institution, password="Password123!", registration_number="REG-ISO-01"
    )
    u2 = create_user_with_role(
        email="iso2@apex.test", full_name="User 2", role_name=ROLE_WARDEN, institution=institution, password="Password123!"
    )

    assert u1.primary_role == "Student"
    assert u2.primary_role == "Warden"
    assert u1.is_student_role is True
    assert u1.is_warden_role is False
    assert u2.is_warden_role is True
    assert u2.is_student_role is False
    assert u1._cached_primary_role == "Student"
    assert u2._cached_primary_role == "Warden"


@pytest.mark.django_db
def test_dashboard_query_count_ceilings(client, test_users, institution):
    """Assert that query counts on all 6 dashboards remain strictly below optimized ceilings."""
    # Assign warden to a hostel
    hostel, _ = Hostel.objects.get_or_create(
        institution=institution, code="W-CEIL-01", defaults={"name": "Ceiling Hostel", "resident_category": Hostel.ResidentCategory.MALE}
    )
    WardenAssignment.objects.get_or_create(warden=test_users[ROLE_WARDEN], hostel=hostel, defaults={"is_primary": True})

    ceilings = {
        ROLE_STUDENT: (reverse("accounts:dashboard_student"), 12),
        ROLE_WARDEN: (reverse("accounts:dashboard_warden"), 30),
        ROLE_CHIEF_WARDEN: (reverse("accounts:dashboard_chief_warden"), 12),
        ROLE_HOSTEL_ADMIN: (reverse("accounts:dashboard_admin"), 12),
        ROLE_SYSADMIN: (reverse("accounts:dashboard_sysadmin"), 10),
        ROLE_DEAN: (reverse("accounts:dashboard_dean"), 10),
    }

    for role_name, (url, max_queries) in ceilings.items():
        user = test_users[role_name]
        c = Client()
        c.force_login(user)

        with CaptureQueriesContext(connection) as ctx:
            resp = c.get(url)

        assert resp.status_code == 200
        query_count = len(ctx.captured_queries)
        assert query_count <= max_queries, (
            f"Query ceiling exceeded for {role_name} on {url}: expected <= {max_queries}, got {query_count}"
        )


@pytest.mark.django_db
def test_password_hasher_upgrades_legacy_1m_pbkdf2_on_login(client, test_users, settings):
    """Verify RoomLoopPBKDF2PasswordHasher uses 310k iterations and upgrades 1M-iteration hashes on login."""
    from django.contrib.auth.hashers import PBKDF2PasswordHasher
    from apps.accounts.hashers import RoomLoopPBKDF2PasswordHasher

    assert RoomLoopPBKDF2PasswordHasher.iterations == 310_000

    user = test_users[ROLE_STUDENT]
    legacy_hash = PBKDF2PasswordHasher().encode("TestPassword123!", PBKDF2PasswordHasher().salt())
    assert legacy_hash.startswith("pbkdf2_sha256$1000000$")
    User.objects.filter(pk=user.pk).update(password=legacy_hash)

    settings.PASSWORD_HASHERS = [
        "apps.accounts.hashers.RoomLoopPBKDF2PasswordHasher",
        "django.contrib.auth.hashers.PBKDF2PasswordHasher",
    ]
    resp = client.post(
        reverse("accounts:login"),
        {"email": user.email, "password": "TestPassword123!"},
        follow=False,
    )
    assert resp.status_code == 302
    assert resp.url == reverse("accounts:dashboard_student")

    user.refresh_from_db()
    assert user.password.startswith("pbkdf2_sha256$310000$")


@pytest.mark.django_db
def test_auth_backend_preloads_institution_and_groups(test_users):
    """Verify RoomLoopModelBackend preloads institution and groups to avoid extra round-trips."""
    from apps.accounts.backends import RoomLoopModelBackend

    backend = RoomLoopModelBackend()
    student = test_users[ROLE_STUDENT]
    loaded_user = backend.get_user(student.pk)
    assert loaded_user is not None

    with CaptureQueriesContext(connection) as ctx:
        _ = loaded_user.institution.name
        _ = loaded_user.primary_role

    assert len(ctx.captured_queries) == 0


@pytest.mark.django_db
def test_student_dashboard_eligible_hostels_no_n_plus_one(client, test_users, institution):
    """Verify verified student dashboard does not trigger N+1 block count queries across eligible hostels."""
    from apps.hostels.models import Block

    student = test_users[ROLE_STUDENT]
    for i in range(6):
        h = Hostel.objects.create(
            institution=institution,
            code=f"ELIG-{i:02d}",
            name=f"Eligible Boys Hostel {i}",
            resident_category=Hostel.ResidentCategory.MALE,
            status=Hostel.Status.ACTIVE,
        )
        Block.objects.create(hostel=h, name="Block A", code="BA")

    client.force_login(student)
    with CaptureQueriesContext(connection) as ctx:
        resp = client.get(reverse("accounts:dashboard_student"))

    assert resp.status_code == 200
    assert len(ctx.captured_queries) <= 12
    html = resp.content.decode("utf-8")
    assert "1 Block" in html


@pytest.mark.django_db
def test_dashboard_stats_match_correlated_queryset_stats(institution, test_users, hostel_setup):
    """Verify optimized dashboard hostel stats match correlated queryset annotations exactly."""
    from apps.hostels.selectors import get_hostel_queryset_with_stats, get_hostels_with_dashboard_stats
    from apps.hostels.models import StudentOccupancy

    StudentOccupancy.objects.create(
        institution=institution,
        student=test_users[ROLE_STUDENT],
        bed=hostel_setup["bed_a"],
        status=StudentOccupancy.OccupancyStatus.ACTIVE,
    )

    qs_hostels = {h.id: h for h in get_hostel_queryset_with_stats(institution=institution)}
    fast_hostels = {h.id: h for h in get_hostels_with_dashboard_stats(institution=institution)}

    assert set(qs_hostels.keys()) == set(fast_hostels.keys())
    for hid, qh in qs_hostels.items():
        fh = fast_hostels[hid]
        assert fh.total_rooms == qh.total_rooms
        assert fh.total_beds == qh.total_beds
        assert fh.occupied_beds == qh.occupied_beds
        assert fh.maintenance_beds == qh.maintenance_beds
        assert fh.available_beds == qh.available_beds


@pytest.mark.django_db
def test_exchange_request_create_page_avoids_room_bed_n_plus_one(client, test_users, institution, hostel_setup):
    """Verify exchange request creation page query count stays bounded regardless of rooms/beds on floor."""
    from apps.hostels.models import Bed, Room, StudentOccupancy

    floor = hostel_setup["floor"]
    for idx in range(8):
        room = Room.objects.create(
            floor=floor,
            room_number=f"PERF-{idx:02d}",
            room_type=Room.RoomType.DOUBLE,
        )
        Bed.objects.create(room=room, bed_label="Bed A")
        Bed.objects.create(room=room, bed_label="Bed B")

    student = test_users[ROLE_STUDENT]
    StudentOccupancy.objects.create(
        institution=institution,
        student=student,
        bed=hostel_setup["bed_a"],
        status=StudentOccupancy.OccupancyStatus.ACTIVE,
    )

    client.force_login(student)
    with CaptureQueriesContext(connection) as ctx:
        resp = client.get(reverse("exchange:request_create"))

    assert resp.status_code == 200
    assert len(ctx.captured_queries) <= 22


@pytest.mark.django_db
def test_dashboard_stats_api_matches_role_dashboard_totals(client, test_users, institution, hostel_setup):
    """Verify lightweight dashboard_stats_api_view totals match full role dashboard context."""
    from apps.hostels.models import StudentOccupancy
    from apps.hostels.selectors import (
        get_admin_dashboard_context,
        get_chief_warden_dashboard_context,
        get_dean_dashboard_context,
        get_warden_dashboard_context,
    )

    WardenAssignment.objects.get_or_create(warden=test_users[ROLE_WARDEN], hostel=hostel_setup["hostel"])
    StudentOccupancy.objects.create(
        institution=institution,
        student=test_users[ROLE_STUDENT],
        bed=hostel_setup["bed_a"],
        status=StudentOccupancy.OccupancyStatus.ACTIVE,
    )

    checks = [
        (ROLE_WARDEN, get_warden_dashboard_context, ("vacant_beds", "pending_reviews_count", "occupied_beds", "total_beds", "total_rooms")),
        (ROLE_CHIEF_WARDEN, get_chief_warden_dashboard_context, ("total_hostels", "total_beds", "occupied_beds", "available_beds", "cross_hostel_requests_count")),
        (ROLE_HOSTEL_ADMIN, get_admin_dashboard_context, ("total_hostels", "total_rooms", "total_beds", "occupied_beds", "available_beds")),
        (ROLE_DEAN, get_dean_dashboard_context, ("total_hostels", "total_rooms", "total_beds", "occupied_beds", "available_beds")),
    ]

    for role_name, ctx_fn, keys in checks:
        user = test_users[role_name]
        client.force_login(user)
        with CaptureQueriesContext(connection) as ctx:
            resp = client.get(reverse("accounts:dashboard_stats_api"))
        assert resp.status_code == 200
        assert len(ctx.captured_queries) <= 12
        payload = resp.json()["stats"]
        expected = ctx_fn(user)
        for key in keys:
            assert payload[key] == expected[key]


@pytest.mark.django_db
def test_bed_list_view_avoids_occupancy_n_plus_one(client, test_users, institution, hostel_setup):
    """Verify /beds/ avoids per-bed StudentOccupancy EXISTS queries."""
    from apps.hostels.models import Bed, StudentOccupancy

    room = hostel_setup["room"]
    for i in range(10):
        Bed.objects.create(room=room, bed_label=f"PerfBed-{i}")

    StudentOccupancy.objects.create(
        institution=institution,
        student=test_users[ROLE_STUDENT],
        bed=hostel_setup["bed_a"],
        status=StudentOccupancy.OccupancyStatus.ACTIVE,
    )

    client.force_login(test_users[ROLE_HOSTEL_ADMIN])
    with CaptureQueriesContext(connection) as ctx:
        resp = client.get(reverse("hostels:bed_list"))

    assert resp.status_code == 200
    assert len(ctx.captured_queries) <= 10


