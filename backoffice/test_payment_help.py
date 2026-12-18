from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from backoffice.payments import (
    DOCUMENTS,
    FISCAL_HELP,
    ISSUES,
    PAID_ACTIVITY_HELP,
    PAYMENT_HELP,
    PAYMENT_ISSUE_HELP,
    REVIEW_NOTES,
    STATES,
    TYPES,
)
from hotel.models import BookingStatus, PaymentStatus
from hotel.tests.factories import create_account, create_booking, create_catalog_item


class PaymentHelpTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.staff = create_account(username="payment-help-staff", staff=True)
        cls.customer = create_account(username="payment-help-customer")
        stay_item = create_catalog_item()
        cls.disputed, _ = create_booking(
            cls.customer, stay_item=stay_item, status=BookingStatus.PAYMENT_DISPUTED
        )
        cls.disputed.paid_at = timezone.now()
        cls.disputed.save(update_fields=["paid_at"])
        cls.disputed.payment_attempts.create(
            merchant_reference="help-dispute",
            provider_capture_id="disputed-capture",
            amount_eur=cls.disputed.total_price_eur,
            status=PaymentStatus.DISPUTED,
            paid_at=cls.disputed.paid_at,
        )
        cls.verification, _ = create_booking(cls.customer, stay_item=stay_item)
        cls.verification.payment_attempts.create(
            merchant_reference="help-verification",
            amount_eur=cls.verification.total_price_eur,
            link_creation_started_at=timezone.now(),
        )
        cls.normal, _ = create_booking(cls.customer, stay_item=stay_item)
        cls.normal.payment_attempts.create(
            merchant_reference="help-pending",
            amount_eur=cls.normal.total_price_eur,
        )
        cls.paid, _ = create_booking(cls.customer, stay_item=stay_item, status=BookingStatus.PAID)
        cls.paid.payment_attempts.create(
            merchant_reference="help-paid",
            amount_eur=cls.paid.total_price_eur,
            status=PaymentStatus.PAID,
        )

    def test_help_covers_every_projected_state_issue_and_fiscal_status(self):
        self.assertEqual(PAYMENT_HELP.keys(), STATES.keys())
        self.assertEqual(PAYMENT_ISSUE_HELP.keys(), ISSUES.keys() | REVIEW_NOTES.keys())
        self.assertEqual(FISCAL_HELP.keys(), DOCUMENTS.keys())
        self.assertEqual(PAID_ACTIVITY_HELP.keys(), TYPES.keys() - {"hotel"})

    def test_register_renders_guidance_for_normal_movements_and_alerts(self):
        self.client.force_login(self.staff.user)
        response = self.client.get(reverse("backoffice:payments"), HTTP_ACCEPT_LANGUAGE="en")

        self.assertContains(response, '<details class="management-payment-help">', count=4)
        self.assertContains(response, "What should I do?", count=3)
        self.assertContains(response, "What does this mean?", count=1)
        rows = {row["move_parent"]: row for row in response.context["rows"]}
        self.assertIn(
            "The dispute cannot be closed here.", str(rows[self.disputed.pk]["payment_help"])
        )
        self.assertEqual(rows[self.disputed.pk]["move_document"], "missing")
        self.assertIsNone(rows[self.disputed.pk]["fiscal_help"])
        self.assertIn("Check payment status", str(rows[self.verification.pk]["payment_help"]))
        self.assertIn("still awaiting confirmation", str(rows[self.normal.pk]["payment_help"]))
        self.assertIsNone(rows[self.normal.pk]["fiscal_help"])
        self.assertIn("The payment is confirmed.", str(rows[self.paid.pk]["payment_help"]))
        self.assertIn("Check TOConline", str(rows[self.paid.pk]["fiscal_help"]))

    def test_disputed_booking_shows_financial_guidance_only_to_staff(self):
        url = reverse("hotel:booking_detail", args=(self.disputed.pk,))
        self.client.force_login(self.staff.user)
        staff_response = self.client.get(url, HTTP_ACCEPT_LANGUAGE="en")
        self.assertContains(staff_response, "The dispute blocks changes to this booking")
        self.assertContains(staff_response, "Confirm the outcome with Easypay")
        self.assertContains(staff_response, "The dispute cannot be closed here.")
        self.assertNotContains(staff_response, "Issue refund")
        self.assertNotContains(staff_response, "Send link for payment")

        self.client.force_login(self.customer.user)
        customer_response = self.client.get(url, HTTP_ACCEPT_LANGUAGE="en")
        self.assertContains(customer_response, "This booking is on hold")
        self.assertNotContains(customer_response, "Confirm the outcome with Easypay")
        self.assertNotContains(customer_response, "The dispute cannot be closed here.")
