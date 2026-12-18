import os
from unittest.mock import patch

from django.core import mail
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from activities.models import EntitlementRefund, ServiceEntitlement
from activities.tests.factories import create_offering
from hotel.tests.factories import create_account, create_pet
from olhocao.integrations.toconline import TocOnlineGatewayError, toconline_gateway
from tests.e2e.demo_documents import (
    CREDIT_ID,
    DEMO_USERNAME,
    DISCLAIMER,
    PURCHASE_REFERENCE,
    REFUND_REFERENCE,
    SALE_ID,
    SOURCE_REFERENCE,
    demo_documents_gateway,
    seed_demo_documents,
)


class DemoDocumentGuardTests(SimpleTestCase):
    @override_settings(DEBUG=False, EASYPAY_ENVIRONMENT="production")
    def test_production_settings_reject_seeding_and_gateway_even_with_demo_flags(self):
        flags = {"DJANGO_ENV_FILE": "/dev/null", "E2E_TESTING": "True", "E2E_DEMO_MODE": "True"}
        with patch.dict(os.environ, flags):
            with self.assertRaisesMessage(RuntimeError, "isolated offline demo"):
                seed_demo_documents(None)
            with self.assertRaisesMessage(RuntimeError, "isolated offline demo"):
                with demo_documents_gateway():
                    self.fail("The production gateway must not be patched.")


@override_settings(
    SECURE_SSL_REDIRECT=False,
    MAILERS={"default": {"BACKEND": "django.core.mail.backends.locmem.EmailBackend"}},
)
class DemoDocumentPortalTests(TestCase):
    def setUp(self):
        self.customer = create_account(username=DEMO_USERNAME)
        self.other = create_account(username="demo-other-customer")
        pet = create_pet(self.customer)
        offering = create_offering()
        self.source = offering.entitlements.create(
            customer=self.customer,
            pet=pet,
            merchant_reference=SOURCE_REFERENCE,
            item_name_snapshot="Purchase used by another scenario",
            unit_price_eur_snapshot=offering.price_eur,
        )
        self.enterContext(patch("tests.e2e.demo_documents.require_isolated_demo"))

    def test_fixture_is_idempotent_and_preserves_the_original_pack(self):
        original = self.source.toconline_sale_document_id
        purchase, refund = seed_demo_documents(self.customer)
        self.assertEqual(seed_demo_documents(self.customer), (purchase, refund))
        self.assertEqual(
            ServiceEntitlement.objects.filter(merchant_reference=PURCHASE_REFERENCE).count(), 1
        )
        self.assertEqual(
            EntitlementRefund.objects.filter(refund_reference=REFUND_REFERENCE).count(), 1
        )
        self.source.refresh_from_db()
        self.assertEqual(self.source.toconline_sale_document_id, original)
        self.assertEqual(purchase.toconline_sale_document_id, SALE_ID)
        self.assertEqual(refund.toconline_amend_document_id, CREDIT_ID)
        self.assertEqual(purchase.total_price_eur, refund.amount_eur)
        self.assertEqual(purchase.credit_balance, 0)
        self.assertFalse(purchase.has_access)
        self.assertEqual(mail.outbox, [])

    def test_owner_downloads_both_mock_documents_via_normal_private_routes(self):
        purchase, refund = seed_demo_documents(self.customer)
        urls = (
            reverse("activities:purchase_document_pdf", args=[purchase.pk]),
            reverse("activities:purchase_refund_document_pdf", args=[refund.pk]),
        )
        self.client.force_login(self.customer.user)
        with demo_documents_gateway():
            documents = self.client.get(reverse("activities:documents"))
            for url, label in zip(urls, (b"EXEMPLO-FR", b"EXEMPLO-NC"), strict=True):
                with self.subTest(url=url):
                    self.assertContains(documents, url + "?download=1")
                    response = self.client.get(url + "?download=1")
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response["Content-Type"], "application/pdf")
                    self.assertEqual(response["Cache-Control"], "private, no-store")
                    self.assertTrue(response["Content-Disposition"].startswith("attachment;"))
                    self.assertTrue(response.content.startswith(b"%PDF-1.4"))
                    self.assertTrue(response.content.endswith(b"%%EOF\n"))
                    self.assertIn(DISCLAIMER.encode("cp1252"), response.content)
                    self.assertIn(label, response.content)
                    self.assertIn("49,90 €".encode("cp1252"), response.content)

            self.client.force_login(self.other.user)
            documents = self.client.get(reverse("activities:documents"))
            for url in urls:
                self.assertNotContains(documents, url)
                self.assertEqual(self.client.get(url + "?download=1").status_code, 404)
            with self.assertRaises(TocOnlineGatewayError):
                toconline_gateway.get_sales_document("other-document")
        self.assertEqual(mail.outbox, [])
