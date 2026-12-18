import base64
import json
from datetime import date, timedelta
from decimal import Decimal
from io import StringIO
from unittest.mock import patch

import requests
from django.core import mail
from django.core.management import call_command
from django.db import IntegrityError, transaction
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import get_language, override

from accounts.models import NotificationDelivery
from hotel.models import (
    BookingDocumentStatus,
    BookingEventType,
    BookingPaymentCompletion,
    BookingStatus,
    PaymentAttempt,
    PaymentEvent,
    PaymentStatus,
)
from hotel.services.payments import (
    EasypayClient,
    PaymentGatewayError,
    PaymentGatewayUnavailable,
    PaymentLinkResult,
    create_payment_attempt,
    process_booking_payment_completion,
    process_payment_notification,
    reconcile_pending_refund,
    refresh_payment_attempt,
    request_refund,
    send_booking_payment_link_email,
)
from hotel.services.pricing import set_booking_final_price
from hotel.tests.factories import (
    add_booking_extra,
    create_account,
    create_booking,
    create_catalog_item,
    refund_capture_response,
)
from olhocao.notifications import deliver_notification


class FakeLinkClient:
    def __init__(self, *, fail=False, url="https://shortener.test.easypay.pt/link-1"):
        self.fail = fail
        self.url = url
        self.created = []

    def create_payment_link(
        self,
        payment_attempt,
        *,
        customer,
        expires_at,
        notify_customer=True,
    ):
        if self.fail:
            raise PaymentGatewayError("provider unavailable")
        self.created.append((payment_attempt, customer, expires_at, notify_customer))
        return PaymentLinkResult(
            provider_link_id="link-1",
            url=self.url,
            qr_code_url="https://shortener.test.easypay.pt/link-1/qr",
            expires_at=expires_at,
        )


def verified_payment(payment_attempt):
    return {
        "id": "single-1",
        "key": payment_attempt.merchant_reference,
        "value": float(payment_attempt.amount_eur),
        "currency": "EUR",
        "payment_status": "paid",
        "method": {"type": "MBW"},
        "captures": [{"id": "capture-1", "status": "success"}],
        "transactions": [{"id": "transaction-1"}],
    }


class FakeNotificationClient:
    def __init__(self, payment_attempt, *, payment=None, link_status="ACTIVE"):
        self.payment_attempt = payment_attempt
        self.payment = payment or verified_payment(payment_attempt)
        self.link_status = link_status
        self.link = None
        self.matches = None
        self.refund = None
        self.refund_requests = []
        self.chargebacks = []
        self.cancelled_link_ids = []

    def get_payment(self, payment_id):
        return self.payment

    def list_payments_by_key(self, merchant_reference):
        return self.matches if self.matches is not None else [self.payment]

    def get_payment_link(self, link_id):
        return self.link or {"status": self.link_status}

    def get_refund(self, refund_id):
        return self.refund

    def get_capture(self, capture_id):
        return refund_capture_response(
            self.payment_attempt, capture_id=capture_id, payment_id=self.payment.get("id")
        )

    def create_refund(self, capture_id, *, amount, reference):
        self.refund_requests.append((capture_id, amount, reference))
        return {"id": "automatic-refund-1"}

    def list_chargebacks(self, capture_id):
        return self.chargebacks

    def cancel_payment_link(self, link_id):
        self.cancelled_link_ids.append(link_id)


