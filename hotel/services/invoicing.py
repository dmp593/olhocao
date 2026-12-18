import logging
from collections.abc import Mapping
from dataclasses import dataclass, replace
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from django.db import transaction
from django.utils.translation import gettext as _

from hotel.models import (
    Booking,
    BookingDocumentStatus,
    BookingEvent,
    BookingEventType,
    BookingRefund,
    BookingRefundStatus,
    CatalogItemType,
    CatalogSyncStatus,
    CreditNoteSubmission,
    FiscalSubmissionRejection,
    PaymentStatus,
)
from hotel.services.billing_identity import (
    HISTORICAL_BILLING_REVIEW,
    HistoricalBillingReview,
    billing_payload_for_submission,
    historical_tax_identity,
    snapshot_from_verified_document,
)
from hotel.services.checkout_prices import BookingCurrencyReview, booking_currency_error
from hotel.services.fiscal_recovery import (
    authorize_fiscal_resubmission,
    resolve_fiscal_rejections,
    submit_tracked_fiscal_document,
)
from hotel.services.payment_lifecycle import booking_sale_attempts
from olhocao.integrations.toconline import (
    FISCAL_LINES_MISMATCH,
    FISCAL_RATE_LIMITED,
    FISCAL_SUBMISSION_REJECTED,
    FISCAL_SUBMISSION_UNCERTAIN,
    FiscalDocumentIdentity,
    FiscalLinesMismatch,
    FiscalSubmissionRejected,
    FiscalSubmissionUncertain,
    TocOnlineGatewayError,
    TocOnlineRateLimited,
    find_verified_sales_document,
    fiscal_payload_line,
    read_fiscal_lines,
    sales_document_fiscal_identity,
    toconline_gateway,
    verify_sales_document,
)
from olhocao.integrations.toconline_customer_identity import local_tax_identity

logger = logging.getLogger(__name__)

CENT = Decimal("0.01")
SETTLEMENT_PRECISION = Decimal("0.0001")
HISTORICAL_CREDIT_REVIEW = "A historical credit requires manual fiscal line reconciliation."


class HistoricalCreditReview(ValueError):
    pass


class FiscalSettlementPrecisionError(ValueError):
    """A VAT-inclusive line total cannot be represented with the provider's precision."""


PAYMENT_MECHANISM_BY_EASYPAY_METHOD = {
    "CC": "CC",
    "AP": "CC",
    "GP": "CC",
    "MB": "MB",
    "MBW": "MB",
    "DD": "DDA",
    "VI": "TR",
}


def issue_booking_document(booking, *, client=toconline_gateway, rejection_id=None):
    locked = None
    try:
        with transaction.atomic(durable=True):
            locked = _lock_booking(booking.pk)
            _require_captured_booking_payment(locked)
            if locked.toconline_sale_document_id and rejection_id is None:
                _mark_booking_document_issued(locked, locked.toconline_sale_document_id)
                return locked.toconline_sale_document_id
            lines = _booking_fiscal_lines(locked)
            identity = replace(
                booking_sale_identity(locked, check_customer=True),
                lines=_booking_line_expectations(lines),
            )
            document_id = find_verified_sales_document(client, identity)
            if document_id is not None:
                require_unassigned_document(locked, document_id)
                recover_billing_snapshot(locked, client, document_id, identity)
                _mark_booking_document_issued(locked, document_id)
                resolve_fiscal_rejections(identity.reference)
                return document_id
            if locked.toconline_sale_document_id:
                verify_sales_document(client, locked.toconline_sale_document_id, identity)
                return locked.toconline_sale_document_id
            if error := booking_currency_error(locked):
                raise BookingCurrencyReview(error)
            details = billing_payload_for_submission(client, locked)
            identity = replace(
                identity,
                customer_id=details.get("customer_id", ""),
                customer_country=details.get("customer_country", ""),
            )
            payload = _sale_document_payload(locked, identity.reference, details, lines)
            identity = replace(identity, lines=_booking_line_expectations(lines, submitting=True))
            reserve_fiscal_submission(locked, identity=identity, rejection_id=rejection_id)

        document_id = submit_tracked_fiscal_document(client, identity, payload)
        with transaction.atomic():
            locked = _lock_booking(booking.pk)
            require_unassigned_document(locked, document_id)
            _mark_booking_document_issued(locked, document_id)
            resolve_fiscal_rejections(identity.reference)
            return document_id
    except Exception as exc:
        if locked is not None:
            record_sale_issuance_failure(booking, exc)
        raise


