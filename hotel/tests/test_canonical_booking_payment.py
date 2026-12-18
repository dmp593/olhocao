from datetime import timedelta
from decimal import Decimal
from unittest.mock import Mock, patch

from django.core import mail
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import override

from discounts.services import PromotionUnavailable
from hotel.models import (
    Booking,
    BookingEventType,
    BookingRefundStatus,
    BookingStatus,
    PaymentStatus,
)
from hotel.services.billing_identity import snapshot_billing_customer
from hotel.services.bookings import (
    BookingValidationError,
    cancel_booking,
    quote_booking_cancellation,
    reschedule_booking,
)
from hotel.services.invoicing import issue_booking_document
from hotel.services.payment_lifecycle import record_provider_checkout_closed
from hotel.services.payments import (
    REFUND_CAPTURE_REVIEW,
    PaymentGatewayError,
    PaymentGatewayUnavailable,
    create_payment_attempt,
    process_payment_notification,
    request_refund,
)
from hotel.services.pricing import (
    BookingPriceChangeError,
    apply_promotion_to_booking,
    set_booking_final_price,
)
from hotel.services.refunds import REFUND_RETRY_REVIEW, request_booking_refund
from hotel.tests.factories import create_account, create_booking, refund_capture_response
from hotel.tests.test_invoicing import FakeTocOnlineClient
from hotel.tests.test_payments import FakeNotificationClient, verified_payment