@override_settings(EASYPAY_ENVIRONMENT="sandbox")
class PaymentAttemptCreationTests(TestCase):
    def setUp(self):
        self.account = create_account()
        self.booking, _ = create_booking(self.account, duration=2)

    def test_dog_booked_elsewhere_does_not_get_a_new_payment_link(self):
        create_booking(
            self.account,
            status=BookingStatus.PAID,
            stay_item=create_catalog_item(remote_id="alternative-offer-for-dog"),
            pet=self.booking.stays.get().pet,
        )
        client = FakeLinkClient()

        with self.assertRaisesMessage(PaymentGatewayError, "already has a booking"):
            create_payment_attempt(self.booking, client=client)

        self.assertEqual(client.created, [])
        self.assertFalse(self.booking.payment_attempts.exists())

    def test_unrepresentable_historical_discount_does_not_create_payment_link(self):
        item = create_catalog_item(remote_id="single-unit-invalid-fiscal-price", price="12600.00")
        booking, stay = create_booking(self.account, duration=1, stay_item=item)
        booking.discount_amount_eur_snapshot = Decimal("100.00")
        booking.save(update_fields=("discount_amount_eur_snapshot",))
        stay.discount_amount_eur_snapshot = Decimal("100.00")
        stay.save(update_fields=("discount_amount_eur_snapshot",))
        client = FakeLinkClient()

        with self.assertRaisesMessage(PaymentGatewayError, "settlement precision"):
            create_payment_attempt(booking, client=client)

        self.assertEqual(client.created, [])
        self.assertFalse(booking.payment_attempts.exists())

    def test_creates_hosted_link_for_immutable_booking_total(self):
        client = FakeLinkClient()

        payment = create_payment_attempt(self.booking, client=client)

        self.assertEqual(payment.amount_eur, Decimal("40.00"))
        self.assertEqual(payment.provider_link_id, "link-1")
        self.assertEqual(payment.payment_url, "https://shortener.test.easypay.pt/link-1")
        self.assertEqual(client.created[0][1]["phone"], "+351912345678")
        self.assertEqual(client.created[0][1]["email"], "customer@example.com")
        self.assertFalse(client.created[0][3])
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn(payment.payment_url, mail.outbox[0].body)

    def test_staff_delivery_can_disable_provider_email(self):
        client = FakeLinkClient()

        create_payment_attempt(
            self.booking,
            client=client,
            notify_customer=False,
        )

        self.assertFalse(client.created[0][3])
        self.assertEqual(len(mail.outbox), 0)

    @override_settings(EASYPAY_ENVIRONMENT="production")
    def test_creates_and_reuses_the_production_short_checkout_link(self):
        url = "https://easypay.pt/s/XStDvnMKZaN"
        client = FakeLinkClient(url=url)

        payment = create_payment_attempt(self.booking, client=client)
        reused = create_payment_attempt(self.booking, client=client)

        self.assertTrue(payment.can_be_paid)
        self.assertEqual(payment.payment_url, url)
        self.assertEqual(reused.pk, payment.pk)
        self.assertEqual(len(client.created), 1)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn(url, mail.outbox[0].body)

    @override_settings(EASYPAY_ENVIRONMENT="production")
    def test_only_simple_tokens_on_the_production_short_link_path_are_payable(self):
        payment = PaymentAttempt(booking=self.booking, status=PaymentStatus.PENDING)
        for unsafe in (
            "https://easypay.pt/",
            "http://easypay.pt/s/XStDvnMKZaN",
            "https://easypay.pt/support/XStDvnMKZaN",
            "https://easypay.pt/s/",
            "https://easypay.pt/s/XStDvnMKZaN/",
            "https://easypay.pt/s/XStDvnMKZaN/more",
            "https://easypay.pt/s/XStDvnMKZaN?redirect=https://example.com/",
            "https://easypay.pt/s/XStDvnMKZaN#checkout",
            "https://user:pass@easypay.pt/s/XStDvnMKZaN",
            "https://easypay.pt.example.com/s/XStDvnMKZaN",
            "https://easypay.pt/s/XStDvn%2FMKZaN",
            "https://easypay.pt/s/XStDvn.MKZaN",
            "https://easypay.pt/s/XStDvnÁMKZaN",
            "https://easypay.pt/s/XStDvnMKZaN\n",
        ):
            with self.subTest(url=unsafe):
                payment.payment_url = unsafe
                self.assertFalse(payment.can_be_paid)

    @patch("hotel.services.payments.send_mail", side_effect=TimeoutError)
    def test_mail_failure_keeps_the_valid_checkout_and_does_not_repeat_creation(self, send):
        client = FakeLinkClient()

        payment = create_payment_attempt(self.booking, client=client)
        reused = create_payment_attempt(self.booking, client=client)

        self.assertTrue(payment.can_be_paid)
        self.assertEqual(reused.pk, payment.pk)
        self.assertEqual(len(client.created), 1)
        send.assert_called_once()

    @override_settings(EASYPAY_ENVIRONMENT="production")
    def test_cross_environment_creation_is_kept_for_verification_without_email_or_retry(self):
        client = FakeLinkClient()
        with patch.object(client, "cancel_payment_link", create=True) as cancel:
            for _attempt in range(2):
                with self.assertRaises(PaymentGatewayUnavailable):
                    create_payment_attempt(self.booking, client=client)
            held = self.booking.payment_attempts.get()
            with self.assertRaises(PaymentGatewayError):
                send_booking_payment_link_email(held)
            cancel.assert_not_called()

        self.assertEqual(len(client.created), 1)
        self.assertFalse(client.created[0][3])
        self.assertEqual(held.provider_link_id, "link-1")
        self.assertEqual(held.status, PaymentStatus.PENDING)
        self.assertTrue(held.awaiting_provider_confirmation)
        self.assertEqual(held.payment_url, "")
        self.assertFalse(held.can_be_paid)
        self.assertEqual(len(mail.outbox), 0)

        gateway = FakeNotificationClient(held)
        gateway.link = {
            "id": held.provider_link_id,
            "status": "ACTIVE",
            "url": "https://shortener.test.easypay.pt/incorrect",
            "payment": {
                "capture": {"key": held.merchant_reference},
                "single": {"requested_amount": str(held.amount_eur)},
            },
        }
        self.assertFalse(refresh_payment_attempt(held, client=gateway).can_be_paid)
        gateway.link["url"] = "https://pay.easypay.pt/recovered"
        gateway.link["payment"]["single"]["requested_amount"] = "1.00"
        with self.assertRaises(PaymentGatewayError):
            refresh_payment_attempt(held, client=gateway)
        gateway.link["payment"]["single"]["requested_amount"] = str(held.amount_eur)
        recovered = refresh_payment_attempt(held, client=gateway)

        self.assertTrue(recovered.can_be_paid)
        self.assertEqual(recovered.payment_url, "https://pay.easypay.pt/recovered")
        self.assertEqual(create_payment_attempt(self.booking, client=client).pk, held.pk)
        self.assertEqual(len(client.created), 1)
        self.assertEqual(len(mail.outbox), 0)

    def test_invalid_stored_url_without_link_id_does_not_create_another_checkout(self):
        held = self.booking.payment_attempts.create(
            merchant_reference="old-unverified",
            amount_eur=self.booking.total_price_eur,
            payment_url="https://pay.easypay.pt/from-another-environment",
            expires_at=timezone.now() + timedelta(hours=1),
        )
        client = FakeLinkClient()
        with self.assertRaises(PaymentGatewayUnavailable):
            create_payment_attempt(self.booking, client=client)
        with self.assertRaises(PaymentGatewayError):
            send_booking_payment_link_email(held)

        self.assertEqual(client.created, [])
        self.assertTrue(held.awaiting_provider_confirmation)
        self.assertEqual(len(mail.outbox), 0)

        held.expires_at = timezone.now() - timedelta(hours=1)
        held.save(update_fields=("expires_at",))
        provider = FakeNotificationClient(held)
        provider.matches = []
        self.assertTrue(
            refresh_payment_attempt(held, client=provider).awaiting_provider_confirmation
        )
        provider.matches = None
        provider.payment.update(payment_status="deleted", captures=[])
        verified = refresh_payment_attempt(held, client=provider)
        self.assertEqual(verified.status, PaymentStatus.EXPIRED)
        self.assertFalse(verified.awaiting_provider_confirmation)

    def test_creation_without_a_url_preserves_the_provider_link_reference(self):
        client = FakeLinkClient(url="")
        for _attempt in range(2):
            with self.assertRaises(PaymentGatewayUnavailable):
                create_payment_attempt(self.booking, client=client)

        pending = self.booking.payment_attempts.get()
        self.assertEqual(pending.provider_link_id, "link-1")
        self.assertTrue(pending.awaiting_provider_confirmation)
        self.assertEqual(pending.status, PaymentStatus.PENDING)
        self.assertEqual(len(client.created), 1)
        self.assertEqual(len(mail.outbox), 0)

    def test_international_phone_keeps_its_country_code_for_provider_checkout(self):
        self.account.billing_phone = "00 687 23 45 67"
        self.account.tax_number = "PT 123.456-789"
        self.account.save(update_fields=("billing_phone", "tax_number"))
        client = FakeLinkClient()

        create_payment_attempt(self.booking, client=client)

        self.booking.refresh_from_db()
        self.assertEqual(client.created[0][1]["phone"], "+687234567")
        self.assertEqual(self.booking.billing_customer_snapshot["tax_number"], "123456789")
        self.account.refresh_from_db()
        self.assertEqual(self.account.billing_phone, "00 687 23 45 67")

    def test_legacy_account_without_nif_can_pay_without_a_fictitious_tax_number(self):
        self.account.tax_number = ""
        self.account.save(update_fields=("tax_number",))
        client = FakeLinkClient()

        create_payment_attempt(self.booking, client=client)

        self.booking.refresh_from_db()
        self.assertNotIn("fiscal_number", client.created[0][1])
        self.assertEqual(self.booking.billing_customer_snapshot["tax_number"], "")

    def test_invalid_billing_data_does_not_open_a_new_payment(self):
        for field, value in (("tax_number", "999999990"), ("billing_phone", "sem telefone")):
            with self.subTest(field=field):
                original = getattr(self.account, field)
                setattr(self.account, field, value)
                self.account.save(update_fields=(field,))
                client = FakeLinkClient()
                with self.assertRaises(PaymentGatewayError):
                    create_payment_attempt(self.booking, client=client)
                self.assertEqual(client.created, [])
                self.assertFalse(self.booking.payment_attempts.exists())
                setattr(self.account, field, original)
                self.account.save(update_fields=(field,))

    def test_staff_delivery_emails_the_hosted_link_to_the_customer(self):
        payment = create_payment_attempt(
            self.booking,
            client=FakeLinkClient(),
            notify_customer=False,
        )

        send_booking_payment_link_email(payment)

        self.assertEqual(mail.outbox[0].to, ["customer@example.com"])
        self.assertIn(payment.payment_url, mail.outbox[0].body)

    def test_staff_delivery_requires_a_customer_email_address(self):
        payment = create_payment_attempt(
            self.booking,
            client=FakeLinkClient(),
            notify_customer=False,
        )
        self.account.user.email = ""
        self.account.user.save(update_fields=("email",))

        with self.assertRaisesMessage(PaymentGatewayError, "email address is required"):
            send_booking_payment_link_email(payment)

    def test_reuses_unexpired_pending_link(self):
        existing = PaymentAttempt.objects.create(
            booking=self.booking,
            merchant_reference="existing",
            payment_url="https://shortener.test.easypay.pt/existing",
            amount_eur=self.booking.total_price_eur,
            expires_at=timezone.now() + timedelta(hours=1),
        )
        client = FakeLinkClient()
        self.account.tax_number = "999999990"
        self.account.billing_phone = "1"
        self.account.save(update_fields=("tax_number", "billing_phone"))

        result = create_payment_attempt(self.booking, client=client)

        self.assertEqual(result, existing)
        self.assertEqual(client.created, [])

    @patch("hotel.services.payments._issue_document_without_reverting_payment")
    def test_checkout_language_is_preserved_in_reuse_resend_and_payment_webhook(
        self, issue_document
    ):
        provider = FakeLinkClient()
        with override("pt-pt"):
            payment = create_payment_attempt(self.booking, client=provider)

        with override("en"):
            reused = create_payment_attempt(self.booking, client=provider)
            send_booking_payment_link_email(reused)
            process_payment_notification(
                {"id": "single-1", "key": payment.merchant_reference, "type": "capture"},
                client=FakeNotificationClient(payment),
            )
            self.assertEqual(get_language(), "en")

        self.assertEqual(payment.pk, reused.pk)
        self.assertEqual(reused.payment_language, "pt")
        self.assertEqual(len(provider.created), 1)
        self.assertEqual(provider.created[0][1]["language"], "PT")
        self.assertIn("Conclua o pagamento da reserva", mail.outbox[0].subject)
        self.assertIn("Conclua o pagamento da reserva", mail.outbox[1].subject)
        self.assertIn("está confirmada!", mail.outbox[2].subject)

    @patch("hotel.services.payments._issue_document_without_reverting_payment")
    def test_english_checkout_and_confirmation_ignore_portuguese_webhook_locale(
        self, issue_document
    ):
        provider = FakeLinkClient()
        with override("en-us"):
            payment = create_payment_attempt(self.booking, client=provider, notify_customer=False)
        with override("pt"):
            process_payment_notification(
                {"id": "single-1", "key": payment.merchant_reference, "type": "capture"},
                client=FakeNotificationClient(payment),
            )

        self.assertEqual(payment.payment_language, "en")
        self.assertEqual(provider.created[0][1]["language"], "EN")
        self.assertIn("Your booking", mail.outbox[0].subject)

    def test_expires_old_attempt_never_submitted_before_creating_replacement(self):
        old = PaymentAttempt.objects.create(
            booking=self.booking,
            merchant_reference="old",
            amount_eur=self.booking.total_price_eur,
            expires_at=timezone.now() - timedelta(minutes=1),
        )

        new = create_payment_attempt(self.booking, client=FakeLinkClient())

        old.refresh_from_db()
        self.assertEqual(old.status, PaymentStatus.EXPIRED)
        self.assertNotEqual(new.pk, old.pk)

    def test_provider_failure_is_persisted_without_losing_booking(self):
        with self.assertRaises(PaymentGatewayError):
            create_payment_attempt(self.booking, client=FakeLinkClient(fail=True))

        payment = self.booking.payment_attempts.get()
        self.assertEqual(payment.status, PaymentStatus.FAILED)
        self.booking.refresh_from_db()
        self.assertEqual(self.booking.status, BookingStatus.PENDING)

    def test_rejects_new_payment_link_after_the_booking_start_date(self):
        self.booking.stays.update(
            start_date=date.today() - timedelta(days=1),
            end_date=date.today() + timedelta(days=1),
        )

        with self.assertRaisesMessage(PaymentGatewayError, "start date passed"):
            create_payment_attempt(self.booking, client=FakeLinkClient())

        self.assertFalse(self.booking.payment_attempts.exists())

    def test_expired_pending_booking_cannot_get_a_link_when_no_vacancy_remains(self):
        stay = self.booking.stays.get()
        stay.catalog_offer.catalog_type.default_capacity = 1
        stay.catalog_offer.catalog_type.save(update_fields=("default_capacity",))
        self.booking.__class__.objects.filter(pk=self.booking.pk).update(
            created_at=timezone.now() - timedelta(days=5),
        )
        create_booking(
            create_account(username="later-paid-customer"),
            status=BookingStatus.PAID,
            stay_item=stay.catalog_item,
        )
        client = FakeLinkClient()

        with self.assertRaisesMessage(PaymentGatewayError, "full"):
            create_payment_attempt(self.booking, client=client)

        self.assertEqual(client.created, [])
        self.assertFalse(self.booking.payment_attempts.exists())

    def test_retry_after_ambiguous_provider_failure_reuses_the_same_reference(self):
        client = FakeLinkClient(fail=True)
        with self.assertRaises(PaymentGatewayError):
            create_payment_attempt(self.booking, client=client)
        failed_attempt = self.booking.payment_attempts.get()

        client.fail = False
        retried_attempt = create_payment_attempt(self.booking, client=client)

        self.assertEqual(retried_attempt.pk, failed_attempt.pk)
        self.assertEqual(
            retried_attempt.merchant_reference,
            failed_attempt.merchant_reference,
        )
        self.assertEqual(self.booking.payment_attempts.count(), 1)
        self.assertEqual(retried_attempt.status, PaymentStatus.PENDING)

    def test_second_checkout_cannot_post_while_the_first_link_is_being_created(self):
        client = FakeLinkClient()
        create_link = client.create_payment_link

        def create_during_checkout(*args, **kwargs):
            with self.assertRaises(PaymentGatewayUnavailable):
                create_payment_attempt(self.booking, client=client)
            return create_link(*args, **kwargs)

        with patch.object(
            client, "create_payment_link", side_effect=create_during_checkout
        ) as post:
            result = create_payment_attempt(self.booking, client=client)

        post.assert_called_once()
        self.assertTrue(result.can_be_paid)
        self.assertIsNone(result.link_creation_started_at)

    @patch("hotel.services.payments._complete_payment_side_effects")
    def test_timeout_keeps_the_original_link_reference_for_recovery(self, complete_payment):
        client = FakeLinkClient()
        with patch.object(
            client, "create_payment_link", side_effect=PaymentGatewayUnavailable
        ) as post:
            for _ in range(2):
                with self.assertRaises(PaymentGatewayUnavailable):
                    create_payment_attempt(self.booking, client=client)
        post.assert_called_once()
        attempt = self.booking.payment_attempts.get()
        self.assertEqual(attempt.status, PaymentStatus.PENDING)
        self.assertIsNotNone(attempt.link_creation_started_at)

        recovered = refresh_payment_attempt(attempt, client=FakeNotificationClient(attempt))

        self.assertEqual(recovered.merchant_reference, attempt.merchant_reference)
        self.assertEqual(recovered.status, PaymentStatus.PAID)
        complete_payment.assert_called_once()

    def test_database_rejects_two_pending_attempts(self):
        PaymentAttempt.objects.create(
            booking=self.booking,
            merchant_reference="one",
            amount_eur=self.booking.total_price_eur,
        )
        with self.assertRaises(IntegrityError), transaction.atomic():
            PaymentAttempt.objects.create(
                booking=self.booking,
                merchant_reference="two",
                amount_eur=self.booking.total_price_eur,
            )


