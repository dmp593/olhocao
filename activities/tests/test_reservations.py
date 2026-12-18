from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from unittest.mock import patch

from django.core import mail
from django.db import connections
from django.test import TestCase, TransactionTestCase, override_settings, skipUnlessDBFeature
from django.urls import reverse
from django.utils import timezone, translation

from activities.models import (
    ActivityReservation,
    ActivitySessionEvent,
    CreditLedgerEntry,
    EntitlementStatus,
    LedgerReason,
    OfferingMode,
    ReservationStatus,
)
from activities.services.reservations import (
    ActivityReservationError,
    cancel_activity_session,
    cancel_reservation,
    expire_finished_entitlements,
    reserve_session,
    set_reservation_attendance,
)
from activities.services.subscriptions import set_entitlement_access_block
from activities.tests.factories import create_catalog_type, create_offering, create_session
from hotel.tests.factories import create_account, create_pet


class ReservationRulesTests(TestCase):
    def setUp(self):
        self.enterContext(translation.override("en"))
        self.customer = create_account()
        self.pet = create_pet(self.customer)

    def create_active_entitlement(self, offering, *, credits=0):
        entitlement = offering.entitlements.create(
            customer=self.customer,
            pet=self.pet,
            status=EntitlementStatus.ACTIVE,
            item_name_snapshot=offering.catalog_item.name,
            unit_price_eur_snapshot=offering.price_eur,
            merchant_reference=f"activity-test-{offering.pk}",
            current_period_end=timezone.now() + timedelta(days=60),
        )
        if credits:
            CreditLedgerEntry.objects.create(
                entitlement=entitlement,
                delta=credits,
                reason=LedgerReason.PURCHASE,
                idempotency_key=f"initial-{entitlement.pk}",
            )
        return entitlement

    def test_pack_reservation_consumes_one_credit(self):
        entitlement = self.create_active_entitlement(create_offering(), credits=2)
        session = create_session()

        reserve_session(entitlement=entitlement, session=session, actor=self.customer.user)

        self.assertEqual(entitlement.credit_balance, 1)

    def test_attended_reservation_cannot_be_booked_twice(self):
        entitlement = self.create_active_entitlement(create_offering(), credits=2)
        session = create_session()
        reservation = reserve_session(
            entitlement=entitlement,
            session=session,
            actor=self.customer.user,
        )
        reservation.status = ReservationStatus.ATTENDED
        reservation.save(update_fields=("status",))

        duplicate = reserve_session(
            entitlement=entitlement,
            session=session,
            actor=self.customer.user,
        )

        self.assertEqual(duplicate, reservation)
        self.assertEqual(ActivityReservation.objects.count(), 1)
        self.assertEqual(entitlement.credit_balance, 1)

    def test_repeated_checkout_post_reuses_the_last_place_and_credit(self):
        self.client.force_login(self.customer.user)
        for mode in (OfferingMode.ONE_OFF, OfferingMode.PACK):
            with self.subTest(mode=mode):
                offering = create_offering(mode=mode, remote_id=f"last-place-{mode}")
                entitlement = self.create_active_entitlement(offering, credits=1)
                session = create_session(
                    capacity=1, starts_in_days=3 if mode == OfferingMode.ONE_OFF else 4
                )
                url = reverse("activities:reserve", args=(session.pk,))
                data = {"entitlement": entitlement.pk, "notes": "Original reservation notes"}

                for _ in range(2):
                    response = self.client.post(url, data)
                    self.assertRedirects(response, reverse("activities:portal"))

                reservation = entitlement.reservations.get()
                self.assertEqual(reservation.notes, data["notes"])
                self.assertEqual(reservation.events.count(), 1)
                self.assertEqual(entitlement.credit_balance, 0)
                self.assertEqual(
                    entitlement.credit_entries.filter(reason=LedgerReason.RESERVATION).count(), 1
                )

    def test_same_dog_cannot_book_the_same_session_with_another_contract(self):
        original = self.create_active_entitlement(create_offering(), credits=1)
        other = self.create_active_entitlement(
            create_offering(remote_id="another-contract"), credits=1
        )
        session = create_session(capacity=1)
        reservation = reserve_session(
            entitlement=original, session=session, actor=self.customer.user
        )
        self.client.force_login(self.customer.user)

        response = self.client.post(
            reverse("activities:reserve", args=(session.pk,)),
            {"entitlement": other.pk, "notes": "Do not replace the first booking"},
            HTTP_ACCEPT_LANGUAGE="pt",
        )

        self.assertContains(response, "Este cão já tem uma reserva para esta sessão.")
        self.assertEqual(reservation.events.count(), 1)
        self.assertEqual(other.credit_balance, 1)
        self.assertFalse(other.reservations.exists())

    def test_overlap_with_same_activity_blocks_both_contracts_and_preserves_credit(self):
        original = self.create_active_entitlement(create_offering(), credits=2)
        other = self.create_active_entitlement(
            create_offering(remote_id="overlap-contract"), credits=1
        )
        first = create_session()
        overlap = create_session(catalog_type=first.catalog_type)
        reserve_session(entitlement=original, session=first, actor=self.customer.user)

        for entitlement in (original, other):
            with (
                self.subTest(entitlement=entitlement.pk),
                self.assertRaisesMessage(
                    ActivityReservationError, "overlapping reservation for this activity"
                ),
            ):
                reserve_session(entitlement=entitlement, session=overlap, actor=self.customer.user)
            self.assertEqual(entitlement.credit_balance, 1)

    def test_cancelled_and_contiguous_reservations_and_other_activities_are_allowed(self):
        original = self.create_active_entitlement(create_offering(), credits=5)
        first = create_session()
        reserved = reserve_session(entitlement=original, session=first, actor=self.customer.user)
        contiguous = create_session(catalog_type=first.catalog_type)
        contiguous.starts_at = first.ends_at
        contiguous.ends_at = first.ends_at + timedelta(hours=4)
        contiguous.save(update_fields=("starts_at", "ends_at"))
        reserve_session(entitlement=original, session=contiguous, actor=self.customer.user)

        complementary_type = create_catalog_type(slug="complementary-activity")
        complementary = self.create_active_entitlement(
            create_offering(catalog_type=complementary_type, remote_id="complementary-pack"),
            credits=1,
        )
        same_time = create_session(catalog_type=complementary_type)
        reserve_session(entitlement=complementary, session=same_time, actor=self.customer.user)

        cancel_reservation(reserved, actor=self.customer.user)
        replacement = create_session(catalog_type=first.catalog_type)
        replacement.starts_at, replacement.ends_at = first.starts_at, first.ends_at
        replacement.save(update_fields=("starts_at", "ends_at"))
        reserve_session(entitlement=original, session=replacement, actor=self.customer.user)
        self.assertEqual(original.credit_balance, 3)
        self.assertEqual(complementary.credit_balance, 0)

    def test_other_customer_cannot_replay_or_cancel_a_reservation(self):
        entitlement = self.create_active_entitlement(create_offering(), credits=1)
        session = create_session(capacity=1)
        reservation = reserve_session(
            entitlement=entitlement, session=session, actor=self.customer.user
        )
        visitor = create_account(username="other-customer")
        self.client.force_login(visitor.user)

        response = self.client.post(
            reverse("activities:reserve", args=(session.pk,)),
            {"entitlement": entitlement.pk},
            HTTP_ACCEPT_LANGUAGE="en",
        )

        self.assertContains(response, "Select a valid choice")
        self.assertNotContains(response, "This dog already has a reservation")
        with self.assertRaisesMessage(
            ActivityReservationError, "This session is no longer available"
        ):
            reserve_session(entitlement=entitlement, session=session, actor=visitor.user)
        cancellation = self.client.post(
            reverse("activities:cancel_reservation", args=(reservation.pk,))
        )
        self.assertEqual(cancellation.status_code, 404)
        reservation.refresh_from_db()
        self.assertEqual(reservation.status, ReservationStatus.BOOKED)

    def test_booking_with_transferred_dog_does_not_disclose_a_previous_owners_reservation(self):
        offering = create_offering()
        original = self.create_active_entitlement(offering, credits=1)
        session = create_session()
        reserve_session(entitlement=original, session=session, actor=self.customer.user)

        new_owner = create_account(username="new-owner")
        self.pet.owner = new_owner
        self.pet.save(update_fields=("owner",))
        entitlement = offering.entitlements.create(
            customer=new_owner,
            pet=self.pet,
            status=EntitlementStatus.ACTIVE,
            item_name_snapshot=offering.catalog_item.name,
            unit_price_eur_snapshot=offering.price_eur,
            merchant_reference="transferred-dog",
        )
        CreditLedgerEntry.objects.create(
            entitlement=entitlement,
            delta=1,
            reason=LedgerReason.PURCHASE,
            idempotency_key="transferred-dog-credit",
        )

        overlap = create_session(catalog_type=session.catalog_type)
        for requested_session in (session, overlap):
            with self.assertRaisesMessage(
                ActivityReservationError, "This session is no longer available."
            ):
                reserve_session(
                    entitlement=entitlement, session=requested_session, actor=new_owner.user
                )
        self.assertEqual(entitlement.credit_balance, 1)
        self.assertFalse(entitlement.reservations.exists())

    def test_early_cancellation_returns_pack_credit(self):
        entitlement = self.create_active_entitlement(create_offering(), credits=1)
        reservation = reserve_session(
            entitlement=entitlement,
            session=create_session(starts_in_days=3),
            actor=self.customer.user,
        )

        _, credit_returned = cancel_reservation(reservation, actor=self.customer.user)

        self.assertTrue(credit_returned)
        self.assertEqual(entitlement.credit_balance, 1)

    def test_early_one_off_cancellation_returns_credit_once_and_allows_booking_again(self):
        offering = create_offering(mode=OfferingMode.ONE_OFF)
        entitlement = self.create_active_entitlement(offering, credits=1)
        session = create_session(starts_in_days=3, capacity=1)
        reservation = reserve_session(
            entitlement=entitlement, session=session, actor=self.customer.user
        )
        url = reverse("activities:cancel_reservation", args=(reservation.pk,))
        self.client.force_login(self.customer.user)

        cancelled = self.client.post(url, follow=True, HTTP_ACCEPT_LANGUAGE="en")
        repeated = self.client.post(url, follow=True, HTTP_ACCEPT_LANGUAGE="pt")

        self.assertContains(cancelled, "Reservation cancelled and the use was returned.")
        self.assertContains(repeated, "Esta reserva já foi cancelada.")
        self.assertNotContains(repeated, "prazo de cancelamento")
        self.assertEqual(entitlement.credit_balance, 1)
        new_reservation = reserve_session(
            entitlement=entitlement, session=session, actor=self.customer.user
        )
        reservation.refresh_from_db()
        self.assertNotEqual(reservation.pk, new_reservation.pk)
        self.assertEqual(reservation.status, ReservationStatus.CANCELLED)
        self.assertEqual(reservation.events.count(), 2)

    def test_early_subscription_cancellation_reports_success_without_credit(self):
        offering = create_offering(mode=OfferingMode.SUBSCRIPTION)
        entitlement = self.create_active_entitlement(offering)
        reservation = reserve_session(
            entitlement=entitlement, session=create_session(), actor=self.customer.user
        )
        self.client.force_login(self.customer.user)

        response = self.client.post(
            reverse("activities:cancel_reservation", args=(reservation.pk,)),
            follow=True,
            HTTP_ACCEPT_LANGUAGE="pt",
        )

        self.assertContains(response, "Reserva cancelada.")
        self.assertNotContains(response, "prazo de cancelamento")
        self.assertFalse(entitlement.credit_entries.exists())
        reservation.refresh_from_db()
        self.assertEqual(reservation.status, ReservationStatus.CANCELLED)

    def test_late_cancellation_reports_deadline_only_when_it_changes_the_reservation(self):
        entitlement = self.create_active_entitlement(create_offering(), credits=1)
        session = create_session()
        session.starts_at = timezone.now() + timedelta(hours=2)
        session.ends_at = session.starts_at + timedelta(hours=1)
        session.save(update_fields=("starts_at", "ends_at"))
        reservation = reserve_session(
            entitlement=entitlement, session=session, actor=self.customer.user
        )
        url = reverse("activities:cancel_reservation", args=(reservation.pk,))
        self.client.force_login(self.customer.user)

        late = self.client.post(url, follow=True, HTTP_ACCEPT_LANGUAGE="pt")
        repeated = self.client.post(url, follow=True, HTTP_ACCEPT_LANGUAGE="en")

        self.assertContains(late, "O prazo de cancelamento já tinha terminado.")
        self.assertContains(repeated, "This booking has already been cancelled.")
        self.assertNotContains(repeated, "deadline")
        reservation.refresh_from_db()
        self.assertEqual(reservation.status, ReservationStatus.LATE_CANCELLED)
        self.assertEqual(reservation.events.count(), 2)
        self.assertEqual(entitlement.credit_balance, 0)

    def test_early_cancellation_does_not_restore_credit_after_access_revocation(self):
        entitlement = self.create_active_entitlement(create_offering(), credits=1)
        reservation = reserve_session(
            entitlement=entitlement, session=create_session(), actor=self.customer.user
        )
        entitlement.access_blocked_at = timezone.now()
        entitlement.save(update_fields=("access_blocked_at",))

        cancelled, credit_returned = cancel_reservation(reservation, actor=self.customer.user)
        repeated, changed = cancel_reservation(reservation, actor=self.customer.user)

        self.assertIs(credit_returned, False)
        self.assertIsNone(changed)
        self.assertEqual(repeated.status, ReservationStatus.CANCELLED)
        self.assertEqual(cancelled.events.count(), 2)
        self.assertEqual(entitlement.credit_balance, 0)

    def test_on_time_cancellation_during_a_temporary_hold_restores_credit_once(self):
        entitlement = self.create_active_entitlement(create_offering(), credits=4)
        reservation = reserve_session(
            entitlement=entitlement, session=create_session(), actor=self.customer.user
        )
        staff = create_account(username="hold-manager", staff=True).user
        set_entitlement_access_block(
            entitlement, actor=staff, reason="Temporary hold", blocked=True
        )
        entitlement.refresh_from_db()
        self.assertEqual(entitlement.credit_balance, 3)

        cancelled, returned = cancel_reservation(reservation, actor=self.customer.user)
        _, replay = cancel_reservation(reservation, actor=self.customer.user)
        entitlement.refresh_from_db()
        self.assertEqual(cancelled.status, ReservationStatus.CANCELLED)
        self.assertTrue(returned)
        self.assertIsNone(replay)
        self.assertEqual(entitlement.credit_balance, 4)
        self.assertFalse(entitlement.has_access)

        reopened = set_entitlement_access_block(
            entitlement, actor=staff, reason="Hold lifted", blocked=False
        )
        self.assertTrue(reopened.has_access)
        self.assertEqual(reopened.credit_balance, 4)

    def test_temporary_hold_blocks_attendance_after_it_started_but_preserves_prior_sessions(self):
        entitlement = self.create_active_entitlement(create_offering(), credits=2)
        staff = create_account(username="attendance-manager", staff=True).user
        earlier = create_session(starts_in_days=-2)
        held = create_session()
        former_reservation = entitlement.reservations.create(session=earlier, pet=self.pet)
        held_reservation = entitlement.reservations.create(session=held, pet=self.pet)
        set_entitlement_access_block(
            entitlement, actor=staff, reason="Private reason", blocked=True
        )
        held.starts_at = timezone.now() + timedelta(minutes=5)
        held.ends_at = held.starts_at + timedelta(hours=4)
        held.save(update_fields=("starts_at", "ends_at"))

        self.client.force_login(self.customer.user)
        portal = self.client.get(reverse("activities:portal"))
        self.assertContains(portal, "This reservation is on hold.")
        self.assertNotContains(portal, "Private reason")

        with patch("activities.services.reservations.timezone.now", return_value=held.ends_at):
            with self.assertRaisesMessage(ActivityReservationError, "on hold"):
                set_reservation_attendance(
                    held_reservation, status=ReservationStatus.ATTENDED, actor=staff
                )
            corrected = set_reservation_attendance(
                former_reservation, status=ReservationStatus.ATTENDED, actor=staff
            )
        self.assertEqual(corrected.status, ReservationStatus.ATTENDED)
        held_reservation.refresh_from_db()
        self.assertEqual(held_reservation.status, ReservationStatus.BOOKED)

    @override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
    def test_cancelling_a_session_releases_reservations_credits_and_notifies_customers(self):
        entitlement = self.create_active_entitlement(create_offering(), credits=1)
        session = create_session(starts_in_days=3)
        reservation = reserve_session(
            entitlement=entitlement,
            session=session,
            actor=self.customer.user,
        )

        with self.captureOnCommitCallbacks(execute=True):
            cancelled_session, cancelled_count = cancel_activity_session(
                session,
                actor=self.customer.user,
                reason="Encerramento excecional do centro",
            )

        reservation.refresh_from_db()
        self.assertTrue(cancelled_session.is_cancelled)
        self.assertEqual(cancelled_count, 1)
        self.assertEqual(reservation.status, ReservationStatus.CANCELLED)
        self.assertTrue(reservation.cancellation_policy_overridden)
        self.assertEqual(entitlement.credit_balance, 1)
        event = ActivitySessionEvent.objects.get(session=session, action="cancelled")
        self.assertEqual(event.details["reservations_cancelled"], 1)
        self.assertEqual(event.details["pack_credits_returned"], 1)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn(session.title, mail.outbox[0].subject)
        self.assertEqual(mail.outbox[0].to, [self.customer.user.email])

    def test_cancelling_a_session_is_idempotent(self):
        session = create_session(starts_in_days=3)

        cancel_activity_session(
            session,
            actor=self.customer.user,
            reason="Primeiro cancelamento",
        )
        _, cancelled_count = cancel_activity_session(
            session,
            actor=self.customer.user,
            reason="Pedido repetido",
        )

        self.assertEqual(cancelled_count, 0)
        self.assertEqual(
            ActivitySessionEvent.objects.filter(session=session, action="cancelled").count(),
            1,
        )

    def test_started_session_cannot_be_cancelled(self):
        session = create_session(starts_in_days=-1)

        with self.assertRaisesMessage(ActivityReservationError, "has started"):
            cancel_activity_session(
                session,
                actor=self.customer.user,
                reason="Tentativa tardia",
            )

    def test_service_level_cannot_book_session_for_another_level(self):
        entitlement = self.create_active_entitlement(create_offering(), credits=1)
        session = create_session(eligible_level_names=("Priority",))

        with self.assertRaises(ActivityReservationError):
            reserve_session(entitlement=entitlement, session=session, actor=self.customer.user)

    def test_session_access_is_independent_from_commercial_names(self):
        offering = create_offering(level_name="Priority")
        offering.catalog_item.name = "GOLD FreePass"
        offering.catalog_item.save(update_fields=("name",))
        offering.catalog_level.name = "Anything the manager chooses"
        offering.catalog_level.save(update_fields=("name",))
        entitlement = self.create_active_entitlement(offering, credits=1)

        reservation = reserve_session(
            entitlement=entitlement,
            session=create_session(eligible_levels=(offering.catalog_level,)),
            actor=self.customer.user,
        )

        self.assertEqual(reservation.entitlement, entitlement)

    def test_session_capacity_is_enforced(self):
        offering = create_offering()
        first = self.create_active_entitlement(offering, credits=1)
        session = create_session(capacity=1)
        reserve_session(entitlement=first, session=session, actor=self.customer.user)
        second_customer = create_account(username="second")
        second_pet = create_pet(second_customer, name="Luna")
        second = offering.entitlements.create(
            customer=second_customer,
            pet=second_pet,
            status=EntitlementStatus.ACTIVE,
            item_name_snapshot=offering.catalog_item.name,
            unit_price_eur_snapshot=offering.price_eur,
            merchant_reference="activity-second",
            current_period_end=timezone.now() + timedelta(days=60),
        )
        CreditLedgerEntry.objects.create(
            entitlement=second,
            delta=1,
            reason=LedgerReason.PURCHASE,
            idempotency_key="initial-second",
        )

        with self.assertRaises(ActivityReservationError):
            reserve_session(entitlement=second, session=session, actor=second_customer.user)

    def test_subscription_weekly_limit_is_enforced(self):
        offering = create_offering(mode=OfferingMode.SUBSCRIPTION)
        offering.sessions_per_week = 1
        offering.save(update_fields=("sessions_per_week",))
        entitlement = self.create_active_entitlement(offering)
        first_session = create_session(starts_in_days=3)
        second_session = create_session(starts_in_days=3)
        second_session.starts_at = first_session.starts_at + timedelta(hours=1)
        second_session.ends_at = second_session.starts_at + timedelta(hours=2)
        second_session.save()
        first_reservation = reserve_session(
            entitlement=entitlement,
            session=first_session,
            actor=self.customer.user,
        )
        self.assertEqual(
            reserve_session(
                entitlement=entitlement, session=first_session, actor=self.customer.user
            ),
            first_reservation,
        )

        with self.assertRaises(ActivityReservationError):
            reserve_session(
                entitlement=entitlement,
                session=second_session,
                actor=self.customer.user,
            )
        self.assertEqual(ActivityReservation.objects.count(), 1)

    def test_session_after_paid_access_period_is_rejected(self):
        entitlement = self.create_active_entitlement(create_offering(), credits=1)
        session = create_session(starts_in_days=70)

        with self.assertRaisesMessage(ActivityReservationError, "outside the purchased"):
            reserve_session(
                entitlement=entitlement,
                session=session,
                actor=self.customer.user,
            )

        self.assertEqual(entitlement.credit_balance, 1)

    def test_session_before_paid_access_period_is_rejected(self):
        entitlement = self.create_active_entitlement(create_offering(), credits=1)
        entitlement.current_period_start = timezone.now() + timedelta(days=10)
        entitlement.save(update_fields=("current_period_start", "updated_at"))
        session = create_session(starts_in_days=3)

        with self.assertRaisesMessage(ActivityReservationError, "before the purchased"):
            reserve_session(
                entitlement=entitlement,
                session=session,
                actor=self.customer.user,
            )

        self.assertEqual(entitlement.credit_balance, 1)

    def test_ended_subscription_becomes_past_due_without_allowing_a_duplicate(self):
        offering = create_offering(mode=OfferingMode.SUBSCRIPTION)
        entitlement = self.create_active_entitlement(offering)
        entitlement.current_period_end = timezone.now() - timedelta(minutes=1)
        entitlement.save(update_fields=("current_period_end", "updated_at"))

        changed_count = expire_finished_entitlements()

        entitlement.refresh_from_db()
        self.assertEqual(changed_count, 1)
        self.assertEqual(entitlement.status, EntitlementStatus.PAST_DUE)
        self.assertFalse(entitlement.has_access)
        self.assertIn("No successful renewal", entitlement.last_payment_error)

    def test_ended_pack_expires(self):
        entitlement = self.create_active_entitlement(create_offering(), credits=1)
        entitlement.current_period_end = timezone.now() - timedelta(minutes=1)
        entitlement.save(update_fields=("current_period_end", "updated_at"))

        changed_count = expire_finished_entitlements()

        entitlement.refresh_from_db()
        self.assertEqual(changed_count, 1)
        self.assertEqual(entitlement.status, EntitlementStatus.EXPIRED)
        self.assertFalse(entitlement.has_access)

    def test_past_due_subscription_stays_open_for_provider_recovery(self):
        offering = create_offering(mode=OfferingMode.SUBSCRIPTION)
        entitlement = self.create_active_entitlement(offering)
        entitlement.status = EntitlementStatus.PAST_DUE
        entitlement.current_period_end = timezone.now() - timedelta(minutes=1)
        entitlement.save(update_fields=("status", "current_period_end", "updated_at"))

        changed_count = expire_finished_entitlements()

        entitlement.refresh_from_db()
        self.assertEqual(changed_count, 0)
        self.assertEqual(entitlement.status, EntitlementStatus.PAST_DUE)