@override_settings(HOTEL_REFUND_PERCENTAGE=Decimal("0.85"), EASYPAY_ENVIRONMENT="sandbox")
class CanonicalBookingPaymentTests(TestCase):
    def setUp(self):
        self.customer = create_account()
        self.staff = create_account(username="payment-staff", staff=True)
        self.booking, stay = create_booking(self.customer)
        stay.tax_code_snapshot = "NOR"
        stay.save(update_fields=("tax_code_snapshot",))
        self.booking.billing_customer_snapshot = snapshot_billing_customer(self.customer.pk)
        self.booking.save(update_fields=("billing_customer_snapshot",))

    def attempt(self, reference, *, status=PaymentStatus.PENDING):
        self.booking.refresh_from_db()
        return self.booking.payment_attempts.create(
            merchant_reference=reference, amount_eur=self.booking.total_price_eur, status=status
        )

    def capture(
        self, attempt, *, method, complete=True, external_refunds=(), capture_status="success"
    ):
        provider_id = f"single-{attempt.pk}"
        payment = {
            **verified_payment(attempt),
            "id": provider_id,
            "method": {"type": method},
            "captures": [{"id": f"capture-{attempt.pk}", "status": capture_status}],
        }
        provider = FakeNotificationClient(attempt, payment=payment)
        if not complete:
            mocked = patch(
                "hotel.services.payments._complete_payment_side_effects", return_value=False
            )
        else:
            mocked = patch(
                "hotel.services.payments._issue_document_without_reverting_payment",
                return_value=True,
            )
        with (
            mocked,
            patch.object(
                provider,
                "get_capture",
                return_value=refund_capture_response(
                    attempt,
                    capture_id=payment["captures"][0]["id"],
                    payment_id=provider_id,
                    refunds=external_refunds,
                ),
            ),
        ):
            process_payment_notification(
                {
                    "id": provider_id,
                    "key": attempt.merchant_reference,
                    "type": "capture",
                    "status": "success",
                },
                client=provider,
            )
        attempt.refresh_from_db()
        self.booking.refresh_from_db()
        return provider

    def verify_automatic_refund(self, attempt, provider):
        provider.refund = {
            "id": attempt.provider_refund_id,
            "transaction_key": attempt.refund_reference,
            "value": str(attempt.amount_eur),
            "status": "success",
        }
        process_payment_notification(
            {
                "id": attempt.provider_refund_id,
                "key": attempt.refund_reference,
                "type": "refund",
                "status": "success",
            },
            client=provider,
        )
        attempt.refresh_from_db()

    def test_staff_refund_and_cancel_use_original_card_when_newer_mbway_capture_is_duplicate(self):
        original = self.attempt("original", status=PaymentStatus.EXPIRED)
        duplicate = self.attempt("duplicate")
        original_client = self.capture(original, method="CC", complete=False)
        self.capture(duplicate, method="MBW", complete=False)
        self.assertTrue(
            self.booking.events.filter(
                event_type=BookingEventType.DUPLICATE_PAYMENT_RECEIVED
            ).exists()
        )
        self.client.force_login(self.staff.user)
        detail = self.client.get(reverse("hotel:booking_detail", args=(self.booking.pk,)))
        review = self.client.get(reverse("hotel:booking_refund", args=(self.booking.pk,)))
        self.assertEqual(detail.context["payment"], original)
        self.assertEqual(review.context["payment"], original)
        self.assertTrue(detail.context["staff_can_request_refund"])

        duplicate_client = FakeNotificationClient(
            duplicate,
            payment={
                **verified_payment(duplicate),
                "id": duplicate.provider_payment_id,
            },
        )
        request_refund(duplicate, duplicate.amount_eur, client=duplicate_client)
        duplicate.refresh_from_db()
        self.verify_automatic_refund(duplicate, duplicate_client)
        fiscal = FakeTocOnlineClient()
        self.assertTrue(issue_booking_document(self.booking, client=fiscal))
        self.assertEqual(fiscal.created[0]["payment_mechanism"], "CC")
        quote = quote_booking_cancellation(self.booking)
        self.assertEqual(
            (quote.payment_id, quote.previously_reserved, quote.amount),
            (original.pk, Decimal("0"), Decimal("51")),
        )
        result = cancel_booking(self.booking, payment_client=original_client)
        self.assertTrue(result.refund_requested)
        self.assertEqual(original.booking_refunds.get().amount_eur, Decimal("51"))
        self.assertFalse(duplicate.booking_refunds.exists())

    def test_old_price_reimbursement_does_not_make_new_price_capture_a_duplicate(self):
        obsolete = self.attempt("old-price", status=PaymentStatus.EXPIRED)
        self.booking = set_booking_final_price(
            self.booking,
            final_price_eur=Decimal("49.90"),
            reason="Discount agreed with tutor",
            actor=self.staff.user,
        )
        obsolete_client = self.capture(obsolete, method="MBW")
        self.verify_automatic_refund(obsolete, obsolete_client)
        self.assertEqual(obsolete.status, PaymentStatus.REFUNDED)
        self.assertEqual(self.booking.status, BookingStatus.PENDING)
        self.assertIn("Obsolete payment", mail.outbox[0].subject)
        payable = self.attempt("new-price")
        paid_client = self.capture(payable, method="CC")
        self.assertEqual(self.booking.status, BookingStatus.PAID)
        self.assertEqual(payable.amount_eur, Decimal("49.90"))
        self.assertEqual(paid_client.refund_requests, [])
        self.assertIn("confirmed", mail.outbox[1].subject)

    def test_alternative_chargeback_is_audited_without_disputing_original_booking(self):
        original = self.attempt("canonical", status=PaymentStatus.EXPIRED)
        alternative = self.attempt("alternative")
        self.capture(original, method="CC", complete=False)
        provider = self.capture(alternative, method="MBW", complete=False)
        provider.chargebacks = [
            {
                "id": "duplicate-chargeback",
                "amount": "1.00",
                "capture": {
                    "id": alternative.provider_capture_id,
                    "payment_id": alternative.provider_payment_id,
                },
            }
        ]
        process_payment_notification(
            {
                "id": alternative.provider_payment_id,
                "key": alternative.merchant_reference,
                "type": "chargeback",
                "status": "success",
            },
            client=provider,
        )
        self.booking.refresh_from_db()
        alternative.refresh_from_db()
        self.assertEqual(self.booking.status, BookingStatus.PAID)
        self.assertEqual(alternative.status, PaymentStatus.DISPUTED)
        self.assertTrue(alternative.events.filter(event_type="chargeback").exists())

    def test_unknown_external_partial_blocks_automatic_and_staff_refund_posts(self):
        payment = self.attempt("with-external-partial")
        provider = self.capture(payment, method="CC", complete=False)
        capture = refund_capture_response(
            payment,
            refunds=(
                {
                    "id": "external-partial",
                    "transaction_key": "unlinked-partial",
                    "value": "4.59",
                    "status": "success",
                },
            ),
        )
        with patch.object(provider, "get_capture", return_value=capture):
            with self.assertRaises(PaymentGatewayError):
                request_booking_refund(
                    payment,
                    amount="3.00",
                    reason="Customer care",
                    actor=self.staff.user,
                    client=provider,
                )
            with self.assertRaises(PaymentGatewayError):
                request_refund(payment, Decimal("1.00"), client=provider)
        self.assertEqual(provider.refund_requests, [])
        payment.refresh_from_db()
        self.assertEqual(payment.last_error, REFUND_CAPTURE_REVIEW)
        self.assertEqual(payment.booking_refunds.get().provider_error, REFUND_RETRY_REVIEW)
        with patch("hotel.services.refunds.EasypayClient") as gateway:
            call_command("retry_easypay_refunds")
        gateway.assert_not_called()

    def test_external_partial_on_first_capture_stays_unconfirmed_and_visible_in_payments(self):
        payment = self.attempt("unverified-first-payment")
        result = self.capture(
            payment,
            method="CC",
            external_refunds=(
                {
                    "id": "external-partial",
                    "transaction_key": "unlinked-partial",
                    "value": "4.59",
                    "status": "success",
                },
            ),
        )
        self.assertEqual(self.booking.status, BookingStatus.PENDING)
        self.assertEqual(payment.status, PaymentStatus.PENDING)
        self.assertFalse(payment.provider_capture_id)
        self.assertFalse(payment.can_be_paid)
        self.assertEqual(result.refund_requests, [])
        self.assertEqual(len(mail.outbox), 0)
        event = payment.events.get(event_type="provider_partial_refund")
        self.assertEqual(event.details["refund_amount_eur"], "4.59")
        self.client.force_login(self.staff.user)
        response = self.client.get(
            reverse("backoffice:payments"), {"q": payment.merchant_reference}
        )
        self.assertContains(response, "External refund. Review the payment and fiscal documents.")
        self.assertContains(response, payment.merchant_reference)
        self.assertContains(response, "4.59")
        self.assert_customer_sees_capture_review()

    def test_external_full_refund_on_first_capture_shows_the_same_customer_review(self):
        payment = self.attempt("unverified-first-payment-fully-refunded")
        self.capture(payment, method="CC", capture_status="refunded")
        self.assertEqual(self.booking.status, BookingStatus.PENDING)
        self.assert_customer_sees_capture_review()

    def test_expired_review_blocks_price_dates_promotion_and_new_checkout(self):
        payment = self.attempt("externally-refunded-for-review")
        self.capture(
            payment,
            method="CC",
            external_refunds=(
                {
                    "id": "external-partial",
                    "transaction_key": "unlinked-partial",
                    "value": "4.59",
                    "status": "success",
                },
            ),
        )
        old = timezone.now() - timedelta(days=7)
        Booking.objects.filter(pk=self.booking.pk).update(created_at=old)
        type(payment).objects.filter(pk=payment.pk).update(expires_at=old)
        self.booking.refresh_from_db()
        payment.refresh_from_db()
        record_provider_checkout_closed(
            payment, provider_status="expired", terminal_status=PaymentStatus.EXPIRED
        )
        payment.refresh_from_db()
        self.assertEqual(payment.status, PaymentStatus.PENDING)
        initial_start = self.booking.earliest_start_date
        gateway = Mock()
        with override("en"):
            for final_price in ("0.00", "30.00"):
                with self.subTest(final_price=final_price):
                    with self.assertRaisesMessage(BookingPriceChangeError, "under review"):
                        set_booking_final_price(
                            self.booking,
                            final_price_eur=final_price,
                            reason="Prepare revised quote",
                            actor=self.staff.user,
                            payment_client=gateway,
                        )
            with self.assertRaisesMessage(BookingValidationError, "under review"):
                reschedule_booking(
                    self.booking,
                    start_date=initial_start + timedelta(days=1),
                    end_date=self.booking.latest_end_date + timedelta(days=1),
                    actor=self.staff.user,
                )
            with self.assertRaisesMessage(PromotionUnavailable, "under review"):
                apply_promotion_to_booking(self.booking, "unused", actor=self.staff.user)
            with self.assertRaisesMessage(PaymentGatewayError, "financial review"):
                create_payment_attempt(self.booking, client=gateway)
        self.assertEqual(gateway.mock_calls, [])
        self.client.force_login(self.staff.user)
        key = (self.booking.pk,)
        view = reverse("hotel:booking_detail", args=key)
        detail = self.client.get(view)
        for action in ("hotel:booking_modify", "hotel:booking_price_adjustment"):
            url = reverse(action, args=key)
            self.assertNotContains(detail, f'href="{url}"')
            self.assertRedirects(self.client.get(url), view)
            self.assertRedirects(
                self.client.post(url, {"final_price_eur": "0.00", "reason": "Prepare quote"}),
                view,
            )
        self.booking.refresh_from_db()
        self.assertEqual(self.booking.status, BookingStatus.PENDING)
        self.assertEqual(self.booking.earliest_start_date, initial_start)
        self.assertEqual(self.booking.total_price_eur, Decimal("60"))
        self.assertEqual(self.booking.payment_attempts.count(), 1)
        self.assertFalse(self.booking.price_adjustments.exists())
        self.client.force_login(self.customer.user)
        booking_list = reverse("hotel:booking_list")
        response = self.client.get(booking_list)
        self.assertContains(response, "Payment under review")
        self.assertNotContains(response, reverse("hotel:booking_retry", args=key))
        pending = self.client.get(booking_list, {"status": "pending"})
        self.assertNotContains(pending, view)

    def test_customer_can_cancel_reviewed_payment_without_an_automatic_refund(self):
        key = (self.booking.pk,)
        review_url = reverse("hotel:booking_cancel_confirm", args=key)
        cancel_url = reverse("hotel:booking_cancel", args=key)
        detail_url = reverse("hotel:booking_detail", args=key)
        self.client.force_login(self.customer.user)
        original_revision = self.client.get(review_url).context["cancellation_revision"]
        payment = self.attempt("reviewed-before-cancel")
        provider = self.capture(payment, method="CC", capture_status="refunded")
        self.assertRedirects(
            self.client.post(cancel_url, {"cancellation_revision": original_revision}), review_url
        )
        with override("pt"):
            self.client.cookies["django_language"] = "pt"
            response = self.client.get(review_url)
            self.assertContains(response, "Pagamento em análise")
            self.assertContains(response, "Este cancelamento não inicia um reembolso automático.")
            del self.client.cookies["django_language"]
        response = self.client.get(review_url)
        self.assertContains(response, "this cancellation will not submit an automatic refund")
        self.assertNotContains(response, "No captured payment")
        self.assertNotContains(response, "You can follow the refund")
        quote = response.context["cancellation_quote"]
        self.assertTrue(quote.requires_review)
        self.assertIsNone(quote.payment_id)
        self.assertEqual(quote.amount, Decimal("0"))
        with patch("hotel.services.bookings.EasypayClient", return_value=provider):
            receipt = self.client.post(
                cancel_url,
                {"cancellation_revision": response.context["cancellation_revision"]},
                follow=True,
            )
        self.assertRedirects(receipt, detail_url)
        self.assertContains(
            receipt, "The booking was cancelled. Your payment is still under review."
        )
        self.assertContains(receipt, "Your payment is under review.")
        self.booking.refresh_from_db()
        self.assertEqual(self.booking.status, BookingStatus.CANCELLED)
        self.assertEqual(provider.refund_requests, [])
        self.assertFalse(payment.booking_refunds.exists())

    def test_review_of_another_capture_does_not_block_canonical_sale_refund(self):
        alternative = self.attempt("first-external-refund", status=PaymentStatus.EXPIRED)
        canonical = self.attempt("canonical-card")
        self.capture(alternative, method="MBW", capture_status="refunded")
        provider = self.capture(canonical, method="CC")
        quote = quote_booking_cancellation(self.booking)
        self.assertEqual((quote.payment_id, quote.amount), (canonical.pk, Decimal("51")))
        self.assertFalse(quote.requires_review)
        self.client.force_login(self.staff.user)
        detail = self.client.get(reverse("hotel:booking_detail", args=(self.booking.pk,)))
        self.assertTrue(detail.context["staff_can_request_refund"])
        self.assertFalse(detail.context["payment_refund_review"])
        self.assertTrue(cancel_booking(self.booking, payment_client=provider).refund_requested)
        self.assertEqual(canonical.booking_refunds.get().amount_eur, Decimal("51"))
        self.assertFalse(alternative.booking_refunds.exists())

    def assert_customer_sees_capture_review(self):
        self.client.force_login(self.customer.user)
        view = reverse("hotel:booking_detail", args=(self.booking.pk,))
        response = self.client.get(view)
        self.assertContains(
            response,
            "Your payment is under review. Do not pay again. "
            "Contact our team with your booking number.",
        )
        self.assertNotContains(response, "Your payment is awaiting confirmation")
        self.assertNotContains(response, "Check payment status")
        self.assertNotContains(response, "4.59€")
        self.assertNotContains(response, "unlinked-partial")
        self.assertRedirects(
            self.client.get(reverse("hotel:booking_retry", args=(self.booking.pk,))), view
        )
        with patch("hotel.booking_views.verify_booking_payment_if_due") as verify:
            self.assertRedirects(
                self.client.post(reverse("hotel:booking_payment_verify", args=(self.booking.pk,))),
                view,
            )
        verify.assert_not_called()
        with override("pt"):
            self.client.cookies["django_language"] = "pt"
            self.assertContains(
                self.client.get(view),
                "Pagamento em análise. Não volte a pagar. "
                "Contacte a equipa com o número da reserva.",
            )

    @patch("hotel.services.refunds.issue_booking_refund_credit_note")
    def test_replay_after_local_cancellation_refund_does_not_make_another_refund(self, issue):
        payment = self.attempt("cancelled-replay")
        provider = self.capture(payment, method="CC")
        self.assertTrue(cancel_booking(self.booking, payment_client=provider).refund_requested)
        refund = payment.booking_refunds.get()
        provider.refund = {
            "id": refund.provider_refund_id,
            "transaction_key": refund.refund_reference,
            "value": str(refund.amount_eur),
            "status": "success",
        }
        process_payment_notification(
            {
                "id": refund.provider_refund_id,
                "key": refund.refund_reference,
                "type": "refund",
                "status": "success",
            },
            client=provider,
        )
        with patch.object(provider, "get_capture") as capture:
            process_payment_notification(
                {
                    "id": payment.provider_payment_id,
                    "key": payment.merchant_reference,
                    "type": "capture",
                    "status": "success",
                    "date": "2026-12-11 13:15:12",
                },
                client=provider,
            )
        capture.assert_not_called()
        self.booking.refresh_from_db()
        refund.refresh_from_db()
        self.assertEqual(self.booking.status, BookingStatus.CANCELLED)
        self.assertEqual(refund.status, BookingRefundStatus.REFUNDED)
        self.assertEqual(refund.amount_eur, Decimal("51"))
        self.assertEqual(len(provider.refund_requests), 1)
        self.assertEqual(len(mail.outbox), 1)
        issue.assert_called_once()
        self.client.force_login(self.customer.user)
        detail = self.client.get(reverse("hotel:booking_detail", args=(self.booking.pk,)))
        self.assertContains(detail, "The refund was confirmed.")
        self.assertNotContains(detail, "Your payment is under review.")

    def test_known_prior_partial_preserves_available_balance_and_allows_next_refund(self):
        payment = self.attempt("with-known-partial")
        provider = self.capture(payment, method="CC", complete=False)
        old = payment.booking_refunds.create(
            amount_eur=Decimal("4.59"),
            status=BookingRefundStatus.REFUNDED,
            reason="Original refund",
            refund_reference="local-refund",
            provider_refund_id="known-refund",
            refunded_at=timezone.now(),
        )
        capture = refund_capture_response(
            payment,
            refunds=(
                {
                    "id": old.provider_refund_id,
                    "transaction_key": old.refund_reference,
                    "value": "4.59",
                    "status": "success",
                },
            ),
        )
        with patch.object(provider, "get_capture", return_value=capture):
            result = request_booking_refund(
                payment,
                amount="0.81",
                reason="Further adjustment",
                actor=self.staff.user,
                client=provider,
            )
        self.assertEqual(result.status, BookingRefundStatus.PENDING)
        self.assertEqual(
            provider.refund_requests,
            [(payment.provider_capture_id, Decimal("0.81"), result.refund_reference)],
        )

    def test_unavailable_capture_check_does_not_leave_an_ambiguous_submission_claim(self):
        payment = self.attempt("refund-no-provider-read")
        provider = self.capture(payment, method="CC", complete=False)
        with patch.object(provider, "get_capture", side_effect=PaymentGatewayUnavailable):
            with self.assertRaises(PaymentGatewayUnavailable):
                request_booking_refund(
                    payment,
                    amount="2.00",
                    reason="Second adjustment",
                    actor=self.staff.user,
                    client=provider,
                )
        refund = payment.booking_refunds.get()
        self.assertIsNone(refund.submission_started_at)
        self.assertEqual(refund.status, BookingRefundStatus.PENDING)
        self.assertEqual(provider.refund_requests, [])
