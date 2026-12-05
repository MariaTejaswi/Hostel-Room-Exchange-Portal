import logging
from datetime import timedelta

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.mail import send_mail
from django.db import transaction
from django.urls import NoReverseMatch, reverse
from django.utils import timezone

from .models import Notification

logger = logging.getLogger(__name__)

_TYPE_TO_CATEGORY = {
    Notification.NotificationType.REQUEST_CREATED: Notification.Category.REQUESTS,
    Notification.NotificationType.REQUEST_UPDATED: Notification.Category.REQUESTS,
    Notification.NotificationType.REQUEST_WITHDRAWN: Notification.Category.REQUESTS,
    Notification.NotificationType.REQUEST_EXPIRED: Notification.Category.REQUESTS,
    Notification.NotificationType.PROPOSAL_CREATED: Notification.Category.PROPOSALS,
    Notification.NotificationType.ACCEPTANCE_REQUIRED: Notification.Category.PROPOSALS,
    Notification.NotificationType.ACCEPTANCE_UPDATED: Notification.Category.PROPOSALS,
    Notification.NotificationType.PROPOSAL_EXPIRED: Notification.Category.PROPOSALS,
    Notification.NotificationType.APPROVAL_UPDATED: Notification.Category.APPROVALS,
    Notification.NotificationType.TRANSFER_COMPLETED: Notification.Category.TRANSFERS,
    Notification.NotificationType.ELIGIBILITY_ALERT: Notification.Category.ELIGIBILITY,
    Notification.NotificationType.INVENTORY_UPDATED: Notification.Category.INVENTORY,
    Notification.NotificationType.SYSTEM_ALERT: Notification.Category.SYSTEM,
}


def _safe_reverse(viewname: str, kwargs: dict | None = None) -> str:
    try:
        return reverse(viewname, kwargs=kwargs or {})
    except NoReverseMatch:
        return ""


def _default_category_for_type(notification_type: str) -> str:
    return _TYPE_TO_CATEGORY.get(notification_type, Notification.Category.GENERAL)


def _default_title_for_type(notification_type: str) -> str:
    try:
        return Notification.NotificationType(notification_type).label
    except ValueError:
        return notification_type.replace("_", " ").title()


def send_email_delivery(*, recipient_email, subject, message):
    """Deliver an email notification via the configured Django email backend."""
    from_email = getattr(settings, "DEFAULT_FROM_EMAIL", "notifications@roomloop.edu")
    try:
        sent = send_mail(
            subject=subject,
            message=message,
            from_email=from_email,
            recipient_list=[recipient_email],
            fail_silently=False,
        )
        if sent:
            logger.info("Email successfully sent to %s: %s", recipient_email, subject)
            return True
        logger.warning("Email backend reported 0 messages delivered to %s", recipient_email)
        return False
    except Exception as exc:
        logger.error("Failed to send email to %s: %s", recipient_email, exc)
        return False


def send_push_delivery(*, recipient, title, body):
    """
    Attempt to deliver a push notification to the recipient.
    Explicitly reports missing external push providers or credentials.
    """
    fcm_key = getattr(settings, "FCM_SERVER_KEY", None)
    webpush_settings = getattr(settings, "WEBPUSH_SETTINGS", None)

    if not fcm_key and not webpush_settings:
        logger.debug(
            "Push notification skipped for user %s: No push provider or credentials configured.",
            getattr(recipient, "pk", None),
        )
        return False, "Push provider unconfigured (no FCM/VAPID credentials)"

    return False, "Push provider integration pending"


