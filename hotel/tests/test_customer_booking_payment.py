from datetime import timedelta

from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from hotel.models import PaymentStatus
from hotel.services.payment_lifecycle import PROVIDER_CHECKOUT_CLOSED
from hotel.tests.factories import create_account, create_booking


@override_settings(EASYPAY_ENVIRONMENT="sandbox")
class CustomerBookingPresentationTests(TestCase):
    def setUp(self):
        self.customer = create_account()
        self.client.force_login(self.customer.user)
        self.list_url = reverse("hotel:booking_list")

    def get(self, url, data=None):
        return self.client.get(url, data, HTTP_ACCEPT_LANGUAGE="en")

    def test_empty_list_distinguishes_no_bookings_from_no_matches(self):
        empty = self.get(self.list_url, {"status": "active"})
        self.assertContains(empty, "You do not have any hotel bookings yet.")
        self.assertContains(empty, reverse("hotel:booking_stay"))
        self.assertNotContains(empty, 'id="status-filter"')

        create_booking(self.customer)
        filtered = self.get(self.list_url, {"status": "active"})
        self.assertContains(filtered, "No bookings match this filter")
        self.assertContains(filtered, "View all bookings")
        self.assertContains(filtered, 'id="status-filter"')
        self.assertNotContains(filtered, "You do not have any hotel bookings yet.")

    def test_expired_payment_can_be_retried_after_uncertainty_is_resolved(self):
        booking, _ = create_booking(self.customer)
        hosted = "https://shortener.test.easypay.pt/expired-checkout"
        detail_url = reverse("hotel:booking_detail", args=(booking.pk,))
        retry_url = reverse("hotel:booking_retry", args=(booking.pk,))
        verify_url = reverse("hotel:booking_payment_verify", args=(booking.pk,))
        payment = booking.payment_attempts.create(
            merchant_reference="expired-link",
            payment_url=hosted,
            provider_link_id="old-hosted-link",
            amount_eur=booking.total_price_eur,
            status=PaymentStatus.EXPIRED,
            expires_at=timezone.now() - timedelta(hours=2),
        )

        listing = self.get(self.list_url)
        self.assertContains(listing, "Waiting for payment confirmation")
        self.assertContains(listing, f"{detail_url}#booking-payment-title")
        self.assertNotContains(listing, retry_url)
        detail = self.get(detail_url)
        self.assertContains(detail, f'action="{verify_url}"', count=1)
        self.assertNotContains(detail, hosted)
        self.assertNotContains(detail, retry_url)

        payment.events.create(
            event_type=PROVIDER_CHECKOUT_CLOSED,
            fingerprint="expired-link-closed",
        )
        for url in (self.list_url, detail_url):
            with self.subTest(url=url):
                response = self.get(url)
                self.assertContains(response, "The previous payment attempt expired.")
                self.assertContains(response, "Try payment again")
                self.assertContains(response, retry_url)
                self.assertNotContains(response, hosted)

    def test_booking_with_a_passed_start_date_offers_no_new_payment(self):
        booking, _ = create_booking(self.customer, start_in_days=-1, duration=4)
        detail_url = reverse("hotel:booking_detail", args=(booking.pk,))
        retry_url = reverse("hotel:booking_retry", args=(booking.pk,))

        for url in (self.list_url, detail_url):
            with self.subTest(url=url):
                response = self.get(url)
                self.assertContains(
                    response, "This booking can no longer be paid because its start date passed."
                )
                self.assertNotContains(response, retry_url)
