from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, time, timedelta
from threading import Barrier
from unittest.mock import patch

from django.db import connections
from django.test import Client, TestCase, TransactionTestCase, skipUnlessDBFeature
from django.urls import reverse
from django.utils import timezone

from activities.models import (
    CreditLedgerEntry,
    EntitlementStatus,
    LedgerReason,
    OfferingMode,
    OperationalClosure,
    ServiceFulfilment,
    ServiceFulfilmentStatus,
    WeeklyUsageAdjustment,
)
from activities.services.fulfilments import (
    ServiceFulfilmentError,
    activate_confirmed_booking_fulfilments,
    activate_paid_entitlement_fulfilments,
    cancel_fulfilment,
    request_entitlement_fulfilment,
    schedule_fulfilment,
)
from activities.tests.factories import create_offering
from catalog.models import CatalogWorkflow
from hotel.models import BookingStatus, ServiceSchedulePreference
from hotel.tests.factories import add_booking_extra, create_account, create_booking, create_pet


def create_flexible_entitlement(customer, pet, *, mode=OfferingMode.PACK, credits=2):
    offering = create_offering(
        mode=mode, workflow=CatalogWorkflow.FLEXIBLE, remote_id=f"flexible-item-{mode}"
    )
    entitlement = offering.entitlements.create(
        customer=customer,
        pet=pet,
        status=EntitlementStatus.ACTIVE,
        item_name_snapshot=offering.catalog_item.name,
        unit_price_eur_snapshot=offering.price_eur,
        merchant_reference=f"flexible-{offering.pk}",
        paid_at=timezone.now(),
        provider_capture_id="capture-1",
        current_period_start=timezone.now() - timedelta(days=2),
        current_period_end=timezone.now() + timedelta(days=60),
    )
    if credits:
        CreditLedgerEntry.objects.create(
            entitlement=entitlement,
            delta=credits,
            reason=LedgerReason.PURCHASE,
            idempotency_key=f"purchase-{entitlement.pk}",
        )
    return entitlement


def request_form_data(client, url, **preferences):
    form = client.get(url).context["form"]
    return {
        "request_token": form["request_token"].value(),
        "schedule_preference": ServiceSchedulePreference.UNSCHEDULED,
        **preferences,
    }


