from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Barrier
from unittest.mock import patch

from django.core.management import call_command
from django.db import connections
from django.db.models.deletion import ProtectedError
from django.test import Client, TestCase, TransactionTestCase, skipUnlessDBFeature
from django.urls import reverse
from django.utils import timezone

from hotel.models import (
    BookingEventType,
    BookingRefund,
    BookingRefundStatus,
    BookingStatus,
    PaymentAttempt,
    PaymentStatus,
)
from hotel.services.payments import (
    PaymentGatewayError,
    PaymentGatewayRejected,
    PaymentGatewayUnavailable,
    process_payment_notification,
    request_refund,
)
from hotel.services.refunds import (
    REFUND_RETRY_REVIEW,
    BookingRefundRetryConflict,
    booking_refund_retry_review,
    confirm_booking_refund,
    refundable_booking_balance,
    request_booking_refund,
    retry_booking_refund_request,
    retry_failed_booking_refund,
    sign_booking_refund_retry_review,
)
from hotel.tests.factories import create_account, create_booking, refund_capture_response
from hotel.tests.fiscal_fixtures import remote_fiscal_document


class FakeRefundClient:
    def __init__(self, payment):
        self.payment = payment
        self.requests = []
        self.refund = None
        self.fail_requests = False

    def create_refund(self, provider_capture_id, *, amount, reference):
        self.requests.append((provider_capture_id, amount, reference))
        if self.fail_requests:
            raise PaymentGatewayError("provider unavailable")
        return {"id": f"provider-refund-{len(self.requests)}"}

    def get_refund(self, provider_refund_id):
        return self.refund

    def get_capture(self, capture_id):
        return refund_capture_response(self.payment, capture_id=capture_id)


class FailedBookingRefundFixture:
    def setUp(self):
        self.staff = create_account(username="retry-refund-staff", staff=True).user
        self.customer = create_account(username="retry-refund-customer")
        self.booking, _ = create_booking(self.customer, status=BookingStatus.PAID)
        self.payment = PaymentAttempt.objects.create(
            booking=self.booking,
            merchant_reference="manual-retry-booking",
            provider_payment_id="payment-retry-booking",
            provider_capture_id="capture-retry-booking",
            amount_eur=self.booking.total_price_eur,
            status=PaymentStatus.PAID,
        )
        self.refund = self.payment.booking_refunds.create(
            status=BookingRefundStatus.FAILED,
            amount_eur=Decimal("4.00"),
            reason="Original reason",
            requested_by=self.staff,
            refund_reference="original-booking-refund",
            provider_refund_id="original-provider-refund",
        )
        self.provider = FakeRefundClient(self.payment)
        self.capture = {
            "id": self.payment.provider_capture_id,
            "payment_id": self.payment.provider_payment_id,
            "transaction_key": self.payment.merchant_reference,
            "value": str(self.payment.amount_eur),
            "currency": "EUR",
            "status": "success",
        }
        self.old_provider_refund = {
            "id": self.refund.provider_refund_id,
            "transaction_key": self.refund.refund_reference,
            "value": "4.00",
            "status": "failed",
            "capture": self.capture.copy(),
        }
        self.capture["refunds"] = [self.old_provider_refund]
        self.provider.refund = self.old_provider_refund
        self.provider.get_capture = lambda _: self.capture
        self.review_token = sign_booking_refund_retry_review(
            booking_refund_retry_review(self.refund, self.staff)
        )
        self.url = reverse("hotel:booking_refund_retry", args=(self.booking.pk, self.refund.pk))

    def retry_refund(self, *, token=None, actor=None):
        return retry_failed_booking_refund(
            self.refund,
            actor=actor or self.staff,
            reason="Verified with the customer",
            review_token=token or self.review_token,
            client=self.provider,
        )

    def new_provider_refund(self, retry, *, provider_id="new-refund", status="success"):
        return {
            "id": provider_id,
            "transaction_key": retry.reference,
            "value": "4.00",
            "status": status,
            "capture": self.old_provider_refund["capture"],
        }

    def webhook(self, record):
        return process_payment_notification(
            {
                "id": record["id"],
                "key": record["transaction_key"],
                "status": record["status"],
                "type": "refund",
            },
            client=self.provider,
        )


