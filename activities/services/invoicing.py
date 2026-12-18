import logging
from dataclasses import replace
from decimal import Decimal

from django.db import transaction
from django.db.models import Sum

from activities.models import (
    EntitlementRefund,
    OfferingMode,
    RefundStatus,
    ServiceEntitlement,
    SubscriptionCycle,
    SubscriptionCycleStatus,
)
from hotel.models import BookingDocumentStatus, CatalogItemType, CatalogSyncStatus
from hotel.services.billing_identity import billing_payload_for_submission
from hotel.services.fiscal_recovery import resolve_fiscal_rejections, submit_tracked_fiscal_document
from hotel.services.invoicing import (
    PAYMENT_MECHANISM_BY_EASYPAY_METHOD,
    credit_identity,
    credit_payload,
    current_credit_note_id,
    existing_credit_submission,
    fiscal_document_error,
    original_fiscal_line,
    record_sale_issuance_failure,
    recover_billing_snapshot,
    require_unassigned_document,
    reserve_credit_submission,
    reserve_fiscal_submission,
    sale_identity,
    save_credit_note_id,
    settlement,
)
from olhocao.integrations.toconline import (
    FISCAL_SUBMISSION_REJECTED,
    FISCAL_SUBMISSION_UNCERTAIN,
    TocOnlineGatewayError,
    find_verified_sales_document,
    fiscal_payload_line,
    read_fiscal_lines,
    toconline_gateway,
    verify_sales_document,
)

logger = logging.getLogger(__name__)


def issue_activity_document(
    entitlement, *, cycle=None, client=toconline_gateway, rejection_id=None
):
    target = None
    try:
        with transaction.atomic(durable=True):
            entitlement = _lock_entitlement(entitlement.pk)
            if cycle is not None:
                cycle = SubscriptionCycle.objects.select_for_update().get(pk=cycle.pk)
                if cycle.entitlement_id != entitlement.pk:
                    raise ValueError(
                        "The subscription cycle belongs to a different service agreement."
                    )
            target = cycle or entitlement
            if target.toconline_sale_document_id and rejection_id is None:
                return target.toconline_sale_document_id
            _require_captured_activity_payment(entitlement, cycle=cycle)
            identity = activity_sale_identity(entitlement, cycle=cycle, check_customer=True)
            line = _activity_document_line(
                entitlement, entitlement.offering.catalog_item, amount=identity.amount
            )
            terms = fiscal_payload_line(line, item_code=entitlement.item_code_snapshot)
            identity = replace(identity, lines=(replace(terms, may_omit_item_id=True),))
            document_id = find_verified_sales_document(client, identity)
            if document_id is not None:
                require_unassigned_document(target, document_id)
                recover_billing_snapshot(target, client, document_id, identity)
                _mark_activity_document_issued(target, document_id)
                resolve_fiscal_rejections(identity.reference)
                return document_id
            if target.toconline_sale_document_id:
                verify_sales_document(client, target.toconline_sale_document_id, identity)
                return target.toconline_sale_document_id
            details = billing_payload_for_submission(client, target)
            identity = replace(
                identity,
                customer_id=details.get("customer_id", ""),
                customer_country=details.get("customer_country", ""),
                lines=(terms,),
            )
            payload = _activity_sale_payload(entitlement, identity, details, line, cycle=cycle)
            reserve_fiscal_submission(target, identity=identity, rejection_id=rejection_id)

        document_id = submit_tracked_fiscal_document(client, identity, payload)
        with transaction.atomic():
            target = type(target).objects.select_for_update().get(pk=target.pk)
            require_unassigned_document(target, document_id)
            _mark_activity_document_issued(target, document_id)
            resolve_fiscal_rejections(identity.reference)
            return document_id
    except Exception as exc:
        if target is not None:
            record_sale_issuance_failure(target, exc)
        raise


def _lock_entitlement(entitlement_id):
    return (
        ServiceEntitlement.objects.select_for_update()
        .select_related("offering__catalog_offer__catalog_item")
        .get(pk=entitlement_id)
    )


def activity_sale_identity(entitlement, *, cycle=None, check_customer=False):
    reference = (
        f"OLHOCAO-ACTIVITY-CYCLE-{cycle.pk}"
        if cycle is not None
        else f"OLHOCAO-ACTIVITY-PURCHASE-{entitlement.pk}"
    )
    return sale_identity(
        (cycle or entitlement).billing_customer_snapshot,
        reference,
        cycle.amount_eur if cycle is not None else entitlement.total_price_eur,
        check_customer=check_customer,
    )


