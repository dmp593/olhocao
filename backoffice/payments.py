"""Read-only financial worklist built from local payment and document records."""

from datetime import timedelta
from decimal import Decimal
from functools import partial
from urllib.parse import urlencode

from django import forms
from django.core.paginator import Paginator
from django.db.models import (
    BigIntegerField,
    Case,
    CharField,
    DecimalField,
    Exists,
    ExpressionWrapper,
    F,
    OuterRef,
    Q,
    Subquery,
    Value,
    When,
)
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Cast, Coalesce, Concat, Greatest, NullIf, Trim
from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django.views import View

from activities.models import (
    ActivityPaymentEvent,
    EntitlementRefund,
    EntitlementStatus,
    OfferingMode,
    RefundStatus,
    ServiceEntitlement,
    SubscriptionCycle,
    SubscriptionCycleStatus,
    SubscriptionManagementAction,
    SubscriptionManagementEvent,
)
from activities.services.billing import FAILED_PAYMENT_STATUSES
from hotel.models import (
    Booking,
    BookingDocumentStatus,
    BookingRefund,
    BookingRefundStatus,
    BookingStatus,
    BookingStay,
    EasypayWebhook,
    FiscalSubmissionRejection,
    PaymentAttempt,
    PaymentEvent,
    PaymentStatus,
)
from hotel.services.payment_lifecycle import alternative_booking_capture
from olhocao.integrations.toconline import FISCAL_SUBMISSION_UNCERTAIN
from olhocao.mixins import StaffRequiredMixin

