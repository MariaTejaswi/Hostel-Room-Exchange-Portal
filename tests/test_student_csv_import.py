from decimal import Decimal

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse

from apps.accounts.models import StudentEligibilityAuditLog, User
from apps.accounts.services import ROLE_STUDENT, create_user_with_role
from apps.hostels.models import StudentOccupancy


def _upload_csv(client, filename: str, raw_bytes: bytes, content_type: str = "text/csv"):
    upload = SimpleUploadedFile(filename, raw_bytes, content_type=content_type)
    return client.post(reverse("accounts:student_import"), {"csv_file": upload})


@pytest.mark.django_db
def test_csv_import_http_upload_20_records_preview_then_confirm_and_isolation(
    client, sysadmin_user, institution
):
    """
    End-to-end HTTP upload on /students/import/:
    - 20-record valid CSV uploads cleanly without 'empty or missing headers' regression.
    - Preview renders all 20 rows without writing any Student accounts to DB.
    - Confirm import provisions all 20 students with unverified eligibility and no room/bed.
    """
    client.force_login(sysadmin_user)
    initial_user_count = User.objects.count()

    lines = [
        "full_name,registration_number,email,department,program,academic_year,phone_number,claimed_residential_category,outstanding_fee_amount,disciplinary_hold_active,disciplinary_hold_reason"
    ]
    for i in range(1, 21):
        cat = "male" if i % 2 == 1 else "female"
        fee = "0.00" if i % 3 else "750.00"
        hold = "active" if i == 20 else "inactive"
        reason = "Proctor warning notice #20" if i == 20 else ""
        lines.append(
            f"Roster Student {i:02d},2026CS{i:03d},roster{i:02d}@apex.test,\"Computer Science, Block A\",B.Tech,first_year,+91 90000000{i:02d},{cat},{fee},{hold},{reason}"
        )
    csv_bytes = "\n".join(lines).encode("utf-8")

    # Stage 1: Upload & Preview
    resp = _upload_csv(client, "roster_20.csv", csv_bytes)
    assert resp.status_code == 200
    html = resp.content.decode()
    assert "empty or missing headers" not in html.lower()
    assert resp.context["preview_data"] is not None
    assert resp.context["preview_data"]["total_rows"] == 20
    assert resp.context["preview_data"]["valid_count"] == 20
    assert resp.context["preview_data"]["duplicate_count"] == 0
    assert resp.context["preview_data"]["error_count"] == 0
    assert "Roster Student 01" in html
    assert "Roster Student 20" in html
    assert "Confirm &amp; Provision 20 Students" in html or "Confirm & Provision 20 Students" in html

    # Safety guarantee: ZERO database writes before confirmation
    assert User.objects.count() == initial_user_count

    # Stage 2: Explicit Administrator Confirmation
    confirm_resp = client.post(reverse("accounts:student_import"), {"confirm_import": "1"})
    assert confirm_resp.status_code == 302

    created_students = User.objects.filter(
        institution=institution,
        email__startswith="roster",
        email__endswith="@apex.test",
    )
    assert created_students.count() == 20

    # Isolation check: UNVERIFIED residential eligibility and zero room/bed allocations
    assert StudentOccupancy.objects.filter(student__in=created_students).count() == 0
    for s in created_students:
        assert s.residential_eligibility == User.ResidentialEligibility.UNVERIFIED
        assert s.current_occupancy is None
        assert s.groups.filter(name=ROLE_STUDENT).exists()

    s20 = User.objects.get(email="roster20@apex.test")
    assert s20.outstanding_fee_amount == Decimal("0.00")
    assert s20.disciplinary_hold_active is True
    assert s20.disciplinary_hold_reason == "Proctor warning notice #20"
    assert StudentEligibilityAuditLog.objects.filter(
        student=s20, source=StudentEligibilityAuditLog.Source.CSV_IMPORT
    ).count() == 3


@pytest.mark.django_db
def test_csv_import_utf8_bom_crlf_whitespace_case_and_missing_optional_headers(
    client, sysadmin_user, institution
):
    """
    Supports UTF-8, UTF-8 with BOM, Windows CRLF line endings, case/whitespace header normalization,
    blank lines, quoted commas, and omitting optional columns.
    """
    client.force_login(sysadmin_user)

    # Leading blank lines + UTF-8 BOM + mixed-case & padded headers + CRLF + omitted optional cols + accented UTF-8 char
    csv_text = (
        "\r\n"
        "\ufeff  Full_Name , REGISTRATION_NUMBER , Email , Outstanding_Fee_Amount , Disciplinary_Hold_Active \r\n"
        "\r\n"
        "\"José García\",2026BOM01,jose.garcia@apex.test,0.00,inactive\r\n"
        "\"Anya Lindqvist\",2026BOM02,anya.lindqvist@apex.test,1250.50,inactive\r\n"
        "   ,   ,   ,   ,   \r\n"
    )
    csv_bom_bytes = b"\xef\xbb\xbf" + csv_text.lstrip("\ufeff").encode("utf-8")

    resp = _upload_csv(client, "bom_crlf_minimal.csv", csv_bom_bytes)
    assert resp.status_code == 200
    preview = resp.context["preview_data"]
    assert preview is not None
    assert preview["total_rows"] == 2
    assert preview["valid_count"] == 2
    assert preview["error_count"] == 0
    assert preview["valid_rows"][0]["claimed_residential_category"] == "unspecified"

    confirm_resp = client.post(reverse("accounts:student_import"), {"confirm_import": "1"})
    assert confirm_resp.status_code == 302
    assert User.objects.filter(institution=institution, registration_number="2026BOM01").exists()
    assert User.objects.filter(institution=institution, registration_number="2026BOM02").exists()