class ConcurrentReservationTests(TransactionTestCase):
    @skipUnlessDBFeature("has_select_for_update")
    def test_two_contracts_cannot_reserve_overlapping_sessions_for_the_same_dog(self):
        customer = create_account()
        pet = create_pet(customer)
        first = create_session()
        second = create_session(catalog_type=first.catalog_type)
        start = Barrier(2)

        def reserve(entitlement, session):
            try:
                start.wait(timeout=10)
                reserve_session(entitlement=entitlement, session=session, actor=customer.user)
            except ActivityReservationError as exc:
                return exc.messages[0]
            finally:
                connections.close_all()

        entitlements = []
        for session in (first, second):
            offering = create_offering(
                catalog_type=session.catalog_type, remote_id=f"pack-{session.pk}"
            )
            entitlement = offering.entitlements.create(
                customer=customer,
                pet=pet,
                status=EntitlementStatus.ACTIVE,
                item_name_snapshot=offering.catalog_item.name,
                unit_price_eur_snapshot=offering.price_eur,
                merchant_reference=f"parallel-entitlement-{session.pk}",
            )
            CreditLedgerEntry.objects.create(
                entitlement=entitlement,
                delta=1,
                reason=LedgerReason.PURCHASE,
                idempotency_key=f"parallel-credit-{entitlement.pk}",
            )
            entitlements.append(entitlement)

        with ThreadPoolExecutor(max_workers=2) as executor:
            requests = (
                executor.submit(reserve, entitlements[0], first),
                executor.submit(reserve, entitlements[1], second),
            )
        self.assertCountEqual(
            [request.result(timeout=15) for request in requests],
            [None, "This dog already has an overlapping reservation for this activity."],
        )
        self.assertEqual(ActivityReservation.objects.count(), 1)
        self.assertEqual(sum(entitlement.credit_balance for entitlement in entitlements), 1)

    @skipUnlessDBFeature("has_select_for_update")
    def test_concurrent_requests_for_last_place_return_the_same_reservation(self):
        customer = create_account()
        pet = create_pet(customer)
        offering = create_offering()
        entitlement = offering.entitlements.create(
            customer=customer,
            pet=pet,
            status=EntitlementStatus.ACTIVE,
            item_name_snapshot=offering.catalog_item.name,
            unit_price_eur_snapshot=offering.price_eur,
            merchant_reference="activity-concurrent-reservation",
        )
        CreditLedgerEntry.objects.create(
            entitlement=entitlement,
            delta=1,
            reason=LedgerReason.PURCHASE,
            idempotency_key="parallel-reservation-purchase",
        )
        session = create_session(capacity=1)
        start = Barrier(2)

        def reserve():
            try:
                start.wait(timeout=10)
                return reserve_session(
                    entitlement=entitlement, session=session, actor=customer.user
                ).pk
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as executor:
            requests = [executor.submit(reserve), executor.submit(reserve)]
            reservation_ids = [request.result(timeout=15) for request in requests]

        reservation = entitlement.reservations.get()
        self.assertEqual(reservation_ids, [reservation.pk, reservation.pk])
        self.assertEqual(reservation.events.count(), 1)
        self.assertEqual(entitlement.credit_balance, 0)