class FailedBookingRefundTests(FailedBookingRefundFixture, TestCase):
    @patch("hotel.services.refunds.issue_booking_refund_credit_note")
    def test_staff_reviews_and_resends_one_movement_with_audit_and_no_duplicate_note(self, issue):
        self.client.force_login(self.staff)
        with patch("hotel.services.refunds.EasypayClient", return_value=self.provider):
            review = self.client.get(self.url)
            self.assertContains(review, self.refund.refund_reference)
            self.assertContains(review, self.refund.provider_refund_id)
            self.assertEqual(self.provider.requests, [])
            data = {
                "review_token": review.context["form"]["review_token"].value(),
                "reason": "Approved after review",
            }
            self.assertEqual(self.client.post(self.url, data).status_code, 302)
            self.assertEqual(self.client.post(self.url, data).status_code, 302)

        retry = self.refund.retries.get()
        self.assertEqual((retry.actor, retry.reason), (self.staff, data["reason"]))
        self.assertEqual(retry.reviewed_provider_refund_id, self.refund.provider_refund_id)
        self.assertEqual(
            self.provider.requests, [("capture-retry-booking", Decimal("4"), retry.reference)]
        )
        self.webhook(self.old_provider_refund)
        self.refund.refresh_from_db()
        self.assertEqual(self.refund.status, BookingRefundStatus.PENDING)
        record = self.new_provider_refund(retry, provider_id=retry.provider_refund_id)
        self.provider.refund = record
        self.webhook(record)
        self.webhook(record)
        self.refund.refresh_from_db()
        self.assertEqual(self.refund.provider_refund_id, "original-provider-refund")
        self.assertEqual(self.refund.reason, "Original reason")
        self.assertEqual(self.refund.status, BookingRefundStatus.REFUNDED)
        self.assertEqual(self.payment.booking_refunds.count(), 1)
        self.assertEqual(refundable_booking_balance(self.payment), self.payment.amount_eur - 4)
        issue.assert_called_once_with(self.refund)

    def test_old_refund_that_succeeds_after_retry_is_a_persistent_staff_alert(self):
        result = self.retry_refund()
        self.provider.refund = {**self.old_provider_refund, "status": "success"}
        self.webhook(self.provider.refund)
        self.refund.refresh_from_db()
        self.assertEqual(self.refund.provider_error, REFUND_RETRY_REVIEW)
        self.assertEqual(self.refund.status, BookingRefundStatus.PENDING)
        self.assertEqual(self.refund.retries.count(), 1)
        retry = result.retries.get()
        self.provider.refund = self.new_provider_refund(retry, provider_id=retry.provider_refund_id)
        with patch("hotel.services.refunds.issue_booking_refund_credit_note") as issue:
            self.webhook(self.provider.refund)
        issue.assert_not_called()
        retry.refresh_from_db()
        self.refund.refresh_from_db()
        self.assertEqual(retry.status, BookingRefundStatus.REFUNDED)
        self.assertEqual(self.refund.status, BookingRefundStatus.PENDING)
        self.client.force_login(self.staff)
        detail = self.client.get(reverse("hotel:booking_detail", args=(self.booking.pk,)))
        self.assertContains(detail, "The provider refund records conflict")
        self.assertNotContains(detail, "Review refund retry")

    @patch("hotel.services.refunds.issue_booking_refund_credit_note")
    def test_crash_after_manual_submission_is_recovered_by_lookup_only(self, issue):
        with patch.object(self.provider, "create_refund", side_effect=SystemExit) as submit:
            with self.assertRaises(SystemExit):
                self.retry_refund()
            with self.assertRaisesMessage(PaymentGatewayError, "refund review has changed"):
                self.retry_refund()
        submit.assert_called_once()
        retry = self.refund.retries.get()
        self.assertEqual(retry.provider_refund_id, "")
        self.assertEqual(retry.status, BookingRefundStatus.PENDING)
        record = self.new_provider_refund(retry)
        self.provider.refund = record
        self.capture["refunds"].append(record)
        with patch("hotel.services.refunds.EasypayClient", return_value=self.provider):
            call_command("retry_easypay_refunds")
            call_command("retry_easypay_refunds")
        self.assertEqual(self.provider.requests, [])
        retry.refresh_from_db()
        self.assertEqual(retry.provider_refund_id, "new-refund")
        self.assertEqual(retry.status, BookingRefundStatus.REFUNDED)
        issue.assert_called_once()

    def test_concurrent_reentrant_duplicate_staff_post_is_rejected_before_provider_call(self):
        submit = self.provider.create_refund

        def reenter(*args, **kwargs):
            with self.assertRaisesMessage(PaymentGatewayError, "refund review has changed"):
                self.retry_refund()
            return submit(*args, **kwargs)

        with patch.object(self.provider, "create_refund", side_effect=reenter):
            self.retry_refund()

        self.assertEqual(len(self.provider.requests), 1)
        self.assertEqual(self.refund.retries.count(), 1)

    def test_old_review_cannot_resend_even_if_new_submission_was_rejected_definitively(self):
        with patch.object(self.provider, "create_refund", side_effect=PaymentGatewayRejected):
            with self.assertRaises(PaymentGatewayRejected):
                self.retry_refund()
        self.refund.refresh_from_db()
        self.assertEqual(self.refund.status, BookingRefundStatus.FAILED)
        with self.assertRaisesMessage(PaymentGatewayError, "refund review has changed"):
            self.retry_refund()
        refreshed_review = sign_booking_refund_retry_review(
            booking_refund_retry_review(self.refund, self.staff)
        )
        self.retry_refund(token=refreshed_review)
        self.assertEqual(self.refund.retries.count(), 2)
        self.assertEqual(len(self.provider.requests), 1)

    def test_unknown_existing_provider_refund_blocks_manual_retry(self):
        self.capture["refunds"].append(
            {"id": "another-id", "transaction_key": "unlinked", "status": "pending", "value": "1"}
        )
        with self.assertRaises(BookingRefundRetryConflict):
            self.retry_refund()
        self.refund.refresh_from_db()
        self.assertEqual(self.refund.provider_error, REFUND_RETRY_REVIEW)
        self.assertEqual(self.provider.requests, [])
        self.assertFalse(self.refund.retries.exists())

    @patch("hotel.services.refunds.issue_booking_refund_credit_note")
    def test_refund_that_succeeded_since_review_is_confirmed_without_a_new_request(self, issue):
        self.provider.refund = {**self.old_provider_refund, "status": "success"}
        result = self.retry_refund()
        self.assertEqual(result.status, BookingRefundStatus.REFUNDED)
        self.assertEqual(self.provider.requests, [])
        self.assertFalse(self.refund.retries.exists())
        issue.assert_called_once_with(self.refund)

    @patch("hotel.services.refunds.issue_booking_refund_credit_note")
    def test_verified_webhook_can_confirm_during_provider_submission(self, issue):
        def create_and_notify(capture_id, *, amount, reference):
            retry = self.refund.retries.get(reference=reference)
            record = self.new_provider_refund(retry)
            self.provider.refund = record
            self.webhook(record)
            return {"id": record["id"]}

        with patch.object(self.provider, "create_refund", side_effect=create_and_notify) as submit:
            result = self.retry_refund()
        self.assertEqual(result.status, BookingRefundStatus.REFUNDED)
        self.assertEqual(result.retries.get().provider_refund_id, "new-refund")
        submit.assert_called_once()
        issue.assert_called_once_with(self.refund)

    def test_known_other_partial_refund_does_not_prevent_verified_retry(self):
        other = self.payment.booking_refunds.create(
            status=BookingRefundStatus.REFUNDED,
            amount_eur=Decimal("1.00"),
            reason="Other refund",
            refund_reference="other-refund",
            provider_refund_id="other-provider-refund",
        )
        self.capture["refunds"].append(
            {
                "id": other.provider_refund_id,
                "transaction_key": other.refund_reference,
                "status": "success",
                "value": "1.00",
            }
        )
        self.retry_refund()
        self.assertEqual(len(self.provider.requests), 1)
        self.assertEqual(refundable_booking_balance(self.payment), self.payment.amount_eur - 5)

    def test_customer_and_different_staff_cannot_confirm_review(self):
        self.client.force_login(self.customer.user)
        self.assertEqual(self.client.get(self.url).status_code, 404)
        self.assertEqual(self.client.post(self.url).status_code, 404)
        another_staff = create_account(username="other-refund-staff", staff=True).user
        with self.assertRaisesMessage(PaymentGatewayError, "refund review has changed"):
            self.retry_refund(actor=another_staff)
        self.assertEqual(self.provider.requests, [])

    def test_staff_refund_retry_requires_csrf(self):
        browser = Client(enforce_csrf_checks=True)
        browser.force_login(self.staff)
        response = browser.post(
            self.url, {"review_token": self.review_token, "reason": "Verified manually"}
        )
        self.assertEqual(response.status_code, 403)
        self.assertFalse(self.refund.retries.exists())

    def test_provider_lookup_rejection_leaves_the_review_available(self):
        with patch.object(self.provider, "get_refund", side_effect=PaymentGatewayRejected):
            with self.assertRaises(PaymentGatewayUnavailable):
                self.retry_refund()
        self.assertEqual(self.provider.requests, [])
        self.retry_refund()
        self.assertEqual(len(self.provider.requests), 1)