def resolve_notification_target_url(notification: Notification, user) -> str:
    """
    Resolve a validated, role- and institution-authorized destination URL for `notification`.
    Ensures clicking a notification never sends a user to an unauthorized endpoint.
    """
    if not user or not getattr(user, "is_authenticated", False):
        return _safe_reverse("accounts:login")

    is_student = getattr(user, "is_student_role", False)
    is_warden = getattr(user, "is_warden_role", False)
    is_chief_warden = getattr(user, "is_chief_warden_role", False)
    is_hostel_admin = getattr(user, "is_hostel_admin_role", False)
    is_dean = getattr(user, "is_dean_role", False)
    is_sysadmin = getattr(user, "is_sysadmin_role", False)

    raw_url = (getattr(notification, "target_url", "") or "").strip()
    if raw_url.startswith("/"):
        # Validate sensitive target routes against role boundaries
        if raw_url.startswith("/oversight/eligibility-audits/"):
            if is_dean:
                return raw_url
        elif raw_url.startswith("/exchange/policies/"):
            if is_hostel_admin:
                return raw_url
        elif raw_url.startswith("/students/"):
            if is_sysadmin or is_dean or is_chief_warden or is_hostel_admin or is_warden:
                return raw_url
        elif raw_url.startswith("/exchange/approvals/"):
            if is_warden or is_chief_warden or is_dean:
                return raw_url
        elif raw_url.startswith("/exchange/proposals/") or raw_url.startswith("/exchange/requests/"):
            if is_student:
                return raw_url
        elif raw_url.startswith("/exchange/transfers/"):
            if is_student or is_warden or is_chief_warden or is_dean or is_hostel_admin:
                return raw_url
        elif raw_url.startswith("/hostels/"):
            if is_warden or is_chief_warden or is_hostel_admin or is_dean:
                return raw_url
        elif raw_url.startswith("/dashboard/") or raw_url.startswith("/profile/"):
            return raw_url

    notif_type = notification.notification_type
    rel_type = (getattr(notification, "related_object_type", "") or "").strip()
    rel_id = (getattr(notification, "related_object_id", "") or "").strip()
    proposal_id = getattr(notification, "proposal_id", None)
    request_id = getattr(notification, "exchange_request_id", None)

    if notif_type == Notification.NotificationType.TRANSFER_COMPLETED:
        if rel_type == "TransferRecord" and rel_id:
            if is_student or is_warden or is_chief_warden or is_dean or is_hostel_admin:
                url = _safe_reverse("exchange:transfer_letter", kwargs={"pk": rel_id})
                if url:
                    return url
        if is_student or is_warden or is_chief_warden or is_dean or is_hostel_admin:
            return _safe_reverse("exchange:my_transfers") or _safe_reverse("exchange:notifications")

    if proposal_id:
        if is_student:
            return _safe_reverse("exchange:proposal_detail", kwargs={"pk": proposal_id})
        if is_warden or is_chief_warden or is_dean:
            return _safe_reverse("exchange:approval_detail", kwargs={"pk": proposal_id})
        if is_hostel_admin:
            return _safe_reverse("hostels:occupancy_list")

    if request_id:
        if is_student:
            return _safe_reverse("exchange:request_detail", kwargs={"pk": request_id})
        if is_warden or is_chief_warden or is_dean:
            req_obj = getattr(notification, "exchange_request", None)
            if rel_type == "VacantTransfer" or (
                req_obj is not None and getattr(req_obj, "request_type", "") == "vacant_transfer"
            ):
                return _safe_reverse("exchange:transfer_approval_detail", kwargs={"pk": request_id})
            return _safe_reverse("exchange:approval_list")
        if is_hostel_admin:
            return _safe_reverse("hostels:occupancy_list")

    if notif_type == Notification.NotificationType.ELIGIBILITY_ALERT:
        if is_dean:
            return _safe_reverse("accounts:dean_eligibility_audit_list")
        if is_student:
            return _safe_reverse("accounts:profile")
        if is_hostel_admin:
            return _safe_reverse("accounts:eligibility_verification_list")

    if notif_type == Notification.NotificationType.INVENTORY_UPDATED:
        if is_student:
            return _safe_reverse("accounts:dashboard_student")
        if is_warden or is_chief_warden or is_hostel_admin or is_dean:
            if rel_type == "StudentOccupancy":
                return _safe_reverse("hostels:occupancy_list")
            return _safe_reverse("hostels:bed_list")

    if notif_type == Notification.NotificationType.SYSTEM_ALERT:
        if is_sysadmin:
            return _safe_reverse("accounts:student_list")
        if is_hostel_admin:
            return _safe_reverse("exchange:policy_settings")
        if is_dean:
            return _safe_reverse("exchange:reports")
        if is_chief_warden or is_warden:
            return _safe_reverse("exchange:approval_list")

    return _safe_reverse("exchange:notifications")


