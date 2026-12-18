from datetime import date, datetime, time, timedelta
from unittest.mock import patch
from urllib.parse import quote

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import IntegrityError
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.forms import SignUpForm, UserChangeForm
from accounts.models import AccountEmailLock
from activities.models import (
    ActivityReservation,
    EntitlementStatus,
    OfferingMode,
    ServiceFulfilment,
    SessionSeries,
)
from activities.tests.factories import create_offering, create_session
from backoffice.forms import BookingStayFilterForm, CustomerInvitationForm
from backoffice.services.bookings import filtered_booking_stays
from catalog.models import CatalogWorkflow
from hotel.models import CatalogBookingKind
from hotel.tests.factories import add_booking_extra, create_account, create_booking, create_pet


class ManagementCustomerCalendarTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.staff = create_account(username="staff-operator", staff=True).user
        cls.customer = create_account(username="customer-owner")
        cls.customer.user.first_name = "Ana"
        cls.customer.user.last_name = "Costa"
        cls.customer.user.save(update_fields=["first_name", "last_name"])
        cls.dog = create_pet(cls.customer, name="Lua")
        create_pet(cls.customer, name="Lua Nova")
        archived = create_pet(cls.customer, name="Sombra")
        archived.deleted_at = timezone.now()
        archived.save(update_fields=["deleted_at"])

    def setUp(self):
        self.client.force_login(self.staff)

    def test_customer_search_matches_full_name_and_dogs_without_duplicate_rows(self):
        url = reverse("backoffice:users_list")
        for value in ("Ana Costa", "Lua", self.customer.user.email, self.customer.tax_number):
            with self.subTest(value=value):
                response = self.client.get(url, {"q": value})
                self.assertEqual(list(response.context["users"]), [self.customer.user])
                self.assertContains(response, "Lua Nova")
        response = self.client.get(url, {"q": "Sombra"})
        self.assertEqual(list(response.context["users"]), [])

    def test_customer_profile_does_not_render_archived_dogs_or_another_staff_account(self):
        response = self.client.get(reverse("backoffice:user_detail", args=(self.customer.user_id,)))
        self.assertContains(response, "Lua Nova")
        self.assertNotContains(response, "Sombra")
        other_staff = create_account(username="other-staff", staff=True).user
        for route in ("user_detail", "user_edit", "customer_documents", "user_toggle_active"):
            with self.subTest(route=route):
                url = reverse(f"backoffice:{route}", args=(other_staff.pk,))
                response = (
                    self.client.post(url) if route == "user_toggle_active" else self.client.get(url)
                )
                self.assertEqual(response.status_code, 404)
        self.assertEqual(
            self.client.get(reverse("backoffice:user_detail", args=(999999,))).status_code, 404
        )

    def test_password_change_link_is_only_for_the_own_profile(self):
        change_url = reverse("accounts:password_change")
        own = self.client.get(reverse("backoffice:user_edit", args=(self.staff.pk,)))
        self.assertContains(own, change_url)
        customer = self.client.get(reverse("backoffice:user_edit", args=(self.customer.user_id,)))
        self.assertNotContains(customer, f'href="{change_url}">Change password')
        self.assertNotContains(customer, "ReadOnlyPasswordHash")
        self.client.force_login(self.customer.user)
        self.assertContains(self.client.get(reverse("accounts:user_change")), change_url)

    def test_documents_are_scoped_to_the_requested_customer(self):
        response = self.client.get(
            reverse("backoffice:customer_documents", args=(self.customer.user_id,))
        )
        self.assertEqual(response.context["user_obj"], self.customer.user)
        other = create_account(username="other-customer")
        self.client.force_login(other.user)
        self.assertEqual(
            self.client.get(
                reverse("backoffice:customer_documents", args=(self.customer.user_id,))
            ).status_code,
            403,
        )

    def test_calendar_clamps_both_date_limits_and_filters_the_service(self):
        url = reverse("backoffice:calendar")
        for start, expected in (("9999-12-01", date.max), ("0001-01-01", date(1, 2, 11))):
            with self.subTest(start=start):
                response = self.client.get(url, {"from": start})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.context["end_date"], expected)
        shown = create_session(capacity=4)
        other = create_session(workflow=CatalogWorkflow.TIMED_SLOT)
        response = self.client.get(url, {"service": shown.catalog_type_id})
        sessions = [
            session
            for week in response.context["weeks"]
            for day in week
            if day
            for session in day["sessions"]
        ]
        self.assertEqual(sessions, [shown])
        self.assertEqual(sessions[0].open_places, 4)
        self.assertNotEqual(shown.catalog_type_id, other.catalog_type_id)

    def test_calendar_week_shortcuts_match_the_displayed_partial_weeks_and_keep_session_links(self):
        start = date(2027, 3, 3)
        end = start + timedelta(days=41)
        first = create_session()
        last = create_session(catalog_type=first.catalog_type)
        for session, day in ((first, start), (last, end)):
            session.starts_at = timezone.make_aware(datetime.combine(day, time(10)))
            session.ends_at = session.starts_at + timedelta(hours=2)
            session.save(update_fields=("starts_at", "ends_at"))

        url = reverse(
            "backoffice:calendar", query={"from": start, "service": first.catalog_type_id}
        )
        response = self.client.get(url, HTTP_ACCEPT_LANGUAGE="en")

        weeks = response.context["week_sections"]
        self.assertEqual(
            [(week["first_date"], week["last_date"]) for week in weeks],
            [(start, start + timedelta(days=4)), (end - timedelta(days=1), end)],
        )
        for week in weeks:
            self.assertContains(response, f'href="#{week["anchor"]}"', count=1)
            self.assertContains(response, f'id="{week["anchor"]}"', count=1)
        self.assertContains(response, 'href="#calendar-week-picker"', count=1)
        detail_path = reverse("backoffice:activity_session_detail", args=(last.pk,))
        detail_url = f"{detail_path}?next={quote(url)}"
        self.assertContains(response, f'href="{detail_url}"')
        session_response = self.client.get(detail_url)
        self.assertEqual(
            session_response.context["return_url"], f"{url}#calendar-session-{last.pk}"
        )
        edit_response = self.client.get(session_response.context["edit_url"])
        self.assertEqual(
            edit_response.context["return_url"], session_response.context["session_url"]
        )

    def test_calendar_opens_an_invalid_filter_and_shows_only_current_availability(self):
        now = timezone.make_aware(datetime.combine(date(2027, 3, 3), time(12)))
        with patch("django.utils.timezone.now", return_value=now):
            self.client.force_login(self.staff)
            future = create_session(starts_in_days=2, capacity=1)
            current = create_session(catalog_type=future.catalog_type)
            current.starts_at = now - timedelta(minutes=5)
            current.ends_at = now + timedelta(hours=2)
            current.save(update_fields=("starts_at", "ends_at"))

            url = reverse("backoffice:calendar")
            response = self.client.get(url, HTTP_ACCEPT_LANGUAGE="en")
            self.assertContains(response, "No participants")
            self.assertContains(response, "1 place available", count=1)
            self.assertContains(response, "In progress", count=1)
            self.assertContains(response, "View session", count=2)
            self.assertNotContains(
                response, '<details class="management-calendar-disclosure" open>'
            )

            invalid = self.client.get(url, {"from": "invalid"}, HTTP_ACCEPT_LANGUAGE="en")
            self.assertContains(invalid, '<details class="management-calendar-disclosure" open>')
            self.assertIn("from", invalid.context["filter_form"].errors)

    def test_inactive_weekly_schedule_offers_editing_without_generation_action(self):
        session = create_session()
        starts_on = timezone.localdate() + timedelta(days=1)
        series = SessionSeries.objects.create(
            catalog_type=session.catalog_type,
            title="Closed recurring schedule",
            starts_on=starts_on,
            ends_on=starts_on,
            weekdays=[starts_on.isoweekday()],
            starts_at_time=time(10),
            ends_at_time=time(11),
            is_active=False,
        )
        dashboard = self.client.get(reverse("backoffice:session_series"))
        edit_url = reverse("backoffice:session_series_edit", args=[series.pk])
        self.assertContains(dashboard, edit_url)
        self.assertNotContains(
            dashboard, reverse("backoffice:session_series_materialize", args=[series.pk])
        )
        self.assertContains(self.client.get(edit_url), "Deactivating it keeps existing sessions")

    def test_schedule_local_time_validation_is_inline_and_legacy_generation_is_safe(self):
        service = create_session().catalog_type
        payload = {
            "catalog_type": service.pk,
            "title": "Clock change",
            "starts_on": "2027-03-28",
            "ends_on": "2027-03-28",
            "weekdays": ["7"],
            "starts_at_time": "01:30",
            "ends_at_time": "02:00",
            "is_active": "on",
        }
        with timezone.override("Europe/Lisbon"):
            response = self.client.post(reverse("backoffice:session_series_create"), payload)
            self.assertTrue(
                response.context["form"].has_error("starts_at_time", "ambiguous_timezone")
            )
            self.assertFalse(SessionSeries.objects.exists())
            series = SessionSeries.objects.create(
                catalog_type=service,
                title="Legacy clock change",
                starts_on=date(2027, 3, 28),
                ends_on=date(2027, 3, 28),
                weekdays=[7],
                starts_at_time=time(1, 30),
                ends_at_time=time(2),
                is_active=True,
                skip_closed_days=False,
            )
            response = self.client.post(
                reverse("backoffice:session_series_materialize", args=[series.pk]), follow=True
            )
            self.assertContains(response, "2027-03-28 01:30:00")
        self.assertFalse(series.sessions.exists())

    def test_long_weekly_schedule_requires_explicit_confirmation(self):
        service = create_session().catalog_type
        url = reverse("backoffice:session_series_create")
        payload = {
            "catalog_type": service.pk,
            "title": "Long schedule",
            "starts_on": "2027-01-04",
            "ends_on": "2028-01-10",
            "weekdays": ["1"],
            "starts_at_time": "08:30",
            "ends_at_time": "09:30",
            "is_active": "on",
        }
        response = self.client.post(url, payload)
        self.assertContains(response, "Planned sessions before closures: 54.")
        self.assertTrue(response.context["form"].has_error("confirm_long_schedule", "required"))
        self.assertFalse(SessionSeries.objects.exists())

        response = self.client.post(url, payload | {"confirm_long_schedule": "on"})
        self.assertRedirects(response, reverse("backoffice:session_series"))
        series = SessionSeries.objects.get()
        self.assertEqual(series.sessions.count(), 54)
        generation_url = reverse("backoffice:session_series_materialize", args=[series.pk])
        self.assertContains(
            self.client.post(generation_url, follow=True),
            "Confirm a schedule that spans more than one year.",
        )
        response = self.client.post(
            generation_url,
            {"confirm_long_schedule": "on", "expected_updated_at": series.updated_at.isoformat()},
            follow=True,
        )
        self.assertContains(response, "54 already existed")
        self.assertEqual(series.sessions.count(), 54)

    def test_hotel_search_and_extra_filter_find_historical_other_items(self):
        _booking, stay = create_booking(self.customer, pet=self.dog)
        extra = add_booking_extra(stay)
        extra.catalog_item.booking_kind = CatalogBookingKind.OTHER
        extra.catalog_item.is_active = False
        extra.catalog_item.save(update_fields=["booking_kind", "is_active"])
        form = BookingStayFilterForm({"q": "Ana Costa", "extra": extra.catalog_item_id})
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(list(filtered_booking_stays(form.cleaned_data)), [stay])

    def test_operational_search_finds_full_names_across_bookings_requests_and_plans(self):
        subscription = create_offering(mode=OfferingMode.SUBSCRIPTION)
        entitlement = subscription.entitlements.create(
            customer=self.customer,
            pet=self.dog,
            status=EntitlementStatus.ACTIVE,
            merchant_reference="full-name-operations",
            item_name_snapshot="ATL semanal",
            unit_price_eur_snapshot=subscription.price_eur,
        )
        session = create_session(catalog_type=subscription.catalog_type)
        reservation = ActivityReservation.objects.create(
            entitlement=entitlement, session=session, pet=self.dog
        )
        _booking, stay = create_booking(self.customer, pet=self.dog)
        requests = [
            ServiceFulfilment.objects.create(entitlement=entitlement, pet=self.dog),
            ServiceFulfilment.objects.create(booking_service=add_booking_extra(stay), pet=self.dog),
        ]
        for search in ("ANA   Costa", "Ana", "Lua", self.customer.user.email):
            with self.subTest(search=search):
                responses = self.client.get(
                    reverse("backoffice:activities_dashboard"), {"q": search}
                )
                self.assertEqual(list(responses.context["reservations"]), [reservation])
                self.assertCountEqual(responses.context["open_fulfilments"], requests)
                plans = self.client.get(reverse("backoffice:subscriptions"), {"q": search})
                self.assertEqual(list(plans.context["subscriptions"]), [entitlement])


