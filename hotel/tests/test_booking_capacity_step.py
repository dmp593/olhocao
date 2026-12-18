import re
from datetime import timedelta

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from hotel.tests.factories import (
    create_account,
    create_booking,
    create_catalog_item,
    create_catalog_offer,
    create_pet,
)


class BookingCapacityStepTests(TestCase):
    def setUp(self):
        self.customer = create_account(username="capacity-customer")
        self.dogs = [create_pet(self.customer, name="Luna"), create_pet(self.customer, name="Rex")]
        self.offer = create_catalog_offer(
            create_catalog_item(remote_id="capacity-offer"), capacity=2
        )
        self.start = timezone.localdate() + timedelta(days=14)
        self.end = self.start + timedelta(days=2)
        self.client.force_login(self.customer.user)
        self.data = {
            "offer_id": str(self.offer.pk),
            "pet_ids": [str(p.pk) for p in self.dogs],
            "start_date": str(self.start),
            "end_date": str(self.end),
        }

    def set_capacity(self, value):
        self.offer.catalog_type.default_capacity = value
        self.offer.catalog_type.save(update_fields=["default_capacity"])

    def occupy(self):
        other = create_account(username="capacity-other")
        create_booking(other, stay_item=self.offer.catalog_item, start_in_days=14, duration=2)

    def test_too_many_dogs_are_reported_with_selection_preserved(self):
        self.set_capacity(1)
        response = self.client.post(reverse("hotel:booking_stay"), self.data)
        self.assertContains(response, "cannot hold all selected dogs")
        self.assertContains(response, "data-error-focus")
        summary = re.search(r"data-error-focus>(.*?)</div>", response.content.decode(), re.S).group(
            1
        )
        for internal in (
            "__all__",
            "offer_id",
            "pet_ids",
            "start_date",
            "end_date",
            "intent_token",
        ):
            self.assertNotIn(internal, summary)
        self.assertEqual(response.context["form"]["pet_ids"].value(), self.data["pet_ids"])
        self.assertEqual(response.context["form"]["start_date"].value(), str(self.start))
        self.assertNotIn("booking_data", self.client.session)

    def test_available_two_places_and_existing_occupancy(self):
        accepted = self.client.post(reverse("hotel:booking_stay"), self.data)
        self.assertRedirects(accepted, reverse("hotel:booking_services"))
        self.occupy()
        rejected = self.client.post(reverse("hotel:booking_stay"), self.data)
        self.assertContains(rejected, "full for one or more selected nights")
        self.assertContains(rejected, "Choose different dates or accommodation")
        self.assertEqual(rejected.context["form"]["pet_ids"].value(), self.data["pet_ids"])

    def test_capacity_change_after_review_remains_guarded_and_links_back(self):
        self.client.post(reverse("hotel:booking_stay"), self.data)
        token = self.client.session["booking_data"]["intent_token"]
        self.client.post(reverse("hotel:booking_services"), {"intent_token": token})
        review = self.client.get(reverse("hotel:booking_review"))
        self.occupy()
        response = self.client.post(
            reverse("hotel:booking_confirm"),
            {
                "terms_accepted": True,
                "intent_token": token,
                "draft_revision": review.context["draft_revision"],
                "review_revision": review.context["review_revision"],
            },
            follow=True,
        )
        self.assertContains(response, "full for one or more selected nights")
        self.assertContains(
            response, f'<a class="font-bold underline" href="{reverse("hotel:booking_stay")}">'
        )
        back = self.client.get(reverse("hotel:booking_stay"))
        self.assertEqual(back.context["form"]["pet_ids"].value(), self.data["pet_ids"])
        self.assertEqual(back.context["form"]["start_date"].value(), str(self.start))

    def test_invalid_offer_query_and_post_never_raise(self):
        for value in ("invalid", "9" * 100, "9223372036854775808", "999999999", "１２"):
            with self.subTest(value=value):
                self.assertEqual(
                    self.client.get(reverse("hotel:booking_stay"), {"offer": value}).status_code,
                    200,
                )
                response = self.client.post(
                    reverse("hotel:booking_stay"), {**self.data, "offer_id": value}
                )
                self.assertContains(response, "no longer available")

    def test_summary_links_use_actual_controls_and_hidden_errors_have_no_link(self):
        response = self.client.post(
            reverse("hotel:booking_stay"),
            {
                "offer_id": "invalid",
                "pet_ids": [],
                "start_date": "bad",
                "end_date": "bad",
                "intent_token": "bad",
            },
        )
        summary = re.search(r"data-error-focus>(.*?)</div>", response.content.decode(), re.S).group(
            1
        )
        for target in (
            f"#stay-{self.offer.pk}",
            f"#pet-{self.dogs[0].pk}",
            "#start_date",
            "#end_date",
        ):
            self.assertIn(f'href="{target}"', summary)
        self.assertNotIn('href="#id_intent_token"', summary)
        self.assertIn("Booking:", summary)
        self.assertNotIn("__all__", summary)

    def test_summary_does_not_link_to_absent_choices(self):
        empty_customer = create_account(username="no-choices")
        self.client.force_login(empty_customer.user)
        self.offer.is_active = False
        self.offer.save(update_fields=["is_active"])
        response = self.client.post(
            reverse("hotel:booking_stay"),
            {"offer_id": "invalid", "pet_ids": [], "start_date": "bad", "end_date": "bad"},
        )
        summary = re.search(r"data-error-focus>(.*?)</div>", response.content.decode(), re.S).group(
            1
        )
        self.assertNotIn('href="#stay-', summary)
        self.assertNotIn('href="#pet-', summary)
        self.assertNotIn('href="#start_date"', summary)
        self.assertNotIn('href="#end_date"', summary)
        self.assertContains(response, "Accommodation options are being updated.")
        self.assertNotContains(response, "Add a dog before continuing")
        self.assertNotContains(response, reverse("pets:create"))

    def test_summary_without_dogs_does_not_link_to_controls_not_rendered(self):
        empty_customer = create_account(username="no-dogs-with-offer")
        self.client.force_login(empty_customer.user)
        response = self.client.post(
            reverse("hotel:booking_stay"),
            {"offer_id": "invalid", "pet_ids": [], "start_date": "bad", "end_date": "bad"},
        )
        summary = re.search(r"data-error-focus>(.*?)</div>", response.content.decode(), re.S).group(
            1
        )
        self.assertNotIn('href="#', summary)
        self.assertContains(response, "Add a dog before continuing with the booking.")
        self.assertContains(response, reverse("pets:create"))
