from datetime import date, timedelta
from decimal import Decimal

from django.test import TestCase, override_settings
from django.utils import timezone
from django.utils.translation import override

from activities.models import OfferingMode, ServiceOffering
from catalog.models import AddOnAvailability, CatalogLevel
from hotel.models import (
    Booking,
    BookingRefundStatus,
    BookingStatus,
    CatalogBookingKind,
    PaymentAttempt,
    PaymentStatus,
)
from hotel.services.bookings import (
    BookingValidationError,
    available_extras,
    available_stays,
    build_booking_review,
    cancel_booking,
    create_booking,
    ensure_stay_capacity_available,
    quote_booking_cancellation,
    reschedule_booking,
)
from hotel.services.checkout_review import booking_payment_revision
from hotel.services.payments import PaymentGatewayError
from hotel.tests.factories import (
    add_booking_extra,
    create_account,
    create_catalog_item,
    create_catalog_offer,
    create_pet,
    refund_capture_response,
)
from hotel.tests.factories import (
    create_booking as create_booking_record,
)


class BookingCreationTests(TestCase):
    def setUp(self):
        self.account = create_account()
        self.pet = create_pet(self.account)
        self.stay = create_catalog_item(price="20.00")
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
        self.booking_data = {
            "offer_id": str(self.stay_offer.pk),
            "pet_ids": [str(self.pet.pk)],
            "start_date": (date.today() + timedelta(days=14)).isoformat(),
            "end_date": (date.today() + timedelta(days=17)).isoformat(),
            "pets_services": {
                str(self.pet.pk): {
                    str(self.extra_offer.pk): {
                        "quantity": 2,
                        "schedule_preference": "unscheduled",
                    }
                }
            },
        }

    def test_review_calculates_stay_and_per_pet_extras(self):
        second_pet = create_pet(self.account, name="Luna")
        self.booking_data["pet_ids"].append(str(second_pet.pk))
        self.booking_data["pets_services"][str(second_pet.pk)] = {
            str(self.extra_offer.pk): {
                "quantity": 1,
                "schedule_preference": "unscheduled",
            }
        }

        review = build_booking_review(self.account, self.booking_data)

        self.assertEqual(review.duration, 3)
        self.assertEqual(review.pricing["stay"]["total_price"], Decimal("120.00"))
        self.assertEqual(review.pricing["grand_total"], Decimal("135.00"))

    def test_create_booking_persists_immutable_commercial_snapshots(self):
        booking = create_booking(self.account, self.booking_data, notes="Quiet room")

        stay = booking.stays.get()
        service = stay.services.get()
        self.assertEqual(booking.total_price_eur, Decimal("70.00"))
        self.assertEqual(stay.item_name_snapshot, "Hotel")
        self.assertEqual(stay.unit_price_eur_snapshot, Decimal("20.00"))
        self.assertEqual(service.item_name_snapshot, "Walk")
        self.assertEqual(service.unit_price_eur_snapshot, Decimal("5.00"))
        self.assertEqual(booking.notes, "Quiet room")

        self.stay.unit_price_eur = Decimal("99.00")
        self.stay.name = "Renamed"
        self.stay.save(update_fields=("unit_price_eur", "name"))
        self.assertEqual(booking.total_price_eur, Decimal("70.00"))
        self.assertEqual(stay.stay_name, "Hotel")

    def test_paid_dog_cannot_overlap_even_if_a_different_offer_has_space(self):
        create_booking_record(
            self.account,
            status=BookingStatus.PAID,
            pet=self.pet,
            stay_item=self.stay,
        )
        other_offer = create_catalog_offer(create_catalog_item(remote_id="another-stay"))
        request = {**self.booking_data, "offer_id": other_offer.pk, "pets_services": {}}
        with self.assertRaises(BookingValidationError):
            build_booking_review(self.account, request)
        with self.assertRaises(BookingValidationError):
            create_booking(self.account, request)
        self.assertEqual(self.account.bookings.count(), 1)

        consecutive = {
            **request,
            "start_date": self.booking_data["end_date"],
            "end_date": date.fromisoformat(self.booking_data["end_date"]) + timedelta(days=1),
        }
        create_booking(self.account, consecutive)
        other_dog = create_pet(self.account, name="Luna")
        create_booking(self.account, {**request, "pet_ids": [str(other_dog.pk)]})
        self.assertEqual(self.account.bookings.count(), 3)

    def test_dog_overlap_uses_existing_holds_and_ignores_expired_or_cancelled_bookings(self):
        existing, _ = create_booking_record(self.account, pet=self.pet, stay_item=self.stay)
        with self.assertRaises(BookingValidationError):
            build_booking_review(self.account, self.booking_data)
        Booking.objects.filter(pk=existing.pk).update(created_at=timezone.now() - timedelta(days=7))
        payment = PaymentAttempt.objects.create(
            booking=existing,
            merchant_reference="dog-overlap-pending-link",
            amount_eur=existing.total_price_eur,
            expires_at=timezone.now() + timedelta(hours=1),
        )
        with self.assertRaises(BookingValidationError):
            build_booking_review(self.account, self.booking_data)
        payment.expires_at = timezone.now() - timedelta(minutes=1)
        payment.save(update_fields=("expires_at",))
        build_booking_review(self.account, self.booking_data)

        existing.status = BookingStatus.CANCELLED
        existing.save(update_fields=("status",))
        create_booking(self.account, self.booking_data)

    def test_reschedule_rechecks_cancellation_and_dog_availability_under_the_lock(self):
        moving = create_booking(self.account, self.booking_data)
        _, later_stay = create_booking_record(
            self.account,
            status=BookingStatus.PAID,
            pet=self.pet,
            stay_item=self.stay,
            start_in_days=30,
            duration=3,
        )
        with self.assertRaises(BookingValidationError):
            reschedule_booking(
                moving,
                start_date=later_stay.start_date,
                end_date=later_stay.end_date,
                actor=self.account.user,
            )
        Booking.objects.filter(pk=moving.pk).update(status=BookingStatus.CANCELLED)
        with self.assertRaises(BookingValidationError):
            reschedule_booking(
                moving,
                start_date=later_stay.start_date + timedelta(days=3),
                end_date=later_stay.end_date + timedelta(days=3),
                actor=self.account.user,
            )
        self.assertEqual(moving.stays.get().start_date.isoformat(), self.booking_data["start_date"])

    def test_new_booking_retries_and_refunds_keep_the_original_percentage(self):
        with override_settings(HOTEL_REFUND_PERCENTAGE=0.85):
            booking = create_booking(self.account, self.booking_data)
            retry_revision = booking_payment_revision(booking, booking.total_price_eur)
        booking.status = BookingStatus.PAID
        booking.save(update_fields=("status",))
        PaymentAttempt.objects.create(
            booking=booking,
            merchant_reference="confirmed-at-old-refund-rate",
            status=PaymentStatus.PAID,
            amount_eur=booking.total_price_eur,
            provider_capture_id="booking-capture-with-frozen-policy",
        )

        with override_settings(HOTEL_REFUND_PERCENTAGE=0.40):
            booking.refresh_from_db()
            quote = quote_booking_cancellation(booking)
            self.assertEqual(booking.refund_percentage, Decimal("0.85"))
            self.assertEqual(
                booking_payment_revision(booking, booking.total_price_eur),
                retry_revision,
            )
            self.assertEqual(quote.policy_percentage, Decimal("85"))
            self.assertEqual(quote.amount, Decimal("59.50"))

    def test_rejects_pet_owned_by_another_account(self):
        foreign_pet = create_pet(create_account(username="other"))
        self.booking_data["pet_ids"] = [str(foreign_pet.pk)]
        self.booking_data["pets_services"] = {}

        with self.assertRaises(BookingValidationError):
            build_booking_review(self.account, self.booking_data)

    def test_rejects_service_quantity_longer_than_stay(self):
        self.booking_data["pets_services"][str(self.pet.pk)][str(self.extra_offer.pk)][
            "quantity"
        ] = 4

        with self.assertRaises(BookingValidationError):
            build_booking_review(self.account, self.booking_data)

    def test_rejects_inactive_or_deleted_catalog_items(self):
        self.stay.is_active = False
        self.stay.save(update_fields=("is_active",))

        with self.assertRaises(BookingValidationError):
            build_booking_review(self.account, self.booking_data)

    def test_stay_at_an_inactive_level_cannot_be_booked(self):
        self.stay_offer.level = CatalogLevel.objects.create(
            catalog_type=self.stay_offer.catalog_type, name="Closed", is_active=False
        )
        self.stay_offer.save(update_fields=("level",))

        self.assertNotIn(self.stay_offer, available_stays())
        with self.assertRaisesMessage(BookingValidationError, "catalog offer is unavailable"):
            create_booking(self.account, self.booking_data)

    def test_extra_at_an_inactive_level_cannot_be_added_to_a_booking(self):
        self.extra_offer.level = CatalogLevel.objects.create(
            catalog_type=self.extra_offer.catalog_type, name="Closed", is_active=False
        )
        self.extra_offer.save(update_fields=("level",))

        self.assertNotIn(self.extra_offer, available_extras(self.stay_offer))
        with self.assertRaisesMessage(BookingValidationError, "selected services are unavailable"):
            create_booking(self.account, self.booking_data)

    def test_rejects_past_or_zero_length_dates(self):
        self.booking_data["start_date"] = (date.today() - timedelta(days=1)).isoformat()
        with self.assertRaises(BookingValidationError):
            build_booking_review(self.account, self.booking_data)

        self.booking_data["start_date"] = self.booking_data["end_date"]
        with self.assertRaises(BookingValidationError):
            build_booking_review(self.account, self.booking_data)


