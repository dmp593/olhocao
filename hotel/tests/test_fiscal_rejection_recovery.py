import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from decimal import Decimal
from io import StringIO
from threading import Event
from unittest.mock import patch

import requests
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connections
from django.test import SimpleTestCase, TestCase, TransactionTestCase, skipUnlessDBFeature
from django.urls import reverse
from django.utils import timezone

from activities.models import OfferingMode, RefundStatus, SubscriptionCycleStatus
from activities.services.invoicing import (
    activity_cycle_credit_reference,
    activity_refund_reference,
    activity_sale_identity,
    issue_activity_credit_note,
    issue_activity_document,
    issue_entitlement_refund_credit_note,
)
from activities.tests import test_invoicing as activity_cases
from hotel.models import CreditNoteSubmission, FiscalSubmissionRejection
from hotel.services.fiscal_recovery import review_fiscal_rejection
from hotel.services.invoicing import (
    booking_refund_reference,
    booking_sale_identity,
    issue_booking_document,
    issue_booking_refund_credit_note,
)
from hotel.tests import test_invoicing as hotel_cases
from hotel.tests.factories import create_account
from hotel.tests.fiscal_fixtures import RecordingFiscalClient
from olhocao.integrations.toconline import (
    FISCAL_RATE_LIMITED,
    FISCAL_SUBMISSION_REJECTED,
    FISCAL_SUBMISSION_UNCERTAIN,
    FiscalDocumentIdentity,
    FiscalSubmissionRateLimited,
    FiscalSubmissionRejected,
    FiscalSubmissionUncertain,
    TocOnlineRateLimited,
    submit_verified_sales_document,
    toconline_gateway,
)


def provider_error(
    status=422, *, method="POST", path="/api/v1/commercial_sales_documents", body=None
):
    response = requests.Response()
    response.status_code = status
    response.url = f"https://fiscal.example.invalid{path}"
    response.request = requests.Request(method, response.url).prepare()
    response._content = json.dumps(
        {"errors": [{"status": "422", "detail": "private customer field"}]}
        if body is None
        else body
    ).encode()
    return requests.HTTPError("private rejection", response=response)


class RejectedFiscalClient(RecordingFiscalClient):
    def __init__(self):
        super().__init__()
        self.fail_creation = None
        self.fail_lookup = None
        self.submissions = []

    def find_sales_document(self, *, external_reference):
        if self.fail_lookup:
            raise self.fail_lookup
        return super().find_sales_document(external_reference=external_reference)

    def create_sales_document(self, **payload):
        self.submissions.append(payload)
        if self.fail_creation:
            raise self.fail_creation
        return super().create_sales_document(**payload)


def make_admin(*, active=True):
    admin = create_account(username="fiscal-review-admin", staff=True).user
    admin.is_superuser = True
    admin.is_active = active
    admin.save(update_fields=("is_superuser", "is_active"))
    return admin


@contextmanager
def use_fiscal_client(client):
    with ExitStack() as stack:
        for name in (
            "create_sales_document",
            "find_sales_document",
            "get_sales_document",
            "get_customer",
            "find_customer",
        ):
            if hasattr(client, name):
                stack.enter_context(patch.object(toconline_gateway, name, getattr(client, name)))
        yield


class FiscalRejectionClassificationTests(SimpleTestCase):
    def test_only_structured_422_on_create_is_a_definite_validation_rejection(self):
        identity = FiscalDocumentIdentity("local-reference", "FR", Decimal("24.00"))
        fake = RejectedFiscalClient()
        fake.fail_creation = provider_error()
        with self.assertRaisesMessage(FiscalSubmissionRejected, FISCAL_SUBMISSION_REJECTED):
            submit_verified_sales_document(fake, identity, {})

        for error in (
            provider_error(method="GET"),
            provider_error(path="/oauth/token"),
            provider_error(409),
            provider_error(503),
            provider_error(body={"errors": ["not a structured rejection"]}),
            provider_error(body={"data": {"id": "maybe-issued"}, "errors": [{"detail": "mixed"}]}),
            requests.Timeout("private socket info"),
        ):
            with self.subTest(error=type(error).__name__):
                fake.fail_creation = error
                with self.assertRaises(FiscalSubmissionUncertain) as result:
                    submit_verified_sales_document(fake, identity, {})
                self.assertNotIn("private", str(result.exception))

    def test_422_on_verification_after_creation_is_still_uncertain(self):
        identity = FiscalDocumentIdentity("local-reference", "FR", Decimal("24.00"))
        fake = RejectedFiscalClient()
        with (
            patch.object(fake, "create_sales_document", return_value={"id": "document-1"}),
            patch.object(fake, "get_sales_document", side_effect=provider_error(method="GET")),
            self.assertRaises(FiscalSubmissionUncertain),
        ):
            submit_verified_sales_document(fake, identity, {})

    def test_429_response_to_creation_is_never_treated_as_a_rejection(self):
        identity = FiscalDocumentIdentity("local-reference", "FR", Decimal("24.00"))
        fake = RejectedFiscalClient()
        fake.fail_creation = provider_error(429)
        with (
            self.assertLogs("olhocao.integrations.toconline", "WARNING") as logs,
            self.assertRaisesMessage(FiscalSubmissionRateLimited, FISCAL_SUBMISSION_UNCERTAIN),
        ):
            submit_verified_sales_document(fake, identity, {})
        self.assertEqual(len(fake.submissions), 1)
        self.assertEqual(logs.records[0].status_code, 429)
        self.assertIn("submit_document", logs.output[0])
        self.assertNotIn("private", logs.output[0])