TYPES = {
    "hotel": _("Hotel"),
    "one_off": _("One-off purchase"),
    "pack": _("Pack"),
    "subscription": _("Subscription"),
    "extra": _("Extra"),
}
STATES = {
    "unissued": _("Payment link not sent"),
    "pending": _("Awaiting payment"),
    "paid": _("Paid"),
    "failed": _("Payment failed"),
    "overdue": _("Past deadline, awaiting confirmation"),
    "expired": _("Expired"),
    "cancelled": _("Cancelled"),
    "disputed": _("Payment disputed"),
    "refund_pending": _("Refund pending"),
    "refund_failed": _("Refund failed"),
    "refunded": _("Refunded"),
    "review_required": _("Review required"),
    "awaiting_verification": _("Awaiting verification"),
}
ISSUES = {
    "verification": _("Submission needs verification"),
    "cancelled_link": _("Active link for a cancelled booking"),
    "cancelled_processing": _("Payment awaiting confirmation for a cancelled booking"),
    "sending": _("Payment link error"),
}
REVIEW_NOTES = {
    "refunded_capture": _("Capture already refunded. Review in Easypay."),
    "unexpected_capture": _("Unexpected capture. Review the payment and documents."),
    "external_refund_review": _("External refund. Review the payment and fiscal documents."),
    "subscription_pending": _("The subscription change is awaiting Easypay verification."),
    "subscription_review": _("Review the agreement in Easypay, then use Synchronize with Easypay."),
}
DOCUMENTS = {
    "issued": _("Issued"),
    "pending": _("Document pending"),
    "missing": _("Fiscal document missing"),
    "failed": _("Document failed"),
    "ambiguous": _("Fiscal submission needs verification"),
}
PAYMENT_HELP = {
    "unissued": _(
        "The booking is waiting for its first payment link. Open the booking to check if it can be "
        "sent."
    ),
    "pending": _(
        "The payment is still awaiting confirmation. Check the record if the customer says they "
        "have already paid."
    ),
    "paid": _("The payment is confirmed. There is no need to charge again."),
    "failed": _(
        "This payment attempt failed. Check its record and confirm the result in Easypay before "
        "another attempt."
    ),
    "overdue": _(
        "The payment deadline passed and the result is still unconfirmed. Check the status in "
        "Easypay before sending another link."
    ),
    "expired": _(
        "The payment link has expired. If the customer still wants to pay, check the current "
        "booking or purchase before starting a new attempt."
    ),
    "cancelled": _(
        "This payment record was cancelled. Check the booking or purchase history if the customer "
        "still wants to pay."
    ),
    "disputed": _(
        "The charge was challenged through the bank. Do not charge again or issue a refund. "
        "Confirm the outcome with Easypay and review the original fiscal document in TOConline. "
        "The dispute cannot be closed here."
    ),
    "refund_pending": _(
        "A refund was requested and awaits confirmation. Check its status in Easypay before "
        "sending any further refund."
    ),
    "refund_failed": _(
        "The refund is recorded as failed. Check the refund record and confirm the result in "
        "Easypay before any retry."
    ),
    "refunded": _(
        "The refund was confirmed. Use this movement to check the amount already returned."
    ),
    "review_required": _(
        "This movement needs financial review. Compare the record with Easypay before any further "
        "payment or refund."
    ),
    "awaiting_verification": _(
        "The result is awaiting verification. Check the record before repeating the operation."
    ),
}
PAID_ACTIVITY_HELP = {
    "one_off": _("The purchase is confirmed. Check the record for the service purchased."),
    "pack": _(
        "The pack purchase is confirmed. Check the pack record for sessions and remaining credits."
    ),
    "subscription": _(
        "The subscription payment is confirmed. Check the subscription for its billing history."
    ),
    "extra": _("The extra purchase is confirmed. Check its record for the linked activity."),
}
PAYMENT_ISSUE_HELP = {
    "verification": _(
        "Easypay has yet to confirm whether the submission went through. Verify it in Easypay "
        "before repeating the request."
    ),
    "cancelled_link": _(
        "The booking is cancelled, but its payment link is still active. Check the link in Easypay "
        "and avoid sending it to the customer."
    ),
    "cancelled_processing": _(
        "A payment may still go through for this cancelled booking. Check the outcome in Easypay "
        "before making any refund."
    ),
    "sending": _(
        "There was an error preparing or sending the payment link. Check the record and verify "
        "whether a link exists in Easypay before sending one again."
    ),
    "refunded_capture": _(
        "Easypay already reports a refund. Check the transaction in Easypay and review the "
        "associated fiscal documents in TOConline."
    ),
    "unexpected_capture": _(
        "Easypay reported a charge that needs to be matched to the local record. Compare the "
        "transaction and its fiscal documents before charging or refunding again."
    ),
    "external_refund_review": _(
        "Easypay reported a refund outside this workflow. Confirm the amount there and review the "
        "affected fiscal documents in TOConline before any further refund."
    ),
    "subscription_pending": _(
        "The subscription change is awaiting a result. Check the agreement in Easypay before "
        "repeating the change."
    ),
    "subscription_review": _(
        "The subscription change needs a manual check. Review the agreement in Easypay before "
        "synchronizing the subscription."
    ),
}
FISCAL_HELP = {
    "issued": _("The fiscal document was issued. Use the PDF link when available."),
    "pending": _("The fiscal document is pending. Check its progress in TOConline."),
    "missing": _(
        "The expected fiscal document is missing from this record. Check TOConline for an existing "
        "document."
    ),
    "failed": _(
        "Issuing the fiscal document failed. Check the error in TOConline and ask the "
        "administrator to review it."
    ),
    "ambiguous": _(
        "TOConline has yet to confirm whether it issued the document. Check for an existing "
        "document before requesting a retry."
    ),
}
REFUND_STATES = {
    RefundStatus.PENDING: "refund_pending",
    RefundStatus.FAILED: "refund_failed",
    RefundStatus.REFUNDED: "refunded",
}
MOVEMENT_FIELDS = (
    "move_rank",
    "move_at",
    "move_source",
    "move_pk",
    "move_parent",
    "move_type",
    "move_customer",
    "move_name",
    "move_amount",
    "move_currency",
    "move_state",
    "move_issue",
    "move_document",
)
REFUND_SOURCES = {"hotel_refund", "hotel_automatic_refund", "activity_refund", "cycle_refund"}
MONEY = DecimalField(max_digits=12, decimal_places=2)
CAPTURE_REVIEW_ISSUES = ("refunded_capture", "unexpected_capture", "external_refund_review")
HOTEL_PAYMENT_REFERENCES = (
    "merchant_reference",
    "provider_link_id",
    "provider_payment_id",
    "provider_capture_id",
    "provider_transaction_id",
)
ACTIVITY_PAYMENT_REFERENCES = (
    "merchant_reference",
    "provider_link_id",
    "provider_payment_id",
    "provider_capture_id",
    "provider_subscription_id",
)
REFUND_REFERENCES = ("refund_reference", "provider_refund_id")
HOTEL_CAPTURED_PAYMENT = Q(paid_at__isnull=False) | Q(
    status__in=(PaymentStatus.PAID, PaymentStatus.DISPUTED, *REFUND_STATES.values())
)


class PaymentsFilterForm(forms.Form):
    q = forms.CharField(
        label=_("Search payments"),
        required=False,
        max_length=120,
        widget=forms.TextInput(attrs={"placeholder": _("Name or reference")}),
    )
    type = forms.ChoiceField(
        label=_("Type"),
        required=False,
        choices=[("", _("All payments")), *TYPES.items(), ("refund", _("Refunds"))],
    )
    state = forms.ChoiceField(
        label=_("Status"),
        required=False,
        choices=[
            ("", _("All statuses")),
            ("attention", _("Needs attention")),
            *STATES.items(),
            *ISSUES.items(),
            ("fiscal", _("Fiscal documents to review")),
        ],
    )
    start = forms.DateField(
        label=_("From"),
        required=False,
        widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
    )
    end = forms.DateField(
        label=_("To"),
        required=False,
        widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
    )

    def clean(self):
        data = super().clean()
        start, end = data.get("start"), data.get("end")
        if start and end and start > end:
            self.add_error("end", _("The end date must not be before the start date."))
        return data