class PaymentNotificationTests(TestCase):
    def setUp(self):
        account = create_account()
        self.booking, _ = create_booking(account, duration=2)
        self.payment = PaymentAttempt.objects.create(
            booking=self.booking,
            merchant_reference="booking-reference",
            provider_link_id="link-1",
            payment_url="https://shortener.test.easypay.pt/link-1",
            amount_eur=self.booking.total_price_eur,
        )
        self.payload = {
            "id": "single-1",
            "key": self.payment.merchant_reference,
            "value": "40.00",
            "currency": "EUR",
            "method": "MBW",
            "transaction": {"id": "transaction-1", "type": "capture"},
        }

    @patch("hotel.services.payments._send_payment_confirmation")
    @patch("hotel.services.payments._issue_document_without_reverting_payment")
    def test_verified_notification_marks_payment_and_booking_paid(
        self,
        issue_document,
        send_confirmation,
    ):
        process_payment_notification(
            self.payload,
            client=FakeNotificationClient(self.payment),
        )

        self.payment.refresh_from_db()
        self.booking.refresh_from_db()
        self.assertEqual(self.payment.status, PaymentStatus.PAID)
        self.assertEqual(self.payment.provider_payment_id, "single-1")
        self.assertEqual(self.payment.provider_capture_id, "capture-1")
        self.assertEqual(self.payment.provider_transaction_id, "transaction-1")
        self.assertEqual(self.payment.payment_method, "MBW")
        self.assertEqual(self.booking.status, BookingStatus.PAID)
        self.assertEqual(self.booking.document_status, BookingDocumentStatus.PENDING)
        self.assertEqual(PaymentEvent.objects.count(), 1)
        issue_document.assert_called_once()
        send_confirmation.assert_called_once()

    @patch("hotel.services.payments._send_payment_confirmation")
    @patch("hotel.services.payments._issue_document_without_reverting_payment")
    def test_duplicate_notification_is_idempotent_and_completes_side_effects_once(
        self,
        issue_document,
        send_confirmation,
    ):
        client = FakeNotificationClient(self.payment)
        process_payment_notification(self.payload, client=client)
        process_payment_notification(self.payload, client=client)

        self.assertEqual(PaymentEvent.objects.count(), 1)
        issue_document.assert_called_once()
        send_confirmation.assert_called_once()

    @patch("hotel.services.invoicing.issue_booking_document")
    def test_capture_replay_recovers_failed_document_without_repeating_confirmation_email(
        self, issue
    ):
        provider = FakeNotificationClient(self.payment)
        issue.side_effect = [RuntimeError("simulated TOConline outage"), "sales-document"]

        process_payment_notification(self.payload, client=provider)
        self.assertIsNone(self.payment.completion_work.completed_at)
        process_payment_notification(self.payload, client=provider)
        process_payment_notification(self.payload, client=provider)

        self.payment.completion_work.refresh_from_db()
        self.assertIsNotNone(self.payment.completion_work.completed_at)
        self.assertEqual(issue.call_count, 2)
        self.assertEqual(len(mail.outbox), 1)

    def test_only_one_worker_can_take_payment_completion(self):
        provider = FakeNotificationClient(self.payment)

        def finish(_completion, _payment, *, client):
            self.assertFalse(process_booking_payment_completion(self.payment.pk, client=client))
            return True

        with patch(
            "hotel.services.payments._complete_payment_side_effects", side_effect=finish
        ) as complete:
            process_payment_notification(self.payload, client=provider)
        complete.assert_called_once()
        self.assertIsNotNone(self.payment.completion_work.completed_at)

    @patch("hotel.services.payments._complete_payment_side_effects")
    def test_first_discovery_of_refunded_capture_requires_review_without_confirming_booking(
        self, complete
    ):
        response = verified_payment(self.payment)
        response["captures"][0]["status"] = "refunded"
        provider = FakeNotificationClient(self.payment, payment=response)

        process_payment_notification(self.payload, client=provider)
        process_payment_notification({**self.payload, "date": "another-delivery"}, client=provider)

        self.booking.refresh_from_db()
        self.payment.refresh_from_db()
        self.assertEqual(self.booking.status, BookingStatus.PENDING)
        self.assertEqual(self.payment.status, PaymentStatus.PENDING)
        self.assertEqual(self.payment.provider_payment_id, "single-1")
        self.assertFalse(self.payment.provider_capture_id)
        self.assertFalse(self.payment.can_be_paid)
        self.assertFalse(self.booking.paid_at)
        self.assertFalse(
            self.booking.events.filter(event_type=BookingEventType.PAYMENT_CONFIRMED).exists()
        )
        audit = self.payment.events.get()
        self.assertEqual(audit.event_type, "provider_refunded_capture")
        self.assertTrue(audit.details["requires_fiscal_review"])
        self.assertFalse(BookingPaymentCompletion.objects.exists())
        self.assertFalse(NotificationDelivery.objects.exists())
        self.assertEqual(provider.refund_requests, [])
        complete.assert_not_called()

    @patch("hotel.services.payments._complete_payment_side_effects")
    def test_reconciling_historic_refunded_capture_preserves_original_history(self, complete):
        self.booking.status = BookingStatus.CANCELLED
        self.booking.save(update_fields=("status",))
        self.payment.status = PaymentStatus.REFUNDED
        self.payment.provider_payment_id = "single-1"
        self.payment.provider_capture_id = "capture-1"
        self.payment.paid_at = timezone.now()
        self.payment.save(
            update_fields=("status", "provider_payment_id", "provider_capture_id", "paid_at")
        )
        response = verified_payment(self.payment)
        response["captures"][0]["status"] = "refunded"

        process_payment_notification(
            self.payload, client=FakeNotificationClient(self.payment, payment=response)
        )

        self.booking.refresh_from_db()
        self.payment.refresh_from_db()
        self.assertEqual(self.booking.status, BookingStatus.CANCELLED)
        self.assertEqual(self.payment.status, PaymentStatus.REFUNDED)
        self.assertEqual(self.payment.provider_capture_id, "capture-1")
        self.assertFalse(PaymentEvent.objects.exists())
        complete.assert_not_called()

    @patch("hotel.services.payments._send_payment_confirmation")
    @patch("hotel.services.payments._issue_document_without_reverting_payment")
    def test_reconciler_recovers_paid_booking_work_after_exit(
        self, issue_document, send_confirmation
    ):
        extra = add_booking_extra(self.booking.stays.get(), quantity=1)
        self.payment.amount_eur = self.booking.total_price_eur
        self.payment.save(update_fields=("amount_eur",))
        self.payload["value"] = str(self.payment.amount_eur)
        provider = FakeNotificationClient(self.payment)
        with patch(
            "hotel.services.payments.process_booking_payment_completion", side_effect=SystemExit
        ):
            with self.assertRaises(SystemExit):
                process_payment_notification(self.payload, client=provider)

        self.booking.refresh_from_db()
        self.assertEqual(self.booking.status, BookingStatus.PAID)
        self.assertTrue(NotificationDelivery.objects.filter(name="payment_confirmation").exists())
        self.assertIsNone(self.payment.completion_work.completed_at)
        self.assertFalse(extra.fulfilments.exists())

        call_command("reconcile_hotel_payments", stdout=StringIO())
        call_command("reconcile_hotel_payments", stdout=StringIO())

        self.payment.completion_work.refresh_from_db()
        self.assertIsNotNone(self.payment.completion_work.completed_at)
        self.assertEqual(extra.fulfilments.count(), 1)
        issue_document.assert_called_once()
        send_confirmation.assert_called_once()

    @patch("hotel.services.payments._send_unexpected_payment_notice")
    @patch("hotel.services.payments._issue_document_without_reverting_payment")
    @patch("hotel.services.payments.EasypayClient")
    def test_reconciler_recovers_late_refund_work_after_exit(
        self, gateway, issue_document, send_notice
    ):
        self.booking.status = BookingStatus.CANCELLED
        self.booking.save(update_fields=("status",))
        provider = FakeNotificationClient(self.payment)
        gateway.return_value = provider
        with patch(
            "hotel.services.payments.process_booking_payment_completion", side_effect=SystemExit
        ):
            with self.assertRaises(SystemExit):
                process_payment_notification(self.payload, client=provider)

        self.payment.refresh_from_db()
        self.booking.refresh_from_db()
        self.assertEqual(self.booking.status, BookingStatus.CANCELLED)
        self.assertEqual(self.booking.document_status, BookingDocumentStatus.PENDING)
        self.assertEqual(self.payment.status, PaymentStatus.PAID)
        self.assertEqual(provider.refund_requests, [])
        self.assertIsNone(self.payment.completion_work.completed_at)
        self.assertTrue(NotificationDelivery.objects.filter(name="payment_confirmation").exists())

        call_command("reconcile_hotel_payments", stdout=StringIO())
        call_command("reconcile_hotel_payments", stdout=StringIO())
        process_payment_notification(self.payload, client=provider)

        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, PaymentStatus.REFUND_PENDING)
        self.assertTrue(self.payment.refund_reference)
        self.assertEqual(len(provider.refund_requests), 1)
        self.assertIsNotNone(self.payment.completion_work.completed_at)
        send_notice.assert_called_once()
        issue_document.assert_called_once()

    def test_rejects_amount_mismatch(self):
        payment = verified_payment(self.payment)
        payment["value"] = 39

        with self.assertRaises(PaymentGatewayError):
            process_payment_notification(
                self.payload,
                client=FakeNotificationClient(self.payment, payment=payment),
            )

        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, PaymentStatus.PENDING)
        self.assertEqual(PaymentEvent.objects.count(), 0)

    def test_rejects_paid_response_without_successful_capture(self):
        payment = verified_payment(self.payment)
        payment["captures"] = []

        with self.assertRaises(PaymentGatewayError):
            process_payment_notification(
                self.payload,
                client=FakeNotificationClient(self.payment, payment=payment),
            )

    def test_verified_failed_notification_is_acknowledged_without_confirming_booking(self):
        failed_payment = verified_payment(self.payment)
        failed_payment["payment_status"] = "failed"
        failed_payment["captures"] = []

        result = process_payment_notification(
            {**self.payload, "status": "failed"},
            client=FakeNotificationClient(self.payment, payment=failed_payment),
        )

        result.refresh_from_db()
        self.booking.refresh_from_db()
        self.assertEqual(result.status, PaymentStatus.FAILED)
        self.assertEqual(self.booking.status, BookingStatus.PENDING)
        self.assertIn("safely try again", result.last_error)
        self.assertEqual(PaymentEvent.objects.filter(provider_status="failed").count(), 1)

    def test_verified_chargeback_blocks_booking_and_preserves_financial_history(self):
        self.payment.status = PaymentStatus.PAID
        self.payment.provider_payment_id = "single-1"
        self.payment.provider_capture_id = "capture-1"
        self.payment.save()
        self.booking.status = BookingStatus.PAID
        self.booking.save(update_fields=("status", "updated_at"))
        client = FakeNotificationClient(self.payment)
        client.chargebacks = [
            {
                "id": "chargeback-1",
                "amount": "40.00",
                "capture": {"id": "capture-1", "payment_id": "single-1"},
            }
        ]
        payload = {
            "id": "single-1",
            "key": self.payment.merchant_reference,
            "type": "chargeback",
            "status": "success",
        }

        process_payment_notification(payload, client=client)
        process_payment_notification(payload, client=client)

        self.payment.refresh_from_db()
        self.booking.refresh_from_db()
        self.assertEqual(self.payment.status, PaymentStatus.DISPUTED)
        self.assertEqual(self.booking.status, BookingStatus.PAYMENT_DISPUTED)
        self.assertEqual(PaymentEvent.objects.filter(event_type="chargeback").count(), 1)
        self.assertTrue(self.booking.events.filter(event_type="payment_disputed").exists())
        self.assertEqual(self.booking.toconline_amend_document_id, "")

    def test_chargeback_is_rejected_when_provider_capture_does_not_match(self):
        self.payment.status = PaymentStatus.PAID
        self.payment.provider_payment_id = "single-1"
        self.payment.provider_capture_id = "capture-1"
        self.payment.save()
        client = FakeNotificationClient(self.payment)
        client.chargebacks = [
            {
                "id": "chargeback-1",
                "amount": "40.00",
                "capture": {"id": "different-capture", "payment_id": "single-1"},
            }
        ]

        with self.assertRaisesMessage(PaymentGatewayError, "capture does not match"):
            process_payment_notification(
                {
                    "id": "single-1",
                    "key": self.payment.merchant_reference,
                    "type": "chargeback",
                    "status": "success",
                },
                client=client,
            )

        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, PaymentStatus.PAID)
        self.assertFalse(PaymentEvent.objects.exists())

    @patch("hotel.services.payments._send_payment_confirmation")
    @patch("hotel.services.payments._issue_document_without_reverting_payment")
    def test_reconciliation_recovers_a_missed_webhook(
        self,
        issue_document,
        send_confirmation,
    ):
        result = refresh_payment_attempt(
            self.payment,
            client=FakeNotificationClient(self.payment),
        )

        result.refresh_from_db()
        self.assertEqual(result.status, PaymentStatus.PAID)
        self.assertEqual(result.provider_capture_id, "capture-1")
        self.assertTrue(PaymentEvent.objects.filter(event_type="reconciliation").exists())

    @patch("hotel.services.payments._complete_payment_side_effects")
    def test_finalized_link_waits_for_the_multibanco_capture(self, complete_payment):
        client = FakeNotificationClient(self.payment)
        client.link = {
            "id": self.payment.provider_link_id,
            "status": "FINALIZED",
            "payment": {
                "id": "single-1",
                "capture": {"key": self.payment.merchant_reference},
                "single": {"requested_amount": "40.00"},
            },
        }
        client.payment["payment_status"] = "pending"
        client.payment["captures"][0].update(status="waiting", value="40.00")

        self.assertEqual(
            refresh_payment_attempt(self.payment, client=client).status, PaymentStatus.PENDING
        )
        complete_payment.assert_not_called()

        client.payment["payment_status"] = "paid"
        client.payment["captures"][0]["status"] = "success"
        self.assertEqual(
            refresh_payment_attempt(self.payment, client=client).status, PaymentStatus.PAID
        )
        complete_payment.assert_called_once()

    def test_cancelled_easypay_link_is_no_longer_payable(self):
        client = FakeNotificationClient(self.payment)
        client.link = {"id": self.payment.provider_link_id, "status": "CANCELLED"}
        client.matches = []

        result = refresh_payment_attempt(self.payment, client=client)

        self.assertEqual(result.status, PaymentStatus.CANCELLED)
        self.assertFalse(result.can_be_paid)

    @patch("hotel.services.payments._complete_payment_side_effects")
    def test_first_key_search_result_cannot_override_a_verified_payment(self, complete_payment):
        client = FakeNotificationClient(self.payment)
        client.matches = [{**client.payment, "id": "unrelated"}, client.payment]
        unrelated = {**client.payment, "id": "unrelated", "value": "2.00"}
        with patch.object(client, "get_payment", side_effect=[unrelated, client.payment]):
            result = refresh_payment_attempt(self.payment, client=client)

        self.assertEqual(result.provider_payment_id, "single-1")
        complete_payment.assert_called_once()

    def test_capture_amount_currency_and_payment_id_must_match(self):
        for field in (
            {"value": "39.99"},
            {"currency": "USD"},
            {"payment_id": "some-other-payment"},
        ):
            with self.subTest(field=field):
                payment = verified_payment(self.payment)
                payment["captures"][0].update(field)
                with self.assertRaises(PaymentGatewayError):
                    process_payment_notification(
                        self.payload, client=FakeNotificationClient(self.payment, payment=payment)
                    )
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, PaymentStatus.PENDING)
        self.assertFalse(PaymentEvent.objects.exists())

    @patch("hotel.services.payments._complete_payment_side_effects")
    def test_another_capture_for_the_same_reference_preserves_original_payment(
        self, complete_payment
    ):
        client = FakeNotificationClient(self.payment)
        process_payment_notification(self.payload, client=client)
        client.payment.update(id="single-2", captures=[{"id": "capture-2", "status": "success"}])
        duplicate = {**self.payload, "id": "single-2"}

        process_payment_notification(duplicate, client=client)
        process_payment_notification(duplicate, client=client)

        self.payment.refresh_from_db()
        self.assertEqual(self.payment.provider_payment_id, "single-1")
        self.assertEqual(self.payment.provider_capture_id, "capture-1")
        self.assertEqual(self.payment.events.filter(event_type="unexpected_capture").count(), 1)
        complete_payment.assert_called_once()

    @patch("hotel.services.payments._issue_document_without_reverting_payment")
    def test_capture_without_capacity_is_preserved_and_refunded_without_fulfilment(
        self, issue_document
    ):
        stay = self.booking.stays.get()
        stay.catalog_offer.catalog_type.default_capacity = 1
        stay.catalog_offer.catalog_type.save(update_fields=("default_capacity",))
        create_booking(
            create_account(username="occupies-late-vacancy"),
            status=BookingStatus.PAID,
            stay_item=stay.catalog_item,
        )
        provider = FakeNotificationClient(self.payment)

        process_payment_notification(self.payload, client=provider)
        process_payment_notification(self.payload, client=provider)

        self.booking.refresh_from_db()
        self.payment.refresh_from_db()
        self.assertEqual(self.booking.status, BookingStatus.CANCELLED)
        self.assertIsNone(self.booking.confirmed_at)
        self.assertEqual(self.payment.provider_capture_id, "capture-1")
        self.assertEqual(self.payment.status, PaymentStatus.REFUND_PENDING)
        self.assertEqual(len(provider.refund_requests), 1)
        self.assertEqual(
            self.booking.events.filter(
                event_type=BookingEventType.PAYMENT_RECEIVED_WITHOUT_CAPACITY
            ).count(),
            1,
        )
        self.assertFalse(
            self.booking.events.filter(event_type=BookingEventType.PAYMENT_CONFIRMED).exists()
        )
        self.assertTrue(issue_document.called)
        self.assertEqual(len(mail.outbox), 2)
        self.assertIn("The booking was cancelled", mail.outbox[0].body)

    @patch("hotel.services.payments._issue_document_without_reverting_payment")
    def test_late_capture_for_dog_booked_elsewhere_is_refunded_once(self, issue_document):
        self.booking.created_at = timezone.now() - timedelta(days=8)
        self.booking.save(update_fields=("created_at",))
        self.payment.status = PaymentStatus.EXPIRED
        self.payment.save(update_fields=("status",))
        alternate, _ = create_booking(
            self.booking.customer,
            status=BookingStatus.PAID,
            stay_item=create_catalog_item(remote_id="already-confirmed-other-offer"),
            pet=self.booking.stays.get().pet,
        )
        provider = FakeNotificationClient(self.payment)

        process_payment_notification(self.payload, client=provider)
        process_payment_notification(self.payload, client=provider)

        self.booking.refresh_from_db()
        self.payment.refresh_from_db()
        alternate.refresh_from_db()
        self.assertEqual(alternate.status, BookingStatus.PAID)
        self.assertEqual(self.booking.status, BookingStatus.CANCELLED)
        self.assertIsNone(self.booking.confirmed_at)
        self.assertEqual(self.payment.status, PaymentStatus.REFUND_PENDING)
        self.assertEqual(len(provider.refund_requests), 1)
        self.assertEqual(
            self.booking.events.filter(
                event_type=BookingEventType.PAYMENT_RECEIVED_WITHOUT_CAPACITY
            ).count(),
            1,
        )
        issue_document.assert_called_once()

    def test_notification_claim_is_released_on_error_and_blocks_reentrant_delivery(self):
        def fail():
            raise RuntimeError("test mail failure")

        def send_once():
            self.assertFalse(deliver_notification(self.payment, "replay", fail))
            return 1

        with self.assertRaises(RuntimeError):
            deliver_notification(self.payment, "replay", fail)

        self.assertTrue(deliver_notification(self.payment, "replay", send_once))
        self.assertFalse(deliver_notification(self.payment, "replay", fail))
        delivery = NotificationDelivery.objects.get(name="replay")
        self.assertIsNotNone(delivery.sent_at)
        self.assertIsNone(delivery.claimed_until)

    def test_notification_claim_preserves_already_sent_legacy_confirmation(self):
        PaymentAttempt.objects.filter(pk=self.payment.pk).update(
            confirmation_sent_at=timezone.now()
        )

        with patch("hotel.services.payments.send_mail") as send:
            result = deliver_notification(
                self.payment,
                "payment_confirmation",
                send,
                sent_at_field="confirmation_sent_at",
            )

        self.assertFalse(result)
        send.assert_not_called()

    @patch("hotel.services.payments._send_unexpected_payment_notice")
    @patch("hotel.services.payments._issue_document_without_reverting_payment")
    def test_payment_after_cancellation_is_refunded_without_reopening_booking(
        self,
        issue_document,
        send_notice,
    ):
        self.booking.status = BookingStatus.CANCELLED
        self.booking.save(update_fields=("status", "updated_at"))
        client = FakeNotificationClient(self.payment)

        process_payment_notification(self.payload, client=client)

        self.booking.refresh_from_db()
        self.payment.refresh_from_db()
        self.assertEqual(self.booking.status, BookingStatus.CANCELLED)
        self.assertEqual(self.payment.status, PaymentStatus.REFUND_PENDING)
        self.assertEqual(client.refund_requests[0][1], self.payment.amount_eur)
        self.assertTrue(
            self.booking.events.filter(event_type="payment_after_cancellation").exists()
        )
        issue_document.assert_called_once()
        send_notice.assert_called_once()

    @patch("hotel.services.payments._send_unexpected_payment_notice")
    @patch("hotel.services.payments._issue_document_without_reverting_payment")
    def test_second_successful_payment_is_refunded_without_crediting_original_sale(
        self,
        issue_document,
        send_notice,
    ):
        PaymentAttempt.objects.create(
            booking=self.booking,
            merchant_reference="first-successful-payment",
            provider_capture_id="capture-original",
            amount_eur=self.booking.total_price_eur,
            status=PaymentStatus.PAID,
        )
        self.booking.status = BookingStatus.PAID
        self.booking.save(update_fields=("status", "updated_at"))
        client = FakeNotificationClient(self.payment)

        process_payment_notification(self.payload, client=client)

        self.booking.refresh_from_db()
        self.payment.refresh_from_db()
        self.assertEqual(self.booking.status, BookingStatus.PAID)
        self.assertEqual(self.payment.status, PaymentStatus.REFUND_PENDING)
        self.assertTrue(
            self.booking.events.filter(event_type="duplicate_payment_received").exists()
        )
        issue_document.assert_not_called()
        send_notice.assert_called_once()

    @patch("hotel.services.payments._send_unexpected_payment_notice")
    @patch("hotel.services.payments._issue_document_without_reverting_payment")
    def test_second_payment_remains_a_duplicate_after_booking_cancellation(
        self,
        issue_document,
        send_notice,
    ):
        PaymentAttempt.objects.create(
            booking=self.booking,
            merchant_reference="paid-before-cancellation",
            provider_capture_id="capture-before-cancellation",
            amount_eur=self.booking.total_price_eur,
            status=PaymentStatus.PAID,
        )
        self.booking.status = BookingStatus.CANCELLED
        self.booking.save(update_fields=("status", "updated_at"))

        process_payment_notification(
            self.payload,
            client=FakeNotificationClient(self.payment),
        )

        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, PaymentStatus.REFUND_PENDING)
        self.assertTrue(
            self.booking.events.filter(event_type="duplicate_payment_received").exists()
        )
        self.assertFalse(
            self.booking.events.filter(event_type="payment_after_cancellation").exists()
        )
        issue_document.assert_not_called()
        send_notice.assert_called_once()

    @patch("hotel.services.payments._send_unexpected_payment_notice")
    @patch("hotel.services.payments._issue_document_without_reverting_payment")
    def test_old_link_paid_after_price_change_is_refunded_without_confirming_booking(
        self,
        issue_document,
        send_notice,
    ):
        staff = create_account(username="late-price-change-staff", staff=True)
        client = FakeNotificationClient(self.payment)
        set_booking_final_price(
            self.booking,
            final_price_eur=Decimal("20.00"),
            reason="Customer care price correction",
            actor=staff.user,
            payment_client=client,
        )

        process_payment_notification(self.payload, client=client)

        self.booking.refresh_from_db()
        self.payment.refresh_from_db()
        self.assertEqual(client.cancelled_link_ids, ["link-1"])
        self.assertEqual(self.booking.status, BookingStatus.PENDING)
        self.assertEqual(self.booking.total_price_eur, Decimal("20.00"))
        self.assertIsNone(self.booking.paid_at)
        self.assertEqual(self.payment.status, PaymentStatus.REFUND_PENDING)
        self.assertEqual(client.refund_requests[0][1], Decimal("40.00"))
        self.assertTrue(
            self.booking.events.filter(event_type="payment_after_price_change").exists()
        )
        issue_document.assert_not_called()
        send_notice.assert_called_once()

    @patch("hotel.services.payments._send_unexpected_payment_notice")
    @patch("hotel.services.payments._issue_document_without_reverting_payment")
    def test_payment_after_service_start_is_refunded_without_confirming_booking(
        self,
        issue_document,
        send_notice,
    ):
        self.booking.stays.update(
            start_date=date.today() - timedelta(days=1),
            end_date=date.today() + timedelta(days=1),
        )
        client = FakeNotificationClient(self.payment)

        process_payment_notification(self.payload, client=client)

        self.booking.refresh_from_db()
        self.payment.refresh_from_db()
        self.assertEqual(self.booking.status, BookingStatus.PENDING)
        self.assertEqual(self.payment.status, PaymentStatus.REFUND_PENDING)
        self.assertEqual(client.refund_requests[0][1], Decimal("40.00"))
        self.assertTrue(
            self.booking.events.filter(event_type="payment_after_service_start").exists()
        )
        issue_document.assert_called_once()
        send_notice.assert_called_once()


