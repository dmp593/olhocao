from datetime import date, timedelta
from unittest.mock import patch

from django.test import TestCase
from django.urls import reverse

from backoffice.services.bookings import hotel_movement_groups, upcoming_hotel_movements
from hotel.models import BookingStatus
from hotel.tests.factories import create_account, create_booking, create_catalog_item, create_pet


class HotelOperationsPanelTests(TestCase):
    today = date(2027, 1, 8)

    @classmethod
    def setUpTestData(cls):
        cls.staff = create_account(username="hotel-operator", staff=True)
        cls.customer = create_account(username="hotel-family")
        cls.room = create_catalog_item(name="Garden room", remote_id="hotel-board-room")

    def setUp(self):
        self.client.force_login(self.staff.user)
        clock = patch("django.utils.timezone.localdate", return_value=self.today)
        clock.start()
        self.addCleanup(clock.stop)
        self.url = reverse("backoffice:dashboard")

    def stay(self, dog, from_days, to_days, *, status=BookingStatus.PAID, care=""):
        pet = create_pet(self.customer, name=dog)
        pet.medication = care
        pet.save(update_fields=("medication",))
        _, stay = create_booking(self.customer, pet=pet, status=status, stay_item=self.room)
        stay.start_date = self.today + timedelta(days=from_days)
        stay.end_date = self.today + timedelta(days=to_days)
        stay.save(update_fields=("start_date", "end_date"))
        return stay

    def test_today_groups_confirmed_dogs_once_and_exposes_care(self):
        arrival = self.stay("Luna", 0, 3, care="Tablet with breakfast")
        staying = self.stay("Milo", -2, 1, status=BookingStatus.COMPLIMENTARY)
        departing = self.stay("Nina", -4, 0)
        self.stay("Pending dog", 0, 4, status=BookingStatus.PENDING, care="Pending note")
        self.stay("Cancelled dog", -2, 0, status=BookingStatus.CANCELLED)
        self.stay("Yesterday dog", -4, -1)

        with self.assertNumQueries(1):
            groups = hotel_movement_groups(self.today)
        self.assertEqual(groups["arrivals"], [arrival])
        self.assertEqual(groups["staying"], [staying])
        self.assertEqual(groups["departures"], [departing])
        self.assertEqual(groups["care"], [arrival])

        panel = self.client.get(self.url)
        self.assertContains(panel, "Tablet with breakfast", count=1)
        self.assertNotContains(panel, "Pending dog")
        self.assertNotContains(panel, "Cancelled dog")
        self.assertNotContains(panel, "Yesterday dog")
        self.assertContains(panel, "?view=all")
        care = self.client.get(self.url, {"view": "care"})
        self.assertContains(care, '<details class="hotel-ops-care" open>', html=False)
        self.assertContains(care, "Tablet with breakfast")
        self.assertNotContains(care, "Milo")

    def test_next_seven_days_lists_each_stay_by_next_confirmed_movement(self):
        leaving = self.stay("Departure", -2, 1)
        arrival = self.stay("Arrival", 2, 5)
        edge = self.stay("Last day", 7, 9)
        self.stay("Out of range", 8, 10)
        self.stay("Not confirmed", 1, 2, status=BookingStatus.PENDING)
        self.stay("Today only", -4, 0)

        self.assertEqual(list(upcoming_hotel_movements(self.today)), [leaving, arrival, edge])
        response = self.client.get(self.url, {"view": "upcoming"})
        self.assertContains(response, "Expected arrival")
        self.assertContains(response, "Expected departure")
        self.assertNotContains(response, "Out of range")

    def test_history_is_available_without_movements_and_searches_by_reference(self):
        old = self.stay("History dog", -6, -1)
        today = self.client.get(self.url)
        self.assertContains(today, "All bookings")
        self.assertContains(today, "No arrivals expected today.")
        matching = self.client.get(self.url, {"q": f"#{old.booking_id}"})
        self.assertEqual(matching.context["hotel_view"], "all")
        self.assertEqual(list(matching.context["stays"]), [old])

    def test_booking_details_keep_the_active_hotel_tab_and_filters(self):
        stay = self.stay("Filipa & Mimo", 0, 5)
        search_url = reverse(
            "backoffice:dashboard",
            query={"view": "all", "q": "Filipa & Mimo", "booking_status": "paid"},
        )
        return_url = f"{search_url}#hotel-dog-{stay.pk}"
        detail_url = reverse(
            "hotel:booking_detail",
            args=(stay.booking_id,),
            query={"next": return_url},
        )
        results = self.client.get(search_url)
        self.assertContains(results, f'id="hotel-dog-{stay.pk}"')
        self.assertContains(results, detail_url + f"#stay-{stay.pk}-media")
        for route, pk in (
            ("pets:detail", stay.pet_id),
            ("backoffice:user_detail", self.customer.user_id),
        ):
            profile_url = reverse(route, args=(pk,), query={"next": return_url})
            self.assertContains(results, f'href="{profile_url}"')

        detail = self.client.get(detail_url)
        self.assertEqual(detail.context["hotel_management_url"], return_url)
        external = reverse(
            "hotel:booking_detail",
            args=(stay.booking_id,),
            query={"next": "https://example.invalid/backoffice/dashboard/?view=all"},
        )
        self.assertEqual(self.client.get(external).context["hotel_management_url"], self.url)

    def test_staff_profile_links_keep_the_payment_origin_of_the_booking(self):
        stay = self.stay("Payment dog", 0, 5)
        payments = reverse("backoffice:payments", query={"type": "hotel", "state": "attention"})
        booking_url = reverse(
            "hotel:booking_detail", args=(stay.booking_id,), query={"next": payments}
        )
        detail = self.client.get(booking_url)
        self.assertEqual(detail.context["payments_return_url"], payments)
        for route, pk, fragment in (
            ("pets:detail", stay.pet_id, f"stay-{stay.pk}"),
            ("backoffice:user_detail", self.customer.user_id, "booking-customer-title"),
        ):
            profile_url = reverse(route, args=(pk,), query={"next": f"{booking_url}#{fragment}"})
            self.assertContains(detail, f'href="{profile_url}"')

    def test_dog_specific_links_open_booking_details_care_and_gallery(self):
        stay = self.stay("Alpha", 0, 2, care="Alpha care")
        other = self.stay("Bravo", 0, 2, care="Bravo care")
        other.booking = stay.booking
        other.save(update_fields=("booking",))
        panel = self.client.get(self.url)
        detail_url = reverse("hotel:booking_detail", args=(stay.booking_id,))
        for dog_stay in (stay, other):
            operational_url = reverse(
                "hotel:booking_detail",
                args=(stay.booking_id,),
                query={"next": f"{self.url}#hotel-dog-{dog_stay.pk}"},
            )
            self.assertContains(panel, f'href="{operational_url}#stay-{dog_stay.pk}-care"')
            self.assertContains(panel, f'href="{operational_url}#stay-{dog_stay.pk}-media"')
            self.assertContains(panel, f'href="{operational_url}#stay-{dog_stay.pk}"')
            self.assertContains(panel, reverse("pets:detail", args=(dog_stay.pet_id,)))

        staff_detail = self.client.get(detail_url)
        self.assertContains(staff_detail, f'id="stay-{other.pk}-media"')
        self.assertContains(staff_detail, f'id="stay-{other.pk}-care"')
        self.assertContains(staff_detail, "Published files are visible to")
        self.client.force_login(self.customer.user)
        customer_detail = self.client.get(detail_url)
        self.assertContains(customer_detail, f'id="stay-{other.pk}-media"')
        self.assertNotContains(customer_detail, 'data-can-edit="true"')
        self.assertNotContains(customer_detail, "Alpha care")
        self.assertEqual(self.client.get(self.url).status_code, 403)

        another_customer = create_account(username="other-hotel-customer")
        self.client.force_login(another_customer.user)
        self.assertEqual(self.client.get(detail_url).status_code, 404)
