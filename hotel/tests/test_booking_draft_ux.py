from datetime import timedelta

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from activities.models import OfferingMode, ServiceOffering
from catalog.models import AddOnAvailability
from hotel.models import CatalogBookingKind
from hotel.tests.factories import (
    create_account,
    create_catalog_item,
    create_catalog_offer,
    create_pet,
)


class BookingDraftUxTests(TestCase):
    def setUp(self):
        self.customer = create_account(username="draft-owner")
        self.first = create_pet(self.customer, name="Luna")
        self.second = create_pet(self.customer, name="Rex")
        self.stay = create_catalog_offer(create_catalog_item(remote_id="draft-stay"))
        self.extra = create_catalog_offer(
            create_catalog_item(remote_id="draft-extra", booking_kind=CatalogBookingKind.EXTRA)
        )
        ServiceOffering.objects.create(
            catalog_offer=self.extra, mode=OfferingMode.ONE_OFF, is_published=True
        )
        AddOnAvailability.objects.create(add_on=self.extra, target_type=self.stay.catalog_type)
        self.start = timezone.localdate() + timedelta(days=14)
        self.end = self.start + timedelta(days=3)
        self.client.force_login(self.customer.user)

    def data(self, **overrides):
        return {
            "offer_id": str(self.stay.pk),
            "pet_ids": [str(self.first.pk), str(self.second.pk)],
            "start_date": str(self.start),
            "end_date": str(self.end),
            **overrides,
        }

    def test_invalid_submission_displays_errors_and_preserves_choices(self):
        response = self.client.post(
            reverse("hotel:booking_stay"), self.data(end_date=str(self.start))
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Check-out must be after check-in.")
        self.assertContains(response, f'value="{self.start}"', count=2)
        self.assertContains(response, f'name="offer_id" id="stay-{self.stay.pk}"')
        self.assertTrue(response.context["form"].is_bound)
        self.assertEqual(
            response.context["form"]["pet_ids"].value(), [str(self.first.pk), str(self.second.pk)]
        )
        missing = self.client.post(reverse("hotel:booking_stay"), self.data(pet_ids=[]))
        self.assertContains(missing, "This field is required.")
        self.assertContains(missing, f'value="{self.end}"')

    def test_unavailable_offer_is_reported_before_advancing(self):
        self.stay.is_active = False
        self.stay.save(update_fields=("is_active",))
        response = self.client.post(reverse("hotel:booking_stay"), self.data())
        self.assertContains(response, "This accommodation is no longer available")
        self.assertNotIn("booking_data", self.client.session)

    def test_return_preserves_only_compatible_dog_services_in_same_intent(self):
        self.client.post(reverse("hotel:booking_stay"), self.data())
        token = self.client.session["booking_data"]["intent_token"]
        first_prefix = f"pet-{self.first.pk}-offer-{self.extra.pk}"
        second_prefix = f"pet-{self.second.pk}-offer-{self.extra.pk}"
        self.client.post(
            reverse("hotel:booking_services"),
            {
                "intent_token": token,
                f"{first_prefix}-quantity": 2,
                f"{second_prefix}-quantity": 1,
            },
        )
        service_page = self.client.get(reverse("hotel:booking_services"))
        self.assertEqual(service_page.context["form"][f"{first_prefix}-quantity"].value(), 2)
        stay_page = self.client.get(reverse("hotel:booking_stay"))
        self.assertEqual(stay_page.context["form"]["start_date"].value(), str(self.start))
        self.client.post(
            reverse("hotel:booking_stay"),
            self.data(intent_token=token, pet_ids=[str(self.first.pk)]),
        )
        data = self.client.session["booking_data"]
        self.assertEqual(set(data["pets_services"]), {str(self.first.pk)})
        self.assertEqual(
            data["pets_services"][str(self.first.pk)][str(self.extra.pk)]["quantity"], 2
        )
        page = self.client.get(reverse("hotel:booking_services"))
        self.assertEqual(page.context["form"][f"{first_prefix}-quantity"].value(), 2)

    def test_previous_customer_and_new_intent_never_reuse_draft(self):
        self.client.post(reverse("hotel:booking_stay"), self.data())
        old = self.client.session["booking_data"]
        other = create_account(username="other-draft-owner")
        session = self.client.session
        session["booking_data"] = {**old, "customer_id": other.pk}
        session.save()
        page = self.client.get(reverse("hotel:booking_stay"))
        self.assertIsNone(page.context["form"]["pet_ids"].value())
        self.assertIsNone(page.context["form"]["start_date"].value())

    def test_public_offer_preselect_and_login_redirect(self):
        url = reverse("hotel:booking_stay") + f"?offer={self.stay.pk}"
        self.assertEqual(
            str(self.client.get(url).context["form"]["offer_id"].value()), str(self.stay.pk)
        )
        self.client.logout()
        response = self.client.get(url)
        self.assertEqual(response.status_code, 302)
        self.assertIn("next=", response.url)
        self.assertIn("offer%3D", response.url)

    def test_new_intent_never_inherits_existing_extra_selections(self):
        from uuid import uuid4

        self.client.post(reverse("hotel:booking_stay"), self.data())
        old_token = self.client.session["booking_data"]["intent_token"]
        field = f"pet-{self.first.pk}-offer-{self.extra.pk}-quantity"
        self.client.post(reverse("hotel:booking_services"), {"intent_token": old_token, field: 1})
        self.assertIn("pets_services", self.client.session["booking_data"])
        self.client.post(reverse("hotel:booking_stay"), self.data(intent_token=str(uuid4())))
        self.assertNotIn("pets_services", self.client.session["booking_data"])

    def test_services_step_recovers_if_accommodation_becomes_unavailable(self):
        self.client.post(reverse("hotel:booking_stay"), self.data())
        self.stay.is_active = False
        self.stay.save(update_fields=("is_active",))
        response = self.client.get(reverse("hotel:booking_services"), follow=True)
        self.assertRedirects(response, reverse("hotel:booking_stay"))
        self.assertContains(response, "no longer available")

    def test_date_or_offer_changes_drop_incompatible_extras(self):
        from datetime import date

        self.client.post(reverse("hotel:booking_stay"), self.data())
        token = self.client.session["booking_data"]["intent_token"]
        prefix = f"pet-{self.first.pk}-offer-{self.extra.pk}"
        self.client.post(
            reverse("hotel:booking_services"),
            {
                "intent_token": token,
                f"{prefix}-quantity": 2,
                f"{prefix}-schedule": "date",
                f"{prefix}-date": str(self.end - timedelta(days=1)),
            },
        )
        original = self.client.session["booking_data"]["pets_services"]
        self.assertEqual(
            date.fromisoformat(original[str(self.first.pk)][str(self.extra.pk)]["preferred_date"]),
            self.end - timedelta(days=1),
        )
        self.client.post(
            reverse("hotel:booking_stay"),
            self.data(intent_token=token, end_date=str(self.start + timedelta(days=1))),
        )
        self.assertNotIn("pets_services", self.client.session["booking_data"])

    def test_back_from_services_saves_current_compatible_choices(self):
        self.client.post(reverse("hotel:booking_stay"), self.data())
        token = self.client.session["booking_data"]["intent_token"]
        prefix = f"pet-{self.first.pk}-offer-{self.extra.pk}"
        response = self.client.post(
            reverse("hotel:booking_services"),
            {"intent_token": token, "action": "back", f"{prefix}-quantity": 2},
        )
        self.assertRedirects(response, reverse("hotel:booking_stay"))
        data = self.client.session["booking_data"]
        self.assertEqual(
            data["pets_services"][str(self.first.pk)][str(self.extra.pk)]["quantity"], 2
        )
        self.client.post(reverse("hotel:booking_stay"), self.data(intent_token=token))
        form = self.client.get(reverse("hotel:booking_services")).context["form"]
        self.assertEqual(form[f"{prefix}-quantity"].value(), 2)

    def test_consumed_intent_is_not_reused_for_any_booking_status(self):
        from uuid import uuid4

        from hotel.models import BookingStatus
        from hotel.tests.factories import create_booking

        for status in (BookingStatus.PENDING, BookingStatus.PAID, BookingStatus.CANCELLED):
            with self.subTest(status=status):
                token = uuid4()
                booking, _ = create_booking(
                    self.customer, status=status, pet=self.first, stay_item=self.stay.catalog_item
                )
                booking.intent_token = token
                booking.save(update_fields=("intent_token",))
                session = self.client.session
                session["booking_data"] = {
                    **self.data(),
                    "customer_id": self.customer.pk,
                    "intent_token": str(token),
                }
                session.save()
                page = self.client.get(reverse("hotel:booking_stay"))
                self.assertIsNone(page.context["form"]["start_date"].value())
                self.assertNotEqual(str(page.context["form"]["intent_token"].value()), str(token))
                self.assertNotIn("booking_data", self.client.session)
                stale = self.client.post(
                    reverse("hotel:booking_stay"), self.data(intent_token=str(token))
                )
                self.assertContains(stale, "This booking was already created")
                self.assertContains(stale, "Start a new booking")
                self.assertNotIn("booking_data", self.client.session)

    def test_final_replay_stays_idempotent_and_preserves_a_new_draft(self):
        from types import SimpleNamespace
        from unittest.mock import patch

        from hotel.models import Booking, BookingStatus, PaymentStatus

        def review_new_booking(data):
            self.client.post(reverse("hotel:booking_stay"), data)
            token = self.client.session["booking_data"]["intent_token"]
            self.client.post(reverse("hotel:booking_services"), {"intent_token": token})
            response = self.client.get(reverse("hotel:booking_review"))
            return {
                "terms_accepted": True,
                "intent_token": token,
                "draft_revision": response.context["draft_revision"],
                "review_revision": response.context["review_revision"],
            }

        fake_payment = SimpleNamespace(
            status=PaymentStatus.PENDING,
            payment_url="https://shortener.test.easypay.pt/test",
            can_be_paid=True,
        )
        with patch("hotel.booking_views.create_payment_attempt", return_value=fake_payment) as pay:
            first_review = review_new_booking(self.data())
            response = self.client.post(reverse("hotel:booking_confirm"), first_review)
            self.assertEqual(response.status_code, 302)
            first = Booking.objects.get(intent_token=first_review["intent_token"])
            first.status = BookingStatus.PAID
            first.save(update_fields=("status",))
            self.assertEqual(pay.call_count, 1)

            fresh_page = self.client.get(reverse("hotel:booking_stay"))
            self.assertIsNone(fresh_page.context["form"]["start_date"].value())
            second_review = review_new_booking(
                self.data(
                    start_date=str(self.start + timedelta(days=10)),
                    end_date=str(self.end + timedelta(days=10)),
                )
            )
            self.assertNotEqual(first_review["intent_token"], second_review["intent_token"])
            fresh_draft = self.client.session["booking_data"].copy()
            stale_first_step = self.client.post(
                reverse("hotel:booking_stay"), self.data(intent_token=first_review["intent_token"])
            )
            self.assertContains(stale_first_step, "This booking was already created")
            self.assertEqual(self.client.session["booking_data"], fresh_draft)

            replay = self.client.post(reverse("hotel:booking_confirm"), first_review)
            self.assertRedirects(
                replay,
                reverse("hotel:booking_success", args=[first.pk]),
                fetch_redirect_response=False,
            )
            self.assertEqual(pay.call_count, 1)
            self.assertEqual(self.client.session["booking_data"], fresh_draft)
            success = self.client.get(reverse("hotel:booking_success", args=[first.pk]))
            self.assertEqual(success.status_code, 200)
            self.assertEqual(self.client.session["booking_data"], fresh_draft)
            second = self.client.post(reverse("hotel:booking_confirm"), second_review)
            self.assertEqual(second.status_code, 302)
            self.assertEqual(Booking.objects.filter(customer=self.customer).count(), 2)
            new_stay = Booking.objects.get(intent_token=second_review["intent_token"]).stays.get(
                pet=self.first
            )
            self.assertEqual(new_stay.start_date, self.start + timedelta(days=10))
            self.assertEqual(new_stay.end_date, self.end + timedelta(days=10))
            self.assertEqual(pay.call_count, 2)
