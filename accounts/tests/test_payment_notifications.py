from datetime import timedelta
from io import StringIO
from unittest.mock import patch

from django.core import mail
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone
from django.utils.translation import override

from accounts.models import NotificationDelivery
from activities.models import EntitlementStatus, OfferingMode, RefundStatus, SubscriptionCycleStatus
from activities.services.billing import (
    ACTIVITY_ACTIVATION_EMAIL,
    ACTIVITY_CYCLE_RECEIPT_EMAIL,
    UNEXPECTED_ACTIVITY_PAYMENT_EMAIL,
    _send_activation_email,
    create_entitlement,
    process_activity_notification,
    send_entitlement_payment_link_email,
)
from activities.tests.factories import create_offering
from activities.tests.test_billing import FakePurchaseClient, FakeSubscriptionNotificationClient
from hotel.models import BookingEventType, BookingStatus, PaymentAttempt, PaymentStatus
from hotel.services.payments import (
    BOOKING_PAYMENT_EMAIL,
    HOTEL_CAPACITY_EMAIL,
    _send_payment_confirmation,
    process_payment_notification,
)
from hotel.tests.factories import create_account, create_booking, create_catalog_item, create_pet
from hotel.tests.test_payments import FakeNotificationClient
from olhocao.notifications import queue_notification