class RefundTests(TestCase):
    def setUp(self):
        account = create_account()
        self.booking, _ = create_booking(account, status=BookingStatus.PAID)
        self.payment = PaymentAttempt.objects.create(
            booking=self.booking,
            merchant_reference="paid-booking",
            provider_payment_id="single-1",
            provider_capture_id="capture-1",
            amount_eur=self.booking.total_price_eur,
            status=PaymentStatus.PAID,
        )

    def test_refund_uses_capture_id_and_persists_requested_amount(self):
        client = FakeRefundClient(self.payment)

        request_refund(self.payment, Decimal("30.00"), client=client)

        self.payment.refresh_from_db()
        self.assertEqual(client.capture_id, "capture-1")
        self.assertEqual(self.payment.refund_amount_eur, Decimal("30.00"))
        self.assertEqual(self.payment.provider_refund_id, "refund-1")
        self.assertEqual(self.payment.status, PaymentStatus.REFUND_PENDING)

    @patch("hotel.services.invoicing.issue_booking_credit_note", return_value="credit-note-1")
    def test_refund_notification_is_verified_and_idempotent(self, issue_credit_note):
        client = FakeRefundClient(self.payment)
        request_refund(self.payment, Decimal("30.00"), client=client)
        self.payment.refresh_from_db()
        notification_client = FakeNotificationClient(self.payment)
        notification_client.refund = {
            "id": "refund-1",
            "status": "success",
            "transaction_key": self.payment.refund_reference,
            "value": 30,
        }
        payload = {
            "id": "refund-1",
            "key": self.payment.refund_reference,
            "type": "refund",
            "status": "success",
            "date": "2026-09-01 12:00:00",
        }

        process_payment_notification(payload, client=notification_client)
        process_payment_notification(payload, client=notification_client)

        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, PaymentStatus.REFUNDED)
        self.assertIsNotNone(self.payment.refunded_at)
        self.assertEqual(PaymentEvent.objects.filter(event_type="refund").count(), 1)
        self.assertEqual(issue_credit_note.call_count, 2)
        expected_percentage = Decimal("30.00") / self.payment.amount_eur
        issue_credit_note.assert_called_with(self.booking, expected_percentage)

    @patch("hotel.services.invoicing.issue_booking_credit_note")
    def test_duplicate_payment_refund_does_not_credit_the_original_sale(
        self,
        issue_credit_note,
    ):
        client = FakeRefundClient(self.payment)
        request_refund(self.payment, Decimal("30.00"), client=client)
        self.payment.refresh_from_db()
        self.booking.events.create(
            event_type="duplicate_payment_received",
            details={"payment_attempt_id": self.payment.pk},
        )
        notification_client = FakeNotificationClient(self.payment)
        notification_client.refund = {
            "id": "refund-1",
            "status": "success",
            "transaction_key": self.payment.refund_reference,
            "value": 30,
        }

        process_payment_notification(
            {
                "id": "refund-1",
                "key": self.payment.refund_reference,
                "type": "refund",
                "status": "success",
            },
            client=notification_client,
        )

        issue_credit_note.assert_not_called()

    def test_failed_refund_retry_reuses_the_same_provider_reference(self):
        client = FakeRefundClient(self.payment, fail=True)
        with self.assertRaises(PaymentGatewayError):
            request_refund(self.payment, Decimal("30.00"), client=client)
        self.payment.refresh_from_db()
        failed_reference = self.payment.refund_reference

        client.fail = False
        request_refund(self.payment, Decimal("30.00"), client=client)

        self.payment.refresh_from_db()
        self.assertEqual(self.payment.refund_reference, failed_reference)
        self.assertEqual(client.references, [failed_reference, failed_reference])

    def test_pending_refund_without_provider_id_is_resubmitted_idempotently(self):
        self.payment.status = PaymentStatus.REFUND_PENDING
        self.payment.refund_amount_eur = Decimal("30.00")
        self.payment.refund_reference = "refund-recovery-reference"
        self.payment.provider_refund_id = ""
        self.payment.save(
            update_fields=(
                "status",
                "refund_amount_eur",
                "refund_reference",
                "provider_refund_id",
                "updated_at",
            )
        )
        client = FakeRefundClient(self.payment)

        result = request_refund(self.payment, Decimal("30.00"), client=client)

        self.assertEqual(client.references, ["refund-recovery-reference"])
        self.assertEqual(result.provider_refund_id, "refund-1")
        self.assertEqual(result.status, PaymentStatus.REFUND_PENDING)

    def test_failed_refund_retry_rejects_a_different_amount(self):
        client = FakeRefundClient(self.payment, fail=True)
        with self.assertRaises(PaymentGatewayError):
            request_refund(self.payment, Decimal("30.00"), client=client)
        self.payment.refresh_from_db()

        with self.assertRaisesMessage(PaymentGatewayError, "originally requested amount"):
            request_refund(self.payment, Decimal("20.00"), client=client)

        self.assertEqual(client.references, [self.payment.refund_reference])

    @patch("hotel.services.invoicing.issue_booking_credit_note", return_value="credit-note-1")
    def test_pending_refund_is_reconciled_when_the_webhook_is_missing(
        self,
        issue_credit_note,
    ):
        client = FakeRefundClient(self.payment)
        request_refund(self.payment, Decimal("30.00"), client=client)
        self.payment.refresh_from_db()
        client.refund = {
            "id": "refund-1",
            "status": "success",
            "transaction_key": self.payment.refund_reference,
            "value": "30.00",
        }

        result = reconcile_pending_refund(self.payment, client=client)

        self.assertEqual(result.status, PaymentStatus.REFUNDED)
        issue_credit_note.assert_called_once()

    @patch("hotel.services.invoicing.issue_booking_credit_note")
    def test_failed_refund_notification_is_acknowledged_and_queued_for_retry(
        self,
        issue_credit_note,
    ):
        client = FakeRefundClient(self.payment)
        request_refund(self.payment, Decimal("30.00"), client=client)
        self.payment.refresh_from_db()
        notification_client = FakeNotificationClient(self.payment)
        notification_client.refund = {
            "id": "refund-1",
            "status": "failed",
            "transaction_key": self.payment.refund_reference,
            "value": "30.00",
        }

        result = process_payment_notification(
            {
                "id": "refund-1",
                "key": self.payment.refund_reference,
                "type": "refund",
                "status": "failed",
            },
            client=notification_client,
        )

        result.refresh_from_db()
        self.assertEqual(result.status, PaymentStatus.REFUND_FAILED)
        self.assertEqual(PaymentEvent.objects.filter(event_type="refund").count(), 1)
        issue_credit_note.assert_not_called()