def reserve_fiscal_submission(target, *, identity, rejection_id=None):
    if (
        rejection_id is not None
        or target.document_error in (FISCAL_SUBMISSION_UNCERTAIN, FISCAL_SUBMISSION_REJECTED)
        or FiscalSubmissionRejection.objects.filter(
            reference=identity.reference, resolved_at__isnull=True
        ).exists()
    ):
        authorize_fiscal_resubmission(identity, rejection_id)
    target.document_status = BookingDocumentStatus.PENDING
    target.document_error = FISCAL_SUBMISSION_UNCERTAIN
    target.save(update_fields=("document_status", "document_error"))


def require_unassigned_document(target, document_id):
    if target.toconline_sale_document_id and target.toconline_sale_document_id != document_id:
        raise TocOnlineGatewayError("A different fiscal document was already associated.")


def record_sale_issuance_failure(target, exc):
    pending = type(target).objects.filter(pk=target.pk, toconline_sale_document_id="")
    if not isinstance(exc, (FiscalSubmissionRejected, FiscalSubmissionUncertain)):
        pending = pending.exclude(
            document_error__in=(FISCAL_SUBMISSION_UNCERTAIN, FISCAL_SUBMISSION_REJECTED)
        )
    pending.update(
        document_status=BookingDocumentStatus.FAILED,
        document_error=fiscal_document_error("", exc),
    )


def issue_booking_credit_note(
    booking, refund_percentage, *, client=toconline_gateway, rejection_id=None
):
    multiplier = Decimal(str(refund_percentage))
    if not multiplier.is_finite() or not Decimal("0") < multiplier <= Decimal("1"):
        raise ValueError("Document line multiplier must be between 0 and 1.")
    return _issue_booking_credit(
        client, booking.pk, multiplier=multiplier, rejection_id=rejection_id
    )


def issue_booking_refund_credit_note(refund, *, client=toconline_gateway, rejection_id=None):
    """Issue one corrective document for a confirmed booking refund."""
    try:
        return _issue_booking_credit(
            client,
            refund.payment_attempt.booking_id,
            refund_id=refund.pk,
            rejection_id=rejection_id,
        )
    except Exception as exc:
        with transaction.atomic():
            target = BookingRefund.objects.select_for_update().get(pk=refund.pk)
            if not target.toconline_amend_document_id:
                target.document_error = fiscal_document_error(target.document_error, exc)
                target.save(update_fields=("document_error",))
        raise


def _lock_booking(booking_id):
    return Booking.objects.select_for_update().get(pk=booking_id)


def booking_sale_identity(booking, *, check_customer=False):
    return sale_identity(
        booking.billing_customer_snapshot,
        _sale_reference(booking),
        booking.total_price_eur,
        check_customer=check_customer,
    )


def sale_identity(snapshot, reference, amount, *, check_customer=False):
    identity = {}
    if not isinstance(snapshot, Mapping):
        raise HistoricalBillingReview(HISTORICAL_BILLING_REVIEW)
    fiscal = historical_tax_identity(snapshot)
    if fiscal.tax_number or fiscal.country or snapshot.get("name"):
        identity = {
            "tax_number": fiscal.tax_number,
            "customer_country": fiscal.country if snapshot.get("customer_country") else "",
            "customer_name": snapshot.get("name", ""),
            "customer_id": snapshot.get("fiscal_customer_id", ""),
            "verify_empty_tax_number": (
                not fiscal.tax_number and (check_customer or "tax_number" in snapshot)
            ),
        }
    return FiscalDocumentIdentity(reference, "FR", amount, **identity)


def recover_billing_snapshot(target, client, document_id, identity):
    if "fiscal_customer_id" not in target.billing_customer_snapshot:
        original = verify_sales_document(client, document_id, identity)
        observed = snapshot_from_verified_document(original)
        snapshot = target.billing_customer_snapshot or observed
        if snapshot.get("name"):
            target.billing_customer_snapshot = {
                **snapshot,
                "customer_country": observed["customer_country"],
                "fiscal_customer_id": str(original.get("customer_id") or ""),
            }
            target.save(update_fields=("billing_customer_snapshot",))


