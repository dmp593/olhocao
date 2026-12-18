from datetime import timedelta
from unittest.mock import patch
from urllib.parse import quote

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from activities.models import (
    ActivityReservation,
    EntitlementStatus,
    OfferingMode,
    ReservationStatus,
    SubscriptionCycle,
    SubscriptionCycleStatus,
    SubscriptionManagementAction,
    SubscriptionManagementEvent,
    Trainer,
)
from activities.services.reservations import reservation_access_warning
from activities.tests.factories import create_offering, create_session
from hotel.tests.factories import create_account, create_pet


class ActivitySessionDetailTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.staff = create_account(username="roster-staff", staff=True).user
        cls.customer = create_account(username="roster-owner")
        cls.offering = create_offering(mode=OfferingMode.SUBSCRIPTION)
        cls.future = create_session(catalog_type=cls.offering.catalog_type)
        cls.started = create_session(catalog_type=cls.offering.catalog_type, starts_in_days=-1)

    def setUp(self):
        self.client.force_login(self.staff)

    def reservation(self, session, dog, *, status=ReservationStatus.BOOKED):
        pet = create_pet(self.customer, name=dog)
        entitlement = self.offering.entitlements.create(
            customer=self.customer,
            pet=pet,
            status=EntitlementStatus.ACTIVE,
            item_name_snapshot="ATL",
            unit_price_eur_snapshot=self.offering.price_eur,
            merchant_reference=f"roster-{pet.pk}",
        )
        return ActivityReservation.objects.create(
            session=session, pet=pet, entitlement=entitlement, status=status
        )

    def detail_url(self, session, **query):
        return reverse("backoffice:activity_session_detail", args=(session.pk,), query=query)

    def test_staff_can_see_participants_contacts_care_and_separate_editing(self):
        booked = self.reservation(self.future, "Pipa")
        cancelled = self.reservation(self.future, "Tico", status=ReservationStatus.CANCELLED)
        booked.pet.photo = "pets/fake-profile.webp"
        booked.pet.medication = "Bring the care note."
        booked.pet.allergies = "Avoid example treats."
        booked.pet.notes = "Tell the owner if there is a change."
        booked.pet.save(update_fields=("photo", "medication", "allergies", "notes"))
        self.future.trainers.add(Trainer.objects.create(name="Treinadora Marta"))
        origin = reverse("backoffice:overview", fragment="today-sessions")

        response = self.client.get(
            self.detail_url(self.future, next=origin), HTTP_ACCEPT_LANGUAGE="en"
        )

        self.assertEqual(response.context["participants"], [booked])
        self.assertEqual(response.context["cancellations"], [cancelled])
        self.assertEqual(response.context["return_url"], origin)
        self.assertContains(response, "Edit session")
        self.assertContains(response, "Treinadora Marta")
        self.assertContains(response, reverse("pets:photo", args=(booked.pet_id,)))
        self.assertContains(response, reverse("pets:detail", args=(booked.pet_id,)))
        self.assertContains(
            response, reverse("backoffice:user_detail", args=(self.customer.user_id,))
        )
        self.assertContains(response, f"tel:{self.customer.billing_phone}")
        self.assertContains(response, f"mailto:{self.customer.user.email}")
        self.assertContains(response, booked.pet.medication)
        self.assertContains(response, booked.pet.allergies)
        self.assertContains(response, booked.pet.notes)
        self.assertContains(
            response, reverse("backoffice:activity_reservation_cancel", args=(booked.pk,))
        )
        self.assertNotContains(
            response, reverse("backoffice:activity_reservation_status", args=(booked.pk,))
        )
        self.assertNotContains(
            response, reverse("backoffice:activity_reservation_cancel", args=(cancelled.pk,))
        )
        edit = self.client.get(response.context["edit_url"])
        self.assertEqual(edit.context["return_url"], response.context["session_url"])

        self.client.force_login(self.customer.user)
        forbidden = self.client.get(self.detail_url(self.future))
        self.assertEqual(forbidden.status_code, 403)
        self.assertNotContains(forbidden, booked.pet.medication, status_code=403)

    def test_participant_profile_links_preserve_the_filtered_calendar_and_roster_row(self):
        booked = self.reservation(self.future, "Pipa")
        calendar = reverse(
            "backoffice:calendar",
            query={
                "from": timezone.localdate(self.future.starts_at),
                "service": self.future.catalog_type_id,
            },
        )
        response = self.client.get(self.detail_url(self.future, next=calendar))
        roster = self.detail_url(self.future, next=f"{calendar}#calendar-session-{self.future.pk}")
        destination = quote(f"{roster}#participant-{booked.pk}", safe="")
        pet = reverse("pets:detail", args=(booked.pet_id,))
        tutor = reverse("backoffice:user_detail", args=(self.customer.user_id,))

        self.assertContains(response, f'href="{pet}?next={destination}"', count=1)
        self.assertContains(response, f'href="{tutor}?next={destination}"', count=1)

    def test_attendance_and_cancellation_return_to_the_same_roster(self):
        present = self.reservation(self.started, "Figo")
        early = self.reservation(self.future, "Lua")
        origin = reverse("backoffice:calendar", query={"service": self.future.catalog_type_id})
        started = self.client.get(self.detail_url(self.started, next=origin))
        present_path = reverse("backoffice:activity_reservation_status", args=(present.pk,))
        self.assertContains(started, present_path)
        present_url = started.context["participants"][0].attendance_return_url
        self.assertTrue(present_url.endswith(f"#participant-{present.pk}"))
        response = self.client.post(
            present_path,
            {
                "status": ReservationStatus.ATTENDED,
                "next": present_url,
            },
        )
        self.assertRedirects(response, present_url, fetch_redirect_response=False)
        marked = self.client.get(response.url, HTTP_ACCEPT_LANGUAGE="en")
        self.assertContains(marked, "Reservation status updated.", count=1)
        self.assertEqual(marked.context["roster_page_messages"], [])
        self.assertTrue(marked.context["participants"][0].roster_messages)
        self.assertNotContains(self.client.get(response.url), "Reservation status updated.")
        present.refresh_from_db()
        self.assertEqual(present.status, ReservationStatus.ATTENDED)

        upcoming = self.client.get(self.detail_url(self.future, next=origin))
        cancel_path = reverse("backoffice:activity_reservation_cancel", args=(early.pk,))
        cancel_url = upcoming.context["cancellation_return_url"]
        self.assertTrue(cancel_url.endswith("#participants"))
        cancel = self.client.get(cancel_path, {"next": cancel_url})
        self.assertEqual(cancel.context["return_url"], cancel_url)
        response = self.client.post(
            cancel_path,
            {
                "reason": "Tutor pediu o cancelamento",
                "next": cancel_url,
            },
        )
        self.assertRedirects(response, cancel_url, fetch_redirect_response=False)
        cancelled = self.client.get(response.url, HTTP_ACCEPT_LANGUAGE="en")
        self.assertEqual(cancelled.context["participants"], [])
        self.assertEqual(cancelled.context["cancellations"], [early])
        self.assertContains(cancelled, "Reservation cancelled.", count=1)
        self.assertTrue(cancelled.context["roster_messages"])
        early.refresh_from_db()
        self.assertEqual(early.status, ReservationStatus.CANCELLED)

    def test_prefetched_attendance_warning_matches_live_rules_and_queries_do_not_grow(self):
        resumed = self.reservation(self.started, "Milo")
        held = self.reservation(self.started, "Bia")
        resume_at = self.started.starts_at - timedelta(hours=5)
        for booking in (resumed, held):
            with patch("django.utils.timezone.now", return_value=resume_at - timedelta(days=1)):
                SubscriptionManagementEvent.objects.create(
                    entitlement=booking.entitlement,
                    action=SubscriptionManagementAction.SUSPENDED,
                )
            with patch("django.utils.timezone.now", return_value=resume_at - timedelta(hours=1)):
                SubscriptionManagementEvent.objects.create(
                    entitlement=booking.entitlement,
                    action=SubscriptionManagementAction.RESUME_SCHEDULED,
                    details={"resume_at": resume_at.isoformat()},
                )
        SubscriptionCycle.objects.create(
            entitlement=resumed.entitlement,
            provider_cycle_id="roster-resumed",
            status=SubscriptionCycleStatus.PAID,
            period_start=resume_at,
            amount_eur=20,
        )
        SubscriptionCycle.objects.create(
            entitlement=held.entitlement,
            provider_cycle_id="roster-missing-window",
            status=SubscriptionCycleStatus.PAID,
            amount_eur=20,
        )
        with CaptureQueriesContext(connection) as initial:
            response = self.client.get(self.detail_url(self.started), HTTP_ACCEPT_LANGUAGE="en")
        self.assertContains(response, "This reservation was on hold when the session started.")
        expected = {
            booking.pk: reservation_access_warning(
                booking.entitlement, self.started.starts_at, check_history=True, for_staff=True
            )
            for booking in (resumed, held)
        }
        actual = {
            booking.pk: booking.access_warning for booking in response.context["participants"]
        }
        self.assertEqual(actual, expected)
        for index in range(5):
            self.reservation(self.started, f"Dog {index}")
        with CaptureQueriesContext(connection) as larger:
            more = self.client.get(self.detail_url(self.started))
        self.assertEqual(len(more.context["participants"]), 7)
        self.assertEqual(len(larger), len(initial))

    def test_staff_can_correct_attendance_both_ways_with_the_same_anchored_action(self):
        present = self.reservation(self.started, "Figo", status=ReservationStatus.ATTENDED)
        self.reservation(self.started, "Lara")
        self.reservation(self.started, "Milo", status=ReservationStatus.CANCELLED)
        roster = self.detail_url(self.started)
        mark = reverse("backoffice:activity_reservation_status", args=(present.pk,))
        return_url = f"{roster}#participant-{present.pk}"

        initial = self.client.get(roster, HTTP_ACCEPT_LANGUAGE="en")
        self.assertContains(initial, "Correct attendance")
        self.assertNotContains(initial, "places reserved")
        self.assertContains(initial, "Mark Figo absent")
        self.assertContains(initial, "1 dog present")
        self.assertContains(initial, "0 absences")
        self.assertContains(initial, "1 dog to mark")
        self.assertContains(initial, f'value="{return_url}"')

        absent = self.client.post(mark, {"status": ReservationStatus.NO_SHOW, "next": return_url})
        self.assertRedirects(absent, return_url, fetch_redirect_response=False)
        absent_roster = self.client.get(absent.url, HTTP_ACCEPT_LANGUAGE="en")
        self.assertContains(absent_roster, "1 absence")
        self.assertContains(absent_roster, "Mark Figo present")
        self.assertContains(absent_roster, "Reservation status updated.", count=1)

        corrected = self.client.post(
            mark, {"status": ReservationStatus.ATTENDED, "next": return_url}
        )
        self.assertRedirects(corrected, return_url, fetch_redirect_response=False)
        present.refresh_from_db()
        self.assertEqual(present.status, ReservationStatus.ATTENDED)
        self.assertEqual(present.events.count(), 2)

    def test_blocked_access_prevents_correcting_an_absence_to_presence(self):
        absent = self.reservation(self.started, "Figo", status=ReservationStatus.NO_SHOW)
        absent.entitlement.access_blocked_at = self.started.starts_at - timedelta(days=1)
        absent.entitlement.save(update_fields=("access_blocked_at",))
        roster = self.detail_url(self.started)
        response = self.client.get(roster, HTTP_ACCEPT_LANGUAGE="en")
        self.assertNotContains(response, "Mark Figo present")
        self.assertContains(response, "This reservation is on hold.")

        mark = reverse("backoffice:activity_reservation_status", args=(absent.pk,))
        target = f"{roster}#participant-{absent.pk}"
        rejected = self.client.post(mark, {"status": ReservationStatus.ATTENDED, "next": target})
        self.assertRedirects(rejected, target, fetch_redirect_response=False)
        absent.refresh_from_db()
        self.assertEqual(absent.status, ReservationStatus.NO_SHOW)
        self.assertFalse(absent.events.exists())
