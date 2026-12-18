from datetime import timedelta
from decimal import Decimal
from io import StringIO
from unittest.mock import Mock, patch

from django.core import mail
from django.core.management import call_command
from django.db import IntegrityError, transaction
from django.db.models.deletion import ProtectedError
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from activities.models import (
    EntitlementStatus,
    OfferingMode,
    RefundStatus,
    ReservationStatus,
    ServiceEntitlement,
    SubscriptionCycle,
    SubscriptionCycleStatus,
    SubscriptionManagementAction,
    SubscriptionProviderOperation,
)
from activities.services.billing import create_entitlement
from activities.services.reservations import reserve_session, set_reservation_attendance
from activities.services.subscriptions import (
    cancel_subscription_at_period_end,
    confirm_subscription_cycle_refund,
    future_termination_reservations,
    provider_operation_retry_interval,
    reconcile_subscription_cycle_refund,
    request_subscription_cycle_refund,
    retry_subscription_documents,
    schedule_subscription_resume,
    set_subscription_access_block,
    suspend_subscription,
    synchronize_subscription,
    terminate_subscription,
)
from activities.tests.factories import create_catalog_type, create_offering, create_session
from backoffice.forms import SubscriptionManagementForm
from catalog.models import CatalogWorkflow
from hotel.models import BookingDocumentStatus
from hotel.services.payments import (
    REFUND_REQUEST_REJECTED,
    EasypayClient,
    PaymentGatewayError,
    PaymentGatewayRejected,
    PaymentGatewayUnavailable,
    SubscriptionResult,
)
from hotel.tests.factories import create_account, create_pet


class FakeSubscriptionClient:
    def __init__(self, entitlement=None):
        self.entitlement = entitlement
        self.stopped = []
        self.stop_operations = []
        self.cancelled_authorisations = []
        self.resumed = []
        self.refund_requests = []
        self.refund = None
        self.fail_refund = False
        self.method_status = "active"
        self.capture = None
        self.transactions = []
        self.start_at = None
        self.timeout = None
        self.deleted = False

    def create_subscription(self, **kwargs):
        return SubscriptionResult(
            provider_subscription_id=f"subscription-{kwargs['merchant_reference']}",
            authorisation_url="https://pay.example/authorise",
        )

    def stop_subscription(self, provider_subscription_id, *, operation_id=None):
        self.stopped.append(provider_subscription_id)
        self.stop_operations.append(operation_id)
        self._timeout("stop", "before")
        self.method_status = "inactive"
        self._timeout("stop", "after")
        return {"status": "inactive"}

    def cancel_subscription_authorisation(self, provider_subscription_id):
        self.cancelled_authorisations.append(provider_subscription_id)
        self._timeout("delete", "before")
        self.deleted = True
        self._timeout("delete", "after")

    def get_subscription(self, provider_subscription_id, *, allow_not_found=False):
        if self.deleted:
            return None
        return {
            "id": provider_subscription_id,
            "key": self.entitlement.merchant_reference,
            "value": str(self.entitlement.total_price_eur),
            "currency": self.entitlement.currency_snapshot,
            "method": {"type": "CC", "status": self.method_status},
            "frequency": self.entitlement.billing_frequency_snapshot,
            "start_time": self.start_at.isoformat() if self.start_at else "",
            "transactions": self.transactions,
        }

    def resume_subscription(
        self, provider_subscription_id, *, frequency, start_at, operation_id=None
    ):
        self.resumed.append((provider_subscription_id, frequency, start_at))
        self._timeout("resume", "before")
        self.method_status = "active"
        self.start_at = start_at
        self._timeout("resume", "after")
        return {"status": "active"}

    def _timeout(self, action, when):
        if self.timeout == (action, when):
            self.timeout = None
            raise PaymentGatewayUnavailable("Simulated provider time-out")

    def create_refund(self, provider_capture_id, *, amount, reference):
        self.refund_requests.append((provider_capture_id, amount, reference))
        if self.fail_refund:
            raise PaymentGatewayRejected("provider rejected the submission")
        return {"id": "refund-1"}

    def get_refund(self, provider_refund_id):
        return self.refund

    def get_capture(self, provider_capture_id):
        if self.capture is not None:
            return self.capture
        cycle = SubscriptionCycle.objects.select_related("entitlement").get(
            provider_capture_id=provider_capture_id
        )
        return {
            "id": provider_capture_id,
            "payment_id": cycle.entitlement.provider_payment_id,
            "payment_type": "subscription",
            "transaction_key": cycle.entitlement.merchant_reference,
            "value": str(cycle.amount_eur),
            "status": "success",
        }


