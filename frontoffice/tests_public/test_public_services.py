from django.test import TestCase
from django.urls import reverse

from activities.models import OfferingMode
from activities.tests.factories import create_catalog_type, create_offering
from catalog.models import CatalogWorkflow
from hotel.tests.factories import create_catalog_item, create_catalog_offer


class PublicServicesTests(TestCase):
    def test_pricing_and_activity_follow_scheduled_service_priority_and_editorial_order(self):
        editorial = [
            CatalogWorkflow.FLEXIBLE,
            CatalogWorkflow.TIMED_SLOT,
            CatalogWorkflow.FULL_DAY_SLOT,
        ]
        groups = []
        for order, workflow in enumerate(editorial):
            kind = create_catalog_type(workflow=workflow)
            kind.order = order
            kind.save(update_fields=("order",))
            create_offering(catalog_type=kind, mode=OfferingMode.ONE_OFF, remote_id=kind.slug)
            groups.append(kind.slug)

        activities = self.client.get(reverse("activities:offering_list"))
        pricing = self.client.get(reverse("frontoffice:pricing"))
        expected = [groups[1], groups[2], groups[0]]
        self.assertEqual(
            [group["type"].slug for group in activities.context["offering_groups"]], expected
        )
        self.assertEqual([group["id"] for group in pricing.context["families"]], expected)

    def test_prices_and_activity_page_only_show_published_standalone_offers(self):
        visible = create_offering(remote_id="visible-plan")
        hidden = create_offering(remote_id="unpublished-plan")
        hidden.is_published = False
        hidden.save(update_fields=("is_published",))
        for path in (reverse("frontoffice:pricing"), reverse("activities:offering_list")):
            response = self.client.get(path)
            self.assertContains(
                response,
                f'id="service-{visible.catalog_offer_id}"'
                if path == reverse("frontoffice:pricing")
                else visible.catalog_offer.name,
            )
            self.assertNotContains(
                response,
                f'id="service-{hidden.catalog_offer_id}"'
                if path == reverse("frontoffice:pricing")
                else f'href="{reverse("activities:purchase", args=[hidden.pk])}"',
            )

    def test_hotel_is_public_and_booking_keeps_the_login_destination(self):
        item = create_catalog_item(remote_id="hotel-ci")
        offer = create_catalog_offer(item)
        public = self.client.get(reverse("hotel:public"))
        self.assertContains(public, offer.name)
        self.assertContains(public, reverse("hotel:booking_stay"))
        redirect = self.client.get(reverse("hotel:booking_stay"))
        self.assertEqual(redirect.status_code, 302)
        self.assertIn("next=/hotel/book-now/", redirect.url)
        login = self.client.get(redirect.url)
        self.assertContains(login, "next=/hotel/book-now/")

    def test_grouping_keeps_distinct_plans_under_their_service_level(self):
        first = create_offering(remote_id="group-plan-1")
        second = create_offering(
            remote_id="group-plan-2", catalog_type=first.catalog_type, level_name="Premium"
        )
        response = self.client.get(reverse("activities:offering_list"))
        groups = list(response.context["offering_groups"])
        group = next(group for group in groups if group["type"].pk == first.catalog_type.pk)
        self.assertEqual({offering.pk for offering in group["offerings"]}, {first.pk, second.pk})

        pricing = self.client.get(reverse("frontoffice:pricing"))
        family = next(
            family
            for family in pricing.context["families"]
            if family["id"] == first.catalog_type.slug
        )
        self.assertTrue(family["show_levels"])
        self.assertContains(pricing, 'class="catalog-price-level text-primary-700">Premium</span>')

    def test_compare_prices_links_use_only_visible_service_groups(self):
        visible = create_offering(remote_id="comparison-plan")
        hidden = create_offering(
            remote_id="comparison-hidden", catalog_type=visible.catalog_type, level_name="Hidden"
        )
        hidden.is_published = False
        hidden.save(update_fields=("is_published",))
        activity_url = reverse("activities:offering_list")
        pricing_url = reverse("frontoffice:pricing")
        slug = visible.catalog_type.slug

        filtered = self.client.get(activity_url, {"type": slug})
        self.assertContains(filtered, f'href="{pricing_url}#family-{slug}"')
        for filters in ({}, {"type": "missing"}):
            generic = self.client.get(activity_url, filters)
            self.assertContains(generic, f'href="{pricing_url}">')
            self.assertNotContains(generic, f"{pricing_url}#family-")

        visible.is_published = False
        visible.save(update_fields=("is_published",))
        empty = self.client.get(activity_url, {"type": slug})
        self.assertContains(empty, f'href="{pricing_url}">')
        self.assertNotContains(empty, f"{pricing_url}#family-")

    def test_activity_and_pricing_share_level_offer_and_mode_order(self):
        later = create_offering(remote_id="comparison-later", level_name="Advantage")
        group = later.catalog_type
        earlier = create_offering(remote_id="comparison-earlier", catalog_type=group)
        one_off = create_offering(
            remote_id="comparison-one-off", catalog_type=group, mode=OfferingMode.ONE_OFF
        )
        ordered_last = create_offering(
            remote_id="comparison-ordered-last", catalog_type=group, mode=OfferingMode.ONE_OFF
        )
        later.catalog_level.order = 2
        later.catalog_level.save(update_fields=("order",))
        ordered_last.catalog_offer.order = 1
        ordered_last.catalog_offer.save(update_fields=("order",))
        expected = [offer.catalog_offer_id for offer in (one_off, earlier, ordered_last, later)]

        catalog = self.client.get(reverse("activities:offering_list"), {"type": group.slug})
        self.assertEqual(
            [
                offer.catalog_offer_id
                for offer in catalog.context["offering_groups"][0]["offerings"]
            ],
            expected,
        )
        pricing = self.client.get(reverse("frontoffice:pricing"))
        family = next(f for f in pricing.context["families"] if f["id"] == group.slug)
        self.assertEqual([offer.pk for offer in family["services"]], expected)