def activity_cycle_credit_reference(cycle):
    return f"OLHOCAO-ACTIVITY-CYCLE-{cycle.pk}-REFUND"


def activity_refund_reference(refund):
    return f"OLHOCAO-ACTIVITY-PURCHASE-REFUND-{refund.pk}"


def _activity_sale_payload(entitlement, identity, details, line, *, cycle=None):
    return {
        "document_type": "FR",
        "vat_included_prices": True,
        **details,
        "external_reference": identity.reference,
        "payment_mechanism": PAYMENT_MECHANISM_BY_EASYPAY_METHOD.get(
            cycle.payment_method if cycle else entitlement.payment_method,
            "CC",
        ),
        "lines": [line],
    }


def _require_captured_activity_payment(entitlement, *, cycle=None):
    """Keep unpaid or mismatched activity records out of fiscal issuance."""
    if cycle is None:
        if entitlement.offering_mode_snapshot not in {
            OfferingMode.ONE_OFF,
            OfferingMode.PACK,
        }:
            raise ValueError("A subscription document requires a billing cycle.")
        if not entitlement.paid_at or not entitlement.provider_capture_id:
            raise ValueError("The activity purchase has no confirmed payment capture.")
        if entitlement.total_price_eur <= Decimal("0.00"):
            raise ValueError("The activity purchase has no positive paid amount.")
        return

    if cycle.status != SubscriptionCycleStatus.PAID or not cycle.provider_capture_id:
        raise ValueError("The subscription cycle has no confirmed payment capture.")
    if cycle.amount_eur != entitlement.total_price_eur:
        raise ValueError("The subscription cycle amount does not match the contract price.")


def _mark_activity_document_issued(target, document_id):
    target.toconline_sale_document_id = document_id
    target.document_status = BookingDocumentStatus.ISSUED
    target.document_error = ""
    update_fields = [
        "toconline_sale_document_id",
        "document_status",
        "document_error",
    ]
    if isinstance(target, ServiceEntitlement):
        update_fields.append("updated_at")
    target.save(update_fields=update_fields)


def issue_activity_credit_note(cycle, *, client=toconline_gateway, rejection_id=None):
    return _issue_activity_credit(
        client, cycle.entitlement_id, cycle_id=cycle.pk, rejection_id=rejection_id
    )


def issue_entitlement_refund_credit_note(refund, *, client=toconline_gateway, rejection_id=None):
    """Issue one corrective document for a confirmed one-off/pack refund."""
    try:
        return _issue_activity_credit(
            client, refund.entitlement_id, refund_id=refund.pk, rejection_id=rejection_id
        )
    except Exception as exc:
        with transaction.atomic():
            target = EntitlementRefund.objects.select_for_update().get(pk=refund.pk)
            if not target.toconline_amend_document_id:
                target.document_error = fiscal_document_error(target.document_error, exc)
                target.save(update_fields=("document_error",))
        raise


