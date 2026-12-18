from decimal import Decimal
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.urls import reverse

from activities.models import OfferingMode
from activities.services.billing import create_entitlement
from activities.tests.factories import create_offering
from activities.tests.test_billing import FakePurchaseClient
from hotel.services.payments import PaymentGatewayError
from hotel.tests.factories import create_account, create_pet


@override_settings(EASYPAY_ENVIRONMENT="sandbox")
class ActivityOnlinePriceTests(TestCase):
    def setUp(self):
        self.customer = create_account()
        self.pet = create_pet(self.customer)
        self.client.force_login(self.customer.user)

    @staticmethod
    def set_price(offering, amount, *, currency="EUR"):
        item = offering.catalog_item
        item.unit_price_eur = Decimal(amount)
        item.currency = currency
        item.save(update_fields=("unit_price_eur", "currency"))

    def test_public_prices_hide_invalid_activity_items_in_all_modes(self):
        catalog_offer_ids = set()
        for mode, amount, currency in (
            (OfferingMode.ONE_OFF, "0.00", "EUR"),
            (OfferingMode.PACK, "0.19", "EUR"),
            (OfferingMode.SUBSCRIPTION, "0.49", "EUR"),
            (OfferingMode.ONE_OFF, "1.00", "USD"),
            (OfferingMode.ONE_OFF, "0.50", "EUR"),
        ):
            offering = create_offering(mode=mode, remote_id=f"price-{mode}-{amount}")
            self.set_price(offering, amount, currency=currency)
            catalog_offer_ids.add(offering.catalog_offer_id)
            checkout = self.client.get(reverse("activities:purchase", args=(offering.pk,)))
            self.assertEqual(checkout.status_code, 200 if amount == "0.50" else 404)

        listing = self.client.get(reverse("activities:offering_list"))
        pricing = self.client.get(reverse("frontoffice:pricing"))
        self.assertEqual([offer.pk for offer in listing.context["offerings"]], [offering.pk])
        self.assertEqual(
            [
                offer.pk
                for family in pricing.context["families"]
                for offer in family["services"]
                if offer.pk in catalog_offer_ids
            ],
            [offering.catalog_offer_id],
        )

    @patch("activities.services.billing.EasypayClient")
    def test_price_below_minimum_after_review_has_explicit_error_and_no_provider_call(
        self, gateway
    ):
        offering = create_offering()
        url = reverse("activities:purchase", args=(offering.pk,))
        review = self.client.post(url, {"pet": self.pet.pk, "action": "review_purchase"})
        self.set_price(offering, "0.19")

        response = self.client.post(
            url,
            {
                "pet": self.pet.pk,
                "action": "purchase",
                "terms_accepted": True,
                "checkout_review": review.context["checkout_review"],
            },
        )

        self.assertContains(response, "its base price is below the minimum")
        self.assertNotContains(response, "Confirm and continue to Easypay")
        gateway.return_value.create_single_payment_link.assert_not_called()
        self.assertFalse(offering.entitlements.exists())

    def test_existing_checkout_keeps_price_when_catalog_drops_below_minimum(self):
        offering = create_offering()
        self.set_price(offering, "0.50")
        client = FakePurchaseClient()
        purchase = {
            "customer": self.customer,
            "pet": self.pet,
            "offering": offering,
            "actor": self.customer.user,
            "client": client,
        }
        entitlement = create_entitlement(**purchase)
        self.set_price(offering, "0.19")
        with patch.object(client, "create_single_payment_link") as create_link:
            continued = create_entitlement(**purchase)
            other_dog = create_pet(self.customer, name="Lua")
            with self.assertRaisesMessage(PaymentGatewayError, "its base price is below"):
                create_entitlement(**{**purchase, "pet": other_dog})
            create_link.assert_not_called()

        self.assertEqual(continued.pk, entitlement.pk)
        self.assertEqual(continued.total_price_eur, Decimal("0.50"))
        response = self.client.get(reverse("activities:payment_return", args=(entitlement.pk,)))
        self.assertContains(response, entitlement.payment_url)
