from decimal import Decimal
from unittest.mock import patch

from django.db import transaction
from django.test import TestCase, TransactionTestCase
from django.utils import timezone

from accounts.models import CustomerSyncStatus
from discounts.models import DiscountType, Promotion, SaleChannel
from hotel.models import (
    BookingDocumentStatus,
    BookingRefund,
    BookingRefundStatus,
    BookingStatus,
    CatalogItemOrigin,
    CatalogSyncStatus,
    CreditNoteSubmission,
    PaymentAttempt,
    PaymentStatus,
)
from hotel.services.billing_identity import (
    HistoricalBillingReview,
    _binding_country,
    snapshot_billing_customer,
)
from hotel.services.invoicing import (
    booking_legacy_credit_reference,
    booking_refund_reference,
    issue_booking_credit_note,
    issue_booking_document,
    issue_booking_refund_credit_note,
)
from hotel.services.payments import _mark_payment_paid
from hotel.services.pricing import apply_promotion_to_booking
from hotel.tests.factories import (
    add_booking_extra,
    create_account,
    create_booking,
    create_catalog_item,
)
from hotel.tests.fiscal_fixtures import (
    RecordingFiscalClient,
    remote_fiscal_document,
    total_fiscal_lines,
)
from olhocao.integrations.toconline import (
    FISCAL_SUBMISSION_UNCERTAIN,
    FiscalSubmissionUncertain,
    TocOnlineGatewayError,
)


class FakeTocOnlineClient(RecordingFiscalClient):
    def __init__(self, *, existing=None, fail_create=False):
        super().__init__()
        self.fail_create = fail_create
        if existing:
            self.documents[existing["id"]] = existing

    def create_sales_document(self, **payload):
        if self.fail_create:
            raise RuntimeError("TOConline unavailable")
        return super().create_sales_document(**payload)


class BookingReceiptDurabilityTests(TransactionTestCase):
    def test_receipt_requires_a_durable_claim_before_submission(self):
        account = create_account()
        booking, _ = create_booking(account, status=BookingStatus.PAID)
        booking.billing_customer_snapshot = snapshot_billing_customer(account.pk)
        booking.save(update_fields=("billing_customer_snapshot",))
        booking.payment_attempts.create(
            merchant_reference="confirmed-durable-receipt",
            provider_payment_id="paid-single",
            provider_capture_id="paid-capture",
            amount_eur=booking.total_price_eur,
            status=PaymentStatus.PAID,
        )
        client = FakeTocOnlineClient()

        with patch.object(client, "create_sales_document", side_effect=SystemExit) as submit:
            with transaction.atomic():
                with self.assertRaisesMessage(
                    RuntimeError, "durable atomic block cannot be nested"
                ):
                    issue_booking_document(booking, client=client)
            submit.assert_not_called()
            booking.refresh_from_db()
            self.assertEqual(booking.document_error, "")

            with self.assertRaises(SystemExit):
                issue_booking_document(booking, client=client)
            booking.refresh_from_db()
            self.assertEqual(booking.document_error, FISCAL_SUBMISSION_UNCERTAIN)

            with self.assertRaises(FiscalSubmissionUncertain):
                issue_booking_document(booking, client=client)

        submit.assert_called_once()


