from datetime import timedelta
from decimal import Decimal
from io import StringIO
from unittest.mock import Mock, patch

from django.core.management import call_command
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase
from django.utils import timezone

from hotel.models import BookingRefund, PaymentAttempt
from hotel.services.payments import EasypayClient, PaymentGatewayUnavailable, create_payment_attempt
from hotel.services.refunds import request_booking_refund, retry_booking_refund_request
from hotel.tests.factories import create_account, create_booking, refund_capture_response


class PaymentSubmissionUpgradeTests(TransactionTestCase):
    def test_legacy_payment_and_refunds_recover_by_reference_before_any_new_submission(self):
        customer = create_account()
        booking, stay = create_booking(customer)
        sale_booking, _ = create_booking(customer, status="paid", stay_item=stay.catalog_item)
        executor = MigrationExecutor(connection)
        target = executor.loader.graph.leaf_nodes()
        old_hotel = [("hotel", "0012_portable_unique_constraints")]
        self.addCleanup(lambda: MigrationExecutor(connection).migrate(target))
        executor.migrate(old_hotel)
        models = executor.loader.project_state(old_hotel).apps

        old_bookings = models.get_model("hotel", "Booking").objects
        old_attempts = models.get_model("hotel", "PaymentAttempt").objects
        old_events = models.get_model("hotel", "PaymentEvent").objects
        old_refunds = models.get_model("hotel", "BookingRefund").objects
        failed_checkout = old_attempts.create(
            booking_id=booking.pk,
            merchant_reference="legacy-failed-link",
            status="failed",
            amount_eur=Decimal("60.00"),
            expires_at=timezone.now() - timedelta(hours=1),
            last_error="Temporary connection failure",
        )
        cancelled = old_bookings.create(customer_id=customer.pk, status="cancelled")
        for reference, status, error in (
            ("guard-en", "failed", "Easypay credentials are not configured."),
            ("guard-pt", "cancelled", "As credenciais Easypay não estão configuradas."),
            ("ambiguous", "cancelled", "Easypay credentials are not configured. Connection lost."),
            ("ambiguous-case", "cancelled", "easypay credentials are not configured."),
        ):
            old_attempts.create(
                booking=cancelled,
                merchant_reference=reference,
                status=status,
                amount_eur=Decimal("60.00"),
                last_error=error,
            )
        closed = old_attempts.create(
            booking=cancelled,
            merchant_reference="confirmed-provider-closure",
            status="expired",
            amount_eur=Decimal("60.00"),
        )
        old_events.create(
            payment_attempt=closed,
            fingerprint="confirmed-closure",
            event_type="provider_checkout_closed",
        )
        sale = old_bookings.get(pk=sale_booking.pk)
        paid = old_attempts.create(
            booking=sale,
            merchant_reference="legacy-paid",
            provider_capture_id="capture-booking",
            status="paid",
            amount_eur=Decimal("60.00"),
        )
        legacy = old_attempts.create(
            booking=sale,
            merchant_reference="legacy-refund-payment",
            provider_capture_id="capture-legacy",
            status="refund_failed",
            amount_eur=Decimal("60.00"),
            refund_amount_eur=Decimal("60.00"),
            refund_reference="refund-legacy",
        )
        models.get_model("hotel", "BookingEvent").objects.create(
            booking_id=sale.pk,
            event_type="duplicate_payment_received",
            details={"payment_attempt_id": legacy.pk},
        )
        normal = old_refunds.create(
            payment_attempt=paid,
            refund_reference="refund-booking",
            amount_eur=Decimal("10.00"),
            status="pending",
        )
        confirmed = old_refunds.create(
            payment_attempt=paid,
            refund_reference="refund-confirmed",
            amount_eur=Decimal("5.00"),
            status="refunded",
            provider_refund_id="refund-known",
        )

        MigrationExecutor(connection).migrate(target)
        checkout = PaymentAttempt.objects.get(pk=failed_checkout.pk)
        legacy_refund = PaymentAttempt.objects.get(pk=legacy.pk)
        booking_refund = BookingRefund.objects.get(pk=normal.pk)
        self.assertEqual(checkout.link_creation_started_at, failed_checkout.created_at)
        self.assertEqual(checkout.status, "failed")
        self.assertEqual(checkout.last_error, "Temporary connection failure")
        self.assertEqual(legacy_refund.refund_submission_started_at, legacy.updated_at)
        self.assertEqual(legacy_refund.status, "refund_failed")
        self.assertEqual(booking_refund.submission_started_at, normal.requested_at)
        self.assertEqual(booking_refund.status, "pending")
        self.assertIsNone(BookingRefund.objects.get(pk=confirmed.pk).submission_started_at)
        for reference in ("guard-en", "guard-pt"):
            attempt = PaymentAttempt.objects.get(merchant_reference=reference)
            self.assertIsNone(attempt.link_creation_started_at)
        self.assertIsNone(PaymentAttempt.objects.get(pk=closed.pk).link_creation_started_at)
        for reference in ("ambiguous", "ambiguous-case"):
            ambiguous = PaymentAttempt.objects.get(merchant_reference=reference)
            self.assertIsNotNone(ambiguous.link_creation_started_at)
            self.assertEqual(ambiguous.status, "cancelled")

        gateway = Mock(spec=EasypayClient)
        gateway.list_payments_by_key.return_value = []
        with self.assertRaises(PaymentGatewayUnavailable):
            create_payment_attempt(booking, client=gateway, notify_customer=False)
        gateway.list_payments_by_key.assert_called_once_with(failed_checkout.merchant_reference)
        gateway.create_payment_link.assert_not_called()
        self.assertEqual(booking.payment_attempts.count(), 1)

        capture_refunds = {
            "capture-booking": {
                "id": "found-booking",
                "transaction_key": "refund-booking",
                "value": 10,
            },
            "capture-legacy": {
                "id": "found-legacy",
                "transaction_key": "refund-legacy",
                "value": 60,
            },
        }
        gateway.get_capture.side_effect = lambda capture_id: {
            "id": capture_id,
            "refunds": [capture_refunds[capture_id]],
        }
        gateway.get_refund.return_value = {
            **capture_refunds["capture-booking"],
            "status": "waiting",
        }
        with (
            patch("hotel.services.payments.EasypayClient", return_value=gateway),
            patch("hotel.services.refunds.EasypayClient", return_value=gateway),
        ):
            call_command("retry_easypay_refunds", stdout=StringIO())
        gateway.create_refund.assert_not_called()
        self.assertEqual(gateway.get_capture.call_count, 2)
        booking_refund.refresh_from_db()
        legacy_refund.refresh_from_db()
        self.assertEqual(booking_refund.provider_refund_id, "found-booking")
        self.assertEqual(legacy_refund.provider_refund_id, "found-legacy")
        self.assertEqual(legacy_refund.status, "refund_pending")
        self.assertEqual(booking_refund.amount_eur, normal.amount_eur)
        self.assertEqual(legacy_refund.refund_amount_eur, legacy.refund_amount_eur)

        gateway.create_refund.return_value = {"id": "deferred-refund"}
        gateway.get_capture.side_effect = None
        gateway.get_capture.return_value = refund_capture_response(
            booking_refund.payment_attempt,
            refunds=({**capture_refunds["capture-booking"], "status": "waiting"},),
        )
        deferred = request_booking_refund(
            PaymentAttempt.objects.get(pk=paid.pk),
            amount=Decimal("2.00"),
            reason="New request after the upgrade",
            actor=customer.user,
            defer_submission=True,
            client=gateway,
        )
        self.assertIsNone(deferred.submission_started_at)
        retry_booking_refund_request(deferred, client=gateway)
        gateway.create_refund.assert_called_once_with(
            "capture-booking", amount=Decimal("2.00"), reference=deferred.refund_reference
        )