class SubscriptionExclusivityTests(TestCase):
    def setUp(self):
        self.customer = create_account()
        self.pet = create_pet(self.customer)
        self.client = FakeSubscriptionClient()

    def test_dog_cannot_hold_two_open_daycare_subscriptions(self):
        first_offering = create_offering(
            mode=OfferingMode.SUBSCRIPTION,
            remote_id="daycare-subscription-1",
        )
        second_offering = create_offering(
            mode=OfferingMode.SUBSCRIPTION,
            remote_id="daycare-subscription-2",
        )
        create_entitlement(
            customer=self.customer,
            pet=self.pet,
            offering=first_offering,
            actor=self.customer.user,
            client=self.client,
        )

        with self.assertRaisesMessage(PaymentGatewayError, "already has an open subscription"):
            create_entitlement(
                customer=self.customer,
                pet=self.pet,
                offering=second_offering,
                actor=self.customer.user,
                client=self.client,
            )

        self.assertEqual(ServiceEntitlement.objects.count(), 1)

    def test_database_constraint_prevents_concurrent_duplicate_subscription(self):
        first_offering = create_offering(
            mode=OfferingMode.SUBSCRIPTION,
            remote_id="concurrent-daycare-1",
        )
        second_offering = create_offering(
            mode=OfferingMode.SUBSCRIPTION,
            remote_id="concurrent-daycare-2",
        )
        first_offering.entitlements.create(
            customer=self.customer,
            pet=self.pet,
            status=EntitlementStatus.ACTIVE,
            item_name_snapshot=first_offering.catalog_item.name,
            unit_price_eur_snapshot=first_offering.price_eur,
            merchant_reference="first-concurrent-subscription",
        )

        with self.assertRaises(IntegrityError), transaction.atomic():
            second_offering.entitlements.create(
                customer=self.customer,
                pet=self.pet,
                status=EntitlementStatus.PENDING,
                item_name_snapshot=second_offering.catalog_item.name,
                unit_price_eur_snapshot=second_offering.price_eur,
                merchant_reference="second-concurrent-subscription",
            )

    def test_daycare_and_training_subscriptions_can_coexist(self):
        daycare = create_offering(
            mode=OfferingMode.SUBSCRIPTION,
            remote_id="daycare-subscription",
        )
        training = create_offering(
            mode=OfferingMode.SUBSCRIPTION,
            catalog_type=create_catalog_type(
                workflow=CatalogWorkflow.TIMED_SLOT,
                slug="training-subscription-type",
                name="Training",
            ),
            remote_id="training-subscription",
        )

        create_entitlement(
            customer=self.customer,
            pet=self.pet,
            offering=daycare,
            actor=self.customer.user,
            client=self.client,
        )
        create_entitlement(
            customer=self.customer,
            pet=self.pet,
            offering=training,
            actor=self.customer.user,
            client=self.client,
        )

        self.assertEqual(ServiceEntitlement.objects.count(), 2)

    def test_contract_terms_do_not_change_with_later_offering_edits(self):
        offering = create_offering(
            mode=OfferingMode.SUBSCRIPTION,
            remote_id="snapshot-subscription",
        )
        entitlement = offering.entitlements.create(
            customer=self.customer,
            pet=self.pet,
            status=EntitlementStatus.ACTIVE,
            item_name_snapshot=offering.catalog_item.name,
            unit_price_eur_snapshot=offering.price_eur,
            merchant_reference="snapshot-contract",
        )

        offering.sessions_per_week = 5
        offering.billing_frequency = "1W"
        offering.save(update_fields=("sessions_per_week", "billing_frequency"))
        entitlement.refresh_from_db()

        self.assertEqual(entitlement.sessions_per_week_snapshot, 2)
        self.assertEqual(entitlement.billing_frequency_snapshot, "1M")


