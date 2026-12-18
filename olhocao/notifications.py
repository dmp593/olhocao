import logging
from datetime import timedelta
from enum import Enum

from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from accounts.models import NotificationDelivery

logger = logging.getLogger(__name__)
CLAIM_DURATION = timedelta(minutes=5)
RETRY_DELAY = timedelta(minutes=15)


class NotificationDisposition(Enum):
    WAIT = "wait"
    DISCARD = "discard"


def notification_recipient(email):
    email = str(email or "").strip()
    try:
        validate_email(email)
    except ValidationError:
        return None
    return email


def queue_notification(record, name):
    delivery, _ = NotificationDelivery.objects.using(record._state.db).get_or_create(
        record_type=record._meta.label_lower,
        record_id=str(record.pk),
        name=name,
        defaults={"next_attempt_at": timezone.now()},
    )
    return delivery


def available_deliveries(now, *, only_due=False):
    available = NotificationDelivery.objects.filter(
        sent_at__isnull=True,
        discarded_at__isnull=True,
    ).filter(Q(claimed_until__isnull=True) | Q(claimed_until__lte=now))
    if only_due:
        available = available.filter(Q(next_attempt_at__isnull=True) | Q(next_attempt_at__lte=now))
    return available


def deliver_notification(record, name, send, *, sent_at_field=None, only_due=False):
    """Send once per record and name, retrying failures without locking payment rows."""
    database = record._state.db
    deliveries = NotificationDelivery.objects.using(database)
    if sent_at_field and (legacy_sent_at := getattr(record, sent_at_field)):
        available_deliveries(timezone.now()).using(database).filter(
            record_type=record._meta.label_lower,
            record_id=str(record.pk),
            name=name,
        ).update(sent_at=legacy_sent_at, claimed_until=None, next_attempt_at=None)
        return False

    delivery = queue_notification(record, name)
    now = timezone.now()
    claim_expires_at = now + CLAIM_DURATION
    available = available_deliveries(now, only_due=only_due).using(database)
    if not available.filter(pk=delivery.pk).update(claimed_until=claim_expires_at):
        return False

    # Keep financial rows unlocked during SMTP. An abandoned claim expires.
    claimed = deliveries.filter(pk=delivery.pk, claimed_until=claim_expires_at)
    try:
        if sent_at_field:
            record.refresh_from_db(fields=(sent_at_field,), using=database)
            if legacy_sent_at := getattr(record, sent_at_field):
                claimed.update(sent_at=legacy_sent_at, claimed_until=None, next_attempt_at=None)
                return False

        result = send()
        if result is NotificationDisposition.DISCARD:
            claimed.update(discarded_at=timezone.now(), claimed_until=None, next_attempt_at=None)
            return False
        if result is NotificationDisposition.WAIT:
            return False
        if result == 0:
            logger.warning(
                "Payment notification was not accepted for delivery",
                extra={"notification_delivery_id": delivery.pk, "notification_name": name},
            )
            return False

        sent_at = timezone.now()
        with transaction.atomic(using=database):
            marked_sent = claimed.update(sent_at=sent_at, claimed_until=None, next_attempt_at=None)
            if marked_sent and sent_at_field:
                setattr(record, sent_at_field, sent_at)
                record.save(update_fields=(sent_at_field,), using=database)
        return bool(marked_sent)
    finally:
        retry = {"claimed_until": None}
        if only_due:
            retry["next_attempt_at"] = timezone.now() + RETRY_DELAY
        claimed.update(**retry)
