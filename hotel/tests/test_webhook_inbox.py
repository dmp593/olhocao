import base64
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal
from io import StringIO
from threading import Barrier
from unittest.mock import patch

from django.core.management import call_command
from django.db import DatabaseError, connection, connections
from django.test import (
    Client,
    TestCase,
    TransactionTestCase,
    override_settings,
    skipUnlessDBFeature,
)
from django.urls import reverse
from django.utils import timezone

from activities.models import EntitlementStatus, OfferingMode
from activities.services.billing import create_entitlement
from activities.tests.factories import create_offering
from activities.tests.test_billing import (
    FakePackNotificationClient,
    FakePurchaseClient,
    FakeSubscriptionNotificationClient,
)
from hotel.models import (
    BookingRefundStatus,
    BookingStatus,
    EasypayWebhook,
    EasypayWebhookFailure,
    FiscalSubmissionRejection,
    PaymentStatus,
)
from hotel.services import webhooks
from hotel.services.payments import PaymentGatewayError
from hotel.tests.factories import (
    create_account,
    create_booking,
    create_pet,
    refund_capture_response,
)
from hotel.tests.test_payments import verified_payment

WEBHOOK_CREDENTIALS = {
    "EASYPAY_WEBHOOK_USERNAME": "inbox-webhook",
    "EASYPAY_WEBHOOK_PASSWORD": "private-test-password",
}


class WebhookInboxFixture:
    def setUp(self):
        self.customer = create_account()
        self.booking, _ = create_booking(self.customer)
        self.payment = self.booking.payment_attempts.create(
            merchant_reference="booking-inbox-capture",
            amount_eur=self.booking.total_price_eur,
        )
        self.payload = {
            "id": "single-1",
            "key": self.payment.merchant_reference,
            "type": "capture",
            "status": "success",
            "date": "2026-12-11 13:15:12",
        }

    def post_webhook(self, *, client=None, **changes):
        credentials = base64.b64encode(b"inbox-webhook:private-test-password").decode()
        return (client or self.client).post(
            reverse("hotel:easypay_webhook"),
            data={**self.payload, **changes},
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Basic {credentials}",
        )


