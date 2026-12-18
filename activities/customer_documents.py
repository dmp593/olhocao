"""Build the customer-owned fiscal document list without contacting TOConline."""

from django.db.models import Q
from django.urls import reverse
from django.utils.translation import gettext as _

from activities.models import EntitlementRefund, ServiceEntitlement, SubscriptionCycle
from hotel.models import Booking, BookingRefund


def customer_documents(customer):
    rows = []
    seen = set()

    def add(*, document_id, date, title, dogs, reference, url, credit=False, failed=False):
        if document_id:
            if document_id in seen:
                return
            seen.add(document_id)
        rows.append(
            {
                "date": date,
                "title": title,
                "dogs": dogs,
                "reference": reference,
                "url": url if document_id else "",
                "credit": credit,
                "failed": failed,
            }
        )

    bookings = (
        Booking.objects.filter(customer=customer)
        .filter(
            Q(paid_at__isnull=False)
            | Q(status="paid")
            | ~Q(toconline_sale_document_id="")
            | ~Q(toconline_amend_document_id="")
        )
        .prefetch_related("stays__pet")
        .order_by("-created_at", "-pk")
    )
    for booking in bookings:
        dogs = ", ".join(dict.fromkeys(stay.pet.name for stay in booking.stays.all()))
        reference = _("Booking #%(number)s") % {"number": booking.pk}
        if booking.paid_at or booking.status == "paid" or booking.toconline_sale_document_id:
            add(
                document_id=booking.toconline_sale_document_id,
                date=booking.paid_at or booking.created_at,
                title=_("Hotel"),
                dogs=dogs,
                reference=reference,
                url=reverse("hotel:booking_pdf", args=[booking.pk]),
                failed=booking.document_status == "failed",
            )
        if booking.toconline_amend_document_id:
            add(
                document_id=booking.toconline_amend_document_id,
                date=booking.updated_at,
                title=_("Hotel"),
                dogs=dogs,
                reference=reference,
                url=reverse("hotel:booking_credit_pdf", args=[booking.pk]),
                credit=True,
            )

    refunds = (
        BookingRefund.objects.filter(payment_attempt__booking__customer=customer, status="refunded")
        .select_related("payment_attempt__booking")
        .prefetch_related("payment_attempt__booking__stays__pet")
        .order_by("-requested_at", "-pk")
    )
    for refund in refunds:
        booking = refund.payment_attempt.booking
        dogs = ", ".join(dict.fromkeys(stay.pet.name for stay in booking.stays.all()))
        add(
            document_id=refund.toconline_amend_document_id,
            date=refund.refunded_at or refund.requested_at,
            title=_("Hotel"),
            dogs=dogs,
            reference=_("Booking #%(number)s") % {"number": booking.pk},
            url=reverse("hotel:booking_refund_pdf", args=[booking.pk, refund.pk]),
            credit=True,
            failed=bool(refund.document_error),
        )

    purchases = (
        ServiceEntitlement.objects.filter(
            customer=customer, offering_mode_snapshot__in=("one_off", "pack")
        )
        .filter(Q(paid_at__isnull=False) | ~Q(toconline_sale_document_id=""))
        .select_related("pet")
        .order_by("-created_at", "-pk")
    )
    for purchase in purchases:
        add(
            document_id=purchase.toconline_sale_document_id,
            date=purchase.paid_at or purchase.created_at,
            title=purchase.display_name,
            dogs=purchase.pet.name,
            reference=_("Purchase #%(number)s") % {"number": purchase.pk},
            url=reverse("activities:purchase_document_pdf", args=[purchase.pk]),
            failed=purchase.document_status == "failed",
        )
    for refund in (
        EntitlementRefund.objects.filter(entitlement__customer=customer, status="refunded")
        .select_related("entitlement__pet")
        .order_by("-requested_at", "-pk")
    ):
        purchase = refund.entitlement
        add(
            document_id=refund.toconline_amend_document_id,
            date=refund.refunded_at or refund.requested_at,
            title=purchase.display_name,
            dogs=purchase.pet.name,
            reference=_("Purchase #%(number)s") % {"number": purchase.pk},
            url=reverse("activities:purchase_refund_document_pdf", args=[refund.pk]),
            credit=True,
            failed=bool(refund.document_error),
        )
    for cycle in (
        SubscriptionCycle.objects.filter(entitlement__customer=customer)
        .filter(
            Q(status="paid")
            | ~Q(toconline_sale_document_id="")
            | ~Q(toconline_amend_document_id="")
        )
        .select_related("entitlement__pet")
        .order_by("-created_at", "-pk")
    ):
        purchase = cycle.entitlement
        reference = _("Subscription cycle #%(number)s") % {"number": cycle.pk}
        if cycle.status == "paid" or cycle.toconline_sale_document_id:
            add(
                document_id=cycle.toconline_sale_document_id,
                date=cycle.period_start or cycle.created_at,
                title=purchase.display_name,
                dogs=purchase.pet.name,
                reference=reference,
                url=reverse("activities:subscription_cycle_pdf", args=[cycle.pk]),
                failed=cycle.document_status == "failed",
            )
        if cycle.refund_status == "refunded" or cycle.toconline_amend_document_id:
            add(
                document_id=cycle.toconline_amend_document_id,
                date=cycle.refunded_at or cycle.created_at,
                title=purchase.display_name,
                dogs=purchase.pet.name,
                reference=reference,
                url=reverse("activities:subscription_cycle_credit_pdf", args=[cycle.pk]),
                credit=True,
                failed=bool(cycle.refund_error),
            )
    return sorted(rows, key=lambda row: row["date"], reverse=True)
