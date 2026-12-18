from datetime import timedelta
from decimal import Decimal
from unittest.mock import Mock, patch

from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import override

from activities.models import OfferingMode, ServiceOffering
from catalog.models import AddOnAvailability
from discounts.models import DiscountType, Promotion, SaleChannel
from hotel.models import Booking, BookingStatus, CatalogBookingKind, PaymentStatus
from hotel.services.bookings import BookingValidationError, create_booking
from hotel.services.checkout_prices import BookingCurrencyReview
from hotel.services.invoicing import issue_booking_document
from hotel.services.payments import (
    PaymentGatewayError,
    create_payment_attempt,
    process_payment_notification,
    send_booking_payment_link_email,
)
from hotel.services.pricing import set_booking_final_price
from hotel.tests.factories import (
    add_booking_extra,
    create_account,
    create_catalog_item,
    create_catalog_offer,
    create_pet,
)
from hotel.tests.factories import (
    create_booking as booking_record,
)
from hotel.tests.test_invoicing import FakeTocOnlineClient
from hotel.tests.test_payments import FakeLinkClient, FakeNotificationClient


@override_settings(EASYPAY_ENVIRONMENT="sandbox")
class HotelCheckoutPriceTests(TestCase):
    def setUp(self):
        self.customer = create_account()
        self.pet = create_pet(self.customer)
        self.item = create_catalog_item(name="Estadia de teste", remote_id="hotel-checkout")
        self.stay = create_catalog_offer(self.item)
        self.extra_item = create_catalog_item(
            name="Extra de teste",
            remote_id="hotel-checkout-extra",
            booking_kind=CatalogBookingKind.EXTRA,
        )
        self.extra = create_catalog_offer(self.extra_item)
        ServiceOffering.objects.create(
            catalog_offer=self.extra, mode=OfferingMode.ONE_OFF, is_published=True
        )
        AddOnAvailability.objects.create(add_on=self.extra, target_type=self.stay.catalog_type)
        self.start = timezone.localdate() + timedelta(days=14)
        self.client.force_login(self.customer.user)

    def selection(self, *, nights=1):
        return {
            "offer_id": str(self.stay.pk),
            "pet_ids": [str(self.pet.pk)],
            "start_date": self.start.isoformat(),
            "end_date": (self.start + timedelta(days=nights)).isoformat(),
        }

    def set_nightly_price(self, price):
        type(self.item).objects.filter(pk=self.item.pk).update(unit_price_eur=Decimal(price))

    def review(self, *, nights=1, promotion="", language="en"):
        stay_url = reverse("hotel:booking_stay")
        services_url = reverse("hotel:booking_services")
        review_url = reverse("hotel:booking_review")
        self.assertRedirects(
            self.client.post(stay_url, self.selection(nights=nights)), services_url
        )
        token = self.client.session["booking_data"]["intent_token"]
        self.assertRedirects(self.client.post(services_url, {"intent_token": token}), review_url)
        return self.client.get(
            review_url, {"promotion_code": promotion}, headers={"Accept-Language": language}
        )

    def confirm(self, review, *, language="en"):
        fields = ("intent_token", "draft_revision", "review_revision", "promotion_code")
        return self.client.post(
            reverse("hotel:booking_confirm"),
            {**{field: review.context[field] for field in fields}, "terms_accepted": True},
            headers={"Accept-Language": language},
        )

    def test_customer_cannot_store_a_booking_with_zero_or_below_minimum_total(self):
        for price, language, alert in (
            ("0.00", "en", "This booking needs a valid price"),
            ("0.01", "en", "The minimum online payment is 0.50 EUR"),
            ("0.49", "pt", "O pagamento mínimo online é de 0,50 EUR"),
        ):
            with self.subTest(price=price), override(language):
                self.set_nightly_price(price)
                review = self.review(language=language)
                self.assertContains(review, alert)
                self.assertNotContains(review, "Confirm & Pay Now")
                with patch("hotel.booking_views.create_payment_attempt") as start_payment:
                    self.assertRedirects(
                        self.confirm(review, language=language), reverse("hotel:booking_review")
                    )
                start_payment.assert_not_called()
                self.assertFalse(Booking.objects.exists())

    def test_two_nights_at_25_cents_create_one_link_at_the_payment_minimum(self):
        self.set_nightly_price("0.25")
        review = self.review(nights=2)
        self.assertContains(review, "Confirm & Pay Now")
        provider = FakeLinkClient()
        with patch("hotel.services.payments.EasypayClient", return_value=provider):
            self.assertRedirects(self.confirm(review), provider.url, fetch_redirect_response=False)
        booking = Booking.objects.get()
        self.assertEqual(booking.total_price_eur, Decimal("0.50"))
        self.assertEqual(booking.stays.get().currency_snapshot, "EUR")
        self.assertEqual(len(provider.created), 1)
        self.assertEqual(provider.created[0][0].amount_eur, Decimal("0.50"))

    def test_too_large_partial_discount_can_be_removed_without_creating_a_booking(self):
        promotion = Promotion.objects.create(
            code="BELOWMIN",
            name="Below minimum",
            discount_type=DiscountType.FIXED,
            value="19.51",
            eligible_sale_channels=[SaleChannel.DATE_RANGE],
        )
        review = self.review(promotion=promotion.code)
        self.assertContains(review, "The minimum online payment is 0.50 EUR")
        self.assertContains(review, "Remove promotion")
        response = self.confirm(review)
        self.assertRedirects(response, reverse("hotel:booking_review") + "?promotion_code=BELOWMIN")
        self.assertFalse(promotion.redemptions.exists())
        self.assertFalse(Booking.objects.exists())
        retry = self.client.get(reverse("hotel:booking_review"))
        self.assertContains(retry, "Confirm & Pay Now")

    def test_100_percent_discount_confirms_the_booking_without_a_payment_attempt(self):
        promotion = Promotion.objects.create(
            code="COMPLIMENTARY",
            name="Entire stay",
            discount_type=DiscountType.PERCENTAGE,
            value="100",
            eligible_sale_channels=[SaleChannel.DATE_RANGE],
        )
        review = self.review(promotion=promotion.code)
        self.assertContains(review, "Confirm complimentary booking")
        with patch("hotel.booking_views.create_payment_attempt") as start_payment:
            response = self.confirm(review)
        booking = Booking.objects.get()
        self.assertRedirects(response, reverse("hotel:booking_success", args=[booking.pk]))
        self.assertEqual(booking.status, BookingStatus.COMPLIMENTARY)
        self.assertTrue(promotion.redemptions.exists())
        start_payment.assert_not_called()

    def test_zero_amount_lines_can_remain_in_a_booking_with_paid_items(self):
        self.set_nightly_price("0.00")
        promotion = Promotion.objects.create(
            code="EXTRAHALF",
            name="Extra half price",
            discount_type=DiscountType.PERCENTAGE,
            value="50",
            eligible_sale_channels=[SaleChannel.ADD_ON],
        )
        stay_url = reverse("hotel:booking_stay")
        self.client.post(stay_url, self.selection())
        services_url = reverse("hotel:booking_services")
        token = self.client.session["booking_data"]["intent_token"]
        field = f"pet-{self.pet.pk}-offer-{self.extra.pk}-quantity"
        self.client.post(services_url, {"intent_token": token, field: 1})
        review = self.client.get(
            reverse("hotel:booking_review"), {"promotion_code": promotion.code}
        )
        self.assertEqual(review.context["promotion_quote"].total_amount_eur, Decimal("10"))
        self.assertContains(review, "Confirm & Pay Now")
        provider = FakeLinkClient()
        with patch("hotel.services.payments.EasypayClient", return_value=provider):
            self.assertRedirects(self.confirm(review), provider.url, fetch_redirect_response=False)
        stay = Booking.objects.get().stays.get()
        self.assertEqual(stay.unit_price_eur_snapshot, Decimal("0"))
        self.assertEqual(stay.discount_amount_eur_snapshot, Decimal("0"))
        self.assertEqual(stay.services.get().discount_amount_eur_snapshot, Decimal("10"))
        self.assertEqual(provider.created[0][0].amount_eur, Decimal("10"))

    def test_promotion_on_zero_price_is_rejected_without_creating_a_complimentary_booking(self):
        self.set_nightly_price("0.00")
        promotion = Promotion.objects.create(
            code="ZERO-CATALOG",
            name="Entire stay",
            discount_type=DiscountType.PERCENTAGE,
            value="100",
            eligible_sale_channels=[SaleChannel.DATE_RANGE],
        )
        review = self.review(promotion=promotion.code)
        self.assertContains(review, "This booking needs a valid price")
        self.assertNotContains(review, "Confirm complimentary booking")
        self.assertFalse(Booking.objects.exists())
        self.assertFalse(promotion.redemptions.exists())

    def test_manual_price_adjustment_allocates_only_to_nonzero_lines(self):
        type(self.extra_item).objects.filter(pk=self.extra_item.pk).update(unit_price_eur=0)
        staff = create_account(username="hotel-adjustment-staff", staff=True)
        data = {
            **self.selection(),
            "pets_services": {str(self.pet.pk): {str(self.extra.pk): {"quantity": 1}}},
        }
        booking = create_booking(self.customer, data, actor=staff.user)
        updated = set_booking_final_price(
            booking, final_price_eur="10.00", reason="Ajuste autorizado", actor=staff.user
        )
        stay = updated.stays.get()
        self.assertEqual(stay.discount_amount_eur_snapshot, Decimal("10"))
        self.assertEqual(stay.services.get().discount_amount_eur_snapshot, Decimal("0"))
        self.assertEqual(updated.total_price_eur, Decimal("10"))

    def test_foreign_currency_stay_is_hidden_and_rejected_by_both_entry_points(self):
        type(self.item).objects.filter(pk=self.item.pk).update(currency="USD")
        self.assertNotContains(self.client.get(reverse("frontoffice:pricing")), self.stay.name)
        self.assertNotContains(self.client.get(reverse("hotel:public")), self.stay.name)
        response = self.client.post(reverse("hotel:booking_stay"), self.selection())
        self.assertContains(response, "This accommodation is no longer available")
        with self.assertRaises(BookingValidationError):
            create_booking(self.customer, self.selection())
        self.assertFalse(Booking.objects.exists())

    def test_foreign_currency_extra_is_hidden_and_forged_quantity_is_rejected(self):
        type(self.extra_item).objects.filter(pk=self.extra_item.pk).update(currency="USD")
        stay_url, services_url = reverse("hotel:booking_stay"), reverse("hotel:booking_services")
        self.assertRedirects(self.client.post(stay_url, self.selection()), services_url)
        self.assertNotContains(self.client.get(services_url), self.extra.name)
        token = self.client.session["booking_data"]["intent_token"]
        field = f"pet-{self.pet.pk}-offer-{self.extra.pk}-quantity"
        response = self.client.post(services_url, {"intent_token": token, field: 1})
        self.assertContains(response, "One or more selected services are unavailable.")
        data = {
            **self.selection(),
            "pets_services": {str(self.pet.pk): {str(self.extra.pk): {"quantity": 1}}},
        }
        with self.assertRaises(BookingValidationError):
            create_booking(self.customer, data)
        self.assertFalse(Booking.objects.exists())

    def test_saved_foreign_currency_anywhere_blocks_payment_but_keeps_existing_link(self):
        booking, stay = booking_record(self.customer)
        extra = add_booking_extra(stay)
        for line in (stay, extra):
            with self.subTest(line=type(line).__name__):
                type(line).objects.filter(pk=line.pk).update(currency_snapshot="USD")
                client = Mock()
                with (
                    override("en"),
                    self.assertRaisesMessage(PaymentGatewayError, "currency other than EUR"),
                ):
                    create_payment_attempt(booking, client=client)
                self.assertEqual(client.mock_calls, [])
                self.assertFalse(booking.payment_attempts.exists())
                retry = self.client.get(reverse("hotel:booking_retry", args=[booking.pk]))
                self.assertContains(retry, "currency other than EUR")
                self.assertNotContains(retry, 'type="submit" class="ui-btn ui-btn-primary')
                type(line).objects.filter(pk=line.pk).update(currency_snapshot="EUR")

        provider = FakeLinkClient()
        attempt = create_payment_attempt(booking, client=provider)
        type(stay).objects.filter(pk=stay.pk).update(currency_snapshot="USD")
        with self.assertRaises(PaymentGatewayError):
            send_booking_payment_link_email(attempt)
        retry = self.client.get(reverse("hotel:booking_retry", args=[booking.pk]))
        self.assertNotContains(retry, provider.url)
        attempt.refresh_from_db()
        self.assertEqual(attempt.status, PaymentStatus.PENDING)
        self.assertEqual(attempt.payment_url, provider.url)

        verified = FakeNotificationClient(attempt)
        with patch("hotel.services.payments._issue_document_without_reverting_payment"):
            process_payment_notification(
                {
                    "id": "single-1",
                    "key": attempt.merchant_reference,
                    "type": "capture",
                    "status": "success",
                },
                client=verified,
            )
        booking.refresh_from_db()
        self.assertEqual(booking.status, BookingStatus.PAID)
        fiscal = FakeTocOnlineClient()
        with self.assertRaises(BookingCurrencyReview):
            issue_booking_document(booking, client=fiscal)
        self.assertEqual(fiscal.created, [])

    def test_existing_link_uses_saved_price_after_catalog_currency_changes(self):
        booking, stay = booking_record(self.customer)
        provider = FakeLinkClient()
        attempt = create_payment_attempt(booking, client=provider)
        type(stay.catalog_item).objects.filter(pk=stay.catalog_item_id).update(
            currency="USD", unit_price_eur=Decimal("70")
        )
        self.assertEqual(create_payment_attempt(booking, client=provider), attempt)
        self.assertEqual(len(provider.created), 1)
        self.assertEqual(attempt.amount_eur, Decimal("60"))

    def test_assisted_zero_price_requires_an_explicit_staff_confirmation(self):
        self.set_nightly_price("0.00")
        staff = create_account(username="hotel-price-staff", staff=True)
        booking = create_booking(self.customer, self.selection(), actor=staff.user)
        self.assertEqual(booking.status, BookingStatus.PENDING)
        with self.assertRaises(PaymentGatewayError):
            create_payment_attempt(booking, client=Mock())
        booking = set_booking_final_price(
            booking, final_price_eur="0.00", reason="Cortesia autorizada", actor=staff.user
        )
        self.assertEqual(booking.status, BookingStatus.COMPLIMENTARY)
        self.assertFalse(booking.payment_attempts.exists())
