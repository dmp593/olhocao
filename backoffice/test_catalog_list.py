from decimal import Decimal

from django.contrib.auth import get_user_model
from django.db import connection
from django.templatetags.static import static
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from activities.models import OfferingMode, ServiceOffering
from activities.tests.factories import create_catalog_type, create_offering
from catalog.models import AddOnAvailability, CatalogWorkflow
from hotel.models import CatalogBookingKind
from hotel.tests.factories import create_catalog_item, create_catalog_offer


class CatalogListTests(TestCase):
    def setUp(self):
        manager = get_user_model().objects.create_user(username="catalog-list", is_staff=True)
        self.client.force_login(manager)
        self.url = reverse("backoffice:catalog")

    def get_catalog(self, **params):
        return self.client.get(self.url, params, HTTP_ACCEPT_LANGUAGE="pt")

    def test_find_the_matching_option_by_amount_name_or_code(self):
        hotel = create_catalog_type(workflow=CatalogWorkflow.DATE_RANGE, name="Hotel canino")
        for code, name, price in (
            ("hotel-ci", "Canil interior", "25.00"),
            ("hotel-ce", "Canil exterior", "26.00"),
            ("hotel-ef", "Estadia familiar", "49.90"),
        ):
            create_catalog_offer(
                create_catalog_item(remote_id=code, name=name, price=price),
                catalog_type=hotel,
            )
        create_catalog_offer(
            create_catalog_item(remote_id="REF-26-01", name="Outra opção", price="17.00")
        )

        for query, matching_name in (
            ("49,90", "Estadia familiar"),
            ("49.90", "Estadia familiar"),
            ("49,90 €", "Estadia familiar"),
            ("26 €", "Canil exterior"),
            ("26", "Canil exterior"),
            ("HOTEL-CI", "Canil interior"),
            ("EL-CI", "Canil interior"),
            ("exterior", "Canil exterior"),
        ):
            with self.subTest(query=query):
                response = self.get_catalog(q=query, visibility="public")
                (row,) = response.context["catalog_rows"]
                self.assertEqual(row["service"], hotel)
                self.assertEqual(row["price"], Decimal("25.00"))
                self.assertEqual([match["offer"].name for match in row["matches"]], [matching_name])
                self.assertContains(response, matching_name)

        response = self.get_catalog(q="49,90 €")
        self.assertContains(response, "49,90&nbsp;€", html=False)
        self.assertContains(response, 'placeholder="Pesquisar"')
        self.assertContains(self.get_catalog(q="hotel canino"), "Hotel canino")
        self.assertFalse(self.get_catalog(q="49.900").context["catalog_rows"])
        self.assertFalse(self.get_catalog(q="26 €", visibility="team").context["catalog_rows"])

    def test_thumbnails_use_configured_images_or_known_service_photos(self):
        indoor = create_catalog_item(remote_id="hotel-ci")
        successor = create_catalog_item(remote_id="oc-s-interior")
        successor.supersedes = indoor
        successor.save(update_fields=["supersedes"])
        room = create_catalog_offer(successor)
        walk = create_catalog_offer(
            create_catalog_item(remote_id="walk", booking_kind=CatalogBookingKind.OTHER),
        )
        groomer = create_catalog_type(
            workflow=CatalogWorkflow.FLEXIBLE, name="Banhos", slug="banhos"
        )
        bath = create_catalog_offer(
            create_catalog_item(remote_id="bath", booking_kind=CatalogBookingKind.OTHER),
            catalog_type=groomer,
        )
        configured = create_catalog_offer(
            create_catalog_item(remote_id="configured", booking_kind=CatalogBookingKind.OTHER)
        )
        configured.image = "catalog/test.webp"
        configured.save(update_fields=["image"])

        with CaptureQueriesContext(connection) as initial:
            response = self.get_catalog()
        rows = {row["service"].pk: row for row in response.context["catalog_rows"]}
        self.assertEqual(
            rows[room.catalog_type_id]["image_url"], static("images/services/hotel-interior.webp")
        )
        self.assertEqual(
            rows[bath.catalog_type_id]["image_url"], static("images/services/grooming.webp")
        )
        self.assertTrue(rows[configured.catalog_type_id]["image_url"].endswith("catalog/test.webp"))
        self.assertEqual(rows[walk.catalog_type_id]["image_url"], "")

        another_version = create_catalog_item(remote_id="oc-s-interior-later")
        another_version.supersedes = successor
        another_version.save(update_fields=["supersedes"])
        create_catalog_offer(another_version)
        with self.assertNumQueries(len(initial)):
            self.get_catalog()

    def test_only_live_public_activity_prices_contribute_to_the_public_summary(self):
        training = create_catalog_type(workflow=CatalogWorkflow.TIMED_SLOT, name="Treino")
        live = create_offering(catalog_type=training, remote_id="training-live")
        hidden = create_offering(catalog_type=training, remote_id="training-unpublished")
        hidden.is_published = False
        hidden.save(update_fields=["is_published"])
        hidden.catalog_item.unit_price_eur = Decimal("12.00")
        hidden.catalog_item.save(update_fields=["unit_price_eur"])
        under_minimum = create_offering(catalog_type=training, remote_id="training-courtesy")
        under_minimum.catalog_item.unit_price_eur = Decimal("0.20")
        under_minimum.catalog_item.save(update_fields=["unit_price_eur"])
        unlinked = create_catalog_offer(
            create_catalog_item(
                remote_id="training-unlinked",
                name="Treino privado",
                booking_kind=CatalogBookingKind.OTHER,
            ),
            catalog_type=training,
        )

        (row,) = self.get_catalog(q="Treino", visibility="public").context["catalog_rows"]
        self.assertEqual(row["price"], live.catalog_item.unit_price_eur)
        self.assertFalse(row["price_range"])
        self.assertEqual(
            {
                match["offer"].catalog_item_id: match["offer"].management_visibility
                for match in row["matches"]
            },
            {
                live.catalog_item.pk: "public",
                hidden.catalog_item.pk: "team",
                under_minimum.catalog_item.pk: "team",
                unlinked.catalog_item_id: "team",
            },
        )

        response = self.client.get(
            reverse("backoffice:catalog_type_detail", args=[training.pk]),
            HTTP_ACCEPT_LANGUAGE="pt",
        )
        self.assertContains(response, "No site")
        self.assertContains(response, "Só equipa")
        live.is_published = False
        live.save(update_fields=["is_published"])
        self.assertFalse(self.get_catalog(q="Treino", visibility="public").context["catalog_rows"])
        self.assertTrue(self.get_catalog(q="Treino", visibility="team").context["catalog_rows"])

    def test_associated_hotel_extra_is_distinct_from_standalone_public_prices(self):
        hotel = create_catalog_type(workflow=CatalogWorkflow.DATE_RANGE, name="Hotel para extras")
        extra = create_catalog_offer(
            create_catalog_item(
                remote_id="WALK-EXTRA",
                name="Passeio",
                price="0.20",
                booking_kind=CatalogBookingKind.OTHER,
            ),
        )
        extra.is_standalone = False
        extra.save(update_fields=["is_standalone"])
        ServiceOffering.objects.create(
            catalog_offer=extra, mode=OfferingMode.ONE_OFF, is_published=True
        )
        assignment = AddOnAvailability.objects.create(add_on=extra, target_type=hotel)

        (row,) = self.get_catalog(q="Passeio", visibility="extra").context["catalog_rows"]
        self.assertEqual(row["service"], extra.catalog_type)
        self.assertFalse(self.get_catalog(q="Passeio", visibility="public").context["catalog_rows"])
        assignment.is_active = False
        assignment.save(update_fields=["is_active"])
        self.assertFalse(self.get_catalog(q="Passeio", visibility="extra").context["catalog_rows"])
        self.assertTrue(self.get_catalog(q="Passeio", visibility="team").context["catalog_rows"])

        daycare = create_catalog_type(workflow=CatalogWorkflow.FULL_DAY_SLOT)
        AddOnAvailability.objects.create(add_on=extra, target_type=daycare)
        self.assertFalse(self.get_catalog(q="Passeio", visibility="extra").context["catalog_rows"])
        extra.catalog_item.unit_price_eur = Decimal("0.50")
        extra.catalog_item.save(update_fields=["unit_price_eur"])
        self.assertTrue(self.get_catalog(q="Passeio", visibility="extra").context["catalog_rows"])

    def test_foreign_currency_prices_are_not_public_or_rendered_as_euros(self):
        item = create_catalog_item(remote_id="HOTEL-GBP", name="Canil antigo", price="26.00")
        item.currency = "GBP"
        item.save(update_fields=["currency"])
        offer = create_catalog_offer(item)

        self.assertFalse(self.get_catalog(q="26 €").context["catalog_rows"])
        self.assertFalse(
            self.get_catalog(q="HOTEL-GBP", visibility="public").context["catalog_rows"]
        )
        response = self.get_catalog(q="HOTEL-GBP", visibility="team")
        self.assertContains(response, "26,00&nbsp;GBP", html=False)
        (row,) = response.context["catalog_rows"]
        self.assertEqual(row["currency"], "GBP")
        detail = self.client.get(
            reverse("backoffice:catalog_type_detail", args=[offer.catalog_type_id]),
            HTTP_ACCEPT_LANGUAGE="pt",
        )
        self.assertContains(detail, "26,00 GBP")