class BookingStateTests(TestCase):
    def test_empty_booking_is_never_modifiable_or_upcoming(self):
        account = create_account()
        booking = Booking.objects.create(customer=account, status=BookingStatus.PAID)

        self.assertFalse(booking.can_modify)
        self.assertFalse(booking.can_cancel)
        self.assertFalse(booking.is_upcoming)

    def test_seven_day_policy_boundary_is_allowed(self):
        account = create_account()
        booking, _ = create_booking_record(account, start_in_days=7)

        self.assertTrue(booking.can_modify)
        self.assertTrue(booking.can_cancel)

    def test_six_day_policy_boundary_is_rejected(self):
        account = create_account()
        booking, _ = create_booking_record(account, start_in_days=6)

        self.assertFalse(booking.can_modify)
        self.assertFalse(booking.can_cancel)


class BookingCapacityTests(TestCase):
    def test_capacity_limit_applies_even_when_the_accommodation_is_empty(self):
        offer = create_catalog_offer(create_catalog_item(), capacity=2)
        start = date.today() + timedelta(days=14)

        with override("en"), self.assertRaisesMessage(BookingValidationError, "full"):
            ensure_stay_capacity_available(
                offer,
                start_date=start,
                end_date=start + timedelta(days=2),
                requested_dogs=3,
            )

    def test_payment_attempt_history_does_not_count_an_existing_dog_twice(self):
        stay_item = create_catalog_item()
        offer = create_catalog_offer(stay_item, capacity=2)
        booking, stay = create_booking_record(
            create_account(),
            status=BookingStatus.PAID,
            stay_item=stay_item,
        )
        for status in (PaymentStatus.FAILED, PaymentStatus.PAID):
            PaymentAttempt.objects.create(
                booking=booking,
                merchant_reference=f"capacity-{status}",
                amount_eur=booking.total_price_eur,
                status=status,
            )

        ensure_stay_capacity_available(
            offer,
            start_date=stay.start_date,
            end_date=stay.end_date,
            requested_dogs=1,
        )
        with override("en"), self.assertRaisesMessage(BookingValidationError, "full"):
            ensure_stay_capacity_available(
                offer,
                start_date=stay.start_date,
                end_date=stay.end_date,
                requested_dogs=2,
            )

    def test_equal_date_ranges_count_every_dog_against_capacity(self):
        account = create_account(username="capacity-customer")
        stay_item = create_catalog_item(remote_id="capacity-stay")
        stay_offer = create_catalog_offer(stay_item, capacity=2)
        start_date = date.today() + timedelta(days=14)
        end_date = start_date + timedelta(days=3)

        create_booking_record(
            account,
            stay_item=stay_item,
            pet=create_pet(account, name="Rex"),
            duration=3,
        )
        create_booking_record(
            account,
            stay_item=stay_item,
            pet=create_pet(account, name="Luna"),
            duration=3,
        )

        with (
            override("en"),
            self.assertRaisesMessage(BookingValidationError, "accommodation is full"),
        ):
            ensure_stay_capacity_available(
                stay_offer,
                start_date=start_date,
                end_date=end_date,
                requested_dogs=1,
            )


