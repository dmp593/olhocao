import os
import runpy
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from django.conf import settings
from django.templatetags.static import static
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from catalog.models import CatalogOffer, CatalogWorkflow
from hotel.models import BookingStatus, PaymentAttempt
from hotel.services.bookings import available_extras
from hotel.templatetags.hotel_photos import hotel_offer_photo


class DemoSeedTests(TestCase):
    def setUp(self):
        patcher = patch.dict(os.environ, {"E2E_TESTING": "True", "E2E_DEMO_MODE": "True"})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.seed = runpy.run_path(str(Path(settings.BASE_DIR) / "tests/e2e/seed_data.py"))
        _, _, self.customer, self.dog = self.seed["seed_users"]()
        self.booking = self.seed["seed_hotel"](self.customer, self.dog)
        pack, subscription, grooming = self.seed["seed_activities"](self.customer, self.dog)
        self.seed["seed_demo_catalog"](self.booking)
        self.seed["seed_demo_presentation"](
            self.booking, self.customer, self.dog, pack, subscription, grooming
        )
        self.seed["seed_demo_unclaimed_toconline_item"]()

    def test_hotel_and_customer_data_are_clear_and_have_no_checkout_links(self):
        options = CatalogOffer.objects.available().filter(
            catalog_type__workflow=CatalogWorkflow.DATE_RANGE, is_public=True
        )
        self.assertEqual(options.count(), 3)
        self.assertEqual(
            {offer.catalog_item.item_code: offer.catalog_item.unit_price_eur for offer in options},
            {
                "HOTEL-CI": Decimal("26.00"),
                "HOTEL-CE": Decimal("25.00"),
                "HOTEL-EF": Decimal("38.00"),
            },
        )
        self.assertEqual(
            {offer.catalog_item.item_code: hotel_offer_photo(offer) for offer in options},
            {
                "HOTEL-CI": static("images/services/hotel-interior.webp"),
                "HOTEL-CE": static("images/services/hotel-stay.webp"),
                "HOTEL-EF": static("images/services/hotel-family.webp"),
            },
        )
        pets = self.customer.pets.order_by("name")
        self.assertEqual(list(pets.values_list("name", flat=True)), ["Bolinhas", "Noz"])
        self.assertEqual(set(pets.values_list("breed", flat=True)), {"Sem raça definida"})
        payment = PaymentAttempt.objects.get(merchant_reference="demo-noz-paid")
        self.assertEqual(payment.booking.status, BookingStatus.PAID)
        self.assertEqual(payment.booking.stays.get().pet.name, "Noz")
        self.assertFalse(PaymentAttempt.objects.exclude(payment_url="").exists())
        self.assertEqual(available_extras(self.booking.stays.get().catalog_offer).count(), 1)

    def test_names_are_localized_and_promotion_reviews_two_nights(self):
        self.client.force_login(self.customer.user)
        for language, words in (
            ("pt", ("ATL ao ar livre", "Escola de treino", "Banhos e bem-estar")),
            ("en", ("Outdoor daycare", "Training school", "Bathing and care")),
        ):
            with self.subTest(language=language):
                response = self.client.get(
                    reverse("activities:offering_list"), HTTP_ACCEPT_LANGUAGE=language
                )
                for word in words:
                    self.assertContains(response, word)
                self.assertNotContains(response, "E2E")
                self.assertNotContains(response, "Type E2E")
        offer = CatalogOffer.objects.get(catalog_item__item_code="HOTEL-CI")
        start = timezone.localdate() + timedelta(days=60)
        response = self.client.post(
            reverse("hotel:booking_stay"),
            {
                "offer_id": offer.pk,
                "pet_ids": [self.dog.pk],
                "start_date": start,
                "end_date": start + timedelta(days=2),
            },
        )
        self.assertEqual(response.status_code, 302)
        review = self.client.get(reverse("hotel:booking_review"), {"promotion_code": "PATAS10"})
        self.assertEqual(review.status_code, 200)
        self.assertEqual(review.context["pricing"]["grand_total"], Decimal("52.00"))
        self.assertEqual(review.context["promotion_quote"].total_amount_eur, Decimal("46.80"))


class StandardE2ESeedTests(TestCase):
    def test_normal_e2e_seed_keeps_existing_names_and_checkout_fixture(self):
        with patch.dict(os.environ, {"E2E_TESTING": "True", "E2E_DEMO_MODE": "False"}):
            seed = runpy.run_path(str(Path(settings.BASE_DIR) / "tests/e2e/seed_data.py"))
            _, _, customer, dog = seed["seed_users"]()
            booking = seed["seed_hotel"](customer, dog)
            pack, _, _ = seed["seed_activities"](customer, dog)
        self.assertEqual(booking.stays.get().catalog_item.item_code, "E2E-ACCOMMODATION")
        self.assertEqual(booking.stays.get().unit_price_eur_snapshot, Decimal("25.00"))
        self.assertEqual(pack.catalog_type.name_pt, "ATL E2E")
        self.assertEqual(
            booking.payment_attempts.get().payment_url,
            "https://shortener.test.easypay.pt/e2e-not-real",
        )
