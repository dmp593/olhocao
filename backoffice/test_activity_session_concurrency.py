from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from io import StringIO
from threading import Barrier, Event
from unittest.mock import patch

from django.core import mail
from django.core.management import call_command
from django.db import connection, connections
from django.test import TransactionTestCase, override_settings, skipUnlessDBFeature
from django.urls import reverse
from django.utils import timezone

from activities.models import (
    ActivityReservation,
    CreditLedgerEntry,
    EntitlementStatus,
    LedgerReason,
    OfferingMode,
    ReservationStatus,
    ServiceEntitlement,
)
from activities.services import refunds
from activities.services.billing import create_entitlement
from activities.services.reservations import (
    ActivityReservationError,
    cancel_activity_session,
    reserve_session,
)
from activities.tests.factories import create_offering, create_session
from activities.tests.test_add_ons import FakePaymentClient
from activities.tests.test_refunds import FakeRefundClient
from backoffice.forms import ActivitySessionForm
from catalog.models import AddOnAvailability, CatalogWorkflow
from hotel.tests.factories import create_account, create_pet


@skipUnlessDBFeature("has_select_for_update")
class SessionUpdateConcurrencyTests(TransactionTestCase):
    def setUp(self):
        self.staff = create_account(username="concurrent-session-manager", staff=True)
        self.customer = create_account(username="concurrent-session-customer")
        self.client.force_login(self.staff.user)
        self.offering = create_offering()
        self.session = create_session(catalog_type=self.offering.catalog_type, capacity=2)
        self.first = self.create_contract()
        self.reservation = reserve_session(
            entitlement=self.first, session=self.session, actor=self.customer.user
        )
        self.edit_url = reverse("backoffice:activity_session_edit", args=[self.session.pk])

    def create_contract(self):
        pet = create_pet(self.customer)
        entitlement = self.offering.entitlements.create(
            customer=self.customer,
            pet=pet,
            status=EntitlementStatus.ACTIVE,
            item_name_snapshot=self.offering.catalog_item.name,
            unit_price_eur_snapshot=self.offering.price_eur,
            merchant_reference=f"session-concurrent-{pet.pk}",
        )
        CreditLedgerEntry.objects.create(
            entitlement=entitlement,
            delta=2,
            reason=LedgerReason.PURCHASE,
            idempotency_key=f"session-concurrent-credit-{pet.pk}",
        )
        return entitlement

    def update_payload(self, schedule, *, capacity=2):
        page = self.client.get(self.edit_url)
        return {
            "edit_revision": page.context["form"]["edit_revision"].value(),
            "title": self.session.title,
            "catalog_type": self.session.catalog_type_id,
            "starts_at": timezone.localtime(schedule.starts_at).strftime("%Y-%m-%dT%H:%M"),
            "ends_at": timezone.localtime(schedule.ends_at).strftime("%Y-%m-%dT%H:%M"),
            "capacity": capacity,
        }

    def submit(self, payload):
        try:
            return self.client.post(self.edit_url, payload)
        finally:
            connections.close_all()

    def test_capacity_is_rechecked_when_a_booking_arrives_after_form_validation(self):
        second = self.create_contract()
        can_reserve, reserved = Event(), Event()
        check_trainers = ActivitySessionForm.lock_and_check_trainers
        payload = self.update_payload(self.session, capacity=1)

        def reserve_before_update_lock(form):
            can_reserve.set()
            self.assertTrue(reserved.wait(timeout=10))
            return check_trainers(form)

        with patch.object(
            ActivitySessionForm, "lock_and_check_trainers", reserve_before_update_lock
        ):
            with ThreadPoolExecutor(max_workers=1) as executor:
                staff_response = executor.submit(self.submit, payload)
                try:
                    self.assertTrue(can_reserve.wait(timeout=10))
                    reserve_session(
                        entitlement=second, session=self.session, actor=self.customer.user
                    )
                finally:
                    reserved.set()
                response = staff_response.result(timeout=15)

        self.assertContains(response, "already has 2 reserved places")
        self.session.refresh_from_db()
        self.assertEqual(self.session.capacity, 2)
        self.assertEqual(self.session.reserved_places, 2)
        self.assertFalse(self.session.events.exists())

    def test_rescheduling_and_booking_an_overlapping_session_cannot_both_win(self):
        other = create_session(catalog_type=self.session.catalog_type, starts_in_days=10)
        payload = self.update_payload(other)
        start = Barrier(2)
        check_trainers = ActivitySessionForm.lock_and_check_trainers

        def check_concurrently(form):
            start.wait(timeout=10)
            return check_trainers(form)

        def reserve_other():
            try:
                start.wait(timeout=10)
                reserve_session(entitlement=self.first, session=other, actor=self.customer.user)
                return True
            except ActivityReservationError as exc:
                self.assertIn("overlapping reservation", exc.messages[0])
                return False
            finally:
                connections.close_all()

        with patch.object(ActivitySessionForm, "lock_and_check_trainers", check_concurrently):
            with ThreadPoolExecutor(max_workers=2) as executor:
                staff_response = executor.submit(self.submit, payload)
                other_reserved = executor.submit(reserve_other)
                response = staff_response.result(timeout=15)
                booked = other_reserved.result(timeout=15)

        self.session.refresh_from_db()
        if booked:
            self.assertContains(response, "overlaps another reservation")
            self.assertLess(self.session.ends_at, other.starts_at)
            self.assertEqual(self.first.credit_balance, 0)
        else:
            self.assertRedirects(
                response, reverse("backoffice:calendar"), fetch_redirect_response=False
            )
            self.assertGreater(self.session.ends_at, other.starts_at)
            self.assertEqual(self.first.credit_balance, 1)
        self.assertEqual(ActivityReservation.objects.count(), 2 if booked else 1)

    @override_settings(EASYPAY_ENVIRONMENT="sandbox")
    def test_booking_another_session_and_buying_an_extra_do_not_deadlock(self):
        other = create_session(catalog_type=self.session.catalog_type, starts_in_days=10)
        extra = create_offering(
            mode=OfferingMode.ONE_OFF, workflow=CatalogWorkflow.FLEXIBLE, remote_id="parallel-extra"
        )
        AddOnAvailability.objects.create(
            add_on=extra.catalog_offer, target_type=self.session.catalog_type
        )
        start = Barrier(2)

        def reserve_other():
            try:
                start.wait(timeout=10)
                return reserve_session(
                    entitlement=self.first, session=other, actor=self.customer.user
                )
            finally:
                connections.close_all()

        def buy_extra():
            try:
                start.wait(timeout=10)
                return create_entitlement(
                    customer=self.customer,
                    pet=self.first.pet,
                    offering=extra,
                    source_activity_reservation=self.reservation,
                    schedule_preference="date",
                    preferred_date=timezone.localtime(self.session.starts_at).date(),
                    actor=self.customer.user,
                    client=FakePaymentClient(),
                )
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as executor:
            booked = executor.submit(reserve_other)
            purchased = executor.submit(buy_extra)
            self.assertEqual(booked.result(timeout=15).session_id, other.pk)
            self.assertEqual(
                purchased.result(timeout=15).source_activity_reservation_id, self.reservation.pk
            )
        self.assertEqual(self.first.credit_balance, 0)
        self.assertEqual(extra.entitlements.count(), 1)

    def test_refund_can_revoke_access_while_a_booking_waits_for_the_contract(self):
        other = create_session(catalog_type=self.session.catalog_type, starts_in_days=10)
        self.first.provider_payment_id = "parallel-payment"
        self.first.provider_capture_id = "parallel-capture"
        self.first.paid_at = timezone.now()
        self.first.save(update_fields=("provider_payment_id", "provider_capture_id", "paid_at"))
        client = FakeRefundClient()
        client.entitlements[self.first.provider_capture_id] = self.first
        refund = refunds.request_entitlement_refund(
            self.first,
            amount=Decimal("10.00"),
            actor=self.staff.user,
            reason="Test revocation while booking",
            revoke_remaining_access=True,
            client=client,
        )
        client.refund = {
            "id": refund.provider_refund_id,
            "status": "success",
            "transaction_key": refund.refund_reference,
            "value": str(refund.amount_eur),
        }
        revoking, booking_has_dog = Event(), Event()
        original_revoke = refunds._revoke_remaining_access

        def wait_for_booker(*args, **kwargs):
            revoking.set()
            self.assertTrue(booking_has_dog.wait(timeout=10))
            return original_revoke(*args, **kwargs)

        def book_other():
            def signal_contract_query(execute, sql, params, many, context):
                if "FOR UPDATE" in sql and ServiceEntitlement._meta.db_table in sql:
                    booking_has_dog.set()
                return execute(sql, params, many, context)

            try:
                self.assertTrue(revoking.wait(timeout=10))
                with connection.execute_wrapper(signal_contract_query):
                    reserve_session(entitlement=self.first, session=other, actor=self.customer.user)
            except ActivityReservationError as exc:
                return exc.messages[0]
            finally:
                connections.close_all()

        def confirm():
            try:
                return refunds.confirm_entitlement_refund(
                    refund, provider_refund_id=refund.provider_refund_id, client=client
                )
            finally:
                connections.close_all()

        with (
            patch.object(refunds, "_revoke_remaining_access", wait_for_booker),
            patch.object(refunds, "issue_entitlement_refund_credit_note"),
            ThreadPoolExecutor(max_workers=2) as executor,
        ):
            refunded = executor.submit(confirm)
            booked = executor.submit(book_other)
            self.assertEqual(refunded.result(timeout=15).status, "refunded")
            self.assertIn("not active", booked.result(timeout=15))

        self.assertFalse(other.reservations.exists())
        self.reservation.refresh_from_db()
        self.assertEqual(self.reservation.status, ReservationStatus.CANCELLED)

    @override_settings(
        MAILERS={"default": {"BACKEND": "django.core.mail.backends.locmem.EmailBackend"}}
    )
    def test_two_notification_workers_send_each_session_notice_once(self):
        reserve_session(
            entitlement=self.create_contract(), session=self.session, actor=self.customer.user
        )
        cancel_activity_session(self.session, actor=self.staff.user, reason="Centre is closed")
        start = Barrier(2)

        def retry():
            try:
                start.wait(timeout=10)
                call_command("retry_payment_notifications", limit=10, stdout=StringIO())
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as executor:
            workers = [executor.submit(retry) for _ in range(2)]
            for worker in workers:
                worker.result(timeout=15)

        self.assertEqual(len(mail.outbox), 2)
