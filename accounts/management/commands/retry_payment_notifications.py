import logging
from functools import partial

from django.core.management.base import BaseCommand, CommandError
from django.db.models import F, Q
from django.utils import timezone

from activities.models import (
    ActivitySessionEvent,
    ServiceEntitlement,
    SubscriptionCycle,
    SubscriptionManagementEvent,
)
from activities.services.billing import (
    ACTIVITY_ACTIVATION_EMAIL,
    ACTIVITY_CYCLE_RECEIPT_EMAIL,
    UNEXPECTED_ACTIVITY_PAYMENT_EMAIL,
    _send_activation_email,
    _send_cycle_document_email,
    _send_unexpected_subscription_payment_email,
)
from activities.services.session_notifications import SESSION_NOTICE_PREFIX, send_session_notice
from activities.services.subscriptions import (
    SUBSCRIPTION_TERMINATION_EMAIL,
    send_subscription_termination_notice,
)
from hotel.models import PaymentAttempt
from hotel.services.payments import (
    BOOKING_PAYMENT_EMAIL,
    HOTEL_CAPACITY_EMAIL,
    _send_capacity_conflict_to_team,
    retry_booking_payment_email,
)
from olhocao.notifications import RETRY_DELAY, available_deliveries

logger = logging.getLogger(__name__)


def _retry_unexpected_cycle(cycle):
    return _send_unexpected_subscription_payment_email(cycle.entitlement, cycle, only_due=True)


PAYMENT_NOTIFICATIONS = {
    PaymentAttempt: {
        BOOKING_PAYMENT_EMAIL: retry_booking_payment_email,
        HOTEL_CAPACITY_EMAIL: partial(_send_capacity_conflict_to_team, only_due=True),
    },
    ServiceEntitlement: {
        ACTIVITY_ACTIVATION_EMAIL: partial(_send_activation_email, only_due=True),
    },
    SubscriptionCycle: {
        ACTIVITY_CYCLE_RECEIPT_EMAIL: partial(_send_cycle_document_email, only_due=True),
        UNEXPECTED_ACTIVITY_PAYMENT_EMAIL: _retry_unexpected_cycle,
    },
    SubscriptionManagementEvent: {
        SUBSCRIPTION_TERMINATION_EMAIL: partial(
            send_subscription_termination_notice, only_due=True
        ),
    },
}


class Command(BaseCommand):
    help = "Retry queued payment, receipt and activity session emails."

    def add_arguments(self, parser):
        parser.add_argument("--limit", type=int, default=25)

    def handle(self, *args, **options):
        limit = options["limit"]
        if limit < 1:
            raise CommandError("The notification limit must be positive.")

        routes = {
            (model._meta.label_lower, name): (model, sender)
            for model, handlers in PAYMENT_NOTIFICATIONS.items()
            for name, sender in handlers.items()
        }
        accepted = Q()
        for model, handlers in PAYMENT_NOTIFICATIONS.items():
            accepted |= Q(record_type=model._meta.label_lower, name__in=handlers)
        session_record_type = ActivitySessionEvent._meta.label_lower
        accepted |= Q(record_type=session_record_type, name__startswith=SESSION_NOTICE_PREFIX)

        deliveries = list(
            available_deliveries(timezone.now(), only_due=True)
            .filter(accepted)
            .order_by(F("next_attempt_at").asc(nulls_first=True), "pk")[:limit]
        )
        sent = 0
        for delivery in deliveries:
            eligible = available_deliveries(timezone.now(), only_due=True).filter(pk=delivery.pk)
            try:
                if delivery.record_type == session_record_type:
                    model = ActivitySessionEvent
                    sender = partial(send_session_notice, name=delivery.name, only_due=True)
                else:
                    model, sender = routes[(delivery.record_type, delivery.name)]
                record = self._find_record(model, delivery.record_id)
                if record is None:
                    eligible.update(
                        discarded_at=timezone.now(), claimed_until=None, next_attempt_at=None
                    )
                elif sender(record):
                    sent += 1
            except Exception as exc:
                eligible.update(next_attempt_at=timezone.now() + RETRY_DELAY)
                logger.warning(
                    "Payment notification retry failed",
                    extra={
                        "notification_delivery_id": delivery.pk,
                        "error_type": type(exc).__name__,
                    },
                )
        self.stdout.write(f"Checked: {len(deliveries)}, sent: {sent}.")

    @staticmethod
    def _find_record(model, record_id):
        if not record_id.isascii() or not record_id.isdecimal():
            return None
        key = int(record_id)
        return model.objects.filter(pk=key).first() if 0 < key < 2**63 else None
