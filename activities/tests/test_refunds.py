from datetime import timedelta
from decimal import Decimal
from io import StringIO
from unittest.mock import patch
from uuid import uuid4

from django.core.management import call_command
from django.db.models.deletion import ProtectedError
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from activities.models import (
    CreditLedgerEntry,
    EntitlementRefund,
    EntitlementStatus,
    LedgerReason,
    OfferingMode,
    RefundStatus,
    ReservationStatus,
    ServiceFulfilment,
    ServiceFulfilmentStatus,
)
from activities.services import refunds as refund_service
from activities.services.billing import process_activity_notification
from activities.services.refunds import (
    confirm_entitlement_refund,
    request_entitlement_refund,
    retry_entitlement_refund_request,
)
from activities.services.reservations import (
    cancel_activity_session,
    cancel_reservation,
    reserve_session,
)
from activities.tests.factories import create_offering, create_session
from catalog.models import CatalogWorkflow
from hotel.models import BookingDocumentStatus
from hotel.services.payments import (
    REFUND_REQUEST_REJECTED,
    PaymentGatewayError,
    PaymentGatewayRejected,
    PaymentGatewayUnavailable,
)
from hotel.tests.factories import create_account, create_pet


class FakeRefundClient:
    def __init__(self):
        self.requests = []
        self.refund = None
        self.fail_requests = False
        self.capture = None
        self.entitlements = {}

    def create_refund(self, provider_capture_id, *, amount, reference):
        self.requests.append((provider_capture_id, amount, reference))
        if self.fail_requests:
            raise PaymentGatewayRejected("provider rejected the submission")
        return {"id": "provider-refund-1"}

    def get_refund(self, provider_refund_id):
        return self.refund

    def get_capture(self, provider_capture_id):
        if self.capture is not None:
            return self.capture
        entitlement = self.entitlements[provider_capture_id]
        return {
            "id": provider_capture_id,
            "payment_id": entitlement.provider_payment_id,
            "payment_type": "single",
            "transaction_key": entitlement.merchant_reference,
            "value": str(entitlement.total_price_eur),
            "status": "success",
        }