class SubscriptionManagementTests(TestCase):
    def setUp(self):
        self.staff = create_account(username="subscription-manager", staff=True).user
        self.customer = create_account(username="subscriber")
        self.pet = create_pet(self.customer)
        self.offering = create_offering(
            mode=OfferingMode.SUBSCRIPTION,
            remote_id="managed-subscription",
        )
        self.entitlement = self.offering.entitlements.create(
            customer=self.customer,
            pet=self.pet,
            status=EntitlementStatus.ACTIVE,
            item_name_snapshot=self.offering.catalog_item.name,
            unit_price_eur_snapshot=self.offering.price_eur,
            merchant_reference="managed-contract",
            provider_subscription_id="provider-subscription-1",
            current_period_start=timezone.now(),
            current_period_end=timezone.now() + timedelta(days=20),
        )
        self.client = FakeSubscriptionClient(self.entitlement)

    def run_operation_reconciliation(self):
        SubscriptionProviderOperation.objects.filter(entitlement=self.entitlement).update(
            checked_at=timezone.now() - provider_operation_retry_interval() - timedelta(seconds=1)
        )
        with patch(
            "activities.management.commands.maintain_activities.EasypayClient",
            return_value=self.client,
        ):
            call_command("maintain_activities", stdout=StringIO())
            call_command("maintain_activities", stdout=StringIO())
        self.entitlement.refresh_from_db()

    @override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
    def test_confirmed_termination_releases_only_future_reservations_once(self):
        session = create_session(catalog_type=self.offering.catalog_type, capacity=1)
        future = reserve_session(
            entitlement=self.entitlement, session=session, actor=self.customer.user
        )
        earlier = create_session(catalog_type=self.offering.catalog_type, starts_in_days=-1)
        started = self.entitlement.reservations.create(session=earlier, pet=self.pet)
        extra_offering = create_offering(mode=OfferingMode.ONE_OFF, remote_id="independent-extra")
        extra = extra_offering.entitlements.create(
            customer=self.customer,
            pet=self.pet,
            status=EntitlementStatus.ACTIVE,
            item_name_snapshot=extra_offering.catalog_item.name,
            unit_price_eur_snapshot=extra_offering.price_eur,
            merchant_reference="independent-extra",
            source_activity_reservation=future,
            paid_at=timezone.now(),
        )
        self.client.timeout = ("stop", "after")
        with self.assertRaises(PaymentGatewayUnavailable):
            terminate_subscription(
                self.entitlement, actor=self.staff, reason="Private detail", client=self.client
            )
        future.refresh_from_db()
        self.assertEqual(future.status, ReservationStatus.BOOKED)

        with self.captureOnCommitCallbacks(execute=True):
            self.run_operation_reconciliation()
            terminate_subscription(
                self.entitlement, actor=self.staff, reason="Duplicate", client=self.client
            )

        self.assertEqual(self.entitlement.status, EntitlementStatus.CANCELLED)
        self.assertEqual(len(self.client.stopped), 1)
        future.refresh_from_db()
        self.assertEqual(future.status, ReservationStatus.CANCELLED)
        self.assertFalse(session.reservations.filter(status=ReservationStatus.BOOKED).exists())
        replacement_customer = create_account(username="replacement-for-session")
        replacement_pet = create_pet(replacement_customer)
        replacement = self.offering.entitlements.create(
            customer=replacement_customer,
            pet=replacement_pet,
            status=EntitlementStatus.ACTIVE,
            item_name_snapshot=self.offering.catalog_item.name,
            unit_price_eur_snapshot=self.offering.price_eur,
            merchant_reference="replacement-for-session",
            current_period_end=timezone.now() + timedelta(days=20),
        )
        new_reservation = reserve_session(
            entitlement=replacement, session=session, actor=replacement_customer.user
        )
        self.assertEqual(new_reservation.status, ReservationStatus.BOOKED)
        self.assertEqual(future.events.filter(to_status=ReservationStatus.CANCELLED).count(), 1)
        self.assertEqual(started.status, ReservationStatus.BOOKED)
        corrected = set_reservation_attendance(
            started, status=ReservationStatus.ATTENDED, actor=self.staff
        )
        self.assertEqual(corrected.status, ReservationStatus.ATTENDED)
        extra.refresh_from_db()
        self.assertEqual(extra.status, EntitlementStatus.ACTIVE)
        self.assertFalse(extra.refunds.exists())
        event = self.entitlement.management_events.get(
            action=SubscriptionManagementAction.TERMINATED
        )
        self.assertEqual(event.details["cancelled_reservation_ids"], [future.pk])
        self.assertEqual(event.details["add_on_follow_up_ids"], [extra.pk])
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn(session.title, mail.outbox[0].body)
        self.assertNotIn("Private detail", mail.outbox[0].body)

    @override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
    def test_termination_notice_retries_with_the_original_cancelled_session(self):
        session = create_session(catalog_type=self.offering.catalog_type)
        reserve_session(entitlement=self.entitlement, session=session, actor=self.customer.user)
        original_title = session.title

        with (
            patch("activities.services.subscriptions.send_mail", side_effect=RuntimeError),
            self.captureOnCommitCallbacks(execute=True),
        ):
            terminate_subscription(
                self.entitlement, actor=self.staff, reason="End agreement", client=self.client
            )
        self.assertEqual(len(mail.outbox), 0)
        session.title = "Renamed after terminating"
        session.save(update_fields=("title",))
        call_command("retry_payment_notifications", stdout=StringIO())
        call_command("retry_payment_notifications", stdout=StringIO())

        self.assertEqual(len(mail.outbox), 1)
        self.assertIn(original_title, mail.outbox[0].body)
        self.assertNotIn(session.title, mail.outbox[0].body)

    def test_immediate_termination_review_warns_before_any_provider_action(self):
        session = create_session(catalog_type=self.offering.catalog_type)
        reservation = reserve_session(
            entitlement=self.entitlement, session=session, actor=self.customer.user
        )
        browser = Client()
        browser.force_login(self.staff)
        action_url = reverse("backoffice:subscription_action", args=(self.entitlement.pk,))
        data = {"action": "terminate", "reason": "Confirmed with the customer"}

        with patch(
            "activities.services.subscriptions.EasypayClient", return_value=self.client
        ) as psp:
            review = browser.post(action_url, data)
            self.assertContains(review, session.title)
            self.assertContains(review, "Review separately purchased extras")
            psp.assert_not_called()
            token = review.context["termination_review"]
            session.starts_at += timedelta(minutes=10)
            session.ends_at += timedelta(minutes=10)
            session.save(update_fields=("starts_at", "ends_at"))
            refreshed = browser.post(action_url, {**data, "termination_review": token})
            self.assertEqual(refreshed.status_code, 200)
            psp.assert_not_called()
            with self.captureOnCommitCallbacks(execute=False):
                result = browser.post(
                    action_url,
                    {**data, "termination_review": refreshed.context["termination_review"]},
                )
            self.assertRedirects(
                result, reverse("backoffice:subscription_detail", args=(self.entitlement.pk,))
            )
        reservation.refresh_from_db()
        self.assertEqual(reservation.status, ReservationStatus.CANCELLED)

    def test_confirmed_termination_rechecks_if_a_booking_wins_the_lock_race(self):
        first = create_session(catalog_type=self.offering.catalog_type, starts_in_days=2)
        later = create_session(catalog_type=self.offering.catalog_type, starts_in_days=10)
        reserve_session(entitlement=self.entitlement, session=first, actor=self.customer.user)

        def reserve_after_snapshot(entitlement, *, now=None):
            queryset = future_termination_reservations(entitlement, now=now)
            if now is not None or entitlement.reservations.filter(session=later).exists():
                return queryset
            unlocked_snapshot = list(queryset.values_list("session_id", flat=True))
            reserve_session(entitlement=entitlement, session=later, actor=self.customer.user)
            stale = Mock()
            stale.order_by.return_value.values_list.return_value = unlocked_snapshot
            return stale

        with patch(
            "activities.services.subscriptions.future_termination_reservations",
            side_effect=reserve_after_snapshot,
        ):
            terminated = terminate_subscription(
                self.entitlement, actor=self.staff, reason="End agreement", client=self.client
            )

        self.assertEqual(len(self.client.stopped), 1)
        self.assertEqual(terminated.status, EntitlementStatus.CANCELLED)
        self.assertEqual(
            terminated.reservations.filter(status=ReservationStatus.CANCELLED).count(), 2
        )

    def test_suspension_and_stopping_renewal_do_not_cancel_reserved_sessions(self):
        session = create_session(catalog_type=self.offering.catalog_type)
        reservation = reserve_session(
            entitlement=self.entitlement, session=session, actor=self.customer.user
        )
        suspend_subscription(
            self.entitlement, actor=self.staff, reason="Reversible hold", client=self.client
        )
        reservation.refresh_from_db()
        self.assertEqual(reservation.status, ReservationStatus.BOOKED)
        cancel_subscription_at_period_end(
            self.entitlement, actor=self.staff, reason="End renewals", client=self.client
        )
        reservation.refresh_from_db()
        self.assertEqual(reservation.status, ReservationStatus.BOOKED)
        self.assertFalse(reservation.events.filter(to_status=ReservationStatus.CANCELLED).exists())

    def test_suspend_and_scheduled_resume_are_audited(self):
        suspended = suspend_subscription(
            self.entitlement,
            actor=self.staff,
            reason="Temporary medical hold",
            client=self.client,
        )
        resume_at = (timezone.now() + timedelta(days=10)).replace(second=0, microsecond=0)
        resumed = schedule_subscription_resume(
            suspended,
            actor=self.staff,
            reason="Customer requested restart",
            resume_at=resume_at,
            client=self.client,
        )

        self.assertEqual(resumed.status, EntitlementStatus.SUSPENDED)
        self.assertEqual(resumed.resume_scheduled_at, resume_at)
        self.assertEqual(self.client.stopped, ["provider-subscription-1"])
        self.assertEqual(self.client.resumed[0][1], "1M")
        self.assertEqual(
            list(resumed.management_events.values_list("action", flat=True)),
            [
                SubscriptionManagementAction.RESUME_SCHEDULED,
                SubscriptionManagementAction.SUSPENDED,
            ],
        )

    def test_cancelling_suspended_subscription_does_not_restore_access(self):
        suspended = suspend_subscription(
            self.entitlement,
            actor=self.staff,
            reason="Operational safety hold",
            client=self.client,
        )

        cancelled = cancel_subscription_at_period_end(
            suspended,
            actor=self.staff,
            reason="Customer ended the plan",
            client=self.client,
        )

        self.assertEqual(cancelled.status, EntitlementStatus.CANCEL_AT_PERIOD_END)
        self.assertIsNotNone(cancelled.access_blocked_at)
        self.assertFalse(cancelled.has_access)

    def test_pending_subscription_can_be_terminated_to_release_exclusivity(self):
        self.entitlement.status = EntitlementStatus.PENDING
        self.entitlement.save(update_fields=("status", "updated_at"))
        self.client.method_status = "pending"

        terminated = terminate_subscription(
            self.entitlement,
            actor=self.staff,
            reason="Authorisation was abandoned",
            client=self.client,
        )

        self.assertEqual(terminated.status, EntitlementStatus.CANCELLED)
        self.assertEqual(self.client.cancelled_authorisations, ["provider-subscription-1"])
        self.assertEqual(self.client.stopped, [])
        self.assertEqual(
            terminated.management_events.get().action,
            SubscriptionManagementAction.TERMINATED,
        )

    def test_pending_local_subscription_with_active_provider_authorisation_uses_patch(self):
        self.entitlement.status = EntitlementStatus.PENDING
        self.entitlement.current_period_end = None
        self.entitlement.save(update_fields=("status", "current_period_end"))
        self.client.method_status = "active"

        result = cancel_subscription_at_period_end(
            self.entitlement,
            actor=self.staff,
            reason="Customer request",
            client=self.client,
        )

        self.assertEqual(result.status, EntitlementStatus.CANCELLED)
        self.assertEqual(self.client.stopped, ["provider-subscription-1"])
        self.assertEqual(self.client.cancelled_authorisations, [])

    def test_stop_response_lost_after_commit_is_recovered_without_another_patch(self):
        paid_until = self.entitlement.current_period_end
        self.client.timeout = ("stop", "after")
        for action in (cancel_subscription_at_period_end, terminate_subscription):
            with self.assertRaises(PaymentGatewayUnavailable):
                action(
                    self.entitlement, actor=self.staff, reason="End renewals", client=self.client
                )
        self.entitlement.refresh_from_db()
        self.assertEqual(self.entitlement.status, EntitlementStatus.ACTIVE)
        self.assertEqual(self.client.method_status, "inactive")
        self.assertEqual(len(self.client.stopped), 1)

        self.run_operation_reconciliation()

        self.assertEqual(self.entitlement.status, EntitlementStatus.CANCEL_AT_PERIOD_END)
        self.assertEqual(self.entitlement.current_period_end, paid_until)
        self.assertTrue(self.entitlement.has_access)
        self.assertEqual(len(self.client.stopped), 1)
        self.assertEqual(self.entitlement.management_events.count(), 1)
        self.assertFalse(SubscriptionProviderOperation.objects.exists())

    def test_stop_timeout_before_delivery_reuses_the_original_operation(self):
        self.client.timeout = ("stop", "before")
        with self.assertRaises(PaymentGatewayUnavailable):
            suspend_subscription(
                self.entitlement, actor=self.staff, reason="Hold", client=self.client
            )
        intent = SubscriptionProviderOperation.objects.get()
        self.assertEqual(self.client.method_status, "active")

        self.run_operation_reconciliation()

        self.assertEqual(self.entitlement.status, EntitlementStatus.SUSPENDED)
        self.assertEqual(self.client.stop_operations, [intent.pk, intent.pk])
        self.assertEqual(self.client.method_status, "inactive")
        self.assertFalse(SubscriptionProviderOperation.objects.exists())

        resume_at = timezone.now() + timedelta(days=2)
        schedule_subscription_resume(
            self.entitlement,
            actor=self.staff,
            reason="Resume",
            resume_at=resume_at,
            client=self.client,
        )
        cancel_subscription_at_period_end(
            self.entitlement, actor=self.staff, reason="End now", client=self.client
        )
        self.assertNotEqual(self.client.stop_operations[-1], intent.pk)

    def test_job_recovers_a_crash_before_the_first_network_request(self):
        with (
            patch(
                "activities.services.subscriptions.reconcile_subscription_provider_operation",
                side_effect=RuntimeError("Worker exited after committing the request"),
            ),
            self.assertRaises(RuntimeError),
        ):
            suspend_subscription(
                self.entitlement, actor=self.staff, reason="Hold", client=self.client
            )
        self.assertEqual(self.client.stopped, [])
        self.assertIsNone(SubscriptionProviderOperation.objects.get().checked_at)

        self.run_operation_reconciliation()

        self.assertEqual(self.entitlement.status, EntitlementStatus.SUSPENDED)
        self.assertEqual(len(self.client.stopped), 1)

    def test_delete_response_lost_after_commit_recovers_from_provider_not_found(self):
        self.entitlement.status = EntitlementStatus.PENDING
        self.entitlement.current_period_end = None
        self.entitlement.save(update_fields=("status", "current_period_end"))
        self.client.method_status = "pending"
        self.client.timeout = ("delete", "after")
        with self.assertRaises(PaymentGatewayUnavailable):
            terminate_subscription(
                self.entitlement, actor=self.staff, reason="Close authorisation", client=self.client
            )

        self.run_operation_reconciliation()

        self.assertEqual(self.entitlement.status, EntitlementStatus.CANCELLED)
        self.assertEqual(len(self.client.cancelled_authorisations), 1)
        self.assertEqual(self.client.stopped, [])

    def test_resume_response_lost_after_commit_recovers_the_exact_requested_schedule(self):
        self.entitlement.status = EntitlementStatus.SUSPENDED
        self.entitlement.suspended_at = timezone.now() - timedelta(days=1)
        self.entitlement.save(update_fields=("status", "suspended_at"))
        self.client.method_status = "inactive"
        self.client.timeout = ("resume", "after")
        start = (timezone.now() + timedelta(days=1)).replace(second=0, microsecond=0)
        with self.assertRaises(PaymentGatewayUnavailable):
            schedule_subscription_resume(
                self.entitlement,
                actor=self.staff,
                reason="Restart",
                resume_at=start,
                client=self.client,
            )
        self.entitlement.refresh_from_db()
        self.assertIsNone(self.entitlement.resume_scheduled_at)
        self.assertEqual(self.client.start_at, start)

        self.run_operation_reconciliation()

        self.assertEqual(self.entitlement.resume_scheduled_at, start)
        self.assertEqual(self.entitlement.status, EntitlementStatus.SUSPENDED)
        self.assertFalse(self.entitlement.has_access)
        self.assertEqual(len(self.client.resumed), 1)

    def test_staff_can_withdraw_a_scheduled_resume_and_keep_access_suspended(self):
        suspended = suspend_subscription(
            self.entitlement, actor=self.staff, reason="Hold", client=self.client
        )
        resumed = schedule_subscription_resume(
            suspended,
            actor=self.staff,
            reason="Schedule",
            resume_at=timezone.now() + timedelta(days=1),
            client=self.client,
        )
        form = SubscriptionManagementForm(entitlement=resumed)
        self.assertIn(form.SUSPEND, dict(form.fields["action"].choices))
        self.assertNotIn(form.RESUME, dict(form.fields["action"].choices))

        stopped = suspend_subscription(
            resumed, actor=self.staff, reason="Withdraw resume", client=self.client
        )

        self.assertEqual(stopped.status, EntitlementStatus.SUSPENDED)
        self.assertIsNone(stopped.resume_scheduled_at)
        self.assertEqual(stopped.suspended_at, suspended.suspended_at)
        self.assertEqual(self.client.method_status, "inactive")
        self.assertEqual(len(self.client.stop_operations), 2)
        self.assertNotEqual(*self.client.stop_operations)

    def test_staff_sync_does_not_reactivate_a_resume_that_needed_review(self):
        self.entitlement.status = EntitlementStatus.SUSPENDED
        self.entitlement.save(update_fields=("status",))
        self.client.start_at = timezone.now() + timedelta(days=1)
        with self.assertRaises(PaymentGatewayUnavailable):
            schedule_subscription_resume(
                self.entitlement,
                actor=self.staff,
                reason="Restart on another date",
                resume_at=timezone.now() + timedelta(days=2),
                client=self.client,
            )
        self.assertTrue(SubscriptionProviderOperation.objects.get().requires_review)

        self.client.method_status = "inactive"
        SubscriptionProviderOperation.objects.update(checked_at=None)
        synchronize_subscription(
            self.entitlement, actor=self.staff, reason="Reviewed in Easypay", client=self.client
        )

        self.assertEqual(self.client.resumed, [])
        self.assertFalse(SubscriptionProviderOperation.objects.exists())
        self.entitlement.refresh_from_db()
        self.assertEqual(self.entitlement.status, EntitlementStatus.SUSPENDED)
        self.assertIsNone(self.entitlement.resume_scheduled_at)

    @override_settings(EASYPAY_ACCOUNT_ID="account-fixture", EASYPAY_API_KEY="key-fixture")
    def test_empty_provider_get_does_not_close_an_active_subscription(self):
        session = Mock()
        gateway = EasypayClient(session=session)
        for status in (200, 204, 404):
            with self.subTest(status=status):
                SubscriptionProviderOperation.objects.filter(entitlement=self.entitlement).update(
                    checked_at=None
                )
                session.request.reset_mock()
                session.request.return_value = Mock(status_code=status, json=Mock(return_value={}))

                with self.assertRaises(PaymentGatewayUnavailable):
                    cancel_subscription_at_period_end(
                        self.entitlement, actor=self.staff, reason="Cancel", client=gateway
                    )

                self.entitlement.refresh_from_db()
                self.assertEqual(self.entitlement.status, EntitlementStatus.ACTIVE)
                self.assertTrue(SubscriptionProviderOperation.objects.exists())
                self.assertEqual([call.args[0] for call in session.request.call_args_list], ["GET"])

    def test_unrelated_provider_contract_leaves_the_intent_awaiting_review(self):
        with (
            patch.object(
                self.client,
                "get_subscription",
                return_value={
                    "id": self.entitlement.provider_subscription_id,
                    "key": "other-agreement",
                    "value": "49.90",
                    "currency": "EUR",
                    "method": {"status": "active"},
                },
            ),
            self.assertRaises(PaymentGatewayUnavailable),
        ):
            cancel_subscription_at_period_end(
                self.entitlement, actor=self.staff, reason="Stop", client=self.client
            )
        self.assertEqual(self.client.stopped, [])
        self.assertTrue(
            SubscriptionProviderOperation.objects.filter(entitlement=self.entitlement).exists()
        )

    def test_operational_access_block_does_not_change_billing_status(self):
        blocked = set_subscription_access_block(
            self.entitlement,
            actor=self.staff,
            reason="Vaccination document missing",
            blocked=True,
        )

        self.assertEqual(blocked.status, EntitlementStatus.ACTIVE)
        self.assertFalse(blocked.has_access)
        self.assertEqual(blocked.access_blocked_reason, "Vaccination document missing")

    def test_financial_records_cannot_be_deleted(self):
        cycle = SubscriptionCycle.objects.create(
            entitlement=self.entitlement,
            provider_cycle_id="immutable-cycle",
            status=SubscriptionCycleStatus.PAID,
            amount_eur=Decimal("49.90"),
        )

        with self.assertRaises(ProtectedError):
            cycle.delete()
        with self.assertRaises(ProtectedError):
            ServiceEntitlement.objects.filter(pk=self.entitlement.pk).delete()

    def test_refund_keeps_original_receipt_and_issues_credit_note(self):
        cycle = SubscriptionCycle.objects.create(
            entitlement=self.entitlement,
            provider_cycle_id="refundable-cycle",
            provider_capture_id="capture-1",
            status=SubscriptionCycleStatus.PAID,
            amount_eur=Decimal("49.90"),
            toconline_sale_document_id="receipt-1",
            document_status=BookingDocumentStatus.ISSUED,
        )
        requested = request_subscription_cycle_refund(
            cycle,
            amount=Decimal("20.00"),
            actor=self.staff,
            reason="Partial goodwill refund",
            client=self.client,
        )
        self.client.refund = {
            "id": "refund-1",
            "status": "success",
            "transaction_key": requested.refund_reference,
            "value": "20.00",
        }

        with patch(
            "activities.services.subscriptions.issue_activity_credit_note",
            return_value="credit-note-1",
        ) as issue_credit_note:
            confirmed = confirm_subscription_cycle_refund(
                requested,
                provider_refund_id="refund-1",
                client=self.client,
            )

        confirmed.refresh_from_db()
        self.assertEqual(confirmed.refund_status, RefundStatus.REFUNDED)
        self.assertEqual(confirmed.toconline_sale_document_id, "receipt-1")
        issue_credit_note.assert_called_once()

    def test_refund_requires_provider_capture_identifier(self):
        cycle = SubscriptionCycle.objects.create(
            entitlement=self.entitlement,
            provider_cycle_id="cycle-without-capture",
            status=SubscriptionCycleStatus.PAID,
            amount_eur=Decimal("49.90"),
        )

        with self.assertRaisesMessage(PaymentGatewayError, "capture identifier"):
            request_subscription_cycle_refund(
                cycle,
                amount=Decimal("10.00"),
                actor=self.staff,
                reason="Refund requested",
                client=self.client,
            )

    def test_failed_refund_retry_reuses_the_same_provider_reference(self):
        cycle = SubscriptionCycle.objects.create(
            entitlement=self.entitlement,
            provider_cycle_id="retryable-refund-cycle",
            provider_capture_id="capture-retry",
            status=SubscriptionCycleStatus.PAID,
            amount_eur=Decimal("49.90"),
        )
        self.client.fail_refund = True
        with self.assertRaises(PaymentGatewayError):
            request_subscription_cycle_refund(
                cycle,
                amount=Decimal("15.00"),
                actor=self.staff,
                reason="First attempt",
                client=self.client,
            )
        cycle.refresh_from_db()
        failed_reference = cycle.refund_reference

        self.client.fail_refund = False
        request_subscription_cycle_refund(
            cycle,
            amount=Decimal("15.00"),
            actor=self.staff,
            reason="Retry",
            client=self.client,
        )

        cycle.refresh_from_db()
        self.assertEqual(cycle.refund_reference, failed_reference)
        self.assertEqual(
            [request[2] for request in self.client.refund_requests],
            [failed_reference, failed_reference],
        )

    @patch("activities.services.subscriptions.EasypayClient")
    def test_definitive_cycle_rejection_survives_old_failure_event_and_requires_staff_review(
        self,
        gateway,
    ):
        gateway.return_value = self.client
        cycle = SubscriptionCycle.objects.create(
            entitlement=self.entitlement,
            provider_cycle_id="cycle-with-rejected-retry",
            provider_capture_id="capture-retry",
            status=SubscriptionCycleStatus.PAID,
            amount_eur=Decimal("49.90"),
            refund_status=RefundStatus.FAILED,
            refund_amount_eur=Decimal("12.50"),
            refund_reference="original-cycle-refund",
            provider_refund_id="previous-provider-refund",
        )
        self.client.fail_refund = True
        with self.assertRaises(PaymentGatewayRejected):
            request_subscription_cycle_refund(
                cycle,
                amount=Decimal("12.50"),
                actor=None,
                reason="Verified provider failure",
                client=self.client,
            )
        cycle.refresh_from_db()
        self.assertEqual(cycle.refund_error, REFUND_REQUEST_REJECTED)
        self.client.refund = {
            "id": "previous-provider-refund",
            "status": "failed",
            "transaction_key": cycle.refund_reference,
            "value": "12.50",
        }
        confirm_subscription_cycle_refund(
            cycle, provider_refund_id="previous-provider-refund", client=self.client
        )
        cycle.refresh_from_db()
        self.assertEqual(cycle.refund_error, REFUND_REQUEST_REJECTED)
        self.assertTrue(cycle.refund_requires_manual_retry)
        event_count = self.entitlement.management_events.count()

        for _run in range(2):
            call_command("maintain_activities", payment_batch_size=0, stdout=StringIO())
        self.assertEqual(len(self.client.refund_requests), 1)
        self.assertEqual(self.entitlement.management_events.count(), event_count)

        self.client.fail_refund = False
        browser = Client()
        browser.force_login(self.staff)
        url = reverse("backoffice:subscription_cycle_refund", args=(cycle.pk,))
        detail = reverse("backoffice:subscription_detail", args=(self.entitlement.pk,))
        self.assertContains(browser.get(detail), "This refund requires manual review.")
        values = {"action": "confirm_retry", "amount": "0.01", "reference": "ignored"}
        review = browser.post(url, values)
        self.assertContains(review, "12.50")
        self.assertContains(review, "original-cycle-refund")
        self.assertEqual(len(self.client.refund_requests), 1)
        values["review_signature"] = review.context["review_signature"]
        for _replay in range(2):
            self.assertRedirects(browser.post(url, values), detail)
        self.assertEqual(len(self.client.refund_requests), 2)
        self.assertEqual(
            self.client.refund_requests[-1],
            (cycle.provider_capture_id, Decimal("12.50"), "original-cycle-refund"),
        )

    def test_pending_refund_without_provider_id_is_resubmitted_idempotently(self):
        cycle = SubscriptionCycle.objects.create(
            entitlement=self.entitlement,
            provider_cycle_id="orphaned-provider-refund-cycle",
            provider_capture_id="capture-orphaned-refund",
            status=SubscriptionCycleStatus.PAID,
            amount_eur=Decimal("49.90"),
            refund_status=RefundStatus.PENDING,
            refund_amount_eur=Decimal("15.00"),
            refund_reference="cycle-refund-recovery-reference",
        )

        result = request_subscription_cycle_refund(
            cycle,
            amount=Decimal("15.00"),
            actor=self.staff,
            reason="Recover interrupted request",
            client=self.client,
        )

        self.assertEqual(
            self.client.refund_requests,
            [
                (
                    "capture-orphaned-refund",
                    Decimal("15.00"),
                    "cycle-refund-recovery-reference",
                )
            ],
        )
        self.assertEqual(result.provider_refund_id, "refund-1")

    def test_incomplete_cycle_refund_response_reads_original_refund_without_resending(self):
        cycle = SubscriptionCycle.objects.create(
            entitlement=self.entitlement,
            provider_cycle_id="stale-subscription-cycle",
            provider_capture_id="subscription-capture",
            status=SubscriptionCycleStatus.PAID,
            amount_eur=Decimal("49.90"),
        )
        kwargs = dict(
            amount=Decimal("20.00"), actor=self.staff, reason="Customer refund", client=self.client
        )

        def incomplete_response(*args, **provider_kwargs):
            held = request_subscription_cycle_refund(cycle, **kwargs)
            self.assertEqual(held.refund_reference, provider_kwargs["reference"])
            return {"message": "no identifier"}

        with patch.object(
            self.client, "create_refund", side_effect=incomplete_response
        ) as provider:
            with self.assertRaises(PaymentGatewayUnavailable):
                request_subscription_cycle_refund(cycle, **kwargs)
            cycle.refresh_from_db()
            self.client.capture = {
                "id": "subscription-capture",
                "payment_id": "separate-provider-payment",
                "payment_type": "single",
                "transaction_key": self.entitlement.merchant_reference,
                "value": "49.90",
                "status": "success",
                "refunds": [
                    {
                        "id": "existing-cycle-refund",
                        "status": "pending",
                        "transaction_key": cycle.refund_reference,
                        "value": "20.00",
                    }
                ],
            }
            with self.assertRaises(PaymentGatewayUnavailable):
                request_subscription_cycle_refund(cycle, **kwargs)
            self.client.capture["payment_type"] = "subscription"
            recovered = request_subscription_cycle_refund(cycle, **kwargs)

        self.assertEqual(recovered.provider_refund_id, "existing-cycle-refund")
        self.assertEqual(recovered.refund_status, RefundStatus.PENDING)
        provider.assert_called_once()

    def test_failed_refund_retry_rejects_a_different_amount(self):
        cycle = SubscriptionCycle.objects.create(
            entitlement=self.entitlement,
            provider_cycle_id="changed-amount-refund-cycle",
            provider_capture_id="capture-changed-amount",
            status=SubscriptionCycleStatus.PAID,
            amount_eur=Decimal("49.90"),
        )
        self.client.fail_refund = True
        with self.assertRaises(PaymentGatewayError):
            request_subscription_cycle_refund(
                cycle,
                amount=Decimal("15.00"),
                actor=self.staff,
                reason="First attempt",
                client=self.client,
            )
        cycle.refresh_from_db()

        with self.assertRaisesMessage(PaymentGatewayError, "originally requested amount"):
            request_subscription_cycle_refund(
                cycle,
                amount=Decimal("10.00"),
                actor=self.staff,
                reason="Changed retry",
                client=self.client,
            )

        self.assertEqual(len(self.client.refund_requests), 1)

    def test_pending_refund_is_reconciled_when_the_webhook_is_missing(self):
        cycle = SubscriptionCycle.objects.create(
            entitlement=self.entitlement,
            provider_cycle_id="missed-refund-webhook-cycle",
            provider_capture_id="capture-missed-webhook",
            status=SubscriptionCycleStatus.PAID,
            amount_eur=Decimal("49.90"),
        )
        requested = request_subscription_cycle_refund(
            cycle,
            amount=Decimal("20.00"),
            actor=self.staff,
            reason="Customer refund",
            client=self.client,
        )
        self.client.refund = {
            "id": "refund-1",
            "status": "success",
            "transaction_key": requested.refund_reference,
            "value": "20.00",
        }

        with patch(
            "activities.services.subscriptions.issue_activity_credit_note",
            return_value="credit-note-1",
        ) as issue_credit_note:
            result = reconcile_subscription_cycle_refund(requested, client=self.client)

        self.assertEqual(result.refund_status, RefundStatus.REFUNDED)
        issue_credit_note.assert_called_once()

    @patch("activities.services.subscriptions.issue_activity_credit_note")
    def test_failed_refund_confirmation_is_persisted_for_automatic_retry(
        self,
        issue_credit_note,
    ):
        cycle = SubscriptionCycle.objects.create(
            entitlement=self.entitlement,
            provider_cycle_id="failed-provider-refund-cycle",
            provider_capture_id="capture-failed-provider-refund",
            status=SubscriptionCycleStatus.PAID,
            amount_eur=Decimal("49.90"),
        )
        requested = request_subscription_cycle_refund(
            cycle,
            amount=Decimal("20.00"),
            actor=self.staff,
            reason="Customer refund",
            client=self.client,
        )
        self.client.refund = {
            "id": "refund-1",
            "status": "failed",
            "transaction_key": requested.refund_reference,
            "value": "20.00",
        }

        result = confirm_subscription_cycle_refund(
            requested,
            provider_refund_id="refund-1",
            client=self.client,
        )

        self.assertEqual(result.refund_status, RefundStatus.FAILED)
        issue_credit_note.assert_not_called()

    @patch("activities.services.subscriptions.issue_activity_document")
    def test_document_retry_skips_records_without_confirmed_captures(self, issue_document):
        pack_offering = create_offering(
            mode=OfferingMode.PACK,
            remote_id="unpaid-manual-retry-pack",
        )
        unpaid_pack = pack_offering.entitlements.create(
            customer=self.customer,
            pet=self.pet,
            status=EntitlementStatus.ACTIVE,
            item_name_snapshot=pack_offering.catalog_item.name,
            unit_price_eur_snapshot=pack_offering.price_eur,
            merchant_reference="unpaid-manual-retry-pack",
        )
        SubscriptionCycle.objects.create(
            entitlement=self.entitlement,
            provider_cycle_id="manual-retry-cycle-without-capture",
            status=SubscriptionCycleStatus.PAID,
            amount_eur=Decimal("49.90"),
        )

        pack_count = retry_subscription_documents(
            unpaid_pack,
            actor=self.staff,
            reason="Verify missing pack receipt",
        )
        subscription_count = retry_subscription_documents(
            self.entitlement,
            actor=self.staff,
            reason="Verify missing subscription receipt",
        )

        self.assertEqual(pack_count, 0)
        self.assertEqual(subscription_count, 0)
        issue_document.assert_not_called()
