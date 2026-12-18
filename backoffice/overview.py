from datetime import datetime, time, timedelta

from django.db.models import Count, F, Q, Value
from django.db.models.functions import Coalesce, TruncDate
from django.urls import reverse
from django.utils import timezone
from django.views.generic import TemplateView

from activities.models import (
    RESERVED_PLACE_STATUSES,
    ActivitySession,
    ServiceFulfilment,
    ServiceFulfilmentStatus,
)
from activities.services.booking_availability import active_trainer_prefetch
from hotel.models import CONFIRMED_BOOKING_STATUSES, BookingStay
from olhocao.mixins import StaffRequiredMixin


class OverviewView(StaffRequiredMixin, TemplateView):
    template_name = "backoffice/overview.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        today = timezone.localdate()
        zone = timezone.get_current_timezone()
        day_start = datetime.combine(today, time.min, tzinfo=zone)
        day_end = datetime.combine(today + timedelta(days=1), time.min, tzinfo=zone)
        stays = (
            BookingStay.objects.select_related("booking__customer__user", "pet")
            .filter(
                Q(start_date=today) | Q(end_date=today),
                booking__status__in=CONFIRMED_BOOKING_STATUSES,
            )
            .order_by("pet__name", "pk")
        )
        arrivals, departures = [], []
        for stay in stays:
            if stay.start_date == today:
                arrivals.append(stay)
            if stay.end_date == today:
                departures.append(stay)

        context.update(
            today=today,
            arrivals=arrivals,
            departures=departures,
            arrivals_url=reverse("backoffice:dashboard", query={"view": "arrivals"}),
            departures_url=reverse("backoffice:dashboard", query={"view": "departures"}),
            sessions=(
                ActivitySession.objects.filter(
                    starts_at__gte=day_start, starts_at__lt=day_end, is_cancelled=False
                )
                .select_related("catalog_type")
                .prefetch_related(active_trainer_prefetch())
                .annotate(
                    reserved_places_value=Count(
                        "reservations", filter=Q(reservations__status__in=RESERVED_PLACE_STATUSES)
                    )
                )
                .order_by("starts_at", "pk")
            ),
            calendar_url=reverse("backoffice:calendar", query={"from": today}),
            service_requests=(
                ServiceFulfilment.objects.filter(
                    Q(status=ServiceFulfilmentStatus.REQUESTED)
                    | Q(status=ServiceFulfilmentStatus.SCHEDULED, scheduled_starts_at__lt=day_end)
                )
                .select_related("pet", "entitlement", "booking_service")
                .order_by(
                    Coalesce(
                        TruncDate("scheduled_starts_at", tzinfo=zone),
                        "preferred_date",
                        Value(today),
                    ),
                    F("scheduled_starts_at").asc(nulls_last=True),
                    F("preferred_time").asc(nulls_last=True),
                    "created_at",
                    "pk",
                )[:10]
            ),
        )
        return context