class FailedBookingRefundConcurrencyTests(FailedBookingRefundFixture, TransactionTestCase):
    @skipUnlessDBFeature("has_select_for_update")
    def test_two_staff_submissions_verified_in_parallel_only_post_once(self):
        together = Barrier(2, timeout=5)

        def get_capture(_):
            together.wait()
            return self.capture

        def worker():
            try:
                refund = BookingRefund.objects.get(pk=self.refund.pk)
                retry_failed_booking_refund(
                    refund,
                    actor=self.staff,
                    reason="Concurrent staff review",
                    review_token=self.review_token,
                    client=self.provider,
                )
                return "submitted"
            except PaymentGatewayError as exc:
                return str(exc)
            finally:
                connections.close_all()

        self.provider.get_capture = get_capture
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: worker(), range(2)))
        self.assertCountEqual(
            results,
            ["submitted", "This refund review has changed. Open it again before confirming."],
        )
        self.assertEqual(self.refund.retries.count(), 1)
        self.assertEqual(len(self.provider.requests), 1)


class BookingRefundServiceTests(TestCase):
    def setUp(self):
        self.staff = create_account(username="booking-refund-staff", staff=True).user
        self.customer = create_account(username="booking-refund-customer")
        self.booking, _ = create_booking(self.customer, status=BookingStatus.PAID)
        self.payment = PaymentAttempt.objects.create(
            booking=self.booking,
            merchant_reference="refundable-booking-payment",
            provider_payment_id="payment-1",
            provider_capture_id="capture-1",
            amount_eur=self.booking.total_price_eur,
            status=PaymentStatus.PAID,
            paid_at=timezone.now(),
        )
        self.provider = FakeRefundClient(self.payment)

    def request_refund(self, amount="10.00", *, reason="Customer-care refund"):
        return request_booking_refund(
            self.payment,
            amount=Decimal(amount),
            actor=self.staff,
            reason=reason,
            client=self.provider,
        )

    def provider_confirms(self, refund, *, status="success", amount=None):
        self.provider.refund = {
            "id": refund.provider_refund_id,
            "status": status,
            "transaction_key": refund.refund_reference,
            "value": amount or str(refund.amount_eur),
        }

    def test_multiple_partial_refunds_reserve_exact_remaining_balance(self):
        first = self.request_refund("5.00")
        second_amount = self.payment.amount_eur - Decimal("5.01")
        second = self.request_refund(str(second_amount))

        self.assertEqual(first.status, BookingRefundStatus.PENDING)
        self.assertEqual(second.status, BookingRefundStatus.PENDING)
        self.assertEqual(refundable_booking_balance(self.payment), Decimal("0.01"))
        with self.assertRaisesMessage(PaymentGatewayError, "exceeds the refundable balance"):
            self.request_refund("0.02")

    def test_refund_requires_a_real_confirmed_capture(self):
        self.payment.provider_capture_id = ""
        self.payment.save(update_fields=("provider_capture_id",))

        with self.assertRaisesMessage(PaymentGatewayError, "capture identifier is unavailable"):
            self.request_refund()

        self.assertFalse(BookingRefund.objects.exists())

    def test_reason_is_required_before_reserving_balance(self):
        with self.assertRaisesMessage(PaymentGatewayError, "reason is required"):
            self.request_refund(reason="")

        self.assertFalse(BookingRefund.objects.exists())

    def test_failed_request_retries_with_original_idempotency_reference(self):
        self.provider.fail_requests = True
        with self.assertRaises(PaymentGatewayError):
            self.request_refund("4.00")
        refund = BookingRefund.objects.get()
        original_reference = refund.refund_reference

        self.provider.fail_requests = False
        retried = retry_booking_refund_request(
            refund,
            actor=self.staff,
            client=self.provider,
        )

        self.assertEqual(retried.status, BookingRefundStatus.PENDING)
        self.assertEqual(retried.refund_reference, original_reference)
        self.assertEqual(
            [request[2] for request in self.provider.requests],
            [original_reference, original_reference],
        )

    def test_failed_and_pending_ledger_refunds_protect_the_legacy_refund_balance(self):
        self.request_refund("5.00")
        self.provider.fail_requests = True
        with self.assertRaises(PaymentGatewayError):
            self.request_refund("4.00")
        self.provider.fail_requests = False
        remaining = self.payment.amount_eur - Decimal("9.00")
        self.assertEqual(refundable_booking_balance(self.payment), remaining)

        with self.assertRaisesMessage(PaymentGatewayError, "exceeds the refundable balance"):
            request_refund(self.payment, remaining + Decimal("0.01"), client=self.provider)
        self.assertEqual(len(self.provider.requests), 2)

        result = request_refund(self.payment, remaining, client=self.provider)
        self.assertEqual(refundable_booking_balance(result), Decimal("0.00"))

    @patch("hotel.services.refunds.issue_booking_refund_credit_note")
    def test_timeout_keeps_the_refund_reserved_and_recovers_without_second_post(
        self, issue_credit_note
    ):
        with patch.object(
            self.provider, "create_refund", side_effect=PaymentGatewayUnavailable
        ) as post:
            with self.assertRaises(PaymentGatewayUnavailable):
                self.request_refund("10.00")
        post.assert_called_once()
        refund = BookingRefund.objects.get()
        self.assertEqual(refund.status, BookingRefundStatus.PENDING)
        self.assertIsNotNone(refund.submission_started_at)
        self.assertEqual(
            refundable_booking_balance(self.payment), self.payment.amount_eur - Decimal("10.00")
        )
        capture = {
            "id": self.payment.provider_capture_id,
            "payment_id": self.payment.provider_payment_id,
            "value": str(self.payment.amount_eur),
            "refunds": [
                {
                    "id": "recovered-refund",
                    "transaction_key": refund.refund_reference,
                    "value": "10.00",
                }
            ],
        }
        self.provider.refund = {
            "id": "recovered-refund",
            "status": "success",
            "value": "10.00",
            "transaction_key": refund.refund_reference,
            "capture": capture,
        }

        with patch.object(self.provider, "get_capture", return_value=capture, create=True):
            result = retry_booking_refund_request(refund, client=self.provider)

        self.assertEqual(result.status, BookingRefundStatus.REFUNDED)
        self.assertEqual(result.provider_refund_id, "recovered-refund")
        self.assertEqual(self.provider.requests, [])
        issue_credit_note.assert_called_once()

    def test_interrupted_pending_request_is_resubmitted_idempotently(self):
        refund = BookingRefund.objects.create(
            payment_attempt=self.payment,
            amount_eur=Decimal("3.00"),
            status=BookingRefundStatus.PENDING,
            reason="Recover interrupted request",
            refund_reference="booking-refund-recovery-reference",
            requested_by=self.staff,
        )

        result = retry_booking_refund_request(
            refund,
            actor=self.staff,
            client=self.provider,
        )

        self.assertEqual(result.provider_refund_id, "provider-refund-1")
        self.assertEqual(
            self.provider.requests,
            [("capture-1", Decimal("3.00"), "booking-refund-recovery-reference")],
        )

    def test_confirmed_refund_preserves_original_payment_and_issues_correction(self):
        refund = self.request_refund("7.50")
        self.provider_confirms(refund)

        with patch(
            "hotel.services.refunds.issue_booking_refund_credit_note",
            return_value="credit-note-1",
        ) as issue_credit_note:
            confirmed = confirm_booking_refund(
                refund,
                provider_refund_id=refund.provider_refund_id,
                client=self.provider,
            )

        confirmed.refresh_from_db()
        self.payment.refresh_from_db()
        self.assertEqual(confirmed.status, BookingRefundStatus.REFUNDED)
        self.assertEqual(self.payment.status, PaymentStatus.PAID)
        self.assertEqual(self.payment.provider_capture_id, "capture-1")
        issue_credit_note.assert_called_once_with(confirmed)
        self.assertTrue(
            self.booking.events.filter(
                event_type=BookingEventType.REFUND_CONFIRMED,
                details__booking_refund_id=confirmed.pk,
            ).exists()
        )

    def test_provider_identity_must_match_before_confirmation(self):
        refund = self.request_refund()
        self.provider.refund = {
            "status": "success",
            "transaction_key": "another-refund",
            "value": str(refund.amount_eur),
        }

        with self.assertRaisesMessage(PaymentGatewayError, "reference does not match"):
            confirm_booking_refund(
                refund,
                provider_refund_id=refund.provider_refund_id,
                client=self.provider,
            )

    @patch("hotel.services.refunds.issue_booking_refund_credit_note")
    def test_provider_cannot_reassign_or_reopen_a_confirmed_refund(self, issue_credit_note):
        refund = self.request_refund()
        self.provider_confirms(refund)
        valid = self.provider.refund.copy()
        for fields in (
            {"id": "wrong-refund-id"},
            {"capture": {"id": "wrong-capture-id"}},
            {"capture": {"id": self.payment.provider_capture_id, "payment_id": "wrong-payment-id"}},
        ):
            with self.subTest(fields=fields):
                self.provider.refund = {**valid, **fields}
                with self.assertRaises(PaymentGatewayError):
                    confirm_booking_refund(
                        refund, provider_refund_id=refund.provider_refund_id, client=self.provider
                    )

        self.provider.refund = valid
        confirmed = confirm_booking_refund(
            refund, provider_refund_id=refund.provider_refund_id, client=self.provider
        )
        self.provider.refund = {**valid, "status": "failed"}
        result = confirm_booking_refund(
            refund, provider_refund_id=refund.provider_refund_id, client=self.provider
        )

        self.assertEqual(result.status, BookingRefundStatus.REFUNDED)
        self.assertEqual(result.refunded_at, confirmed.refunded_at)
        issue_credit_note.assert_called_once()

    def test_commercial_refund_webhook_is_idempotent(self):
        refund = self.request_refund()
        self.provider_confirms(refund)
        payload = {
            "id": refund.provider_refund_id,
            "key": refund.refund_reference,
            "type": "refund",
            "status": "success",
        }

        with patch(
            "hotel.services.refunds.issue_booking_refund_credit_note",
            return_value="credit-note-1",
        ) as issue_credit_note:
            process_payment_notification(payload, client=self.provider)
            process_payment_notification(payload, client=self.provider)

        refund.refresh_from_db()
        self.assertEqual(refund.status, BookingRefundStatus.REFUNDED)
        self.assertEqual(self.payment.events.filter(event_type="booking_refund").count(), 1)
        self.assertEqual(issue_credit_note.call_count, 1)

    def test_financial_refund_record_cannot_be_deleted(self):
        refund = self.request_refund()

        with self.assertRaises(ProtectedError):
            refund.delete()
        with self.assertRaises(ProtectedError):
            BookingRefund.objects.filter(pk=refund.pk).delete()


