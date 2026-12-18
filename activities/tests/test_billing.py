from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import patch
from uuid import uuid4

from django.core import mail
from django.test import TestCase, override_settings
from django.utils import timezone

from accounts.models import NotificationDelivery
from activities.models import (
    ActivityCheckoutIntent,
    ActivityPaymentEvent,
    CreditLedgerEntry,
    EntitlementStatus,
    OfferingMode,
    RefundStatus,
    ServiceEntitlement,
    SubscriptionCycle,
    SubscriptionCycleStatus,
    SubscriptionManagementAction,
)
from activities.services.billing import (
    _send_cycle_document_email,
    add_billing_period,
    create_entitlement,
    process_activity_notification,
    reconcile_activity_payment,
    send_entitlement_payment_link_email,
)
from activities.tests.factories import create_offering
from hotel.models import BookingDocumentStatus
from hotel.services.payments import (
    PaymentGatewayError,
    PaymentGatewayRejected,
    PaymentGatewayUnavailable,
    PaymentLinkResult,
    SubscriptionResult,
)
from hotel.tests.factories import create_account, create_pet


class FakePurchaseClient:
    def create_single_payment_link(self, **kwargs):
        self.single_payload = kwargs
        return PaymentLinkResult(
            provider_link_id="link-1",
            url="https://shortener.test.easypay.pt/pack",
            qr_code_url="https://shortener.test.easypay.pt/pack/qr",
            expires_at=kwargs["expires_at"],
        )

    def create_subscription(self, **kwargs):
        self.subscription_payload = kwargs
        return SubscriptionResult("subscription-1", "https://shortener.test.easypay.pt/card")


class FakePackNotificationClient:
    def __init__(self, entitlement):
        self.entitlement = entitlement
        self.capture_id = "capture-1"
        self.refund_requests = []

    def get_payment(self, provider_id):
        self.payment_id = provider_id
        return {
            "id": provider_id,
            "key": self.entitlement.merchant_reference,
            "value": "49.90",
            "currency": "EUR",
            "payment_status": "paid",
            "method": {"type": "MBW"},
            "captures": [{"id": self.capture_id, "status": "success"}],
        }

    def create_refund(self, capture_id, *, amount, reference):
        self.refund_requests.append((capture_id, amount, reference))
        return {"id": "pack-refund-1"}

    def get_capture(self, capture_id):
        return {
            "id": capture_id,
            "payment_id": self.entitlement.provider_payment_id
            or getattr(self, "payment_id", "payment-1"),
            "payment_type": "single",
            "transaction_key": self.entitlement.merchant_reference,
            "value": str(self.entitlement.total_price_eur),
            "status": "success",
        }


class FailedPackNotificationClient(FakePackNotificationClient):
    def get_payment(self, provider_id):
        payment = super().get_payment(provider_id)
        payment["payment_status"] = "failed"
        payment["captures"] = []
        return payment


class FakeSubscriptionNotificationClient:
    def __init__(self, entitlement):
        self.entitlement = entitlement
        self.refund_requests = []

    def get_subscription(self, provider_id):
        return {
            "message": {
                "id": provider_id,
                "key": self.entitlement.merchant_reference,
                "value": 49.90,
                "method": {"type": "CC", "status": "active"},
                "transactions": [
                    {
                        "id": "subscription-transaction-1",
                        "status": "success",
                        "capture": {"id": "subscription-capture-1", "status": "success"},
                    }
                ],
            }
        }

    def create_refund(self, capture_id, *, amount, reference):
        self.refund_requests.append((capture_id, amount, reference))
        return {"id": "subscription-refund-1"}

    def get_capture(self, capture_id):
        return {
            "id": capture_id,
            "payment_id": self.entitlement.provider_payment_id,
            "payment_type": "subscription",
            "transaction_key": self.entitlement.merchant_reference,
            "value": str(self.entitlement.total_price_eur),
            "status": "success",
        }


class FailingRefundClient(FakeSubscriptionNotificationClient):
    def create_refund(self, capture_id, *, amount, reference):
        raise PaymentGatewayError("Temporary refund failure")


class UnconfirmedSubscriptionCaptureClient(FakeSubscriptionNotificationClient):
    def get_subscription(self, provider_id):
        response = super().get_subscription(provider_id)
        response["message"]["transactions"] = [{"id": "failed-transaction", "status": "failed"}]
        return response


class WrongSubscriptionCurrencyClient(FakeSubscriptionNotificationClient):
    def get_subscription(self, provider_id):
        response = super().get_subscription(provider_id)
        response["message"]["currency"] = "USD"
        return response


class FailedCycleAfterSuccessfulCycleClient(FakeSubscriptionNotificationClient):
    def get_subscription(self, provider_id):
        response = super().get_subscription(provider_id)
        response["message"]["transactions"].append(
            {
                "id": "subscription-transaction-2",
                "status": "failed",
            }
        )
        return response


class FlatSubscriptionNotificationClient(FakeSubscriptionNotificationClient):
    def __init__(self, entitlement):
        super().__init__(entitlement)
        self.first_capture_at = timezone.now() - timedelta(days=14)
        self.last_capture_at = timezone.now() - timedelta(days=7)
        self.capture_requests = []
        self.cycles = []
        self.capture_overrides = {}

    def get_subscription(self, provider_id, *, allow_not_found=False):
        return {
            "id": provider_id,
            "key": self.entitlement.merchant_reference,
            "value": 49.90,
            "currency": "EUR",
            "method": {"type": "CC", "status": "active"},
            "transactions": [
                {
                    "id": capture_id,
                    "key": self.entitlement.merchant_reference,
                    "date": captured_at.isoformat(),
                    "values": {"requested": 49.90, "paid": 49.90},
                }
                for capture_id, captured_at in (
                    ("real-capture-new", self.last_capture_at),
                    ("real-capture-old", self.first_capture_at),
                )
            ],
        }

    def get_capture(self, capture_id):
        self.capture_requests.append(capture_id)
        return {
            "id": capture_id,
            "status": "success",
            "value": 49.90,
            "payment_type": "subscription",
            "transaction_key": self.entitlement.merchant_reference,
            "payment_id": f"separate-payment-{capture_id}",
            **self.capture_overrides,
        }

    def list_subscription_cycles(self, provider_id):
        return self.cycles


class FakeChargebackClient:
    def __init__(self, *, capture_id, payment_id=""):
        self.capture_id = capture_id
        self.payment_id = payment_id
        self.stopped = []

    def list_chargebacks(self, capture_id):
        return [
            {
                "id": "chargeback-1",
                "amount": "49.90",
                "capture": {
                    "id": self.capture_id,
                    "payment_id": self.payment_id,
                },
            }
        ]

    def stop_subscription(self, provider_subscription_id):
        self.stopped.append(provider_subscription_id)