def get_institution_role_recipients(
    institution,
    role_names: list[str] | tuple[str, ...],
    *,
    exclude_user_ids: set | None = None,
) -> list:
    """Resolve active users holding any role in `role_names` within `institution`."""
    if institution is None or not role_names:
        return []
    UserModel = get_user_model()
    qs = UserModel.objects.filter(
        institution=institution,
        is_active=True,
        groups__name__in=list(role_names),
    ).distinct()
    if exclude_user_ids:
        qs = qs.exclude(id__in=list(exclude_user_ids))
    return list(qs)


def get_hostel_warden_recipients(
    institution,
    hostel_ids: set[int] | list[int],
    *,
    fallback_to_chief_warden: bool = False,
    exclude_user_ids: set | None = None,
) -> list:
    """Resolve active Wardens assigned to any hostel in `hostel_ids` within `institution`."""
    if institution is None:
        return []
    clean_ids = [hid for hid in hostel_ids if hid is not None]
    UserModel = get_user_model()
    wardens = []
    if clean_ids:
        from apps.hostels.models import WardenAssignment

        warden_ids = list(
            WardenAssignment.objects.filter(
                hostel_id__in=clean_ids,
                warden__institution=institution,
                warden__groups__name="Warden",
                warden__is_active=True,
            ).values_list("warden_id", flat=True)
        )
        if warden_ids:
            qs = UserModel.objects.filter(id__in=warden_ids, is_active=True).distinct()
            if exclude_user_ids:
                qs = qs.exclude(id__in=list(exclude_user_ids))
            wardens = list(qs)

    if not wardens and fallback_to_chief_warden:
        return get_institution_role_recipients(
            institution,
            ["Chief Warden"],
            exclude_user_ids=exclude_user_ids,
        )
    return wardens


def get_request_authority_recipients(exchange_request, *, include_hostel_admin: bool = False) -> list:
    """
    Resolve operational authorities responsible for `exchange_request`.
    - Cross-hostel vacant transfers -> Chief Wardens (institution).
    - Same-hostel transfers / requests -> Assigned Wardens of source hostel (Chief Warden fallback if unassigned).
    - Optional Hostel Admin inclusion for operational awareness (never as approval authority).
    """
    if not exchange_request or not exchange_request.institution_id:
        return []

    source_hostel = None
    if getattr(exchange_request, "current_occupancy_id", None):
        source_hostel = exchange_request.current_occupancy.bed.room.floor.block.hostel

    dest_hostel = None
    if getattr(exchange_request, "preferred_bed_id", None):
        dest_hostel = exchange_request.preferred_bed.room.floor.block.hostel
    elif getattr(exchange_request, "preferred_hostel_id", None):
        dest_hostel = exchange_request.preferred_hostel

    is_vacant_transfer = exchange_request.request_type == "vacant_transfer"
    is_cross_hostel = bool(source_hostel and dest_hostel and source_hostel.id != dest_hostel.id)

    recipients = []
    if is_vacant_transfer and is_cross_hostel:
        recipients.extend(
            get_institution_role_recipients(exchange_request.institution, ["Chief Warden"])
        )
    elif source_hostel is not None:
        recipients.extend(
            get_hostel_warden_recipients(
                exchange_request.institution,
                {source_hostel.id},
                fallback_to_chief_warden=True,
            )
        )

    if include_hostel_admin:
        recipients.extend(
            get_institution_role_recipients(exchange_request.institution, ["Hostel Administrator"])
        )

    seen = set()
    unique = []
    for u in recipients:
        if u and u.id not in seen:
            seen.add(u.id)
            unique.append(u)
    return unique