class BookingRefundViewTests(TestCase):
    def setUp(self):
        self.staff = create_account(username="refund-view-staff", staff=True).user
        self.customer = create_account(username="refund-view-customer")
        self.booking, _ = create_booking(self.customer, status=BookingStatus.PAID)
        self.payment = PaymentAttempt.objects.create(
            booking=self.booking,
            merchant_reference="refund-view-payment",
            provider_capture_id="capture-view",
            amount_eur=self.booking.total_price_eur,
            status=PaymentStatus.PAID,
        )

    def test_customer_cannot_open_staff_refund_form(self):
        self.client.force_login(self.customer.user)

        response = self.client.get(reverse("hotel:booking_refund", args=(self.booking.pk,)))

        self.assertEqual(response.status_code, 404)

    def test_staff_sees_refund_action_and_audited_form(self):
        self.client.force_login(self.staff)

        detail = self.client.get(reverse("hotel:booking_detail", args=(self.booking.pk,)))
        form = self.client.get(reverse("hotel:booking_refund", args=(self.booking.pk,)))

        self.assertContains(detail, "Issue refund")
        self.assertContains(form, "Reason for the refund")
        self.assertContains(form, f'value="{self.booking.total_price_eur}"')

    @patch("hotel.booking_views.request_booking_refund")
    def test_staff_can_request_partial_refund(self, request_refund):
        self.client.force_login(self.staff)
        refund_url = reverse("hotel:booking_refund", args=(self.booking.pk,))
        request_token = self.client.get(refund_url).context["form"]["request_token"].initial

        response = self.client.post(
            refund_url,
            {
                "amount_eur": "5.00",
                "reason": "Complaint resolution",
                "request_token": request_token,
            },
        )

        self.assertRedirects(
            response,
            reverse("hotel:booking_detail", args=(self.booking.pk,)),
        )
        request_refund.assert_called_once_with(
            self.payment,
            amount=Decimal("5.00"),
            actor=self.staff,
            reason="Complaint resolution",
            request_token=request_token,
        )

    @patch("hotel.services.refunds.EasypayClient")
    def test_staff_can_repeat_a_refund_submission_safely_after_timeout(self, gateway):
        self.client.force_login(self.staff)
        refund_url = reverse("hotel:booking_refund", args=(self.booking.pk,))
        detail_url = reverse("hotel:booking_detail", args=(self.booking.pk,))
        request_token = self.client.get(refund_url).context["form"]["request_token"].initial
        data = {
            "amount_eur": "5.00",
            "reason": "Complaint resolution",
            "request_token": request_token,
        }
        provider = gateway.return_value
        provider.get_capture.return_value = refund_capture_response(self.payment)
        provider.create_refund.side_effect = PaymentGatewayUnavailable

        response = self.client.post(refund_url, data, follow=True)
        self.assertRedirects(response, detail_url)
        self.assertContains(response, "The refund was recorded and is awaiting verification")
        self.assertContains(response, "Refund history")
        self.assertEqual(
            response.context["latest_booking_refund"].status, BookingRefundStatus.PENDING
        )
        self.assertRedirects(self.client.post(refund_url, data), detail_url)

        provider.create_refund.assert_called_once()
        self.assertEqual(self.payment.booking_refunds.count(), 1)

        provider.create_refund.side_effect = None
        provider.create_refund.return_value = {"id": "second-refund"}
        data["request_token"] = self.client.get(refund_url).context["form"]["request_token"].initial
        self.assertRedirects(self.client.post(refund_url, data), detail_url)

        self.assertEqual(provider.create_refund.call_count, 2)
        self.assertEqual(self.payment.booking_refunds.count(), 2)

    @patch("hotel.booking_views.toconline_gateway.download_sales_document")
    @patch("hotel.booking_views.toconline_gateway.get_sales_document")
    def test_customer_can_download_own_confirmed_credit_note(self, detail, download):
        download.return_value = b"%PDF-test"
        refund = BookingRefund.objects.create(
            payment_attempt=self.payment,
            amount_eur=Decimal("5.00"),
            status=BookingRefundStatus.REFUNDED,
            reason="Customer care",
            refund_reference="download-booking-credit-note",
            provider_refund_id="provider-download-refund",
            toconline_amend_document_id="credit-document-1",
            refunded_at=timezone.now(),
        )
        self.booking.toconline_sale_document_id = "original-receipt"
        self.booking.save(update_fields=("toconline_sale_document_id",))
        sale = remote_fiscal_document(
            "original-receipt",
            f"OLHOCAO-BOOKING-{self.booking.pk}",
            self.booking.total_price_eur,
        )
        credit = remote_fiscal_document(
            "credit-document-1",
            f"OLHOCAO-BOOKING-REFUND-{refund.pk}",
            refund.amount_eur,
            document_type="NC",
            parent_reference=sale["document_no"],
        )
        detail.side_effect = {"original-receipt": sale, "credit-document-1": credit}.__getitem__
        self.client.force_login(self.customer.user)

        response = self.client.get(
            reverse(
                "hotel:booking_refund_pdf",
                args=(self.booking.pk, refund.pk),
            )
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/pdf")
        download.assert_called_once_with("credit-document-1")
