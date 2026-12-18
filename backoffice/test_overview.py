import re
from datetime import UTC, date, datetime, timedelta
from unittest.mock import patch

from django.test import TestCase
from django.urls import reverse

from activities.models import (
    ActivityReservation,
    ActivitySession,
    EntitlementStatus,
    OfferingMode,
    ServiceFulfilment,
    ServiceFulfilmentStatus,
    Trainer,
)
from activities.tests.factories import create_offering
from hotel.models import BookingStatus
from hotel.tests.factories import create_account, create_booking, create_catalog_item, create_pet


class ManagementOverviewTests(TestCase):
    now = datetime(2027, 7, 26, 10, tzinfo=UTC)
    today = date(2027, 7, 26)

    @classmethod
    def setUpTestData(cls):
        cls.staff = create_account(username="overview-staff", staff=True).user
        cls.customer = create_account(username="overview-customer")
        cls.pet = create_pet(cls.customer, name="Pingo")
        cls.offering = create_offering(mode=OfferingMode.SUBSCRIPTION)

    def setUp(self):
        clock = patch("django.utils.timezone.now", return_value=self.now)
        clock.start()
        self.addCleanup(clock.stop)
        self.client.force_login(self.staff)

    def subscription(self, customer=None, pet=None):
        customer = customer or self.customer
        return self.offering.entitlements.create(
            customer=customer,
            pet=pet or self.pet,
            status=EntitlementStatus.ACTIVE,
            item_name_snapshot="ATL mensal",
            unit_price_eur_snapshot=self.offering.price_eur,
            merchant_reference=f"overview-subscription-{customer.pk}",
        )

    def session(self, title, *, starts_at=None, cancelled=False):
        starts_at = starts_at or self.now
        return ActivitySession.objects.create(
            title=title,
            catalog_type=self.offering.catalog_type,
            starts_at=starts_at,
            ends_at=starts_at + timedelta(hours=2),
            is_cancelled=cancelled,
        )

    def test_staff_land_on_overview_and_requested_management_links_are_preserved(self):
        self.client.logout()
        overview = reverse("backoffice:overview")
        calendar = reverse("backoffice:calendar")
        credentials = {"username": self.staff.username, "password": "test-password-123"}
        self.assertRedirects(self.client.post(reverse("accounts:login"), credentials), overview)
        public = self.client.get(reverse("frontoffice:home"), HTTP_ACCEPT_LANGUAGE="en")
        self.assertContains(public, f'href="{overview}"')
        self.assertContains(public, "Open management")
        self.client.logout()
        self.assertRedirects(
            self.client.post(reverse("accounts:login"), {**credentials, "next": calendar}), calendar
        )
        self.client.force_login(self.customer.user)
        self.assertEqual(self.client.get(overview).status_code, 403)

    def test_overview_has_confirmed_arrivals_departures_and_local_sessions(self):
        stay_item = create_catalog_item()
        offset = (self.today - date.today()).days
        _, arrival = create_booking(
            self.customer, status=BookingStatus.PAID, start_in_days=offset, stay_item=stay_item
        )
        _, departure = create_booking(
            self.customer,
            status=BookingStatus.COMPLIMENTARY,
            start_in_days=offset - 3,
            stay_item=stay_item,
        )
        create_booking(self.customer, start_in_days=offset, stay_item=stay_item)
        session = self.session("Early session", starts_at=datetime(2027, 7, 25, 23, 30, tzinfo=UTC))
        self.session("Tomorrow", starts_at=datetime(2027, 7, 26, 23, 30, tzinfo=UTC))
        self.session("Cancelled", cancelled=True)
        trainer = Trainer.objects.create(name="Suse")
        session.trainers.set((trainer, Trainer.objects.create(name="Former", is_active=False)))
        plan = self.subscription()
        requested = ServiceFulfilment.objects.create(entitlement=plan, pet=self.pet)
        later_request = ServiceFulfilment.objects.create(
            entitlement=plan, pet=self.pet, preferred_date=self.today + timedelta(days=12)
        )
        earlier_request = ServiceFulfilment.objects.create(
            entitlement=plan, pet=self.pet, preferred_date=self.today + timedelta(days=1)
        )
        ServiceFulfilment.objects.create(
            entitlement=plan,
            pet=self.pet,
            status=ServiceFulfilmentStatus.SCHEDULED,
            scheduled_starts_at=self.now + timedelta(days=1),
        )

        response = self.client.get(reverse("backoffice:overview"), HTTP_ACCEPT_LANGUAGE="en")

        self.assertEqual(response.context["arrivals"], [arrival])
        self.assertEqual(response.context["departures"], [departure])
        self.assertEqual(list(response.context["sessions"]), [session])
        self.assertEqual(
            list(response.context["service_requests"]), [requested, earlier_request, later_request]
        )
        for movement, stay in (("arrivals", arrival), ("departures", departure)):
            movement_url = reverse("backoffice:dashboard", query={"view": movement})
            self.assertContains(
                response, f'href="{movement_url}#hotel-results">View {movement}</a>'
            )
            origin = f"{reverse('backoffice:overview')}#hotel-dog-{stay.pk}"
            for route, pk in (
                ("pets:detail", stay.pet_id),
                ("backoffice:user_detail", self.customer.user_id),
            ):
                profile_url = reverse(route, args=(pk,), query={"next": origin})
                self.assertContains(response, f'href="{profile_url}"')
            for fragment in (f"stay-{stay.pk}", f"stay-{stay.pk}-media"):
                stay_url = reverse(
                    "hotel:booking_detail",
                    args=(stay.booking_id,),
                    query={"next": origin},
                    fragment=fragment,
                )
                self.assertContains(response, f'href="{stay_url}"')
            detail = self.client.get(stay_url, HTTP_ACCEPT_LANGUAGE="en")
            self.assertEqual(detail.context["overview_return_url"], origin)
            self.assertContains(detail, "Back to today")
        self.assertContains(
            response, reverse("backoffice:service_fulfilment_detail", args=(requested.pk,))
        )
        with self.assertNumQueries(0):
            self.assertEqual(response.context["sessions"][0].active_trainers, [trainer])

    def test_sidebar_has_one_current_section_and_schedule_pages_share_their_tabs(self):
        for route, current, schedule in (
            ("overview", "overview", False),
            ("dashboard", "dashboard", False),
            ("calendar", "calendar", True),
            ("activities_dashboard", "calendar", True),
            ("session_series", "calendar", True),
            ("trainers", "calendar", True),
            ("closures", "calendar", True),
            ("subscriptions", "subscriptions", False),
            ("users_list", "users_list", False),
            ("site_settings", "site_content", False),
        ):
            with self.subTest(route=route):
                response = self.client.get(reverse(f"backoffice:{route}"))
                self.assertEqual(response.status_code, 200)
                page = response.content.decode()
                sidebar = re.search(
                    r'<nav id="management-navigation-menu"[^>]*>.*?</nav>', page, re.S
                )
                self.assertIsNotNone(sidebar)
                self.assertEqual(sidebar[0].count("aria-current="), 1)
                current_url = reverse(f"backoffice:{current}")
                self.assertRegex(sidebar[0], rf'aria-current="[^"]+" href="{current_url}"')
                tabs = re.search(
                    r'<nav class="management-calendar-links"[^>]*>.*?</nav>', page, re.S
                )
                self.assertEqual(tabs is not None, schedule)
                if tabs:
                    self.assertEqual(tabs[0].count("aria-current="), 1)

    def test_reservation_actions_match_the_sessions_start(self):
        plan = self.subscription()
        past_session = self.session("Past", starts_at=self.now - timedelta(hours=1))
        future_session = self.session("Future", starts_at=self.now + timedelta(hours=1))
        past = ActivityReservation.objects.create(
            session=past_session, entitlement=plan, pet=self.pet
        )
        future = ActivityReservation.objects.create(
            session=future_session, entitlement=plan, pet=self.pet
        )
        response = self.client.get(reverse("backoffice:activities_dashboard"))

        self.assertContains(
            response, reverse("backoffice:activity_reservation_status", args=(past.pk,))
        )
        self.assertNotContains(
            response, reverse("backoffice:activity_reservation_cancel", args=(past.pk,))
        )
        self.assertContains(
            response, reverse("backoffice:activity_reservation_cancel", args=(future.pk,))
        )
        self.assertNotContains(
            response, reverse("backoffice:activity_reservation_status", args=(future.pk,))
        )

    def test_subscription_search_precedes_capacity_and_keeps_real_filters(self):
        plan = self.subscription()
        other = create_account(username="other-subscription-user")
        self.subscription(other, create_pet(other, name="Luna"))
        response = self.client.get(
            reverse("backoffice:subscriptions"), {"q": self.pet.name}, HTTP_ACCEPT_LANGUAGE="en"
        )

        self.assertEqual(list(response.context["subscriptions"]), [plan])
        self.assertFalse(response.context["show_capacity"])
        page = response.content.decode()
        self.assertLess(page.index("Find subscriptions"), page.index("Search results"))
        self.assertLess(page.index("Search results"), page.index("Resource planning"))