def code(value):
    return Value(value, output_field=CharField())


def status_case(*rules, default=""):
    return Case(
        *(When(condition, then=code(value)) for condition, value in rules), default=code(default)
    )


def payment_document(prefix="", required=None):
    rules = [
        (Q(**{prefix + "document_error": FISCAL_SUBMISSION_UNCERTAIN}), "ambiguous"),
        (Q(**{prefix + "document_status": BookingDocumentStatus.FAILED}), "failed"),
        (Q(**{prefix + "toconline_sale_document_id__gt": ""}), "issued"),
        (Q(**{prefix + "document_status": BookingDocumentStatus.PENDING}), "pending"),
    ]
    if required is not None:
        rules.append((required, "missing"))
    return status_case(*rules)


def credit_document(refunded, error_field="document_error"):
    return status_case(
        (refunded & Q(**{error_field: FISCAL_SUBMISSION_UNCERTAIN}), "ambiguous"),
        (refunded & Q(toconline_amend_document_id__gt=""), "issued"),
        (refunded & Q(**{error_field + "__gt": ""}), "failed"),
        (refunded, "pending"),
    )


def refund_state(field):
    return status_case(
        *((Q(**{field: value}), label) for value, label in REFUND_STATES.items()),
    )


def activity_type(prefix=""):
    return status_case(
        (Q(**{prefix + "offering_mode_snapshot": OfferingMode.SUBSCRIPTION}), "subscription"),
        (Q(**{prefix + "offering_mode_snapshot": OfferingMode.PACK}), "pack"),
        (Q(**{prefix + "source_activity_reservation__isnull": False}), "extra"),
        default="one_off",
    )


def reference_matches(query, fields):
    return Q(*((f"{field}__icontains", query) for field in fields), _connector=Q.OR)


def event_reference_matches(events, query, fields):
    return Q(Exists(events.filter(reference_matches(query, fields)))) if query else Q()


def movement(
    rows,
    filters,
    *,
    source,
    kind,
    customer,
    parent,
    date,
    title,
    amount,
    currency,
    state,
    issue=None,
    document=None,
    booking=False,
    dog="",
    references=(),
    extra_search=None,
):
    rows = (
        rows.order_by()
        .annotate(
            move_source=code(source),
            move_pk=F("pk"),
            move_at=date,
            move_type=code(kind) if isinstance(kind, str) else kind,
            move_customer=Coalesce(
                NullIf(
                    Trim(Concat(customer + "__first_name", Value(" "), customer + "__last_name")),
                    Value(""),
                ),
                F(customer + "__username"),
            ),
            move_parent=F(parent),
            move_name=title,
            move_amount=(
                ExpressionWrapper(-amount, output_field=MONEY)
                if source in REFUND_SOURCES
                else amount
            ),
            move_currency=currency,
            move_state=state,
            move_issue=code("") if issue is None else issue,
            move_document=code("") if document is None else document,
        )
        .annotate(
            move_rank=Case(
                When(
                    Q(move_state="disputed")
                    | Q(
                        move_issue__in=(
                            "verification",
                            "cancelled_link",
                            "cancelled_processing",
                            "subscription_review",
                            *CAPTURE_REVIEW_ISSUES,
                        )
                    )
                    | Q(move_document="ambiguous"),
                    then=Value(0),
                ),
                When(
                    Q(move_state__in=("failed", "refund_failed"))
                    | Q(move_issue="sending")
                    | Q(move_document="failed"),
                    then=Value(1),
                ),
                When(
                    Q(
                        move_state__in=(
                            "expired",
                            "overdue",
                            "refund_pending",
                            "awaiting_verification",
                        )
                    )
                    | Q(move_document__in=("pending", "missing")),
                    then=Value(2),
                ),
                default=Value(3),
            ),
        )
    )
    query = filters.get("q", "")
    if query:
        matching = Q(move_customer__icontains=query) | Q(move_name__icontains=query)
        matching |= Q(
            **{
                customer + "__email__icontains": query,
            }
        )
        matching |= Q(
            **{
                customer + "__username__icontains": query,
            }
        )
        if dog:
            matching |= Q(**{dog + "__icontains": query})
        matching |= reference_matches(query, references)
        if extra_search is not None:
            matching |= extra_search
        if booking:
            matching |= Q(
                Exists(
                    BookingStay.objects.filter(
                        booking_id=OuterRef(parent), pet__name__icontains=query
                    )
                )
            )
        reference = query.removeprefix("#")
        if reference.isascii() and reference.isdigit() and len(reference) <= 18:
            matching |= Q(move_parent=int(reference)) | Q(move_pk=int(reference))
        rows = rows.filter(matching)
    if filters.get("start"):
        rows = rows.filter(move_at__date__gte=filters["start"])
    if filters.get("end"):
        rows = rows.filter(move_at__date__lte=filters["end"])
    if filters.get("type") == "refund":
        if source not in REFUND_SOURCES:
            return rows.none().values(*MOVEMENT_FIELDS)
    elif filters.get("type"):
        rows = rows.filter(move_type=filters["type"])
    if filters.get("state") == "attention":
        rows = rows.filter(move_rank__lt=3)
    elif filters.get("state") == "fiscal":
        rows = rows.filter(move_document__in=("pending", "missing", "failed", "ambiguous"))
    elif filters.get("state") in ISSUES:
        rows = rows.filter(move_issue=filters["state"])
    elif filters.get("state"):
        rows = rows.filter(move_state=filters["state"])
    return rows.values(*MOVEMENT_FIELDS)


