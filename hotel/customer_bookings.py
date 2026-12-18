from dataclasses import dataclass

from django.db.models import Exists, OuterRef, Prefetch
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from hotel.models import BookingStatus, BookingStay, BookingStayMedia, PaymentAttempt, PaymentStatus
from hotel.services.checkout_prices import (
    booking_checkout_total_error,
    booking_currency_error,
    bookings_with_non_eur_prices,
)
from hotel.services.payment_lifecycle import unresolved_booking_capture_reviews


@dataclass(frozen=True)
class CustomerBookingPayment:
    reason: str
    action_label: str = ""
    action_url: str = ""
    checkout_url: str = ""


def with_customer_booking_payment(queryset):
    stays = (
        BookingStay.objects.select_related("pet")
        .prefetch_related("services")
        .annotate(
            has_published_media=Exists(BookingStayMedia.objects.filter(stay_id=OuterRef("pk")))
        )
    )
    return queryset.annotate(
        prices_in_other_currency=bookings_with_non_eur_prices(),
        capture_under_review=Exists(
            unresolved_booking_capture_reviews().filter(booking_id=OuterRef("pk"))
        ),
    ).prefetch_related(
        Prefetch("stays", queryset=stays),
        Prefetch(
            "payment_attempts",
            queryset=PaymentAttempt.objects.filter(provider_capture_id="")[:1],
            to_attr="customer_payment_attempts",
        ),
    )


def customer_booking_payment(
    booking,
    *,
    today,
    payment=None,
    payment_refund_review=None,
    checkout_price_error=None,
    verification_pending=None,
):
    if payment_refund_review is None:
        payment_refund_review = booking.capture_under_review
    if payment_refund_review and booking.status == BookingStatus.PENDING:
        return CustomerBookingPayment(_("Payment under review"))
    if booking.status == BookingStatus.CANCELLED:
        return CustomerBookingPayment(_("This booking is cancelled"))
    if booking.status == BookingStatus.PAYMENT_DISPUTED:
        return CustomerBookingPayment(
            _("This booking is on hold while the payment dispute is reviewed.")
        )
    if booking.status == BookingStatus.COMPLIMENTARY:
        return CustomerBookingPayment(_("Confirmed complimentary stay"))
    if booking.status == BookingStatus.PAID:
        if booking.is_active:
            return CustomerBookingPayment(_("Currently active"))
        if booking.is_upcoming:
            return CustomerBookingPayment(_("Upcoming stay"))
        if booking.is_past:
            return CustomerBookingPayment(_("Completed stay"))
        return CustomerBookingPayment(_("Payment received"))

    if payment is None:
        payment = next(iter(getattr(booking, "customer_payment_attempts", ())), None)
    if checkout_price_error is None:
        checkout_price_error = booking_currency_error(booking)
        if payment and payment.currency.upper() != "EUR":
            checkout_price_error = _("The saved payment currency requires review before checkout.")
        if not checkout_price_error and not (payment and payment.can_be_paid):
            checkout_price_error = booking_checkout_total_error(booking.total_price_eur)
    if checkout_price_error:
        return CustomerBookingPayment(checkout_price_error)
    if verification_pending is None:
        verification_pending = bool(payment and payment.awaiting_provider_confirmation)
    if verification_pending:
        detail = reverse("hotel:booking_detail", args=(booking.pk,))
        return CustomerBookingPayment(
            _("Waiting for payment confirmation"),
            _("Payment status"),
            f"{detail}#booking-payment-title",
        )
    if booking.earliest_start_date is not None and booking.earliest_start_date < today:
        return CustomerBookingPayment(
            _("This booking can no longer be paid because its start date passed.")
        )

    retry_url = reverse("hotel:booking_retry", args=(booking.pk,))
    if payment and payment.can_be_paid:
        return CustomerBookingPayment(
            _("Payment is required to confirm this booking."),
            _("Complete Payment"),
            retry_url,
            payment.payment_url,
        )
    if payment and payment.status in (PaymentStatus.FAILED, PaymentStatus.CANCELLED):
        return CustomerBookingPayment(
            _("The last payment attempt did not complete."), _("Try payment again"), retry_url
        )
    if payment and (
        payment.status == PaymentStatus.EXPIRED
        or (payment.expires_at is not None and payment.expires_at <= timezone.now())
    ):
        return CustomerBookingPayment(
            _("The previous payment attempt expired."), _("Try payment again"), retry_url
        )
    return CustomerBookingPayment(
        _("Payment is required to confirm this booking."), _("Complete Payment"), retry_url
    )
