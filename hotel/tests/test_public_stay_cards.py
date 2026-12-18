from unittest.mock import patch

from django.templatetags.static import static
from django.test import TestCase
from django.urls import reverse

from activities.tests.factories import create_catalog_level
from hotel.tests.factories import create_catalog_item, create_catalog_offer


class PublicStayCardsTests(TestCase):
    @patch("hotel.public_views.available_stays")
    def test_cards_use_offer_photo_price_and_booking_url(self, available_stays):
        item = create_catalog_item(remote_id="HOTEL-EF", name="Family stay", price="32.50")
        offer = create_catalog_offer(item)
        available_stays.return_value = [offer]
        response = self.client.get(reverse("hotel:public"), HTTP_ACCEPT_LANGUAGE="en")
        self.assertContains(response, static("images/services/hotel-family.webp"))
        self.assertNotContains(response, "hotel-family-2")
        self.assertContains(response, f"{reverse('hotel:booking_stay')}?offer={offer.pk}")
        self.assertContains(
            response, f"{reverse('frontoffice:pricing')}#family-{offer.catalog_type.slug}"
        )
        self.assertContains(response, "Choose Family stay")
        self.assertContains(response, "32.50")
        self.assertContains(response, "data-hotel-photo", count=1)
        self.assertNotContains(response, "hotel-gallery-title")

    @patch("hotel.public_views.available_stays", return_value=[])
    def test_empty_offers_show_empty_state_without_gallery(self, available_stays):
        response = self.client.get(reverse("hotel:public"), HTTP_ACCEPT_LANGUAGE="en")
        self.assertContains(response, "Accommodation options are being updated.")
        self.assertNotContains(response, "data-hotel-photo")
        self.assertNotContains(response, "hotel-family-2")
        self.assertNotContains(response, reverse("hotel:booking_stay"))
        self.assertContains(response, f'href="{reverse("frontoffice:pricing")}"')

    def test_pricing_and_hotel_use_the_same_editorial_order_in_both_languages(self):
        first = create_catalog_offer(create_catalog_item(remote_id="sort-first", name="B Fiscal"))
        catalog_type = first.catalog_type
        second = create_catalog_offer(
            create_catalog_item(remote_id="sort-second", name="A Fiscal"), catalog_type=catalog_type
        )
        third = create_catalog_offer(
            create_catalog_item(remote_id="sort-third", name="C Fiscal"), catalog_type=catalog_type
        )
        fourth = create_catalog_offer(
            create_catalog_item(remote_id="sort-fourth", name="Z Fiscal"), catalog_type=catalog_type
        )
        early_level = create_catalog_level(catalog_type, name="Early")
        late_level = create_catalog_level(catalog_type, name="Late")
        late_level.order = 1
        late_level.save(update_fields=("order",))
        first.level = late_level
        first.name_en = "First alphabetically"
        first.save(update_fields=("level", "name_en"))
        second.level = early_level
        second.order = 1
        second.save(update_fields=("level", "order"))
        third.level = early_level
        third.save(update_fields=("level",))
        fourth.level = early_level
        fourth.name_en = "A public title"
        fourth.name_pt = "A designação pública"
        fourth.save(update_fields=("level", "name_en", "name_pt"))
        expected = [third.pk, fourth.pk, second.pk, first.pk]

        for language in ("en", "pt"):
            with self.subTest(language=language):
                hotel = self.client.get(reverse("hotel:public"), HTTP_ACCEPT_LANGUAGE=language)
                pricing = self.client.get(
                    reverse("frontoffice:pricing"), HTTP_ACCEPT_LANGUAGE=language
                )
                family = next(
                    f for f in pricing.context["families"] if f["id"] == catalog_type.slug
                )
                self.assertEqual([offer.pk for offer in hotel.context["stays"]], expected)
                self.assertEqual([offer.pk for offer in family["services"]], expected)
