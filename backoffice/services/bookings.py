from datetime import timedelta

from django.db.models import Case, Exists, F, OuterRef, Q, Value, When
from django.db.models.functions import Concat

from hotel.models import CONFIRMED_BOOKING_STATUSES, BookingService, BookingStay


def filtered_booking_stays(filters):
    queryset = (
        BookingStay.objects.select_related(
            "booking",
            "booking__customer",
            "booking__customer__user",
            "pet",
            "catalog_item",
        )
        .prefetch_related("services")
        .order_by("start_date", "pet__name", "id")
    )

    query = filters.get("q")
    if query:
        query = " ".join(query.split())
        queryset = queryset.alias(
            customer_name=Concat(
                "booking__customer__user__first_name",
                Value(" "),
                "booking__customer__user__last_name",
            ),
        )
        terms = (
            Q(customer_name__icontains=query)
            | Q(booking__customer__user__first_name__icontains=query)
            | Q(booking__customer__user__last_name__icontains=query)
            | Q(booking__customer__user__email__icontains=query)
            | Q(booking__customer__billing_phone__icontains=query)
            | Q(booking__customer__tax_number__icontains=query)
            | Q(pet__name__icontains=query)
            | Q(item_name_snapshot__icontains=query)
        )
        reference = query.removeprefix("#")
        if reference.isascii() and reference.isdecimal() and len(reference) <= 19:
            booking_id = int(reference)
            if booking_id < 2**63:
                terms |= Q(booking_id=booking_id)
        queryset = queryset.filter(terms)

    start_date = filters.get("start_date")
    end_date = filters.get("end_date")
    date_mode = filters.get("date_mode") or "overlap"
    if start_date or end_date:
        start_date = start_date or end_date
        end_date = end_date or start_date
        if date_mode == "checkin":
            queryset = queryset.filter(start_date__range=(start_date, end_date))
        elif date_mode == "checkout":
            queryset = queryset.filter(end_date__range=(start_date, end_date))
        else:
            queryset = queryset.filter(start_date__lte=end_date, end_date__gte=start_date)

    if filters.get("booking_status"):
        queryset = queryset.filter(booking__status=filters["booking_status"])
    if filters.get("payment_status"):
        queryset = queryset.filter(booking__payment_attempts__status=filters["payment_status"])
    if filters.get("document_status"):
        queryset = queryset.filter(booking__document_status=filters["document_status"])

    medical = filters.get("medical")
    if medical == "medication":
        queryset = queryset.exclude(pet__medication="")
    elif medical == "allergies":
        queryset = queryset.exclude(pet__allergies="")
    elif medical == "notes":
        queryset = queryset.exclude(pet__notes="")

    if filters.get("accommodation"):
        queryset = queryset.filter(catalog_item=filters["accommodation"])
    if filters.get("extra"):
        queryset = queryset.filter(
            Exists(
                BookingService.objects.filter(
                    stay_id=OuterRef("pk"),
                    catalog_item=filters["extra"],
                )
            )
        )
    return queryset.distinct()


def hotel_movement_groups(today):
    stays = (
        BookingStay.objects.select_related("booking__customer__user", "pet")
        .filter(
            booking__status__in=CONFIRMED_BOOKING_STATUSES,
            start_date__lte=today,
            end_date__gte=today,
        )
        .order_by("pet__name", "pk")
    )
    groups = {"arrivals": [], "staying": [], "departures": [], "care": []}
    for stay in stays:
        if stay.start_date == today:
            groups["arrivals"].append(stay)
        elif stay.end_date == today:
            groups["departures"].append(stay)
        else:
            groups["staying"].append(stay)
        if stay.has_care_details:
            groups["care"].append(stay)
    return groups


def upcoming_hotel_movements(today):
    last_day = today + timedelta(days=7)
    return (
        BookingStay.objects.select_related("booking__customer__user", "pet")
        .filter(booking__status__in=CONFIRMED_BOOKING_STATUSES)
        .filter(
            Q(start_date__gt=today, start_date__lte=last_day)
            | Q(end_date__gt=today, end_date__lte=last_day)
        )
        .annotate(
            next_movement_date=Case(
                When(start_date__gt=today, then=F("start_date")),
                default=F("end_date"),
            )
        )
        .order_by("next_movement_date", "pet__name", "pk")
    )
