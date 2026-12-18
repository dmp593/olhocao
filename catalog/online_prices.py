from decimal import Decimal

from django.db.models import Q
from django.utils.formats import number_format
from django.utils.translation import gettext as _

MINIMUM_ONLINE_PAYMENT_EUR = Decimal("0.50")


def online_activity_prices():
    return Q(
        catalog_item__currency__iexact="EUR",
        catalog_item__unit_price_eur__gte=MINIMUM_ONLINE_PAYMENT_EUR,
    )


def activity_base_price_error(item):
    if item.currency.upper() != "EUR":
        return _("This activity does not have a price in EUR for online payment.")
    if item.unit_price_eur < MINIMUM_ONLINE_PAYMENT_EUR:
        return _(
            "This activity cannot be purchased online because its base price "
            "is below the minimum online payment amount of %(minimum)s EUR."
        ) % {"minimum": number_format(MINIMUM_ONLINE_PAYMENT_EUR, decimal_pos=2)}
    return ""


def activity_add_on_price_error(item):
    if activity_base_price_error(item):
        return _("An add-on for daycare or training must cost at least %(minimum)s EUR.") % {
            "minimum": number_format(MINIMUM_ONLINE_PAYMENT_EUR, decimal_pos=2)
        }
    return ""