def get_proposal_authority_recipients(proposal) -> tuple[list, str]:
    """
    Resolve deciding authority recipients strictly matching proposal scope:
    - Cross-hostel (>1 hostel): Chief Warden only.
    - Same-hostel (1 hostel): Assigned Warden(s) of that hostel (or Chief Warden fallback if unassigned).
    """
    hostel_ids = {
        hid
        for hid in proposal.participants.values_list(
            "current_occupancy__bed__room__floor__block__hostel_id",
            flat=True,
        )
        if hid is not None
    }
    if len(hostel_ids) > 1:
        return (
            get_institution_role_recipients(proposal.institution, ["Chief Warden"]),
            "cross-hostel",
        )
    return (
        get_hostel_warden_recipients(
            proposal.institution,
            hostel_ids,
            fallback_to_chief_warden=True,
        ),
        "same-hostel",
    )


def _dispatch_notification_with_status(
    *,
    recipient,
    notification_type: str,
    message: str,
    title: str = "",
    category: str = "",
    proposal=None,
    exchange_request=None,
    related_object_type: str = "",
    related_object_id: str = "",
    target_url: str = "",
    dedup_key: str = "",
    dedup_window_seconds: int | None = 10,
    send_email: bool = True,
    send_push: bool = True,
    now=None,
) -> tuple[Notification | None, bool]:
    """
    Internal dispatcher returning `(notification, created)`.
    Persists in the database inside a nested savepoint, prevents duplicates,
    and schedules post-commit email/push delivery only when newly created.
    """
    if not recipient or not getattr(recipient, "pk", None):
        return None, False
    if hasattr(recipient, "is_active") and not recipient.is_active:
        return None, False

    now = now or timezone.now()
    resolved_title = (title or _default_title_for_type(notification_type))[:160]
    resolved_category = category or _default_category_for_type(notification_type)
    rel_type = related_object_type
    rel_id = str(related_object_id) if related_object_id else ""

    if not rel_type and proposal is not None:
        rel_type = "ExchangeProposal"
        rel_id = str(proposal.pk)
    elif not rel_type and exchange_request is not None:
        rel_type = "VacantTransfer" if getattr(exchange_request, "request_type", "") == "vacant_transfer" else "ExchangeRequest"
        rel_id = str(exchange_request.pk)

    try:
        with transaction.atomic():
            # De-duplicate identical notifications
            if dedup_key:
                dup_qs = Notification.objects.filter(
                    recipient=recipient,
                    notification_type=notification_type,
                    dedup_key=dedup_key,
                )
                if dedup_window_seconds is not None:
                    dup_qs = dup_qs.filter(created_at__gte=now - timedelta(seconds=dedup_window_seconds))
                existing = dup_qs.first()
                if existing:
                    return existing, False
            else:
                dup_qs = Notification.objects.filter(
                    recipient=recipient,
                    notification_type=notification_type,
                    message=message,
                    proposal=proposal,
                    exchange_request=exchange_request,
                )
                if dedup_window_seconds is not None:
                    dup_qs = dup_qs.filter(created_at__gte=now - timedelta(seconds=dedup_window_seconds))
                existing = dup_qs.first()
                if existing:
                    return existing, False

            notification = Notification(
                recipient=recipient,
                notification_type=notification_type,
                category=resolved_category,
                title=resolved_title,
                message=message,
                target_url=(target_url or "")[:255],
                related_object_type=rel_type[:60],
                related_object_id=rel_id[:64],
                dedup_key=(dedup_key or "")[:128],
                proposal=proposal,
                exchange_request=exchange_request,
            )
            if not notification.target_url:
                notification.target_url = resolve_notification_target_url(notification, recipient)[:255]
            notification.save()
    except Exception:
        logger.exception(
            "Failed persisting notification type=%s for recipient=%s",
            notification_type,
            getattr(recipient, "pk", None),
        )
        return None, False

    if send_email or send_push:
        recipient_email = getattr(recipient, "email", "")
        subject = f"[RoomLoop] {resolved_title}"

        def deliver_channels():
            if send_email and recipient_email:
                send_email_delivery(
                    recipient_email=recipient_email,
                    subject=subject,
                    message=message,
                )
            if send_push:
                send_push_delivery(
                    recipient=recipient,
                    title=subject,
                    body=message,
                )

        transaction.on_commit(deliver_channels)

    return notification, True


