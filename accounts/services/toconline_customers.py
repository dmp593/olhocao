import json
from collections.abc import Mapping

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Q, Value
from django.db.models.functions import Replace, Trim
from django.utils import timezone
from django.utils.crypto import constant_time_compare, salted_hmac

from accounts.billing_identifiers import (
    is_consumer_tax_number,
    normalize_billing_phone,
)
from accounts.models import CustomerProfile, CustomerSyncStatus
from olhocao.integrations.toconline import toconline_gateway
from olhocao.integrations.toconline_customer_identity import (
    PHONE_FIELDS,
    CustomerIdentityReview,
    customer_identity_key,
    local_tax_identity,
    toconline_tax_identity,
)


def synchronize_customer(profile, *, client=toconline_gateway):
    """Create at most once until the original customer can be verified in TOConline."""
    attempted_at = timezone.now()
    current_identity = {}

    try:
        # The creation claim must commit before any POST. A savepoint is insufficient.
        with transaction.atomic(durable=True):
            locked = _lock_customer(profile)
            if _customer_is_synced(locked):
                return locked

            current_identity = {
                "billing_phone": locked.billing_phone,
                "tax_number": locked.tax_number,
                "user__email": locked.user.email,
                "user__first_name": locked.user.first_name,
                "user__last_name": locked.user.last_name,
            }
            attributes = _customer_attributes(locked)
            _check_creation_identity(locked, attributes)
            fiscal = local_tax_identity(attributes.get("tax_registration_number"))
            foreign = fiscal.country and fiscal.country != "PT"
            _reject_duplicate_local_identity(locked, attributes)
            remote = _find_customer_to_update(locked, attributes, client)
            if remote is not None:
                return _update_verified_customer(locked, attributes, remote, attempted_at, client)
            if locked.toconline_creation_identity:
                raise CustomerIdentityReview(
                    "TOConline customer creation is unconfirmed. Verify the original customer "
                    "before creating another record."
                )
            if foreign:
                raise CustomerIdentityReview(
                    "No verified TOConline customer exists for this foreign fiscal identity. "
                    "Review the customer's country and tax number in TOConline."
                )
            _require_new_customer_identity(attributes)
            claim = _creation_identity(locked, attributes)
            locked.toconline_creation_identity = claim
            locked.save(update_fields=("toconline_creation_identity",))

        return _create_claimed_customer(profile, claim, attempted_at, client)
    except Exception as exc:
        reason = (
            str(exc)
            if isinstance(exc, CustomerIdentityReview)
            else f"{type(exc).__name__}: TOConline customer synchronization failed."
        )
        CustomerProfile.objects.filter(pk=profile.pk, **current_identity).filter(
            Q(toconline_sync_attempted_at__isnull=True)
            | Q(toconline_sync_attempted_at__lte=attempted_at)
        ).exclude(
            toconline_sync_status=CustomerSyncStatus.SYNCED, toconline_customer_id__gt=""
        ).update(
            toconline_sync_status=CustomerSyncStatus.FAILED,
            toconline_sync_error=reason,
            toconline_sync_attempted_at=attempted_at,
        )
        raise


def _lock_customer(profile):
    get_user_model().objects.select_for_update().values_list("pk", flat=True).get(
        pk=profile.user_id
    )
    return CustomerProfile.objects.select_for_update().select_related("user").get(pk=profile.pk)


def _customer_is_synced(profile):
    return profile.toconline_sync_status == CustomerSyncStatus.SYNCED and bool(
        profile.toconline_customer_id
    )


def _find_customer_to_update(profile, attributes, client):
    remote_id = profile.toconline_customer_id
    if not remote_id:
        return _find_existing_customer(attributes, client)
    remote = client.get_customer(remote_id)
    if _remote_id(remote) != remote_id:
        raise CustomerIdentityReview(
            "The stored TOConline customer could not be verified. Review the association."
        )
    return remote


def _update_verified_customer(profile, attributes, remote, attempted_at, client):
    _verify_identity(attributes, remote)
    if not profile.toconline_customer_id:
        _reserve_association(profile, _remote_id(remote))
    fiscal = local_tax_identity(attributes.get("tax_registration_number"))
    if fiscal.country and fiscal.country != "PT":
        # Preserve the verified country's original number representation.
        attributes = {
            key: value for key, value in attributes.items() if key != "tax_registration_number"
        }
    client.update_customer(profile.toconline_customer_id, **attributes)
    return _mark_synchronized(profile, attempted_at)