def credit_identity(client, sale_id, sale, reference, amount, *, check_customer=True):
    if not sale_id:
        raise ValueError("The original fiscal sale document is unavailable.")
    attributes = verify_sales_document(client, sale_id, sale)
    parent_reference = attributes["document_no"]
    if amount is not None and (amount <= 0 or amount > sale.amount):
        raise ValueError("The refund is outside the original fiscal sale amount.")
    identity = {}
    if check_customer:
        fiscal = sales_document_fiscal_identity(attributes)
        identity = {
            "customer_id": str(attributes.get("customer_id") or ""),
            "tax_number": fiscal.tax_number,
            "customer_name": attributes.get("customer_business_name") or "",
        }
        if not any(identity.values()):
            raise TocOnlineGatewayError("The original fiscal customer could not be verified.")
        if not identity["tax_number"] and not identity["customer_name"]:
            raise TocOnlineGatewayError("The final-consumer name could not be verified.")
        identity["customer_country"] = fiscal.country
        identity["verify_empty_tax_number"] = not identity["tax_number"]
    credit = FiscalDocumentIdentity(
        reference,
        "NC",
        amount,
        parent_reference,
        **identity,
        maximum_amount=sale.amount,
        excluded_document_id=str(sale_id),
    )
    return credit, attributes


def current_credit_note_id(target, sale_id):
    credited_id = target.toconline_amend_document_id
    if credited_id and str(credited_id) == str(sale_id):
        raise TocOnlineGatewayError("A credit note must have a different identifier from its sale.")
    return credited_id


def existing_credit_submission(identity):
    claim = CreditNoteSubmission.objects.filter(reference=identity.reference).first()
    if claim and (
        claim.original_document_id != identity.excluded_document_id
        or claim.amount_eur != identity.amount
    ):
        raise TocOnlineGatewayError(
            "The submitted credit note does not match the confirmed refund."
        )
    return claim


def mark_credit_notes_awaiting_verification(targets, reference_for):
    targets = list(targets)
    refs = {
        reference_for(target): target
        for target in targets
        if not target.toconline_amend_document_id
    }
    for reference in CreditNoteSubmission.objects.filter(reference__in=refs).values_list(
        "reference", flat=True
    ):
        refs[reference].credit_note_verification_pending = True
    return targets


def reserve_credit_submission(
    identity, *, booking=None, allocation=None, previously_uncertain=False, rejection_id=None
):
    claim = existing_credit_submission(identity)
    if claim:
        authorize_fiscal_resubmission(identity, rejection_id)
        return
    if previously_uncertain or rejection_id is not None:
        raise FiscalSubmissionUncertain(FISCAL_SUBMISSION_UNCERTAIN)
    CreditNoteSubmission.objects.create(
        reference=identity.reference,
        original_document_id=identity.excluded_document_id,
        amount_eur=identity.amount,
        booking=booking,
        line_credits_cents=allocation or {},
    )


def save_credit_note_id(target, sale_id, document_id):
    already_issued = current_credit_note_id(target, sale_id)
    if str(document_id) == str(sale_id) or (already_issued and already_issued != document_id):
        raise TocOnlineGatewayError("The credit note identifier does not match the refund.")
    target.toconline_amend_document_id = document_id
    fields = ["toconline_amend_document_id"]
    if isinstance(target, BookingRefund):
        target.document_error = ""
        fields.append("document_error")
    target.save(update_fields=fields)


def credit_payload(identity, original_sale, *, lines, notes):
    payload = {
        "document_type": "NC",
        "parent_document_reference": identity.parent_reference,
        "vat_included_prices": True,
        "external_reference": identity.reference,
        "lines": lines,
        "notes": notes,
    }
    for field in ("customer_id", "customer_business_name"):
        if original_sale.get(field):
            payload[field] = original_sale[field]
    fiscal = local_tax_identity(identity.tax_number, identity.customer_country)
    if fiscal.number:
        payload["customer_tax_registration_number"] = fiscal.number
    if fiscal.country:
        payload["customer_country"] = fiscal.country
    return payload


