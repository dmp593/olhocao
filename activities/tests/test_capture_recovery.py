from unittest.mock import patch

from django.core import mail
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone

from accounts.models import NotificationDelivery
from activities.models import EntitlementStatus, OfferingMode, ServiceFulfilmentStatus
from activities.services.billing import (
    ACTIVITY_ACTIVATION_EMAIL,
    create_entitlement,
    process_activity_notification,
)
from activities.services.fulfilments import cancel_fulfilment
from activities.tests.factories import create_offering
from activities.tests.test_billing import FakePackNotificationClient, FakePurchaseClient
from catalog.models import CatalogWorkflow
from hotel.tests.factories import create_account, create_pet


@override_settings(
    EASYPAY_ENVIRONMENT="sandbox", EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend"
)
class PaidActivityRecoveryTests(TestCase):
    def setUp(self):
        self.customer = create_account()
        self.pet = create_pet(self.customer)

    def capture(self, entitlement):
        client = FakePackNotificationClient(entitlement)
        client.capture_id = f"capture-{entitlement.pk}"
        return process_activity_notification(
            {
                "id": f"payment-{entitlement.pk}",
                "key": entitlement.merchant_reference,
                "type": "capture",
                "status": "success",
            },
            client=client,
        )

    def create_entitlement(self, mode):
        return create_entitlement(
            customer=self.customer,
            pet=self.pet,
            offering=create_offering(
                mode=mode, workflow=CatalogWorkflow.FLEXIBLE, remote_id=f"outbox-{mode}"
            ),
            actor=self.customer.user,
            client=FakePurchaseClient(),
        )

    def delivery(self, entitlement):
        return NotificationDelivery.objects.get(
            record_type=entitlement._meta.label_lower,
            record_id=str(entitlement.pk),
            name=ACTIVITY_ACTIVATION_EMAIL,
        )

    @patch("activities.management.commands.maintain_activities.issue_activity_document_safely")
    def test_paid_activity_recovers_delivery_and_email_without_replay(self, issue_document):
        for mode in (OfferingMode.ONE_OFF, OfferingMode.PACK):
            with self.subTest(mode=mode):
                entitlement = self.create_entitlement(mode)
                with (
                    patch(
                        "activities.services.billing.issue_activity_document_safely",
                        side_effect=SystemExit,
                    ),
                    self.assertRaises(SystemExit),
                ):
                    self.capture(entitlement)
                entitlement.refresh_from_db()
                self.assertEqual(entitlement.status, EntitlementStatus.ACTIVE)
                delivery = self.delivery(entitlement)
                messages_before = len(getattr(mail, "outbox", ()))
                if mode == OfferingMode.ONE_OFF:
                    fulfilment = entitlement.fulfilments.get()
                    self.assertEqual(fulfilment.status, ServiceFulfilmentStatus.AWAITING_PAYMENT)
                    event_count = fulfilment.events.count()
                    call_command("retry_payment_notifications")
                    self.assertEqual(len(getattr(mail, "outbox", ())), messages_before)
                    for _ in range(2):
                        call_command("maintain_activities", payment_batch_size=0)
                    fulfilment.refresh_from_db()
                    self.assertEqual(fulfilment.status, ServiceFulfilmentStatus.REQUESTED)
                    self.assertEqual(fulfilment.events.count(), event_count + 1)
                    self.assertEqual(entitlement.credit_balance, 0)
                    NotificationDelivery.objects.filter(pk=delivery.pk).update(
                        next_attempt_at=timezone.now()
                    )
                for _ in range(2):
                    call_command("retry_payment_notifications")
                self.assertEqual(len(mail.outbox), messages_before + 1)
                delivery.refresh_from_db()
                self.assertIsNotNone(delivery.sent_at)

    @patch("activities.services.billing.issue_activity_document_safely")
    @patch("activities.management.commands.maintain_activities.issue_activity_document_safely")
    def test_maintenance_does_not_restore_cancelled_fulfilment_or_send_activation(
        self, retry_document, issue_document
    ):
        entitlement = self.create_entitlement(OfferingMode.ONE_OFF)
        with patch("activities.services.billing._send_activation_email"):
            self.capture(entitlement)
        fulfilment = entitlement.fulfilments.get()
        cancel_fulfilment(fulfilment, actor=self.customer.user, reason="Change of plans")

        call_command("maintain_activities", payment_batch_size=0)
        call_command("retry_payment_notifications")

        fulfilment.refresh_from_db()
        self.assertEqual(fulfilment.status, ServiceFulfilmentStatus.CANCELLED)
        self.assertEqual(entitlement.fulfilments.count(), 1)
        self.assertFalse(getattr(mail, "outbox", ()))
        self.assertIsNotNone(self.delivery(entitlement).discarded_at)