class FakeRefundClient:
    def __init__(self, payment, *, fail=False):
        self.payment = payment
        self.capture_id = None
        self.fail = fail
        self.references = []
        self.refund = None

    def create_refund(self, capture_id, *, amount, reference):
        self.capture_id = capture_id
        self.references.append(reference)
        if self.fail:
            raise PaymentGatewayError("provider unavailable")
        return {"id": "refund-1"}

    def get_refund(self, refund_id):
        return self.refund

    def get_capture(self, capture_id):
        return refund_capture_response(self.payment, capture_id=capture_id)


@override_settings(
    EASYPAY_WEBHOOK_USERNAME="webhook-user",
    EASYPAY_WEBHOOK_PASSWORD="a-secure-webhook-password-value",
)
class EasypayWebhookViewTests(TestCase):
    def authorization_header(self, username="webhook-user", password=None):
        password = password or "a-secure-webhook-password-value"
        token = base64.b64encode(f"{username}:{password}".encode()).decode()
        return f"Basic {token}"

    def test_rejects_missing_or_invalid_basic_auth(self):
        url = reverse("hotel:easypay_webhook")
        response = self.client.post(
            url,
            data="{}",
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 401)
        response = self.client.post(
            url,
            data="{}",
            content_type="application/json",
            HTTP_AUTHORIZATION=self.authorization_header(password="wrong"),
        )
        self.assertEqual(response.status_code, 401)

    @override_settings(EASYPAY_WEBHOOK_USERNAME="serviço", EASYPAY_WEBHOOK_PASSWORD="palavra-pássê")
    @patch("hotel.booking_views.receive_easypay_webhook")
    def test_utf8_basic_credentials_are_compared_without_failing(self, process_notification):
        url = reverse("hotel:easypay_webhook")
        payload = json.dumps({"id": "event", "key": "booking"})
        for username, password, expected in (
            ("serviço", "palavra-pássê", 200),
            ("serviço", "palavra-passe", 401),
            ("servico", "palavra-pássê", 401),
        ):
            with self.subTest(expected=expected):
                result = self.client.post(
                    url,
                    data=payload,
                    content_type="application/json",
                    HTTP_AUTHORIZATION=self.authorization_header(username, password),
                )
                self.assertEqual(result.status_code, expected)
        process_notification.assert_called_once()

    @patch("hotel.booking_views.receive_easypay_webhook")
    def test_rejects_oversized_payload_before_processing(self, process_notification):
        response = self.client.post(
            reverse("hotel:easypay_webhook"),
            data="x" * (64 * 1024 + 1),
            content_type="application/json",
            HTTP_AUTHORIZATION=self.authorization_header(),
        )

        self.assertEqual(response.status_code, 413)
        process_notification.assert_not_called()

    @patch("hotel.booking_views.receive_easypay_webhook")
    def test_rejects_json_that_is_not_an_object(self, process_notification):
        response = self.client.post(
            reverse("hotel:easypay_webhook"),
            data="[]",
            content_type="application/json",
            HTTP_AUTHORIZATION=self.authorization_header(),
        )

        self.assertEqual(response.status_code, 400)
        process_notification.assert_not_called()

    @patch("hotel.services.webhooks._dispatch")
    def test_rejects_non_object_transaction_without_processing(self, process_notification):
        response = self.client.post(
            reverse("hotel:easypay_webhook"),
            data=json.dumps({"id": "event", "key": "booking", "transaction": "invalid"}),
            content_type="application/json",
            HTTP_AUTHORIZATION=self.authorization_header(),
        )

        self.assertEqual(response.status_code, 400)
        process_notification.assert_not_called()

    @patch("hotel.services.webhooks._dispatch")
    def test_returns_retryable_status_when_provider_verification_is_unavailable(
        self,
        process_notification,
    ):
        process_notification.side_effect = PaymentGatewayUnavailable("provider unavailable")

        response = self.client.post(
            reverse("hotel:easypay_webhook"),
            data=json.dumps(
                {
                    "id": "event",
                    "key": "booking",
                    "type": "authorisation",
                    "status": "success",
                    "date": "2026-12-11 13:15:12",
                }
            ),
            content_type="application/json",
            HTTP_AUTHORIZATION=self.authorization_header(),
        )

        self.assertEqual(response.status_code, 503)