def booking_legacy_credit_reference(booking):
    return f"{_sale_reference(booking)}-REFUND"


def booking_refund_reference(refund):
    return f"OLHOCAO-BOOKING-REFUND-{refund.pk}"


def legacy_refund_amount(booking):
    payment = _confirmed_legacy_refund(booking)
    return payment.refund_amount_eur if payment else None


def _confirmed_legacy_refund(booking):
    return (
        booking_sale_attempts(booking)
        .filter(
            status=PaymentStatus.REFUNDED,
            refund_amount_eur__isnull=False,
            refunded_at__isnull=False,
        )
        .order_by("refunded_at", "pk")
        .first()
    )


def _is_booking_sale_payment(booking, payment):
    return booking_sale_attempts(booking).filter(pk=payment.pk).exists()


def _sale_document_payload(booking, reference, details, lines):
    return {
        "document_type": "FR",
        "vat_included_prices": True,
        **details,
        "external_reference": reference,
        "payment_mechanism": _payment_mechanism(booking),
        "lines": [payload for line in lines for payload in line.payloads(line.net)],
    }


@dataclass(frozen=True)
class BookingFiscalLine:
    key: str
    fields: dict
    gross: Decimal
    net: Decimal
    item_code: str
    snapshot_item_id: str
    tax_percentage: Decimal | None = None

    def payloads(self, amount):
        return [
            {**self.fields, "quantity": quantity, **discount}
            for quantity, discount in _quantity_settlements(
                Decimal(str(self.fields["unit_price"])), self.fields["quantity"], amount
            )
        ]

    def expectation(self, fields, *, submitting):
        return fiscal_payload_line(
            fields,
            item_code=self.item_code,
            item_id="" if submitting else self.snapshot_item_id,
            tax_percentage=self.tax_percentage,
            may_omit_item_id=not submitting,
        )


def _booking_line_expectations(lines, *, allocation=None, submitting=False):
    return tuple(
        line.expectation(payload, submitting=submitting)
        for line in lines
        if allocation is None or allocation[line.key]
        for payload in line.payloads(
            line.net if allocation is None else allocation[line.key] * CENT
        )
    )


def original_fiscal_line(expected, receipt_lines):
    observations = {
        (line.item_id, line.item_code, line.tax_code, line.tax_percentage)
        for line in receipt_lines
        if expected.matches_item(line, allow_missing_id=True)
    }
    if len(observations) != 1:
        raise HistoricalCreditReview(HISTORICAL_CREDIT_REVIEW)
    return observations.pop()


def _booking_line_from_receipt(line, receipt_lines):
    if not receipt_lines:
        return line
    expected = line.expectation(line.fields, submitting=False)
    item_id, item_code, tax_code, tax_percentage = original_fiscal_line(expected, receipt_lines)
    fields = {**line.fields, "tax_code": tax_code}
    if fields.get("item_id") != item_id:
        fields.pop("item_id", None)
    return replace(
        line,
        fields=fields,
        snapshot_item_id=item_id or line.snapshot_item_id,
        item_code=line.item_code or item_code,
        tax_percentage=tax_percentage,
    )


def validate_booking_fiscal_lines(booking, *, target_total=None, discount_allocation=None):
    total = booking.total_price_eur if target_total is None else target_total
    if total > 0:
        for line in _booking_fiscal_lines(
            booking, target_total=total, discount_allocation=discount_allocation
        ):
            line.payloads(line.net)