def hotel_captured_attempts():
    return PaymentAttempt.objects.filter(HOTEL_CAPTURED_PAYMENT).exclude(
        alternative_booking_capture()
    )


def hotel_document_errors_without_movement():
    captures = hotel_captured_attempts().filter(booking_id=OuterRef("pk"))
    return Booking.objects.filter(
        Q(document_status=BookingDocumentStatus.FAILED)
        | Q(document_error=FISCAL_SUBMISSION_UNCERTAIN),
        ~Exists(captures),
    )


def hotel_movements(project, now, query):
    captured = HOTEL_CAPTURED_PAYMENT
    attempts = PaymentAttempt.objects.filter(booking_id=OuterRef("booking_id")).order_by(
        "-created_at", "-pk"
    )
    booking_charges = (
        hotel_captured_attempts()
        .filter(booking_id=OuterRef("booking_id"))
        .annotate(
            on_booking=Case(
                When(paid_at=F("booking__paid_at"), then=Value(0)),
                When(status=PaymentStatus.PAID, then=Value(1)),
                default=Value(2),
            ),
        )
        .order_by("on_booking", Coalesce("paid_at", "created_at"), "pk")
    )
    primary = Q(pk=Subquery(booking_charges.values("pk")[:1]))
    cancelled = Q(status=PaymentStatus.PENDING, booking__status=BookingStatus.CANCELLED)
    payable = Q(payment_url__gt="", provider_payment_id="") & (
        Q(expires_at__isnull=True) | Q(expires_at__gt=now)
    )
    events = PaymentEvent.objects.filter(payment_attempt_id=OuterRef("pk"))
    capture_review = events.filter(details__requires_fiscal_review=True)
    refunded_capture = Q(Exists(capture_review.filter(event_type="provider_refunded_capture")))
    unexpected_capture = Q(Exists(capture_review.filter(event_type="unexpected_capture")))
    partial_capture = Q(
        Exists(capture_review.filter(event_type="provider_partial_refund")), provider_capture_id=""
    )
    latest_partial_refund = PaymentEvent.objects.filter(
        payment_attempt_id=OuterRef("payment_attempt_id"),
        event_type="provider_partial_refund",
    ).order_by("-received_at", "-pk")
    needs_review = refunded_capture | unexpected_capture | partial_capture
    payment_search = event_reference_matches(
        events, query, ("provider_event_id", "details__capture_id")
    )
    if query:
        payment_search |= primary & reference_matches(
            query, ("booking__toconline_sale_document_id", "booking__toconline_amend_document_id")
        )
    payments = PaymentAttempt.objects.all()
    if not query:
        payments = payments.filter(
            captured | needs_review | Q(pk=Subquery(attempts.values("pk")[:1]))
        )
    refunds = PaymentAttempt.objects.filter(
        refund_amount_eur__gt=0, status__in=REFUND_STATES.values()
    ).exclude(
        Exists(BookingRefund.objects.filter(payment_attempt_id=OuterRef("pk"))),
    )
    return [
        project(
            payments,
            source="hotel_charge",
            kind="hotel",
            booking=True,
            customer="booking__customer__user",
            parent="booking_id",
            date=Coalesce("paid_at", "created_at"),
            title=code(""),
            amount=Case(When(needs_review & ~captured, then=Value(None)), default=F("amount_eur")),
            currency=F("currency"),
            state=status_case(
                (Q(status=PaymentStatus.DISPUTED), "disputed"),
                (captured, "paid"),
                (needs_review, "review_required"),
                (cancelled, "cancelled"),
                (Q(status=PaymentStatus.EXPIRED), "expired"),
                (Q(status=PaymentStatus.PENDING, expires_at__lte=now), "overdue"),
                (Q(status=PaymentStatus.FAILED), "failed"),
                (Q(status=PaymentStatus.CANCELLED), "cancelled"),
                default="pending",
            ),
            issue=status_case(
                (unexpected_capture, "unexpected_capture"),
                (refunded_capture, "refunded_capture"),
                (partial_capture, "external_refund_review"),
                (cancelled & Q(provider_payment_id__gt=""), "cancelled_processing"),
                (cancelled & payable, "cancelled_link"),
                (
                    Q(
                        status=PaymentStatus.PENDING,
                        link_creation_started_at__isnull=False,
                        provider_link_id="",
                    ),
                    "verification",
                ),
                (Q(status=PaymentStatus.FAILED, provider_link_id="", last_error__gt=""), "sending"),
            ),
            document=Case(
                When(
                    primary,
                    then=payment_document(
                        "booking__",
                        required=Q(booking__paid_at__isnull=False)
                        | Q(booking__status=BookingStatus.PAID),
                    ),
                ),
                default=code(""),
            ),
            references=HOTEL_PAYMENT_REFERENCES,
            extra_search=payment_search,
        ),
        project(
            PaymentEvent.objects.filter(
                pk=Subquery(latest_partial_refund.values("pk")[:1]),
                event_type="provider_partial_refund",
                payment_attempt__provider_capture_id="",
            ),
            source="hotel_capture_refund_review",
            kind="hotel",
            booking=True,
            customer="payment_attempt__booking__customer__user",
            parent="payment_attempt__booking_id",
            date=F("received_at"),
            title=F("payment_attempt__merchant_reference"),
            amount=Cast(KeyTextTransform("refund_amount_eur", "details"), output_field=MONEY),
            currency=F("payment_attempt__currency"),
            state=code("review_required"),
            issue=code("external_refund_review"),
            references=("provider_event_id", "details__capture_id"),
        ),
        project(
            Booking.objects.filter(status=BookingStatus.PENDING).exclude(
                Exists(PaymentAttempt.objects.filter(booking_id=OuterRef("pk"))),
            ),
            source="hotel_quote",
            kind="hotel",
            booking=True,
            customer="customer__user",
            parent="pk",
            date=F("created_at"),
            title=code(""),
            amount=Value(None, output_field=MONEY),
            currency=code("EUR"),
            state=code("unissued"),
        ),
        project(
            BookingRefund.objects.all(),
            source="hotel_refund",
            kind="hotel",
            booking=True,
            customer="payment_attempt__booking__customer__user",
            parent="payment_attempt__booking_id",
            date=Coalesce("refunded_at", "requested_at"),
            title=code(""),
            amount=F("amount_eur"),
            currency=F("payment_attempt__currency"),
            state=refund_state("status"),
            issue=status_case(
                (
                    Q(
                        status__in=(BookingRefundStatus.PENDING, BookingRefundStatus.FAILED),
                        submission_started_at__isnull=False,
                        provider_refund_id="",
                    ),
                    "verification",
                )
            ),
            document=credit_document(Q(status=BookingRefundStatus.REFUNDED)),
            references=(
                *REFUND_REFERENCES,
                "toconline_amend_document_id",
                *(f"payment_attempt__{field}" for field in HOTEL_PAYMENT_REFERENCES),
            ),
        ),
        project(
            refunds,
            source="hotel_automatic_refund",
            kind="hotel",
            booking=True,
            customer="booking__customer__user",
            parent="booking_id",
            date=Coalesce("refunded_at", "refund_submission_started_at", "updated_at"),
            title=code(""),
            amount=F("refund_amount_eur"),
            currency=F("currency"),
            state=F("status"),
            issue=status_case(
                (
                    Q(
                        status__in=(PaymentStatus.REFUND_PENDING, PaymentStatus.REFUND_FAILED),
                        refund_submission_started_at__isnull=False,
                        provider_refund_id="",
                    ),
                    "verification",
                )
            ),
            references=(*HOTEL_PAYMENT_REFERENCES, *REFUND_REFERENCES),
        ),
    ]