class SharedAccountEmailTests(TestCase):
    def setUp(self):
        self.customer = create_account(username="legacy-address")
        self.user = self.customer.user
        self.user.email = "Legacy@Example.com"
        self.user.save(update_fields=["email"])
        self.existing_password = self.user.password
        self.other = create_account(username="already-owned")

    def change(self, email):
        return UserChangeForm(
            {
                "first_name": "Ana",
                "last_name": "Costa",
                "username": self.user.username,
                "email": email,
                "phone": "912399999",
                "vat": "123456789",
            },
            instance=self.user,
        )

    def test_same_address_is_rejected_by_signup_invite_and_update(self):
        email = self.other.user.email.upper()
        signup = SignUpForm(
            {
                "username": "new-signup",
                "email": email,
                "first_name": "Ana",
                "last_name": "Costa",
                "vat": "123456789",
                "phone": "912345678",
                "password1": "Complicated-testing-password",
                "password2": "Complicated-testing-password",
            }
        )
        invitation = CustomerInvitationForm(
            {
                "username": "new-invite",
                "email": email,
                "first_name": "Ana",
                "last_name": "Costa",
                "phone": "912345678",
                "vat": "123456789",
            }
        )
        for form in (signup, invitation, self.change(email)):
            with self.subTest(form=type(form)):
                self.assertFalse(form.is_valid())
                self.assertTrue(form.has_error("email", "duplicate_email"))

    def test_legacy_address_and_password_are_preserved_while_profile_changes(self):
        get_user_model().objects.filter(pk=self.other.user_id).update(email="legacy@example.com")
        form = self.change("legacy@example.com")
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        self.user.refresh_from_db()
        self.customer.refresh_from_db()
        self.assertEqual(self.user.email, "Legacy@Example.com")
        self.assertEqual(self.user.password, self.existing_password)
        self.assertEqual(self.customer.billing_phone, "912399999")

    def test_conflict_after_initial_validation_and_profile_error_leave_user_unchanged(self):
        form = self.change("new@example.com")
        self.assertTrue(form.is_valid())
        get_user_model().objects.filter(pk=self.other.user_id).update(email="New@example.com")
        with self.assertRaises(ValidationError) as error:
            form.save()
        self.assertEqual(error.exception.code, "duplicate_email")
        self.user.refresh_from_db()
        self.assertEqual(self.user.email, "Legacy@Example.com")

        form = self.change("another@example.com")
        self.assertTrue(form.is_valid())
        with (
            patch("accounts.forms.save_billing_profile", side_effect=IntegrityError),
            self.assertRaises(IntegrityError),
        ):
            form.save()
        self.user.refresh_from_db()
        self.assertEqual(self.user.email, "Legacy@Example.com")
        self.assertEqual(AccountEmailLock.objects.count(), 64)