class EntitlementRefundTests(TestCase):
    def setUp(self):
        self.staff = create_account(username="refund-manager", staff=True).user
        self.customer = create_account(username="refund-customer")
        self.pet = create_pet(self.customer)
        self.offering = create_offering(
            mode=OfferingMode.PACK,
            workflow=CatalogWorkflow.FLEXIBLE,
            remote_id="refundable-flexible-pack",
        )
        self.client = FakeRefundClient()

    def create_entitlement(self, **overrides):
        values = {
            "customer": self.customer,
            "pet": self.pet,
            "status": EntitlementStatus.ACTIVE,
            "item_name_snapshot": self.offering.catalog_item.name,
            "unit_price_eur_snapshot": self.offering.price_eur,
            "merchant_reference": "refundable-purchase",
            "provider_payment_id": "payment-1",
            "provider_capture_id": "capture-1",
            "paid_at": timezone.now(),
            "toconline_sale_document_id": "original-receipt-1",
            "document_status": BookingDocumentStatus.ISSUED,
        }
        values.update(overrides)
        entitlement = self.offering.entitlements.create(**values)
        self.client.entitlements[entitlement.provider_capture_id] = entitlement
        return entitlement

    def request_refund(self, entitlement, *, amount="10.00", revoke=False):
        return request_entitlement_refund(
            entitlement,
            amount=Decimal(amount),
            actor=self.staff,
            reason="Customer-care refund",
            revoke_remaining_access=revoke,
            client=self.client,
        )

    def test_purchase_refund_and_access_reasons_have_distinct_labels_and_help(self):
        entitlement = self.create_entitlement()
        client = Client()
        client.force_login(self.staff)
        purchase_url = reverse("backoffice:entitlement_detail", args=(entitlement.pk,))
        page = client.get(purchase_url, HTTP_ACCEPT_LANGUAGE="en")

        for field_id in ("id_reason", "id_purchase_refund_reason"):
            self.assertContains(page, f'id="{field_id}"', count=1)
            self.assertContains(page, f'for="{field_id}"', count=1)
            self.assertContains(page, f'id="{field_id}_helptext"', count=1)
            self.assertContains(page, f'aria-describedby="{field_id}_helptext"', count=1)
        self.assertContains(page, 'name="reason"', count=2)

        refund = client.post(
            reverse("backoffice:entitlement_refund", args=(entitlement.pk,)),
            {"amount": "10.00", "request_token": str(uuid4()), "reason": ""},
            follow=True,
            HTTP_ACCEPT_LANGUAGE="en",
        )
        self.assertRedirects(refund, purchase_url)
        self.assertContains(refund, "This field is required.")
        access = client.post(
            reverse("backoffice:entitlement_access", args=(entitlement.pk,)),
            {"action": "block", "reason": ""},
            follow=True,
            HTTP_ACCEPT_LANGUAGE="en",
        )
        self.assertRedirects(access, purchase_url)
        self.assertContains(access, "Choose an access action and provide a reason.")
        entitlement.refresh_from_db()
        self.assertIsNone(entitlement.access_blocked_at)
        self.assertFalse(entitlement.refunds.exists())

    def provider_confirms(self, refund, *, amount=None):
        self.client.refund = {
            "id": refund.provider_refund_id,
            "status": "success",
            "transaction_key": refund.refund_reference,
            "value": amount or str(refund.amount_eur),
        }

    def create_scheduled_pack(self):
        self.offering = create_offering(remote_id="refundable-scheduled-pack")
        entitlement = self.create_entitlement(
            current_period_end=timezone.now() + timedelta(days=30),
        )
        CreditLedgerEntry.objects.create(
            entitlement=entitlement,
            delta=5,
            reason=LedgerReason.PURCHASE,
            idempotency_key="scheduled-pack-refund-test",
        )
        return entitlement

    def reserve(self, entitlement, *, days, capacity=8):
        session = create_session(
            catalog_type=entitlement.offering.catalog_type,
            starts_in_days=days,
            capacity=capacity,
        )
        return reserve_session(entitlement=entitlement, session=session, actor=self.customer.user)

    @patch("activities.services.refunds.issue_entitlement_refund_credit_note")
    def test_confirmed_revocation_releases_future_slots_and_records_paid_extra_follow_up(
        self,
        issue_credit_note,
    ):
        entitlement = self.create_scheduled_pack()
        future = self.reserve(entitlement, days=3, capacity=2)
        in_progress = self.reserve(entitlement, days=4)
        past = self.reserve(entitlement, days=5)
        now = timezone.now()
        in_progress.session.starts_at = now - timedelta(minutes=5)
        in_progress.session.save(update_fields=("starts_at",))
        past.session.starts_at = now - timedelta(days=2)
        past.session.ends_at = now - timedelta(days=1)
        past.session.save(update_fields=("starts_at", "ends_at"))
        other_pack = self.create_entitlement(
            pet=create_pet(self.customer, name="Nero"),
            merchant_reference="unrelated-purchase",
            provider_payment_id="unrelated-payment",
            provider_capture_id="unrelated-capture",
            current_period_end=now + timedelta(days=30),
        )
        CreditLedgerEntry.objects.create(
            entitlement=other_pack,
            delta=2,
            reason=LedgerReason.PURCHASE,
            idempotency_key="unrelated-pack-refund-test",
        )
        other_reservation = reserve_session(
            entitlement=other_pack,
            session=future.session,
            actor=self.customer.user,
        )
        self.assertEqual(future.session.available_places, 0)

        offering = create_offering(
            mode=OfferingMode.ONE_OFF,
            workflow=CatalogWorkflow.FLEXIBLE,
            remote_id="independently-paid-extra",
        )
        extra = offering.entitlements.create(
            customer=self.customer,
            pet=self.pet,
            item_name_snapshot=offering.catalog_item.name,
            unit_price_eur_snapshot=offering.price_eur,
            merchant_reference="paid-extra",
            source_activity_reservation=future,
            status=EntitlementStatus.ACTIVE,
            paid_at=now,
            provider_capture_id="paid-extra-capture",
        )
        fulfilment = ServiceFulfilment.objects.create(
            entitlement=extra, pet=self.pet, status=ServiceFulfilmentStatus.REQUESTED
        )

        staff_browser = Client()
        staff_browser.force_login(self.staff)
        detail_url = reverse("backoffice:entitlement_detail", args=(entitlement.pk,))
        detail = staff_browser.get(detail_url)
        self.assertContains(detail, "Cancel future session reservations")
        review = staff_browser.post(
            reverse("backoffice:entitlement_refund", args=(entitlement.pk,)),
            {
                "request_token": str(detail.context["refund_form"].initial["request_token"]),
                "amount": "49.90",
                "reason": "Private financial reason",
                "revoke_remaining_access": "on",
                "action": "review",
            },
        )
        self.assertContains(review, "Future session reservations currently affected")
        self.assertEqual(review.context["future_reservation_count"], 1)
        refund = request_entitlement_refund(
            entitlement,
            amount=Decimal("49.90"),
            actor=self.staff,
            reason="Private financial reason",
            revoke_remaining_access=True,
            client=self.client,
        )
        future.refresh_from_db()
        self.assertEqual(future.status, ReservationStatus.BOOKED)
        self.provider_confirms(refund)
        for _attempt in range(2):
            confirm_entitlement_refund(
                refund, provider_refund_id=refund.provider_refund_id, client=self.client
            )

        entitlement.refresh_from_db()
        future.refresh_from_db()
        self.assertEqual(entitlement.status, EntitlementStatus.CANCELLED)
        self.assertEqual(entitlement.credit_balance, 0)
        self.assertEqual(future.status, ReservationStatus.CANCELLED)
        self.assertIsNotNone(future.cancelled_at)
        self.assertEqual(future.session.available_places, 1)
        self.assertNotIn("Private financial reason", future.cancellation_reason)
        event = future.events.get(to_status=ReservationStatus.CANCELLED)
        self.assertEqual(event.actor_id, self.staff.pk)
        self.assertEqual(event.note, future.cancellation_reason)
        _, credit_returned = cancel_reservation(future, actor=self.customer.user)
        self.assertFalse(credit_returned)
        self.assertEqual(entitlement.credit_balance, 0)
        self.assertFalse(
            entitlement.credit_entries.filter(reason=LedgerReason.CANCELLATION).exists()
        )
        issue_credit_note.assert_called_once()

        for untouched in (in_progress, past, other_reservation):
            untouched.refresh_from_db()
            self.assertEqual(untouched.status, ReservationStatus.BOOKED)
        extra.refresh_from_db()
        fulfilment.refresh_from_db()
        self.assertEqual(extra.status, EntitlementStatus.ACTIVE)
        self.assertEqual(fulfilment.status, ServiceFulfilmentStatus.REQUESTED)
        self.assertFalse(extra.refunds.exists())
        staff_view = staff_browser.get(detail_url)
        self.assertContains(staff_view, "Review the separately purchased extras")
        self.assertContains(staff_view, reverse("backoffice:entitlement_detail", args=(extra.pk,)))
        tutor = Client()
        tutor.force_login(self.customer.user)
        self.assertNotContains(tutor.get(reverse("activities:portal")), "Private financial reason")

    @patch("activities.services.refunds.issue_entitlement_refund_credit_note")
    def test_confirmation_does_not_duplicate_a_session_cancellation_that_wins_the_race(self, issue):
        entitlement = self.create_scheduled_pack()
        reservation = self.reserve(entitlement, days=3)
        refund = self.request_refund(entitlement, revoke=True)
        self.provider_confirms(refund)

        def verify_after_session_cancel(_provider_id):
            cancel_activity_session(reservation.session, actor=self.staff, reason="Session closure")
            return self.client.refund

        with patch.object(self.client, "get_refund", side_effect=verify_after_session_cancel):
            confirm_entitlement_refund(
                refund, provider_refund_id=refund.provider_refund_id, client=self.client
            )

        reservation.refresh_from_db()
        entitlement.refresh_from_db()
        self.assertEqual(reservation.status, ReservationStatus.CANCELLED)
        self.assertEqual(reservation.cancellation_reason, "Session closure")
        self.assertEqual(
            reservation.events.filter(to_status=ReservationStatus.CANCELLED).count(), 1
        )
        self.assertEqual(entitlement.credit_balance, 0)
        issue.assert_called_once()

    @patch("activities.services.refunds.issue_entitlement_refund_credit_note")
    def test_confirmation_retries_local_locks_if_a_new_session_is_booked(self, issue):
        entitlement = self.create_scheduled_pack()
        first = self.reserve(entitlement, days=3)
        refund = self.request_refund(entitlement, revoke=True)
        self.provider_confirms(refund)
        newly_booked = []
        discovered_session_ids = []
        original_read = refund_service._revocation_session_ids

        def reserve_after_first_read(current_refund):
            session_ids = original_read(current_refund)
            discovered_session_ids.append(session_ids)
            if not newly_booked:
                # The booking enters before the refund opens its lock transaction.
                newly_booked.append(self.reserve(entitlement, days=4))
            return session_ids

        with (
            patch.object(
                refund_service, "_revocation_session_ids", side_effect=reserve_after_first_read
            ),
            patch.object(self.client, "get_refund", wraps=self.client.get_refund) as verify,
        ):
            confirm_entitlement_refund(
                refund, provider_refund_id=refund.provider_refund_id, client=self.client
            )

        verify.assert_called_once_with(refund.provider_refund_id)
        issue.assert_called_once()
        second = newly_booked[0]
        self.assertEqual(
            discovered_session_ids, [{first.session_id}, {first.session_id, second.session_id}]
        )
        for reservation in (first, second):
            reservation.refresh_from_db()
            self.assertEqual(reservation.status, ReservationStatus.CANCELLED)
            self.assertEqual(
                reservation.events.filter(to_status=ReservationStatus.CANCELLED).count(), 1
            )
        self.assertEqual(entitlement.credit_balance, 0)

    @patch("activities.services.refunds.issue_entitlement_refund_credit_note")
    def test_confirmed_refund_without_revocation_preserves_booked_sessions(self, issue):
        entitlement = self.create_scheduled_pack()
        reservation = self.reserve(entitlement, days=3)
        refund = self.request_refund(entitlement)
        self.provider_confirms(refund)

        confirm_entitlement_refund(
            refund, provider_refund_id=refund.provider_refund_id, client=self.client
        )

        reservation.refresh_from_db()
        entitlement.refresh_from_db()
        self.assertEqual(reservation.status, ReservationStatus.BOOKED)
        self.assertEqual(entitlement.status, EntitlementStatus.ACTIVE)
        self.assertEqual(entitlement.credit_balance, 4)
        issue.assert_called_once()

    def test_uncaptured_purchase_cannot_be_refunded(self):
        entitlement = self.create_entitlement(
            merchant_reference="uncaptured-purchase",
            provider_capture_id="",
            paid_at=None,
            toconline_sale_document_id="",
        )

        with self.assertRaisesMessage(PaymentGatewayError, "no confirmed payment capture"):
            self.request_refund(entitlement)

        self.assertFalse(EntitlementRefund.objects.exists())

    @patch("activities.services.refunds.issue_entitlement_refund_credit_note")
    @patch("activities.services.refunds.EasypayClient")
    def test_staff_refund_replay_after_provider_confirmation_reuses_the_original_request(
        self,
        easypay,
        issue_credit_note,
    ):
        entitlement = self.create_entitlement()
        easypay.return_value = self.client
        browser = Client()
        browser.force_login(self.staff)
        detail_url = reverse("backoffice:entitlement_detail", args=(entitlement.pk,))
        refund_url = reverse("backoffice:entitlement_refund", args=(entitlement.pk,))

        def review_refund():
            token = browser.get(detail_url).context["refund_form"].initial["request_token"]
            values = {
                "request_token": str(token),
                "amount": "10.00",
                "reason": "Partial goodwill refund",
                "revoke_remaining_access": "on",
            }
            response = browser.post(refund_url, {**values, "action": "review"})
            self.assertContains(response, "10.00")
            self.assertContains(response, "This applies even to a partial refund.")
            return {
                **values,
                "action": "confirm",
                "review_signature": response.context["review_signature"],
            }

        confirmation = review_refund()
        submit = self.client.create_refund

        def again_before_response(capture_id, *, amount, reference):
            replay = browser.post(refund_url, confirmation)
            self.assertRedirects(replay, detail_url)
            return submit(capture_id, amount=amount, reference=reference)

        with patch.object(
            self.client, "create_refund", side_effect=again_before_response
        ) as provider:
            self.assertRedirects(browser.post(refund_url, confirmation), detail_url)
            refund = entitlement.refunds.get()
            self.provider_confirms(refund)
            confirm_entitlement_refund(
                refund, provider_refund_id=refund.provider_refund_id, client=self.client
            )
            self.assertRedirects(browser.post(refund_url, confirmation), detail_url)
            provider.assert_called_once()

        self.assertEqual(entitlement.refunds.count(), 1)
        self.assertEqual(browser.get(detail_url).context["refundable_balance"], Decimal("39.90"))
        issue_credit_note.assert_called_once()
        self.assertRedirects(browser.post(refund_url, review_refund()), detail_url)
        self.assertEqual(entitlement.refunds.count(), 2)

    def test_fiscal_refund_intent_rejects_changes_to_amount_reason_actor_or_revocation(self):
        entitlement = self.create_entitlement()
        request = dict(
            amount="10.00",
            reason="Original refund",
            actor=self.staff,
            request_token=uuid4(),
            revoke_remaining_access=False,
            client=self.client,
        )
        request_entitlement_refund(entitlement, **request)
        other_staff = create_account(username="second-refund-operator", staff=True).user
        for field, value in (
            ("amount", "9.00"),
            ("reason", "Different reason"),
            ("actor", other_staff),
            ("revoke_remaining_access", True),
        ):
            with self.subTest(field=field), self.assertRaises(PaymentGatewayError):
                request_entitlement_refund(entitlement, **{**request, field: value})
        self.assertEqual(len(self.client.requests), 1)

    def test_staff_refundable_balance_includes_failed_requests_and_offers_recovery(self):
        entitlement = self.create_entitlement()
        self.client.fail_requests = True
        with self.assertRaises(PaymentGatewayRejected):
            self.request_refund(entitlement, amount="10.00")
        browser = Client()
        browser.force_login(self.staff)

        detail = browser.get(reverse("backoffice:entitlement_detail", args=(entitlement.pk,)))

        self.assertEqual(detail.context["refundable_balance"], Decimal("39.90"))
        self.assertContains(detail, "Check or recover this refund")

    def test_external_partial_refund_blocks_further_refund_before_sending(self):
        entitlement = self.create_entitlement()
        self.client.capture = self.client.get_capture(entitlement.provider_capture_id)
        self.client.capture["refunds"] = [
            {
                "id": "external-refund",
                "status": "success",
                "transaction_key": "external-ref",
                "value": "4.59",
            },
        ]

        with self.assertRaisesMessage(PaymentGatewayError, "refund that needs review"):
            self.request_refund(entitlement, amount=str(entitlement.total_price_eur))

        self.assertEqual(self.client.requests, [])
        refund = entitlement.refunds.get()
        self.assertEqual(refund.status, RefundStatus.FAILED)
        self.assertIsNone(refund.provider_submission_started_at)
        evidence = entitlement.payment_events.get().details
        self.assertEqual(evidence["refund_ids"], ["external-refund"])
        self.assertEqual(evidence["refunded_amount_eur"], "4.59")
        self.assertTrue(evidence["requires_fiscal_review"])

    @patch("activities.services.refunds.issue_entitlement_refund_credit_note")
    def test_known_confirmed_partial_refund_allows_refund_of_the_remaining_balance(self, issue):
        entitlement = self.create_entitlement()
        first = self.request_refund(entitlement)
        self.provider_confirms(first)
        confirm_entitlement_refund(
            first, provider_refund_id=first.provider_refund_id, client=self.client
        )
        self.client.capture = self.client.get_capture(entitlement.provider_capture_id)
        self.client.capture["refunds"] = [self.client.refund]

        self.request_refund(entitlement, amount="39.90")

        self.assertEqual(
            [request[1] for request in self.client.requests], [Decimal("10.00"), Decimal("39.90")]
        )
        self.assertFalse(
            entitlement.payment_events.filter(details__external_refund_review=True).exists()
        )
        issue.assert_called_once()

    @patch("activities.services.refunds.EasypayClient")
    def test_definitive_purchase_refund_rejection_requires_confirmed_staff_retry(self, gateway):
        gateway.return_value = self.client
        browser = Client()
        browser.force_login(self.staff)
        for mode in (OfferingMode.PACK, OfferingMode.ONE_OFF):
            with self.subTest(mode=mode):
                self.offering = create_offering(mode=mode, remote_id=f"rejected-refund-{mode}")
                entitlement = self.create_entitlement(merchant_reference=f"rejected-refund-{mode}")
                self.client.fail_requests = True
                initial_post_count = len(self.client.requests)
                with self.assertRaises(PaymentGatewayRejected):
                    self.request_refund(entitlement)
                refund = entitlement.refunds.get()
                self.assertEqual(refund.provider_error, REFUND_REQUEST_REJECTED)
                self.assertTrue(refund.refund_requires_manual_retry)
                initial_events = entitlement.management_events.count()

                for _run in range(2):
                    call_command("maintain_activities", payment_batch_size=0, stdout=StringIO())
                retry_entitlement_refund_request(
                    refund, actor=self.customer.user, client=self.client
                )
                self.assertEqual(len(self.client.requests), initial_post_count + 1)
                self.assertEqual(entitlement.management_events.count(), initial_events)

                url = reverse("backoffice:entitlement_refund", args=(entitlement.pk,))
                detail_url = reverse("backoffice:entitlement_detail", args=(entitlement.pk,))
                self.assertContains(browser.get(detail_url), "This refund requires manual review.")
                retry_data = {"action": "confirm_retry", "refund_id": refund.pk}
                review = browser.post(url, retry_data)
                self.assertContains(review, refund.refund_reference)
                self.assertContains(review, "10.00")
                self.assertEqual(len(self.client.requests), initial_post_count + 1)

                retry_data["review_signature"] = review.context["review_signature"]
                self.assertRedirects(browser.post(url, retry_data), detail_url)
                self.assertEqual(len(self.client.requests), initial_post_count + 2)
                stale_confirmation = browser.post(url, retry_data)
                self.assertContains(stale_confirmation, "Confirm refund retry")
                self.assertEqual(len(self.client.requests), initial_post_count + 2)

                self.client.fail_requests = False
                retry_data["review_signature"] = stale_confirmation.context["review_signature"]
                for _attempt in range(2):
                    self.assertRedirects(browser.post(url, retry_data), detail_url)
                self.assertEqual(len(self.client.requests), initial_post_count + 3)
                self.assertEqual(
                    self.client.requests[-1],
                    (entitlement.provider_capture_id, Decimal("10.00"), refund.refund_reference),
                )
                self.assertEqual(entitlement.refunds.count(), 1)
                refund.refresh_from_db()
                self.provider_confirms(refund)
                self.client.refund["status"] = "pending"

    def test_pending_and_confirmed_partial_refunds_reserve_the_exact_balance(self):
        entitlement = self.create_entitlement()

        first = self.request_refund(entitlement, amount="20.00")
        second = self.request_refund(entitlement, amount="29.90")

        self.assertEqual(first.status, RefundStatus.PENDING)
        self.assertEqual(second.status, RefundStatus.PENDING)
        with self.assertRaisesMessage(PaymentGatewayError, "exceeds the refundable balance"):
            self.request_refund(entitlement, amount="0.01")

    def test_failed_provider_request_can_retry_with_the_same_reference(self):
        entitlement = self.create_entitlement()
        self.client.fail_requests = True

        with self.assertRaises(PaymentGatewayError):
            self.request_refund(entitlement, amount="12.50")

        refund = EntitlementRefund.objects.get()
        original_reference = refund.refund_reference
        self.assertEqual(refund.status, RefundStatus.FAILED)

        self.client.fail_requests = False
        retried = retry_entitlement_refund_request(
            refund,
            actor=self.staff,
            client=self.client,
        )

        self.assertEqual(retried.status, RefundStatus.PENDING)
        self.assertEqual(retried.refund_reference, original_reference)
        self.assertEqual(
            [request[2] for request in self.client.requests],
            [original_reference, original_reference],
        )

    def test_recoverable_refund_failure_keeps_its_share_of_the_balance_reserved(self):
        entitlement = self.create_entitlement()
        self.client.fail_requests = True
        with self.assertRaises(PaymentGatewayError):
            self.request_refund(entitlement, amount="30.00")

        self.client.fail_requests = False
        self.request_refund(entitlement, amount="19.90")
        with self.assertRaisesMessage(PaymentGatewayError, "exceeds the refundable balance"):
            self.request_refund(entitlement, amount="0.01")

    def test_ambiguous_pack_refund_recovers_once_by_verified_capture_and_reference(self):
        entitlement = self.create_entitlement()
        submit = self.client.create_refund

        def reentrant(capture_id, *, amount, reference):
            held = self.request_refund(entitlement, amount=amount)
            self.assertEqual(held.refund_reference, reference)
            self.assertEqual(held.provider_refund_id, "")
            submit(capture_id, amount=amount, reference=reference)
            raise PaymentGatewayUnavailable("timeout")

        with patch.object(self.client, "create_refund", side_effect=reentrant) as provider:
            with self.assertRaises(PaymentGatewayUnavailable):
                self.request_refund(entitlement)
            refund = entitlement.refunds.get()
            self.client.capture = {
                "id": "capture-1",
                "payment_id": "payment-1",
                "payment_type": "single",
                "transaction_key": entitlement.merchant_reference,
                "value": "49.90",
                "status": "success",
                "refunds": [],
            }
            with self.assertRaises(PaymentGatewayUnavailable):
                retry_entitlement_refund_request(refund, client=self.client)
            self.client.capture["refunds"] = [None]
            with self.assertRaises(PaymentGatewayUnavailable):
                retry_entitlement_refund_request(refund, client=self.client)
            self.client.capture["refunds"] = [
                {
                    "id": "existing-refund",
                    "status": "pending",
                    "transaction_key": refund.refund_reference,
                    "value": "11.00",
                }
            ]
            with self.assertRaises(PaymentGatewayUnavailable):
                retry_entitlement_refund_request(refund, client=self.client)
            self.client.capture["refunds"][0]["value"] = "10.00"
            recovered = retry_entitlement_refund_request(refund, client=self.client)

        self.assertEqual(recovered.provider_refund_id, "existing-refund")
        self.assertEqual(recovered.status, RefundStatus.PENDING)
        provider.assert_called_once()
        self.assertEqual(entitlement.refunds.count(), 1)

    @patch("activities.services.refunds.issue_entitlement_refund_credit_note")
    def test_refund_webhook_recovers_pending_redelivery_without_reopening_confirmed_refund(
        self, issue_credit_note
    ):
        refund = self.request_refund(self.create_entitlement())
        self.provider_confirms(refund)
        payload = {
            "id": refund.provider_refund_id,
            "key": refund.refund_reference,
            "type": "refund",
            "status": "success",
        }
        self.client.refund["status"] = "pending"
        process_activity_notification(payload, client=self.client)
        self.client.refund["status"] = "success"
        process_activity_notification(payload, client=self.client)
        self.client.refund["status"] = "failed"
        process_activity_notification({**payload, "status": "failed"}, client=self.client)

        refund.refresh_from_db()
        self.assertEqual(refund.status, RefundStatus.REFUNDED)
        self.assertIsNotNone(refund.refunded_at)
        issue_credit_note.assert_called_once()

    def test_refund_rejects_mismatched_response_id_capture_and_currency(self):
        refund = self.request_refund(self.create_entitlement())
        for field, value, error in (
            ("id", "another-refund-id", "provider identifier"),
            ("capture", {"id": "another-capture"}, "capture identifier"),
            ("currency", "USD", "refund currency"),
        ):
            with self.subTest(field=field):
                self.provider_confirms(refund)
                self.client.refund[field] = value
                with self.assertRaisesMessage(PaymentGatewayError, error):
                    confirm_entitlement_refund(
                        refund, provider_refund_id=refund.provider_refund_id, client=self.client
                    )

        refund.refresh_from_db()
        self.assertEqual(refund.status, RefundStatus.PENDING)

    def test_pending_refund_without_provider_id_is_resubmitted_idempotently(self):
        entitlement = self.create_entitlement()
        refund = EntitlementRefund.objects.create(
            entitlement=entitlement,
            amount_eur=Decimal("12.50"),
            status=RefundStatus.PENDING,
            reason="Recover interrupted request",
            refund_reference="purchase-refund-recovery-reference",
            requested_by=self.staff,
        )

        result = retry_entitlement_refund_request(
            refund,
            actor=self.staff,
            client=self.client,
        )

        self.assertEqual(
            self.client.requests,
            [
                (
                    "capture-1",
                    Decimal("12.50"),
                    "purchase-refund-recovery-reference",
                )
            ],
        )
        self.assertEqual(result.provider_refund_id, "provider-refund-1")

    def test_confirmation_rejects_a_mismatched_provider_identity(self):
        refund = self.request_refund(self.create_entitlement())
        self.client.refund = {
            "status": "success",
            "transaction_key": "another-refund",
            "value": "10.00",
        }

        with self.assertRaisesMessage(PaymentGatewayError, "reference does not match"):
            confirm_entitlement_refund(
                refund,
                provider_refund_id=refund.provider_refund_id,
                client=self.client,
            )

        refund.refresh_from_db()
        self.assertEqual(refund.status, RefundStatus.PENDING)

    def test_confirmed_refund_can_revoke_unused_access_without_rewriting_sale(self):
        entitlement = self.create_entitlement()
        CreditLedgerEntry.objects.create(
            entitlement=entitlement,
            delta=5,
            reason=LedgerReason.PURCHASE,
            idempotency_key="refundable-pack-purchase",
        )
        fulfilment = ServiceFulfilment.objects.create(
            entitlement=entitlement,
            pet=self.pet,
            status=ServiceFulfilmentStatus.REQUESTED,
            consumes_entitlement_use=True,
        )
        refund = self.request_refund(entitlement, amount="20.00", revoke=True)
        self.provider_confirms(refund)

        with patch(
            "activities.services.refunds.issue_entitlement_refund_credit_note",
            return_value="credit-note-1",
        ) as issue_credit_note:
            confirmed = confirm_entitlement_refund(
                refund,
                provider_refund_id=refund.provider_refund_id,
                client=self.client,
            )

        confirmed.refresh_from_db()
        entitlement.refresh_from_db()
        fulfilment.refresh_from_db()
        self.assertEqual(confirmed.status, RefundStatus.REFUNDED)
        self.assertEqual(entitlement.status, EntitlementStatus.CANCELLED)
        self.assertFalse(entitlement.has_access)
        self.assertEqual(entitlement.credit_balance, 0)
        self.assertEqual(fulfilment.status, ServiceFulfilmentStatus.CANCELLED)
        self.assertEqual(entitlement.toconline_sale_document_id, "original-receipt-1")
        issue_credit_note.assert_called_once_with(confirmed)

    def test_toconline_failure_does_not_undo_a_confirmed_provider_refund(self):
        entitlement = self.create_entitlement()
        refund = self.request_refund(entitlement)
        self.provider_confirms(refund)

        with patch(
            "activities.services.refunds.issue_entitlement_refund_credit_note",
            side_effect=RuntimeError("TOConline offline"),
        ):
            confirmed = confirm_entitlement_refund(
                refund,
                provider_refund_id=refund.provider_refund_id,
                client=self.client,
            )

        confirmed.refresh_from_db()
        entitlement.refresh_from_db()
        self.assertEqual(confirmed.status, RefundStatus.REFUNDED)
        self.assertEqual(confirmed.document_error, "RuntimeError: Fiscal document issuance failed.")
        self.assertEqual(entitlement.toconline_sale_document_id, "original-receipt-1")

    def test_refund_webhook_is_idempotent(self):
        refund = self.request_refund(self.create_entitlement())
        self.provider_confirms(refund)
        payload = {
            "id": refund.provider_refund_id,
            "key": refund.refund_reference,
            "type": "refund",
            "status": "success",
        }

        with patch(
            "activities.services.refunds.issue_entitlement_refund_credit_note",
            return_value="credit-note-1",
        ) as issue_credit_note:
            process_activity_notification(payload, client=self.client)
            process_activity_notification(payload, client=self.client)

        refund.refresh_from_db()
        self.assertEqual(refund.status, RefundStatus.REFUNDED)
        issue_credit_note.assert_called_once()

    def test_refund_history_cannot_be_deleted(self):
        refund = self.request_refund(self.create_entitlement())

        with self.assertRaises(ProtectedError):
            refund.delete()
        with self.assertRaises(ProtectedError):
            EntitlementRefund.objects.filter(pk=refund.pk).delete()