class ActivityBillingTests(TestCase):
    def setUp(self):
        self.customer = create_account()
        self.pet = create_pet(self.customer)

    @patch("activities.services.billing.issue_activity_document_safely")
    @patch("activities.services.billing._send_activation_email")
    def test_reconciling_the_same_pack_payment_twice_only_counts_the_first_capture(
        self,
        send_email,
        issue_document,
    ):
        entitlement = create_entitlement(
            customer=self.customer,
            pet=self.pet,
            offering=create_offering(),
            actor=self.customer.user,
            client=FakePurchaseClient(),
        )
        client = FakePackNotificationClient(entitlement)
        link = {
            "id": entitlement.provider_link_id,
            "payment": {"id": "payment-1", "capture": {"key": entitlement.merchant_reference}},
        }
        with patch.object(client, "get_payment_link", return_value=link, create=True):
            self.assertEqual(reconcile_activity_payment(entitlement, client=client), 1)
            self.assertEqual(reconcile_activity_payment(entitlement, client=client), 0)
        self.assertEqual(entitlement.credit_entries.count(), 1)
        send_email.assert_called_once()
        issue_document.assert_called_once()

    def test_purchase_reentrant_submission_only_makes_one_provider_call(self):
        for mode, gateway in (
            (OfferingMode.PACK, "create_single_payment_link"),
            (OfferingMode.ONE_OFF, "create_single_payment_link"),
            (OfferingMode.SUBSCRIPTION, "create_subscription"),
        ):
            with self.subTest(mode=mode):
                offering = create_offering(mode=mode, remote_id=f"reentrant-{mode}")
                client = FakePurchaseClient()
                create = getattr(client, gateway)
                kwargs = {
                    "customer": self.customer,
                    "pet": self.pet,
                    "offering": offering,
                    "actor": self.customer.user,
                    "client": client,
                }

                def reentrant(checkout_kwargs=kwargs, submit=create, **payload):
                    with self.assertRaises(PaymentGatewayUnavailable):
                        create_entitlement(**checkout_kwargs)
                    return submit(**payload)

                with patch.object(client, gateway, side_effect=reentrant) as provider:
                    entitlement = create_entitlement(**kwargs)
                    repeated = create_entitlement(**kwargs)

                self.assertEqual(entitlement.pk, repeated.pk)
                self.assertEqual(offering.entitlements.count(), 1)
                self.assertIsNone(entitlement.provider_submission_started_at)
                provider.assert_called_once()

    def test_pack_timeout_holds_original_reference_until_link_expiry(self):
        offering = create_offering()
        client = FakePurchaseClient()
        kwargs = dict(
            customer=self.customer,
            pet=self.pet,
            offering=offering,
            actor=self.customer.user,
            client=client,
        )
        send = client.create_single_payment_link
        with (
            patch.object(client, "list_payments_by_key", return_value=[], create=True),
            patch.object(
                client,
                "create_single_payment_link",
                side_effect=PaymentGatewayUnavailable("timeout"),
            ) as provider,
        ):
            with self.assertRaises(PaymentGatewayUnavailable):
                create_entitlement(**kwargs)
            entitlement = offering.entitlements.get()
            with self.assertRaises(PaymentGatewayUnavailable):
                create_entitlement(**kwargs)
            provider.assert_called_once()
            self.assertIsNotNone(entitlement.provider_submission_started_at)
            entitlement.payment_expires_at = timezone.now() - timedelta(minutes=1)
            entitlement.provider_synced_at = timezone.now() - timedelta(minutes=2)
            entitlement.save(update_fields=("payment_expires_at", "provider_synced_at"))
            provider.side_effect = send

            replacement = create_entitlement(**kwargs)

        entitlement.refresh_from_db()
        self.assertEqual(entitlement.status, EntitlementStatus.EXPIRED)
        self.assertNotEqual(entitlement.merchant_reference, replacement.merchant_reference)
        self.assertEqual(provider.call_count, 2)

    @patch("activities.services.billing.issue_activity_document_safely")
    @patch("activities.services.billing._send_activation_email")
    def test_confirming_checkout_after_lost_capture_binds_form_to_recovered_purchase(
        self, send_email, issue_document
    ):
        client = FakePurchaseClient()
        purchase = {
            "customer": self.customer,
            "pet": self.pet,
            "offering": create_offering(),
            "actor": self.customer.user,
            "client": client,
        }
        entitlement = create_entitlement(**purchase)
        entitlement.payment_expires_at = timezone.now() - timedelta(days=2)
        entitlement.save(update_fields=("payment_expires_at",))
        token = uuid4()
        webhook = FakePackNotificationClient(entitlement)
        with (
            patch.object(
                client,
                "get_payment_link",
                create=True,
                return_value={
                    "id": entitlement.provider_link_id,
                    "status": "FINALIZED",
                    "payment": {"id": "single", "capture": {"key": entitlement.merchant_reference}},
                },
            ),
            patch.object(client, "get_payment", create=True, wraps=webhook.get_payment),
            patch.object(client, "get_capture", create=True, wraps=webhook.get_capture),
            patch.object(client, "create_single_payment_link") as create_link,
        ):
            for _attempt in range(2):
                result = create_entitlement(**purchase, checkout_intent_token=token)
                self.assertEqual(result.pk, entitlement.pk)
                self.assertEqual(result.status, EntitlementStatus.ACTIVE)
            create_link.assert_not_called()
        self.assertEqual(
            ActivityCheckoutIntent.objects.get(pk=token).entitlement_id, entitlement.pk
        )
        self.assertEqual(entitlement.credit_entries.count(), 1)
        send_email.assert_called_once()
        issue_document.assert_called_once()

    def test_checkout_definitive_rejection_can_retry_same_reference(self):
        offering = create_offering()
        client = FakePurchaseClient()
        kwargs = dict(
            customer=self.customer,
            pet=self.pet,
            offering=offering,
            actor=self.customer.user,
            client=client,
        )
        send = client.create_single_payment_link
        with patch.object(
            client, "create_single_payment_link", side_effect=PaymentGatewayRejected("rejected")
        ) as provider:
            with self.assertRaises(PaymentGatewayRejected):
                create_entitlement(**kwargs)
            entitlement = offering.entitlements.get()
            self.assertIsNone(entitlement.provider_submission_started_at)
            provider.side_effect = send
            retried = create_entitlement(**kwargs)

        self.assertEqual(retried.pk, entitlement.pk)
        self.assertEqual(provider.call_count, 2)
        self.assertEqual(
            provider.call_args_list[0].kwargs["merchant_reference"], retried.merchant_reference
        )

    def test_subscription_invalid_response_is_recovered_by_reference_without_reposting(self):
        offering = create_offering(mode=OfferingMode.SUBSCRIPTION)
        client = FakePurchaseClient()
        kwargs = dict(
            customer=self.customer,
            pet=self.pet,
            offering=offering,
            actor=self.customer.user,
            client=client,
        )
        with patch.object(
            client, "create_subscription", return_value=SubscriptionResult("", "")
        ) as provider:
            with self.assertRaises(PaymentGatewayUnavailable):
                create_entitlement(**kwargs)
            entitlement = offering.entitlements.get()
            row = {
                "key": entitlement.merchant_reference,
                "id": "recovered-subscription",
                "value": "49.90",
                "currency": "USD",
                "method": {
                    "status": "pending",
                    "url": "https://shortener.test.easypay.pt/recovered",
                },
            }
            with (
                patch.object(client, "list_subscriptions_by_key", return_value=[row], create=True),
                patch.object(client, "get_subscription", return_value=row, create=True),
            ):
                with self.assertRaises(PaymentGatewayUnavailable):
                    create_entitlement(**kwargs)
                row["currency"] = "EUR"
                recovered = create_entitlement(**kwargs)

        self.assertEqual(recovered.provider_subscription_id, "recovered-subscription")
        self.assertEqual(recovered.payment_url, "https://shortener.test.easypay.pt/recovered")
        self.assertIsNone(recovered.provider_submission_started_at)
        provider.assert_called_once()

    @patch("activities.services.billing.issue_activity_document_safely")
    def test_capture_before_pack_checkout_response_keeps_paid_state(self, issue_document):
        offering = create_offering()
        client = FakePurchaseClient()
        send = client.create_single_payment_link

        def capture_first(**payload):
            reference = payload["merchant_reference"]
            prepared = ServiceEntitlement.objects.get(merchant_reference=reference)
            process_activity_notification(
                {"id": "payment-1", "key": reference, "type": "capture", "status": "success"},
                client=FakePackNotificationClient(prepared),
            )
            return send(**payload)

        with patch.object(client, "create_single_payment_link", side_effect=capture_first):
            result = create_entitlement(
                customer=self.customer,
                pet=self.pet,
                offering=offering,
                actor=self.customer.user,
                client=client,
            )
        self.assertEqual(result.status, EntitlementStatus.ACTIVE)
        self.assertEqual(result.provider_capture_id, "capture-1")
        self.assertEqual(result.provider_link_id, "link-1")
        self.assertEqual(result.credit_entries.count(), 1)
        issue_document.assert_called_once()

    @patch("activities.services.billing.issue_activity_document_safely", return_value=None)
    @patch("activities.services.billing.send_mail", side_effect=[RuntimeError("SMTP outage"), 1])
    def test_pack_activation_delivery_retries_failure_and_remembers_success(
        self, send_mail, issue_document
    ):
        entitlement = create_entitlement(
            customer=self.customer,
            pet=self.pet,
            offering=create_offering(),
            actor=self.customer.user,
            client=FakePurchaseClient(),
        )
        client = FakePackNotificationClient(entitlement)
        payload = {
            "id": "payment-1",
            "key": entitlement.merchant_reference,
            "type": "capture",
            "status": "success",
        }

        process_activity_notification(payload, client=client)
        entitlement.refresh_from_db()
        self.assertIsNone(entitlement.confirmation_sent_at)
        process_activity_notification(payload, client=client)
        process_activity_notification(payload, client=client)

        entitlement.refresh_from_db()
        self.assertIsNotNone(entitlement.confirmation_sent_at)
        self.assertEqual(send_mail.call_count, 2)

    @patch("activities.services.billing.issue_activity_document_safely", return_value=None)
    @patch("activities.services.billing.send_mail", side_effect=[RuntimeError("SMTP outage"), 1])
    def test_unexpected_payment_notice_retries_failure_without_repeating_refund(
        self, send_mail, issue_document
    ):
        entitlement = create_entitlement(
            customer=self.customer,
            pet=self.pet,
            offering=create_offering(mode=OfferingMode.SUBSCRIPTION),
            actor=self.customer.user,
            client=FakePurchaseClient(),
        )
        entitlement.status = EntitlementStatus.CANCELLED
        entitlement.save(update_fields=("status",))
        client = FakeSubscriptionNotificationClient(entitlement)
        payload = {
            "id": "subscription-1",
            "key": entitlement.merchant_reference,
            "type": "subscription_capture",
            "status": "success",
        }

        process_activity_notification(payload, client=client)
        process_activity_notification(payload, client=client)
        process_activity_notification(payload, client=client)

        self.assertEqual(send_mail.call_count, 2)
        self.assertEqual(len(client.refund_requests), 1)

    @patch("activities.services.billing.send_mail", side_effect=[RuntimeError("SMTP outage"), 1])
    def test_receipt_delivery_retries_failure_and_remembers_success(self, send_mail):
        entitlement = create_entitlement(
            customer=self.customer,
            pet=self.pet,
            offering=create_offering(mode=OfferingMode.SUBSCRIPTION),
            actor=self.customer.user,
            client=FakePurchaseClient(),
        )
        cycle = entitlement.subscription_cycles.create(
            provider_cycle_id="capture:subscription-capture",
            provider_capture_id="subscription-capture",
            status=SubscriptionCycleStatus.PAID,
            amount_eur=entitlement.total_price_eur,
            toconline_sale_document_id="receipt-1",
        )
        _send_cycle_document_email(cycle)
        cycle.refresh_from_db()
        self.assertIsNone(cycle.document_notification_sent_at)

        _send_cycle_document_email(cycle)
        _send_cycle_document_email(cycle)

        cycle.refresh_from_db()
        self.assertIsNotNone(cycle.document_notification_sent_at)
        self.assertEqual(send_mail.call_count, 2)

    def test_pack_checkout_uses_toconline_price_snapshot(self):
        offering = create_offering()
        client = FakePurchaseClient()

        entitlement = create_entitlement(
            customer=self.customer,
            pet=self.pet,
            offering=offering,
            actor=self.customer.user,
            client=client,
        )

        self.assertEqual(entitlement.unit_price_eur_snapshot, Decimal("49.90"))
        self.assertEqual(entitlement.payment_url, "https://shortener.test.easypay.pt/pack")
        self.assertEqual(client.single_payload["amount"], Decimal("49.90"))
        self.assertEqual(client.single_payload["customer"]["phone"], "+351912345678")

    def test_subscription_checkout_returns_card_authorisation_url(self):
        offering = create_offering(mode=OfferingMode.SUBSCRIPTION)
        client = FakePurchaseClient()
        self.customer.billing_phone = "+1 202 555 0123"
        self.customer.save(update_fields=("billing_phone",))

        entitlement = create_entitlement(
            customer=self.customer,
            pet=self.pet,
            offering=offering,
            actor=self.customer.user,
            client=client,
        )

        self.assertEqual(entitlement.provider_subscription_id, "subscription-1")
        self.assertEqual(entitlement.payment_url, "https://shortener.test.easypay.pt/card")
        self.assertEqual(client.subscription_payload["customer"]["phone"], "+12025550123")
        self.assertTrue(client.subscription_payload["next_charge_at"] > timezone.now())

    def test_invalid_tax_number_prevents_new_payments_in_each_offering_mode(self):
        self.customer.tax_number = "123456780"
        self.customer.save(update_fields=("tax_number",))
        for mode in OfferingMode.values:
            with self.subTest(mode=mode):
                client = FakePurchaseClient()
                offering = create_offering(mode=mode, remote_id=f"invalid-tax-{mode}")
                with self.assertRaisesMessage(PaymentGatewayError, "valid Portuguese tax number"):
                    create_entitlement(
                        customer=self.customer,
                        pet=self.pet,
                        offering=offering,
                        actor=self.customer.user,
                        client=client,
                    )
                self.assertFalse(hasattr(client, "single_payload"))
                self.assertFalse(hasattr(client, "subscription_payload"))
                self.assertFalse(offering.entitlements.exists())

    @override_settings(EASYPAY_ENVIRONMENT="sandbox")
    def test_staff_delivery_emails_the_checkout_link_to_the_customer(self):
        offering = create_offering()
        entitlement = create_entitlement(
            customer=self.customer,
            pet=self.pet,
            offering=offering,
            actor=self.customer.user,
            client=FakePurchaseClient(),
            notify_customer=False,
        )

        send_entitlement_payment_link_email(entitlement)

        self.assertEqual(mail.outbox[0].to, ["customer@example.com"])
        self.assertIn(entitlement.payment_url, mail.outbox[0].body)

    @override_settings(EASYPAY_ENVIRONMENT="sandbox")
    def test_expired_pack_link_cannot_be_emailed(self):
        offering = create_offering()
        entitlement = create_entitlement(
            customer=self.customer,
            pet=self.pet,
            offering=offering,
            actor=self.customer.user,
            client=FakePurchaseClient(),
            notify_customer=False,
        )
        entitlement.payment_expires_at = timezone.now() - timedelta(minutes=1)
        entitlement.save(update_fields=("payment_expires_at", "updated_at"))

        with self.assertRaisesMessage(PaymentGatewayError, "no longer available"):
            send_entitlement_payment_link_email(entitlement)

        self.assertEqual(len(mail.outbox), 0)

    @patch("activities.services.billing._send_activation_email")
    @patch("activities.services.billing.issue_activity_document_safely")
    def test_pack_capture_is_idempotent_and_credits_once(self, issue_document, send_email):
        offering = create_offering()
        entitlement = create_entitlement(
            customer=self.customer,
            pet=self.pet,
            offering=offering,
            actor=self.customer.user,
            client=FakePurchaseClient(),
        )
        payload = {
            "id": "payment-1",
            "key": entitlement.merchant_reference,
            "type": "capture",
            "status": "success",
            "date": "2026-09-02 01:00:00",
        }
        client = FakePackNotificationClient(entitlement)

        process_activity_notification(payload, client=client)
        process_activity_notification(payload, client=client)

        entitlement.refresh_from_db()
        self.assertEqual(entitlement.status, EntitlementStatus.ACTIVE)
        self.assertEqual(entitlement.credit_balance, 5)
        self.assertEqual(CreditLedgerEntry.objects.count(), 1)
        self.assertEqual(ActivityPaymentEvent.objects.count(), 1)
        self.assertEqual(issue_document.call_count, 2)
        self.assertEqual(send_email.call_count, 2)

    @patch("activities.services.billing.issue_activity_document_safely")
    @patch("activities.services.billing._send_activation_email")
    def test_paid_pack_redelivery_preserves_closed_state_and_issued_receipt(
        self, send_email, issue_document
    ):
        entitlement = create_entitlement(
            customer=self.customer,
            pet=self.pet,
            offering=create_offering(),
            actor=self.customer.user,
            client=FakePurchaseClient(),
        )
        payload = {
            "id": "payment-1",
            "key": entitlement.merchant_reference,
            "type": "capture",
            "status": "success",
        }
        client = FakePackNotificationClient(entitlement)
        process_activity_notification(payload, client=client)
        entitlement.refresh_from_db()
        original_end = entitlement.current_period_end

        for state in (EntitlementStatus.EXPIRED, EntitlementStatus.CANCELLED):
            with self.subTest(state=state):
                entitlement.status = state
                entitlement.access_blocked_at = timezone.now()
                entitlement.document_status = BookingDocumentStatus.ISSUED
                entitlement.toconline_sale_document_id = "pack-receipt-1"
                entitlement.save()

                process_activity_notification({**payload, "date": str(state)}, client=client)

                entitlement.refresh_from_db()
                self.assertEqual(entitlement.status, state)
                self.assertFalse(entitlement.has_access)
                self.assertEqual(entitlement.current_period_end, original_end)
                self.assertEqual(entitlement.document_status, BookingDocumentStatus.ISSUED)
                self.assertEqual(entitlement.toconline_sale_document_id, "pack-receipt-1")

        self.assertEqual(entitlement.credit_entries.count(), 1)
        self.assertEqual(client.refund_requests, [])
        send_email.assert_called_once()
        issue_document.assert_called_once()

    @patch("activities.services.billing.issue_activity_document_safely")
    def test_first_payment_for_closed_pack_is_recorded_and_refunded_without_credits(
        self, issue_document
    ):
        entitlement = create_entitlement(
            customer=self.customer,
            pet=self.pet,
            offering=create_offering(),
            actor=self.customer.user,
            client=FakePurchaseClient(),
        )
        entitlement.status = EntitlementStatus.EXPIRED
        entitlement.save(update_fields=("status",))
        payload = {
            "id": "payment-1",
            "key": entitlement.merchant_reference,
            "type": "capture",
            "status": "success",
        }
        client = FakePackNotificationClient(entitlement)

        process_activity_notification(payload, client=client)
        process_activity_notification({**payload, "date": "another-delivery"}, client=client)

        entitlement.refresh_from_db()
        self.assertEqual(entitlement.status, EntitlementStatus.EXPIRED)
        self.assertFalse(entitlement.has_access)
        self.assertFalse(entitlement.credit_entries.exists())
        self.assertEqual(entitlement.provider_capture_id, "capture-1")
        self.assertEqual(entitlement.document_status, BookingDocumentStatus.PENDING)
        refund = entitlement.refunds.get()
        self.assertEqual(refund.status, RefundStatus.PENDING)
        self.assertEqual(
            client.refund_requests, [("capture-1", Decimal("49.90"), refund.refund_reference)]
        )
        self.assertEqual(len(mail.outbox), 0)
        self.assertEqual(issue_document.call_count, 2)

    @patch("activities.services.billing.issue_activity_document_safely")
    def test_replayed_late_captures_do_not_resend_definitively_rejected_refunds(self, issue):
        for mode, notification_type, provider_id, provider_class in (
            (OfferingMode.PACK, "capture", "payment-1", FakePackNotificationClient),
            (
                OfferingMode.SUBSCRIPTION,
                "subscription_capture",
                "subscription-1",
                FakeSubscriptionNotificationClient,
            ),
        ):
            with self.subTest(mode=mode):
                entitlement = create_entitlement(
                    customer=self.customer,
                    pet=self.pet,
                    offering=create_offering(mode=mode, remote_id=f"late-rejected-{mode}"),
                    actor=self.customer.user,
                    client=FakePurchaseClient(),
                )
                entitlement.status = EntitlementStatus.CANCELLED
                entitlement.save(update_fields=("status",))
                payload = {
                    "id": provider_id,
                    "key": entitlement.merchant_reference,
                    "type": notification_type,
                    "status": "success",
                    "date": "2026-09-02 01:00:00",
                }
                client = provider_class(entitlement)
                with patch.object(
                    client, "create_refund", side_effect=PaymentGatewayRejected("rejected")
                ) as submit:
                    process_activity_notification(payload, client=client)
                    for _attempt in range(2):
                        process_activity_notification(payload, client=client)
                    submit.assert_called_once()

                refund = (
                    entitlement.subscription_cycles.get()
                    if mode == OfferingMode.SUBSCRIPTION
                    else entitlement.refunds.get()
                )
                self.assertTrue(refund.refund_requires_manual_retry)

    @patch("activities.services.billing.issue_activity_document_safely")
    @patch("activities.services.billing._send_activation_email")
    def test_second_pack_capture_is_audited_without_rewriting_original_payment(
        self, send_email, issue_document
    ):
        entitlement = create_entitlement(
            customer=self.customer,
            pet=self.pet,
            offering=create_offering(),
            actor=self.customer.user,
            client=FakePurchaseClient(),
        )
        payload = {
            "id": "payment-1",
            "key": entitlement.merchant_reference,
            "type": "capture",
            "status": "success",
        }
        client = FakePackNotificationClient(entitlement)
        process_activity_notification(payload, client=client)
        extra_payment = {**payload, "id": "payment-2"}
        client.capture_id = "capture-2"

        process_activity_notification(extra_payment, client=client)
        process_activity_notification({**extra_payment, "date": "new-delivery"}, client=client)

        entitlement.refresh_from_db()
        self.assertEqual(entitlement.provider_payment_id, "payment-1")
        self.assertEqual(entitlement.provider_capture_id, "capture-1")
        self.assertEqual(entitlement.credit_entries.count(), 1)
        self.assertIn("Financial review", entitlement.last_payment_error)
        review = entitlement.payment_events.get(provider_event_id="payment-2")
        self.assertTrue(review.details["requires_financial_review"])
        self.assertEqual(review.details["capture_ids"], ["capture-2"])
        self.assertEqual(client.refund_requests, [])
        send_email.assert_called_once()
        issue_document.assert_called_once()

    @patch("activities.services.billing.issue_activity_document_safely")
    def test_previously_refunded_pack_capture_does_not_activate_a_pending_purchase(
        self, issue_document
    ):
        entitlement = create_entitlement(
            customer=self.customer,
            pet=self.pet,
            offering=create_offering(),
            actor=self.customer.user,
            client=FakePurchaseClient(),
        )
        client = FakePackNotificationClient(entitlement)
        payment = client.get_payment("payment-1")
        payment["captures"][0]["status"] = "refunded"
        with patch.object(client, "get_payment", return_value=payment):
            process_activity_notification(
                {
                    "id": "payment-1",
                    "key": entitlement.merchant_reference,
                    "type": "capture",
                    "status": "success",
                },
                client=client,
            )

        entitlement.refresh_from_db()
        self.assertEqual(entitlement.status, EntitlementStatus.PENDING)
        self.assertFalse(entitlement.credit_entries.exists())
        self.assertTrue(entitlement.payment_events.get().details["provider_refunded"])
        issue_document.assert_not_called()

    def test_failed_pack_capture_is_recorded_without_granting_credits(self):
        offering = create_offering()
        entitlement = create_entitlement(
            customer=self.customer,
            pet=self.pet,
            offering=offering,
            actor=self.customer.user,
            client=FakePurchaseClient(),
        )

        result = process_activity_notification(
            {
                "id": "failed-pack-payment",
                "key": entitlement.merchant_reference,
                "type": "capture",
                "status": "failed",
                "date": "2026-09-02 01:00:00",
            },
            client=FailedPackNotificationClient(entitlement),
        )

        result.refresh_from_db()
        self.assertEqual(result.status, EntitlementStatus.PENDING)
        self.assertEqual(result.credit_balance, 0)
        self.assertIn("safely try again", result.last_payment_error)
        self.assertEqual(ActivityPaymentEvent.objects.filter(provider_status="failed").count(), 1)

    def test_stale_failed_pack_notification_does_not_replace_an_active_state(self):
        offering = create_offering()
        entitlement = offering.entitlements.create(
            customer=self.customer,
            pet=self.pet,
            status=EntitlementStatus.ACTIVE,
            item_name_snapshot=offering.catalog_item.name,
            unit_price_eur_snapshot=offering.price_eur,
            merchant_reference="active-pack-with-stale-failure",
            last_payment_error="",
        )

        process_activity_notification(
            {
                "id": "failed-old-pack-payment",
                "key": entitlement.merchant_reference,
                "type": "capture",
                "status": "failed",
            },
            client=FailedPackNotificationClient(entitlement),
        )

        entitlement.refresh_from_db()
        self.assertEqual(entitlement.status, EntitlementStatus.ACTIVE)
        self.assertEqual(entitlement.last_payment_error, "")

    def test_late_authorisation_does_not_clear_a_suspended_subscription_alert(self):
        offering = create_offering(mode=OfferingMode.SUBSCRIPTION)
        entitlement = create_entitlement(
            customer=self.customer,
            pet=self.pet,
            offering=offering,
            actor=self.customer.user,
            client=FakePurchaseClient(),
        )
        entitlement.status = EntitlementStatus.SUSPENDED
        entitlement.access_blocked_at = timezone.now()
        entitlement.last_payment_error = "Financial review required."
        entitlement.save(
            update_fields=(
                "status",
                "access_blocked_at",
                "last_payment_error",
                "updated_at",
            )
        )

        process_activity_notification(
            {
                "id": "subscription-1",
                "key": entitlement.merchant_reference,
                "type": "subscription_create",
                "status": "success",
            },
            client=FakeSubscriptionNotificationClient(entitlement),
        )

        entitlement.refresh_from_db()
        self.assertEqual(entitlement.status, EntitlementStatus.SUSPENDED)
        self.assertEqual(entitlement.last_payment_error, "Financial review required.")

    def test_pack_chargeback_blocks_access_without_deleting_credits_or_receipt(self):
        offering = create_offering()
        entitlement = offering.entitlements.create(
            customer=self.customer,
            pet=self.pet,
            status=EntitlementStatus.ACTIVE,
            item_name_snapshot=offering.catalog_item.name,
            unit_price_eur_snapshot=offering.price_eur,
            merchant_reference="pack-chargeback",
            provider_payment_id="single-pack-1",
            provider_capture_id="pack-capture-1",
            toconline_sale_document_id="receipt-pack-1",
        )
        CreditLedgerEntry.objects.create(
            entitlement=entitlement,
            delta=5,
            reason="purchase",
            idempotency_key="pack-chargeback-purchase",
        )

        result = process_activity_notification(
            {
                "id": "single-pack-1",
                "key": entitlement.merchant_reference,
                "type": "chargeback",
                "status": "success",
            },
            client=FakeChargebackClient(
                capture_id="pack-capture-1",
                payment_id="single-pack-1",
            ),
        )

        result.refresh_from_db()
        self.assertEqual(result.status, EntitlementStatus.ACTIVE)
        self.assertFalse(result.has_access)
        self.assertEqual(result.credit_balance, 5)
        self.assertEqual(result.toconline_sale_document_id, "receipt-pack-1")
        self.assertEqual(
            result.management_events.get().action,
            SubscriptionManagementAction.PAYMENT_DISPUTED,
        )

    def test_failed_subscription_authorisation_remains_pending_with_safe_retry_message(self):
        offering = create_offering(mode=OfferingMode.SUBSCRIPTION)
        entitlement = create_entitlement(
            customer=self.customer,
            pet=self.pet,
            offering=offering,
            actor=self.customer.user,
            client=FakePurchaseClient(),
        )

        result = process_activity_notification(
            {
                "id": "subscription-1",
                "key": entitlement.merchant_reference,
                "type": "subscription_create",
                "status": "failed",
            },
            client=FakeSubscriptionNotificationClient(entitlement),
        )

        result.refresh_from_db()
        self.assertEqual(result.status, EntitlementStatus.PENDING)
        self.assertEqual(result.payment_method, "")
        self.assertIn("could not be authorised", result.last_payment_error)
        self.assertFalse(SubscriptionCycle.objects.exists())

    def test_failed_cycle_does_not_reuse_an_earlier_successful_capture_id(self):
        offering = create_offering(mode=OfferingMode.SUBSCRIPTION)
        entitlement = create_entitlement(
            customer=self.customer,
            pet=self.pet,
            offering=offering,
            actor=self.customer.user,
            client=FakePurchaseClient(),
        )

        process_activity_notification(
            {
                "id": "subscription-1",
                "key": entitlement.merchant_reference,
                "type": "subscription_capture",
                "status": "failed",
            },
            client=FailedCycleAfterSuccessfulCycleClient(entitlement),
        )

        entitlement.refresh_from_db()
        cycle = SubscriptionCycle.objects.get()
        self.assertEqual(entitlement.status, EntitlementStatus.PAST_DUE)
        self.assertEqual(cycle.provider_cycle_id, "transaction:subscription-transaction-2")
        self.assertEqual(cycle.provider_capture_id, "")

    def test_failed_renewal_preserves_access_until_paid_period_ends(self):
        offering = create_offering(mode=OfferingMode.SUBSCRIPTION)
        entitlement = create_entitlement(
            customer=self.customer,
            pet=self.pet,
            offering=offering,
            actor=self.customer.user,
            client=FakePurchaseClient(),
        )
        entitlement.status = EntitlementStatus.ACTIVE
        entitlement.current_period_end = timezone.now() + timedelta(days=5)
        entitlement.save(update_fields=("status", "current_period_end", "updated_at"))

        process_activity_notification(
            {
                "id": "subscription-1",
                "key": entitlement.merchant_reference,
                "type": "subscription_capture",
                "status": "failed",
            },
            client=FailedCycleAfterSuccessfulCycleClient(entitlement),
        )

        entitlement.refresh_from_db()
        self.assertEqual(entitlement.status, EntitlementStatus.ACTIVE)
        self.assertTrue(entitlement.has_access)
        self.assertIn("could not collect", entitlement.last_payment_error)

    @patch("activities.services.billing._send_activation_email")
    @patch("activities.services.billing.issue_activity_document_safely")
    def test_successful_subscription_cycle_activates_access(self, issue_document, send_email):
        offering = create_offering(mode=OfferingMode.SUBSCRIPTION)
        entitlement = create_entitlement(
            customer=self.customer,
            pet=self.pet,
            offering=offering,
            actor=self.customer.user,
            client=FakePurchaseClient(),
        )
        payload = {
            "id": "subscription-1",
            "key": entitlement.merchant_reference,
            "type": "subscription_capture",
            "status": "success",
            "date": "2026-09-02 01:00:00",
        }

        process_activity_notification(
            payload,
            client=FakeSubscriptionNotificationClient(entitlement),
        )

        entitlement.refresh_from_db()
        self.assertEqual(entitlement.status, EntitlementStatus.ACTIVE)
        self.assertTrue(entitlement.current_period_end > timezone.now())
        self.assertEqual(SubscriptionCycle.objects.count(), 1)
        self.assertEqual(
            SubscriptionCycle.objects.get().provider_cycle_id,
            "capture:subscription-capture-1",
        )
        issue_document.assert_called_once()

    def test_subscription_chargeback_suspends_future_billing_and_blocks_access(self):
        offering = create_offering(mode=OfferingMode.SUBSCRIPTION)
        entitlement = offering.entitlements.create(
            customer=self.customer,
            pet=self.pet,
            status=EntitlementStatus.ACTIVE,
            item_name_snapshot=offering.catalog_item.name,
            unit_price_eur_snapshot=offering.price_eur,
            merchant_reference="subscription-chargeback",
            provider_subscription_id="subscription-1",
            current_period_end=timezone.now() + timedelta(days=20),
        )
        cycle = SubscriptionCycle.objects.create(
            entitlement=entitlement,
            provider_cycle_id="capture:subscription-capture-1",
            provider_capture_id="subscription-capture-1",
            status=SubscriptionCycleStatus.PAID,
            amount_eur=Decimal("49.90"),
            toconline_sale_document_id="receipt-cycle-1",
        )
        client = FakeChargebackClient(capture_id="subscription-capture-1")
        payload = {
            "id": "subscription-capture-1",
            "key": entitlement.merchant_reference,
            "type": "chargeback",
            "status": "success",
        }

        process_activity_notification(payload, client=client)
        process_activity_notification(payload, client=client)

        entitlement.refresh_from_db()
        cycle.refresh_from_db()
        self.assertEqual(entitlement.status, EntitlementStatus.SUSPENDED)
        self.assertFalse(entitlement.has_access)
        self.assertEqual(cycle.status, SubscriptionCycleStatus.DISPUTED)
        self.assertEqual(cycle.toconline_sale_document_id, "receipt-cycle-1")
        self.assertEqual(client.stopped, ["subscription-1"])
        self.assertEqual(ActivityPaymentEvent.objects.filter(event_type="chargeback").count(), 1)

    def test_chargeback_on_closed_contract_does_not_reopen_or_affect_replacement(self):
        offering = create_offering(mode=OfferingMode.SUBSCRIPTION)
        terms = {
            "customer": self.customer,
            "pet": self.pet,
            "item_name_snapshot": offering.catalog_item.name,
            "unit_price_eur_snapshot": offering.price_eur,
        }
        old = offering.entitlements.create(
            **terms,
            status=EntitlementStatus.CANCELLED,
            merchant_reference="closed-chargeback",
            provider_subscription_id="closed-subscription",
            cancelled_at=timezone.now(),
        )
        replacement = offering.entitlements.create(
            **terms,
            status=EntitlementStatus.ACTIVE,
            merchant_reference="new-agreement",
            provider_subscription_id="replacement-subscription",
        )
        cycle = old.subscription_cycles.create(
            provider_cycle_id="closed-capture",
            provider_capture_id="closed-capture",
            status=SubscriptionCycleStatus.PAID,
            amount_eur=Decimal("49.90"),
            toconline_sale_document_id="old-receipt",
        )
        client = FakeChargebackClient(capture_id="closed-capture")
        payload = {
            "id": "closed-capture",
            "key": old.merchant_reference,
            "type": "chargeback",
            "status": "success",
        }
        process_activity_notification(payload, client=client)
        process_activity_notification({**payload, "date": "changed-delivery-time"}, client=client)

        old.refresh_from_db()
        replacement.refresh_from_db()
        cycle.refresh_from_db()
        self.assertEqual(old.status, EntitlementStatus.CANCELLED)
        self.assertIsNotNone(old.access_blocked_at)
        self.assertEqual(cycle.status, SubscriptionCycleStatus.DISPUTED)
        self.assertEqual(cycle.toconline_sale_document_id, "old-receipt")
        self.assertEqual(old.payment_events.filter(event_type="chargeback").count(), 1)
        self.assertEqual(old.management_events.count(), 1)
        self.assertEqual(replacement.status, EntitlementStatus.ACTIVE)
        self.assertIsNone(replacement.access_blocked_at)
        self.assertEqual(client.stopped, [])

    @patch("activities.services.billing.issue_activity_document_safely")
    def test_pack_payment_checks_capture_detail_for_external_partial_refund(self, issue_document):
        entitlement = create_entitlement(
            customer=self.customer,
            pet=self.pet,
            offering=create_offering(),
            actor=self.customer.user,
            client=FakePurchaseClient(),
        )
        client = FakePackNotificationClient(entitlement)
        capture = client.get_capture(client.capture_id)
        capture["refunds"] = [{"id": "existing-partial", "value": "5.00", "status": "success"}]
        self.assertNotIn("refunds", client.get_payment("payment-1")["captures"][0])
        payload = {
            "id": "payment-1",
            "key": entitlement.merchant_reference,
            "type": "capture",
            "status": "success",
        }
        with patch.object(client, "get_capture", return_value=capture):
            process_activity_notification(payload, client=client)
            process_activity_notification({**payload, "date": "later-delivery"}, client=client)

        entitlement.refresh_from_db()
        self.assertFalse(entitlement.has_access)
        self.assertFalse(entitlement.credit_entries.exists())
        self.assertEqual(client.refund_requests, [])
        evidence = entitlement.payment_events.get().details
        self.assertTrue(evidence["external_refund_review"])
        self.assertEqual(evidence["refund_state"], "partial")
        self.assertEqual(evidence["refunded_amount_eur"], "5.00")
        issue_document.assert_not_called()

    @patch("activities.services.billing._send_activation_email")
    @patch("activities.services.billing.issue_activity_document_safely")
    def test_subscription_redelivery_with_different_timestamp_does_not_create_a_new_cycle(
        self,
        issue_document,
        send_email,
    ):
        offering = create_offering(mode=OfferingMode.SUBSCRIPTION)
        entitlement = create_entitlement(
            customer=self.customer,
            pet=self.pet,
            offering=offering,
            actor=self.customer.user,
            client=FakePurchaseClient(),
        )
        payload = {
            "id": "subscription-1",
            "key": entitlement.merchant_reference,
            "type": "subscription_capture",
            "status": "success",
            "date": "2026-09-02 01:00:00",
        }
        client = FakeSubscriptionNotificationClient(entitlement)

        process_activity_notification(payload, client=client)
        process_activity_notification(
            {**payload, "date": "2026-09-02 01:00:05"},
            client=client,
        )

        self.assertEqual(SubscriptionCycle.objects.count(), 1)
        self.assertEqual(ActivityPaymentEvent.objects.count(), 2)
        self.assertEqual(issue_document.call_count, 2)
        self.assertEqual(send_email.call_count, 2)

    @patch("activities.services.billing._send_unexpected_subscription_payment_email")
    @patch("activities.services.billing.issue_activity_document_safely")
    def test_capture_after_subscription_closure_is_refunded_without_restoring_access(
        self,
        issue_document,
        send_notice,
    ):
        offering = create_offering(mode=OfferingMode.SUBSCRIPTION)
        entitlement = create_entitlement(
            customer=self.customer,
            pet=self.pet,
            offering=offering,
            actor=self.customer.user,
            client=FakePurchaseClient(),
        )
        entitlement.status = EntitlementStatus.CANCELLED
        entitlement.save(update_fields=("status", "updated_at"))
        payload = {
            "id": "subscription-1",
            "key": entitlement.merchant_reference,
            "type": "subscription_capture",
            "status": "success",
            "date": "2026-09-02 01:00:00",
        }
        client = FakeSubscriptionNotificationClient(entitlement)

        process_activity_notification(payload, client=client)

        entitlement.refresh_from_db()
        cycle = SubscriptionCycle.objects.get()
        self.assertEqual(entitlement.status, EntitlementStatus.CANCELLED)
        self.assertEqual(cycle.refund_status, "pending")
        self.assertEqual(client.refund_requests[0][0], "subscription-capture-1")
        issue_document.assert_called_once()
        send_notice.assert_called_once()

    @patch("activities.services.billing.issue_activity_document_safely", side_effect=RuntimeError)
    def test_subscription_capture_and_notifications_survive_a_fiscal_worker_failure(
        self, issue_document
    ):
        entitlement = create_entitlement(
            customer=self.customer,
            pet=self.pet,
            offering=create_offering(mode=OfferingMode.SUBSCRIPTION),
            actor=self.customer.user,
            client=FakePurchaseClient(),
        )
        payload = {
            "id": "subscription-1",
            "key": entitlement.merchant_reference,
            "type": "subscription_capture",
            "status": "success",
        }

        with self.assertRaises(RuntimeError):
            process_activity_notification(
                payload, client=FakeSubscriptionNotificationClient(entitlement)
            )

        entitlement.refresh_from_db()
        cycle = entitlement.subscription_cycles.get()
        self.assertEqual(entitlement.status, EntitlementStatus.ACTIVE)
        self.assertTrue(
            NotificationDelivery.objects.filter(
                name="activity-activation", record_id=str(entitlement.pk), sent_at__isnull=True
            ).exists()
        )
        self.assertTrue(
            NotificationDelivery.objects.filter(
                name="activity-cycle-receipt", record_id=str(cycle.pk), sent_at__isnull=True
            ).exists()
        )
        issue_document.assert_called_once()

    @patch("activities.services.billing.issue_activity_document_safely")
    def test_unexpected_renewal_preserves_the_original_scheduled_cancellation(self, issue_document):
        entitlement = create_entitlement(
            customer=self.customer,
            pet=self.pet,
            offering=create_offering(mode=OfferingMode.SUBSCRIPTION),
            actor=self.customer.user,
            client=FakePurchaseClient(),
        )
        now = timezone.now()
        paid_start, paid_end = now - timedelta(days=28), now + timedelta(days=2)
        entitlement.status = EntitlementStatus.CANCEL_AT_PERIOD_END
        entitlement.current_period_start = paid_start
        entitlement.current_period_end = paid_end
        entitlement.paid_at = paid_start
        entitlement.save()
        payload = {
            "id": "subscription-1",
            "key": entitlement.merchant_reference,
            "type": "subscription_capture",
            "status": "success",
        }
        client = FakeSubscriptionNotificationClient(entitlement)

        process_activity_notification(payload, client=client)
        process_activity_notification({**payload, "date": "another-delivery"}, client=client)

        entitlement.refresh_from_db()
        self.assertEqual(entitlement.status, EntitlementStatus.CANCEL_AT_PERIOD_END)
        self.assertEqual(entitlement.current_period_start, paid_start)
        self.assertEqual(entitlement.current_period_end, paid_end)
        self.assertTrue(entitlement.has_access)
        cycle = entitlement.subscription_cycles.get()
        self.assertEqual(cycle.refund_status, RefundStatus.PENDING)
        self.assertEqual(
            client.refund_requests,
            [("subscription-capture-1", Decimal("49.90"), cycle.refund_reference)],
        )
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(issue_document.call_count, 2)

    @patch("activities.services.billing.issue_activity_document_safely", return_value=False)
    def test_paid_cycle_recorded_after_cancellation_extends_access_or_is_refunded(
        self, issue_document
    ):
        now = timezone.now()
        for status in (EntitlementStatus.CANCELLED, EntitlementStatus.CANCEL_AT_PERIOD_END):
            with self.subTest(status=status):
                offering = create_offering(
                    mode=OfferingMode.SUBSCRIPTION, remote_id=f"late-{status}"
                )
                entitlement = create_entitlement(
                    customer=self.customer,
                    pet=self.pet,
                    offering=offering,
                    actor=self.customer.user,
                    client=FakePurchaseClient(),
                )
                entitlement.status = status
                entitlement.current_period_start = now - timedelta(days=31)
                entitlement.current_period_end = now + timedelta(
                    days=1 if status == EntitlementStatus.CANCEL_AT_PERIOD_END else -2
                )
                entitlement.cancelled_at = now - timedelta(days=1)
                entitlement.paid_at = entitlement.current_period_start
                entitlement.save()
                entitlement.management_events.create(
                    action=SubscriptionManagementAction.CANCELLATION_SCHEDULED,
                    from_status=EntitlementStatus.ACTIVE,
                    to_status=status,
                    reason="End renewals and honour the paid period",
                )
                client = FlatSubscriptionNotificationClient(entitlement)
                client.last_capture_at = entitlement.cancelled_at - timedelta(hours=1)
                capture_id = f"verified-capture-{status}"
                agreement = client.get_subscription(entitlement.provider_subscription_id)
                agreement["transactions"][0]["id"] = capture_id
                with patch.object(client, "get_subscription", return_value=agreement):
                    process_activity_notification(
                        {
                            "id": capture_id,
                            "key": entitlement.merchant_reference,
                            "type": "subscription_capture",
                            "status": "success",
                        },
                        client=client,
                    )

                entitlement.refresh_from_db()
                self.assertEqual(entitlement.status, status)
                cycle = entitlement.subscription_cycles.get()
                if status == EntitlementStatus.CANCEL_AT_PERIOD_END:
                    self.assertEqual(entitlement.current_period_end, cycle.period_end)
                    self.assertTrue(entitlement.has_access)
                    self.assertEqual(client.refund_requests, [])
                else:
                    self.assertFalse(entitlement.has_access)
                    self.assertEqual(cycle.refund_status, RefundStatus.PENDING)
                    self.assertEqual(len(client.refund_requests), 1)

    @patch("activities.services.billing.issue_activity_document_safely", return_value=None)
    def test_failed_automatic_refund_email_promises_a_retry_instead_of_success(
        self,
        issue_document,
    ):
        offering = create_offering(mode=OfferingMode.SUBSCRIPTION)
        entitlement = create_entitlement(
            customer=self.customer,
            pet=self.pet,
            offering=offering,
            actor=self.customer.user,
            client=FakePurchaseClient(),
        )
        entitlement.status = EntitlementStatus.CANCELLED
        entitlement.save(update_fields=("status", "updated_at"))

        process_activity_notification(
            {
                "id": "subscription-1",
                "key": entitlement.merchant_reference,
                "type": "subscription_capture",
                "status": "success",
                "date": "2026-09-02 01:00:00",
            },
            client=FailingRefundClient(entitlement),
        )

        cycle = SubscriptionCycle.objects.get()
        self.assertEqual(cycle.refund_status, RefundStatus.FAILED)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("our team will retry the refund", mail.outbox[0].body)

    def test_unpaid_past_due_subscription_does_not_grant_access(self):
        offering = create_offering(mode=OfferingMode.SUBSCRIPTION)
        entitlement = offering.entitlements.create(
            customer=self.customer,
            pet=self.pet,
            status=EntitlementStatus.PAST_DUE,
            item_name_snapshot=offering.catalog_item.name,
            unit_price_eur_snapshot=offering.price_eur,
            merchant_reference="activity-unpaid-subscription",
        )

        self.assertFalse(entitlement.has_access)

    def test_success_notification_requires_a_confirmed_provider_capture(self):
        offering = create_offering(mode=OfferingMode.SUBSCRIPTION)
        entitlement = create_entitlement(
            customer=self.customer,
            pet=self.pet,
            offering=offering,
            actor=self.customer.user,
            client=FakePurchaseClient(),
        )

        with self.assertRaisesMessage(PaymentGatewayError, "no successful subscription capture"):
            process_activity_notification(
                {
                    "id": "subscription-1",
                    "key": entitlement.merchant_reference,
                    "type": "subscription_capture",
                    "status": "success",
                },
                client=UnconfirmedSubscriptionCaptureClient(entitlement),
            )

        entitlement.refresh_from_db()
        self.assertEqual(entitlement.status, EntitlementStatus.PENDING)
        self.assertFalse(SubscriptionCycle.objects.exists())

    def test_old_successful_capture_cannot_validate_a_later_unconfirmed_attempt(self):
        entitlement = create_entitlement(
            customer=self.customer,
            pet=self.pet,
            offering=create_offering(mode=OfferingMode.SUBSCRIPTION),
            actor=self.customer.user,
            client=FakePurchaseClient(),
        )
        with self.assertRaisesMessage(PaymentGatewayError, "no successful subscription capture"):
            process_activity_notification(
                {
                    "id": "subscription-1",
                    "key": entitlement.merchant_reference,
                    "type": "subscription_capture",
                    "status": "success",
                },
                client=FailedCycleAfterSuccessfulCycleClient(entitlement),
            )

        entitlement.refresh_from_db()
        self.assertEqual(entitlement.status, EntitlementStatus.PENDING)
        self.assertFalse(entitlement.subscription_cycles.exists())

    @patch("activities.services.billing.issue_activity_document_safely")
    @patch("activities.services.billing._send_activation_email")
    def test_flat_subscription_capture_uses_same_identity_on_replay(
        self, send_email, issue_document
    ):
        entitlement = create_entitlement(
            customer=self.customer,
            pet=self.pet,
            offering=create_offering(mode=OfferingMode.SUBSCRIPTION),
            actor=self.customer.user,
            client=FakePurchaseClient(),
        )
        client = FakeSubscriptionNotificationClient(entitlement)
        subscription = client.get_subscription("subscription-1")["message"]
        subscription["message"] = ["Informational response"]
        subscription["transactions"] = [{"id": "flat-capture", "status": "success"}]
        payload = {
            "id": "subscription-1",
            "key": entitlement.merchant_reference,
            "type": "subscription_capture",
            "status": "success",
        }
        with patch.object(client, "get_subscription", return_value=subscription):
            process_activity_notification(payload, client=client)
            process_activity_notification({**payload, "date": "another-delivery"}, client=client)
        # A retry of the original event still points to its cycle when provider history advances.
        subscription["transactions"].append({"id": "failed-renewal", "status": "failed"})
        with patch.object(client, "get_subscription", return_value=subscription):
            process_activity_notification(payload, client=client)

        cycle = entitlement.subscription_cycles.get()
        self.assertEqual(cycle.provider_cycle_id, "capture:flat-capture")
        self.assertEqual(cycle.provider_capture_id, "flat-capture")
        self.assertEqual(issue_document.call_count, 3)
        self.assertEqual(send_email.call_count, 3)

    @patch("activities.services.billing.issue_activity_document_safely")
    @patch("activities.services.billing._send_activation_email")
    def test_real_subscription_transactions_are_verified_by_capture_and_ordered_by_date(
        self, send_email, issue_document
    ):
        entitlement = create_entitlement(
            customer=self.customer,
            pet=self.pet,
            offering=create_offering(mode=OfferingMode.SUBSCRIPTION),
            actor=self.customer.user,
            client=FakePurchaseClient(),
        )
        client = FlatSubscriptionNotificationClient(entitlement)
        payload = {
            "id": "subscription-1",
            "key": entitlement.merchant_reference,
            "type": "subscription_capture",
            "status": "success",
        }
        new_event = {**payload, "date": client.last_capture_at.isoformat()}
        old_event = {**payload, "date": client.first_capture_at.isoformat()}

        process_activity_notification(new_event, client=client)
        process_activity_notification(old_event, client=client)
        process_activity_notification(new_event, client=client)

        entitlement.refresh_from_db()
        self.assertEqual(entitlement.current_period_start, client.last_capture_at)
        self.assertEqual(
            entitlement.current_period_end, add_billing_period(client.last_capture_at, "1M")
        )
        self.assertEqual(client.capture_requests, ["real-capture-new", "real-capture-old"])
        self.assertEqual(entitlement.subscription_cycles.count(), 2)
        newest_cycle = entitlement.subscription_cycles.get(provider_capture_id="real-capture-new")
        event = entitlement.payment_events.get(details__cycle_id=newest_cycle.pk)
        self.assertEqual(event.details["payment_id"], "separate-payment-real-capture-new")
        self.assertEqual(issue_document.call_count, 3)

    def subscription_callback(self, **payload):
        entitlement = create_entitlement(
            customer=self.customer,
            pet=self.pet,
            offering=create_offering(mode=OfferingMode.SUBSCRIPTION),
            actor=self.customer.user,
            client=FakePurchaseClient(),
        )
        client = FlatSubscriptionNotificationClient(entitlement)
        client.first_capture_at = datetime(2027, 6, 9, 13, 24, 1, tzinfo=UTC)
        client.last_capture_at = client.first_capture_at.replace(month=7)
        return (
            entitlement,
            client,
            {
                "id": entitlement.provider_subscription_id,
                "key": entitlement.merchant_reference,
                "type": "subscription_capture",
                "status": "success",
                **payload,
            },
        )

    @patch("activities.services.billing.issue_activity_document_safely", return_value=False)
    def test_summer_subscription_callbacks_match_utc_lisbon_and_explicit_offset(self, _issue):
        entitlement, client, payload = self.subscription_callback()
        with patch(
            "django.utils.timezone.now", return_value=client.last_capture_at + timedelta(seconds=3)
        ):
            process_activity_notification({**payload, "date": "2027-07-09 13:24:01"}, client=client)
            entitlement.refresh_from_db()
            self.assertTrue(entitlement.has_access)
            self.assertEqual(entitlement.current_period_start, client.last_capture_at)
            for date in (
                "2027-06-09 14:24:01",
                "2027-07-09 14:24:01",
                "2027-07-09T14:24:01+01:00",
                "2027-07-09 13:24:01",
            ):
                process_activity_notification({**payload, "date": date}, client=client)
            entitlement.refresh_from_db()
            self.assertTrue(entitlement.has_access)

        self.assertEqual(
            client.capture_requests,
            ["real-capture-new", "real-capture-old", "real-capture-new", "real-capture-new"],
        )
        self.assertEqual(entitlement.subscription_cycles.count(), 2)
        self.assertEqual(entitlement.current_period_start, client.last_capture_at)
        self.assertEqual(
            entitlement.current_period_end, datetime(2027, 8, 9, 13, 24, 1, tzinfo=UTC)
        )
        with patch("django.utils.timezone.now", return_value=entitlement.current_period_end):
            self.assertFalse(entitlement.has_access)
        self.assertEqual(len(mail.outbox), 1)

    def test_summer_callback_without_matching_time_cannot_reuse_an_old_or_later_payment(self):
        entitlement, client, payload = self.subscription_callback(date="2027-07-09 13:23:50")
        with self.assertRaises(PaymentGatewayError):
            process_activity_notification(payload, client=client)
        self.assertEqual(client.capture_requests, [])
        self.assertFalse(entitlement.subscription_cycles.exists())

    @patch("activities.services.billing.issue_activity_document_safely", return_value=False)
    def test_ambiguous_wall_time_requires_a_verified_capture_id(self, _issue):
        entitlement, client, payload = self.subscription_callback()
        for first_at, date in (
            (datetime(2027, 7, 9, 13, 24, 1, tzinfo=UTC), "2027-07-09 14:24:01"),
            (datetime(2027, 7, 9, 13, 24, 1, tzinfo=UTC), "2027-07-09 14:24:06"),
            (datetime(2027, 10, 31, 0, 30, tzinfo=UTC), "2027-10-31 01:30:00"),
        ):
            with self.subTest(date=date):
                client.first_capture_at = first_at
                client.last_capture_at = first_at + timedelta(hours=1)
                with self.assertRaisesMessage(PaymentGatewayError, "does not identify a unique"):
                    process_activity_notification({**payload, "date": date}, client=client)
        self.assertEqual(client.capture_requests, [])
        self.assertFalse(entitlement.subscription_cycles.exists())
        process_activity_notification(
            {**payload, "id": "real-capture-new", "date": "2027-10-31 01:30:00"},
            client=client,
        )
        self.assertEqual(client.capture_requests, ["real-capture-new"])
        self.assertEqual(entitlement.subscription_cycles.get().period_start, client.last_capture_at)

    @patch("activities.services.billing.issue_activity_document_safely", return_value=False)
    def test_completed_subscription_capture_requires_authoritative_outcome(self, _issue):
        entitlement, client, payload = self.subscription_callback(
            status="completed", date="2027-07-09 13:24:01"
        )
        client.cycles = [
            {
                "id": "schedule",
                "status": "success",
                "capture_at": "2027-07-09T13:24:00Z",
                "value": "49.90",
            },
        ]
        client.capture_overrides = {"status": "waiting"}
        with self.assertRaises(PaymentGatewayUnavailable):
            process_activity_notification(payload, client=client)
        self.assertFalse(entitlement.subscription_cycles.exists())
        self.assertFalse(entitlement.payment_events.exists())
        client.capture_overrides = {"transaction_key": "unrelated"}
        with self.assertRaises(PaymentGatewayError):
            process_activity_notification(payload, client=client)
        self.assertFalse(entitlement.subscription_cycles.exists())

        client.capture_overrides = {}
        process_activity_notification(payload, client=client)
        process_activity_notification(payload, client=client)
        entitlement.refresh_from_db()
        self.assertEqual(entitlement.status, EntitlementStatus.ACTIVE)
        self.assertEqual(
            entitlement.subscription_cycles.get().provider_capture_id, "real-capture-new"
        )

    def test_completed_subscription_capture_with_a_verified_failure_uses_the_failed_cycle(self):
        entitlement, client, payload = self.subscription_callback(
            status="completed", date="2027-08-09 14:24:01"
        )
        client.cycles = [
            {
                "id": "failed-in-august",
                "status": "failed",
                "capture_at": "2027-08-09T13:24:01Z",
                "value": "49.90",
            },
        ]
        process_activity_notification(payload, client=client)
        process_activity_notification({**payload, "status": "failed"}, client=client)
        entitlement.refresh_from_db()
        self.assertEqual(entitlement.status, EntitlementStatus.PAST_DUE)
        self.assertEqual(
            entitlement.subscription_cycles.get().provider_cycle_id, "transaction:failed-in-august"
        )
        self.assertFalse(entitlement.has_access)
        self.assertEqual(client.capture_requests, [])

    @patch("activities.services.billing.issue_activity_document_safely", return_value=False)
    def test_completed_capture_after_expiry_does_not_restore_access(self, _issue):
        entitlement, client, payload = self.subscription_callback(
            status="completed", date="2027-07-09 13:24:01"
        )
        entitlement.status = EntitlementStatus.EXPIRED
        entitlement.current_period_start = client.first_capture_at
        entitlement.current_period_end = client.last_capture_at - timedelta(days=1)
        entitlement.save(update_fields=("status", "current_period_start", "current_period_end"))
        with patch("django.utils.timezone.now", return_value=client.last_capture_at):
            process_activity_notification(payload, client=client)
            process_activity_notification(payload, client=client)
            entitlement.refresh_from_db()
            self.assertEqual(entitlement.status, EntitlementStatus.EXPIRED)
            self.assertFalse(entitlement.has_access)
        cycle = entitlement.subscription_cycles.get()
        self.assertEqual(cycle.refund_status, RefundStatus.PENDING)
        self.assertEqual(
            client.refund_requests,
            [("real-capture-new", Decimal("49.90"), cycle.refund_reference)],
        )

    def test_completed_subscription_authorisation_does_not_grant_access(self):
        entitlement, client, payload = self.subscription_callback(
            type="subscription_create", status="completed", date="2027-07-09 13:24:01"
        )
        response = client.get_subscription(entitlement.provider_subscription_id)
        with patch.object(client, "get_subscription", return_value=response):
            response["status"] = "active"
            response["method"]["status"] = "inactive"
            with self.assertRaises(PaymentGatewayUnavailable):
                process_activity_notification(payload, client=client)
            self.assertFalse(entitlement.payment_events.exists())
            response["method"]["status"] = "active"
            process_activity_notification(payload, client=client)
            process_activity_notification(payload, client=client)
        entitlement.refresh_from_db()
        self.assertEqual(entitlement.status, EntitlementStatus.PENDING)
        self.assertEqual(entitlement.payment_method, "CC")
        self.assertEqual(entitlement.last_payment_error, "")
        self.assertFalse(entitlement.has_access)
        self.assertFalse(entitlement.subscription_cycles.exists())
        self.assertEqual(entitlement.payment_events.count(), 1)

    def test_real_subscription_capture_must_confirm_id_type_reference_status_and_value(self):
        entitlement = create_entitlement(
            customer=self.customer,
            pet=self.pet,
            offering=create_offering(mode=OfferingMode.SUBSCRIPTION),
            actor=self.customer.user,
            client=FakePurchaseClient(),
        )
        client = FlatSubscriptionNotificationClient(entitlement)
        payload = {
            "id": "subscription-1",
            "key": entitlement.merchant_reference,
            "type": "subscription_capture",
            "status": "success",
            "date": client.last_capture_at.isoformat(),
        }
        for field, value in (
            ("id", "other-capture"),
            ("payment_type", "single"),
            ("transaction_key", "different-reference"),
            ("status", "waiting"),
            ("value", "49.99"),
        ):
            with self.subTest(field=field):
                client.capture_overrides = {field: value}
                with self.assertRaises(PaymentGatewayError):
                    process_activity_notification(payload, client=client)
        self.assertFalse(entitlement.subscription_cycles.exists())

    def test_real_failed_subscription_cycle_does_not_inherit_historical_paid_capture(self):
        entitlement = create_entitlement(
            customer=self.customer,
            pet=self.pet,
            offering=create_offering(mode=OfferingMode.SUBSCRIPTION),
            actor=self.customer.user,
            client=FakePurchaseClient(),
        )
        client = FlatSubscriptionNotificationClient(entitlement)
        failed_at = timezone.now() - timedelta(minutes=10)
        client.cycles = [
            {
                "id": "failed-cycle",
                "status": "failed",
                "value": 49.90,
                "capture_at": failed_at.isoformat(),
            },
            {
                "id": "future-cycle",
                "status": "pending",
                "value": 49.90,
                "capture_at": (failed_at + timedelta(days=30)).isoformat(),
            },
        ]
        payload = {
            "id": "subscription-1",
            "key": entitlement.merchant_reference,
            "type": "subscription_capture",
            "status": "failed",
            "date": failed_at.isoformat(),
        }

        process_activity_notification(payload, client=client)
        process_activity_notification(
            {**payload, "date": (failed_at + timedelta(seconds=5)).isoformat()}, client=client
        )

        entitlement.refresh_from_db()
        failed_cycle = entitlement.subscription_cycles.get()
        self.assertEqual(failed_cycle.provider_cycle_id, "transaction:failed-cycle")
        self.assertEqual(failed_cycle.provider_capture_id, "")
        self.assertEqual(entitlement.status, EntitlementStatus.PAST_DUE)
        self.assertEqual(client.capture_requests, [])

    def test_verified_subscription_capture_amount_and_currency_match_the_snapshot(self):
        entitlement = create_entitlement(
            customer=self.customer,
            pet=self.pet,
            offering=create_offering(mode=OfferingMode.SUBSCRIPTION),
            actor=self.customer.user,
            client=FakePurchaseClient(),
        )
        client = FakeSubscriptionNotificationClient(entitlement)
        subscription = client.get_subscription("subscription-1")
        capture = subscription["message"]["transactions"][0]["capture"]
        payload = {
            "id": "subscription-1",
            "key": entitlement.merchant_reference,
            "type": "subscription_capture",
            "status": "success",
        }
        for field, value in (("value", "49.901"), ("currency", "USD")):
            with self.subTest(field=field):
                capture[field] = value
                with (
                    patch.object(client, "get_subscription", return_value=subscription),
                    self.assertRaisesMessage(
                        PaymentGatewayError, f"capture {field if field == 'currency' else 'amount'}"
                    ),
                ):
                    process_activity_notification(payload, client=client)
                capture.pop(field)
        self.assertFalse(entitlement.subscription_cycles.exists())

    def test_subscription_currency_is_verified_against_the_purchase_snapshot(self):
        offering = create_offering(mode=OfferingMode.SUBSCRIPTION)
        entitlement = create_entitlement(
            customer=self.customer,
            pet=self.pet,
            offering=offering,
            actor=self.customer.user,
            client=FakePurchaseClient(),
        )

        with self.assertRaisesMessage(PaymentGatewayError, "currency does not match"):
            process_activity_notification(
                {
                    "id": "subscription-1",
                    "key": entitlement.merchant_reference,
                    "type": "subscription_capture",
                    "status": "success",
                },
                client=WrongSubscriptionCurrencyClient(entitlement),
            )

        self.assertFalse(SubscriptionCycle.objects.exists())

    def test_calendar_month_period_does_not_drift(self):
        value = timezone.now().replace(year=2028, month=1, day=31)
        result = add_billing_period(value, "1M")
        self.assertEqual((result.year, result.month, result.day), (2028, 2, 29))
