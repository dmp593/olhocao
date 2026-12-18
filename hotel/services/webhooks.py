"""Persist authenticated Easypay Generic notifications and run their verified handlers."""

import logging
import re
from datetime import datetime, timedelta

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from hotel.models import (
    BookingRefund,
    BookingRefundRetry,
    EasypayWebhook,
    EasypayWebhookFailure,
    PaymentAttempt,
)
from hotel.services.payments import (
    SINGLE_AUTHORISATION,
    PaymentGatewayError,
    PaymentGatewayUnavailable,
    _notification_fingerprint,
    _provider_id,
    process_payment_notification,
    validate_payment_notification,
)

logger = logging.getLogger(__name__)

SINGLE_OPERATIONS = {SINGLE_AUTHORISATION, "capture"}
SUBSCRIPTION_OPERATIONS = {"subscription_create", "subscription_capture"}
GENERIC_OPERATIONS = SINGLE_OPERATIONS | SUBSCRIPTION_OPERATIONS | {"chargeback", "refund"}
GENERIC_STATUSES = {"success", "failed", "completed"}
GENERIC_DATE = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}[ T][0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(?:\.[0-9]{1,6})?(?:Z|[+-][0-9]{2}:[0-9]{2})?"
)
LEASE_DURATION = timedelta(minutes=5)
MAX_AUTOMATIC_ATTEMPTS = 8


def generic_notification(payload):
    """Select and validate the fields understood by the financial handlers."""
    validate_payment_notification(payload)
    provider_id = _provider_id(payload.get("id"))
    reference = payload.get("key")
    if not reference or re.fullmatch(r"[a-zA-Z0-9_-]{1,100}", reference) is None:
        raise PaymentGatewayError("The payment notification has an invalid merchant reference.")
    event_type = (payload.get("type") or "").lower()
    status = (payload.get("status") or "").lower()
    if event_type not in GENERIC_OPERATIONS or status not in GENERIC_STATUSES:
        raise PaymentGatewayError("Unsupported Easypay Generic notification type or status.")
    messages = payload.get("messages")
    if messages is not None and (
        not isinstance(messages, list) or any(not isinstance(message, str) for message in messages)
    ):
        raise PaymentGatewayError("The Easypay Generic notification messages are invalid.")
    occurred = payload.get("date")
    if not isinstance(occurred, str) or not GENERIC_DATE.fullmatch(occurred):
        raise PaymentGatewayError("The Easypay Generic notification date is invalid.")
    try:
        datetime.fromisoformat(occurred)
    except ValueError:
        raise PaymentGatewayError("The Easypay Generic notification date is invalid.") from None

    transaction_data = payload.get("transaction") or {}
    transaction_type = (transaction_data.get("type") or "").lower()
    if transaction_type and transaction_type != event_type:
        raise PaymentGatewayError("The Easypay notification transaction type does not match.")
    cleaned = {
        "id": provider_id,
        "key": reference,
        "type": event_type,
        "status": status,
        "date": occurred,
    }
    if transaction_data.get("id"):
        cleaned["transaction"] = {"id": _provider_id(transaction_data["id"])}
    return cleaned


def _known_financial_reference(reference, event_type):
    if reference.startswith("activity-"):
        from activities.models import (
            EntitlementRefund,
            OfferingMode,
            ServiceEntitlement,
            SubscriptionCycle,
        )

        if event_type == "refund":
            return (
                SubscriptionCycle.objects.filter(refund_reference=reference).exists()
                or EntitlementRefund.objects.filter(refund_reference=reference).exists()
            )
        purchases = ServiceEntitlement.objects.filter(merchant_reference=reference)
        if event_type in SUBSCRIPTION_OPERATIONS:
            purchases = purchases.filter(offering_mode_snapshot=OfferingMode.SUBSCRIPTION)
        elif event_type in SINGLE_OPERATIONS:
            purchases = purchases.filter(
                offering_mode_snapshot__in=(OfferingMode.PACK, OfferingMode.ONE_OFF)
            )
        return purchases.exists()

    if event_type in SUBSCRIPTION_OPERATIONS:
        return False
    if event_type == "refund":
        return (
            BookingRefund.objects.filter(refund_reference=reference).exists()
            or BookingRefundRetry.objects.filter(reference=reference).exists()
            or PaymentAttempt.objects.filter(refund_reference=reference).exists()
        )
    return PaymentAttempt.objects.filter(merchant_reference=reference).exists()