def _create_claimed_customer(profile, claim, attempted_at, client):
    with transaction.atomic():
        locked = _lock_customer(profile)
        if _customer_is_synced(locked):
            return locked
        attributes = _claimed_attributes(locked, claim)
        if locked.toconline_customer_id:
            remote = _find_customer_to_update(locked, attributes, client)
            return _update_verified_customer(locked, attributes, remote, attempted_at, client)

        creation = {**attributes, "internal_observations": "Created by olhocao.pt"}
        phone = attributes.get("mobile_number", "")
        if phone.startswith("+"):
            # The POST schema serializes this field as a number. PATCH accepts E.164.
            creation.pop("mobile_number")
        created = client.create_customer(**creation)
        _verify_tax_number(attributes, created)
        remote_id = _remote_id(created)
        _reserve_association(locked, remote_id)
        if not phone.startswith("+"):
            return _mark_synchronized(locked, attempted_at)

    # Keep the verified association even if the follow-up PATCH fails or is interrupted.
    with transaction.atomic():
        locked = _lock_customer(profile)
        if _customer_is_synced(locked):
            return locked
        _claimed_attributes(locked, claim)
        if locked.toconline_customer_id != remote_id:
            raise CustomerIdentityReview(
                "The TOConline customer association changed. Verify the record."
            )
        client.update_customer(remote_id, mobile_number=phone)
        return _mark_synchronized(locked, attempted_at)


def _mark_synchronized(profile, attempted_at):
    profile.toconline_sync_status = CustomerSyncStatus.SYNCED
    profile.toconline_sync_error = ""
    profile.toconline_creation_identity = ""
    profile.toconline_sync_attempted_at = attempted_at
    profile.toconline_synced_at = timezone.now()
    profile.save(
        update_fields=(
            "toconline_sync_status",
            "toconline_sync_error",
            "toconline_creation_identity",
            "toconline_sync_attempted_at",
            "toconline_synced_at",
        )
    )
    return profile


def _creation_identity(profile, attributes, *, secret=None):
    values = {field: customer_identity_key(field, value) for field, value in attributes.items()}
    return salted_hmac(
        "accounts.toconline.creation",
        json.dumps((profile.pk, values), sort_keys=True),
        secret=secret,
        algorithm="sha256",
    ).hexdigest()


def _check_creation_identity(profile, attributes):
    claim = profile.toconline_creation_identity
    if claim and not any(
        constant_time_compare(claim, _creation_identity(profile, attributes, secret=secret))
        for secret in (None, *settings.SECRET_KEY_FALLBACKS)
    ):
        raise CustomerIdentityReview(
            "Customer details changed while TOConline creation was unconfirmed. "
            "Verify the original record before linking this account."
        )


def _claimed_attributes(profile, claim):
    if profile.toconline_creation_identity != claim:
        raise CustomerIdentityReview("The TOConline creation request changed. Verify the record.")
    attributes = _customer_attributes(profile)
    _check_creation_identity(profile, attributes)
    _reject_duplicate_local_identity(profile, attributes)
    return attributes


def _remote_id(remote):
    value = remote.get("id") if isinstance(remote, Mapping) else None
    remote_id = (
        str(value).strip() if isinstance(value, (str, int)) and not isinstance(value, bool) else ""
    )
    if not remote_id or len(remote_id) > 100:
        raise CustomerIdentityReview("TOConline did not return a valid customer identifier.")
    return remote_id


def _reserve_association(profile, remote_id):
    profile.toconline_customer_id = remote_id
    try:
        profile.save(update_fields=("toconline_customer_id",))
    except IntegrityError:
        raise CustomerIdentityReview(
            "The TOConline customer is already associated with another account. "
            "Review the association."
        ) from None


def _find_existing_customer(attributes, client):
    candidates = {}
    fiscal_field = "tax_registration_number"
    fiscal = local_tax_identity(attributes.get(fiscal_field))
    if fiscal.country and fiscal.country != "PT":
        tax_values = [fiscal.tax_number, fiscal.number]
        if fiscal.country == "GR":
            tax_values.append(f"GR{fiscal.number}")
        for value in tax_values:
            customer = client.find_customer(**{fiscal_field: value}, tax_country=fiscal.country)
            if customer is not None:
                _verify_tax_number(attributes, customer)
                candidates[_remote_id(customer)] = customer
        lookup_fields = ("email", *PHONE_FIELDS)
    else:
        lookup_fields = (fiscal_field, "email", *PHONE_FIELDS)
    for field in lookup_fields:
        value = attributes.get("mobile_number" if field == "phone_number" else field)
        if not customer_identity_key(field, value):
            continue
        customer = client.find_customer(**{field: value})
        if customer is None:
            continue
        _verify_tax_number(attributes, customer)
        if not _same_attribute(field, value, _attributes(customer).get(field)):
            raise CustomerIdentityReview(
                "TOConline returned a customer that did not match exactly. Review the association."
            )
        candidates[_remote_id(customer)] = customer
    if len(candidates) > 1:
        raise CustomerIdentityReview(
            "The fiscal and contact fields match different TOConline customers."
        )
    return next(iter(candidates.values()), None)