def dispatch_notification(
    *,
    recipient,
    notification_type: str,
    message: str,
    title: str = "",
    category: str = "",
    proposal=None,
    exchange_request=None,
    related_object_type: str = "",
    related_object_id: str = "",
    target_url: str = "",
    dedup_key: str = "",
    dedup_window_seconds: int | None = 10,
    send_email: bool = True,
    send_push: bool = True,
    now=None,
):
    """
    Centralized, transaction-safe notification dispatcher.
    """
    notif, _ = _dispatch_notification_with_status(
        recipient=recipient,
        notification_type=notification_type,
        message=message,
        title=title,
        category=category,
        proposal=proposal,
        exchange_request=exchange_request,
        related_object_type=related_object_type,
        related_object_id=related_object_id,
        target_url=target_url,
        dedup_key=dedup_key,
        dedup_window_seconds=dedup_window_seconds,
        send_email=send_email,
        send_push=send_push,
        now=now,
    )
    return notif


def dispatch_proposal_notification(
    *,
    recipient,
    notification_type: str,
    message: str,
    proposal=None,
    exchange_request=None,
    now=None,
    title: str = "",
    target_url: str = "",
    dedup_key: str = "",
):
    """Backward-compatible wrapper around centralized `dispatch_notification`."""
    return dispatch_notification(
        recipient=recipient,
        notification_type=notification_type,
        message=message,
        title=title,
        proposal=proposal,
        exchange_request=exchange_request,
        target_url=target_url,
        dedup_key=dedup_key,
        now=now,
    )


def dispatch_bulk_notifications(
    *,
    recipients,
    notification_type: str,
    message: str,
    title: str = "",
    category: str = "",
    proposal=None,
    exchange_request=None,
    related_object_type: str = "",
    related_object_id: str = "",
    target_url: str = "",
    dedup_key: str = "",
    dedup_window_seconds: int | None = 10,
    exclude_user_ids: set | None = None,
    send_email: bool = False,
    now=None,
) -> list[Notification]:
    """Dispatch the same notification safely to multiple distinct active recipients."""
    seen_ids = set(exclude_user_ids or set())
    created = []
    for recipient in recipients:
        if not recipient or not getattr(recipient, "pk", None):
            continue
        if recipient.pk in seen_ids:
            continue
        seen_ids.add(recipient.pk)
        notif, was_created = _dispatch_notification_with_status(
            recipient=recipient,
            notification_type=notification_type,
            message=message,
            title=title,
            category=category,
            proposal=proposal,
            exchange_request=exchange_request,
            related_object_type=related_object_type,
            related_object_id=related_object_id,
            target_url=target_url,
            dedup_key=dedup_key,
            dedup_window_seconds=dedup_window_seconds,
            send_email=send_email,
            send_push=False,
            now=now,
        )
        if was_created and notif is not None:
            created.append(notif)
    return created


def dispatch_dean_eligibility_alerts(
    *,
    institution,
    message: str,
    target_url: str = "",
) -> int:
    """
    Create persistent in-app oversight notifications for all active Deans of Student
    Welfare in `institution`, scheduling post-commit email delivery via `transaction.on_commit`.

    Resilient by design: if no Dean exists or notification/email delivery fails, logs
    safely without interrupting or rolling back the authoritative eligibility transaction.
    Never include confidential disciplinary notes in `message`.
    """
    if institution is None:
        return 0

    try:
        deans = get_institution_role_recipients(institution, ["Dean of Student Welfare"])
    except Exception:
        logger.exception("Failed resolving Dean recipients for institution %s", getattr(institution, "pk", None))
        return 0

    if not deans:
        return 0

    created = dispatch_bulk_notifications(
        recipients=deans,
        notification_type=Notification.NotificationType.ELIGIBILITY_ALERT,
        title="Student Exchange Eligibility Oversight Alert",
        category=Notification.Category.ELIGIBILITY,
        message=message,
        target_url=target_url,
        related_object_type="StudentEligibilityAuditLog",
        dedup_window_seconds=2,
        send_email=True,
    )
    return len(created)