class ServiceFulfilmentTests(TestCase):
    def setUp(self):
        self.customer = create_account()
        self.pet = create_pet(self.customer)
        self.actor = self.customer.user

    def create_entitlement(self, *, mode=OfferingMode.PACK, credits=2):
        return create_flexible_entitlement(self.customer, self.pet, mode=mode, credits=credits)

    def test_request_replay_survives_time_passage_and_last_credit(self):
        entitlement = self.create_entitlement(credits=1)
        self.client.force_login(self.actor)
        url = reverse("activities:request_fulfilment", args=(entitlement.pk,))
        now = timezone.now()
        data = request_form_data(
            self.client,
            url,
            schedule_preference=ServiceSchedulePreference.DATE_TIME,
            preferred_date=timezone.localdate(now) + timedelta(days=1),
            preferred_time="12:00",
        )
        first = self.client.post(url, data)
        with patch(
            "activities.services.fulfilments.timezone.now", return_value=now + timedelta(days=2)
        ):
            replay = self.client.post(url, data)

        self.assertRedirects(first, reverse("activities:portal"), fetch_redirect_response=False)
        self.assertEqual((replay.status_code, replay.url), (first.status_code, first.url))
        self.assertEqual(entitlement.credit_balance, 0)
        self.assertEqual(entitlement.fulfilments.count(), 1)
        self.assertEqual(entitlement.fulfilments.get().events.count(), 1)

    def test_request_token_rejects_changes_and_other_contracts_or_actors(self):
        entitlement = self.create_entitlement(credits=2)
        other = self.create_entitlement(mode=OfferingMode.ONE_OFF, credits=1)
        self.client.force_login(self.actor)
        url = reverse("activities:request_fulfilment", args=(entitlement.pk,))
        data = request_form_data(self.client, url, customer_notes="Original note")
        self.assertEqual(self.client.post(url, data).status_code, 302)
        changed = self.client.post(url, {**data, "customer_notes": "Different note"})
        self.assertContains(changed, "The service request has changed.")
        other_url = reverse("activities:request_fulfilment", args=(other.pk,))
        self.assertContains(self.client.post(other_url, data), "Open a new service request form")

        staff = create_account(username="other-actor", staff=True)
        self.client.force_login(staff.user)
        session = self.client.session
        session["assisted_customer_id"] = self.customer.pk
        session.save()
        self.assertContains(self.client.post(url, data), "Open a new service request form")
        self.assertEqual(entitlement.credit_balance, 1)
        self.assertEqual(other.credit_balance, 1)
        self.assertEqual(ServiceFulfilment.objects.count(), 1)

    def test_new_forms_with_same_preferences_are_independent_requests(self):
        entitlement = self.create_entitlement(credits=2)
        self.client.force_login(self.actor)
        url = reverse("activities:request_fulfilment", args=(entitlement.pk,))
        first = request_form_data(self.client, url)
        second = request_form_data(self.client, url)
        self.assertNotEqual(first["request_token"], second["request_token"])

        for data in (first, second):
            self.assertEqual(self.client.post(url, data).status_code, 302)
        self.assertEqual(entitlement.credit_balance, 0)
        self.assertEqual(entitlement.fulfilments.count(), 2)

    def test_new_request_can_use_credit_returned_by_cancelled_request(self):
        entitlement = self.create_entitlement(credits=1)
        self.client.force_login(self.actor)
        url = reverse("activities:request_fulfilment", args=(entitlement.pk,))
        original = request_form_data(self.client, url)
        self.assertEqual(self.client.post(url, original).status_code, 302)
        cancelled, returned = cancel_fulfilment(
            entitlement.fulfilments.get(), actor=self.actor, reason="Change of plans"
        )
        self.assertTrue(returned)
        self.assertEqual(self.client.post(url, original).status_code, 302)
        self.assertEqual(entitlement.credit_balance, 1)
        fresh = request_form_data(self.client, url)
        self.assertNotEqual(fresh["request_token"], original["request_token"])
        self.assertEqual(self.client.post(url, fresh).status_code, 302)
        self.assertEqual(entitlement.credit_balance, 0)
        self.assertEqual(entitlement.fulfilments.exclude(pk=cancelled.pk).count(), 1)

    def test_preferences_respect_lisbon_time_and_access_end(self):
        entitlement = self.create_entitlement(credits=2)
        now = datetime(2026, 8, 29, 22, 30, tzinfo=UTC)
        end = now + timedelta(days=60)
        entitlement.current_period_start = now - timedelta(days=1)
        entitlement.current_period_end = end
        entitlement.save(update_fields=("current_period_start", "current_period_end"))
        self.client.force_login(self.actor)
        url = reverse("activities:request_fulfilment", args=(entitlement.pk,))
        data = request_form_data(self.client, url)

        with (
            timezone.override("America/New_York"),
            patch("activities.services.fulfilments.timezone.now", return_value=now),
        ):
            past_time = self.client.post(
                url,
                {
                    **data,
                    "schedule_preference": ServiceSchedulePreference.DATE_TIME,
                    "preferred_date": "2026-08-29",
                    "preferred_time": "23:20",
                },
                HTTP_ACCEPT_LANGUAGE="pt",
            )
            self.assertContains(past_time, "A hora preferida não pode ser no passado.")
            far_future = self.client.post(
                url,
                {
                    **data,
                    "schedule_preference": ServiceSchedulePreference.DATE,
                    "preferred_date": (now + timedelta(days=120)).date(),
                },
            )
            self.assertContains(far_future, "Choose a date and time within your service access.")
            ending = {
                **data,
                "schedule_preference": ServiceSchedulePreference.DATE_TIME,
                "preferred_date": end.date(),
                "preferred_time": "22:30",
            }
            self.assertContains(
                self.client.post(url, ending), "Choose a date and time within your service access."
            )
            clock_change = self.client.post(
                url, {**ending, "preferred_date": "2026-10-25", "preferred_time": "01:30"}
            )
            self.assertContains(clock_change, "Choose a time outside the Lisbon clock change")
            self.assertEqual(entitlement.credit_balance, 2)
            self.assertFalse(entitlement.fulfilments.exists())
            self.assertEqual(
                self.client.post(url, {**ending, "preferred_time": "22:29"}).status_code, 302
            )
        self.assertEqual(entitlement.credit_balance, 1)

    @patch("activities.services.billing.EasypayClient")
    def test_new_one_off_checkout_reports_past_time_before_provider_call(self, provider):
        offering = create_offering(mode=OfferingMode.ONE_OFF, workflow=CatalogWorkflow.FLEXIBLE)
        self.client.force_login(self.actor)
        url = reverse("activities:purchase", args=(offering.pk,))
        now = datetime(2026, 8, 29, 22, 30, tzinfo=UTC)
        data = {
            "pet": self.pet.pk,
            "schedule_preference": ServiceSchedulePreference.DATE_TIME,
            "preferred_date": "2026-08-29",
            "preferred_time": "23:20",
        }
        with patch("activities.services.fulfilments.timezone.now", return_value=now):
            review = self.client.post(url, {**data, "action": "review_purchase"})
            response = self.client.post(
                url,
                {
                    **data,
                    "action": "purchase",
                    "checkout_review": review.context["checkout_review"],
                    "terms_accepted": True,
                },
            )
        self.assertContains(response, "The preferred time cannot be in the past.")
        provider.return_value.create_single_payment_link.assert_not_called()
        self.assertFalse(offering.entitlements.exists())
        self.assertFalse(ServiceFulfilment.objects.exists())

    def test_paid_one_off_becomes_one_operational_request_and_consumes_its_use(self):
        entitlement = self.create_entitlement(mode=OfferingMode.ONE_OFF, credits=1)

        first = activate_paid_entitlement_fulfilments(entitlement)
        second = activate_paid_entitlement_fulfilments(entitlement)

        self.assertEqual(first[0].status, ServiceFulfilmentStatus.REQUESTED)
        self.assertEqual(second[0].pk, first[0].pk)
        self.assertEqual(ServiceFulfilment.objects.count(), 1)
        self.assertEqual(entitlement.credit_balance, 0)

    def test_unpaid_one_off_cannot_enter_operations(self):
        entitlement = self.create_entitlement(mode=OfferingMode.ONE_OFF, credits=0)
        entitlement.status = EntitlementStatus.PENDING
        entitlement.paid_at = None
        entitlement.provider_capture_id = ""
        entitlement.save(update_fields=("status", "paid_at", "provider_capture_id"))

        with self.assertRaises(ServiceFulfilmentError):
            activate_paid_entitlement_fulfilments(entitlement)

        self.assertFalse(ServiceFulfilment.objects.exists())

    def test_pack_request_consumes_and_timely_cancellation_returns_one_credit(self):
        entitlement = self.create_entitlement(credits=2)
        preferred_date = timezone.localdate() + timedelta(days=5)
        fulfilment = request_entitlement_fulfilment(
            entitlement,
            schedule_preference=ServiceSchedulePreference.DATE,
            preferred_date=preferred_date,
            actor=self.actor,
        )
        self.assertEqual(entitlement.credit_balance, 1)

        schedule_fulfilment(
            fulfilment,
            starts_at=timezone.now() + timedelta(days=4),
            ends_at=timezone.now() + timedelta(days=4, hours=1),
            actor=self.actor,
            reason="Confirmed by phone",
        )
        _, credit_returned = cancel_fulfilment(
            fulfilment,
            actor=self.actor,
            reason="Customer plans changed",
        )

        self.assertTrue(credit_returned)
        self.assertEqual(entitlement.credit_balance, 2)

    def test_late_cancellation_does_not_return_pack_credit(self):
        entitlement = self.create_entitlement(credits=1)
        fulfilment = request_entitlement_fulfilment(entitlement, actor=self.actor)
        schedule_fulfilment(
            fulfilment,
            starts_at=timezone.now() + timedelta(hours=2),
            actor=self.actor,
            reason="Confirmed by phone",
        )

        cancelled, credit_returned = cancel_fulfilment(
            fulfilment,
            actor=self.actor,
            reason="Late customer cancellation",
        )

        self.assertFalse(credit_returned)
        self.assertTrue(cancelled.consumes_entitlement_use)
        self.assertEqual(entitlement.credit_balance, 0)

    def test_subscription_allowance_never_rolls_over(self):
        entitlement = self.create_entitlement(mode=OfferingMode.SUBSCRIPTION, credits=0)
        offering = entitlement.offering
        offering.sessions_per_week = 2
        offering.save(update_fields=("sessions_per_week",))
        entitlement.sessions_per_week_snapshot = 2
        entitlement.save(update_fields=("sessions_per_week_snapshot",))
        today = timezone.localdate()
        monday = today - timedelta(days=today.weekday())
        first_date = max(today, monday) + timedelta(days=1)
        if first_date >= monday + timedelta(days=7):
            first_date = monday + timedelta(days=6)

        request_entitlement_fulfilment(
            entitlement,
            schedule_preference=ServiceSchedulePreference.DATE,
            preferred_date=first_date,
            actor=self.actor,
        )
        request_entitlement_fulfilment(
            entitlement,
            schedule_preference=ServiceSchedulePreference.DATE,
            preferred_date=first_date,
            actor=self.actor,
        )
        with self.assertRaises(ServiceFulfilmentError):
            request_entitlement_fulfilment(
                entitlement,
                schedule_preference=ServiceSchedulePreference.DATE,
                preferred_date=first_date,
                actor=self.actor,
            )

        next_week = monday + timedelta(days=8)
        request_entitlement_fulfilment(
            entitlement,
            schedule_preference=ServiceSchedulePreference.DATE,
            preferred_date=next_week,
            actor=self.actor,
        )
        self.assertEqual(ServiceFulfilment.objects.count(), 3)

    def test_week_specific_staff_adjustment_adds_only_that_weeks_allowance(self):
        entitlement = self.create_entitlement(mode=OfferingMode.SUBSCRIPTION, credits=0)
        entitlement.sessions_per_week_snapshot = 1
        entitlement.save(update_fields=("sessions_per_week_snapshot",))
        service_date = timezone.localdate() + timedelta(days=3)
        week_start = service_date - timedelta(days=service_date.weekday())
        WeeklyUsageAdjustment.objects.create(
            entitlement=entitlement,
            week_start=week_start,
            extra_uses=1,
            reason="Birthday gift",
            created_by=self.actor,
        )

        for _ in range(2):
            request_entitlement_fulfilment(
                entitlement,
                schedule_preference=ServiceSchedulePreference.DATE,
                preferred_date=service_date,
                actor=self.actor,
            )

        with self.assertRaises(ServiceFulfilmentError):
            request_entitlement_fulfilment(
                entitlement,
                schedule_preference=ServiceSchedulePreference.DATE,
                preferred_date=service_date,
                actor=self.actor,
            )

    def test_confirmed_hotel_service_creates_one_request_per_quantity(self):
        booking, stay = create_booking(
            self.customer,
            status=BookingStatus.PAID,
            pet=self.pet,
        )
        service = add_booking_extra(stay, quantity=2)
        service.schedule_preference = ServiceSchedulePreference.DATE_TIME
        service.preferred_date = stay.start_date
        service.preferred_time = time(10, 0)
        service.save(update_fields=("schedule_preference", "preferred_date", "preferred_time"))

        first = activate_confirmed_booking_fulfilments(booking)
        second = activate_confirmed_booking_fulfilments(booking)

        self.assertEqual(len(first), 2)
        self.assertEqual({item.pk for item in first}, {item.pk for item in second})
        self.assertEqual(first[0].preferred_date, stay.start_date)
        self.assertIsNone(first[1].preferred_date)

    def test_operational_closure_requires_explicit_staff_override(self):
        entitlement = self.create_entitlement(credits=1)
        fulfilment = request_entitlement_fulfilment(entitlement, actor=self.actor)
        starts_at = timezone.now() + timedelta(days=3)
        ends_at = starts_at + timedelta(hours=1)
        OperationalClosure.objects.create(
            name="Team holiday",
            starts_at=starts_at - timedelta(hours=1),
            ends_at=ends_at + timedelta(hours=1),
            all_operational_services=True,
            reason="Annual closure",
        )

        with self.assertRaises(ServiceFulfilmentError):
            schedule_fulfilment(
                fulfilment,
                starts_at=starts_at,
                ends_at=ends_at,
                actor=self.actor,
                reason="Manual schedule",
            )

        scheduled = schedule_fulfilment(
            fulfilment,
            starts_at=starts_at,
            ends_at=ends_at,
            actor=self.actor,
            reason="Manager approved exception",
            override_closure=True,
        )
        self.assertEqual(scheduled.status, ServiceFulfilmentStatus.SCHEDULED)


class ConcurrentServiceRequestTests(TransactionTestCase):
    @skipUnlessDBFeature("has_select_for_update")
    def test_six_posts_from_same_form_consume_one_credit(self):
        customer = create_account()
        entitlement = create_flexible_entitlement(customer, create_pet(customer), credits=8)
        self.client.force_login(customer.user)
        url = reverse("activities:request_fulfilment", args=(entitlement.pk,))
        data = request_form_data(self.client, url)
        cookies = self.client.cookies.output(header="", sep=";").strip()
        start = Barrier(6)

        def submit():
            try:
                client = Client()
                client.cookies.load(cookies)
                start.wait(timeout=10)
                response = client.post(url, data)
                return response.status_code, response.headers.get("Location")
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=6) as executor:
            submissions = [executor.submit(submit) for _ in range(6)]
            results = [submission.result(timeout=30) for submission in submissions]

        self.assertEqual(results, [(302, reverse("activities:portal"))] * 6)
        self.assertEqual(entitlement.credit_balance, 7)
        self.assertEqual(entitlement.fulfilments.count(), 1)
        self.assertEqual(entitlement.fulfilments.get().events.count(), 1)