def _booking_fiscal_lines(booking, *, target_total=None, discount_allocation=None):
    if target_total is None:
        target_total = booking.total_price_eur

    def discount(key, saved):
        return saved if discount_allocation is None else discount_allocation.get(key, Decimal("0"))

    lines = []
    stays = (
        booking.stays.select_related("pet", "catalog_item")
        .prefetch_related("services__catalog_item")
        .order_by("pk")
    )
    for stay in stays:
        key = f"stay:{stay.pk}"
        lines.append(
            _booking_fiscal_line(
                key,
                item_type=stay.toconline_item_type,
                item_id=_usable_toconline_item_id(
                    stay.catalog_item, stay.toconline_item_type, stay.toconline_item_id
                ),
                item_code=stay.item_code_snapshot,
                snapshot_item_id=stay.toconline_item_id,
                tax_code=stay.tax_code_snapshot,
                description=f"{stay.stay_name} ({stay.pet.name})",
                quantity=stay.duration_days,
                unit_price=stay.unit_price_eur,
                discount_amount=discount(key, stay.discount_amount_eur_snapshot),
            )
        )
        for service in sorted(stay.services.all(), key=lambda service: service.pk):
            key = f"service:{service.pk}"
            lines.append(
                _booking_fiscal_line(
                    key,
                    item_type=service.toconline_item_type,
                    item_id=_usable_toconline_item_id(
                        service.catalog_item, service.toconline_item_type, service.toconline_item_id
                    ),
                    item_code=service.item_code_snapshot,
                    snapshot_item_id=service.toconline_item_id,
                    tax_code=service.tax_code_snapshot,
                    description=f"{service.service_name} ({stay.pet.name})",
                    quantity=service.quantity,
                    unit_price=service.unit_price_eur,
                    discount_amount=discount(key, service.discount_amount_eur_snapshot),
                )
            )

    if not lines:
        raise ValueError("A booking document requires at least one line.")
    if sum((line.net for line in lines), Decimal("0")) != target_total:
        raise ValueError("Booking fiscal lines do not match the captured booking total.")
    return lines


def _booking_fiscal_line(
    key,
    *,
    item_type,
    item_id,
    item_code,
    snapshot_item_id,
    tax_code,
    description,
    quantity,
    unit_price,
    discount_amount,
):
    if item_type not in CatalogItemType.values:
        raise ValueError("The historical fiscal item type is unavailable.")
    line = {
        "item_type": item_type,
        "description": description,
        "quantity": quantity,
        "unit_price": float(unit_price),
    }
    if item_id:
        line["item_id"] = item_id
    if tax_code:
        line["tax_code"] = tax_code
    elif not item_id:
        raise ValueError("The original booking tax code is unavailable.")
    gross_amount = unit_price * quantity
    if discount_amount < Decimal("0") or discount_amount > gross_amount:
        raise ValueError("Document line discount is outside the gross line amount.")
    return BookingFiscalLine(
        key, line, gross_amount, gross_amount - discount_amount, item_code, snapshot_item_id
    )


def settlement(gross, amount):
    if not Decimal("0") <= amount <= gross:
        raise ValueError("The fiscal document amount is outside the original line price.")
    if amount == gross:
        return {}
    percentage = ((gross - amount) * 100 / gross).quantize(
        SETTLEMENT_PRECISION,
        rounding=ROUND_HALF_UP,
    )
    discount = gross * percentage / 100
    if (gross - discount).quantize(
        CENT, rounding=ROUND_HALF_UP
    ) != amount or gross - discount.quantize(CENT, rounding=ROUND_HALF_UP) != amount:
        raise FiscalSettlementPrecisionError(
            _("The fiscal amount cannot be expressed with this settlement precision.")
        )
    return {"settlement_expression": format(percentage, "f").rstrip("0").rstrip(".")}


def _quantity_settlements(unit_price, quantity, amount):
    try:
        return [(quantity, settlement(unit_price * quantity, amount))]
    except FiscalSettlementPrecisionError:
        if quantity == 1:
            raise

    # Divide the target into cent amounts as evenly as possible across the units.
    # A smaller group reduces the fraction of a cent lost when rounding the percentage.
    cents_per_unit, extra_cents = divmod(_cents(amount), quantity)
    groups = []
    for count, unit_cents in (
        (quantity - extra_cents, cents_per_unit),
        (extra_cents, cents_per_unit + 1),
    ):
        if count:
            groups.extend(_equal_unit_settlements(unit_price, count, unit_cents * CENT))
    return groups


def _equal_unit_settlements(unit_price, quantity, net_unit_price):
    try:
        return [(quantity, settlement(unit_price * quantity, net_unit_price * quantity))]
    except FiscalSettlementPrecisionError:
        if quantity == 1:
            raise
        smaller = quantity // 2
        return [
            *_equal_unit_settlements(unit_price, smaller, net_unit_price),
            *_equal_unit_settlements(unit_price, quantity - smaller, net_unit_price),
        ]