def activity_movements(project, now, query):
    has_cycle = Exists(SubscriptionCycle.objects.filter(entitlement_id=OuterRef("pk")))
    has_billing_history = Q(offering_mode_snapshot=OfferingMode.SUBSCRIPTION) & Q(has_cycle)
    purchases = ServiceEntitlement.objects.exclude(has_billing_history)
    events = ActivityPaymentEvent.objects.filter(entitlement_id=OuterRef("pk"))
    external_reviews = events.filter(details__external_refund_review=True)
    purchases = purchases.exclude(Q(paid_at__isnull=True) & Q(Exists(external_reviews)))
    legacy_review_events = events.filter(
        Q(details__external_refund_review=False) | Q(details__external_refund_review__isnull=True)
    )
    refunded_capture = Q(Exists(legacy_review_events.filter(details__provider_refunded=True)))
    unexpected_capture = Q(
        Exists(
            legacy_review_events.filter(details__requires_financial_review=True).filter(
                Q(details__provider_refunded=False) | Q(details__provider_refunded__isnull=True)
            )
        )
    )
    review_events = legacy_review_events.filter(
        Q(details__requires_financial_review=True) | Q(details__provider_refunded=True)
    )
    capture_review = Q(Exists(review_events))
    capture_issue = (
        (unexpected_capture, "unexpected_capture"),
        (refunded_capture, "refunded_capture"),
        (capture_review, "unexpected_capture"),
    )
    chargeback = Exists(events.filter(event_type="chargeback"))
    disputed = Q(access_blocked_at__isnull=False) & Q(chargeback)
    failed_capture = Exists(
        events.filter(event_type="capture", provider_status__in=sorted(FAILED_PAYMENT_STATUSES))
    )
    event_references = (
        "provider_event_id",
        "details__capture_id",
        "details__capture_ids",
        "details__payment_id",
    )
    review_search = event_reference_matches(review_events, query, event_references)
    cycle_events = (
        ActivityPaymentEvent.objects.filter(entitlement_id=OuterRef("entitlement_id"))
        .alias(cycle_id_from_event=Cast(KeyTextTransform("cycle_id", "details"), BigIntegerField()))
        .filter(cycle_id_from_event=OuterRef("pk"))
    )
    cycle_search = event_reference_matches(cycle_events, query, ("details__payment_id",))
    purchase_references = tuple(f"entitlement__{field}" for field in ACTIVITY_PAYMENT_REFERENCES)
    cycle_references = (*purchase_references, "provider_cycle_id", "provider_capture_id")
    money = Greatest(
        F("unit_price_eur_snapshot") - F("discount_amount_eur_snapshot"), Value(Decimal("0.00"))
    )
    purchase_claim = Q(
        status=EntitlementStatus.PENDING,
        provider_submission_started_at__isnull=False,
        provider_link_id="",
        provider_subscription_id="",
    )
    cycle_refund_request = (
        SubscriptionManagementEvent.objects.filter(
            entitlement_id=OuterRef("entitlement_id"),
            action=SubscriptionManagementAction.REFUND_REQUESTED,
        )
        .alias(cycle_id=Cast(KeyTextTransform("cycle_id", "details"), BigIntegerField()))
        .filter(cycle_id=OuterRef("pk"))
        .order_by("-created_at")
        .values("created_at")[:1]
    )
    common = dict(
        customer="entitlement__customer__user",
        parent="entitlement_id",
        title=F("entitlement__item_name_snapshot"),
        currency=F("entitlement__currency_snapshot"),
        dog="entitlement__pet__name",
    )
    return [
        project(
            ActivityPaymentEvent.objects.filter(details__external_refund_review=True),
            source="activity_capture_refund_review",
            kind=activity_type("entitlement__"),
            date=F("received_at"),
            amount=Cast(KeyTextTransform("amount_eur", "details"), output_field=MONEY),
            state=code("review_required"),
            issue=code("external_refund_review"),
            references=(*purchase_references, *event_references, "details__refund_ids"),
            **common,
        ),
        project(
            purchases,
            source="activity_charge",
            kind=activity_type(),
            customer="customer__user",
            parent="pk",
            date=Coalesce("paid_at", "created_at"),
            title=F("item_name_snapshot"),
            amount=Case(
                When(capture_review & Q(paid_at__isnull=True), then=Value(None)), default=money
            ),
            currency=F("currency_snapshot"),
            dog="pet__name",
            state=status_case(
                (disputed, "disputed"),
                (Q(paid_at__isnull=False), "paid"),
                (capture_review, "review_required"),
                (Q(status=EntitlementStatus.EXPIRED), "expired"),
                (Q(status=EntitlementStatus.PENDING, payment_expires_at__lte=now), "overdue"),
                (Q(status=EntitlementStatus.PAST_DUE), "failed"),
                (Q(status=EntitlementStatus.CANCELLED), "cancelled"),
                (Q(status=EntitlementStatus.PENDING) & Q(failed_capture), "failed"),
                default="pending",
            ),
            issue=status_case(
                *capture_issue,
                (purchase_claim, "verification"),
                (
                    Q(
                        paid_at__isnull=True,
                        last_payment_error__gt="",
                        provider_link_id="",
                        provider_subscription_id="",
                    ),
                    "sending",
                ),
            ),
            document=payment_document(
                required=Q(
                    paid_at__isnull=False,
                    unit_price_eur_snapshot__gt=F("discount_amount_eur_snapshot"),
                ),
            ),
            references=(*ACTIVITY_PAYMENT_REFERENCES, "toconline_sale_document_id"),
            extra_search=event_reference_matches(events, query, event_references),
        ),
        # A provider report without a local sale belongs to the agreement, not to its paid cycles.
        project(
            ServiceEntitlement.objects.filter(has_billing_history, capture_review),
            source="subscription_capture_review",
            kind="subscription",
            customer="customer__user",
            parent="pk",
            date=Subquery(review_events.order_by("-received_at").values("received_at")[:1]),
            title=F("item_name_snapshot"),
            amount=Value(None, output_field=MONEY),
            currency=F("currency_snapshot"),
            dog="pet__name",
            state=code("review_required"),
            issue=status_case(*capture_issue),
            references=ACTIVITY_PAYMENT_REFERENCES,
            extra_search=review_search,
        ),
        project(
            ServiceEntitlement.objects.filter(provider_operation__isnull=False),
            source="subscription_operation",
            kind="subscription",
            customer="customer__user",
            parent="pk",
            date=F("provider_operation__requested_at"),
            title=F("item_name_snapshot"),
            amount=Value(None, output_field=MONEY),
            currency=F("currency_snapshot"),
            dog="pet__name",
            state=status_case(
                (Q(provider_operation__requires_review=True), "review_required"),
                default="awaiting_verification",
            ),
            issue=status_case(
                (Q(provider_operation__requires_review=True), "subscription_review"),
                default="subscription_pending",
            ),
            references=ACTIVITY_PAYMENT_REFERENCES,
        ),
        project(
            EntitlementRefund.objects.all(),
            source="activity_refund",
            kind=activity_type("entitlement__"),
            date=Coalesce("refunded_at", "requested_at"),
            amount=F("amount_eur"),
            state=refund_state("status"),
            issue=status_case(
                (
                    Q(
                        status__in=(RefundStatus.PENDING, RefundStatus.FAILED),
                        provider_submission_started_at__isnull=False,
                        provider_refund_id="",
                    ),
                    "verification",
                )
            ),
            document=credit_document(Q(status=RefundStatus.REFUNDED)),
            references=(*purchase_references, *REFUND_REFERENCES, "toconline_amend_document_id"),
            **common,
        ),
        project(
            SubscriptionCycle.objects.all(),
            source="cycle_charge",
            kind="subscription",
            date=Coalesce("period_start", "created_at"),
            amount=F("amount_eur"),
            state=F("status"),
            document=payment_document(
                required=Q(status=SubscriptionCycleStatus.PAID, amount_eur__gt=0)
            ),
            references=(*cycle_references, "toconline_sale_document_id"),
            extra_search=cycle_search,
            **common,
        ),
        project(
            SubscriptionCycle.objects.exclude(refund_status=RefundStatus.NOT_REQUESTED),
            source="cycle_refund",
            kind="subscription",
            date=Coalesce(
                "refunded_at", "provider_submission_started_at", Subquery(cycle_refund_request)
            ),
            amount=F("refund_amount_eur"),
            state=refund_state("refund_status"),
            issue=status_case(
                (
                    Q(
                        refund_status__in=(RefundStatus.PENDING, RefundStatus.FAILED),
                        provider_submission_started_at__isnull=False,
                        provider_refund_id="",
                    ),
                    "verification",
                )
            ),
            document=credit_document(
                Q(refund_status=RefundStatus.REFUNDED), error_field="refund_error"
            ),
            references=(*cycle_references, *REFUND_REFERENCES, "toconline_amend_document_id"),
            extra_search=cycle_search,
            **common,
        ),
    ]