@pytest.mark.django_db
def test_csv_import_rejects_no_file_empty_file_empty_csv_bad_format_and_missing_headers(
    client, sysadmin_user
):
    """Verify clear, specific messages for missing file, empty file, header-only CSV, unsupported format, and missing required headers."""
    client.force_login(sysadmin_user)
    url = reverse("accounts:student_import")

    # 1. No file selected
    resp_none = client.post(url, {})
    assert resp_none.status_code == 200
    assert "No file selected" in resp_none.content.decode()

    # 2. Empty file (0 bytes)
    resp_empty_file = _upload_csv(client, "empty.csv", b"")
    assert resp_empty_file.status_code == 200
    assert "Uploaded file is empty" in resp_empty_file.content.decode()

    # 3. Whitespace-only CSV
    resp_ws = _upload_csv(client, "whitespace.csv", b"   \r\n  \r\n")
    assert resp_ws.status_code == 200
    assert "Uploaded file is empty" in resp_ws.content.decode()

    # 4. Empty CSV (headers present, zero student rows)
    headers_only = b"full_name,registration_number,email,outstanding_fee_amount,disciplinary_hold_active\r\n"
    resp_headers_only = _upload_csv(client, "headers_only.csv", headers_only)
    assert resp_headers_only.status_code == 200
    assert "contains no student records" in resp_headers_only.content.decode()

    # 5. Unsupported file extension & non-UTF8 encoding
    resp_txt = _upload_csv(client, "roster.txt", b"full_name,email\nAlex,a@b.com\n", content_type="text/plain")
    assert resp_txt.status_code == 200
    assert "Unsupported file format" in resp_txt.content.decode()

    resp_latin1 = _upload_csv(
        client,
        "bad_encoding.csv",
        "full_name,registration_number,email,outstanding_fee_amount,disciplinary_hold_active\nCafé,1,c@d.test,0,inactive\n".encode("utf-16"),
    )
    assert resp_latin1.status_code == 200
    html_enc = resp_latin1.content.decode()
    assert "Unsupported file" in html_enc

    # 6. Missing required headers lists exact missing column names
    missing_cols = b"full_name,outstanding_fee_amount,disciplinary_hold_active\nAlex,0.00,inactive\n"
    resp_missing = _upload_csv(client, "missing_cols.csv", missing_cols)
    assert resp_missing.status_code == 200
    html_missing = resp_missing.content.decode()
    assert "Missing required headers:" in html_missing
    assert "registration_number" in html_missing
    assert "email" in html_missing


@pytest.mark.django_db
def test_csv_import_row_errors_and_duplicates_reported_accurately(
    client, sysadmin_user, institution
):
    """
    Verify row-specific error messages (invalid fee, negative fee, invalid hold status,
    active hold missing reason) and duplicate checks (in-file + DB reg/email) without DB writes.
    """
    create_user_with_role(
        email="existing.student@apex.test",
        full_name="Existing Student",
        role_name=ROLE_STUDENT,
        institution=institution,
        password="TestPassword123!",
        registration_number="EXIST-001",
    )

    client.force_login(sysadmin_user)
    initial_count = User.objects.count()

    csv_payload = (
        "full_name,registration_number,email,outstanding_fee_amount,disciplinary_hold_active,disciplinary_hold_reason\r\n"
        "Valid Row,REG-OK-1,valid.ok1@apex.test,0.00,inactive,\r\n"
        "Bad Fee Row,REG-ERR-1,badfee@apex.test,not_a_number,inactive,\r\n"
        "Neg Fee Row,REG-ERR-2,negfee@apex.test,-250.00,inactive,\r\n"
        "Bad Hold Row,REG-ERR-3,badhold@apex.test,0.00,suspended,\r\n"
        "Missing Reason Row,REG-ERR-4,noreason@apex.test,100.00,active,\r\n"
        "Dup InFile Reg,REG-OK-1,unique.email@apex.test,0.00,inactive,\r\n"
        "Dup InFile Email,REG-UNIQ-2,VALID.OK1@apex.test,0.00,inactive,\r\n"
        "Dup DB Reg,exist-001,new.email.dbreg@apex.test,0.00,inactive,\r\n"
        "Dup DB Email,REG-UNIQ-3,EXISTING.STUDENT@apex.test,0.00,inactive,\r\n"
    ).encode("utf-8")

    resp = _upload_csv(client, "mixed_errors.csv", csv_payload)
    assert resp.status_code == 200
    preview = resp.context["preview_data"]
    assert preview["total_rows"] == 9
    assert preview["valid_count"] == 1
    assert preview["error_count"] == 4
    assert preview["duplicate_count"] == 4

    html = resp.content.decode()
    assert "Invalid fee amount at row 3" in html
    assert "Invalid fee amount at row 4" in html
    assert "Invalid disciplinary status at row 5" in html
    assert "Missing disciplinary hold reason at row 6" in html
    assert "Duplicate registration number" in html
    assert "Duplicate email address" in html
    assert "#3" in html
    assert "#7" in html

    # Confirm NO DB records were created during preview
    assert User.objects.count() == initial_count

    # Cancel clears session preview cleanly without creating anything
    cancel_resp = client.post(reverse("accounts:student_import"), {"cancel_import": "1"})
    assert cancel_resp.status_code == 302
    assert User.objects.count() == initial_count
