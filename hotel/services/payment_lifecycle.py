from datetime import timedelta

from django.conf import settings
from django.db import models, transaction
from django.db.models import CharField, Exists, OuterRef, Q
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Cast
from django.utils import timezone

from discounts.models import PromotionRedemption, RedemptionStatus
from discounts.services import release_redemption
from hotel.models import (
    Booking,
    BookingEvent,
    BookingEventType,
    BookingStatus,
    PaymentAttempt,
    PaymentEvent,
    PaymentStatus,
)

PROVIDER_CHECKOUT_CLOSED = "provider_checkout_closed"


def alternative_booking_capture():
    return Exists(
        BookingEvent.objects.filter(
            booking_id=OuterRef("booking_id"),
            event_type__in=(
                BookingEventType.DUPLICATE_PAYMENT_RECEIVED,
                BookingEventType.PAYMENT_RECEIVED_AFTER_PRICE_CHANGE,
            ),
        )
        .alias(attempt_id=KeyTextTransform("payment_attempt_id", "details"))
        .filter(attempt_id=Cast(OuterRef("pk"), output_field=CharField()))
    )


def booking_sale_attempts(booking, *, require_capture=True, match_amount=True):
    """Find captures that belong to the booking's sale, including historical refunds."""
    attempts = (
        booking.payment_attempts.filter(
            status__in=(
                PaymentStatus.PAID,
                PaymentStatus.REFUND_PENDING,
                PaymentStatus.REFUND_FAILED,
                PaymentStatus.REFUNDED,
                PaymentStatus.DISPUTED,
            ),
        )
        .exclude(alternative_booking_capture())
        .order_by("paid_at", "pk")
    )
    if match_amount:
        attempts = attempts.filter(amount_eur=booking.total_price_eur)
    return attempts.filter(provider_capture_id__gt="") if require_capture else attempts


def unresolved_booking_capture_reviews():
    return PaymentAttempt.objects.filter(
        provider_capture_id="",
        events__event_type__in=("provider_refunded_capture", "provider_partial_refund"),
        events__details__requires_fiscal_review=True,
    )


def booking_capture_requires_review(booking):
    return unresolved_booking_capture_reviews().filter(booking=booking).exists()


def booking_sale_requires_review(booking):
    return booking_capture_requires_review(booking) and not booking_sale_attempts(booking).exists()


def confirmed_checkout_closure(field):
    return Exists(
        PaymentEvent.objects.filter(
            payment_attempt_id=OuterRef(field), event_type=PROVIDER_CHECKOUT_CLOSED
        )
    )


def provider_checkout_trace():
    return (
        Q(provider_link_id__gt="")
        | Q(provider_payment_id__gt="")
        | Q(payment_url__gt="")
        | Q(link_creation_started_at__isnull=False)
    )


def attempts_that_may_collect(booking):
    return booking.payment_attempts.filter(
        provider_checkout_trace(), provider_capture_id=""
    ).exclude(confirmed_checkout_closure("pk"))


def payment_attempts_for_verification(booking):
    return attempts_that_may_collect(booking).filter(
        status__in=(
            PaymentStatus.PENDING,
            PaymentStatus.FAILED,
            PaymentStatus.EXPIRED,
            PaymentStatus.CANCELLED,
        ),
        paid_at__isnull=True,
    )


def release_unpaid_booking_promotion(booking):
    """Release the use only while the caller owns the booking lock."""
    from hotel.services.pricing import booking_purchase_reference

    if booking.status not in (BookingStatus.PENDING, BookingStatus.CANCELLED):
        return
    reference = booking_purchase_reference(booking)
    if not PromotionRedemption.objects.filter(
        active_purchase_reference=reference, status=RedemptionStatus.RESERVED
    ).exists():
        return

    now = timezone.now()
    if booking.status == BookingStatus.PENDING:
        still_in_checkout = (
            booking.created_at + timedelta(hours=settings.EASYPAY_PAYMENT_LINK_TTL_HOURS) > now
        )
        if (
            still_in_checkout
            and not booking.payment_attempts.filter(confirmed_checkout_closure("pk")).exists()
        ):
            return
        if booking.payment_attempts.filter(
            status=PaymentStatus.PENDING, expires_at__gt=now
        ).exists():
            return

    captures = booking.payment_attempts.filter(provider_capture_id__gt="")
    if booking.status == BookingStatus.CANCELLED:
        captures = captures.exclude(
            status=PaymentStatus.REFUNDED, refund_amount_eur=models.F("amount_eur")
        )
    if (
        captures.exists()
        or attempts_that_may_collect(booking).exists()
        or booking_capture_requires_review(booking)
    ):
        return
    redemption = release_redemption(reference)
    if redemption:
        BookingEvent.objects.create(
            booking=booking,
            event_type=BookingEventType.PROMOTION_HOLD_RELEASED,
            details={"redemption_id": redemption.pk},
        )


@transaction.atomic
def record_provider_checkout_closed(attempt, *, provider_status, terminal_status):
    booking = Booking.objects.select_for_update().get(pk=attempt.booking_id)
    locked = PaymentAttempt.objects.select_for_update().get(pk=attempt.pk)
    if (
        locked.paid_at
        or locked.provider_capture_id
        or locked.status
        not in {
            PaymentStatus.PENDING,
            PaymentStatus.FAILED,
            PaymentStatus.EXPIRED,
            PaymentStatus.CANCELLED,
        }
        or locked.provider_link_id != attempt.provider_link_id
        or locked.provider_payment_id != attempt.provider_payment_id
        or locked.link_creation_started_at != attempt.link_creation_started_at
        or unresolved_booking_capture_reviews().filter(pk=locked.pk).exists()
    ):
        return locked

    _, recorded = PaymentEvent.objects.get_or_create(
        fingerprint=f"provider-checkout-closed:{locked.pk}",
        defaults={
            "payment_attempt": locked,
            "event_type": PROVIDER_CHECKOUT_CLOSED,
            "provider_event_id": locked.provider_link_id or locked.provider_payment_id,
            "provider_status": provider_status,
        },
    )
    next_status = (
        PaymentStatus.CANCELLED if locked.status == PaymentStatus.CANCELLED else terminal_status
    )
    if recorded or locked.status != next_status:
        locked.status = next_status
        locked.save(update_fields=("status", "updated_at"))
    release_unpaid_booking_promotion(booking)
    return locked
