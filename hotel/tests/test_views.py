from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.templatetags.static import static
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from django.utils.formats import date_format
from django.utils.translation import override

from activities.models import (
    OfferingMode,
    ServiceFulfilment,
    ServiceFulfilmentStatus,
    ServiceOffering,
)
from backoffice.models import LegalDocument, LegalDocumentSection, LegalDocumentSectionLineItem
from catalog.models import AddOnAvailability
from discounts.models import DiscountType, Promotion, SaleChannel
from hotel.easypay_hosts import easypay_form_actions
from hotel.models import (
    BookingEventType,
    BookingRefundStatus,
    BookingStatus,
    CatalogBookingKind,
    PaymentStatus,
)
from hotel.services.bookings import BookingCancellationResult
from hotel.services.payments import PaymentGatewayUnavailable
from hotel.tests.factories import (
    add_booking_extra,
    create_account,
    create_booking,
    create_catalog_item,
    create_catalog_offer,
    create_pet,
)


class BookingAccessTests(TestCase):
    def setUp(self):
        self.account = create_account()
        self.booking, _ = create_booking(self.account)
        self.other_account = create_account(username="other")

    def test_customer_cannot_read_another_customers_booking(self):
        self.client.force_login(self.other_account.user)

        response = self.client.get(reverse("hotel:booking_detail", kwargs={"pk": self.booking.pk}))

        self.assertEqual(response.status_code, 404)

    def test_staff_can_read_any_booking(self):
        staff = create_account(username="staff", staff=True)
        self.client.force_login(staff.user)

        response = self.client.get(reverse("hotel:booking_detail", kwargs={"pk": self.booking.pk}))

        self.assertEqual(response.status_code, 200)

    def test_anonymous_user_is_redirected_to_login(self):
        response = self.client.get(reverse("hotel:booking_list"))

        self.assertEqual(response.status_code, 302)
        self.assertIn("/accounts/login/", response.url)

    def test_user_without_customer_profile_is_sent_to_profile_form(self):
        user = get_user_model().objects.create_user(
            username="incomplete-customer",
            password="test-password-123",
        )
        self.client.force_login(user)

        response = self.client.get(reverse("hotel:booking_list"))

        self.assertRedirects(response, reverse("accounts:user_change"))

    def test_user_without_customer_profile_cannot_read_a_booking(self):
        user = get_user_model().objects.create_user(
            username="profileless-customer",
            password="test-password-123",
        )
        self.client.force_login(user)

        response = self.client.get(reverse("hotel:booking_detail", kwargs={"pk": self.booking.pk}))

        self.assertEqual(response.status_code, 404)