def _attributes(resource):
    if not isinstance(resource, Mapping):
        raise CustomerIdentityReview("TOConline returned invalid customer details.")
    attributes = resource.get("attributes", resource)
    if not isinstance(attributes, Mapping):
        raise CustomerIdentityReview("TOConline returned invalid customer details.")
    return attributes


def _same_attribute(field, left, right):
    value = customer_identity_key(field, left)
    return bool(value and value == customer_identity_key(field, right))


def _verify_tax_number(local, remote):
    field = "tax_registration_number"
    attrs = _attributes(remote)
    local_tax = local_tax_identity(local.get(field))
    remote_number = attrs.get(field)
    if is_consumer_tax_number(str(remote_number or "")):
        if local_tax.number:
            raise CustomerIdentityReview(
                "The matching TOConline contact has a different tax number."
            )
        raise CustomerIdentityReview(
            "A generic final-consumer record cannot be linked to an account."
        )
    try:
        remote_tax = toconline_tax_identity(remote_number, attrs.get("country_iso_alpha_2"))
    except ValidationError:
        raise CustomerIdentityReview("TOConline returned an unverified fiscal identity.") from None
    if local_tax.number and (
        (remote_tax.number and local_tax.tax_number != remote_tax.tax_number)
        or (remote_tax.country and local_tax.jurisdiction != remote_tax.jurisdiction)
        or (local_tax.country != "PT" and local_tax != remote_tax)
    ):
        raise CustomerIdentityReview("The matching TOConline contact has a different tax number.")
    return bool(local_tax.number) and local_tax.tax_number == remote_tax.tax_number


def _verify_identity(local, remote):
    if _verify_tax_number(local, remote):
        return
    attributes = _attributes(remote)

    same_email = _same_attribute("email", local.get("email"), attributes.get("email"))
    same_phone = any(
        _same_attribute(field, local.get("mobile_number"), attributes.get(field))
        for field in PHONE_FIELDS
    )
    same_name = any(
        _same_attribute(field, local.get("contact_name"), attributes.get(field))
        for field in ("contact_name", "business_name")
    )
    if not same_email or not (same_phone or same_name):
        raise CustomerIdentityReview(
            "There is not enough matching identity information to link this TOConline customer."
        )


def _require_new_customer_identity(attributes):
    tax = customer_identity_key(
        "tax_registration_number", attributes.get("tax_registration_number")
    )
    email = customer_identity_key("email", attributes.get("email"))
    phone = customer_identity_key("mobile_number", attributes.get("mobile_number"))
    if not (attributes.get("business_name") and (tax or (email and phone))):
        raise CustomerIdentityReview(
            "Confirm the customer's name and their tax number, or their email and phone, "
            "before creating a fiscal customer."
        )


def _reject_duplicate_local_identity(profile, attributes):
    tax = customer_identity_key(
        "tax_registration_number", attributes.get("tax_registration_number")
    )
    email = customer_identity_key("email", attributes.get("email"))
    duplicate = CustomerProfile.objects.exclude(pk=profile.pk).alias(
        normalized_tax=Replace(
            Replace(Replace(Trim("tax_number"), Value(" "), Value("")), Value("."), Value("")),
            Value("-"),
            Value(""),
        ),
        normalized_email=Trim("user__email"),
    )
    fields = Q()
    if tax:
        fields |= Q(normalized_tax__iexact=tax)
        if tax.isdigit():
            fields |= Q(normalized_tax__iexact=f"PT{tax}")
        elif tax.startswith("EL"):
            fields |= Q(normalized_tax__iexact=f"GR{tax[2:]}")
    if email:
        fields |= Q(normalized_email__iexact=email)
    if fields and duplicate.filter(fields).exists():
        raise CustomerIdentityReview(
            "Another account uses these fiscal or contact details. Review the association."
        )


def _customer_attributes(profile):
    name = profile.user.get_full_name()
    attributes = {
        "business_name": name,
        "contact_name": name,
        "email": profile.user.email,
    }
    try:
        attributes["mobile_number"] = normalize_billing_phone(profile.billing_phone)
    except ValidationError:
        pass
    try:
        attributes["tax_registration_number"] = local_tax_identity(profile.tax_number).tax_number
    except ValidationError:
        pass
    return {key: value.strip() for key, value in attributes.items() if value and value.strip()}