def _issue_activity_credit(
    client, entitlement_id, *, refund_id=None, cycle_id=None, rejection_id=None
):
    with transaction.atomic(durable=True):
        entitlement = _lock_entitlement(entitlement_id)
        target = _credit_note_activity_target(entitlement_id, refund_id, cycle_id)
        sale = target if cycle_id is not None else entitlement
        sale_id = sale.toconline_sale_document_id
        current_credit_id = current_credit_note_id(target, sale_id)
        if current_credit_id and rejection_id is None:
            return current_credit_id
        if cycle_id is not None:
            if (
                target.refund_status != RefundStatus.REFUNDED
                or not target.refunded_at
                or not target.refund_amount_eur
            ):
                raise ValueError("The provider refund has not been confirmed.")
            reference = activity_cycle_credit_reference(target)
            amount = target.refund_amount_eur
            notes = f"Subscription cycle {target.pk} refund"
        else:
            if target.status != RefundStatus.REFUNDED or not target.refunded_at:
                raise ValueError("The provider refund has not been confirmed.")
            credited = entitlement.refunds.filter(status=RefundStatus.REFUNDED).aggregate(
                total=Sum("amount_eur")
            )["total"]
            if credited > entitlement.total_price_eur:
                raise ValueError("The refunds exceed the original activity sale amount.")
            reference = activity_refund_reference(target)
            amount = target.amount_eur
            notes = f"Activity purchase refund {target.pk}"

        sale_identity = activity_sale_identity(
            entitlement, cycle=target if cycle_id is not None else None
        )
        item = entitlement.offering.catalog_item
        sold_line = _activity_document_line(entitlement, item, amount=sale_identity.amount)
        sold_terms = fiscal_payload_line(
            sold_line, item_code=entitlement.item_code_snapshot, may_omit_item_id=True
        )
        sale_identity = replace(sale_identity, lines=(sold_terms,), allow_legacy_lines=True)
        identity, parent = credit_identity(client, sale_id, sale_identity, reference, amount)
        line = _activity_document_line(
            entitlement,
            item,
            description=f"Refund: {entitlement.item_name_snapshot} ({entitlement.pet.name})",
            amount=amount,
        )
        item_code, observed_item_id, tax_percentage = entitlement.item_code_snapshot, "", None
        if "lines" in parent:
            receipt_lines = read_fiscal_lines(parent, allow_legacy=True)
            observed_item_id, observed_item_code, tax_code, tax_percentage = original_fiscal_line(
                sold_terms, receipt_lines
            )
            item_code = item_code or observed_item_code
            line["tax_code"] = tax_code
            if line.get("item_id") != observed_item_id:
                line.pop("item_id", None)
        terms = fiscal_payload_line(line, item_code=item_code, tax_percentage=tax_percentage)
        existing_terms = replace(
            terms, item_id=observed_item_id or terms.item_id, may_omit_item_id=True
        )
        existing_credit_submission(identity)
        existing_identity = replace(identity, lines=(existing_terms,))
        document_id = find_verified_sales_document(client, existing_identity)
        if document_id is not None:
            _finish_activity_credit(target, sale_id, document_id)
            resolve_fiscal_rejections(identity.reference)
            return document_id
        if current_credit_id:
            verify_sales_document(client, current_credit_id, existing_identity)
            return current_credit_id

        payload = credit_payload(identity, parent, lines=[line], notes=notes)
        reserve_credit_submission(
            identity,
            previously_uncertain=(
                refund_id is not None
                and target.document_error
                in (FISCAL_SUBMISSION_UNCERTAIN, FISCAL_SUBMISSION_REJECTED)
            ),
            rejection_id=rejection_id,
        )
        identity = replace(identity, lines=(terms,))

    document_id = submit_tracked_fiscal_document(client, identity, payload)
    with transaction.atomic():
        entitlement = _lock_entitlement(entitlement_id)
        target = _credit_note_activity_target(entitlement_id, refund_id, cycle_id)
        sale = target if cycle_id is not None else entitlement
        if sale.toconline_sale_document_id != sale_id:
            raise TocOnlineGatewayError("The original fiscal sale document changed.")
        _finish_activity_credit(target, sale_id, document_id)
        resolve_fiscal_rejections(identity.reference)
    return document_id


def _credit_note_activity_target(entitlement_id, refund_id, cycle_id):
    if cycle_id is not None:
        return SubscriptionCycle.objects.select_for_update().get(
            pk=cycle_id, entitlement_id=entitlement_id
        )
    return EntitlementRefund.objects.select_for_update().get(
        pk=refund_id, entitlement_id=entitlement_id
    )


def _finish_activity_credit(target, sale_id, document_id):
    save_credit_note_id(target, sale_id, document_id)
    if isinstance(target, EntitlementRefund) and target.document_error:
        target.document_error = ""
        target.save(update_fields=("document_error",))


def validate_activity_fiscal_lines(entitlement):
    settlement(entitlement.unit_price_eur_snapshot, entitlement.total_price_eur)


def _activity_document_line(entitlement, item, *, description=None, amount=None):
    gross_amount = Decimal(str(entitlement.unit_price_eur_snapshot))
    desired_amount = Decimal(str(entitlement.total_price_eur if amount is None else amount))
    if desired_amount <= Decimal("0.00") or desired_amount > gross_amount:
        raise ValueError("The activity document amount is outside the catalog line price.")
    if entitlement.item_code_snapshot:
        while item and item.item_code != entitlement.item_code_snapshot:
            item = item.supersedes
    if item is None or item.toconline_type not in CatalogItemType.values:
        raise ValueError("The historical fiscal item type is unavailable.")
    line = {
        "item_type": item.toconline_type,
        "description": description or f"{entitlement.item_name_snapshot} ({entitlement.pet.name})",
        "quantity": 1,
        "unit_price": float(gross_amount),
    }
    if (
        item.toconline_id
        and item.sync_status == CatalogSyncStatus.SYNCED
        and item.remote_deleted_at is None
    ):
        line["item_id"] = item.toconline_id
    if entitlement.tax_code_snapshot:
        line["tax_code"] = entitlement.tax_code_snapshot
    elif "item_id" not in line:
        raise ValueError("The original activity tax code is unavailable.")
    line.update(settlement(gross_amount, desired_amount))
    return line