def receive_easypay_webhook(payload):
    """Acknowledge financial notifications only after the inbox commit succeeds."""
    cleaned = generic_notification(payload)
    if cleaned["type"] == SINGLE_AUTHORISATION:
        _dispatch(cleaned)
        return

    fingerprint = _notification_fingerprint(cleaned)
    with transaction.atomic(durable=True):
        if not _known_financial_reference(cleaned["key"], cleaned["type"]):
            raise PaymentGatewayError("Unknown payment notification reference or operation.")
        EasypayWebhook.objects.get_or_create(
            fingerprint=fingerprint,
            defaults={
                "provider_id": cleaned["id"],
                "reference": cleaned["key"],
                "event_type": cleaned["type"],
                "provider_status": cleaned["status"],
                "provider_date": cleaned["date"],
                "transaction_id": cleaned.get("transaction", {}).get("id", ""),
                "process_after": timezone.now(),
            },
        )


def _dispatch(payload):
    if payload["key"].startswith("activity-"):
        from activities.services.billing import process_activity_notification

        return process_activity_notification(payload)
    return process_payment_notification(payload)


def _notification_payload(notification):
    payload = {
        "id": notification.provider_id,
        "key": notification.reference,
        "type": notification.event_type,
        "status": notification.provider_status,
        "date": notification.provider_date,
    }
    if notification.transaction_id:
        payload["transaction"] = {"id": notification.transaction_id}
    return payload


def _available(now):
    return EasypayWebhook.objects.filter(processed_at__isnull=True).filter(
        Q(lease_until__isnull=True) | Q(lease_until__lte=now)
    )


def drain_easypay_webhooks(limit):
    now = timezone.now()
    due = _available(now).filter(process_after__lte=now).order_by("process_after", "pk")
    outcomes = {"processed": 0, "retry": 0, "review": 0}
    for notification in list(due[:limit]):
        outcome = _process_webhook(notification, now, manual=False)
        if outcome:
            outcomes[outcome] += 1
    return outcomes


def retry_easypay_webhook(pk):
    now = timezone.now()
    notification = (
        _available(now).filter(pk=pk, process_after__isnull=True).exclude(last_failure="").first()
    )
    if notification:
        return _process_webhook(notification, now, manual=True)
    return None


def _process_webhook(notification, now, *, manual):
    candidate = _available(now).filter(pk=notification.pk, attempts=notification.attempts)
    candidate = (
        candidate.filter(process_after__isnull=True)
        if manual
        else candidate.filter(process_after__lte=now)
    )
    if not manual and notification.attempts >= MAX_AUTOMATIC_ATTEMPTS:
        updated = candidate.update(
            process_after=None,
            lease_until=None,
            last_failure=EasypayWebhookFailure.INTERRUPTED,
            last_failure_at=now,
        )
        if updated:
            _log_review(notification, EasypayWebhookFailure.INTERRUPTED)
            return "review"
        return None

    claimed_at = timezone.now()
    lease_until = claimed_at + LEASE_DURATION
    attempt = notification.attempts + 1
    with transaction.atomic(durable=True):
        claimed = candidate.update(
            process_after=claimed_at, lease_until=lease_until, attempts=attempt
        )
    if not claimed:
        return None

    claim = EasypayWebhook.objects.filter(
        pk=notification.pk, attempts=attempt, lease_until=lease_until
    )
    try:
        _dispatch(_notification_payload(notification))
    except PaymentGatewayUnavailable:
        failure = EasypayWebhookFailure.UNAVAILABLE
    except PaymentGatewayError:
        failure = EasypayWebhookFailure.VERIFICATION
    except Exception:
        failure = EasypayWebhookFailure.PROCESSING
    else:
        if claim.update(
            processed_at=timezone.now(),
            process_after=None,
            lease_until=None,
        ):
            return "processed"
        return None

    finished_at = timezone.now()
    retry = not manual and attempt < MAX_AUTOMATIC_ATTEMPTS
    retry_at = finished_at + timedelta(minutes=min(2 ** (attempt - 1), 60)) if retry else None
    if not claim.update(
        process_after=retry_at,
        lease_until=None,
        last_failure=failure,
        last_failure_at=finished_at,
    ):
        return None
    if retry:
        logger.warning(
            "Will retry Easypay webhook",
            extra={"easypay_webhook_id": notification.pk, "failure": failure, "attempt": attempt},
        )
        return "retry"
    _log_review(notification, failure)
    return "review"


def _log_review(notification, failure):
    logger.error(
        "Easypay webhook requires review",
        extra={"easypay_webhook_id": notification.pk, "failure": failure},
    )