class FiscalRejectionRecoveryTests(TestCase):
    def setUp(self):
        self.admin = make_admin()
        self.fiscal = RejectedFiscalClient()

    def call_retry(
        self, rejection, *, administrator=None, reason="Checked fiscal records and fixed series"
    ):
        stdout, stderr = StringIO(), StringIO()
        with use_fiscal_client(self.fiscal):
            call_command(
                "retry_rejected_fiscal_document",
                rejection=rejection.pk,
                administrator=administrator or self.admin.username,
                reason=reason,
                confirm_not_issued=True,
                stdout=stdout,
                stderr=stderr,
            )
        return stdout.getvalue() + stderr.getvalue()

    def reject(self, operation, target, reference, **kwargs):
        self.fiscal.fail_creation = provider_error()
        with self.assertRaises(FiscalSubmissionRejected):
            operation(target, client=self.fiscal, **kwargs)
        rejection = FiscalSubmissionRejection.objects.get(reference=reference)
        self.assertIsNone(rejection.retry_started_at)
        self.fiscal.fail_creation = None
        return rejection

    def fiscal_cases(self):
        hotel = hotel_cases.BookingDocumentTests()
        hotel.setUp()
        booking = hotel.booking
        hotel_refund = hotel.make_confirmed_refund(booking.payment_attempts.get(), "5.00", "credit")
        activities = activity_cases.ActivityDocumentDiscountTests()
        activities.setUp()
        pack = activities.discounted_entitlement(mode=OfferingMode.PACK)
        pack_refund = pack.refunds.create(
            amount_eur=Decimal("10.00"),
            status=RefundStatus.REFUNDED,
            refund_reference="pack-refund",
            refunded_at=timezone.now(),
            reason="Partial refund",
        )
        subscription = activities.discounted_entitlement(mode=OfferingMode.SUBSCRIPTION)
        cycle = subscription.subscription_cycles.create(
            provider_cycle_id="cycle-1",
            status=SubscriptionCycleStatus.PAID,
            provider_capture_id="cycle-capture",
            amount_eur=Decimal("44.91"),
            refund_amount_eur=Decimal("10.00"),
            refund_status=RefundStatus.REFUNDED,
            refunded_at=timezone.now(),
            billing_customer_snapshot=subscription.billing_customer_snapshot,
        )
        return (
            (issue_booking_document, booking, booking_sale_identity(booking).reference, {}),
            (
                issue_booking_refund_credit_note,
                hotel_refund,
                booking_refund_reference(hotel_refund),
                {},
            ),
            (issue_activity_document, pack, activity_sale_identity(pack).reference, {}),
            (
                issue_entitlement_refund_credit_note,
                pack_refund,
                activity_refund_reference(pack_refund),
                {},
            ),
            (
                issue_activity_document,
                subscription,
                activity_sale_identity(subscription, cycle=cycle).reference,
                {"cycle": cycle},
            ),
            (issue_activity_credit_note, cycle, activity_cycle_credit_reference(cycle), {}),
        )

    def test_hotel_and_activity_sale_and_credit_can_recover_after_one_review_each(self):
        cases = self.fiscal_cases()
        for operation, target, reference, kwargs in cases:
            with self.subTest(reference=reference):
                rejection = self.reject(operation, target, reference, **kwargs)
                submissions_before = len(self.fiscal.submissions)
                with self.assertRaises(FiscalSubmissionRejected):
                    operation(target, client=self.fiscal, **kwargs)
                self.assertEqual(len(self.fiscal.submissions), submissions_before)
                output = self.call_retry(rejection)
                self.assertIn("Fiscal document verified", output)
                self.assertNotIn("private customer field", output)
                rejection.refresh_from_db()
                self.assertEqual(rejection.reviewed_by, self.admin)
                self.assertIsNotNone(rejection.retry_started_at)
                self.assertIsNotNone(rejection.resolved_at)
                self.assertEqual(len(self.fiscal.submissions), submissions_before + 1)
                self.assertEqual(self.fiscal.submissions[-1], self.fiscal.submissions[-2])
        expected = [
            case[2]
            for case in cases
            if case[0]
            in (
                issue_booking_refund_credit_note,
                issue_entitlement_refund_credit_note,
                issue_activity_credit_note,
            )
        ]
        self.assertCountEqual(
            CreditNoteSubmission.objects.values_list("reference", flat=True), expected
        )

    def test_rate_limited_lookup_or_verification_never_duplicates_a_document(self):
        for operation, target, reference, kwargs in self.fiscal_cases():
            with self.subTest(reference=reference):
                attempts = len(self.fiscal.submissions)
                rate_limited = provider_error(429, method="GET")
                with (
                    patch.object(
                        self.fiscal, "find_sales_document", side_effect=rate_limited
                    ) as lookup,
                    self.assertRaisesMessage(TocOnlineRateLimited, FISCAL_RATE_LIMITED),
                ):
                    operation(target, client=self.fiscal, **kwargs)
                self.assertEqual(lookup.call_count, 1)
                self.assertEqual(len(self.fiscal.submissions), attempts)
                self.assertFalse(CreditNoteSubmission.objects.filter(reference=reference).exists())

                get_document = self.fiscal.get_sales_document

                def unavailable_detail(
                    document_id, *, lookup=get_document, expected=reference, failure=rate_limited
                ):
                    document = lookup(document_id)
                    if document["external_reference"] == expected:
                        raise failure
                    return document

                with patch.object(
                    self.fiscal, "get_sales_document", side_effect=unavailable_detail
                ):
                    with self.assertRaises(FiscalSubmissionRateLimited):
                        operation(target, client=self.fiscal, **kwargs)
                    with self.assertRaises(TocOnlineRateLimited):
                        operation(target, client=self.fiscal, **kwargs)
                self.assertEqual(len(self.fiscal.submissions), attempts + 1)
                self.assertFalse(
                    FiscalSubmissionRejection.objects.filter(reference=reference).exists()
                )

                with patch.object(self.fiscal, "find_sales_document", return_value=None):
                    with self.assertRaises(FiscalSubmissionUncertain):
                        operation(target, client=self.fiscal, **kwargs)
                self.assertEqual(len(self.fiscal.submissions), attempts + 1)
                original = self.fiscal.find_sales_document(external_reference=reference)
                self.assertEqual(operation(target, client=self.fiscal, **kwargs), original["id"])
                self.assertEqual(len(self.fiscal.submissions), attempts + 1)

    def test_existing_document_is_reconciled_without_consuming_manual_send(self):
        hotel = hotel_cases.BookingDocumentTests()
        hotel.setUp()
        reference = booking_sale_identity(hotel.booking).reference
        rejection = self.reject(issue_booking_document, hotel.booking, reference)
        base_payload = self.fiscal.submissions.pop()
        existing_id = self.fiscal.create_sales_document(**base_payload)["id"]

        self.call_retry(rejection)

        rejection.refresh_from_db()
        hotel.booking.refresh_from_db()
        self.assertEqual(hotel.booking.toconline_sale_document_id, existing_id)
        self.assertIsNone(rejection.retry_started_at)
        self.assertIsNotNone(rejection.resolved_at)
        self.assertEqual(len(self.fiscal.submissions), 1)

    def test_staff_can_find_the_rejection_id_until_automatic_reconciliation_resolves_it(self):
        hotel = hotel_cases.BookingDocumentTests()
        hotel.setUp()
        reference = booking_sale_identity(hotel.booking).reference
        rejection = self.reject(issue_booking_document, hotel.booking, reference)
        self.client.force_login(self.admin)
        url = reverse("backoffice:payments")
        response = self.client.get(url)
        self.assertContains(response, "TOConline validation rejections")
        self.assertContains(response, f"#{rejection.pk}")
        self.assertContains(response, reference)
        history = reverse("admin:hotel_fiscalsubmissionrejection_changelist")
        self.assertContains(response, f'href="{history}"')
        self.assertNotContains(response, "private customer field")
        staff = create_account(username="fiscal-history-staff", staff=True)
        self.client.force_login(staff.user)
        self.assertNotContains(self.client.get(url), f'href="{history}"')

        payload = self.fiscal.submissions[-1]
        existing_id = self.fiscal.create_sales_document(**payload)["id"]
        self.assertEqual(issue_booking_document(hotel.booking, client=self.fiscal), existing_id)
        rejection.refresh_from_db()
        self.assertIsNotNone(rejection.resolved_at)
        self.assertNotContains(self.client.get(url), "TOConline validation rejections")

    def test_rejection_from_lookup_stops_review_without_resending_and_approval_can_recover(self):
        hotel = hotel_cases.BookingDocumentTests()
        hotel.setUp()
        reference = booking_sale_identity(hotel.booking).reference
        rejection = self.reject(issue_booking_document, hotel.booking, reference)
        self.fiscal.fail_lookup = provider_error(method="GET")
        with self.assertRaises(CommandError):
            self.call_retry(rejection)
        rejection.refresh_from_db()
        self.assertIsNone(rejection.retry_started_at)
        self.assertEqual(len(self.fiscal.submissions), 1)
        self.assertEqual(FiscalSubmissionRejection.objects.count(), 1)

        self.fiscal.fail_lookup = None
        self.call_retry(rejection)
        self.assertEqual(len(self.fiscal.submissions), 2)

    def test_rate_limit_during_manual_review_does_not_consume_resubmission(self):
        hotel = hotel_cases.BookingDocumentTests()
        hotel.setUp()
        reference = booking_sale_identity(hotel.booking).reference
        rejection = self.reject(issue_booking_document, hotel.booking, reference)
        self.fiscal.fail_lookup = provider_error(429, method="GET")

        with self.assertRaisesMessage(CommandError, "HTTP 429"):
            self.call_retry(rejection)
        rejection.refresh_from_db()
        self.assertIsNotNone(rejection.reviewed_at)
        self.assertIsNone(rejection.retry_started_at)
        self.assertEqual(len(self.fiscal.submissions), 1)

        self.fiscal.fail_lookup = None
        self.assertIn("Fiscal document verified", self.call_retry(rejection))
        self.assertEqual(len(self.fiscal.submissions), 2)

    def test_correcting_displayed_fiscal_error_does_not_authorize_automatic_resubmission(self):
        hotel = hotel_cases.BookingDocumentTests()
        hotel.setUp()
        reference = booking_sale_identity(hotel.booking).reference
        self.reject(issue_booking_document, hotel.booking, reference)
        hotel.booking.document_error = ""
        hotel.booking.save(update_fields=("document_error",))

        with self.assertRaises(FiscalSubmissionRejected):
            issue_booking_document(hotel.booking, client=self.fiscal)
        self.assertEqual(len(self.fiscal.submissions), 1)

    def test_ambiguous_retry_does_not_open_another_send_and_inactive_admin_is_rejected(self):
        hotel = hotel_cases.BookingDocumentTests()
        hotel.setUp()
        reference = booking_sale_identity(hotel.booking).reference
        rejection = self.reject(issue_booking_document, hotel.booking, reference)
        self.admin.is_active = False
        self.admin.save(update_fields=("is_active",))
        with self.assertRaisesMessage(CommandError, "active administrator"):
            self.call_retry(rejection)
        self.assertEqual(len(self.fiscal.submissions), 1)

        self.admin.is_active = True
        self.admin.save(update_fields=("is_active",))
        self.fiscal.fail_creation = requests.Timeout("Ambiguous send")
        with self.assertRaisesMessage(CommandError, "awaiting verification"):
            self.call_retry(rejection)
        self.fiscal.fail_creation = None
        with self.assertRaisesMessage(CommandError, "awaiting verification"):
            self.call_retry(rejection)
        self.assertEqual(len(self.fiscal.submissions), 2)
        self.assertEqual(FiscalSubmissionRejection.objects.count(), 1)


