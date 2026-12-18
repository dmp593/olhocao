from datetime import timedelta
from decimal import Decimal
from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone

from discounts.models import DiscountType, Promotion, RedemptionStatus, SaleChannel
from hotel.models import Booking, BookingEventType, BookingStatus, PaymentAttempt, PaymentStatus
from hotel.services.bookings import cancel_booking
from hotel.services.payment_lifecycle import PROVIDER_CHECKOUT_CLOSED
from hotel.services.payments import (
    PaymentGatewayError,
    PaymentGatewayUnavailable,
    PaymentLinkResult,
    create_payment_attempt,
    process_payment_notification,
    refresh_payment_attempt,
)
from hotel.services.pricing import apply_promotion_to_booking
from hotel.tests.factories import create_account, create_booking, refund_capture_response


class LifecycleProvider:
    def __init__(self, payment):
        self.attempt = payment
        self.link_status = "EXPIRED"
        self.single_status = None
        self.capture_status = "success"
        self.should_fail_cancel = False
        self.cancel_requests = []
        self.new_links = []
        self.refund_requests = []

    def get_payment_link(self, provider_link_id):
        link = {"id": provider_link_id, "status": self.link_status}
        if self.link_status == "FINALIZED":
            link["payment"] = {"id": "lifecycle-payment"}
        return link

    def list_payments_by_key(self, reference):
        return [self.get_payment("lifecycle-payment")] if self.single_status else []

    def get_payment(self, provider_payment_id):
        return {
            "id": provider_payment_id,
            "key": self.attempt.merchant_reference,
            "currency": "EUR",
            "value": str(self.attempt.amount_eur),
            "payment_status": self.single_status,
            "captures": [
                {
                    "id": "lifecycle-capture",
                    "status": self.capture_status,
                    "value": str(self.attempt.amount_eur),
                }
            ],
        }

    def create_payment_link(self, attempt, *, customer, expires_at, notify_customer):
        self.new_links.append(attempt.pk)
        return PaymentLinkResult(
            "another-link", "https://shortener.test.easypay.pt/pay", "", expires_at
        )

    def cancel_payment_link(self, provider_link_id):
        self.cancel_requests.append(provider_link_id)
        if self.should_fail_cancel:
            raise PaymentGatewayUnavailable("temporary cancellation failure")
        self.link_status = "CANCELLED"

    def create_refund(self, capture_id, *, amount, reference):
        self.refund_requests.append((capture_id, amount))
        return {"id": "lifecycle-refund"}

    def get_capture(self, capture_id):
        return refund_capture_response(
            self.attempt, capture_id=capture_id, payment_id="lifecycle-payment"
        )


