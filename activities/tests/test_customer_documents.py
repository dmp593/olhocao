from decimal import Decimal
from unittest.mock import patch

from django.contrib.messages import get_messages
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import override
from requests import HTTPError, Response

from activities.models import EntitlementRefund, SubscriptionCycle
from activities.tests.factories import create_offering
from hotel.models import BookingRefund, BookingStatus, PaymentAttempt
from hotel.tests.factories import create_account, create_booking, create_pet
from hotel.tests.fiscal_fixtures import remote_fiscal_document


class CustomerDocumentsTests(TestCase):
    def setUp(self):
        self.customer = create_account(username="documents-owner")
        self.other = create_account(username="documents-other")
        self.staff = create_account(username="documents-staff", staff=True)
        self.pet = create_pet(self.customer, name="Luna")
        self.booking, _ = create_booking(self.customer, pet=self.pet, status=BookingStatus.PAID)
        self.booking.paid_at = timezone.now()
        self.booking.toconline_sale_document_id = "hotel-sale"
        self.booking.toconline_amend_document_id = "hotel-legacy-credit"
        self.booking.save()
        payment = PaymentAttempt.objects.create(
            booking=self.booking, merchant_reference="documents-payment", amount_eur=Decimal("20")
        )
        self.refund = BookingRefund.objects.create(
            payment_attempt=payment,
            amount_eur=Decimal("5"),
            status="refunded",
            reason="test",
            refund_reference="documents-refund",
            refunded_at=timezone.now(),
            toconline_amend_document_id="hotel-refund-credit",
        )
        offering = create_offering(remote_id="documents-offer")
        self.purchase = offering.entitlements.create(
            customer=self.customer,
            pet=self.pet,
            status="active",
            item_name_snapshot="Pack",
            unit_price_eur_snapshot=Decimal("20"),
            merchant_reference="documents-pack",
            paid_at=timezone.now(),
            toconline_sale_document_id="pack-sale",
        )
        self.purchase_refund = EntitlementRefund.objects.create(
            entitlement=self.purchase,
            amount_eur=Decimal("2"),
            status="refunded",
            reason="test",
            refund_reference="documents-pack-refund",
            refunded_at=timezone.now(),
            toconline_amend_document_id="pack-credit",
        )
        self.cycle = SubscriptionCycle.objects.create(
            entitlement=self.purchase,
            provider_cycle_id="documents-cycle",
            status="paid",
            amount_eur=Decimal("10"),
            toconline_sale_document_id="cycle-sale",
            toconline_amend_document_id="cycle-credit",
        )
        self.pending, _ = create_booking(
            self.customer,
            pet=self.pet,
            status=BookingStatus.PAID,
            stay_item=self.booking.stays.first().catalog_item,
        )
        self.pending.paid_at = timezone.now()
        self.pending.save()
        other_booking, _ = create_booking(
            self.other, status=BookingStatus.PAID, stay_item=self.booking.stays.first().catalog_item
        )
        other_booking.toconline_sale_document_id = "other-sale"
        other_booking.save()

    def remote_documents(self):
        booking_ref = f"OLHOCAO-BOOKING-{self.booking.pk}"
        purchase_ref = f"OLHOCAO-ACTIVITY-PURCHASE-{self.purchase.pk}"
        cycle_ref = f"OLHOCAO-ACTIVITY-CYCLE-{self.cycle.pk}"
        sales = [
            remote_fiscal_document("hotel-sale", booking_ref, self.booking.total_price_eur),
            remote_fiscal_document("pack-sale", purchase_ref, self.purchase.total_price_eur),
            remote_fiscal_document("cycle-sale", cycle_ref, self.cycle.amount_eur),
        ]
        credits = [
            remote_fiscal_document(
                "hotel-legacy-credit",
                f"{booking_ref}-REFUND",
                Decimal("5"),
                document_type="NC",
                parent_reference=sales[0]["document_no"],
            ),
            remote_fiscal_document(
                "hotel-refund-credit",
                f"OLHOCAO-BOOKING-REFUND-{self.refund.pk}",
                self.refund.amount_eur,
                document_type="NC",
                parent_reference=sales[0]["document_no"],
            ),
            remote_fiscal_document(
                "pack-credit",
                f"OLHOCAO-ACTIVITY-PURCHASE-REFUND-{self.purchase_refund.pk}",
                self.purchase_refund.amount_eur,
                document_type="NC",
                parent_reference=sales[1]["document_no"],
            ),
            remote_fiscal_document(
                "cycle-credit",
                f"{cycle_ref}-REFUND",
                Decimal("5"),
                document_type="NC",
                parent_reference=sales[2]["document_no"],
            ),
        ]
        return {document["id"]: document for document in sales + credits}

    def test_owner_sees_all_types_pending_and_no_duplicates(self):
        BookingRefund.objects.create(
            payment_attempt=self.refund.payment_attempt,
            amount_eur=Decimal("1"),
            status="refunded",
            reason="duplicate test",
            refund_reference="duplicate-document",
            refunded_at=timezone.now(),
            toconline_amend_document_id="hotel-legacy-credit",
        )
        self.client.force_login(self.customer.user)
        with override("pt"):
            response = self.client.get(reverse("activities:documents"), HTTP_ACCEPT_LANGUAGE="pt")
        self.assertEqual(response.status_code, 200)
        rows = response.context["documents"]
        self.assertEqual(len(rows), 8)
        self.assertEqual(sum(not row["url"] for row in rows), 1)
        self.assertContains(response, "Em emissão")
        self.assertContains(response, "Descarregar PDF", count=7)
        self.assertContains(response, "?download=1", count=7)
        self.assertContains(response, "Luna")
        self.assertNotContains(response, "other-sale")
        self.assertContains(response, reverse("hotel:booking_credit_pdf", args=[self.booking.pk]))
        self.assertContains(
            response, reverse("hotel:booking_refund_pdf", args=[self.booking.pk, self.refund.pk])
        )

    @patch("olhocao.integrations.toconline.toconline_gateway.get_sales_document")
    @patch(
        "olhocao.integrations.toconline.toconline_gateway.download_sales_document",
        return_value=b"%PDF-test",
    )
    def test_pdf_access_and_disposition(self, pdf, detail):
        detail.side_effect = self.remote_documents().__getitem__
        self.customer.tax_number = "987654321"
        self.customer.save(update_fields=("tax_number",))
        urls = [
            reverse("hotel:booking_pdf", args=[self.booking.pk]),
            reverse("hotel:booking_credit_pdf", args=[self.booking.pk]),
            reverse("hotel:booking_refund_pdf", args=[self.booking.pk, self.refund.pk]),
            reverse("activities:purchase_document_pdf", args=[self.purchase.pk]),
            reverse("activities:purchase_refund_document_pdf", args=[self.purchase_refund.pk]),
            reverse("activities:subscription_cycle_pdf", args=[self.cycle.pk]),
            reverse("activities:subscription_cycle_credit_pdf", args=[self.cycle.pk]),
        ]
        for user, expected in (
            (self.customer.user, 200),
            (self.other.user, 404),
            (self.staff.user, 200),
        ):
            self.client.force_login(user)
            for url in urls:
                with self.subTest(user=user, url=url):
                    response = self.client.get(url)
                    self.assertEqual(response.status_code, expected)
                    if expected == 200:
                        self.assertEqual(response.content, b"%PDF-test")
                        self.assertEqual(response["Content-Type"], "application/pdf")
                        self.assertEqual(response["Cache-Control"], "private, no-store")
                        self.assertTrue(response["Content-Disposition"].startswith("inline;"))
                        self.assertTrue(response["Content-Disposition"].endswith('.pdf"'))
                        download = self.client.get(f"{url}?download=1")
                        self.assertEqual(download.content, b"%PDF-test")
                        self.assertEqual(download["Cache-Control"], "private, no-store")
                        self.assertTrue(download["Content-Disposition"].startswith("attachment;"))
        self.assertEqual(pdf.call_count, 4 * len(urls))

    @patch("olhocao.integrations.toconline.toconline_gateway.get_sales_document")
    @patch("olhocao.integrations.toconline.toconline_gateway.download_sales_document")
    def test_receipt_and_credit_downloads_can_retry_after_rate_limiting(self, pdf, detail):
        response = Response()
        response.status_code = 429
        response.url = "https://fiscal.example.invalid/private-url"
        limited = HTTPError("private-url and sensitive provider response", response=response)
        documents = self.remote_documents()
        booking_detail = reverse("hotel:booking_detail", args=[self.booking.pk])
        activity_documents = reverse("activities:documents")
        urls = [
            (reverse("hotel:booking_pdf", args=[self.booking.pk]), booking_detail),
            (reverse("hotel:booking_credit_pdf", args=[self.booking.pk]), booking_detail),
            (
                reverse("activities:purchase_document_pdf", args=[self.purchase.pk]),
                activity_documents,
            ),
            (
                reverse("activities:purchase_refund_document_pdf", args=[self.purchase_refund.pk]),
                activity_documents,
            ),
            (
                reverse("activities:subscription_cycle_credit_pdf", args=[self.cycle.pk]),
                activity_documents,
            ),
        ]
        self.client.force_login(self.customer.user)
        for url, destination in urls:
            for stage in ("verify", "pdf"):
                with self.subTest(url=url, stage=stage):
                    pdf.reset_mock()
                    detail.reset_mock()
                    detail.side_effect = limited if stage == "verify" else documents.__getitem__
                    pdf.side_effect = limited if stage == "pdf" else None
                    with self.assertLogs("olhocao.integrations.toconline", "WARNING") as logs:
                        failed = self.client.get(f"{url}?download=1", HTTP_ACCEPT_LANGUAGE="en")

                    self.assertRedirects(failed, destination, fetch_redirect_response=False)
                    self.assertEqual(failed["Cache-Control"], "private, no-store")
                    displayed = " ".join(
                        str(message) for message in get_messages(failed.wsgi_request)
                    )
                    self.assertIn("try downloading the PDF again later", displayed)
                    self.assertEqual(len(logs.records), 1)
                    self.assertEqual(logs.records[0].status_code, 429)
                    self.assertNotIn("private-url", displayed + "\n".join(logs.output))
                    self.assertEqual(pdf.call_count, int(stage == "pdf"))
                    if stage == "verify":
                        self.assertEqual(detail.call_count, 1)

                    detail.side_effect = documents.__getitem__
                    pdf.side_effect = None
                    pdf.return_value = b"%PDF-test"
                    available = self.client.get(f"{url}?download=1")
                    self.assertEqual(available.status_code, 200)
                    self.assertEqual(available["Cache-Control"], "private, no-store")
                    self.assertTrue(available["Content-Disposition"].startswith("attachment;"))

    @patch("olhocao.integrations.toconline.toconline_gateway.get_sales_document")
    @patch("olhocao.integrations.toconline.toconline_gateway.download_sales_document")
    def test_unrelated_document_is_never_delivered(self, pdf, detail):
        documents = self.remote_documents()
        documents["hotel-sale"]["external_reference"] = "OLHOCAO-BOOKING-100000"
        detail.side_effect = documents.__getitem__
        self.client.force_login(self.customer.user)

        response = self.client.get(reverse("hotel:booking_pdf", args=[self.booking.pk]))

        self.assertRedirects(response, reverse("hotel:booking_detail", args=[self.booking.pk]))
        pdf.assert_not_called()

    @patch("olhocao.integrations.toconline.toconline_gateway.get_sales_document")
    @patch("olhocao.integrations.toconline.toconline_gateway.download_sales_document")
    def test_receipt_and_credit_pdfs_require_a_valid_issued_status(self, pdf, detail):
        documents = self.remote_documents()
        documents["hotel-sale"].pop("status")
        documents["pack-credit"]["status"] = True
        detail.side_effect = documents.__getitem__
        self.client.force_login(self.customer.user)

        self.assertRedirects(
            self.client.get(reverse("hotel:booking_pdf", args=[self.booking.pk])),
            reverse("hotel:booking_detail", args=[self.booking.pk]),
        )
        self.assertRedirects(
            self.client.get(
                reverse("activities:purchase_refund_document_pdf", args=[self.purchase_refund.pk])
            ),
            reverse("activities:documents"),
        )
        pdf.assert_not_called()

    @patch("olhocao.integrations.toconline.toconline_gateway.get_sales_document")
    @patch(
        "olhocao.integrations.toconline.toconline_gateway.download_sales_document",
        return_value=b"%PDF-test",
    )
    def test_final_consumer_credit_pdf_requires_matching_customer_id_and_name(self, pdf, detail):
        documents = self.remote_documents()
        sale, credit = documents["hotel-sale"], documents["hotel-legacy-credit"]
        for document in (sale, credit):
            document.update(customer_tax_registration_number="999999990", customer_id="consumer-42")
        detail.side_effect = documents.__getitem__
        self.client.force_login(self.customer.user)
        url = reverse("hotel:booking_credit_pdf", args=[self.booking.pk])

        self.assertEqual(self.client.get(url).status_code, 200)
        pdf.assert_called_once_with("hotel-legacy-credit")
        for field, wrong in (
            ("customer_id", "consumer-83"),
            ("customer_business_name", "Different buyer"),
            ("customer_tax_registration_number", "garbage"),
            ("customer_tax_registration_number", "245716351"),
        ):
            with self.subTest(field=field, wrong=wrong):
                original = credit[field]
                credit[field] = wrong
                self.assertRedirects(
                    self.client.get(url),
                    reverse("hotel:booking_detail", args=[self.booking.pk]),
                )
                credit[field] = original
                pdf.assert_called_once_with("hotel-legacy-credit")

    def test_empty_list(self):
        self.client.force_login(self.other.user)
        self.other.bookings.update(toconline_sale_document_id="", status="pending")
        response = self.client.get(reverse("activities:documents"))
        self.assertContains(response, "No documents yet")

    @patch(
        "hotel.booking_views.toconline_gateway.download_sales_document",
        side_effect=RuntimeError("unavailable"),
    )
    @patch("olhocao.integrations.toconline.toconline_gateway.get_sales_document")
    def test_provider_error_returns_to_booking_without_exposing_details(self, detail, download):
        detail.side_effect = self.remote_documents().__getitem__
        self.client.force_login(self.customer.user)
        response = self.client.get(reverse("hotel:booking_credit_pdf", args=[self.booking.pk]))
        self.assertRedirects(response, reverse("hotel:booking_detail", args=[self.booking.pk]))
        download.assert_called_once_with("hotel-legacy-credit")