@override_settings(**WEBHOOK_CREDENTIALS)
class WebhookInboxTests(WebhookInboxFixture, TestCase):
    def run_worker(self, command="process_easypay_webhooks", **options):
        output = StringIO()
        call_command(command, stdout=output, **options)
        return output.getvalue()

    @patch("hotel.services.webhooks._dispatch")
    def test_receipt_is_durable_and_deduplicates_without_storing_free_text(self, dispatch):
        details = {
            "messages": ["private payment message"],
            "customer": {"name": "Private Name", "email": "buyer@example.invalid"},
            "transaction": {"id": "transaction-1", "private": "data"},
        }
        self.assertEqual(self.post_webhook(**details).status_code, 200)
        self.assertEqual(self.post_webhook(**{**details, "messages": ["changed"]}).status_code, 200)
        dispatch.assert_not_called()
        notification = EasypayWebhook.objects.get()
        self.assertEqual(notification.reference, self.payment.merchant_reference)
        self.assertEqual(notification.transaction_id, "transaction-1")
        self.assertEqual(notification.attempts, 0)
        self.assertNotIn("Private Name", str(EasypayWebhook.objects.values().get()))

        self.assertIn("Processed: 1", self.run_worker(limit=50))
        self.assertIn("Processed: 0", self.run_worker(limit=50))
        self.assertEqual(self.post_webhook(**details).status_code, 200)
        self.assertEqual(EasypayWebhook.objects.count(), 1)
        dispatch.assert_called_once_with({**self.payload, "transaction": {"id": "transaction-1"}})
        notification.refresh_from_db()
        self.assertIsNotNone(notification.processed_at)
        self.assertEqual(notification.attempts, 1)

    @patch("hotel.services.webhooks._dispatch")
    def test_rejects_malformed_or_unknown_operations_without_contacting_provider(self, dispatch):
        for changes in (
            {"key": "unknown-booking"},
            {"key": "activity-unknown"},
            {"key": "looks/invalid"},
            {"id": "single/1"},
            {"status": "pending"},
            {"type": "void"},
            {"type": "subscription_capture"},
            {"type": "refund"},
            {"type": "", "transaction": {"id": "tx", "type": "capture"}},
            {"transaction": {"id": "bad path"}},
            {"transaction": {"type": "chargeback"}},
            {"date": "2026-13-11 13:15:12"},
            {"date": ""},
            {"date": {"customer": "something"}},
            {"messages": {"reason": "invalid object"}},
        ):
            with self.subTest(changes=changes):
                self.assertEqual(self.post_webhook(**changes).status_code, 400)
        dispatch.assert_not_called()
        self.assertFalse(EasypayWebhook.objects.exists())

    @patch("hotel.services.payments._complete_payment_side_effects")
    @patch("hotel.services.payments.EasypayClient")
    def test_retry_after_provider_settlement_confirms_booking_once(self, gateway, complete):
        provider = gateway.return_value
        provider.get_payment.return_value = {
            **verified_payment(self.payment),
            "payment_status": "pending",
            "captures": [],
        }
        self.assertEqual(self.post_webhook().status_code, 200)
        provider.get_payment.assert_not_called()

        self.assertIn("retry: 1", self.run_worker())
        notification = EasypayWebhook.objects.get()
        self.assertEqual(notification.last_failure, EasypayWebhookFailure.UNAVAILABLE)
        self.assertIsNone(notification.processed_at)
        self.assertGreater(notification.process_after, timezone.now())
        complete.assert_not_called()
        self.run_worker()
        provider.get_payment.assert_called_once()

        provider.get_payment.return_value = verified_payment(self.payment)
        provider.get_capture.return_value = refund_capture_response(
            self.payment, capture_id="capture-1", payment_id="single-1"
        )
        EasypayWebhook.objects.filter(pk=notification.pk).update(process_after=timezone.now())
        self.assertIn("Processed: 1", self.run_worker())
        self.assertEqual(self.post_webhook().status_code, 200)
        self.run_worker()
        self.booking.refresh_from_db()
        self.assertEqual(self.booking.status, BookingStatus.PAID)
        self.assertEqual(provider.get_payment.call_count, 2)
        complete.assert_called_once()

    @override_settings(EASYPAY_ENVIRONMENT="sandbox")
    @patch("activities.services.billing.issue_activity_document_safely")
    @patch("activities.services.billing.EasypayClient")
    def test_pack_and_subscription_events_are_processed_only_by_worker(self, gateway, issue):
        pet = create_pet(self.customer)
        for mode, event_type, fake in (
            (OfferingMode.PACK, "capture", FakePackNotificationClient),
            (OfferingMode.SUBSCRIPTION, "subscription_capture", FakeSubscriptionNotificationClient),
        ):
            with self.subTest(mode=mode):
                purchase = create_entitlement(
                    customer=self.customer,
                    pet=pet,
                    offering=create_offering(mode=mode, remote_id=f"inbox-{mode}"),
                    actor=self.customer.user,
                    client=FakePurchaseClient(),
                )
                gateway.return_value = fake(purchase)
                payload = {
                    "key": purchase.merchant_reference,
                    "type": event_type,
                    "id": purchase.provider_subscription_id or f"single-{mode}",
                }
                self.assertEqual(self.post_webhook(**payload).status_code, 200)
                self.assertEqual(self.post_webhook(**payload).status_code, 200)
                self.assertFalse(purchase.payment_events.exists())
                self.assertEqual(purchase.credit_balance, 0)
                self.assertIn("Processed: 1", self.run_worker())
                purchase.refresh_from_db()
                self.assertEqual(purchase.status, EntitlementStatus.ACTIVE)
                self.assertEqual(purchase.payment_events.count(), 1)

    @patch("hotel.services.refunds.issue_booking_refund_credit_note")
    @patch("hotel.services.payments.EasypayClient")
    def test_refund_is_verified_by_worker_against_original_ledger(self, gateway, issue):
        self.payment.provider_capture_id = "cash-capture"
        self.payment.status = PaymentStatus.PAID
        self.payment.save(update_fields=("status", "provider_capture_id"))
        refund = self.payment.booking_refunds.create(
            amount_eur=Decimal("4.00"), refund_reference="inbox-refund", reason="CS refund"
        )
        gateway.return_value.get_refund.return_value = {
            "id": "cash-refund-id",
            "transaction_key": refund.refund_reference,
            "value": "4.00",
            "status": "success",
            "capture": {"id": "cash-capture"},
        }
        self.assertEqual(
            self.post_webhook(
                id="cash-refund-id", key=refund.refund_reference, type="refund"
            ).status_code,
            200,
        )
        gateway.return_value.get_refund.assert_not_called()
        self.assertIn("Processed: 1", self.run_worker())
        refund.refresh_from_db()
        self.assertEqual(refund.status, BookingRefundStatus.REFUNDED)
        issue.assert_called_once_with(refund)

    @patch("hotel.services.payments.EasypayClient")
    def test_fallback_job_processes_chargeback_and_preserves_booking_history(self, gateway):
        self.booking.status = BookingStatus.PAID
        self.booking.save(update_fields=("status",))
        self.payment.status = PaymentStatus.PAID
        self.payment.provider_payment_id = "single-1"
        self.payment.provider_capture_id = "capture-1"
        self.payment.save(update_fields=("status", "provider_payment_id", "provider_capture_id"))
        provider = gateway.return_value
        provider.list_chargebacks.return_value = [
            {
                "id": "dispute-1",
                "amount": "1.00",
                "capture": {"id": "capture-1", "payment_id": "single-1"},
            }
        ]
        self.assertEqual(self.post_webhook(type="chargeback").status_code, 200)
        provider.list_chargebacks.assert_not_called()
        self.assertIn("reconciled webhooks: 1", self.run_worker("reconcile_hotel_payments"))
        self.booking.refresh_from_db()
        self.assertEqual(self.booking.status, BookingStatus.PAYMENT_DISPUTED)
        self.assertEqual(self.payment.events.filter(event_type="chargeback").count(), 1)

    @patch("hotel.services.webhooks._dispatch")
    def test_worker_exit_before_completion_is_retried_after_lease(self, dispatch):
        self.assertEqual(self.post_webhook().status_code, 200)
        dispatch.side_effect = SystemExit
        with self.assertRaises(SystemExit):
            self.run_worker()
        notification = EasypayWebhook.objects.get()
        self.assertEqual(notification.attempts, 1)
        self.assertGreater(notification.lease_until, timezone.now())
        self.assertIsNone(notification.processed_at)
        self.assertIn("Processed: 0", self.run_worker())
        dispatch.assert_called_once()
        EasypayWebhook.objects.filter(pk=notification.pk).update(lease_until=timezone.now())
        dispatch.side_effect = None
        self.assertIn("Processed: 1", self.run_worker())
        notification.refresh_from_db()
        self.assertEqual(notification.attempts, 2)
        self.assertIsNotNone(notification.processed_at)

    @patch("hotel.services.webhooks._dispatch")
    def test_persistent_failure_is_visible_to_staff_and_can_be_reprocessed(self, dispatch):
        self.assertEqual(self.post_webhook().status_code, 200)
        notification = EasypayWebhook.objects.get()
        EasypayWebhook.objects.filter(pk=notification.pk).update(
            attempts=webhooks.MAX_AUTOMATIC_ATTEMPTS - 1
        )
        dispatch.side_effect = PaymentGatewayError("remote response containing private data")
        self.assertIn("review: 1", self.run_worker())
        notification.refresh_from_db()
        self.assertEqual(notification.last_failure, EasypayWebhookFailure.VERIFICATION)
        self.assertIsNone(notification.process_after)

        staff = create_account(username="webhook-inbox-staff", staff=True)
        self.client.force_login(staff.user)
        url = reverse("backoffice:payments")
        response = self.client.get(url)
        self.assertContains(response, "Easypay notifications needing attention")
        self.assertContains(response, self.payment.merchant_reference)
        self.assertNotContains(response, "remote response containing private data")
        self.client.force_login(self.customer.user)
        self.assertEqual(self.client.get(url).status_code, 403)

        dispatch.side_effect = None
        self.assertIn("Notification processed", self.run_worker(retry=notification.pk))
        notification.refresh_from_db()
        self.assertEqual(notification.attempts, webhooks.MAX_AUTOMATIC_ATTEMPTS + 1)
        self.assertIsNotNone(notification.processed_at)
        self.client.force_login(staff.user)
        self.assertNotContains(self.client.get(url), "Easypay notifications needing attention")

    def test_staff_can_review_old_failures_and_overdue_events_on_separate_pages(self):
        now = timezone.now()
        older = now - timedelta(minutes=6)
        for index in range(12):
            self.assertEqual(self.post_webhook(id=f"overdue-{index}").status_code, 200)
        EasypayWebhook.objects.update(
            process_after=older, received_at=older, last_failure=EasypayWebhookFailure.VERIFICATION
        )
        EasypayWebhook.objects.filter(provider_id="overdue-1").update(last_failure="")
        self.post_webhook(id="recent-inbox-demo-1")
        self.post_webhook(id="processed-old")
        EasypayWebhook.objects.filter(provider_id="processed-old").update(
            process_after=None,
            received_at=older,
            processed_at=now,
            last_failure=EasypayWebhookFailure.VERIFICATION,
        )
        for index in range(13):
            FiscalSubmissionRejection.objects.create(
                document_type="FR", reference=f"fiscal-rejection-{index:02}"
            )
        staff = create_account(username="webhook-attention-staff", staff=True)
        self.client.force_login(staff.user)
        url = reverse("backoffice:payments")

        page = self.client.get(url)
        fiscal_panel = '<details id="fiscal-rejections" class="management-payment-panel mb-3"'
        webhook_panel = (
            '<details id="easypay-webhook-failures" class="management-payment-panel mb-3"'
        )
        self.assertContains(page, f"{fiscal_panel}>")
        self.assertContains(page, f"{webhook_panel}>")
        self.assertContains(page, 'href="#payments-register-title"')
        self.assertContains(page, "Needs attention · 13")
        self.assertContains(page, "12 notifications require attention")
        self.assertContains(page, "Earlier notifications")
        self.assertNotContains(page, "processed-old")
        self.assertNotContains(page, "overdue-0")
        self.assertNotContains(page, "recent-inbox-demo-1")

        older_page = self.client.get(
            url, {"q": "booking-ref", "state": "attention", "rejection_page": 2, "webhook_page": 2}
        )
        self.assertContains(older_page, f"{fiscal_panel} open>")
        self.assertContains(older_page, f"{webhook_panel} open>")
        self.assertContains(older_page, "fiscal-rejection-00")
        self.assertNotContains(older_page, "fiscal-rejection-12")
        self.assertContains(
            older_page,
            "?q=booking-ref&amp;state=attention&amp;rejection_page=2&amp;webhook_page=1"
            "#easypay-webhook-failures-title",
        )
        self.assertContains(
            older_page,
            "?q=booking-ref&amp;state=attention&amp;rejection_page=1&amp;webhook_page=2"
            "#fiscal-rejections-title",
        )
        self.assertContains(older_page, "Newer notifications")
        self.assertContains(older_page, "overdue-0")
        self.assertContains(older_page, "overdue-1")
        self.assertContains(older_page, "Waiting for processing for over 5 minutes")
        self.assertNotContains(older_page, "overdue-10")

    @patch("hotel.services.webhooks._dispatch")
    def test_expired_last_claim_cannot_overwrite_financial_review(self, dispatch):
        self.assertEqual(self.post_webhook().status_code, 200)
        notification = EasypayWebhook.objects.get()
        EasypayWebhook.objects.filter(pk=notification.pk).update(
            attempts=webhooks.MAX_AUTOMATIC_ATTEMPTS - 1
        )

        def claim_expires(_):
            later = timezone.now() + webhooks.LEASE_DURATION + timedelta(seconds=1)
            with patch("hotel.services.webhooks.timezone.now", return_value=later):
                self.assertIn("review: 1", self.run_worker())

        dispatch.side_effect = claim_expires
        self.assertIn("Processed: 0", self.run_worker())
        notification.refresh_from_db()
        self.assertEqual(notification.last_failure, EasypayWebhookFailure.INTERRUPTED)
        self.assertIsNone(notification.processed_at)


