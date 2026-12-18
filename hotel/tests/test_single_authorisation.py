import base64
from unittest.mock import patch

from django.core import mail
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse

from activities.models import EntitlementStatus, OfferingMode
from activities.tests.factories import create_offering
from hotel.models import BookingDocumentStatus, BookingStatus, PaymentStatus
from hotel.services.payments import PaymentGatewayUnavailable
from hotel.tests.factories import (
    create_account,
    create_booking,
    create_pet,
    refund_capture_response,
)
from hotel.tests.test_payments import verified_payment


@override_settings(
    EASYPAY_WEBHOOK_USERNAME="webhook-test",
    EASYPAY_WEBHOOK_PASSWORD="synthetic-webhook-password",
)
class SingleAuthorisationWebhookTests(TestCase):
    def setUp(self):
        self.customer = create_account()
        self.booking, _ = create_booking(self.customer)
        self.payment = self.booking.payment_attempts.create(
            merchant_reference="booking-authorisation-test",
            amount_eur=self.booking.total_price_eur,
        )
        self.payload = {
            "id": "single-1",
            "key": self.payment.merchant_reference,
            "type": "authorisation",
            "status": "success",
            "date": "2026-10-10 14:29:31",
        }

    def webhook(self, payload):
        credentials = base64.b64encode(b"webhook-test:synthetic-webhook-password").decode()
        return self.client.post(
            reverse("hotel:easypay_webhook"),
            data=payload,
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Basic {credentials}",
        )

    @patch("hotel.services.payments._complete_payment_side_effects")
    @patch("hotel.services.payments.EasypayClient")
    def test_booking_authorisation_acknowledges_replay_and_only_capture_confirms(
        self, gateway, complete
    ):
        provider = gateway.return_value
        authorised = {
            **verified_payment(self.payment),
            "payment_status": "authorised",
            "authorisation": {"id": "different-authorisation-id", "status": "success"},
            "captures": [],
        }
        provider.get_payment.return_value = authorised
        self.assertEqual(self.webhook(self.payload).status_code, 200)
        self.assertEqual(
            self.webhook({**self.payload, "date": "2026-10-10 14:30:09"}).status_code, 200
        )
        provider.get_payment.assert_called_once_with("single-1")

        self.payment.refresh_from_db()
        self.booking.refresh_from_db()
        self.assertEqual(self.booking.status, BookingStatus.PENDING)
        self.assertEqual(self.payment.status, PaymentStatus.PENDING)
        self.assertFalse(self.payment.provider_payment_id)
        self.assertFalse(self.payment.provider_capture_id)
        self.assertFalse(self.booking.toconline_sale_document_id)
        event = self.payment.events.get()
        self.assertEqual(event.event_type, "authorisation")
        self.assertEqual(event.provider_status, "authorised")
        self.assertEqual(event.provider_event_id, "single-1")
        complete.assert_not_called()
        self.assertEqual(len(mail.outbox), 0)

        provider.get_payment.return_value = verified_payment(self.payment)
        provider.get_capture.return_value = refund_capture_response(
            self.payment, capture_id="capture-1", payment_id="single-1"
        )
        self.assertEqual(self.webhook({**self.payload, "type": "capture"}).status_code, 200)
        provider.get_payment.assert_called_once_with("single-1")
        self.booking.refresh_from_db()
        self.assertEqual(self.booking.status, BookingStatus.PENDING)
        call_command("process_easypay_webhooks", limit=50)
        self.booking.refresh_from_db()
        self.payment.refresh_from_db()
        self.assertEqual(self.booking.status, BookingStatus.PAID)
        self.assertEqual(self.payment.status, PaymentStatus.PAID)
        self.assertEqual(self.payment.provider_capture_id, "capture-1")
        complete.assert_called_once()

    @patch("activities.services.billing.issue_activity_document_safely")
    @patch("activities.services.billing.EasypayClient")
    def test_activity_pack_and_one_off_authorisations_have_no_financial_effects(
        self, gateway, issue
    ):
        pet = create_pet(self.customer)
        provider = gateway.return_value
        for mode, status in (
            (OfferingMode.PACK, "paid"),
            (OfferingMode.ONE_OFF, "pending"),
        ):
            with self.subTest(mode=mode, status=status):
                offering = create_offering(mode=mode, remote_id=f"authorisation-{mode}")
                purchase = offering.entitlements.create(
                    customer=self.customer,
                    pet=pet,
                    item_name_snapshot=offering.catalog_item.name,
                    unit_price_eur_snapshot=offering.price_eur,
                    merchant_reference=f"activity-authorisation-{mode}",
                )
                payload = {
                    **self.payload,
                    "key": purchase.merchant_reference,
                    "id": f"single-{mode}",
                }
                provider.get_payment.reset_mock()
                provider.get_payment.return_value = {
                    "id": payload["id"],
                    "key": payload["key"],
                    "currency": "EUR",
                    "value": str(purchase.total_price_eur),
                    "payment_status": status,
                    "captures": [{"id": "already-captured", "status": "success"}]
                    if status == "paid"
                    else [],
                }

                self.assertEqual(self.webhook(payload).status_code, 200)
                self.assertEqual(self.webhook(payload).status_code, 200)
                provider.get_payment.assert_called_once_with(payload["id"])
                purchase.refresh_from_db()
                self.assertEqual(purchase.status, EntitlementStatus.PENDING)
                self.assertFalse(purchase.provider_payment_id)
                self.assertFalse(purchase.provider_capture_id)
                self.assertEqual(purchase.document_status, BookingDocumentStatus.NOT_REQUIRED)
                self.assertEqual(purchase.credit_balance, 0)
                self.assertEqual(purchase.payment_events.get().provider_status, status)
        issue.assert_not_called()
        self.assertEqual(len(mail.outbox), 0)

    @patch("hotel.services.payments.EasypayClient")
    def test_rejects_unknown_references_operations_and_invalid_ids_without_provider_lookup(
        self, gateway
    ):
        for changed in (
            {"key": "unknown-booking"},
            {"key": "activity-unknown"},
            {"id": "invalid/id"},
            {"status": "invented"},
            {"type": "void"},
            {"type": "subscription_failover"},
            {"type": "subscription_failover_create"},
            {"type": "", "transaction": {"type": "authorisation"}},
        ):
            with self.subTest(changed=changed):
                self.assertEqual(self.webhook({**self.payload, **changed}).status_code, 400)
        gateway.return_value.get_payment.assert_not_called()
        self.assertFalse(self.payment.events.exists())

    @patch("hotel.services.payments.EasypayClient")
    def test_rejects_mismatched_provider_identity_and_bound_payment_ids(self, gateway):
        provider = gateway.return_value
        original = verified_payment(self.payment)
        for changed in (
            {"id": "unrelated-single"},
            {"key": "different-reference"},
            {"currency": ""},
            {"currency": "USD"},
            {"value": "0.01"},
        ):
            with self.subTest(changed=changed):
                provider.get_payment.return_value = {**original, **changed}
                self.assertEqual(self.webhook(self.payload).status_code, 400)
        self.assertFalse(self.payment.events.exists())

        provider.get_payment.reset_mock()
        self.payment.provider_payment_id = "already-bound"
        self.payment.save(update_fields=("provider_payment_id",))
        provider.get_payment.return_value = original
        self.assertEqual(self.webhook(self.payload).status_code, 400)
        provider.get_payment.assert_not_called()
        self.assertFalse(self.payment.events.exists())

    @patch("hotel.services.payments.EasypayClient")
    def test_temporary_provider_failure_can_retry_and_records_only_verified_event(self, gateway):
        provider = gateway.return_value
        provider.get_payment.side_effect = PaymentGatewayUnavailable("temporary outage")
        self.assertEqual(self.webhook(self.payload).status_code, 503)
        self.assertFalse(self.payment.events.exists())
        provider.get_payment.side_effect = None
        provider.get_payment.return_value = {**verified_payment(self.payment), "payment_status": ""}
        self.assertEqual(self.webhook(self.payload).status_code, 503)
        self.assertFalse(self.payment.events.exists())

        provider.get_payment.return_value["payment_status"] = "failed"
        self.assertEqual(self.webhook({**self.payload, "status": "failed"}).status_code, 200)
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, PaymentStatus.PENDING)
        self.assertEqual(self.payment.events.get().details["notification_status"], "failed")
