from datetime import timedelta
from decimal import Decimal

from django.conf import settings
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from activities.models import OfferingMode
from activities.tests.factories import create_offering
from catalog.models import CatalogWorkflow
from discounts.models import DiscountType, Promotion, SaleChannel
from hotel.tests.factories import create_account, create_pet


class PurchaseTermsDisplayTests(TestCase):
    def setUp(self):
        self.customer = create_account(username="terms-customer")
        self.pet = create_pet(self.customer)
        self.pack = create_offering(remote_id="terms-pack")
        self.client.force_login(self.customer.user)

    def review(self, offering, **extra):
        return self.client.post(
            reverse("activities:purchase", args=[offering.pk]),
            {"pet": self.pet.pk, "action": "review_purchase", **extra},
        )

    def test_initial_and_discounted_pack_in_both_languages(self):
        Promotion.objects.create(
            code="ATL5",
            name="Five",
            discount_type=DiscountType.FIXED,
            value=Decimal("5.00"),
            eligible_sale_channels=[SaleChannel.PACK],
        )
        for language, days in (("en", "5 days"), ("pt", "5 dias")):
            with self.subTest(language=language):
                self.client.cookies[settings.LANGUAGE_COOKIE_NAME] = language
                entry = self.client.get(reverse("activities:purchase", args=[self.pack.pk]))
                self.assertContains(entry, days)
                review = self.review(self.pack, promotion_code="ATL5")
                self.assertContains(review, days)
                self.assertContains(review, "49.90" if language == "en" else "49,90")
                self.assertContains(review, "44.90" if language == "en" else "44,90")
                self.assertContains(review, "data-checkout-discount")
                self.assertContains(review, "ATL5")

    def test_pending_purchase_keeps_frozen_amount_and_original_pack_unit(self):
        self.pack.entitlements.create(
            customer=self.customer,
            pet=self.pet,
            item_name_snapshot="Saved",
            commercial_names_snapshot={"pt": "Guardado", "en": "Saved"},
            merchant_reference="pending-terms",
            unit_price_eur_snapshot=Decimal("49.90"),
            discount_amount_eur_snapshot=Decimal("5.00"),
            promotion_code_snapshot="ATL5",
            payment_url="https://shortener.test.easypay.pt/saved",
            payment_expires_at=timezone.now() + timedelta(days=1),
        )
        item = self.pack.catalog_item
        item.unit_price_eur = Decimal("99.90")
        item.save(update_fields=["unit_price_eur"])
        for language in ("en", "pt"):
            with self.subTest(language=language):
                self.client.cookies[settings.LANGUAGE_COOKIE_NAME] = language
                response = self.review(self.pack, promotion_code="ATL5")
                self.assertContains(response, "49.90" if language == "en" else "49,90")
                self.assertContains(response, "44.90" if language == "en" else "44,90")
                self.assertNotContains(response, "99.90" if language == "en" else "99,90")
                self.assertContains(response, "5 days" if language == "en" else "5 dias")
                self.assertContains(response, self.pet.name)

    def test_subscription_and_training_units(self):
        subscription = create_offering(
            mode=OfferingMode.SUBSCRIPTION, remote_id="terms-subscription"
        )
        training = create_offering(workflow=CatalogWorkflow.TIMED_SLOT, remote_id="terms-training")
        for language in ("en", "pt"):
            with self.subTest(language=language):
                self.client.cookies[settings.LANGUAGE_COOKIE_NAME] = language
                entry = self.client.get(reverse("activities:purchase", args=[subscription.pk]))
                self.assertContains(entry, "Monthly" if language == "en" else "Mensal")
                review = self.review(subscription)
                self.assertContains(review, "Monthly" if language == "en" else "Mensal")
                self.assertContains(
                    review,
                    "Total per billing cycle"
                    if language == "en"
                    else "Total por ciclo de faturação",
                )
                training_review = self.review(training)
                self.assertContains(
                    training_review, "5 sessions" if language == "en" else "5 sessões"
                )