def movement_queryset(filters, now):
    query = " ".join(filters.get("q", "").split())
    project = partial(movement, filters={**filters, "q": query})
    rows = hotel_movements(project, now, query)
    if filters.get("type") != "hotel":
        rows.extend(activity_movements(project, now, query))
    return (
        rows[0]
        .union(*rows[1:], all=True)
        .order_by("move_rank", "-move_at", "move_source", "-move_pk")
    )


def describe_movements(movements):
    quotes = {
        booking.pk: booking
        for booking in Booking.objects.filter(
            pk__in=[row["move_parent"] for row in movements if row["move_source"] == "hotel_quote"]
        ).prefetch_related("stays__services")
    }
    for row in movements:
        source, pk, parent = row["move_source"], row["move_pk"], row["move_parent"]
        kind = row["move_type"]
        is_refund = source in REFUND_SOURCES
        if kind == "hotel":
            detail = reverse("hotel:booking_detail", args=(parent,)) + "#booking-payment-title"
            title = _("Booking #%(number)s") % {"number": parent}
        else:
            route = (
                "backoffice:subscription_detail"
                if kind == "subscription"
                else "backoffice:entitlement_detail"
            )
            detail = reverse(route, args=(parent,))
            if source in ("cycle_charge", "cycle_refund"):
                detail += f"#billing-cycle-{pk}"
            elif source == "activity_refund":
                detail += f"#purchase-refund-{pk}"
            title = row["move_name"]
        pdf = ""
        if row["move_document"] == "issued" and (source, kind) != (
            "activity_charge",
            "subscription",
        ):
            pdf = document_url(source, pk, parent)
        if source == "hotel_quote":
            row["move_amount"] = quotes[parent].total_price_eur if parent in quotes else None
        state = row["move_state"]
        if row["move_rank"] < 2:
            tone = "danger"
        elif row["move_rank"] == 2:
            tone = "warning"
        elif state in ("paid", "refunded"):
            tone = "success"
        else:
            tone = "neutral"
        issue = row["move_issue"]
        document = row["move_document"]
        if state == "disputed":
            payment_help = PAYMENT_HELP[state]
        elif source == "hotel_charge" and issue == "verification":
            payment_help = _(
                "The payment link submission is unconfirmed. Use Check payment status if available "
                "on the booking, or check Easypay before sending another link."
            )
        elif issue:
            payment_help = PAYMENT_ISSUE_HELP[issue]
        elif state == "paid" and kind in PAID_ACTIVITY_HELP:
            payment_help = PAID_ACTIVITY_HELP[kind]
        else:
            payment_help = PAYMENT_HELP[state]
        row.update(
            title=title,
            detail=detail,
            reference=row["move_name"] if source == "hotel_capture_refund_review" else "",
            pdf=pdf,
            is_refund=is_refund,
            type_label=TYPES[kind],
            state_label=STATES[state],
            issue_label=ISSUES.get(issue) or REVIEW_NOTES.get(issue),
            document_label=DOCUMENTS.get(document),
            payment_help=payment_help,
            fiscal_help=None
            if (state, document) == ("disputed", "missing")
            else FISCAL_HELP.get(document),
            tone=tone,
        )