class FakeCancellationClient:
    def __init__(self, *, fail_refund=False):
        self.fail_refund = fail_refund
        self.cancelled_links = []
        self.refunds = []

    def cancel_payment_link(self, link_id):
        self.cancelled_links.append(link_id)

    def get_payment_link(self, link_id):
        status = "CANCELLED" if link_id in self.cancelled_links else "ACTIVE"
        return {"id": link_id, "status": status}

    def list_payments_by_key(self, reference):
        return []

    def create_refund(self, capture_id, *, amount, reference):
        if self.fail_refund:
            raise PaymentGatewayError("temporary refund failure")
        self.refunds.append((capture_id, amount, reference))
        return {"id": "refund-1"}

    def get_capture(self, capture_id):
        return refund_capture_response(PaymentAttempt.objects.get(provider_capture_id=capture_id))


class BookingCancellationTests(TestCase):
    def test_pending_booking_disables_payment_link(self):
        account = create_account()
        booking, _ = create_booking_record(account)
        payment = PaymentAttempt.objects.create(
            booking=booking,
            merchant_reference="booking-pending",
            provider_link_id="link-1",
            payment_url="https://pay.example/link-1",
            amount_eur=booking.total_price_eur,
        )
        client = FakeCancellationClient()

        result = cancel_booking(booking, payment_client=client)

        booking.refresh_from_db()
        payment.refresh_from_db()
        self.assertEqual(booking.status, BookingStatus.CANCELLED)
        self.assertEqual(payment.status, PaymentStatus.CANCELLED)
        self.assertEqual(client.cancelled_links, ["link-1"])
        self.assertFalse(result.refund_requested)

    @override_settings(HOTEL_REFUND_PERCENTAGE=0.85)
    def test_paid_booking_requests_configured_partial_refund(self):
        account = create_account()
        booking, stay = create_booking_record(
            account,
            status=BookingStatus.PAID,
            duration=3,
        )
        add_booking_extra(stay, price="5.00", quantity=2)
        payment = PaymentAttempt.objects.create(
            booking=booking,
            merchant_reference="booking-paid",
            provider_payment_id="single-1",
            provider_capture_id="capture-1",
            amount_eur=Decimal("70.00"),
            status=PaymentStatus.PAID,
        )
        client = FakeCancellationClient()

        result = cancel_booking(booking, payment_client=client)

        booking.refresh_from_db()
        payment.refresh_from_db()
        self.assertEqual(booking.status, BookingStatus.CANCELLED)
        self.assertEqual(payment.status, PaymentStatus.PAID)
        refund = payment.booking_refunds.get()
        self.assertEqual(refund.status, BookingRefundStatus.PENDING)
        self.assertEqual(refund.amount_eur, Decimal("59.50"))
        self.assertEqual(client.refunds[0][0], "capture-1")
        self.assertTrue(result.refund_requested)

    @override_settings(HOTEL_REFUND_PERCENTAGE=0.85)
    def test_refund_failure_does_not_restore_cancelled_booking(self):
        account = create_account()
        booking, _ = create_booking_record(account, status=BookingStatus.PAID)
        payment = PaymentAttempt.objects.create(
            booking=booking,
            merchant_reference="booking-failed-refund",
            provider_capture_id="capture-1",
            amount_eur=booking.total_price_eur,
            status=PaymentStatus.PAID,
        )

        result = cancel_booking(
            booking,
            payment_client=FakeCancellationClient(fail_refund=True),
        )

        booking.refresh_from_db()
        payment.refresh_from_db()
        self.assertEqual(booking.status, BookingStatus.CANCELLED)
        self.assertEqual(payment.status, PaymentStatus.PAID)
        self.assertEqual(
            payment.booking_refunds.get().status,
            BookingRefundStatus.FAILED,
        )
        self.assertIn("temporary", result.refund_error)

    @override_settings(HOTEL_REFUND_PERCENTAGE=0)
    def test_zero_refund_policy_cancels_without_requesting_a_refund(self):
        account = create_account()
        booking, _ = create_booking_record(account, status=BookingStatus.PAID)
        payment = PaymentAttempt.objects.create(
            booking=booking,
            merchant_reference="zero-refund",
            provider_capture_id="capture-zero",
            amount_eur=Decimal("70.00"),
            status=PaymentStatus.PAID,
        )
        client = FakeCancellationClient()
        result = cancel_booking(booking, payment_client=client)
        self.assertEqual(booking.status, BookingStatus.CANCELLED)
        self.assertFalse(result.refund_requested)
        self.assertFalse(payment.booking_refunds.exists())
        self.assertEqual(client.refunds, [])

    @override_settings(HOTEL_REFUND_PERCENTAGE=0.85)
    def test_prior_partial_refund_leaves_remaining_entitlement_for_financial_review(self):
        account = create_account()
        booking, _ = create_booking_record(account, status=BookingStatus.PAID)
        payment = PaymentAttempt.objects.create(
            booking=booking,
            merchant_reference="partial-refund",
            provider_capture_id="capture-paid",
            amount_eur=Decimal("70.00"),
            status=PaymentStatus.PAID,
        )
        payment.booking_refunds.create(
            amount_eur=Decimal("20.00"),
            refund_reference="historic-partial",
            reason="Previous partial refund",
            status=BookingRefundStatus.REFUNDED,
        )
        client = FakeCancellationClient()
        with override("en"):
            result = cancel_booking(booking, payment_client=client)
        self.assertEqual(booking.status, BookingStatus.CANCELLED)
        self.assertFalse(result.refund_requested)
        self.assertIn("financial review", result.refund_error)
        self.assertEqual(payment.booking_refunds.count(), 1)
        self.assertEqual(client.refunds, [])

    def test_cannot_cancel_inside_policy_window(self):
        account = create_account()
        booking, _ = create_booking_record(account, start_in_days=2)

        with self.assertRaises(BookingValidationError):
            cancel_booking(booking, payment_client=FakeCancellationClient())

    def test_staff_override_can_cancel_inside_customer_policy_window(self):
        account = create_account()
        booking, _ = create_booking_record(account, start_in_days=2)

        cancel_booking(
            booking,
            payment_client=FakeCancellationClient(),
            enforce_customer_policy=False,
        )

        booking.refresh_from_db()
        self.assertEqual(booking.status, BookingStatus.CANCELLED)
