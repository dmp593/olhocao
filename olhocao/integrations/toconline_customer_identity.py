"""Normalize values used to verify a TOConline customer without logging identity data."""

import re
from dataclasses import dataclass

from django.core.exceptions import ValidationError
from django.utils.translation import gettext as _

from accounts.billing_identifiers import (
    CONSUMER_TAX_NUMBER,
    FISCAL_COUNTRY_PREFIXES,
    TAX_SEPARATORS,
    is_consumer_tax_number,
    normalize_tax_number,
)


class CustomerIdentityReview(ValueError):
    """The fiscal match needs a human decision before any update."""


PHONE_FIELDS = ("mobile_number", "phone_number")
PORTUGUESE_COUNTRIES = frozenset({"PT", "PT-AC", "PT-MA"})


@dataclass(frozen=True)
class FiscalTaxIdentity:
    country: str
    number: str

    @property
    def jurisdiction(self):
        return "PT" if self.country in PORTUGUESE_COUNTRIES else self.country

    @property
    def tax_number(self):
        if not self.number or self.jurisdiction == "PT":
            return self.number
        prefix = "EL" if self.country == "GR" else self.country
        return f"{prefix}{self.number}"


def _country_code(value):
    if value is None or value == "":
        return ""
    if isinstance(value, str):
        code = value.strip().upper()
        if code == "EL":
            return "GR"
        if code in FISCAL_COUNTRY_PREFIXES or code in PORTUGUESE_COUNTRIES:
            return code
    raise ValidationError(_("Enter a valid fiscal country."), code="invalid_fiscal_country")


def local_tax_identity(value, country=None):
    """Interpret the complete identifier stored on an account or checkout snapshot."""
    code = _country_code(country)
    if value is None or (isinstance(value, str) and not value.strip()):
        return FiscalTaxIdentity(code, "")
    if not isinstance(value, str):
        raise ValidationError(_("Enter a valid tax number."), code="invalid_tax_number")
    normalized = normalize_tax_number(value)
    if normalized.isdigit():
        jurisdiction, number = "PT", normalized
    else:
        jurisdiction, number = _country_code(normalized[:2]), normalized[2:]
    if (code and FiscalTaxIdentity(code, "").jurisdiction != jurisdiction) or (
        number == CONSUMER_TAX_NUMBER
    ):
        raise ValidationError(_("The tax number and fiscal country do not match."))
    return FiscalTaxIdentity(code or jurisdiction, number)


def toconline_tax_identity(value, country, *, allow_final_consumer=False):
    """Verify wire identifiers in prefixed or separate country/number form."""
    code = _country_code(country)
    if value is None or (isinstance(value, str) and not value.strip()):
        return FiscalTaxIdentity(code, "")
    if type(value) is int and value >= 0:
        value = str(value)
    if not isinstance(value, str):
        raise ValidationError(_("Enter a valid tax number."), code="invalid_tax_number")
    compact = TAX_SEPARATORS.sub("", value).upper()
    if allow_final_consumer and is_consumer_tax_number(compact):
        if not code or code in PORTUGUESE_COUNTRIES:
            return FiscalTaxIdentity(code, "")
        raise ValidationError(_("The tax number and fiscal country do not match."))
    if code and code not in PORTUGUESE_COUNTRIES and compact[:2] not in FISCAL_COUNTRY_PREFIXES:
        compact = f"{code}{compact}"
    fiscal = local_tax_identity(compact, code)
    if not code and fiscal.country != "PT":
        raise ValidationError(_("The fiscal country must be present for a foreign tax number."))
    return fiscal


def customer_identity_key(field, value):
    text = " ".join(str(value or "").split()).casefold()
    if field in PHONE_FIELDS:
        if not re.fullmatch(r"[+0-9 .()\-]+", text):
            return ""
        number = re.sub(r"\D", "", text)
        if number.startswith("00351") and len(number) == 14:
            return number[5:]
        if number.startswith("351") and len(number) == 12:
            return number[3:]
        if text.startswith("+"):
            return number
        if number.startswith("00"):
            return number[2:]
        return number
    if field == "tax_registration_number":
        try:
            return normalize_tax_number(text)
        except ValidationError:
            return ""
    return text
