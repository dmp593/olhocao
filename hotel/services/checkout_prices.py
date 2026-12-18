from django.db.models import Exists, OuterRef, Q
from django.utils.formats import number_format
from django.utils.translation import gettext as _

from catalog.online_prices import MINIMUM_ONLINE_PAYMENT_EUR
from hotel.models import Booking, BookingService, BookingStay


class BookingCurrencyReview(ValueError):
    pass


def hotel_catalog_prices():
    return Q(catalog_item__currency__iexact="EUR", catalog_item__unit_price_eur__gte=0)


def bookings_with_non_eur_prices():
    return Exists(
        BookingStay.objects.filter(booking_id=OuterRef("pk")).exclude(
            currency_snapshot__iexact="EUR"
        )
    ) | Exists(
        BookingService.objects.filter(stay__booking_id=OuterRef("pk")).exclude(
            currency_snapshot__iexact="EUR"
        )
    )


def booking_currency_error(booking):
    non_eur = getattr(booking, "prices_in_other_currency", None)
    if non_eur is None:
        non_eur = (
            Booking.objects.filter(pk=booking.pk).filter(bookings_with_non_eur_prices()).exists()
        )
    if non_eur:
        return _(
            "Some items use a currency other than EUR. Contact our team to review "
            "the booking price."
        )
    return ""


def booking_checkout_total_error(total, *, complimentary=False):
    if total == 0:
        if complimentary:
            return ""
        return _(
            "This booking needs a valid price before confirmation. Change your "
            "selection or contact our team."
        )
    if total < MINIMUM_ONLINE_PAYMENT_EUR:
        return _(
            "The minimum online payment is %(minimum)s EUR. Change your selection "
            "or remove the promotion."
        ) % {"minimum": number_format(MINIMUM_ONLINE_PAYMENT_EUR, decimal_pos=2)}
    return ""
