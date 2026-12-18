from datetime import timedelta

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from activities.models import CreditLedgerEntry, EntitlementStatus, LedgerReason
from activities.services.reservations import reserve_session
from activities.tests.factories import create_offering, create_session
from hotel.tests.factories import create_account, create_pet


class CustomerDashboardJourneyTests(TestCase):
    def setUp(self):
        self.customer = create_account()
        self.client.force_login(self.customer.user)

    def test_account_without_dogs_offers_one_first_step_and_catalogues(self):
        response = self.client.get(reverse("accounts:dashboard"))

        self.assertContains(response, "Add your first dog", count=1)
        self.assertContains(
            response, f'href="{reverse("pets:create", query={"return": "overview"})}"'
        )
        self.assertContains(response, "Explore services")
        self.assertNotContains(response, "Book hotel")
        self.assertNotContains(response, 'id="dashboard-bookings-title"')

    def test_only_usable_pack_offers_direct_booking(self):
        dog = create_pet(self.customer)
        offering = create_offering()
        active = self.create_plan(offering, dog, "Current pack", 5)
        exhausted = self.create_plan(offering, dog, "Used pack", 0)
        expired = self.create_plan(
            offering, dog, "Expired pack", 2, end=timezone.now() - timedelta(days=1)
        )
        expected_url = reverse("activities:session_list", query={"entitlement": active.pk})

        for page in ("accounts:dashboard", "activities:portal"):
            with self.subTest(page=page):
                response = self.client.get(reverse(page))

                self.assertContains(response, f'href="{expected_url}"', count=1)
                self.assertContains(response, "5 daycare days left")
                self.assertContains(response, "No uses left")
                self.assertContains(response, "Expired pack")
                for plan in (expired, exhausted):
                    invalid_url = reverse("activities:session_list", query={"entitlement": plan.pk})
                    self.assertNotContains(response, f'href="{invalid_url}"')

    def test_summary_highlights_the_next_activity_reservation(self):
        dog = create_pet(self.customer)
        offering = create_offering()
        entitlement = self.create_plan(offering, dog, "Current pack", 5)
        session = create_session(catalog_type=offering.catalog_type)
        reserve_session(entitlement=entitlement, session=session, actor=self.customer.user)

        response = self.client.get(reverse("accounts:dashboard"))

        self.assertContains(response, "Next session")
        self.assertContains(response, session.title)
        self.assertContains(
            response, f'href="{reverse("activities:portal")}#upcoming-sessions-heading"'
        )

    def test_first_dog_from_overview_returns_to_services(self):
        create_url = reverse("pets:create", query={"return": "overview"})
        response = self.client.post(
            create_url,
            {"name": "Luna", "breed": "Mixed Breed", "gender": "F", "birthdate": "2022-01-03"},
            follow=True,
        )

        self.assertRedirects(response, reverse("accounts:dashboard"))
        self.assertContains(response, "Luna")
        self.assertContains(response, "Book hotel")
        self.assertContains(response, "Explore daycare and training")
        self.assertNotContains(response, "Add your first dog")

    def create_plan(self, offering, dog, name, credits, *, end=None):
        entitlement = offering.entitlements.create(
            customer=self.customer,
            pet=dog,
            status=EntitlementStatus.ACTIVE,
            item_name_snapshot=name,
            unit_price_eur_snapshot=offering.price_eur,
            merchant_reference=name,
            current_period_end=end,
        )
        if credits:
            CreditLedgerEntry.objects.create(
                entitlement=entitlement,
                delta=credits,
                reason=LedgerReason.PURCHASE,
                idempotency_key=f"test-credit-{entitlement.pk}",
            )
        return entitlement


class CustomerDogJourneyTests(TestCase):
    def setUp(self):
        self.customer = create_account()
        self.dog = create_pet(self.customer)
        self.client.force_login(self.customer.user)

    def test_list_links_to_the_profile_before_exposing_removal(self):
        detail_url = reverse("pets:detail", args=(self.dog.pk,))
        delete_url = reverse("pets:delete", args=(self.dog.pk,))

        listing = self.client.get(reverse("pets:list"))
        profile = self.client.get(detail_url)

        self.assertContains(listing, f'href="{detail_url}"')
        self.assertNotContains(listing, f'href="{delete_url}"')
        self.assertContains(profile, f'href="{delete_url}"')

    def test_editing_from_the_profile_returns_to_the_updated_profile(self):
        detail_url = reverse("pets:detail", args=(self.dog.pk,))
        edit_url = reverse("pets:update", args=(self.dog.pk,), query={"from": "profile"})

        profile = self.client.get(detail_url)
        self.assertContains(profile, f'href="{edit_url}"')
        response = self.client.post(
            edit_url,
            {
                "name": "Luna",
                "breed": self.dog.breed,
                "gender": self.dog.gender,
                "birthdate": self.dog.birthdate.isoformat(),
            },
        )

        self.assertRedirects(response, detail_url)
        self.assertContains(self.client.get(detail_url), "Luna")