class BookingDocumentTests(TestCase):
    def setUp(self):
        self.account = create_account()
        self.account.user.first_name = "Fiscal"
        self.account.user.last_name = "customer"
        self.account.user.save(update_fields=("first_name", "last_name"))
        self.booking, self.stay = create_booking(
            self.account,
            status=BookingStatus.PAID,
            duration=3,
        )
        add_booking_extra(self.stay, price="5.00", quantity=2)
        self.booking.billing_customer_snapshot = snapshot_billing_customer(self.account.pk)
        self.booking.save(update_fields=("billing_customer_snapshot",))
        PaymentAttempt.objects.create(
            booking=self.booking,
            merchant_reference="paid-booking",
            provider_payment_id="single-1",
            provider_capture_id="capture-1",
            amount_eur=Decimal("70.00"),
            status=PaymentStatus.PAID,
            payment_method="MBW",
        )

    def original_sale_client(self, booking=None):
        booking = booking or self.booking
        booking.toconline_sale_document_id = "sale-1"
        booking.save(update_fields=("toconline_sale_document_id",))
        sale = remote_fiscal_document(
            "sale-1",
            f"OLHOCAO-BOOKING-{booking.pk}",
            booking.total_price_eur,
        )
        sale["document_no"] = "FR 2026/1"
        return FakeTocOnlineClient(existing=sale)

    def equal_line_sale(self, price):
        item = create_catalog_item(remote_id="equal-lines", price=price)
        booking, stay = create_booking(
            self.account, status=BookingStatus.PAID, stay_item=item, duration=1
        )
        add_booking_extra(stay, price=price, quantity=1)
        payment = PaymentAttempt.objects.create(
            booking=booking,
            merchant_reference="equal-line-payment",
            provider_capture_id="valid-capture",
            amount_eur=booking.total_price_eur,
            status=PaymentStatus.PAID,
        )
        return booking, payment, self.original_sale_client(booking)

    def make_confirmed_refund(self, payment, amount, reference, **attributes):
        return BookingRefund.objects.create(
            payment_attempt=payment,
            amount_eur=Decimal(amount),
            status=BookingRefundStatus.REFUNDED,
            reason="Adjustment",
            refund_reference=reference,
            refunded_at=timezone.now(),
            **attributes,
        )

    def receipt_lines(self):
        extra = self.stay.services.get()
        return [
            {
                "item_type": "Service",
                "item_id": self.stay.toconline_item_id,
                "quantity": 3,
                "unit_price": 20,
                "tax_code": "NOR",
            },
            {
                "item_type": "Service",
                "item_id": extra.toconline_item_id,
                "quantity": 2,
                "unit_price": 5,
                "tax_code": "NOR",
            },
        ]

    def test_issues_final_invoice_receipt_with_snapshot_lines(self):
        client = FakeTocOnlineClient()

        document_id = issue_booking_document(self.booking, client=client)

        self.booking.refresh_from_db()
        payload = client.created[0]
        self.assertEqual(document_id, "document-1")
        self.assertEqual(payload["document_type"], "FR")
        self.assertTrue(payload["vat_included_prices"])
        self.assertEqual(payload["payment_mechanism"], "MB")
        self.assertEqual(payload["customer_tax_registration_number"], "123456789")
        self.assertEqual(payload["customer_country"], "PT")
        self.assertEqual(payload["external_reference"], f"OLHOCAO-BOOKING-{self.booking.pk}")
        self.assertEqual(len(payload["lines"]), 2)
        self.assertEqual(payload["lines"][0]["item_id"], "stay-1")
        self.assertEqual(payload["lines"][0]["quantity"], 3)
        self.assertEqual(payload["lines"][0]["unit_price"], 20.0)
        self.assertEqual(payload["lines"][1]["quantity"], 2)
        self.assertEqual(self.booking.document_status, BookingDocumentStatus.ISSUED)

    def test_foreign_booking_receipt_and_credit_preserve_fiscal_country(self):
        self.booking.billing_customer_snapshot.update(
            tax_number="DE123456789", customer_id="german-customer"
        )
        self.booking.save(update_fields=("billing_customer_snapshot",))
        client = FakeTocOnlineClient()
        client.customers["german-customer"] = {
            "id": "german-customer",
            "attributes": {
                "business_name": "Fiscal customer",
                "tax_registration_number": "123456789",
                "country_iso_alpha_2": "DE",
                "tax_country_region": "UE",
            },
        }

        receipt_id = issue_booking_document(self.booking, client=client)
        self.booking.refresh_from_db()
        self.assertEqual(self.booking.billing_customer_snapshot["customer_country"], "DE")
        self.assertEqual(client.created[0]["customer_id"], "german-customer")
        # A prefixed response for the same country still proves the transaction.
        client.documents[receipt_id]["customer_tax_registration_number"] = "DE123456789"
        issue_booking_credit_note(self.booking, Decimal("0.85"), client=client)

        for payload in client.created:
            self.assertEqual(payload["customer_country"], "DE")
            self.assertEqual(payload["customer_tax_registration_number"], "123456789")
            self.assertNotIn("operation_country", payload)

    def test_booking_receipt_preserves_region_of_verified_portuguese_customer(self):
        self.booking.billing_customer_snapshot["customer_id"] = "madeira-customer"
        self.booking.save(update_fields=("billing_customer_snapshot",))
        client = FakeTocOnlineClient()
        client.customers["madeira-customer"] = {
            "id": "madeira-customer",
            "attributes": {
                "business_name": "Fiscal customer",
                "tax_registration_number": "123456789",
                "country_iso_alpha_2": "PT-MA",
            },
        }

        issue_booking_document(self.booking, client=client)

        self.assertEqual(client.created[0]["customer_country"], "PT-MA")
        self.assertEqual(client.created[0]["customer_id"], "madeira-customer")

    def test_existing_receipt_with_conflicting_or_missing_foreign_country_stays_unlinked(self):
        self.booking.billing_customer_snapshot["tax_number"] = "DE123456789"
        self.booking.save(update_fields=("billing_customer_snapshot",))
        for country in ("PT", "FR", None):
            with self.subTest(country=country):
                receipt = remote_fiscal_document(
                    "other-country",
                    f"OLHOCAO-BOOKING-{self.booking.pk}",
                    self.booking.total_price_eur,
                    tax_number="DE123456789",
                    customer_country=country,
                )
                client = FakeTocOnlineClient(existing=receipt)
                with self.assertRaises(TocOnlineGatewayError):
                    issue_booking_document(self.booking, client=client)
                self.booking.refresh_from_db()
                self.assertFalse(self.booking.toconline_sale_document_id)
                self.assertEqual(client.created, [])

    def test_booking_capture_preserves_billing_details_through_a_provider_outage(self):
        booking, _ = create_booking(
            self.account, stay_item=self.stay.catalog_item, start_in_days=50
        )
        booking.billing_customer_snapshot = snapshot_billing_customer(self.account.pk)
        booking.save(update_fields=("billing_customer_snapshot",))
        payment = booking.payment_attempts.create(
            merchant_reference="outage-fiscal-capture",
            amount_eur=booking.total_price_eur,
        )
        _mark_payment_paid(
            payment, provider_payment_id="paid-single", provider_capture_id="paid-capture"
        )
        client = FakeTocOnlineClient()
        with patch.object(client, "find_sales_document", side_effect=RuntimeError("offline")):
            with self.assertRaises(RuntimeError):
                issue_booking_document(booking, client=client)
        self.account.user.first_name = "Different"
        self.account.user.save(update_fields=("first_name",))
        self.account.tax_number = "245716351"
        self.account.save(update_fields=("tax_number",))

        issue_booking_document(booking, client=client)

        self.assertEqual(client.created[0]["customer_business_name"], "Fiscal customer")
        self.assertEqual(client.created[0]["customer_tax_registration_number"], "123456789")

    def test_mismatched_external_customer_is_omitted_from_new_receipt(self):
        self.account.toconline_customer_id = "old-customer"
        self.account.toconline_sync_status = CustomerSyncStatus.SYNCED
        # A valid alternative NIF isolates a mismatched association from validation.
        self.account.tax_number = "245716351"
        self.account.save(
            update_fields=("toconline_customer_id", "toconline_sync_status", "tax_number")
        )
        self.booking.billing_customer_snapshot = snapshot_billing_customer(self.account.pk)
        self.booking.save(update_fields=("billing_customer_snapshot",))
        client = FakeTocOnlineClient()
        client.customers["old-customer"] = {
            "id": "old-customer",
            "attributes": {
                "business_name": "Fiscal customer",
                "tax_registration_number": "123456789",
            },
        }

        issue_booking_document(self.booking, client=client)

        self.assertNotIn("customer_id", client.created[0])
        self.assertEqual(client.created[0]["customer_tax_registration_number"], "245716351")

    def test_customer_binding_requires_matching_valid_or_truly_empty_tax_numbers(self):
        client = FakeTocOnlineClient()
        for local, remote, matches in (
            ("", "999999990", False),
            ("999999990", "garbage", False),
            ("garbage", "garbage", False),
            ("", "", True),
            ("PT 123.456-789", "123 456 789", True),
        ):
            with self.subTest(local=local, remote=remote):
                client.customers["verified"] = {
                    "id": "verified",
                    "attributes": {
                        "business_name": "Fiscal customer",
                        "tax_registration_number": remote,
                    },
                }
                snapshot = {"name": "Fiscal customer", "tax_number": local}
                self.assertEqual(
                    _binding_country(client, "verified", snapshot) is not None,
                    matches,
                )

    def test_sale_without_a_nif_does_not_inherit_the_generic_consumer_binding(self):
        self.booking.billing_customer_snapshot = {
            "name": "Fiscal customer",
            "tax_number": "",
            "customer_id": "generic",
        }
        self.booking.save(update_fields=("billing_customer_snapshot",))
        client = FakeTocOnlineClient()
        client.final_consumer_id = "generic"
        client.customers["generic"] = {
            "id": "generic",
            "attributes": {
                "business_name": "Fiscal customer",
                "tax_registration_number": "999999990",
            },
        }

        issue_booking_document(self.booking, client=client)

        self.assertNotIn("customer_id", client.created[0])
        self.assertNotIn("customer_tax_registration_number", client.created[0])

    def test_existing_final_consumer_sale_recovers_without_a_fiscal_customer_binding(self):
        self.booking.billing_customer_snapshot = {}
        self.booking.save(update_fields=("billing_customer_snapshot",))
        client = FakeTocOnlineClient(
            existing=remote_fiscal_document(
                "existing-consumer-fr",
                f"OLHOCAO-BOOKING-{self.booking.pk}",
                self.booking.total_price_eur,
                tax_number="999999990",
                customer_id="final-consumer",
                lines=self.receipt_lines(),
            )
        )

        document_id = issue_booking_document(self.booking, client=client)

        self.assertEqual(document_id, "existing-consumer-fr")
        self.booking.refresh_from_db()
        self.assertEqual(self.booking.billing_customer_snapshot["tax_number"], "")
        self.assertEqual(
            self.booking.billing_customer_snapshot["fiscal_customer_id"], "final-consumer"
        )
        self.assertNotIn("customer_id", self.booking.billing_customer_snapshot)
        self.assertEqual(client.created, [])

    def test_credit_against_final_consumer_receipt_uses_its_verified_document_identity(self):
        client = self.original_sale_client()
        self.booking.billing_customer_snapshot["tax_number"] = ""
        self.booking.save(update_fields=("billing_customer_snapshot",))
        client.documents["sale-1"].update(
            customer_tax_registration_number="999999990", customer_id="final-consumer"
        )
        client.final_consumer_id = "final-consumer"

        issue_booking_credit_note(self.booking, Decimal("0.85"), client=client)

        payload = client.created[0]
        self.assertNotIn("customer_tax_registration_number", payload)
        self.assertEqual(payload["customer_id"], "final-consumer")
        self.assertEqual(payload["customer_business_name"], "Fiscal customer")
        self.assertEqual(payload["parent_document_reference"], "FR 2026/1")

    def test_foreign_document_cannot_use_portuguese_generic_number_for_anonymous_sale(self):
        self.booking.billing_customer_snapshot["tax_number"] = ""
        self.booking.save(update_fields=("billing_customer_snapshot",))
        client = FakeTocOnlineClient(
            existing=remote_fiscal_document(
                "foreign-generic",
                f"OLHOCAO-BOOKING-{self.booking.pk}",
                self.booking.total_price_eur,
                tax_number="999999990",
                customer_country="DE",
            )
        )

        with self.assertRaises(TocOnlineGatewayError):
            issue_booking_document(self.booking, client=client)

        self.assertEqual(client.created, [])

    def test_invalid_frozen_nif_requires_review_after_payment_without_provider_write(self):
        self.booking.billing_customer_snapshot["tax_number"] = "999999990"
        self.booking.save(update_fields=("billing_customer_snapshot",))
        client = FakeTocOnlineClient()

        with self.assertRaises(HistoricalBillingReview):
            issue_booking_document(self.booking, client=client)

        self.booking.refresh_from_db()
        self.assertEqual(self.booking.status, BookingStatus.PAID)
        self.assertIn("manual review", self.booking.document_error)
        self.assertEqual(client.created, [])

    def test_captured_legacy_link_does_not_inherit_the_current_profile(self):
        booking, _ = create_booking(
            self.account, stay_item=self.stay.catalog_item, start_in_days=60
        )
        payment = booking.payment_attempts.create(
            merchant_reference="legacy-fiscal-capture", amount_eur=booking.total_price_eur
        )
        self.account.tax_number = "999999990"
        self.account.billing_phone = "1"
        self.account.save(update_fields=("tax_number", "billing_phone"))

        _mark_payment_paid(
            payment, provider_payment_id="legacy-single", provider_capture_id="legacy-capture"
        )

        booking.refresh_from_db()
        self.assertEqual(booking.status, BookingStatus.PAID)
        self.assertEqual(booking.billing_customer_snapshot, {})

    def test_receipt_recovery_does_not_inherit_a_tax_number_added_after_checkout(self):
        self.booking.billing_customer_snapshot = {
            "name": "Fiscal customer",
            "tax_number": "",
            "customer_id": "",
        }
        self.booking.save(update_fields=("billing_customer_snapshot",))
        client = FakeTocOnlineClient(
            existing=remote_fiscal_document(
                "external-receipt",
                f"OLHOCAO-BOOKING-{self.booking.pk}",
                self.booking.total_price_eur,
                tax_number="245716351",
            )
        )

        with self.assertRaises(TocOnlineGatewayError):
            issue_booking_document(self.booking, client=client)
        self.booking.refresh_from_db()
        self.assertEqual(self.booking.toconline_sale_document_id, "")
        self.assertEqual(client.created, [])

    def test_receipt_recovery_checks_the_verified_customer_used_at_submission(self):
        self.account.toconline_customer_id = "verified-customer"
        self.account.toconline_sync_status = CustomerSyncStatus.SYNCED
        self.account.save(update_fields=("toconline_customer_id", "toconline_sync_status"))
        self.booking.billing_customer_snapshot = snapshot_billing_customer(self.account.pk)
        self.booking.save(update_fields=("billing_customer_snapshot",))
        client = FakeTocOnlineClient()
        client.customers["verified-customer"] = {
            "id": "verified-customer",
            "attributes": {
                "business_name": "Fiscal customer",
                "tax_registration_number": "123456789",
            },
        }
        submit = client.create_sales_document

        def malformed_response(**payload):
            submit(**payload)
            raise RuntimeError("no response")

        with patch.object(client, "create_sales_document", side_effect=malformed_response):
            with self.assertRaises(FiscalSubmissionUncertain):
                issue_booking_document(self.booking, client=client)
        self.booking.refresh_from_db()
        self.assertEqual(
            self.booking.billing_customer_snapshot["fiscal_customer_id"], "verified-customer"
        )
        generated = client.documents["document-1"]
        generated["customer_id"] = "unrelated-customer"
        with self.assertRaises(TocOnlineGatewayError):
            issue_booking_document(self.booking, client=client)
        generated["customer_id"] = "verified-customer"
        self.assertEqual(issue_booking_document(self.booking, client=client), "document-1")
        self.assertEqual(len(client.created), 1)

    def test_legacy_paid_booking_without_original_receipt_requires_manual_review(self):
        self.booking.billing_customer_snapshot = {}
        self.booking.save(update_fields=("billing_customer_snapshot",))
        client = FakeTocOnlineClient()
        with self.assertRaises(HistoricalBillingReview):
            issue_booking_document(self.booking, client=client)
        self.booking.refresh_from_db()
        self.assertEqual(self.booking.billing_customer_snapshot, {})
        self.assertIn("manual review", self.booking.document_error)
        self.assertEqual(client.created, [])

    def test_external_reference_reconciliation_prevents_duplicate_document(self):
        client = FakeTocOnlineClient(
            existing=remote_fiscal_document(
                "existing-document",
                f"OLHOCAO-BOOKING-{self.booking.pk}",
                Decimal("70.00"),
                lines=self.receipt_lines(),
            )
        )

        first = issue_booking_document(self.booking, client=client)
        second = issue_booking_document(self.booking, client=client)

        self.assertEqual(first, "existing-document")
        self.assertEqual(second, "existing-document")
        self.assertEqual(client.created, [])

    def test_receipt_recovery_checks_vat_item_quantity_and_individual_amounts(self):
        extra = self.stay.services.get()
        extra.tax_code_snapshot = "INT"
        extra.save(update_fields=("tax_code_snapshot",))
        lines = self.receipt_lines()
        lines[1]["tax_code"] = "INT"
        reference = f"OLHOCAO-BOOKING-{self.booking.pk}"
        client = FakeTocOnlineClient()
        for variant in ("vat", "item", "quantity", "line amount", "exclusive prices", "no lines"):
            with self.subTest(variant=variant):
                document = remote_fiscal_document(
                    "existing-document", reference, Decimal("70.00"), lines=lines
                )
                first, second = document["lines"]
                if variant == "vat":
                    first["tax_code"] = second["tax_code"] = "ISE"
                elif variant == "item":
                    first["item_id"] = "unrelated-item"
                elif variant == "quantity":
                    first.update(quantity=6, unit_price=10)
                elif variant == "line amount":
                    first.update(amount="57.00", settlement_expression="5")
                    second.update(amount="13.00", unit_price=6.5)
                elif variant == "exclusive prices":
                    document["vat_included_prices"] = False
                else:
                    document.pop("lines")
                client.documents["existing-document"] = document
                with self.assertRaisesMessage(TocOnlineGatewayError, "lines could not be verified"):
                    issue_booking_document(self.booking, client=client)
                self.booking.refresh_from_db()
                self.assertEqual(self.booking.toconline_sale_document_id, "")
                self.assertIn("lines could not be verified", self.booking.document_error)
                self.assertEqual(client.created, [])

    def test_receipt_can_reconcile_free_form_lines_after_catalog_item_sync(self):
        lines = self.receipt_lines()
        for line in lines:
            line["item_id"] = None
            line["description"] = "Historical description before renaming"
        for booked_item in (self.stay, self.stay.services.get()):
            booked_item.tax_code_snapshot = "NOR"
            booked_item.item_code_snapshot = booked_item.catalog_item.item_code
            booked_item.save(update_fields=("tax_code_snapshot", "item_code_snapshot"))
        self.stay.catalog_item.sync_status = CatalogSyncStatus.PENDING
        self.stay.catalog_item.save(update_fields=("sync_status",))
        client = FakeTocOnlineClient(
            existing=remote_fiscal_document(
                "existing-with-free-form-lines",
                f"OLHOCAO-BOOKING-{self.booking.pk}",
                Decimal("70.00"),
                lines=lines,
            )
        )

        self.assertEqual(
            issue_booking_document(self.booking, client=client), "existing-with-free-form-lines"
        )
        self.assertEqual(client.created, [])

    def test_receipt_with_wrong_lines_after_post_keeps_its_submission_claim(self):
        self.stay.tax_code_snapshot = "NOR"
        self.stay.save(update_fields=("tax_code_snapshot",))
        client = FakeTocOnlineClient()
        create = client.create_sales_document

        def incorrect_receipt(**payload):
            creation = create(**payload)
            client.documents[creation["id"]]["lines"][0]["tax_code"] = "ISE"
            return creation

        with patch.object(client, "create_sales_document", side_effect=incorrect_receipt) as submit:
            with self.assertRaises(FiscalSubmissionUncertain):
                issue_booking_document(self.booking, client=client)
            with self.assertRaisesMessage(TocOnlineGatewayError, "lines could not be verified"):
                issue_booking_document(self.booking, client=client)
            self.booking.refresh_from_db()
            self.assertEqual(self.booking.toconline_sale_document_id, "")
            self.assertEqual(self.booking.document_error, FISCAL_SUBMISSION_UNCERTAIN)
            submit.assert_called_once()

    def test_fiscal_failure_does_not_change_paid_booking(self):
        client = FakeTocOnlineClient(fail_create=True)

        with self.assertRaises(RuntimeError):
            issue_booking_document(self.booking, client=client)

        self.booking.refresh_from_db()
        self.assertEqual(self.booking.status, BookingStatus.PAID)
        self.assertEqual(self.booking.document_status, BookingDocumentStatus.FAILED)
        self.assertEqual(self.booking.document_error, FISCAL_SUBMISSION_UNCERTAIN)

    def test_inconclusive_submission_is_reconciled_without_creating_again(self):
        client = FakeTocOnlineClient(fail_create=True)
        with self.assertRaises(FiscalSubmissionUncertain):
            issue_booking_document(self.booking, client=client)
        client.fail_create = False

        with self.assertRaises(FiscalSubmissionUncertain):
            issue_booking_document(self.booking, client=client)

        self.assertEqual(client.created, [])
        client.documents["original"] = remote_fiscal_document(
            "original",
            f"OLHOCAO-BOOKING-{self.booking.pk}",
            Decimal("70.00"),
            lines=self.receipt_lines(),
        )
        self.assertEqual(issue_booking_document(self.booking, client=client), "original")

    def test_only_the_claimant_submits_while_a_receipt_is_in_flight(self):
        client = FakeTocOnlineClient()
        create = client.create_sales_document

        def submit(**payload):
            self.booking.refresh_from_db()
            self.assertEqual(self.booking.document_error, FISCAL_SUBMISSION_UNCERTAIN)
            with self.assertRaises(FiscalSubmissionUncertain):
                issue_booking_document(self.booking, client=client)
            return create(**payload)

        with patch.object(client, "create_sales_document", side_effect=submit):
            self.assertEqual(issue_booking_document(self.booking, client=client), "document-1")

        self.booking.refresh_from_db()
        self.assertEqual(len(client.created), 1)
        self.assertEqual(self.booking.document_status, BookingDocumentStatus.ISSUED)
        self.assertEqual(self.booking.document_error, "")

    def test_existing_invoice_with_wrong_identity_is_never_replaced_or_associated(self):
        reference = f"OLHOCAO-BOOKING-{self.booking.pk}"
        client = FakeTocOnlineClient()
        for field, value in (
            ("document_type", "NC"),
            ("status", 0),
            ("status", 4),
            ("gross_total", "70.01"),
            ("currency_iso_code", "USD"),
            ("customer_tax_registration_number", "245716351"),
        ):
            with self.subTest(field=field):
                client.documents["unrelated"] = {
                    **remote_fiscal_document("unrelated", reference, Decimal("70.00")),
                    field: value,
                }
                with self.assertRaises(TocOnlineGatewayError):
                    issue_booking_document(self.booking, client=client)
        self.booking.refresh_from_db()
        self.assertEqual(self.booking.toconline_sale_document_id, "")
        self.assertEqual(client.created, [])
        self.assertNotIn("245716351", self.booking.document_error)

    def test_document_can_be_issued_before_catalog_item_is_published(self):
        item = self.stay.catalog_item
        item.origin = CatalogItemOrigin.WEBSITE
        item.toconline_id = None
        item.sync_status = CatalogSyncStatus.PENDING
        item.save(update_fields=("origin", "toconline_id", "sync_status"))
        self.stay.toconline_item_id = ""
        self.stay.item_code_snapshot = item.item_code
        self.stay.tax_code_snapshot = "NOR"
        self.stay.save(
            update_fields=(
                "toconline_item_id",
                "item_code_snapshot",
                "tax_code_snapshot",
            )
        )
        client = FakeTocOnlineClient()

        issue_booking_document(self.booking, client=client)

        line = client.created[0]["lines"][0]
        self.assertNotIn("item_id", line)
        self.assertNotIn("item_code", line)
        self.assertEqual(line["item_type"], self.stay.toconline_item_type)
        self.assertEqual(line["tax_code"], "NOR")
        self.assertEqual(line["description"], "Hotel (Rex)")

    def test_receipt_never_points_to_a_replacement_remote_catalog_id(self):
        item = self.stay.catalog_item
        item.toconline_id = "reassigned-item-id"
        item.save(update_fields=("toconline_id",))
        self.stay.tax_code_snapshot = "NOR"
        self.stay.save(update_fields=("tax_code_snapshot",))
        client = FakeTocOnlineClient()

        issue_booking_document(self.booking, client=client)

        line = client.created[0]["lines"][0]
        self.assertEqual(line["item_type"], self.stay.toconline_item_type)
        self.assertNotIn("item_id", line)
        self.assertNotIn("item_code", line)

    def test_unpaid_booking_cannot_generate_a_fiscal_document(self):
        unpaid_booking, _stay = create_booking(
            self.account,
            stay_item=create_catalog_item(remote_id="unpaid-invoice-stay"),
        )

        with self.assertRaisesMessage(ValueError, "no confirmed payment capture"):
            issue_booking_document(unpaid_booking, client=FakeTocOnlineClient())

        unpaid_booking.refresh_from_db()
        self.assertEqual(unpaid_booking.document_status, BookingDocumentStatus.FAILED)

    def test_complimentary_booking_cannot_generate_a_payment_document(self):
        free_booking, _stay = create_booking(
            self.account,
            stay_item=create_catalog_item(remote_id="free-invoice-stay"),
        )
        free_booking.discount_amount_eur_snapshot = free_booking.gross_total_price_eur
        free_booking.status = BookingStatus.COMPLIMENTARY
        free_booking.save(update_fields=("discount_amount_eur_snapshot", "status", "updated_at"))

        with self.assertRaisesMessage(ValueError, "complimentary booking"):
            issue_booking_document(free_booking, client=FakeTocOnlineClient())

    def test_credit_note_uses_original_document_and_percentage_discount(self):
        client = self.original_sale_client()

        document_id = issue_booking_credit_note(
            self.booking,
            Decimal("0.85"),
            client=client,
        )

        self.booking.refresh_from_db()
        payload = client.created[0]
        self.assertEqual(document_id, "document-1")
        self.assertEqual(payload["document_type"], "NC")
        self.assertEqual(payload["parent_document_reference"], "FR 2026/1")
        self.assertEqual(payload["lines"][0]["unit_price"], 20.0)
        self.assertEqual(payload["lines"][0]["settlement_expression"], "15")
        self.assertEqual(self.booking.toconline_amend_document_id, "document-1")

    def test_interrupted_legacy_credit_does_not_send_another_provider_request(self):
        fiscal = self.original_sale_client()
        with patch.object(fiscal, "create_sales_document", side_effect=SystemExit) as submit:
            with self.assertRaises(SystemExit):
                issue_booking_credit_note(self.booking, Decimal("0.85"), client=fiscal)
            claim = CreditNoteSubmission.objects.get(
                reference=booking_legacy_credit_reference(self.booking)
            )
            self.assertEqual(claim.original_document_id, "sale-1")
            with self.assertRaises(FiscalSubmissionUncertain):
                issue_booking_credit_note(self.booking, Decimal("0.85"), client=fiscal)
            submit.assert_called_once()

    def test_in_flight_partial_credits_reserve_their_line_cents_before_others_submit(self):
        booking, payment, fiscal = self.equal_line_sale("20.00")
        first = self.make_confirmed_refund(payment, "0.01", "reserve-first-cent")
        second = self.make_confirmed_refund(payment, "39.99", "reserve-remaining-cents")
        submit = fiscal.create_sales_document

        def reenter(**payload):
            if payload["external_reference"] == booking_refund_reference(first):
                issue_booking_refund_credit_note(second, client=fiscal)
                raise SystemExit
            return submit(**payload)

        with patch.object(fiscal, "create_sales_document", side_effect=reenter) as provider:
            with self.assertRaises(SystemExit):
                issue_booking_refund_credit_note(first, client=fiscal)
            with self.assertRaises(FiscalSubmissionUncertain):
                issue_booking_refund_credit_note(first, client=fiscal)
            self.assertEqual(provider.call_count, 2)

        claims = {
            entry.reference: entry.line_credits_cents
            for entry in booking.credit_note_submissions.all()
        }
        penny, rest = (claims[booking_refund_reference(row)] for row in (first, second))
        self.assertEqual(sorted(penny.values()), [0, 1])
        self.assertEqual([penny[line] + rest[line] for line in penny], [2000, 2000])

    def test_original_sale_identifier_cannot_also_identify_a_credit_note(self):
        fiscal = self.original_sale_client()
        with patch.object(fiscal, "create_sales_document", return_value={"id": "sale-1"}) as submit:
            with self.assertRaises(FiscalSubmissionUncertain):
                issue_booking_credit_note(self.booking, Decimal("0.85"), client=fiscal)
            with self.assertRaises(FiscalSubmissionUncertain):
                issue_booking_credit_note(self.booking, Decimal("0.85"), client=fiscal)
            submit.assert_called_once()
        self.booking.refresh_from_db()
        self.assertEqual(self.booking.toconline_amend_document_id, "")

    def test_each_confirmed_partial_refund_gets_its_own_credit_note(self):
        client = self.original_sale_client()
        payment = self.booking.payment_attempts.get()
        refund = BookingRefund.objects.create(
            payment_attempt=payment,
            amount_eur=Decimal("35.00"),
            status=BookingRefundStatus.REFUNDED,
            reason="Customer-care adjustment",
            refund_reference="booking-refund-fiscal-document",
            provider_refund_id="provider-refund-fiscal",
            refunded_at=timezone.now(),
        )

        first = issue_booking_refund_credit_note(refund, client=client)
        second = issue_booking_refund_credit_note(refund, client=client)

        refund.refresh_from_db()
        self.assertEqual(first, "document-1")
        self.assertEqual(second, "document-1")
        self.assertEqual(len(client.created), 1)
        payload = client.created[0]
        self.assertEqual(payload["document_type"], "NC")
        self.assertEqual(payload["parent_document_reference"], "FR 2026/1")
        self.assertEqual(
            payload["external_reference"],
            f"OLHOCAO-BOOKING-REFUND-{refund.pk}",
        )
        self.assertEqual(payload["lines"][0]["settlement_expression"], "50")
        self.assertEqual(refund.toconline_amend_document_id, "document-1")

    def test_partial_credit_allocates_the_exact_total_to_equal_lines(self):
        _, payment, client = self.equal_line_sale("15.50")
        refund = self.make_confirmed_refund(payment, "26.35", "fractional-cents")

        issue_booking_refund_credit_note(refund, client=client)

        lines = client.created[0]["lines"]
        self.assertEqual(
            [total_fiscal_lines([line]) for line in lines], [Decimal("13.18"), Decimal("13.17")]
        )
        self.assertEqual([line["unit_price"] for line in lines], [15.50, 15.50])

    def test_successive_credits_preserve_line_balances_even_when_issued_out_of_order(self):
        _, payment, client = self.equal_line_sale("20.00")
        first = self.make_confirmed_refund(payment, "0.01", "fractional-first")
        second = self.make_confirmed_refund(payment, "39.99", "fractional-remainder")

        issue_booking_refund_credit_note(second, client=client)
        issue_booking_refund_credit_note(first, client=client)

        remainder, penny = (payload["lines"] for payload in client.created)
        self.assertEqual(
            [total_fiscal_lines([line]) for line in remainder], [Decimal("19.99"), Decimal("20.00")]
        )
        self.assertEqual(len(penny), 1)
        self.assertEqual(penny[0]["description"], remainder[0]["description"])
        self.assertEqual(total_fiscal_lines(penny), Decimal("0.01"))

    def test_partial_credit_is_weighted_by_lines_after_discounts(self):
        booking, payment, _ = self.equal_line_sale("20.00")
        stay = booking.stays.get()
        stay.discount_amount_eur_snapshot = Decimal("10.00")
        stay.save(update_fields=("discount_amount_eur_snapshot",))
        booking.discount_amount_eur_snapshot = Decimal("10.00")
        booking.save(update_fields=("discount_amount_eur_snapshot",))
        payment.amount_eur = Decimal("30.00")
        payment.save(update_fields=("amount_eur",))
        client = self.original_sale_client(booking)
        refund = self.make_confirmed_refund(payment, "15.00", "credit-after-line-discount")

        issue_booking_refund_credit_note(refund, client=client)

        lines = client.created[0]["lines"]
        self.assertEqual(
            [total_fiscal_lines([line]) for line in lines], [Decimal("5.00"), Decimal("10.00")]
        )
        self.assertEqual([line["quantity"] for line in lines], [1, 1])

    def test_earlier_credit_without_local_allocation_reconciles_using_remote_lines(self):
        booking, payment, client = self.equal_line_sale("20.00")
        earlier = self.make_confirmed_refund(
            payment, "20.00", "previous-credit", toconline_amend_document_id="old-credit"
        )
        document = remote_fiscal_document(
            "old-credit",
            f"OLHOCAO-BOOKING-REFUND-{earlier.pk}",
            Decimal("20.00"),
            document_type="NC",
            parent_reference="FR 2026/1",
        )
        stay = booking.stays.get()
        document["lines"] = [
            {
                "description": f"{stay.stay_name} ({stay.pet.name})",
                "quantity": 1,
                "item_id": stay.catalog_item.toconline_id,
                "tax_code": "NOR",
                "unit_price": 20,
            }
        ]
        stay.pet.name = "Renamed after the credit"
        stay.pet.save(update_fields=("name",))
        client.documents["old-credit"] = document
        refund = self.make_confirmed_refund(payment, "0.01", "remaining-credit")

        issue_booking_refund_credit_note(refund, client=client)

        lines = client.created[0]["lines"]
        self.assertEqual(len(lines), 1)
        self.assertTrue(lines[0]["description"].startswith("Walk"))
        self.assertEqual(total_fiscal_lines(lines), Decimal("0.01"))

    def test_settlement_precision_cannot_silently_change_paid_amount(self):
        from hotel.services.invoicing import settlement

        with self.assertRaisesMessage(ValueError, "settlement precision"):
            settlement(Decimal("1000000.00"), Decimal("0.01"))

    def test_long_booking_exact_receipt_and_credit_preserve_unit_price_quantity_and_vat(self):
        item = create_catalog_item(remote_id="long-stay", price="45.00")
        booking, stay = create_booking(
            self.account, stay_item=item, duration=280, status=BookingStatus.PAID
        )
        stay.tax_code_snapshot = "NOR"
        stay.discount_amount_eur_snapshot = Decimal("100.00")
        stay.save(update_fields=("tax_code_snapshot", "discount_amount_eur_snapshot"))
        booking.discount_amount_eur_snapshot = Decimal("100.00")
        booking.billing_customer_snapshot = snapshot_billing_customer(self.account.pk)
        booking.save(update_fields=("discount_amount_eur_snapshot", "billing_customer_snapshot"))
        payment = booking.payment_attempts.create(
            merchant_reference="long-stay-captured",
            provider_capture_id="long-stay-capture",
            amount_eur=Decimal("12500.00"),
            status=PaymentStatus.PAID,
        )
        client = FakeTocOnlineClient()

        receipt_id = issue_booking_document(booking, client=client)
        first = self.make_confirmed_refund(payment, "12499.99", "long-stay-partial")
        second = self.make_confirmed_refund(payment, "0.01", "long-stay-remainder")
        issue_booking_refund_credit_note(first, client=client)
        issue_booking_refund_credit_note(second, client=client)

        self.assertEqual(client.documents[receipt_id]["gross_total"], "12500.00")
        for payload, amount in zip(
            client.created, (Decimal("12500.00"), Decimal("12499.99"), Decimal("0.01")), strict=True
        ):
            lines = payload["lines"]
            self.assertEqual(sum(line["quantity"] for line in lines), 280)
            self.assertEqual(total_fiscal_lines(lines), amount)
            self.assertTrue(
                all(line["unit_price"] == 45 and line["tax_code"] == "NOR" for line in lines)
            )
            self.assertTrue(
                all(
                    len(line.get("settlement_expression", "").partition(".")[2]) <= 4
                    for line in lines
                )
            )

    def test_invoice_preserves_gross_line_prices_and_applies_promotion_discount(self):
        stay_item = create_catalog_item(remote_id="discounted-invoice-stay")
        booking, stay = create_booking(self.account, duration=2, stay_item=stay_item)
        extra = add_booking_extra(stay, price="5.00", quantity=2)
        promotion = Promotion.objects.create(
            code="INVOICE10",
            name="Invoice discount",
            discount_type=DiscountType.PERCENTAGE,
            value=Decimal("10"),
            eligible_sale_channels=[SaleChannel.DATE_RANGE, SaleChannel.ADD_ON],
        )
        apply_promotion_to_booking(booking, promotion.code, actor=self.account.user)
        booking.status = BookingStatus.PAID
        booking.billing_customer_snapshot = snapshot_billing_customer(self.account.pk)
        booking.save(update_fields=("status", "billing_customer_snapshot", "updated_at"))
        PaymentAttempt.objects.create(
            booking=booking,
            merchant_reference="discounted-paid-booking",
            provider_capture_id="discounted-capture",
            amount_eur=Decimal("45.00"),
            status=PaymentStatus.PAID,
            payment_method="CC",
        )
        client = FakeTocOnlineClient()

        issue_booking_document(booking, client=client)

        stay.refresh_from_db()
        extra.refresh_from_db()
        lines = client.created[0]["lines"]
        self.assertEqual(lines[0]["unit_price"], 20.0)
        self.assertEqual(lines[0]["settlement_expression"], "10")
        self.assertEqual(lines[1]["unit_price"], 5.0)
        self.assertEqual(lines[1]["settlement_expression"], "10")
        self.assertEqual(total_fiscal_lines(lines), Decimal("45.00"))