def _issue_booking_credit(
    client, booking_id, *, refund_id=None, multiplier=None, rejection_id=None
):
    with transaction.atomic(durable=True):
        booking = _lock_booking(booking_id)
        sale_id = booking.toconline_sale_document_id
        target = _credit_note_booking_target(booking, refund_id)
        current_credit_id = current_credit_note_id(target, sale_id)
        if current_credit_id and rejection_id is None:
            return current_credit_id
        if refund_id is not None:
            if target.status != BookingRefundStatus.REFUNDED or not target.refunded_at:
                raise ValueError("The provider refund has not been confirmed.")
            if not _is_booking_sale_payment(booking, target.payment_attempt):
                raise ValueError("The refund does not correct this booking's fiscal sale.")
            amount = target.amount_eur
            reference = booking_refund_reference(target)
            notes = f"Booking refund {target.pk}"
        else:
            payment = _confirmed_legacy_refund(booking)
            amount = (
                payment.refund_amount_eur
                if payment
                else (booking.total_price_eur * multiplier).quantize(CENT, rounding=ROUND_HALF_UP)
            )
            reference = booking_legacy_credit_reference(booking)
            notes = f"Booking {booking.pk} cancellation"

        lines = _booking_fiscal_lines(booking)
        sale = replace(
            booking_sale_identity(booking),
            lines=_booking_line_expectations(lines),
            allow_legacy_lines=True,
        )
        identity, parent = credit_identity(client, sale_id, sale, reference, amount)
        if "lines" in parent:
            receipt_lines = read_fiscal_lines(parent, allow_legacy=True)
            lines = [_booking_line_from_receipt(line, receipt_lines) for line in lines]
        claim = existing_credit_submission(identity)
        existing_identity = (
            replace(
                identity,
                lines=_booking_line_expectations(lines, allocation=claim.line_credits_cents),
            )
            if claim
            else identity
        )
        document_id = find_verified_sales_document(client, existing_identity)
        if document_id is not None:
            if claim:
                allocation = claim.line_credits_cents
            else:
                _, allocation = _recover_historical_credit(client, document_id, identity, lines)
            _finish_booking_credit(booking, target, sale_id, reference, document_id, allocation)
            return document_id
        if current_credit_id:
            verify_sales_document(client, current_credit_id, existing_identity)
            return current_credit_id

        previously_uncertain = refund_id is not None and target.document_error in (
            FISCAL_SUBMISSION_UNCERTAIN,
            FISCAL_SUBMISSION_REJECTED,
        )
        if claim and rejection_id is None:
            authorize_fiscal_resubmission(identity, None)
        allocation = (
            claim.line_credits_cents
            if claim
            else _booking_refund_allocation(client, booking, lines, identity)
        )
        payload = credit_payload(
            identity,
            parent,
            lines=[
                payload
                for line in lines
                if allocation[line.key]
                for payload in line.payloads(allocation[line.key] * CENT)
            ],
            notes=notes,
        )
        identity = replace(
            identity,
            lines=_booking_line_expectations(lines, allocation=allocation, submitting=True),
        )
        reserve_credit_submission(
            identity,
            booking=booking,
            allocation=allocation,
            previously_uncertain=previously_uncertain,
            rejection_id=rejection_id,
        )

    document_id = submit_tracked_fiscal_document(client, identity, payload)
    with transaction.atomic():
        booking = _lock_booking(booking_id)
        target = _credit_note_booking_target(booking, refund_id)
        _finish_booking_credit(booking, target, sale_id, reference, document_id, allocation)
    return document_id


def _credit_note_booking_target(booking, refund_id):
    if refund_id is None:
        return booking
    return (
        BookingRefund.objects.select_for_update()
        .select_related("payment_attempt")
        .get(
            pk=refund_id,
            payment_attempt__booking=booking,
        )
    )