def document_url(source, pk, parent):
    paths = {
        "hotel_charge": ("hotel:booking_pdf", (parent,)),
        "hotel_refund": ("hotel:booking_refund_pdf", (parent, pk)),
        "activity_charge": ("activities:purchase_document_pdf", (parent,)),
        "activity_refund": ("activities:purchase_refund_document_pdf", (pk,)),
        "cycle_charge": ("activities:subscription_cycle_pdf", (pk,)),
        "cycle_refund": ("activities:subscription_cycle_credit_pdf", (pk,)),
    }
    target = paths.get(source)
    return reverse(target[0], args=target[1]) if target else ""


class PaymentsView(StaffRequiredMixin, View):
    def get(self, request):
        now = timezone.now()
        filters = PaymentsFilterForm(request.GET or None)
        valid = not filters.is_bound or filters.is_valid()
        movements = movement_queryset(getattr(filters, "cleaned_data", {}), now)
        if not valid:
            movements = movements.none()
        paginator = Paginator(movements, 25)
        page = paginator.get_page(request.GET.get("page"))
        rows = list(page.object_list)
        describe_movements(rows)
        next_query = urlencode({"next": request.get_full_path()})
        for row in rows:
            detail, marker, fragment = row["detail"].partition("#")
            row["detail"] = f"{detail}?{next_query}{marker}{fragment}"
        attention_webhooks = (
            EasypayWebhook.objects.filter(processed_at__isnull=True)
            .filter(
                ~Q(last_failure="")
                | Q(lease_until__lte=now)
                | Q(process_after__lt=now - timedelta(minutes=5), lease_until__isnull=True)
            )
            .order_by("-received_at", "-pk")
        )
        webhook_page = Paginator(attention_webhooks, 10).get_page(request.GET.get("webhook_page"))
        outstanding_fiscal_rejections = FiscalSubmissionRejection.objects.filter(
            resolved_at__isnull=True,
            retry_started_at__isnull=True,
        ).order_by("-rejected_at", "-pk")
        rejection_page = Paginator(outstanding_fiscal_rejections, 10).get_page(
            request.GET.get("rejection_page")
        )
        return render(
            request,
            "backoffice/payments.html",
            {
                "filter_form": filters,
                "show_advanced_filters": bool(
                    filters.errors
                    or any(request.GET.get(field) for field in ("type", "start", "end"))
                    or request.GET.get("state") not in (None, "", "attention")
                ),
                "rows": rows,
                "page_obj": page,
                "paginator": paginator,
                "is_paginated": page.has_other_pages(),
                "webhook_page": webhook_page,
                "webhook_checked_at": now,
                "rejection_page": rejection_page,
            },
        )