@override_settings(EASYPAY_ENVIRONMENT="sandbox")
class BookingWizardTests(TestCase):
    def setUp(self):
        self.account = create_account()
        self.pet = create_pet(self.account)
        self.stay = create_catalog_item()
        self.extra = create_catalog_item(
            remote_id="extra-1",
            name="Walk",
            price="5.00",
            booking_kind=CatalogBookingKind.EXTRA,
        )
        self.stay_offer = create_catalog_offer(self.stay)
        self.extra_offer = create_catalog_offer(self.extra)
        ServiceOffering.objects.create(
            catalog_offer=self.extra_offer,
            mode=OfferingMode.ONE_OFF,
            cancellation_notice_hours=24,
            is_published=True,
        )
        AddOnAvailability.objects.create(
            add_on=self.extra_offer,
            target_type=self.stay_offer.catalog_type,
        )
        self.client.force_login(self.account.user)

    @override_settings(HOTEL_REFUND_PERCENTAGE=0.85)
    def test_complete_wizard_creates_booking_and_redirects_to_hosted_payment(self):
        start_date = date.today() + timedelta(days=14)
        end_date = start_date + timedelta(days=3)

        response = self.client.post(
            reverse("hotel:booking_stay"),
            {
                "offer_id": self.stay_offer.pk,
                "pet_ids": [self.pet.pk],
                "start_date": start_date,
                "end_date": end_date,
            },
        )
        self.assertRedirects(response, reverse("hotel:booking_services"))

        service_field = f"pet-{self.pet.pk}-offer-{self.extra_offer.pk}-quantity"
        response = self.client.post(
            reverse("hotel:booking_services"),
            {service_field: 2, "intent_token": self.client.session["booking_data"]["intent_token"]},
        )
        self.assertRedirects(response, reverse("hotel:booking_review"))
        review = self.client.get(reverse("hotel:booking_review"))
        self.assertEqual(review.status_code, 200)
        self.assertContains(review, "Eligible cancellations refund 85% of the amount paid.")

        fake_payment = SimpleNamespace(
            payment_url="https://shortener.test.easypay.pt/booking",
            status=PaymentStatus.PENDING,
            can_be_paid=True,
        )
        with patch(
            "hotel.booking_views.create_payment_attempt",
            return_value=fake_payment,
        ):
            response = self.client.post(
                reverse("hotel:booking_confirm"),
                {
                    "terms_accepted": True,
                    "special_requests": "Quiet area",
                    "intent_token": review.context["intent_token"],
                    "draft_revision": review.context["draft_revision"],
                    "review_revision": review.context["review_revision"],
                },
            )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, "https://shortener.test.easypay.pt/booking")
        booking = self.account.bookings.get()
        self.assertEqual(booking.notes, "Quiet area")
        self.assertEqual(booking.total_price_eur, 70)
        self.assertEqual(booking.refund_percentage_snapshot, Decimal("0.85"))

        with override_settings(HOTEL_REFUND_PERCENTAGE=0.40):
            for url in (
                reverse("hotel:booking_detail", args=[booking.pk]),
                reverse("hotel:booking_retry", args=[booking.pk]),
            ):
                self.assertContains(
                    self.client.get(url), "Eligible cancellations refund 85% of the amount paid."
                )

    @patch("hotel.booking_views.create_payment_attempt")
    def test_assisted_booking_stops_before_creating_a_payment_link(
        self,
        create_payment,
    ):
        staff = create_account(username="assisted-payment-staff", staff=True)
        self.client.force_login(staff.user)
        session = self.client.session
        session["assisted_customer_id"] = self.account.pk
        session.save()

        start_date = date.today() + timedelta(days=14)
        response = self.client.post(
            reverse("hotel:booking_stay"),
            {
                "offer_id": self.stay_offer.pk,
                "pet_ids": [self.pet.pk],
                "start_date": start_date,
                "end_date": start_date + timedelta(days=1),
            },
        )
        self.assertRedirects(response, reverse("hotel:booking_services"))
        response = self.client.post(
            reverse("hotel:booking_services"),
            {"intent_token": self.client.session["booking_data"]["intent_token"]},
        )
        self.assertRedirects(response, reverse("hotel:booking_review"))
        review = self.client.get(reverse("hotel:booking_review"))

        response = self.client.post(
            reverse("hotel:booking_confirm"),
            {
                "terms_accepted": True,
                "intent_token": review.context["intent_token"],
                "draft_revision": review.context["draft_revision"],
                "review_revision": review.context["review_revision"],
            },
        )

        booking = self.account.bookings.get()
        self.assertRedirects(
            response,
            reverse("hotel:booking_detail", args=(booking.pk,)),
        )
        create_payment.assert_not_called()
        self.assertNotIn("assisted_customer_id", self.client.session)
        self.assertNotIn("booking_data", self.client.session)

    def prepare_booking_confirmation(self, pet):
        start = timezone.localdate() + timedelta(days=14)
        self.client.post(
            reverse("hotel:booking_stay"),
            {
                "offer_id": self.stay_offer.pk,
                "pet_ids": [pet.pk],
                "start_date": start,
                "end_date": start + timedelta(days=1),
            },
        )
        token = self.client.session["booking_data"]["intent_token"]
        self.client.post(reverse("hotel:booking_services"), {"intent_token": token})
        review = self.client.get(reverse("hotel:booking_review"))
        return {
            "terms_accepted": True,
            "intent_token": token,
            "draft_revision": review.context["draft_revision"],
            "review_revision": review.context["review_revision"],
        }

    @patch("hotel.booking_views.create_payment_attempt")
    def test_old_review_cannot_confirm_changed_price_even_after_new_review(self, create_payment):
        reviewed = self.prepare_booking_confirmation(self.pet)
        item = self.stay_offer.catalog_item
        item.unit_price_eur = Decimal("13.00")
        item.save(update_fields=("unit_price_eur",))
        new_review = self.client.get(reverse("hotel:booking_review"))
        self.assertEqual(reviewed["draft_revision"], new_review.context["draft_revision"])
        self.assertNotEqual(reviewed["review_revision"], new_review.context["review_revision"])

        url = reverse("hotel:booking_confirm")
        stale = self.client.post(url, reviewed)

        self.assertRedirects(stale, reverse("hotel:booking_review"))
        for invalid_revision in ("", "é" * 64):
            with self.subTest(revision=invalid_revision):
                invalid = self.client.post(url, {**reviewed, "review_revision": invalid_revision})
                self.assertRedirects(invalid, reverse("hotel:booking_review"))
        self.assertFalse(self.account.bookings.exists())
        create_payment.assert_not_called()
        create_payment.return_value = SimpleNamespace(
            payment_url="https://shortener.test.easypay.pt/reviewed",
            status=PaymentStatus.PENDING,
            can_be_paid=True,
        )
        fresh = self.client.post(
            url, {**reviewed, "review_revision": new_review.context["review_revision"]}
        )
        self.assertRedirects(
            fresh, "https://shortener.test.easypay.pt/reviewed", fetch_redirect_response=False
        )
        self.assertEqual(self.account.bookings.get().total_price_eur, Decimal("13.00"))

    @patch("hotel.booking_views.create_payment_attempt")
    def test_changed_reviewed_promotion_creates_no_booking_or_redemption(self, create_payment):
        reviewed = self.prepare_booking_confirmation(self.pet)
        promotion = Promotion.objects.create(
            name="Review promo",
            code="REVIEW10",
            value=10,
            discount_type=DiscountType.PERCENTAGE,
            eligible_sale_channels=[SaleChannel.DATE_RANGE],
        )
        review = self.client.get(
            reverse("hotel:booking_review"), {"promotion_code": promotion.code}
        )
        promotion.value = 20
        promotion.save(update_fields=("value",))

        rejected = self.client.post(
            reverse("hotel:booking_confirm"),
            {
                **reviewed,
                "review_revision": review.context["review_revision"],
                "promotion_code": promotion.code,
            },
        )
        self.assertIn("promotion_code=REVIEW10", rejected.url)
        self.assertFalse(self.account.bookings.exists())
        self.assertFalse(promotion.redemptions.exists())
        create_payment.assert_not_called()

    @patch("hotel.booking_views.create_payment_attempt")
    def test_promotion_night_limits_are_reviewed_and_shown_when_moving(self, create_payment):
        reviewed = self.prepare_booking_confirmation(self.pet)
        check_in = timezone.localdate() + timedelta(days=14)
        first_night = check_in - timedelta(days=3)
        last_night = check_in + timedelta(days=3)
        promotion = Promotion.objects.create(
            name="Promotion with dates",
            code="NIGHTS10",
            value=10,
            discount_type=DiscountType.PERCENTAGE,
            eligible_sale_channels=[SaleChannel.DATE_RANGE],
            service_starts_on=first_night,
            service_ends_on=last_night,
        )
        review_url = reverse("hotel:booking_review")
        review = self.client.get(review_url, {"promotion_code": promotion.code})
        dates = (
            f"from {date_format(first_night, 'DATE_FORMAT')} "
            f"to {date_format(last_night, 'DATE_FORMAT')}, inclusive."
        )
        self.assertContains(review, dates)
        post = {
            **reviewed,
            "review_revision": review.context["review_revision"],
            "promotion_code": promotion.code,
        }
        confirm_url = reverse("hotel:booking_confirm")
        for field in ("service_starts_on", "service_ends_on"):
            with self.subTest(field=field):
                original = getattr(promotion, field)
                setattr(promotion, field, original + timedelta(days=1))
                promotion.save(update_fields=(field,))
                rejected = self.client.post(confirm_url, post)
                self.assertIn("promotion_code=NIGHTS10", rejected.url)
                self.assertFalse(self.account.bookings.exists())
                self.assertFalse(promotion.redemptions.exists())
                create_payment.assert_not_called()
                setattr(promotion, field, original)
                promotion.save(update_fields=(field,))

        create_payment.return_value = SimpleNamespace(
            payment_url="https://shortener.test.easypay.pt/reviewed",
            status=PaymentStatus.PENDING,
            can_be_paid=True,
        )
        self.client.post(confirm_url, post)
        booking = self.account.bookings.get()
        promotion.service_starts_on = check_in + timedelta(days=14)
        promotion.service_ends_on = check_in + timedelta(days=21)
        promotion.save(update_fields=("service_starts_on", "service_ends_on"))

        modify_url = reverse("hotel:booking_modify", args=[booking.pk])
        self.assertContains(self.client.get(modify_url), dates)
        with override("pt"):
            localized = self.client.get(modify_url, HTTP_ACCEPT_LANGUAGE="pt")
            for night in (first_night, last_night):
                self.assertContains(localized, date_format(night, "DATE_FORMAT"))

    @patch("hotel.booking_views.create_payment_attempt")
    def test_editing_published_terms_invalidates_the_previous_review(self, create_payment):
        terms = LegalDocument.objects.create(
            doc_type=LegalDocument.DocumentType.TERMS,
            effective_date=timezone.localdate(),
        )
        section = LegalDocumentSection.objects.create(document=terms, title="Hotel terms")
        clause = LegalDocumentSectionLineItem.objects.create(section=section, text="Before")
        reviewed = self.prepare_booking_confirmation(self.pet)
        clause.text = "After"
        clause.save()

        response = self.client.post(reverse("hotel:booking_confirm"), reviewed)

        self.assertRedirects(response, reverse("hotel:booking_review"))
        self.assertFalse(self.account.bookings.exists())
        create_payment.assert_not_called()

    @patch("hotel.booking_views.create_payment_attempt")
    def test_terms_effective_at_lisbon_midnight_invalidate_hotel_checkout(self, create_payment):
        LegalDocument.objects.create(
            doc_type=LegalDocument.DocumentType.TERMS,
            effective_date=date(2027, 5, 3),
        )
        with patch(
            "django.utils.timezone.now", return_value=datetime(2027, 5, 2, 22, 45, tzinfo=UTC)
        ):
            self.client.force_login(self.account.user)
            reviewed = self.prepare_booking_confirmation(self.pet)
        with patch(
            "django.utils.timezone.now", return_value=datetime(2027, 5, 2, 23, 10, tzinfo=UTC)
        ):
            rejected = self.client.post(reverse("hotel:booking_confirm"), reviewed)

        self.assertRedirects(
            rejected, reverse("hotel:booking_review"), fetch_redirect_response=False
        )
        self.assertFalse(self.account.bookings.exists())
        create_payment.assert_not_called()

    @patch("hotel.booking_views.create_payment_attempt")
    def test_editing_billing_details_requires_a_fresh_review(self, create_payment):
        self.account.user.first_name = "Original billing name"
        self.account.user.save(update_fields=("first_name",))
        reviewed = self.prepare_booking_confirmation(self.pet)
        review = self.client.get(reverse("hotel:booking_review"))
        self.assertContains(review, "Original billing name")
        self.assertContains(review, self.account.tax_number)
        self.account.tax_number = "987654321"
        self.account.save(update_fields=("tax_number",))

        rejected = self.client.post(reverse("hotel:booking_confirm"), reviewed)

        self.assertRedirects(rejected, reverse("hotel:booking_review"))
        self.assertFalse(self.account.bookings.exists())
        create_payment.assert_not_called()

    @patch("hotel.booking_views.create_payment_attempt")
    def test_paid_and_cancelled_booking_confirm_replays_keep_the_original_booking(
        self, create_payment
    ):
        data = self.prepare_booking_confirmation(self.pet)
        create_payment.return_value = SimpleNamespace(
            payment_url="https://shortener.test.easypay.pt/booking",
            status=PaymentStatus.PENDING,
            can_be_paid=True,
        )
        confirm_url = reverse("hotel:booking_confirm")
        self.client.post(confirm_url, {**data, "special_requests": "Original request"})
        booking = self.account.bookings.get()

        for status, route in (
            (BookingStatus.PAID, "hotel:booking_success"),
            (BookingStatus.CANCELLED, "hotel:booking_detail"),
        ):
            booking.status = status
            booking.save(update_fields=("status",))
            response = self.client.post(
                confirm_url, {**data, "special_requests": "Changed request"}
            )
            self.assertRedirects(
                response, reverse(route, args=(booking.pk,)), fetch_redirect_response=False
            )

        booking.refresh_from_db()
        self.assertEqual(self.account.bookings.count(), 1)
        self.assertEqual(booking.notes, "Original request")
        create_payment.assert_called_once()

    @patch("hotel.booking_views.create_payment_attempt")
    def test_review_from_another_tab_cannot_confirm_the_newly_selected_dog(self, create_payment):
        older_data = self.prepare_booking_confirmation(self.pet)
        another_pet = create_pet(self.account, name="Second dog")
        current_data = self.prepare_booking_confirmation(another_pet)
        confirm_url = reverse("hotel:booking_confirm")
        create_payment.return_value = SimpleNamespace(
            payment_url="https://shortener.test.easypay.pt/booking",
            status=PaymentStatus.PENDING,
            can_be_paid=True,
        )

        response = self.client.post(confirm_url, older_data)
        self.assertRedirects(response, reverse("hotel:booking_review"))
        self.assertFalse(self.account.bookings.exists())
        create_payment.assert_not_called()

        self.client.post(confirm_url, current_data)

        self.assertEqual(self.account.bookings.get().stays.get().pet_id, another_pet.pk)

    def test_anonymous_customer_is_sent_to_login_before_accessing_wizard(self):
        self.client.logout()
        wizard_url = reverse("hotel:booking_stay")

        response = self.client.get(wizard_url)

        self.assertEqual(response.status_code, 302)
        self.assertIn(f"next={wizard_url}", response.url)

    def test_review_rejects_catalog_item_removed_after_first_step(self):
        session = self.client.session
        session["booking_data"] = {
            "offer_id": str(self.stay_offer.pk),
            "pet_ids": [str(self.pet.pk)],
            "start_date": (date.today() + timedelta(days=14)).isoformat(),
            "end_date": (date.today() + timedelta(days=17)).isoformat(),
        }
        session.save()
        self.stay.is_active = False
        self.stay.save(update_fields=("is_active",))

        response = self.client.get(reverse("hotel:booking_review"))

        self.assertRedirects(response, reverse("hotel:booking_stay"))

    def test_one_night_booking_is_valid(self):
        start_date = date.today() + timedelta(days=14)

        response = self.client.post(
            reverse("hotel:booking_stay"),
            {
                "offer_id": self.stay_offer.pk,
                "pet_ids": [self.pet.pk],
                "start_date": start_date,
                "end_date": start_date + timedelta(days=1),
            },
        )

        self.assertRedirects(response, reverse("hotel:booking_services"))
        self.assertEqual(
            self.client.session["booking_data"]["end_date"],
            str(start_date + timedelta(days=1)),
        )

    def test_review_shows_species_and_breed_for_each_dog(self):
        session = self.client.session
        session["booking_data"] = {
            "offer_id": str(self.stay_offer.pk),
            "pet_ids": [str(self.pet.pk)],
            "start_date": (date.today() + timedelta(days=14)).isoformat(),
            "end_date": (date.today() + timedelta(days=15)).isoformat(),
        }
        session.save()

        response = self.client.get(reverse("hotel:booking_review"))

        self.assertContains(response, "Dog • Mixed")

    def test_staff_can_book_for_selected_customer(self):
        staff = create_account(username="staff", staff=True)
        self.client.force_login(staff.user)
        session = self.client.session
        session["assisted_customer_id"] = self.account.pk
        session.save()

        response = self.client.get(reverse("hotel:booking_stay"))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(list(response.context["pets"]), [self.pet])

    def test_assisted_review_explains_price_review_before_payment_link(self):
        staff = create_account(username="review-staff", staff=True)
        self.client.force_login(staff.user)
        session = self.client.session
        session["assisted_customer_id"] = self.account.pk
        session["booking_data"] = {
            "offer_id": str(self.stay_offer.pk),
            "pet_ids": [str(self.pet.pk)],
            "start_date": (date.today() + timedelta(days=14)).isoformat(),
            "end_date": (date.today() + timedelta(days=15)).isoformat(),
        }
        session.save()

        response = self.client.get(reverse("hotel:booking_review"))

        self.assertContains(response, "Create booking for review")
        self.assertContains(response, "review or adjust the final price")
        self.assertNotContains(response, "Confirm &amp; Pay Now")


