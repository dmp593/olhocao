import re

from django.core.exceptions import ValidationError
from django.utils.translation import gettext_lazy as _

CONSUMER_TAX_NUMBER = "999999990"
TAX_SEPARATORS = re.compile(r"[\s.\-]")
# ISO 3166-1 alpha-2, plus commonly used fiscal prefixes for Greece and Northern Ireland.
FISCAL_COUNTRY_PREFIXES = frozenset(
    """
    AD AE AF AG AI AL AM AO AQ AR AS AT AU AW AX AZ BA BB BD BE BF BG BH BI BJ BL BM BN
    BO BQ BR BS BT BV BW BY BZ CA CC CD CF CG CH CI CK CL CM CN CO CR CU CV CW CX CY CZ
    DE DJ DK DM DO DZ EC EE EG EH EL ER ES ET FI FJ FK FM FO FR GA GB GD GE GF GG GH GI GL
    GM GN GP GQ GR GS GT GU GW GY HK HM HN HR HT HU ID IE IL IM IN IO IQ IR IS IT JE JM
    JO JP KE KG KH KI KM KN KP KR KW KY KZ LA LB LC LI LK LR LS LT LU LV LY MA MC MD ME
    MF MG MH MK ML MM MN MO MP MQ MR MS MT MU MV MW MX MY MZ NA NC NE NF NG NI NL NO NP
    NR NU NZ OM PA PE PF PG PH PK PL PM PN PR PS PT PW PY QA RE RO RS RU RW SA SB SC SD
    SE SG SH SI SJ SK SL SM SN SO SR SS ST SV SX SY SZ TC TD TF TG TH TJ TK TL TM TN TO
    TR TT TV TW TZ UA UG UM US UY UZ VA VC VE VG VI VN VU WF WS XI YE YT ZA ZM ZW
    """.split()
)


def _compact_tax_number(value):
    return TAX_SEPARATORS.sub("", value).upper()


def is_consumer_tax_number(value):
    return _compact_tax_number(value or "").removeprefix("PT") == CONSUMER_TAX_NUMBER


def normalize_tax_number(value):
    compact = _compact_tax_number(value)
    if is_consumer_tax_number(compact):
        raise ValidationError(
            _("Enter the customer's own tax number instead of the generic final-consumer number."),
            code="generic_tax_number",
        )

    if compact.startswith("PT") or re.fullmatch(r"[0-9]+", compact):
        number = compact.removeprefix("PT")
        if _is_portuguese_tax_number(number):
            return number
        raise ValidationError(
            _("Enter a valid Portuguese tax number."),
            code="invalid_portuguese_tax_number",
        )

    if re.fullmatch(r"[A-Z]{2}[A-Z0-9]{4,20}", compact):
        country, number = compact[:2], compact[2:]
        if country in FISCAL_COUNTRY_PREFIXES and any(char.isdigit() for char in number):
            if len(set(number)) > 1:
                return compact
    raise ValidationError(
        _("Enter a tax number with its two-letter country code if it is from outside Portugal."),
        code="invalid_tax_number",
    )


def _is_portuguese_tax_number(number):
    if not re.fullmatch(r"(?:[1-6][0-9]|7[0124579]|9[0189])[0-9]{7}", number):
        return False
    if len(set(number)) == 1:
        return False
    remainder = sum(
        int(digit) * weight for digit, weight in zip(number[:8], range(9, 1, -1), strict=True)
    )
    check_digit = 11 - remainder % 11
    return int(number[-1]) == (check_digit if check_digit < 10 else 0)


def normalize_billing_phone(value):
    if re.fullmatch(r"\+?[0-9 .()\-\s]+", value):
        compact = re.sub(r"[\s.()\-]", "", value)
        if compact.startswith("00"):
            compact = "+" + compact[2:]
        elif len(compact) == 12 and compact.startswith("351"):
            compact = "+" + compact

        if compact.startswith("+351"):
            compact = compact[4:]
        if re.fullmatch(r"[23789][0-9]{8}", compact) and len(set(compact)) > 1:
            return compact
        if re.fullmatch(r"\+[1-9][0-9]{7,14}", compact):
            return compact

    raise ValidationError(
        _("Enter a valid phone number. For numbers outside Portugal, include the calling code."),
        code="invalid_phone_number",
    )