def _finish_booking_credit(booking, target, sale_id, reference, document_id, allocation):
    if booking.toconline_sale_document_id != sale_id:
        raise TocOnlineGatewayError("The original fiscal sale document changed.")
    save_credit_note_id(target, sale_id, document_id)
    resolve_fiscal_rejections(reference)
    BookingEvent.objects.get_or_create(
        booking=booking,
        event_type=BookingEventType.DOCUMENT_ISSUED,
        details={
            "credit_reference": reference,
            "credit_document_id": document_id,
            "line_credits_cents": allocation,
        },
    )


def _booking_refund_allocation(client, booking, lines, identity):
    balances = {line.key: _cents(line.net) for line in lines}
    confirmed = {}
    legacy_uncertain_refs = set()
    refunds = BookingRefund.objects.filter(
        payment_attempt__booking=booking,
        status=BookingRefundStatus.REFUNDED,
    ).select_related("payment_attempt")
    for refund in refunds:
        if _is_booking_sale_payment(booking, refund.payment_attempt):
            reference = booking_refund_reference(refund)
            confirmed[reference] = (
                refund.refunded_at or refund.requested_at,
                refund.pk,
                refund.amount_eur,
                refund.toconline_amend_document_id,
            )
            if (
                not refund.toconline_amend_document_id
                and refund.document_error == FISCAL_SUBMISSION_UNCERTAIN
            ):
                legacy_uncertain_refs.add(reference)
    legacy_reference = booking_legacy_credit_reference(booking)
    legacy = _confirmed_legacy_refund(booking)
    if legacy:
        confirmed[legacy_reference] = (
            legacy.refunded_at,
            0,
            legacy.refund_amount_eur,
            booking.toconline_amend_document_id,
        )

    fixed = {}
    recorded = {
        event.details["credit_reference"]: event.details["line_credits_cents"]
        for event in booking.events.filter(
            event_type=BookingEventType.DOCUMENT_ISSUED,
            details__line_credits_cents__isnull=False,
        )
    }
    for claim in booking.credit_note_submissions.all():
        if claim.original_document_id != identity.excluded_document_id:
            raise HistoricalCreditReview(HISTORICAL_CREDIT_REVIEW)
        _subtract_credit(balances, claim.line_credits_cents, claim.amount_eur)
        fixed[claim.reference] = claim.line_credits_cents
    if legacy_uncertain_refs - fixed.keys():
        raise HistoricalCreditReview(HISTORICAL_CREDIT_REVIEW)

    if legacy is None and booking.toconline_amend_document_id and legacy_reference not in fixed:
        amount, allocation = _recover_historical_credit(
            client,
            booking.toconline_amend_document_id,
            replace(identity, reference=legacy_reference, amount=None),
            lines,
        )
        _subtract_credit(balances, allocation, amount)
        fixed[legacy_reference] = allocation

    for reference, (_date, _pk, amount, document_id) in confirmed.items():
        if reference in fixed or not document_id:
            continue
        allocation = recorded.get(reference)
        if allocation is None:
            _, allocation = _recover_historical_credit(
                client,
                document_id,
                replace(identity, reference=reference, amount=amount),
                lines,
            )
        _subtract_credit(balances, allocation, amount)
        fixed[reference] = allocation

    if identity.reference in fixed:
        return fixed[identity.reference]
    for reference, confirmation in sorted(confirmed.items(), key=lambda item: item[1][:2]):
        if reference not in fixed:
            amount = confirmation[2]
            allocation = _allocate_credit(balances, amount)
            if reference == identity.reference:
                return allocation
            _subtract_credit(balances, allocation, amount)
    return _allocate_credit(balances, identity.amount)


def _recover_historical_credit(client, document_id, identity, lines):
    try:
        document = verify_sales_document(client, document_id, identity)
        remote_lines = read_fiscal_lines(document, allow_legacy=True)
        expected = {line.key: line.expectation(line.fields, submitting=False) for line in lines}
        quantities = dict.fromkeys(expected, Decimal("0"))
        allocation = dict.fromkeys(expected, 0)
        for remote in remote_lines:
            matches = [key for key, line in expected.items() if line.matches_item(remote)]
            if len(matches) != 1:
                raise HistoricalCreditReview(HISTORICAL_CREDIT_REVIEW)
            key = matches[0]
            quantities[key] += remote.quantity
            allocation[key] += _cents(remote.amount)
        if any(
            quantities[line.key] > expected[line.key].quantity
            or allocation[line.key] > _cents(line.net)
            for line in lines
        ):
            raise HistoricalCreditReview(HISTORICAL_CREDIT_REVIEW)
    except TocOnlineRateLimited:
        raise
    except (TocOnlineGatewayError, InvalidOperation):
        raise HistoricalCreditReview(HISTORICAL_CREDIT_REVIEW) from None
    return Decimal(str(document["gross_total"])), allocation


