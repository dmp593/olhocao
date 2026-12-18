from urllib.parse import urlencode

from django.test import TestCase
from django.urls import reverse

from activities.tests.factories import create_offering
from hotel.tests.factories import create_account, create_catalog_item, create_catalog_offer
from pets.models import Pet


class FirstDogReturnTests(TestCase):
    def setUp(self):
        self.customer = create_account(username="first-dog-customer")
        self.stay = create_catalog_offer(create_catalog_item(remote_id="first-dog-stay"))
        self.activity = create_offering(remote_id="first-dog-activity")
        self.client.force_login(self.customer.user)
        self.valid_dog = {
            "name": "Luna",
            "breed": "Mixed Breed",
            "gender": "F",
            "birthdate": "2020-01-02",
        }

    def create_url(self, kind, offer, **extra):
        return reverse("pets:create") + "?" + urlencode({"return": kind, "offer": offer, **extra})

    def test_hotel_and_activity_return_to_same_valid_offer_after_form_error(self):
        other_stay = create_catalog_offer(create_catalog_item(remote_id="first-dog-other-stay"))
        for kind, offering in (("hotel", self.stay), ("activity", self.activity)):
            with self.subTest(kind=kind):
                Pet.objects.filter(owner=self.customer).delete()
                if kind == "hotel":
                    source = reverse("hotel:booking_stay") + f"?offer={offering.pk}"
                    target = reverse("hotel:booking_stay") + f"?offer={offering.pk}"
                else:
                    source = reverse("activities:purchase", args=[offering.pk])
                    target = source
                page = self.client.get(source)
                self.assertContains(page, self.create_url(kind, offering.pk).replace("&", "&amp;"))
                if kind == "hotel":
                    self.assertContains(page, "return=hotel", count=1)
                    self.assertContains(page, "Choose another accommodation")
                    self.assertNotContains(page, "Select Accommodation")
                    self.assertNotContains(page, f"return=hotel&amp;offer={other_stay.pk}")
                    choices = self.client.get(reverse("hotel:booking_stay"), {"choose": "1"})
                    self.assertContains(choices, "return=hotel", count=2)
                self.assertContains(page, "Add a dog before continuing")
                self.assertNotContains(page, 'name="pet"')
                self.assertNotContains(page, 'name="start_date"')
                create_url = self.create_url(kind, offering.pk)
                error = self.client.post(create_url, {"name": ""})
                self.assertEqual(error.status_code, 200)
                self.assertContains(error, "This field is required")
                result = self.client.post(create_url, self.valid_dog)
                self.assertRedirects(result, target)
                after = self.client.get(target)
                self.assertContains(after, "Luna")
                if kind == "hotel":
                    self.assertEqual(
                        str(after.context["form"]["offer_id"].value()), str(offering.pk)
                    )

    def test_unavailable_or_untrusted_return_falls_back_to_dog_list(self):
        for value in ("https://evil.example/", "//evil.example/", "hotel"):
            with self.subTest(value=value):
                url = self.create_url(value, "9" * 100)
                self.assertRedirects(self.client.post(url, self.valid_dog), reverse("pets:list"))
        self.stay.is_active = False
        self.stay.save(update_fields=["is_active"])
        self.assertRedirects(
            self.client.post(self.create_url("hotel", self.stay.pk), self.valid_dog),
            reverse("pets:list"),
        )

    def test_assisted_return_requires_the_selected_owner(self):
        staff = create_account(username="first-dog-staff", staff=True)
        other = create_account(username="different-owner")
        self.client.force_login(staff.user)
        session = self.client.session
        session["assisted_customer_id"] = self.customer.pk
        session.save()
        for kind, offer in (("hotel", self.stay), ("activity", self.activity)):
            with self.subTest(kind=kind):
                url = self.create_url(kind, offer.pk, owner=self.customer.pk)
                page = self.client.get(url)
                self.assertEqual(page.context["form"]["owner"].value(), self.customer.pk)
                target = (
                    reverse("hotel:booking_stay") + f"?offer={offer.pk}"
                    if kind == "hotel"
                    else reverse("activities:purchase", args=[offer.pk])
                )
                response = self.client.post(url, {**self.valid_dog, "owner": self.customer.pk})
                self.assertRedirects(response, target)
                mismatched = self.client.post(url, {**self.valid_dog, "owner": other.pk})
                self.assertNotEqual(mismatched.url, target)