class FiscalRejectionConcurrencyTests(TransactionTestCase):
    @skipUnlessDBFeature("has_select_for_update")
    def test_two_workers_cannot_use_the_same_approval(self):
        hotel = hotel_cases.BookingDocumentTests()
        hotel.setUp()
        fiscal = RejectedFiscalClient()
        fiscal.fail_creation = provider_error()
        with self.assertRaises(FiscalSubmissionRejected):
            issue_booking_document(hotel.booking, client=fiscal)
        rejection = FiscalSubmissionRejection.objects.get()
        admin = make_admin()
        review_fiscal_rejection(rejection.pk, admin.username, "Reviewed original fiscal reference")
        fiscal.fail_creation = None
        started = Event()
        allow_submit = Event()
        create = fiscal.create_sales_document

        def delayed_create(**payload):
            started.set()
            if not allow_submit.wait(10):
                raise TimeoutError("Test worker wait expired")
            return create(**payload)

        def worker():
            try:
                return issue_booking_document(
                    hotel.booking, client=fiscal, rejection_id=rejection.pk
                )
            except FiscalSubmissionUncertain:
                return "awaiting verification"
            finally:
                connections.close_all()

        with patch.object(fiscal, "create_sales_document", side_effect=delayed_create):
            with ThreadPoolExecutor(max_workers=2) as pool:
                first = pool.submit(worker)
                try:
                    self.assertTrue(started.wait(10))
                    second = pool.submit(worker)
                    self.assertEqual(second.result(timeout=10), "awaiting verification")
                finally:
                    allow_submit.set()
                self.assertEqual(first.result(timeout=10), "document-1")
        self.assertEqual(len(fiscal.submissions), 2)
