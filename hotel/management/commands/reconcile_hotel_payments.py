import logging
from datetime import timedelta

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import CharField, Exists, OuterRef, Q, Value
from django.db.models.functions import Cast, Coalesce, Concat
from django.utils import timezone

from discounts.models import PromotionRedemption, RedemptionStatus
from hotel.models import Booking, BookingStatus, PaymentAttempt, PaymentStatus
from hotel.services.payment_lifecycle import (
    confirmed_checkout_closure,
    provider_checkout_trace,
    release_unpaid_booking_promotion,
)
from hotel.services.payments import (
    PaymentGatewayError,
    due_booking_payment_completions,
    process_booking_payment_completion,
    refresh_payment_attempt,
)
from hotel.services.webhooks import drain_easypay_webhooks

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = "Reconcile recent hotel payment attempts that may have missed an Easypay callback"

    def add_arguments(self, parser):
        parser.add_argument("--limit", type=int, default=25)
        parser.add_argument("--lookback-hours", type=int, default=72)

    def handle(self, *args, **options):
        limit = options["limit"]
        lookback_hours = options["lookback_hours"]
        if limit < 1 or lookback_hours < 1:
            raise CommandError("The batch limit and lookback hours must be positive.")

        webhooks = drain_easypay_webhooks(limit)
        now = timezone.now()
        completed = 0
        due_work = due_booking_payment_completions(now).order_by("updated_at", "pk")[:limit]
        for work in due_work:
            completed += int(process_booking_payment_completion(work.pk))
        cutoff = now - timedelta(hours=lookback_hours)
        promotion_hold = Exists(
            PromotionRedemption.objects.filter(
                active_purchase_reference=Concat(
                    Value("hotel-booking:"), Cast(OuterRef("booking_id"), CharField())
                ),
                status=RedemptionStatus.RESERVED,
            )
        )
        confirmed_closed = Q(confirmed_checkout_closure("pk"))
        attempts = (
            PaymentAttempt.objects.filter(provider_checkout_trace())
            .filter(
                Q(status__in=(PaymentStatus.PENDING, PaymentStatus.FAILED))
                | (
                    Q(status__in=(PaymentStatus.EXPIRED, PaymentStatus.CANCELLED))
                    & (
                        Q(expires_at__gte=cutoff)
                        | Q(updated_at__gte=cutoff)
                        | (Q(promotion_hold) & ~confirmed_closed)
                        | (
                            Q(
                                booking__status=BookingStatus.CANCELLED,
                                status=PaymentStatus.CANCELLED,
                            )
                            & ~confirmed_closed
                        )
                    )
                )
            )
            .order_by(Coalesce("last_reconciled_at", "created_at"), "pk")[:limit]
        )

        checked = 0
        recovered = 0
        failed = 0
        for attempt in attempts:
            claimed = PaymentAttempt.objects.filter(
                pk=attempt.pk,
                last_reconciled_at=attempt.last_reconciled_at,
                status=attempt.status,
            ).update(last_reconciled_at=timezone.now())
            if not claimed:
                continue
            checked += 1
            try:
                refreshed = refresh_payment_attempt(attempt)
                if refreshed.paid_at:
                    recovered += 1
            except PaymentGatewayError as exc:
                failed += 1
                logger.warning(
                    "Unable to verify an Easypay hotel payment",
                    extra={"payment_attempt_id": attempt.pk, "error_type": type(exc).__name__},
                )
            except Exception:
                failed += 1
                logger.exception(
                    "Unexpected hotel payment reconciliation failure",
                    extra={"payment_attempt_id": attempt.pk},
                )

        unsubmitted = (
            Booking.objects.filter(
                status=BookingStatus.PENDING,
                created_at__lte=now - timedelta(hours=settings.EASYPAY_PAYMENT_LINK_TTL_HOURS),
            )
            .filter(
                Exists(
                    PromotionRedemption.objects.filter(
                        active_purchase_reference=Concat(
                            Value("hotel-booking:"), Cast(OuterRef("pk"), CharField())
                        ),
                        status=RedemptionStatus.RESERVED,
                    )
                )
            )
            .exclude(
                Exists(
                    PaymentAttempt.objects.filter(booking_id=OuterRef("pk")).filter(
                        Q(provider_capture_id__gt="")
                        | Q(status=PaymentStatus.PENDING, expires_at__gt=now)
                        | (provider_checkout_trace() & ~confirmed_closed)
                    )
                )
            )
            .order_by("created_at", "pk")[:limit]
        )
        for booking in unsubmitted:
            try:
                with transaction.atomic():
                    locked = Booking.objects.select_for_update().get(pk=booking.pk)
                    release_unpaid_booking_promotion(locked)
            except Exception:
                failed += 1
                logger.exception(
                    "Unable to release a hotel promotion for an unsubmitted checkout",
                    extra={"booking_id": booking.pk},
                )

        self.stdout.write(
            f"Checked: {checked}, captured: {recovered}, failed: {failed}, "
            f"completed payment follow-up: {completed}, "
            f"reconciled webhooks: {webhooks['processed']}"
        )
