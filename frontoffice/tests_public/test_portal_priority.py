from django.test import TestCase
from django.urls import reverse

from hotel.models import BookingStatus
from hotel.tests.factories import create_account, create_booking


class PortalPriorityTests(TestCase):
    def setUp(self):
        self.customer = create_account(username="portal-priority")
        self.booking, _ = create_booking(self.customer, status=BookingStatus.PENDING)
        self.client.force_login(self.customer.user)

    def test_pending_payment_precedes_cancellation(self):
        response = self.client.get(reverse("hotel:booking_detail", args=[self.booking.pk]))
        content = response.content.decode()
        self.assertIn("Payment is required to confirm this booking.", content)
        self.assertIn("Complete Payment", content)
        self.assertLess(content.index("Complete Payment"), content.index("Cancel booking"))

    def test_cancelled_booking_has_no_payment_action(self):
        self.booking.status = BookingStatus.CANCELLED
        self.booking.save(update_fields=("status",))
        response = self.client.get(reverse("hotel:booking_detail", args=[self.booking.pk]))
        self.assertNotContains(response, reverse("hotel:booking_retry", args=[self.booking.pk]))
