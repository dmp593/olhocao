from django.test import TestCase
from django.urls import reverse

from activities.models import CreditLedgerEntry, EntitlementStatus, LedgerReason, ReservationStatus
from activities.services.reservations import reserve_session
from activities.tests.factories import create_offering, create_session
from hotel.tests.factories import create_account, create_pet


class CustomerCancellationConfirmationTests(TestCase):
    def setUp(self):
        self.customer = create_account()
        self.dog = create_pet(self.customer)
        self.offering = create_offering()
        self.entitlement = self.offering.entitlements.create(
            customer=self.customer,
            pet=self.dog,
            status=EntitlementStatus.ACTIVE,
            item_name_snapshot=self.offering.catalog_item.name,
            unit_price_eur_snapshot=self.offering.price_eur,
            merchant_reference="cancel-confirmation-pack",
        )
        CreditLedgerEntry.objects.create(
            entitlement=self.entitlement,
            delta=5,
            reason=LedgerReason.PURCHASE,
            idempotency_key="cancel-confirmation-credit",
        )
        self.client.force_login(self.customer.user)

    def test_before_deadline_shows_return_and_only_post_restores_balance(self):
        reservation = self.reserve(starts_in_days=3)
        url = reverse("activities:cancel_reservation", args=[reservation.pk])

        preview = self.client.get(url)

        self.assertContains(preview, "Cancelling now returns 1 day to your plan.")
        reservation.refresh_from_db()
        self.assertEqual(reservation.status, ReservationStatus.BOOKED)
        self.assertEqual(self.entitlement.credit_balance, 4)

        result = self.client.post(url, follow=True)
        self.assertRedirects(result, reverse("activities:portal"))
        self.assertContains(result, "5 daycare days left")
        self.assertEqual(self.entitlement.credit_balance, 5)

    def test_after_deadline_shows_the_booking_still_counts(self):
        reservation = self.reserve(starts_in_days=0.5)
        url = reverse("activities:cancel_reservation", args=[reservation.pk])
        self.assertContains(self.client.get(url), "The cancellation deadline has passed.")

        self.assertRedirects(self.client.post(url), reverse("activities:portal"))
        self.assertEqual(self.entitlement.credit_balance, 4)

    def test_another_customer_cannot_preview_the_cancellation(self):
        reservation = self.reserve(starts_in_days=3)
        self.client.force_login(create_account(username="unrelated-account").user)

        response = self.client.get(reverse("activities:cancel_reservation", args=[reservation.pk]))

        self.assertEqual(response.status_code, 404)

    def reserve(self, *, starts_in_days):
        return reserve_session(
            entitlement=self.entitlement,
            session=create_session(
                catalog_type=self.offering.catalog_type,
                starts_in_days=starts_in_days,
            ),
            actor=self.customer.user,
        )
