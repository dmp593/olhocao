import logging

from django.core.management.base import BaseCommand

from hotel.models import (
    BookingRefund,
    BookingRefundStatus,
    PaymentAttempt,
    PaymentStatus,
)
from hotel.services.payments import (
    REFUND_CAPTURE_REVIEW,
    REFUND_REQUEST_REJECTED,
    PaymentGatewayError,
    reconcile_pending_refund,
    request_refund,
)
from hotel.services.refunds import (
    REFUND_RETRY_REVIEW,
    reconcile_booking_refund,
    retry_booking_refund_request,
)

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = "Retry failed Easypay refunds without changing their original references"

    def handle(self, *args, **options):
        reconciled = 0
        retried = 0
        failed = 0
        pending_booking_refunds = BookingRefund.objects.filter(
            status__in=(BookingRefundStatus.PENDING, BookingRefundStatus.FAILED),
            provider_refund_id__gt="",
        ).exclude(provider_error=REFUND_RETRY_REVIEW)
        for refund in pending_booking_refunds.iterator():
            try:
                result = reconcile_booking_refund(refund)
            except PaymentGatewayError:
                failed += 1
                logger.exception(
                    "Booking refund reconciliation failed",
                    extra={"booking_refund_id": refund.pk},
                )
            else:
                if result.status == BookingRefundStatus.REFUNDED:
                    reconciled += 1

        interrupted_booking_refunds = BookingRefund.objects.filter(
            status__in=(BookingRefundStatus.PENDING, BookingRefundStatus.FAILED),
            provider_refund_id="",
        ).exclude(provider_error__in=(REFUND_REQUEST_REJECTED, REFUND_RETRY_REVIEW))
        for refund in interrupted_booking_refunds.iterator():
            try:
                retry_booking_refund_request(refund)
                retried += 1
            except PaymentGatewayError:
                failed += 1
                logger.exception(
                    "Booking refund retry failed",
                    extra={"booking_refund_id": refund.pk},
                )

        pending_payments = PaymentAttempt.objects.filter(
            status__in=(PaymentStatus.REFUND_PENDING, PaymentStatus.REFUND_FAILED),
            provider_refund_id__gt="",
        )
        for payment in pending_payments.iterator():
            try:
                result = reconcile_pending_refund(payment)
            except PaymentGatewayError:
                failed += 1
                logger.exception(
                    "Easypay refund reconciliation failed",
                    extra={
                        "booking_id": payment.booking_id,
                        "payment_id": payment.pk,
                    },
                )
            else:
                if result.status == PaymentStatus.REFUNDED:
                    reconciled += 1

        payments = PaymentAttempt.objects.filter(
            status__in=(PaymentStatus.REFUND_PENDING, PaymentStatus.REFUND_FAILED),
            provider_refund_id="",
            refund_amount_eur__isnull=False,
        ).exclude(last_error__in=(REFUND_REQUEST_REJECTED, REFUND_CAPTURE_REVIEW))

        for payment in payments.iterator():
            try:
                request_refund(payment, payment.refund_amount_eur)
                retried += 1
            except PaymentGatewayError:
                failed += 1
                logger.exception(
                    "Easypay refund retry failed",
                    extra={
                        "booking_id": payment.booking_id,
                        "payment_id": payment.pk,
                    },
                )

        self.stdout.write(f"Reconciled: {reconciled}; retried: {retried}; still failed: {failed}")
