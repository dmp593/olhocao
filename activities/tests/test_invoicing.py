from decimal import Decimal
from unittest.mock import patch

from django.db import transaction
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
from activities.services.billing import create_entitlement, process_activity_notification
from activities.services.invoicing import (
    activity_cycle_credit_reference,
    activity_refund_reference,
    issue_activity_credit_note,
    issue_activity_document,
    issue_entitlement_refund_credit_note,
)
from activities.tests.factories import create_offering
from activities.tests.test_billing import (
    FakePackNotificationClient,
    FakePurchaseClient,
    FakeSubscriptionNotificationClient,
)
from discounts.models import DiscountSource, DiscountType, Promotion, SaleChannel
from hotel.models import (
    BookingDocumentStatus,
    CatalogItem,
    CatalogItemOrigin,
    CatalogSyncStatus,
    CreditNoteSubmission,
)
from hotel.services.billing_identity import HistoricalBillingReview, snapshot_billing_customer
from hotel.tests.factories import create_account, create_pet
from hotel.tests.fiscal_fixtures import (
    RecordingFiscalClient,
    remote_fiscal_document,
    total_fiscal_lines,
)
from olhocao.integrations.toconline import FiscalSubmissionUncertain, TocOnlineGatewayError


class ActivityDocumentDiscountTests(TestCase):
    def setUp(self):
        self.customer = create_account(username="activity-invoice-customer")
        self.pet = create_pet(self.customer)

    def discounted_entitlement(self, *, mode):
        offering = create_offering(mode=mode, remote_id=f"invoice-{mode}")
        promotion = Promotion.objects.create(
            code=f"INVOICE10-{mode.upper()}",
            name="Invoice promotion",
            discount_type=DiscountType.PERCENTAGE,
            value=Decimal("10"),
            eligible_sale_channels=[
                SaleChannel.PACK if mode == OfferingMode.PACK else SaleChannel.SUBSCRIPTION
            ],
        )
        return offering.entitlements.create(
            customer=self.customer,
            pet=self.pet,
            status=EntitlementStatus.ACTIVE,
            item_name_snapshot=offering.catalog_item.name,
            unit_price_eur_snapshot=offering.price_eur,
            merchant_reference=f"discounted-{mode}",
            provider_capture_id="captured-payment",
            paid_at=offering.created_at,
            billing_customer_snapshot=snapshot_billing_customer(self.customer.pk),
            discount_source=DiscountSource.PROMOTION,
            promotion=promotion,
            promotion_code_snapshot=promotion.code,
            promotion_name_snapshot=promotion.name,
            promotion_discount_type_snapshot=promotion.discount_type,
            promotion_value_snapshot=promotion.value,
            discount_amount_eur_snapshot=Decimal("4.99"),
        )

    def test_pack_invoice_preserves_gross_catalog_price_and_applies_discount(self):
        entitlement = self.discounted_entitlement(mode=OfferingMode.PACK)
        client = RecordingFiscalClient()

        issue_activity_document(entitlement, client=client)

        entitlement.refresh_from_db()
        line = client.created[0]["lines"][0]
        self.assertEqual(line["unit_price"], 49.9)
        self.assertEqual(line["settlement_expression"], "10")
        self.assertEqual(entitlement.document_status, BookingDocumentStatus.ISSUED)

    def test_subscription_cycle_invoice_uses_the_discounted_recurring_amount(self):
        entitlement = self.discounted_entitlement(mode=OfferingMode.SUBSCRIPTION)
        cycle = SubscriptionCycle.objects.create(
            entitlement=entitlement,
            provider_cycle_id="discounted-cycle",
            status=SubscriptionCycleStatus.PAID,
            amount_eur=Decimal("44.91"),
            provider_capture_id="cycle-capture",
            document_status=BookingDocumentStatus.PENDING,
            billing_customer_snapshot=snapshot_billing_customer(self.customer.pk),
        )
        client = RecordingFiscalClient()

        issue_activity_document(entitlement, cycle=cycle, client=client)

        cycle.refresh_from_db()
        line = client.created[0]["lines"][0]
        self.assertEqual(line["unit_price"], 49.9)
        self.assertEqual(line["settlement_expression"], "10")
        self.assertEqual(cycle.document_status, BookingDocumentStatus.ISSUED)

    def test_activity_sale_and_credit_keep_separate_greek_country_and_number(self):
        entitlement = self.discounted_entitlement(mode=OfferingMode.PACK)
        entitlement.billing_customer_snapshot["tax_number"] = "EL123456789"
        entitlement.save(update_fields=("billing_customer_snapshot",))
        client = RecordingFiscalClient()
        original_id = issue_activity_document(entitlement, client=client)
        client.documents[original_id]["customer_tax_registration_number"] = "EL123456789"
        refund = EntitlementRefund.objects.create(
            entitlement=entitlement,
            amount_eur=Decimal("10.00"),
            status=RefundStatus.REFUNDED,
            refund_reference="greek-purchase-refund",
            refunded_at=timezone.now(),
        )
        issue_entitlement_refund_credit_note(refund, client=client)

        for payload in client.created:
            self.assertEqual(payload["customer_country"], "GR")
            self.assertEqual(payload["customer_tax_registration_number"], "123456789")
            self.assertNotIn("operation_country", payload)

    def test_activity_receipts_cannot_submit_inside_an_outer_transaction(self):
        for mode in (OfferingMode.PACK, OfferingMode.SUBSCRIPTION):
            with self.subTest(mode=mode):
                entitlement = self.discounted_entitlement(mode=mode)
                cycle = None
                if mode == OfferingMode.SUBSCRIPTION:
                    cycle = entitlement.subscription_cycles.create(
                        provider_cycle_id="durable-cycle",
                        status=SubscriptionCycleStatus.PAID,
                        amount_eur=entitlement.total_price_eur,
                        provider_capture_id="cycle-capture",
                        billing_customer_snapshot=entitlement.billing_customer_snapshot,
                    )
                client = RecordingFiscalClient()
                target = cycle or entitlement
                with patch.object(
                    client, "create_sales_document", side_effect=SystemExit
                ) as submit:
                    with transaction.atomic():
                        with self.assertRaisesMessage(
                            RuntimeError, "durable atomic block cannot be nested"
                        ):
                            issue_activity_document(entitlement, cycle=cycle, client=client)
                    submit.assert_not_called()
                    target.refresh_from_db()
                    self.assertEqual(target.document_error, "")

    def test_unpaid_pack_cannot_generate_a_fiscal_document(self):
        offering = create_offering()
        entitlement = offering.entitlements.create(
            customer=self.customer,
            pet=self.pet,
            status=EntitlementStatus.PENDING,
            item_name_snapshot=offering.catalog_item.name,
            unit_price_eur_snapshot=offering.price_eur,
            merchant_reference="unpaid-pack",
        )

        with self.assertRaisesMessage(ValueError, "no confirmed payment capture"):
            issue_activity_document(entitlement, client=RecordingFiscalClient())

        entitlement.refresh_from_db()
        self.assertEqual(entitlement.document_status, BookingDocumentStatus.FAILED)

    @patch("activities.services.billing.issue_activity_document_safely")
    def test_paid_pack_and_one_off_keep_the_capture_identity_after_a_fiscal_outage(self, issue):
        for mode in (OfferingMode.PACK, OfferingMode.ONE_OFF):
            with self.subTest(mode=mode):
                self.customer.user.first_name = "Original"
                self.customer.user.save(update_fields=("first_name",))
                self.customer.tax_number = "123456789"
                self.customer.save(update_fields=("tax_number",))
                entitlement = create_entitlement(
                    customer=self.customer,
                    pet=self.pet,
                    offering=create_offering(mode=mode, remote_id=f"fiscal-{mode}"),
                    actor=self.customer.user,
                    client=FakePurchaseClient(),
                )
                process_activity_notification(
                    {
                        "id": "payment-1",
                        "key": entitlement.merchant_reference,
                        "type": "capture",
                        "status": "success",
                    },
                    client=FakePackNotificationClient(entitlement),
                )
                client = RecordingFiscalClient()
                with patch.object(
                    client, "find_sales_document", side_effect=RuntimeError("offline")
                ):
                    with self.assertRaises(RuntimeError):
                        issue_activity_document(entitlement, client=client)
                self.customer.user.first_name = "Later"
                self.customer.user.save(update_fields=("first_name",))
                self.customer.tax_number = "987654321"
                self.customer.save(update_fields=("tax_number",))

                issue_activity_document(entitlement, client=client)

                self.assertEqual(client.created[0]["customer_business_name"], "Original Customer")
                self.assertEqual(client.created[0]["customer_tax_registration_number"], "123456789")

    @patch("activities.services.billing.issue_activity_document_safely")
    def test_new_subscription_cycle_keeps_its_own_fiscal_customer(self, issue):
        self.customer.user.first_name = "First"
        self.customer.user.save(update_fields=("first_name",))
        entitlement = create_entitlement(
            customer=self.customer,
            pet=self.pet,
            offering=create_offering(mode=OfferingMode.SUBSCRIPTION),
            actor=self.customer.user,
            client=FakePurchaseClient(),
        )
        client = FakeSubscriptionNotificationClient(entitlement)
        event = {
            "id": "subscription-1",
            "key": entitlement.merchant_reference,
            "type": "subscription_capture",
            "status": "success",
        }
        process_activity_notification(event, client=client)
        self.customer.user.first_name = "Second"
        self.customer.user.save(update_fields=("first_name",))
        self.customer.tax_number = "245716351"
        self.customer.save(update_fields=("tax_number",))
        renewal = client.get_subscription("subscription-1")
        renewal["message"]["transactions"][0]["capture"]["id"] = "subscription-capture-2"
        with patch.object(client, "get_subscription", return_value=renewal):
            process_activity_notification({**event, "date": "renewal"}, client=client)
        self.customer.user.first_name = "Latest"
        self.customer.user.save(update_fields=("first_name",))

        fiscal = RecordingFiscalClient()
        for cycle in entitlement.subscription_cycles.order_by("pk"):
            issue_activity_document(entitlement, cycle=cycle, client=fiscal)

        self.assertEqual(
            [
                (record["customer_business_name"], record["customer_tax_registration_number"])
                for record in fiscal.created
            ],
            [("First Customer", "123456789"), ("Second Customer", "245716351")],
        )

    def test_legacy_paid_activity_without_an_original_receipt_requires_review(self):
        entitlement = self.discounted_entitlement(mode=OfferingMode.PACK)
        entitlement.billing_customer_snapshot = {}
        entitlement.save(update_fields=("billing_customer_snapshot",))
        fiscal = RecordingFiscalClient()
        with self.assertRaises(HistoricalBillingReview):
            issue_activity_document(entitlement, client=fiscal)
        entitlement.refresh_from_db()
        self.assertEqual(entitlement.billing_customer_snapshot, {})
        self.assertIn("manual review", entitlement.document_error)
        self.assertEqual(fiscal.created, [])

    def test_cycle_with_a_different_amount_cannot_generate_a_fiscal_document(self):
        entitlement = self.discounted_entitlement(mode=OfferingMode.SUBSCRIPTION)
        cycle = SubscriptionCycle.objects.create(
            entitlement=entitlement,
            provider_cycle_id="wrong-amount-cycle",
            status=SubscriptionCycleStatus.PAID,
            amount_eur=Decimal("49.90"),
            provider_capture_id="wrong-amount-capture",
        )

        with self.assertRaisesMessage(ValueError, "does not match the contract price"):
            issue_activity_document(
                entitlement,
                cycle=cycle,
                client=RecordingFiscalClient(),
            )

    def test_pack_credit_preserves_original_tax_identity_and_exact_refund(self):
        entitlement = self.discounted_entitlement(mode=OfferingMode.PACK)
        entitlement.tax_code_snapshot = "RED"
        entitlement.save(update_fields=("tax_code_snapshot",))
        client = RecordingFiscalClient()
        document_id = issue_activity_document(entitlement, client=client)
        self.customer.tax_number = "987654321"
        self.customer.save(update_fields=("tax_number",))
        refund = EntitlementRefund.objects.create(
            entitlement=entitlement,
            amount_eur=Decimal("0.01"),
            status=RefundStatus.REFUNDED,
            refund_reference="pack-refund",
            refunded_at=timezone.now(),
        )

        issue_entitlement_refund_credit_note(refund, client=client)

        payload = client.created[-1]
        self.assertEqual(
            payload["parent_document_reference"], client.documents[document_id]["document_no"]
        )
        self.assertEqual(payload["customer_tax_registration_number"], "123456789")
        self.assertEqual(payload["lines"][0]["unit_price"], 49.90)
        self.assertEqual(payload["lines"][0]["tax_code"], "RED")
        self.assertEqual(total_fiscal_lines(payload["lines"]), Decimal("0.01"))

    def test_subscription_credit_matches_the_confirmed_amount(self):
        entitlement = self.discounted_entitlement(mode=OfferingMode.SUBSCRIPTION)
        cycle = SubscriptionCycle.objects.create(
            entitlement=entitlement,
            provider_cycle_id="subscription-credit-cycle",
            status=SubscriptionCycleStatus.PAID,
            provider_capture_id="subscription-credit-capture",
            amount_eur=Decimal("44.91"),
            refund_amount_eur=Decimal("26.35"),
            refund_status=RefundStatus.REFUNDED,
            refunded_at=timezone.now(),
            billing_customer_snapshot=snapshot_billing_customer(self.customer.pk),
        )
        client = RecordingFiscalClient()
        issue_activity_document(entitlement, cycle=cycle, client=client)

        issue_activity_credit_note(cycle, client=client)

        payload = client.created[-1]
        self.assertEqual(total_fiscal_lines(payload["lines"]), Decimal("26.35"))
        self.assertEqual(payload["lines"][0]["unit_price"], 49.90)

    def test_activity_sale_and_credit_can_use_the_final_consumer_representation(self):
        entitlement = self.discounted_entitlement(mode=OfferingMode.PACK)
        entitlement.billing_customer_snapshot["tax_number"] = ""
        entitlement.save(update_fields=("billing_customer_snapshot",))
        original_item = entitlement.offering.catalog_item
        original_item.sync_status = CatalogSyncStatus.PENDING
        original_item.save(update_fields=("sync_status",))
        client = RecordingFiscalClient()
        client.final_consumer_id = "generic-remote-customer"

        original_id = issue_activity_document(entitlement, client=client)
        refund = EntitlementRefund.objects.create(
            entitlement=entitlement,
            amount_eur=Decimal("10.00"),
            status=RefundStatus.REFUNDED,
            refund_reference="generic-consumer-pack-refund",
            refunded_at=timezone.now(),
        )
        issue_entitlement_refund_credit_note(refund, client=client)

        sale, credit = client.created
        for payload in client.created:
            self.assertNotIn("customer_tax_registration_number", payload)
            self.assertEqual(payload["lines"][0]["item_type"], original_item.toconline_type)
            self.assertNotIn("item_id", payload["lines"][0])
            self.assertNotIn("item_code", payload["lines"][0])
        self.assertNotIn("customer_id", sale)
        self.assertEqual(credit["customer_id"], client.final_consumer_id)
        self.assertEqual(credit["customer_business_name"], sale["customer_business_name"])
        self.assertEqual(
            credit["parent_document_reference"], client.documents[original_id]["document_no"]
        )

    def test_credit_note_claim_survives_worker_exit_and_recovers_pack_and_cycle(self):
        for mode in (OfferingMode.PACK, OfferingMode.SUBSCRIPTION):
            with self.subTest(mode=mode):
                entitlement = self.discounted_entitlement(mode=mode)
                fiscal = RecordingFiscalClient()
                if mode == OfferingMode.PACK:
                    target = entitlement.refunds.create(
                        amount_eur=Decimal("10.00"),
                        status=RefundStatus.REFUNDED,
                        refund_reference="recover-pack-credit",
                        refunded_at=timezone.now(),
                        reason="Partial",
                    )
                    sale_id = issue_activity_document(entitlement, client=fiscal)
                    reference = activity_refund_reference(target)
                    issue = issue_entitlement_refund_credit_note
                else:
                    target = entitlement.subscription_cycles.create(
                        provider_cycle_id="recover-credit-cycle",
                        status=SubscriptionCycleStatus.PAID,
                        provider_capture_id="capture-for-credit",
                        amount_eur=Decimal("44.91"),
                        refund_amount_eur=Decimal("10.00"),
                        refund_status=RefundStatus.REFUNDED,
                        refunded_at=timezone.now(),
                        billing_customer_snapshot=entitlement.billing_customer_snapshot,
                    )
                    sale_id = issue_activity_document(entitlement, cycle=target, client=fiscal)
                    reference = activity_cycle_credit_reference(target)
                    issue = issue_activity_credit_note
                with patch.object(
                    fiscal, "create_sales_document", side_effect=SystemExit
                ) as submit:
                    with self.assertRaises(SystemExit):
                        issue(target, client=fiscal)
                    self.assertTrue(
                        CreditNoteSubmission.objects.filter(reference=reference).exists()
                    )
                    with self.assertRaises(FiscalSubmissionUncertain):
                        issue(target, client=fiscal)
                    original = fiscal.documents[sale_id]
                    original["lines"][0]["tax_percentage"] = 23
                    fiscal.documents["recovered-credit"] = remote_fiscal_document(
                        "recovered-credit",
                        reference,
                        Decimal("10.00"),
                        document_type="NC",
                        parent_reference=original["document_no"],
                        customer_id=original["customer_id"],
                        customer_name=original["customer_business_name"],
                        lines=submit.call_args.kwargs["lines"],
                    )
                    recovered = fiscal.documents["recovered-credit"]
                    recovered["lines"][0]["tax_code"] = "ISE"
                    with self.assertRaisesMessage(
                        TocOnlineGatewayError, "lines could not be verified"
                    ):
                        issue(target, client=fiscal)
                    recovered["lines"][0]["tax_code"] = "NOR"
                    recovered["lines"][0]["tax_percentage"] = 13
                    with self.assertRaisesMessage(
                        TocOnlineGatewayError, "lines could not be verified"
                    ):
                        issue(target, client=fiscal)
                    recovered["lines"][0]["tax_percentage"] = 23
                    self.assertEqual(issue(target, client=fiscal), "recovered-credit")
                    submit.assert_called_once()
                target.refresh_from_db()
                self.assertEqual(target.toconline_amend_document_id, "recovered-credit")

    def test_receipt_keeps_the_fiscal_item_sold_before_a_catalog_revision(self):
        entitlement = self.discounted_entitlement(mode=OfferingMode.PACK)
        original_item = entitlement.offering.catalog_item
        successor = CatalogItem.objects.create(
            name="New item",
            origin=CatalogItemOrigin.WEBSITE,
            toconline_type=original_item.toconline_type,
            item_code="OC-S-NEW",
            toconline_id="remote-successor",
            unit_price_eur=Decimal("70.00"),
            tax_code="ISE",
            sync_status=CatalogSyncStatus.SYNCED,
            supersedes=original_item,
        )
        offer = entitlement.offering.catalog_offer
        offer.catalog_item = successor
        offer.save(update_fields=("catalog_item",))
        client = RecordingFiscalClient()

        issue_activity_document(entitlement, client=client)

        line = client.created[0]["lines"][0]
        self.assertEqual(line["item_id"], original_item.toconline_id)
        self.assertEqual(line["tax_code"], original_item.tax_code)
        self.assertEqual(total_fiscal_lines([line]), Decimal("44.91"))