@override_settings(**WEBHOOK_CREDENTIALS)
class WebhookInboxTransactionTests(WebhookInboxFixture, TransactionTestCase):
    @patch("hotel.services.webhooks._dispatch")
    def test_commit_failure_returns_retryable_status_without_persisting_inbox(self, dispatch):
        with patch.object(connection, "commit", side_effect=DatabaseError("database write failed")):
            self.assertEqual(self.post_webhook().status_code, 503)
        self.assertFalse(EasypayWebhook.objects.exists())
        dispatch.assert_not_called()

    @skipUnlessDBFeature("has_select_for_update")
    @patch("hotel.services.webhooks._dispatch")
    def test_parallel_reception_and_workers_claim_a_single_notification(self, dispatch):
        together = Barrier(2, timeout=10)

        def receive():
            try:
                together.wait()
                return self.post_webhook(client=Client()).status_code
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(list(pool.map(lambda _: receive(), range(2))), [200, 200])
        dispatch.assert_not_called()
        notification = EasypayWebhook.objects.get()
        process = webhooks._process_webhook

        def compete(*args, **kwargs):
            together.wait()
            return process(*args, **kwargs)

        def worker():
            try:
                return webhooks.drain_easypay_webhooks(50)["processed"]
            finally:
                connections.close_all()

        with patch.object(webhooks, "_process_webhook", side_effect=compete):
            with ThreadPoolExecutor(max_workers=2) as pool:
                self.assertEqual(sum(pool.map(lambda _: worker(), range(2))), 1)
        notification.refresh_from_db()
        self.assertEqual(notification.attempts, 1)
        self.assertIsNotNone(notification.processed_at)
        dispatch.assert_called_once()