@override_settings(EASYPAY_ENVIRONMENT="sandbox")
class BookingManagementViewTests(TestCase):
    def setUp(self):
        self.account = create_account()
        self.booking, self.stay = create_booking(self.account, duration=3)
        self.client.force_login(self.account.user)

    def modification_revision(self):
        response = self.client.get(reverse("hotel:booking_modify", args=[self.booking.pk]))
        self.assertContains(response, 'name="edit_revision"')
        return response.context["form"]["edit_revision"].value()

    def test_reschedule_preserves_duration_for_every_pet_stay(self):
        second_pet = create_pet(self.account, name="Luna")
        _, second_stay = create_booking(
            self.account,
            stay_item=self.stay.catalog_item,
            pet=second_pet,
            duration=3,
        )
        second_stay.booking = self.booking
        second_stay.save(update_fields=("booking",))
        new_start = date.today() + timedelta(days=30)

        response = self.client.post(
            reverse("hotel:booking_modify", kwargs={"booking_id": self.booking.pk}),
            {"start_date": new_start, "edit_revision": self.modification_revision()},
        )

        self.assertRedirects(
            response,
            reverse("hotel:booking_detail", kwargs={"pk": self.booking.pk}),
        )
        for stay in self.booking.stays.all():
            self.assertEqual(stay.start_date, new_start)
            self.assertEqual(stay.end_date, new_start + timedelta(days=3))

    def test_direct_reschedule_is_blocked_inside_policy_window(self):
        self.stay.start_date = date.today() + timedelta(days=2)
        self.stay.end_date = date.today() + timedelta(days=5)
        self.stay.save(update_fields=("start_date", "end_date"))

        response = self.client.post(
            reverse("hotel:booking_modify", kwargs={"booking_id": self.booking.pk}),
            {"start_date": date.today() + timedelta(days=20)},
        )

        self.assertRedirects(
            response,
            reverse("hotel:booking_detail", kwargs={"pk": self.booking.pk}),
        )
        self.stay.refresh_from_db()
        self.assertEqual(self.stay.start_date, date.today() + timedelta(days=2))

    def test_cancel_confirmation_contains_csrf_protection(self):
        response = self.client.get(
            reverse("hotel:booking_cancel_confirm", kwargs={"booking_id": self.booking.pk})
        )

        self.assertContains(response, 'name="csrfmiddlewaretoken"')

    def test_staff_can_reschedule_inside_customer_policy_window(self):
        self.stay.start_date = date.today() + timedelta(days=2)
        self.stay.end_date = date.today() + timedelta(days=5)
        self.stay.save(update_fields=("start_date", "end_date"))
        staff = create_account(username="reschedule-staff", staff=True)
        self.client.force_login(staff.user)
        new_start = date.today() + timedelta(days=20)

        response = self.client.post(
            reverse("hotel:booking_modify", kwargs={"booking_id": self.booking.pk}),
            {"start_date": new_start, "edit_revision": self.modification_revision()},
        )

        self.assertRedirects(
            response,
            reverse("hotel:booking_detail", kwargs={"pk": self.booking.pk}),
        )
        self.stay.refresh_from_db()
        self.assertEqual(self.stay.start_date, new_start)
        self.assertEqual(self.stay.end_date, new_start + timedelta(days=3))

    def test_blank_or_unrepresentable_booking_dates_leave_the_form_open(self):
        url = reverse("hotel:booking_modify", args=[self.booking.pk])
        revision = self.modification_revision()
        for value, error in (
            ("", "This field is required."),
            ("9999-12-31", "The new dates are outside the supported range."),
        ):
            with self.subTest(value=value):
                response = self.client.post(url, {"start_date": value, "edit_revision": revision})
                self.assertContains(response, error)
                self.assertFalse(
                    self.booking.events.filter(event_type=BookingEventType.RESCHEDULED)
                )

    def test_same_booking_dates_leave_exact_appointments_and_history_intact(self):
        service = add_booking_extra(self.stay)
        scheduled = timezone.make_aware(datetime.combine(self.stay.start_date, time(10)))
        service.scheduled_time = scheduled
        service.save(update_fields=("scheduled_time",))
        appointment = ServiceFulfilment.objects.create(
            booking_service=service,
            pet=self.stay.pet,
            status=ServiceFulfilmentStatus.SCHEDULED,
            scheduled_starts_at=scheduled,
            scheduled_ends_at=scheduled + timedelta(hours=1),
        )
        response = self.client.post(
            reverse("hotel:booking_modify", args=[self.booking.pk]),
            {"start_date": self.stay.start_date, "edit_revision": self.modification_revision()},
            follow=True,
        )

        self.assertContains(response, "The booking dates are unchanged.")
        appointment.refresh_from_db()
        service.refresh_from_db()
        self.assertEqual(service.scheduled_time, scheduled)
        self.assertEqual(appointment.scheduled_starts_at, scheduled)
        self.assertEqual(appointment.status, ServiceFulfilmentStatus.SCHEDULED)
        self.assertFalse(self.booking.events.filter(event_type=BookingEventType.RESCHEDULED))

    def test_an_old_tab_cannot_overwrite_a_newer_booking_date_change(self):
        url = reverse("hotel:booking_modify", args=[self.booking.pk])
        old_revision = self.modification_revision()
        new_start = self.stay.start_date + timedelta(days=30)
        first = self.client.post(url, {"start_date": new_start, "edit_revision": old_revision})
        self.assertEqual(first.status_code, 302)

        repeated = self.client.post(
            url, {"start_date": new_start + timedelta(days=3), "edit_revision": old_revision}
        )

        self.assertContains(repeated, "This booking changed while you were editing.")
        self.stay.refresh_from_db()
        self.assertEqual(self.stay.start_date, new_start)
        self.assertEqual(
            self.booking.events.filter(event_type=BookingEventType.RESCHEDULED).count(), 1
        )

    def test_checkout_day_appears_in_past_and_not_active_bookings(self):
        today = timezone.localdate()
        self.booking.status = BookingStatus.PAID
        self.booking.save(update_fields=("status",))
        self.stay.start_date = today - timedelta(days=3)
        self.stay.end_date = today
        self.stay.save(update_fields=("start_date", "end_date"))
        url = reverse("hotel:booking_list")
        active = self.client.get(url, {"status": "active"})
        past = self.client.get(url, {"status": "past"})
        self.assertNotIn(self.booking, active.context["page_obj"].object_list)
        self.assertIn(self.booking, past.context["page_obj"].object_list)
        self.assertTrue(self.booking.is_past)
        self.assertFalse(self.booking.is_active)

    def test_pending_booking_detail_links_to_payment_retry(self):
        response = self.client.get(reverse("hotel:booking_detail", kwargs={"pk": self.booking.pk}))

        self.assertEqual(response.status_code, 200)
        self.assertContains(
            response,
            reverse(
                "hotel:booking_retry",
                kwargs={"booking_id": self.booking.pk},
            ),
        )

    def test_cancelled_booking_detail_has_no_payment_action(self):
        self.booking.status = BookingStatus.CANCELLED
        self.booking.save(update_fields=("status", "updated_at"))
        self.booking.payment_attempts.create(
            merchant_reference="cancelled-booking-stale-link",
            payment_url="https://shortener.test.easypay.pt/stale-link",
            amount_eur=self.booking.total_price_eur,
            expires_at=timezone.now() + timedelta(hours=1),
        )

        response = self.client.get(reverse("hotel:booking_detail", args=(self.booking.pk,)))

        self.assertContains(response, "No further payment is required")
        self.assertNotContains(response, "Complete Payment")
        self.assertNotContains(response, "Try payment again")

    def test_staff_booking_detail_never_links_directly_to_hosted_payment(self):
        payment = self.booking.payment_attempts.create(
            merchant_reference="staff-must-not-pay",
            payment_url="https://shortener.test.easypay.pt/customer-only",
            amount_eur=self.booking.total_price_eur,
            expires_at=timezone.now() + timedelta(days=1),
        )
        staff = create_account(username="payment-staff", staff=True)
        self.client.force_login(staff.user)

        response = self.client.get(reverse("hotel:booking_detail", kwargs={"pk": self.booking.pk}))

        self.assertContains(response, "Send link for payment")
        self.assertNotContains(response, payment.payment_url)

    def test_staff_retry_explains_that_customer_receives_and_pays_from_email(self):
        payment = self.booking.payment_attempts.create(
            merchant_reference="staff-email-explanation",
            payment_url="https://shortener.test.easypay.pt/customer-only",
            amount_eur=self.booking.total_price_eur,
            expires_at=timezone.now() + timedelta(days=1),
        )
        staff = create_account(username="payment-delivery-staff", staff=True)
        self.client.force_login(staff.user)

        response = self.client.get(
            reverse("hotel:booking_retry", kwargs={"booking_id": self.booking.pk})
        )

        self.assertContains(response, "Send link for payment")
        self.assertContains(response, self.booking.customer.user.email)
        self.assertNotContains(response, payment.payment_url)

    def test_retry_is_blocked_after_the_booking_start_date(self):
        self.stay.start_date = date.today() - timedelta(days=1)
        self.stay.end_date = date.today() + timedelta(days=1)
        self.stay.save(update_fields=("start_date", "end_date"))

        response = self.client.get(
            reverse("hotel:booking_retry", kwargs={"booking_id": self.booking.pk})
        )

        self.assertRedirects(response, reverse("hotel:booking_list"))

    @patch("hotel.services.payments.refresh_payment_attempt")
    def test_manual_verification_redirects_when_reconciliation_confirms_a_capture(self, refresh):
        payment = self.booking.payment_attempts.create(
            amount_eur=self.booking.total_price_eur,
            merchant_reference="payment-retry-recovery",
            provider_link_id="hosted-link",
        )
        verify_url = reverse("hotel:booking_payment_verify", args=(self.booking.pk,))
        retry_url = reverse("hotel:booking_retry", args=(self.booking.pk,))

        self.assertRedirects(self.client.get(verify_url), retry_url)
        refresh.assert_not_called()

        def finish_payment(_attempt):
            self.booking.status = BookingStatus.PAID
            self.booking.save(update_fields=("status",))
            return payment

        refresh.side_effect = finish_payment
        response = self.client.post(verify_url)

        self.assertRedirects(
            response,
            reverse("hotel:booking_success", args=(self.booking.pk,)),
            fetch_redirect_response=False,
        )
        refresh.assert_called_once_with(payment)

    def test_retry_waits_for_a_finalized_payment_instead_of_prompting_for_payment(self):
        payment = self.booking.payment_attempts.create(
            amount_eur=Decimal("3.25"),
            merchant_reference="payment-retry-multibanco",
            provider_payment_id="multibanco-payment",
            payment_url="https://shortener.test.easypay.pt/finalized",
            expires_at=timezone.now() - timedelta(hours=1),
        )
        response = self.client.get(reverse("hotel:booking_retry", args=(self.booking.pk,)))

        self.assertEqual(response.context["checkout_amount"], payment.amount_eur)
        self.assertContains(response, "Check payment status")
        self.assertNotContains(response, "Try payment again")
        self.assertNotContains(response, payment.payment_url)

    @patch("hotel.services.payments.EasypayClient")
    def test_verification_requires_post_csrf_and_limits_provider_checks_per_booking(self, easypay):
        payment = self.booking.payment_attempts.create(
            amount_eur=self.booking.total_price_eur,
            merchant_reference="unconfirmed-payable-link",
            provider_link_id="valid-hosted-link",
            payment_url="https://shortener.test.easypay.pt/valid-checkout",
            expires_at=timezone.now() + timedelta(hours=1),
        )
        verify_url = reverse("hotel:booking_payment_verify", args=(self.booking.pk,))
        retry_url = reverse("hotel:booking_retry", args=(self.booking.pk,))
        detail_url = reverse("hotel:booking_detail", args=(self.booking.pk,))
        provider = easypay.return_value
        provider.get_payment_link.return_value = {
            "id": payment.provider_link_id,
            "status": "ACTIVE",
        }
        browser = Client(enforce_csrf_checks=True)
        browser.force_login(self.booking.customer.user)

        self.assertEqual(browser.post(verify_url).status_code, 403)
        self.assertRedirects(browser.get(verify_url), retry_url)
        for url in (retry_url, detail_url):
            response = browser.get(url)
            self.assertContains(response, f'method="post" action="{verify_url}"')
            self.assertContains(response, payment.payment_url)
        easypay.assert_not_called()

        csrf = browser.cookies["csrftoken"].value
        for _attempt in range(2):
            self.assertRedirects(browser.post(verify_url, {"csrfmiddlewaretoken": csrf}), retry_url)
        provider.get_payment_link.assert_called_once_with(payment.provider_link_id)
        provider.create_payment_link.assert_not_called()
        self.assertEqual(self.booking.payment_attempts.count(), 1)

        other = create_account(username="unrelated-verifier")
        self.client.force_login(other.user)
        self.assertEqual(self.client.get(verify_url).status_code, 404)
        self.assertEqual(self.client.post(verify_url).status_code, 404)
        provider.get_payment_link.assert_called_once()

    @patch("hotel.services.payments.refresh_payment_attempt")
    def test_staff_verification_failure_preserves_the_link_and_never_opens_checkout(self, refresh):
        payment = self.booking.payment_attempts.create(
            amount_eur=self.booking.total_price_eur,
            merchant_reference="verification-outage",
            provider_link_id="retained-link",
            payment_url="https://shortener.test.easypay.pt/retained-checkout",
            expires_at=timezone.now() + timedelta(hours=1),
        )
        staff = create_account(username="verification-staff", staff=True)
        self.client.force_login(staff.user)
        refresh.side_effect = PaymentGatewayUnavailable("temporary outage")

        response = self.client.post(
            reverse("hotel:booking_payment_verify", args=(self.booking.pk,)), follow=True
        )

        self.assertContains(response, "We could not verify the payment right now.")
        self.assertNotContains(response, payment.payment_url)
        refresh.assert_called_once_with(payment)
        payment.refresh_from_db()
        self.assertTrue(payment.can_be_paid)
        self.assertEqual(self.booking.payment_attempts.count(), 1)

    @patch("hotel.booking_views.send_booking_payment_link_email")
    @patch("hotel.booking_views.create_payment_attempt")
    def test_staff_retry_emails_link_instead_of_opening_checkout(self, create, send):
        payment = self.booking.payment_attempts.create(
            merchant_reference="staff-email-link",
            payment_url="https://shortener.test.easypay.pt/customer-only",
            amount_eur=self.booking.total_price_eur,
            expires_at=timezone.now() + timedelta(hours=1),
        )
        create.return_value = payment
        staff = create_account(username="retry-staff", staff=True)
        self.client.force_login(staff.user)

        url = reverse("hotel:booking_retry", kwargs={"booking_id": self.booking.pk})
        review = self.client.get(url)
        response = self.client.post(
            url, {"payment_review_revision": review.context["payment_review_revision"]}
        )

        self.assertRedirects(
            response,
            reverse("hotel:booking_detail", kwargs={"pk": self.booking.pk}),
        )
        send.assert_called_once_with(payment)
        self.assertFalse(create.call_args.kwargs["notify_customer"])

    def test_retry_shows_the_frozen_amount_on_an_existing_link(self):
        payment = self.booking.payment_attempts.create(
            merchant_reference="frozen-existing-link",
            payment_url="https://shortener.test.easypay.pt/frozen-link",
            amount_eur=Decimal("3.25"),
            expires_at=timezone.now() + timedelta(hours=5),
        )
        response = self.client.get(reverse("hotel:booking_retry", args=(self.booking.pk,)))
        self.assertEqual(response.context["checkout_amount"], payment.amount_eur)
        self.assertEqual(response.context["payment_expires_at"], payment.expires_at)
        self.assertContains(response, "This link keeps the amount saved when it was created.")
        self.assertContains(response, payment.payment_url)

    @override_settings(EASYPAY_ENVIRONMENT="production")
    def test_booking_with_wrong_environment_link_only_offers_verification(self):
        payment = self.booking.payment_attempts.create(
            merchant_reference="wrong-environment-link",
            provider_link_id="link-bad",
            payment_url="https://shortener.test.easypay.pt/wrong-environment",
            amount_eur=self.booking.total_price_eur,
            expires_at=timezone.now() + timedelta(hours=1),
        )
        detail = self.client.get(reverse("hotel:booking_detail", args=(self.booking.pk,)))
        retry = self.client.get(reverse("hotel:booking_retry", args=(self.booking.pk,)))

        for response in (detail, retry):
            self.assertContains(response, "Check payment status")
            self.assertNotContains(response, payment.payment_url)
            self.assertNotContains(response, "Try payment again")

    def test_retry_with_invalid_billing_data_links_to_the_customer_profile(self):
        customer = self.booking.customer
        customer.tax_number = "123456780"
        customer.save(update_fields=("tax_number",))
        url = reverse("hotel:booking_retry", args=(self.booking.pk,))

        review = self.client.get(url)
        self.assertContains(review, f'href="{reverse("accounts:user_change")}"')
        self.assertContains(review, "Enter a valid Portuguese tax number.")
        self.assertNotContains(review, "Try payment again")
        response = self.client.post(
            url, {"payment_review_revision": review.context["payment_review_revision"]}
        )
        self.assertRedirects(response, url)
        self.assertFalse(self.booking.payment_attempts.exists())

    @patch("hotel.booking_views.cancel_booking")
    def test_cancellation_post_uses_domain_service(self, cancel_booking):
        cancel_booking.return_value = BookingCancellationResult(refund_requested=False)

        review = self.client.get(reverse("hotel:booking_cancel_confirm", args=(self.booking.pk,)))
        revision = review.context["cancellation_revision"]
        response = self.client.post(
            reverse("hotel:booking_cancel", args=(self.booking.pk,)),
            {"cancellation_revision": revision},
        )

        self.assertRedirects(
            response,
            reverse("hotel:booking_detail", kwargs={"pk": self.booking.pk}),
        )
        cancel_booking.assert_called_once_with(
            self.booking,
            actor=self.account.user,
            enforce_customer_policy=True,
            reviewed_revision=revision,
        )

    @patch("hotel.booking_views.cancel_booking")
    def test_staff_cancellation_bypasses_customer_notice_window(self, cancel_booking):
        cancel_booking.return_value = BookingCancellationResult(refund_requested=False)
        staff = create_account(username="cancellation-staff", staff=True)
        self.client.force_login(staff.user)

        review = self.client.get(reverse("hotel:booking_cancel_confirm", args=(self.booking.pk,)))
        revision = review.context["cancellation_revision"]
        self.client.post(
            reverse("hotel:booking_cancel", args=(self.booking.pk,)),
            {"cancellation_revision": revision},
        )

        cancel_booking.assert_called_once_with(
            self.booking,
            actor=staff.user,
            enforce_customer_policy=False,
            reviewed_revision=revision,
        )

    @override_settings(HOTEL_REFUND_PERCENTAGE=0.85)
    @patch("hotel.services.bookings.request_booking_refund")
    def test_cancellation_requires_new_review_if_refundable_balance_changed(self, request_refund):
        self.booking.status = BookingStatus.PAID
        self.booking.save(update_fields=("status",))
        payment = self.booking.payment_attempts.create(
            merchant_reference="cancellation-review",
            provider_capture_id="capture-booking",
            amount_eur=self.booking.total_price_eur,
            status=PaymentStatus.PAID,
        )
        review = self.client.get(reverse("hotel:booking_cancel_confirm", args=(self.booking.pk,)))
        self.assertContains(review, "51.00")
        self.assertContains(review, "85%")
        self.assertNotContains(review, "%%")
        payment.booking_refunds.create(
            amount_eur=Decimal("20.00"),
            refund_reference="partial-before-cancel",
            reason="Partially refunded",
            status=BookingRefundStatus.REFUNDED,
        )
        response = self.client.post(
            reverse("hotel:booking_cancel", args=(self.booking.pk,)),
            {"cancellation_revision": review.context["cancellation_revision"]},
        )
        self.assertRedirects(
            response, reverse("hotel:booking_cancel_confirm", args=(self.booking.pk,))
        )
        self.booking.refresh_from_db()
        self.assertEqual(self.booking.status, BookingStatus.PAID)
        request_refund.assert_not_called()