def _cents(amount):
    cents = amount / CENT
    if not cents.is_finite() or cents != cents.to_integral_value():
        raise ValueError("The fiscal amount must be in whole cents.")
    return int(cents)


def _allocate_credit(balances, amount):
    cents = _cents(amount)
    available = sum(balances.values())
    if not 0 < cents <= available:
        raise ValueError("The refund exceeds the remaining fiscal line balances.")
    shares = {}
    remainders = {}
    for key, balance in balances.items():
        shares[key], remainders[key] = divmod(cents * balance, available)
    unallocated = cents - sum(shares.values())
    for key in sorted(remainders, key=remainders.get, reverse=True)[:unallocated]:
        shares[key] += 1
    return shares


def _subtract_credit(balances, allocation, amount):
    if (
        allocation.keys() != balances.keys()
        or any(
            type(cents) is not int or not 0 <= cents <= balances[key]
            for key, cents in allocation.items()
        )
        or sum(allocation.values()) != _cents(amount)
    ):
        raise ValueError("The recorded fiscal line allocation is invalid.")
    for key, cents in allocation.items():
        balances[key] -= cents


def _usable_toconline_item_id(catalog_item, original_type, original_id):
    if (
        catalog_item.toconline_id
        and (not original_id or catalog_item.toconline_id == original_id)
        and catalog_item.toconline_type == original_type
        and catalog_item.sync_status == CatalogSyncStatus.SYNCED
        and catalog_item.remote_deleted_at is None
    ):
        return catalog_item.toconline_id
    return ""


def _payment_mechanism(booking):
    payment = booking_sale_attempts(booking).first()
    if not payment:
        return "TR"
    return PAYMENT_MECHANISM_BY_EASYPAY_METHOD.get(payment.payment_method, "TR")


def _require_captured_booking_payment(booking):
    """Reject invoice creation unless the current booking total was captured."""
    if booking.total_price_eur <= Decimal("0.00"):
        raise ValueError("A complimentary booking has no payment document to issue.")
    if not booking_sale_attempts(booking).exists():
        raise ValueError("The current booking total has no confirmed payment capture.")


def _mark_booking_document_issued(booking, document_id):
    booking.toconline_sale_document_id = str(document_id)
    booking.document_status = BookingDocumentStatus.ISSUED
    booking.document_error = ""
    booking.save(
        update_fields=(
            "toconline_sale_document_id",
            "document_status",
            "document_error",
            "updated_at",
        )
    )
    BookingEvent.objects.get_or_create(
        booking=booking,
        event_type=BookingEventType.DOCUMENT_ISSUED,
        details={"document_id": str(document_id)},
    )


def _sale_reference(booking):
    return f"OLHOCAO-BOOKING-{booking.pk}"


def fiscal_document_error(previous_error, exc):
    if isinstance(exc, FiscalSubmissionRejected):
        return FISCAL_SUBMISSION_REJECTED
    if isinstance(exc, FiscalSubmissionUncertain):
        return FISCAL_SUBMISSION_UNCERTAIN
    if previous_error in (FISCAL_SUBMISSION_UNCERTAIN, FISCAL_SUBMISSION_REJECTED):
        return previous_error
    if isinstance(exc, HistoricalCreditReview):
        return HISTORICAL_CREDIT_REVIEW
    if isinstance(exc, HistoricalBillingReview):
        return HISTORICAL_BILLING_REVIEW
    if isinstance(exc, BookingCurrencyReview):
        return str(exc)
    if isinstance(exc, FiscalLinesMismatch):
        return FISCAL_LINES_MISMATCH
    if isinstance(exc, TocOnlineRateLimited):
        return FISCAL_RATE_LIMITED
    return f"{type(exc).__name__}: Fiscal document issuance failed."