class FakeResponse:
    def __init__(self, data, status_code=201):
        self.data = data
        self.status_code = status_code

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(response=self)

    def json(self):
        return self.data


class RecordingSession:
    def __init__(self, response):
        self.response = response
        self.calls = []

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        return self.response


@override_settings(
    EASYPAY_ENVIRONMENT="sandbox",
    EASYPAY_ACCOUNT_ID="account-id",
    EASYPAY_API_KEY="api-key",
    EASYPAY_PAYMENT_METHODS=["CC", "MBW", "MB"],
)
class EasypayClientContractTests(TestCase):
    def test_activity_link_sends_only_supported_customer_fields(self):
        session = RecordingSession(
            FakeResponse({"id": "link-1", "url": "https://shortener.test.easypay.pt/link-1"})
        )
        customer = {
            "name": "Test Customer",
            "email": "customer@example.com",
            "phone": "+351912345678",
            "language": "PT",
            "key": "olhocao-customer-1",
            "fiscal_number": "123456789",
        }
        EasypayClient(session=session).create_single_payment_link(
            amount=Decimal("49.90"),
            merchant_reference="activity-1",
            description="Activity pack",
            customer=customer,
            expires_at=timezone.now() + timedelta(hours=24),
        )

        method, url, request = session.calls[0]
        self.assertEqual((method, url), ("POST", "https://api.test.easypay.pt/2.0/link"))
        self.assertEqual(
            request["json"]["customer"],
            {
                "name": "Test Customer",
                "email": "customer@example.com",
                "phone": "+351912345678",
                "language": "PT",
            },
        )
        self.assertIn("fiscal_number", customer)
        self.assertIn("key", customer)

    def test_subscription_authorisation_reads_root_with_list_message_or_mapping_envelope(self):
        resource = {
            "id": "subscription-1",
            "method": {"type": "CC", "url": "https://shortener.test.easypay.pt/authorise"},
        }
        customer = {"name": "Test Customer", "key": "customer-1", "fiscal_number": "123456789"}
        for response in (
            {"status": "ok", "message": ["Subscription saved"], **resource},
            {"status": "ok", "message": resource},
        ):
            with self.subTest(response=response):
                session = RecordingSession(FakeResponse(response))
                result = EasypayClient(session=session).create_subscription(
                    amount=Decimal("49.90"),
                    merchant_reference="activity-1",
                    description="Activity plan",
                    frequency="1M",
                    customer=customer,
                    next_charge_at=timezone.now() + timedelta(days=30),
                )
                self.assertEqual(result.provider_subscription_id, "subscription-1")
                self.assertEqual(
                    result.authorisation_url, "https://shortener.test.easypay.pt/authorise"
                )
                method, url, request = session.calls[0]
                self.assertEqual(
                    (method, url), ("POST", "https://api.test.easypay.pt/2.0/subscription")
                )
                self.assertEqual(request["json"]["customer"], customer)

    def test_cancel_pending_subscription_uses_delete_and_accepts_already_missing_resource(self):
        session = RecordingSession(FakeResponse({}, status_code=404))
        EasypayClient(session=session).cancel_subscription_authorisation("subscription-1")

        method, url, _request = session.calls[0]
        self.assertEqual(
            (method, url), ("DELETE", "https://api.test.easypay.pt/2.0/subscription/subscription-1")
        )

    def test_pay_by_link_payload_matches_official_contract(self):
        account = create_account()
        booking, _ = create_booking(account)
        payment = PaymentAttempt.objects.create(
            booking=booking,
            merchant_reference="contract-test",
            amount_eur=booking.total_price_eur,
        )
        session = RecordingSession(
            FakeResponse(
                {
                    "id": "link-1",
                    "url": "https://shortener.test.easypay.pt/link-1",
                    "image": "https://shortener.test.easypay.pt/link-1/qr",
                }
            )
        )
        expires_at = timezone.now() + timedelta(hours=24)

        EasypayClient(session=session).create_payment_link(
            payment,
            customer={
                "name": "Test Customer",
                "email": "customer@example.com",
                "phone": "+351912345678",
                "language": "PT",
            },
            expires_at=expires_at,
        )

        method, url, request = session.calls[0]
        self.assertEqual(method, "POST")
        self.assertEqual(url, "https://api.test.easypay.pt/2.0/link")
        self.assertEqual(request["json"]["type"], "SINGLE")
        self.assertEqual(
            request["json"]["payment"]["single"]["requested_amount"],
            "60.00",
        )
        self.assertEqual(
            request["json"]["payment"]["capture"]["key"],
            "contract-test",
        )
        self.assertEqual(request["json"]["communication_channels"], ["EMAIL"])
        self.assertEqual(request["headers"]["Idempotency-Key"], "contract-test")

    def test_disabling_an_already_missing_payment_link_is_idempotent(self):
        session = RecordingSession(FakeResponse({}, status_code=404))

        EasypayClient(session=session).cancel_payment_link("already-disabled-link")

        method, url, _request = session.calls[0]
        self.assertEqual(method, "DELETE")
        self.assertEqual(
            url,
            "https://api.test.easypay.pt/2.0/link/already-disabled-link",
        )