class PublicCatalogViewTests(TestCase):
    def test_pricing_page_reads_local_projection_without_toconline_request(self):
        catalog_item = create_catalog_item()
        catalog_item.is_public = True
        catalog_item.save(update_fields=("is_public",))
        create_catalog_offer(catalog_item)

        with patch(
            "olhocao.integrations.toconline.TocOnlineGateway.list_services",
            side_effect=AssertionError("remote request was not expected"),
        ):
            response = self.client.get(reverse("frontoffice:pricing"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Hotel")
        self.assertNotContains(response, static("images/services/hotel-stay.webp"))

    def test_home_uses_local_generated_artwork(self):
        response = self.client.get(reverse("frontoffice:home"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, static("images/services/park-play.webp"))
        self.assertContains(response, static("images/testimonials/golden-retriever.webp"))
        self.assertNotContains(response, "placedog.net")
        self.assertNotIn("placedog.net", response["Content-Security-Policy"])


class HealthCheckTests(TestCase):
    def test_form_action_allows_only_the_current_easypay_environment(self):
        expected = {
            "sandbox": {
                "'self'",
                "https://shortener.test.easypay.pt",
                "https://payment-page.test.easypay.pt",
                "https://cc.test.easypay.pt",
            },
            "production": {
                "'self'",
                "https://easypay.pt/s/",
                "https://pay.easypay.pt",
                "https://payment-page.easypay.pt",
                "https://cc.easypay.pt",
            },
        }
        for environment, origins in expected.items():
            with (
                self.subTest(environment=environment),
                override_settings(
                    SECURE_CSP={
                        **settings.SECURE_CSP,
                        "form-action": easypay_form_actions(environment),
                    }
                ),
            ):
                response = self.client.get(reverse("frontoffice:home"))
                form_action = next(
                    directive.split()[1:]
                    for directive in response["Content-Security-Policy"].split(";")
                    if directive.strip().startswith("form-action ")
                )
                self.assertEqual(set(form_action), origins)

    def test_liveness_and_readiness_are_available(self):
        liveness = self.client.get(reverse("health_live"))

        self.assertEqual(liveness.json(), {"status": "ok"})
        self.assertEqual(self.client.get(reverse("health_ready")).json(), {"status": "ok"})
        self.assertIn("default-src 'self'", liveness["Content-Security-Policy"])
        self.assertEqual(
            liveness["Permissions-Policy"],
            "camera=(), geolocation=(), microphone=()",
        )

    def test_inline_scripts_require_a_per_response_csp_nonce(self):
        response = self.client.get(reverse("frontoffice:home"))
        policy = response["Content-Security-Policy"]
        nonce = policy.split("'nonce-", 1)[1].split("'", 1)[0]

        second_response = self.client.get(reverse("frontoffice:home"))
        second_policy = second_response["Content-Security-Policy"]
        second_nonce = second_policy.split("'nonce-", 1)[1].split("'", 1)[0]

        self.assertIn("script-src 'self' 'nonce-", policy)
        self.assertNotIn("script-src 'self' 'unsafe-inline'", policy)
        self.assertContains(response, f'nonce="{nonce}"', count=2)
        self.assertContains(second_response, f'nonce="{second_nonce}"', count=2)
        self.assertNotEqual(nonce, second_nonce)

    def test_request_id_is_preserved_only_when_safe(self):
        response = self.client.get(reverse("health_live"), headers={"X-Request-ID": "job-42"})
        unsafe = self.client.get(
            reverse("health_live"),
            headers={"X-Request-ID": "invalid request id with spaces"},
        )

        self.assertEqual(response["X-Request-ID"], "job-42")
        self.assertNotEqual(unsafe["X-Request-ID"], "invalid request id with spaces")
        self.assertEqual(len(unsafe["X-Request-ID"]), 32)

    @override_settings(SECURE_SSL_REDIRECT=True)
    def test_internal_health_checks_are_exempt_from_https_redirect(self):
        self.assertEqual(self.client.get(reverse("health_live")).status_code, 200)
        self.assertEqual(self.client.get(reverse("health_ready")).status_code, 200)
        self.assertEqual(self.client.get(reverse("frontoffice:home")).status_code, 301)