class PaymentNotificationRetryTests(TestCase):
    def setUp(self):
        self.customer = create_account()
        self.now = timezone.now()

    def retry(self, *, limit=25):
        call_command("retry_payment_notifications", limit=limit, stdout=StringIO())

    def booked_payment(
        self, *, status=BookingStatus.PAID, outcome=BookingEventType.PAYMENT_CONFIRMED
    ):
        item = create_catalog_item(remote_id=f"email-stay-{self.customer.bookings.count()}")
        booking, _ = create_booking(self.customer, status=status, stay_item=item)
        attempt = PaymentAttempt.objects.create(
            booking=booking,
            status=PaymentStatus.PAID,
            merchant_reference=f"email-booking-{booking.pk}",
            amount_eur=booking.total_price_eur,
            paid_at=self.now,
            provider_capture_id=f"email-capture-{booking.pk}",
        )
        booking.events.create(event_type=outcome, details={"payment_attempt_id": attempt.pk})
        return attempt

    def activity(self, mode, *, client=None, offering=None):
        with override("en"):
            pet = create_pet(self.customer)
            offering = offering or create_offering(mode=mode)
        return create_entitlement(
            customer=self.customer,
            pet=pet,
            offering=offering,
            actor=self.customer.user,
            client=client or FakePurchaseClient(),
            notify_customer=False,
        )

    def test_booking_email_timeout_recovers_without_replaying_the_webhook(self):
        booking, _ = create_booking(self.customer)
        attempt = PaymentAttempt.objects.create(
            booking=booking,
            amount_eur=booking.total_price_eur,
            merchant_reference="email-timeout",
        )
        client = FakeNotificationClient(attempt)

        with (
            patch("hotel.services.payments._issue_document_without_reverting_payment") as issue,
            patch("hotel.services.payments.send_mail", side_effect=TimeoutError),
        ):
            process_payment_notification(
                {"id": "single-1", "key": attempt.merchant_reference, "type": "capture"},
                client=client,
            )
        self.assertIsNone(NotificationDelivery.objects.get(name=BOOKING_PAYMENT_EMAIL).sent_at)

        self.retry()
        self.retry()

        attempt.refresh_from_db()
        self.assertIsNotNone(attempt.confirmation_sent_at)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("is confirmed", mail.outbox[0].subject)
        issue.assert_called_once()

    def test_a_cancelled_booking_discards_the_old_confirmation(self):
        attempt = self.booked_payment()
        queue_notification(attempt, BOOKING_PAYMENT_EMAIL)
        attempt.booking.status = BookingStatus.CANCELLED
        attempt.booking.save(update_fields=("status",))

        self.retry()

        self.assertEqual(len(mail.outbox), 0)
        delivery = NotificationDelivery.objects.get(name=BOOKING_PAYMENT_EMAIL)
        self.assertIsNotNone(delivery.discarded_at)
        self.assertIsNone(delivery.sent_at)

    def test_existing_payments_without_delivery_intent_are_left_alone(self):
        self.booked_payment()

        self.retry()

        self.assertEqual(len(mail.outbox), 0)
        self.assertFalse(NotificationDelivery.objects.exists())

    def test_expired_delivery_claim_is_recovered_and_wrong_notice_type_is_discarded(self):
        attempt = self.booked_payment()
        confirmation = queue_notification(attempt, BOOKING_PAYMENT_EMAIL)
        wrong_notice = queue_notification(attempt, HOTEL_CAPACITY_EMAIL)
        confirmation.claimed_until = self.now - timedelta(seconds=1)
        confirmation.save(update_fields=("claimed_until",))

        self.retry()

        confirmation.refresh_from_db()
        wrong_notice.refresh_from_db()
        self.assertIsNotNone(confirmation.sent_at)
        self.assertIsNotNone(wrong_notice.discarded_at)
        self.assertEqual(len(mail.outbox), 1)

    def test_capacity_incident_uses_audited_outcome_and_current_refund_state(self):
        attempt = self.booked_payment(
            status=BookingStatus.CANCELLED,
            outcome=BookingEventType.PAYMENT_RECEIVED_WITHOUT_CAPACITY,
        )
        queue_notification(attempt, BOOKING_PAYMENT_EMAIL)
        queue_notification(attempt, HOTEL_CAPACITY_EMAIL)
        attempt.status = PaymentStatus.REFUNDED
        attempt.payment_language = "pt"
        attempt.save(update_fields=("status", "payment_language"))

        with override("pt"):
            self.retry()
            self.retry()

        self.assertEqual(len(mail.outbox), 2)
        self.assertIn("Alojamento indisponível", mail.outbox[0].subject)
        self.assertIn("O reembolso foi confirmado.", mail.outbox[0].body)
        self.assertIn("without accommodation", mail.outbox[1].subject)

    def test_a_mail_backend_returning_zero_is_retried_for_pack_activation(self):
        provider = FakePurchaseClient()
        with override("en"):
            entitlement = self.activity(OfferingMode.PACK, client=provider)
        entitlement.status = EntitlementStatus.ACTIVE
        entitlement.paid_at = self.now
        entitlement.provider_capture_id = "pack-email-capture"
        entitlement.save(update_fields=("status", "paid_at", "provider_capture_id"))

        with patch("activities.services.billing.send_mail", return_value=0):
            self.assertFalse(_send_activation_email(entitlement))
        self.assertIsNone(NotificationDelivery.objects.get(name=ACTIVITY_ACTIVATION_EMAIL).sent_at)

        with override("pt"):
            self.retry()
            self.retry()

        entitlement.refresh_from_db()
        self.assertIsNotNone(entitlement.confirmation_sent_at)
        self.assertEqual(provider.single_payload["customer"]["language"], "EN")
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("is ready", mail.outbox[0].subject)

    def test_failed_fiscal_issuance_queues_receipt_until_its_document_exists(self):
        entitlement = self.activity(OfferingMode.SUBSCRIPTION)
        with (
            patch(
                "activities.services.billing.issue_activity_document_safely", return_value=None
            ) as fiscal,
            patch("activities.services.billing.send_mail", side_effect=TimeoutError),
        ):
            process_activity_notification(
                {
                    "id": "subscription-1",
                    "key": entitlement.merchant_reference,
                    "type": "subscription_capture",
                    "status": "success",
                },
                client=FakeSubscriptionNotificationClient(entitlement),
            )
            activation = NotificationDelivery.objects.get(name=ACTIVITY_ACTIVATION_EMAIL)
            receipt = NotificationDelivery.objects.get(name=ACTIVITY_CYCLE_RECEIPT_EMAIL)
            self.assertIsNone(receipt.sent_at)
            self.assertIsNone(activation.sent_at)

        self.retry()
        receipt.refresh_from_db()
        self.assertIsNone(receipt.sent_at)
        self.assertGreater(receipt.next_attempt_at, self.now)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("is ready", mail.outbox[0].subject)

        cycle = entitlement.subscription_cycles.get()
        cycle.toconline_sale_document_id = "receipt-now-available"
        cycle.save(update_fields=("toconline_sale_document_id",))
        NotificationDelivery.objects.filter(pk=receipt.pk).update(next_attempt_at=self.now)
        self.retry()
        self.retry()

        self.assertEqual(len(mail.outbox), 2)
        self.assertIn("Your receipt", mail.outbox[1].subject)
        fiscal.assert_called_once()

    def test_delayed_unexpected_activity_notice_reflects_confirmed_refund(self):
        provider = FakePurchaseClient()
        with override("pt"):
            entitlement = self.activity(OfferingMode.SUBSCRIPTION, client=provider)
        cycle = entitlement.subscription_cycles.create(
            provider_cycle_id="unexpected-retry-email",
            status=SubscriptionCycleStatus.PAID,
            amount_eur=entitlement.total_price_eur,
            provider_capture_id="unexpected-retry-capture",
        )
        cycle.refund_status = RefundStatus.REFUNDED
        cycle.refund_reference = f"activity-unexpected-cycle-{cycle.pk}"
        cycle.save(update_fields=("refund_status", "refund_reference"))
        queue_notification(cycle, UNEXPECTED_ACTIVITY_PAYMENT_EMAIL)

        with override("en"):
            self.retry()

        self.assertEqual(provider.subscription_payload["customer"]["language"], "PT")
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("O reembolso foi confirmado.", mail.outbox[0].body)

    @override_settings(EASYPAY_ENVIRONMENT="sandbox")
    def test_activity_renewal_receipt_activation_and_resend_use_checkout_language(self):
        provider = FakePurchaseClient()
        offering = create_offering(mode=OfferingMode.SUBSCRIPTION)
        offer = offering.catalog_offer
        offer.name_pt = "Passe comercial de férias"
        offer.name_en = "Holiday commercial pass"
        offer.save(update_fields=("name_pt", "name_en"))
        with override("pt"):
            entitlement = self.activity(
                OfferingMode.SUBSCRIPTION, client=provider, offering=offering
            )
        offer.name_pt = "Novo nome no catálogo"
        offer.save(update_fields=("name_pt",))

        with override("en"):
            reused = create_entitlement(
                customer=self.customer,
                pet=entitlement.pet,
                offering=entitlement.offering,
                actor=self.customer.user,
                client=provider,
                notify_customer=False,
            )
            send_entitlement_payment_link_email(reused)
            with patch(
                "activities.services.billing.issue_activity_document_safely", return_value=None
            ):
                process_activity_notification(
                    {
                        "id": "subscription-1",
                        "key": reused.merchant_reference,
                        "type": "subscription_capture",
                        "status": "success",
                    },
                    client=FakeSubscriptionNotificationClient(reused),
                )
            cycle = entitlement.subscription_cycles.get()
            cycle.toconline_sale_document_id = "translated-receipt"
            cycle.save(update_fields=("toconline_sale_document_id",))
            self.retry()

        self.assertEqual(reused.pk, entitlement.pk)
        self.assertEqual(reused.payment_language, "pt")
        self.assertEqual(provider.subscription_payload["customer"]["language"], "PT")
        self.assertIn("Conclua o pagamento", mail.outbox[0].subject)
        self.assertIn("está pronto", mail.outbox[1].subject)
        self.assertIn("O seu recibo", mail.outbox[2].subject)
        for message in mail.outbox:
            self.assertIn("Passe comercial de férias", message.subject)
            self.assertNotIn(entitlement.item_name_snapshot, message.subject)

    def test_orphans_and_failures_leave_room_for_later_payments(self):
        orphan = NotificationDelivery.objects.create(
            record_type=PaymentAttempt._meta.label_lower,
            record_id="987654321",
            name=BOOKING_PAYMENT_EMAIL,
        )
        first = queue_notification(self.booked_payment(), BOOKING_PAYMENT_EMAIL)
        second = queue_notification(self.booked_payment(), BOOKING_PAYMENT_EMAIL)

        self.retry(limit=1)
        orphan.refresh_from_db()
        self.assertIsNotNone(orphan.discarded_at)
        with patch("hotel.services.payments.send_mail", side_effect=[TimeoutError, 1]) as send:
            self.retry(limit=2)

        first.refresh_from_db()
        second.refresh_from_db()
        self.assertIsNone(first.sent_at)
        self.assertGreater(first.next_attempt_at, self.now + timedelta(minutes=1))
        self.assertIsNotNone(second.sent_at)
        self.assertEqual(send.call_count, 2)

    def test_missing_email_stays_pending_and_concurrent_retry_respects_claim(self):
        attempt = self.booked_payment()
        user = self.customer.user
        address = user.email
        user.email = ""
        user.save(update_fields=("email",))
        _send_payment_confirmation(attempt)
        self.retry()
        pending = NotificationDelivery.objects.get(name=BOOKING_PAYMENT_EMAIL)
        self.assertIsNone(pending.sent_at)
        self.assertIsNone(pending.discarded_at)
        self.assertEqual(len(mail.outbox), 0)

        user.email = address
        user.save(update_fields=("email",))
        NotificationDelivery.objects.filter(pk=pending.pk).update(next_attempt_at=self.now)

        def overlapping_retry(*args, **kwargs):
            self.retry()
            return 1

        with patch("hotel.services.payments.send_mail", side_effect=overlapping_retry) as send:
            self.retry()
            self.retry()

        send.assert_called_once()
        pending.refresh_from_db()
        self.assertIsNotNone(pending.sent_at)
