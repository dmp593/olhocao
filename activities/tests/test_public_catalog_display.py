from django.template.loader import render_to_string
from django.test import TestCase
from django.urls import reverse
from django.utils import translation

from activities.models import EasypayFrequency, OfferingMode
from activities.tests.factories import create_catalog_type, create_offering
from catalog.models import CatalogWorkflow


class PublicCatalogDisplayTests(TestCase):
    def test_scheduled_services_precede_flexible_preserving_editorial_order(self):
        flexible = create_catalog_type(workflow=CatalogWorkflow.FLEXIBLE, slug="bath", name="Bath")
        training = create_catalog_type(
            workflow=CatalogWorkflow.TIMED_SLOT, slug="train", name="Training"
        )
        daycare = create_catalog_type(
            workflow=CatalogWorkflow.FULL_DAY_SLOT, slug="day", name="Daycare"
        )
        for order, kind in enumerate([flexible, training, daycare]):
            kind.order = order
            kind.save(update_fields=["order"])
            create_offering(catalog_type=kind, mode=OfferingMode.ONE_OFF, remote_id=kind.slug)
        response = self.client.get(reverse("activities:offering_list"))
        self.assertEqual(
            [group["type"] for group in response.context["offering_groups"]],
            [training, daycare, flexible],
        )
        filtered = self.client.get(reverse("activities:offering_list"), {"type": flexible.slug})
        self.assertEqual(
            [group["type"] for group in filtered.context["offering_groups"]], [flexible]
        )
        self.assertContains(filtered, reverse("activities:offering_list"))

    def test_shared_terms_include_pack_validity_and_each_actual_cycle(self):
        pack = create_offering(remote_id="pack")
        subscription = create_offering(mode=OfferingMode.SUBSCRIPTION, remote_id="subscription")
        for language in ("en", "pt"):
            with self.subTest(language=language), translation.override(language):
                terms = render_to_string(
                    "ui/catalog_price_terms.html", {"service": pack.catalog_offer}
                )
                self.assertIn("90", terms)
                self.assertIn("5", terms)
                for frequency, label in EasypayFrequency.choices:
                    subscription.billing_frequency = frequency
                    subscription.save(update_fields=["billing_frequency"])
                    # Clear the reverse one-to-one cache after changing the instance.
                    service = subscription.catalog_offer
                    service._state.fields_cache.pop("activity_offering", None)
                    terms = render_to_string("ui/catalog_price_terms.html", {"service": service})
                    self.assertIn(str(label), terms)
                    self.assertIn("2×/", terms)
