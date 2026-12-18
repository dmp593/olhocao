from collections.abc import Mapping

from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils.translation import gettext as _

from accounts.billing_identifiers import normalize_billing_phone
from accounts.models import CustomerProfile, CustomerSyncStatus
from olhocao.integrations.toconline import (
    TocOnlineGatewayError,
    sales_document_fiscal_identity,
)
from olhocao.integrations.toconline_customer_identity import (
    local_tax_identity,
    toconline_tax_identity,
)
from olhocao.payment_language import checkout_payment_language, notification_payment_language


class HistoricalBillingReview(ValueError):
    """A captured sale has no trustworthy historical fiscal customer details."""


HISTORICAL_BILLING_REVIEW = "The historical fiscal customer requires manual review."


def snapshot_billing_customer(customer_id):
    profile = CustomerProfile.objects.select_related("user").get(pk=customer_id)
    return billing_snapshot(profile)


def billing_snapshot(profile):
    return {
        "name": profile.user.get_full_name() or profile.user.username,
        "tax_number": profile.tax_number.strip(),
        "customer_id": (
            str(profile.toconline_customer_id or "")
            if profile.toconline_sync_status == CustomerSyncStatus.SYNCED
            else ""
        ),
    }


def normalize_payment_phone(phone):
    normalized = normalize_billing_phone(str(phone or ""))
    return normalized if normalized.startswith("+") else f"+351{normalized}"


def payment_billing_identity(profile, *, language=None):
    """Validate a new payment's contact details and prepare its fiscal snapshot."""
    snapshot = billing_snapshot(profile)
    snapshot["tax_number"] = local_tax_identity(snapshot["tax_number"]).tax_number
    phone = normalize_payment_phone(profile.billing_phone)
    if not profile.user.email:
        raise ValidationError(_("An email address is required to create the payment link."))
    customer = {
        "name": snapshot["name"],
        "email": profile.user.email,
        "phone": phone,
        "language": (
            notification_payment_language(language)
            if language is not None
            else checkout_payment_language()
        ).upper(),
    }
    if snapshot["tax_number"]:
        customer["fiscal_number"] = snapshot["tax_number"]
    return snapshot, customer


def billing_correction_needed(profile, actor):
    try:
        payment_billing_identity(profile)
    except ValidationError as exc:
        return {
            "message": exc.messages[0],
            "url": (
                reverse("backoffice:user_edit", args=[profile.user_id])
                if actor.is_staff
                else reverse("accounts:user_change")
            ),
        }
    return None


def billing_details_for_review(snapshot):
    return {field: snapshot.get(field, "") for field in ("name", "tax_number")}


def snapshot_from_verified_document(attributes):
    fiscal = sales_document_fiscal_identity(attributes)
    return {
        "name": str(attributes.get("customer_business_name") or ""),
        "tax_number": fiscal.tax_number,
        "customer_country": fiscal.country,
    }


def billing_payload_for_submission(client, target):
    """Use the original billing information and only a matching TOConline binding."""
    snapshot = target.billing_customer_snapshot
    name = snapshot.get("name") if isinstance(snapshot, Mapping) else ""
    if not isinstance(name, str) or not name.strip():
        raise HistoricalBillingReview(HISTORICAL_BILLING_REVIEW)
    payload = {"customer_business_name": name}
    fiscal = historical_tax_identity(snapshot)
    if fiscal.number:
        payload["customer_tax_registration_number"] = fiscal.number
    if fiscal.country:
        payload["customer_country"] = fiscal.country
    remote_id = snapshot.get("customer_id")
    if remote_id:
        binding_country = _binding_country(client, remote_id, snapshot)
        if binding_country is not None:
            payload["customer_id"] = remote_id
            if binding_country:
                payload["customer_country"] = binding_country
    target.billing_customer_snapshot = {
        **snapshot,
        "customer_country": payload.get("customer_country", ""),
        "fiscal_customer_id": payload.get("customer_id", ""),
    }
    target.save(update_fields=("billing_customer_snapshot",))
    return payload


def historical_tax_identity(snapshot):
    try:
        return local_tax_identity(snapshot.get("tax_number"), snapshot.get("customer_country"))
    except ValidationError:
        raise HistoricalBillingReview(HISTORICAL_BILLING_REVIEW) from None


def _binding_country(client, remote_id, snapshot):
    """Return the country of a proven binding, or None if identity differs."""
    try:
        remote = client.get_customer(remote_id)
    except Exception:
        raise TocOnlineGatewayError("TOConline customer binding could not be verified.") from None
    if not isinstance(remote, Mapping) or str(remote.get("id", "")) != remote_id:
        return None
    attributes = remote.get("attributes", remote)
    if not isinstance(attributes, Mapping):
        return None
    try:
        remote_tax = toconline_tax_identity(
            attributes.get("tax_registration_number"), attributes.get("country_iso_alpha_2")
        )
        snapshot_tax = local_tax_identity(
            snapshot.get("tax_number"), snapshot.get("customer_country")
        )
    except ValidationError:
        return None
    if (
        attributes.get("business_name") != snapshot["name"]
        or remote_tax.number != snapshot_tax.number
        or (remote_tax.jurisdiction or "PT") != (snapshot_tax.jurisdiction or "PT")
        or (
            snapshot.get("customer_country")
            and (remote_tax.country or "PT") != snapshot_tax.country
        )
    ):
        return None
    return remote_tax.country