@override_settings(EASYPAY_ENVIRONMENT="sandbox")
class BookingPromotionPaymentLifecycleTests(TestCase):
    def setUp(self):
        self.customer = create_account()
        self.booking, self.stay = create_booking(self.customer, duration=2)
        self.promotion = Promotion.objects.create(
            code="LIMITED",
            name="Limited discount",
            discount_type=DiscountType.PERCENTAGE,
            value=Decimal("10"),
            eligible_sale_channels=[SaleChannel.DATE_RANGE],
            max_redemptions=1,
        )
        apply_promotion_to_booking(self.booking, self.promotion.code)
        Booking.objects.filter(pk=self.booking.pk).update(
            created_at=timezone.now() - timedelta(days=8)
        )
        self.booking.refresh_from_db()
        self.payment = PaymentAttempt.objects.create(
            booking=self.booking,
            merchant_reference="lifecycle-reference",
            provider_link_id="original-link",
            payment_url="https://shortener.test.easypay.pt/original",
            amount_eur=self.booking.total_price_eur,
            status=PaymentStatus.EXPIRED,
            expires_at=timezone.now() - timedelta(days=7),
        )
        PaymentAttempt.objects.filter(pk=self.payment.pk).update(updated_at=self.payment.expires_at)
        self.provider = LifecycleProvider(self.payment)

    def reconcile(self):
        with patch("hotel.services.payments.EasypayClient", return_value=self.provider):
            call_command("reconcile_hotel_payments", stdout=StringIO())

    def test_old_expired_checkout_releases_code_and_retry_reclaims_same_discount(self):
        self.reconcile()

        self.booking.refresh_from_db()
        self.assertEqual(self.booking.status, BookingStatus.PENDING)
        self.assertEqual(self.promotion.redemptions.get().status, RedemptionStatus.RELEASED)
        self.assertTrue(self.payment.events.filter(event_type=PROVIDER_CHECKOUT_CLOSED).exists())

        retry = create_payment_attempt(self.booking, client=self.provider)

        self.assertNotEqual(retry.pk, self.payment.pk)
        self.assertEqual(retry.amount_eur, self.payment.amount_eur)
        self.assertEqual(
            self.promotion.redemptions.filter(status=RedemptionStatus.RESERVED).count(), 1
        )
        self.assertEqual(
            self.promotion.redemptions.filter(status=RedemptionStatus.RELEASED).count(), 1
        )

    def test_closed_link_with_another_valid_attempt_does_not_release_code(self):
        PaymentAttempt.objects.create(
            booking=self.booking,
            merchant_reference="other-open-reference",
            provider_link_id="other-open-link",
            amount_eur=self.booking.total_price_eur,
            expires_at=timezone.now() + timedelta(hours=2),
        )

        refresh_payment_attempt(self.payment, client=self.provider)

        self.assertEqual(self.promotion.redemptions.get().status, RedemptionStatus.RESERVED)

    def test_gateway_error_does_not_turn_local_expiry_into_provider_closure(self):
        with patch.object(
            self.provider, "list_payments_by_key", side_effect=PaymentGatewayUnavailable
        ):
            with self.assertRaises(PaymentGatewayUnavailable):
                refresh_payment_attempt(self.payment, client=self.provider)

        self.assertFalse(self.payment.events.filter(event_type=PROVIDER_CHECKOUT_CLOSED).exists())
        self.assertEqual(self.promotion.redemptions.get().status, RedemptionStatus.RESERVED)

    def test_expired_draft_without_a_provider_submission_releases_the_code(self):
        PaymentAttempt.objects.filter(pk=self.payment.pk).update(
            provider_link_id="", payment_url=""
        )

        self.reconcile()

        self.assertEqual(self.promotion.redemptions.get().status, RedemptionStatus.RELEASED)

    def test_finalized_multibanco_is_unsettled_until_single_and_capture_are_deleted(self):
        self.payment.status = PaymentStatus.PENDING
        self.payment.save(update_fields=("status",))
        self.provider.link_status = "FINALIZED"
        self.provider.single_status = "pending"
        self.provider.capture_status = "waiting"

        self.reconcile()

        self.payment.refresh_from_db()
        self.assertTrue(self.payment.awaiting_provider_confirmation)
        self.assertFalse(self.payment.can_be_paid)
        self.assertEqual(self.promotion.redemptions.get().status, RedemptionStatus.RESERVED)
        with self.assertRaises(PaymentGatewayUnavailable):
            create_payment_attempt(self.booking, client=self.provider)
        self.assertEqual(self.provider.cancel_requests, [])
        self.assertEqual(self.provider.new_links, [])

        self.provider.single_status = "deleted"
        self.provider.capture_status = "deleted"
        self.reconcile()

        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, PaymentStatus.EXPIRED)
        self.assertFalse(self.payment.awaiting_provider_confirmation)
        self.assertEqual(self.promotion.redemptions.get().status, RedemptionStatus.RELEASED)

    def test_retry_cancels_when_catalog_price_changed_after_promotion_released(self):
        self.reconcile()
        self.stay.catalog_item.unit_price_eur = Decimal("25.00")
        self.stay.catalog_item.save(update_fields=("unit_price_eur",))

        with self.assertRaisesMessage(PaymentGatewayError, "Start a new booking"):
            create_payment_attempt(self.booking, client=self.provider)

        self.booking.refresh_from_db()
        self.assertEqual(self.booking.status, BookingStatus.CANCELLED)
        self.assertEqual(self.booking.total_price_eur, self.payment.amount_eur)
        self.assertEqual(self.provider.new_links, [])
        self.assertEqual(self.promotion.redemptions.count(), 1)

    @patch("hotel.services.payments._issue_document_without_reverting_payment")
    def test_late_capture_without_a_valid_promotion_is_refunded(self, issue_document):
        self.reconcile()
        self.promotion.is_active = False
        self.promotion.save(update_fields=("is_active",))
        self.provider.single_status = "paid"

        self.reconcile()

        self.booking.refresh_from_db()
        self.payment.refresh_from_db()
        self.assertEqual(self.booking.status, BookingStatus.CANCELLED)
        self.assertIsNone(self.booking.confirmed_at)
        self.assertEqual(self.payment.status, PaymentStatus.REFUND_PENDING)
        self.assertEqual(self.payment.provider_capture_id, "lifecycle-capture")
        self.assertTrue(
            self.booking.events.filter(
                event_type=BookingEventType.PAYMENT_RECEIVED_WITHOUT_PROMOTION
            ).exists()
        )
        self.assertEqual(
            self.provider.refund_requests, [("lifecycle-capture", self.payment.amount_eur)]
        )
        self.assertEqual(self.promotion.redemptions.get().status, RedemptionStatus.RELEASED)
        issue_document.assert_called_once()

    @patch("hotel.services.payments._issue_document_without_reverting_payment")
    def test_late_capture_can_confirm_when_the_exact_promotion_is_still_available(
        self, issue_document
    ):
        self.reconcile()
        self.provider.single_status = "paid"

        self.reconcile()

        self.booking.refresh_from_db()
        self.assertEqual(self.booking.status, BookingStatus.PAID)
        self.assertEqual(
            self.promotion.redemptions.filter(status=RedemptionStatus.CONSUMED).count(), 1
        )
        self.assertEqual(
            self.promotion.redemptions.filter(status=RedemptionStatus.RELEASED).count(), 1
        )
        self.assertEqual(self.provider.refund_requests, [])

    @patch("hotel.services.payments._issue_document_without_reverting_payment")
    def test_local_cancellation_retries_failed_delete_then_refunds_late_capture(
        self, issue_document
    ):
        self.payment.status = PaymentStatus.PENDING
        self.payment.save(update_fields=("status",))
        self.provider.link_status = "ACTIVE"
        self.provider.should_fail_cancel = True

        result = cancel_booking(self.booking, payment_client=self.provider)

        self.assertTrue(result.refund_error)
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, PaymentStatus.CANCELLED)
        self.assertFalse(self.payment.can_be_paid)
        self.assertEqual(self.promotion.redemptions.get().status, RedemptionStatus.RESERVED)

        self.provider.should_fail_cancel = False
        self.reconcile()
        self.assertEqual(self.provider.cancel_requests, ["original-link", "original-link"])
        self.assertEqual(self.promotion.redemptions.get().status, RedemptionStatus.RELEASED)

        self.provider.single_status = "paid"
        process_payment_notification(
            {"id": "lifecycle-payment", "key": self.payment.merchant_reference, "type": "capture"},
            client=self.provider,
        )

        self.booking.refresh_from_db()
        self.assertEqual(self.booking.status, BookingStatus.CANCELLED)
        self.assertEqual(
            self.provider.refund_requests, [("lifecycle-capture", self.payment.amount_eur)]
        )
