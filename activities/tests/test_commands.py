from datetime import timedelta
from decimal import Decimal
from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from activities.models import (
    EntitlementRefund,
    EntitlementStatus,
    OfferingMode,
    RefundStatus,
    SubscriptionCycle,
    SubscriptionCycleStatus,
)
from activities.tests.factories import create_offering
from hotel.models import BookingDocumentStatus
from hotel.tests.factories import create_account, create_pet


class ActivityRecoveryCommandTests(TestCase):
    def setUp(self):
        customer = create_account()
        pet = create_pet(customer)
        offering = create_offering(mode=OfferingMode.SUBSCRIPTION)
        self.entitlement = offering.entitlements.create(
            customer=customer,
            pet=pet,
            status=EntitlementStatus.ACTIVE,
            item_name_snapshot=offering.catalog_item.name,
            unit_price_eur_snapshot=offering.price_eur,
            merchant_reference="recovery-subscription",
        )

    @patch("activities.management.commands.maintain_activities.issue_activity_document_safely")
    @patch("activities.services.billing.issue_activity_document_safely")
    @patch("activities.management.commands.maintain_activities.EasypayClient")
    def test_waiting_pack_is_only_recovered_when_payment_and_capture_are_confirmed(
        self, easypay, capture_document, recovery_document
    ):
        offering = create_offering(mode=OfferingMode.PACK, remote_id="pack-with-lost-webhook")
        pack = offering.entitlements.create(
            customer=self.entitlement.customer,
            pet=self.entitlement.pet,
            status=EntitlementStatus.PENDING,
            item_name_snapshot=offering.catalog_item.name,
            unit_price_eur_snapshot=offering.price_eur,
            merchant_reference="pack-with-lost-webhook",
            provider_link_id="link-1",
            payment_expires_at=timezone.now() + timedelta(days=1),
        )
        client = easypay.return_value
        client.get_payment_link.return_value = {
            "id": "link-1",
            "status": "FINALIZED",
            "payment": {"id": "payment-1", "capture": {"key": pack.merchant_reference}},
        }
        single = {
            "id": "payment-1",
            "key": pack.merchant_reference,
            "value": "49.90",
            "currency": "EUR",
            "method": {"type": "MB"},
        }
        client.get_payment.return_value = {
            **single,
            "payment_status": "pending",
            "captures": [{"id": "pack-capture-1", "status": "waiting"}],
        }

        call_command("maintain_activities", stdout=StringIO())
        pack.refresh_from_db()
        self.assertEqual(pack.status, EntitlementStatus.PENDING)
        client.get_capture.assert_not_called()
        capture_document.assert_not_called()
        recovery_document.assert_not_called()

        client.get_payment.return_value = {
            **single,
            "payment_status": "paid",
            "captures": [{"id": "pack-capture-1", "status": "success"}],
        }
        client.get_capture.return_value = {
            "id": "pack-capture-1",
            "payment_id": "payment-1",
            "payment_type": "single",
            "transaction_key": pack.merchant_reference,
            "value": "49.90",
            "status": "success",
            "refunds": [],
        }
        call_command("maintain_activities", stdout=StringIO())
        call_command("maintain_activities", stdout=StringIO())

        pack.refresh_from_db()
        self.assertEqual(pack.status, EntitlementStatus.ACTIVE)
        self.assertEqual(pack.provider_capture_id, "pack-capture-1")
        self.assertEqual(pack.credit_entries.count(), 1)
        self.assertEqual(client.get_payment_link.call_count, 2)
        client.get_capture.assert_called_once_with("pack-capture-1")
        capture_document.assert_called_once()

    @patch("activities.management.commands.maintain_activities.EasypayClient")
    def test_expired_link_without_payment_does_not_activate(self, easypay):
        offering = create_offering(mode=OfferingMode.PACK, remote_id="expired-unpaid-link")
        pack = offering.entitlements.create(
            customer=self.entitlement.customer,
            pet=self.entitlement.pet,
            status=EntitlementStatus.PENDING,
            item_name_snapshot=offering.catalog_item.name,
            unit_price_eur_snapshot=offering.price_eur,
            merchant_reference="expired-unpaid-link",
            provider_link_id="link-expired",
            payment_expires_at=timezone.now() - timedelta(minutes=1),
        )
        client = easypay.return_value
        client.get_payment_link.return_value = {
            "id": "link-expired",
            "status": "ACTIVE",
            "payment": {"capture": {"key": pack.merchant_reference}},
        }

        call_command("maintain_activities", stdout=StringIO())
        pack.refresh_from_db()
        self.assertEqual(pack.status, EntitlementStatus.PENDING)

        client.get_payment_link.return_value["status"] = "EXPIRED"
        call_command("maintain_activities", stdout=StringIO())

        pack.refresh_from_db()
        client.get_payment.assert_not_called()
        self.assertEqual(pack.status, EntitlementStatus.EXPIRED)
        self.assertFalse(pack.credit_entries.exists())

    @patch("activities.management.commands.maintain_activities.issue_activity_document_safely")
    @patch("activities.services.billing.issue_activity_document_safely")
    @patch("activities.management.commands.maintain_activities.EasypayClient")
    def test_subscription_reconciliation_skips_refunded_capture_and_recovers_new_one(
        self, easypay, capture_document, recovery_document
    ):
        self.entitlement.status = EntitlementStatus.PENDING
        self.entitlement.provider_subscription_id = "subscription-1"
        self.entitlement.save(update_fields=("status", "provider_subscription_id"))
        client = easypay.return_value
        now = timezone.now()
        client.get_subscription.return_value = {
            "id": "subscription-1",
            "key": self.entitlement.merchant_reference,
            "currency": "EUR",
            "value": 49.90,
            "method": {"type": "CC", "status": "active"},
            "transactions": [
                {
                    "id": capture_id,
                    "key": self.entitlement.merchant_reference,
                    "date": captured_at.isoformat(),
                    "values": {"requested": 49.90, "paid": 49.90},
                }
                for capture_id, captured_at in (
                    ("refunded-capture", now - timedelta(days=30)),
                    ("new-capture", now - timedelta(days=2)),
                )
            ],
        }

        def capture_response(capture_id):
            return {
                "id": capture_id,
                "status": "refunded" if capture_id == "refunded-capture" else "success",
                "value": 49.90,
                "payment_type": "subscription",
                "payment_id": f"payment-for-{capture_id}",
                "transaction_key": self.entitlement.merchant_reference,
            }

        client.get_capture.side_effect = capture_response
        capture_document.return_value = None

        call_command("maintain_activities", stdout=StringIO())
        call_command("maintain_activities", stdout=StringIO())

        self.entitlement.refresh_from_db()
        self.assertEqual(self.entitlement.status, EntitlementStatus.ACTIVE)
        self.assertEqual(self.entitlement.current_period_start, now - timedelta(days=2))
        self.assertEqual(
            self.entitlement.subscription_cycles.get().provider_capture_id, "new-capture"
        )
        self.assertEqual(client.get_capture.call_count, 2)
        client.create_refund.assert_not_called()

    @patch("activities.management.commands.maintain_activities.expire_finished_entitlements")
    @patch("activities.management.commands.maintain_activities.issue_activity_credit_note")
    def test_confirmed_refund_retries_its_credit_note(
        self,
        issue_credit_note,
        expire_finished_entitlements,
    ):
        expire_finished_entitlements.return_value = 0
        cycle = SubscriptionCycle.objects.create(
            entitlement=self.entitlement,
            provider_cycle_id="refunded-cycle",
            status=SubscriptionCycleStatus.PAID,
            amount_eur=Decimal("49.90"),
            document_status=BookingDocumentStatus.ISSUED,
            toconline_sale_document_id="sale-document-1",
            refund_status=RefundStatus.REFUNDED,
            refund_amount_eur=Decimal("20.00"),
        )

        call_command("maintain_activities", stdout=StringIO())

        issue_credit_note.assert_called_once_with(cycle)

    @patch("activities.management.commands.maintain_activities.expire_finished_entitlements")
    @patch("activities.management.commands.maintain_activities.reconcile_subscription_cycle_refund")
    def test_pending_refund_is_reconciled(
        self,
        reconcile_refund,
        expire_finished_entitlements,
    ):
        expire_finished_entitlements.return_value = 0
        cycle = SubscriptionCycle.objects.create(
            entitlement=self.entitlement,
            provider_cycle_id="pending-refund-cycle",
            provider_capture_id="pending-capture",
            provider_refund_id="pending-refund",
            status=SubscriptionCycleStatus.PAID,
            amount_eur=Decimal("49.90"),
            refund_status=RefundStatus.PENDING,
            refund_amount_eur=Decimal("12.50"),
            refund_reference="pending-refund-reference",
        )
        reconcile_refund.return_value = cycle

        call_command("maintain_activities", stdout=StringIO())

        reconcile_refund.assert_called_once_with(cycle)

    @patch("activities.management.commands.maintain_activities.expire_finished_entitlements")
    @patch("activities.management.commands.maintain_activities.request_subscription_cycle_refund")
    def test_failed_refund_retries_with_its_original_amount(
        self,
        request_refund,
        expire_finished_entitlements,
    ):
        expire_finished_entitlements.return_value = 0
        cycle = SubscriptionCycle.objects.create(
            entitlement=self.entitlement,
            provider_cycle_id="failed-refund-cycle",
            provider_capture_id="capture-1",
            status=SubscriptionCycleStatus.PAID,
            amount_eur=Decimal("49.90"),
            refund_status=RefundStatus.FAILED,
            refund_amount_eur=Decimal("12.50"),
            refund_reference="preserved-refund-reference",
            provider_refund_id="previous-provider-refund",
        )

        call_command("maintain_activities", stdout=StringIO())

        request_refund.assert_called_once_with(
            cycle,
            amount=Decimal("12.50"),
            actor=None,
            reason="Automatic retry after a failed refund request",
        )

    @patch("activities.management.commands.maintain_activities.expire_finished_entitlements")
    @patch("activities.management.commands.maintain_activities.request_subscription_cycle_refund")
    def test_interrupted_cycle_refund_request_is_resubmitted(
        self,
        request_refund,
        expire_finished_entitlements,
    ):
        expire_finished_entitlements.return_value = 0
        cycle = SubscriptionCycle.objects.create(
            entitlement=self.entitlement,
            provider_cycle_id="interrupted-cycle-refund",
            provider_capture_id="capture-interrupted-cycle",
            status=SubscriptionCycleStatus.PAID,
            amount_eur=Decimal("49.90"),
            refund_status=RefundStatus.PENDING,
            refund_amount_eur=Decimal("12.50"),
            refund_reference="interrupted-cycle-reference",
            provider_refund_id="",
        )

        call_command("maintain_activities", stdout=StringIO())

        request_refund.assert_called_once_with(
            cycle,
            amount=Decimal("12.50"),
            actor=None,
            reason="Automatic retry after a failed refund request",
        )

    @patch("activities.management.commands.maintain_activities.expire_finished_entitlements")
    @patch("activities.management.commands.maintain_activities.retry_entitlement_refund_request")
    def test_interrupted_purchase_refund_request_is_resubmitted(
        self,
        retry_refund,
        expire_finished_entitlements,
    ):
        expire_finished_entitlements.return_value = 0
        refund = EntitlementRefund.objects.create(
            entitlement=self.entitlement,
            amount_eur=Decimal("12.50"),
            status=RefundStatus.PENDING,
            reason="Interrupted request",
            refund_reference="interrupted-purchase-refund",
            provider_refund_id="",
        )

        call_command("maintain_activities", stdout=StringIO())

        retry_refund.assert_called_once_with(refund)

    @patch("activities.management.commands.maintain_activities.issue_activity_document_safely")
    def test_paid_pack_expiring_before_retry_still_gets_its_invoice(self, issue_document):
        now = timezone.now()
        offering = create_offering(mode=OfferingMode.PACK, remote_id="expired-pack")
        pack = offering.entitlements.create(
            customer=self.entitlement.customer,
            pet=self.entitlement.pet,
            status=EntitlementStatus.ACTIVE,
            merchant_reference="paid-expiring-pack",
            item_name_snapshot=offering.catalog_item.name,
            unit_price_eur_snapshot=offering.price_eur,
            paid_at=now,
            current_period_end=now,
            provider_capture_id="captured-pack",
            document_status=BookingDocumentStatus.FAILED,
        )
        call_command("maintain_activities", stdout=StringIO())
        pack.refresh_from_db()
        self.assertEqual(pack.status, EntitlementStatus.EXPIRED)
        issue_document.assert_called_once_with(pack)

    @patch("activities.management.commands.maintain_activities.expire_finished_entitlements")
    @patch("activities.management.commands.maintain_activities.issue_activity_document_safely")
    def test_unpaid_records_are_not_sent_to_toconline(
        self,
        issue_document,
        expire_finished_entitlements,
    ):
        expire_finished_entitlements.return_value = 0
        pack_offering = create_offering(
            mode=OfferingMode.PACK,
            remote_id="unpaid-recovery-pack",
        )
        pack_offering.entitlements.create(
            customer=self.entitlement.customer,
            pet=self.entitlement.pet,
            status=EntitlementStatus.ACTIVE,
            item_name_snapshot=pack_offering.catalog_item.name,
            unit_price_eur_snapshot=pack_offering.price_eur,
            merchant_reference="unpaid-recovery-pack",
            document_status=BookingDocumentStatus.PENDING,
        )
        SubscriptionCycle.objects.create(
            entitlement=self.entitlement,
            provider_cycle_id="cycle-without-capture",
            status=SubscriptionCycleStatus.PAID,
            amount_eur=Decimal("49.90"),
            document_status=BookingDocumentStatus.PENDING,
        )

        call_command("maintain_activities", stdout=StringIO())

        issue_document.assert_not_called()
