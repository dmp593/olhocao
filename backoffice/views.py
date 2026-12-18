import json
import logging
import re
from collections import Counter, defaultdict
from copy import copy
from datetime import date, timedelta
from decimal import Decimal
from hmac import compare_digest
from urllib.parse import urlencode, urlsplit
from uuid import UUID, uuid4

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.forms import SetPasswordForm
from django.contrib.auth.hashers import UNUSABLE_PASSWORD_PREFIX
from django.core import signing
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import (
    Case,
    Count,
    Exists,
    IntegerField,
    Max,
    OuterRef,
    Prefetch,
    Q,
    Subquery,
    Sum,
    Value,
    When,
    Window,
    prefetch_related_objects,
)
from django.db.models.functions import Coalesce, Concat
from django.forms.models import construct_instance
from django.http import Http404, HttpResponseRedirect, JsonResponse, QueryDict
from django.shortcuts import get_object_or_404, redirect, render
from django.templatetags.static import static
from django.urls import reverse, reverse_lazy
from django.utils import timezone
from django.utils.crypto import salted_hmac
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.translation import get_language
from django.utils.translation import gettext_lazy as _
from django.views import View
from django.views.generic import (
    CreateView,
    DeleteView,
    DetailView,
    ListView,
    TemplateView,
    UpdateView,
)
from django.views.generic.edit import FormView

from accounts.forms import UserChangeForm
from accounts.models import CustomerSyncStatus
from accounts.services.invitations import send_customer_invitation
from activities.customer_documents import customer_documents
from activities.models import (
    CONSUMED_WEEKLY_USAGE_STATUSES,
    RESERVED_PLACE_STATUSES,
    ActivityReservation,
    ActivitySession,
    ActivitySessionEvent,
    EntitlementRefund,
    EntitlementStatus,
    OfferingMode,
    OperationalClosure,
    RefundStatus,
    ReservationStatus,
    ServiceEntitlement,
    ServiceFulfilment,
    ServiceFulfilmentStatus,
    ServiceOffering,
    SessionSeries,
    SubscriptionCycle,
    SubscriptionCycleStatus,
    Trainer,
    WeeklyUsageAdjustment,
)
from activities.services.calendar import materialize_session_series, weekly_schedule_size
from activities.services.fulfilments import (
    ServiceFulfilmentError,
    cancel_fulfilment,
    complete_fulfilment,
    schedule_fulfilment,
)
from activities.services.invoicing import activity_cycle_credit_reference, activity_refund_reference
from activities.services.refunds import (
    future_refund_reservations,
    reconcile_entitlement_refund,
    refund_submission_version,
    refundable_entitlement_balance,
    request_entitlement_refund,
    retry_entitlement_refund_request,
)
from activities.services.reservation_schedule import subscription_week_start
from activities.services.reservations import (
    ActivityReservationError,
    cancel_activity_session,
    cancel_reservation,
    reservation_access_warning,
    reservation_attendance_prefetches,
    set_reservation_attendance,
)
from activities.services.session_notifications import queue_session_notices
from activities.services.subscriptions import (
    cancel_subscription_at_period_end,
    future_termination_reservations,
    request_subscription_cycle_refund,
    retry_subscription_documents,
    schedule_subscription_resume,
    set_entitlement_access_block,
    set_subscription_access_block,
    suspend_subscription,
    synchronize_subscription,
    terminate_subscription,
)
from catalog.models import (
    EXTRA_CATALOG_SLUG,
    AddOnAvailability,
    CatalogLevel,
    CatalogOffer,
    CatalogType,
    CatalogWorkflow,
)
from catalog.online_prices import online_activity_prices
from catalog.services.add_ons import (
    InvalidOptionalServiceConfiguration,
    OptionalServiceSelectionChanged,
    optional_service_offers,
    replace_optional_services,
    reservable_targets,
)
from catalog.services.ordering import InvalidCatalogLevelOrder, reorder_catalog_levels
from frontoffice.models import ContactRequest, HomeSlideKind, SiteSettings
from hotel import models as hotel_models
from hotel.models import CatalogItem, CatalogSyncStatus
from hotel.services.catalog import (
    CatalogSyncError,
    TocOnlineCatalogSynchronizer,
    catalog_version_history,
)
from hotel.services.invoicing import mark_credit_notes_awaiting_verification
from hotel.services.payments import PaymentGatewayError
from hotel.templatetags.hotel_photos import HOTEL_PHOTOS
from olhocao.management_navigation import is_profile_return, operation_return_label
from olhocao.mixins import LoginRequiredMixin, StaffRequiredMixin, UserPassesTestMixin
from olhocao.views import private_image_response
from pets.models import Pet

from .calendar_forms import (
    CalendarFilterForm,
    OperationalClosureForm,
    SessionSeriesForm,
    TrainerForm,
    WeeklyUsageAdjustmentForm,
)
from .catalog_extras import OUTDATED_SELECTION, extras_url, read_selection, signed_selection
from .catalog_forms import (
    CatalogLevelForm,
    CatalogTypeForm,
    ManagedCatalogOfferForm,
    OptionalServiceConfigurationForm,
    resolve_optional_service_target,
)
from .catalog_imports import usable_imports
from .catalog_service_create import WORKFLOW_LABELS
from .forms import (
    ActivityReservationCancellationForm,
    ActivityReservationFilterForm,
    ActivitySessionCancellationForm,
    ActivitySessionForm,
    BookingStayFilterForm,
    ContactRequestFilterForm,
    CustomerInvitationForm,
    CustomerListFilterForm,
    EntitlementAccessForm,
    EntitlementRefundForm,
    LegalDocumentForm,
    ServiceFulfilmentManagementForm,
    SiteSettingsForm,
    SubscriptionFilterForm,
    SubscriptionManagementForm,
    SubscriptionRefundForm,
    create_lineitem_formset,
    create_section_formset,
)
from .legal_readiness import legal_publications
from .models import LegalDocument, LegalDocumentSection
from .payments import hotel_document_errors_without_movement, movement_queryset
from .services.bookings import (
    filtered_booking_stays,
    hotel_movement_groups,
    upcoming_hotel_movements,
)
from .site_content import (
    SETTINGS_BY_SLUG,
    SITE_SETTINGS_FIELDSETS,
    get_content_collection,
    public_site_areas,
)
from .slide_ordering import lock_slide_edits, order_revision, save_slide_form

logger = logging.getLogger(__name__)
CATALOG_SYNC_ATTENTION_STATUSES = (
    CatalogSyncStatus.FAILED,
    CatalogSyncStatus.DIVERGED,
    CatalogSyncStatus.UNCERTAIN,
)
CUSTOMER_SYNC_FAILURE = Q(
    is_staff=False, customer_profile__toconline_sync_status=CustomerSyncStatus.FAILED
)


class SiteContentIndexView(StaffRequiredMixin, TemplateView):
    template_name = "backoffice/site_content_index.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["site_areas"] = list(public_site_areas())
        context["legal_publications"] = legal_publications()
        return context


class SiteSettingsUpdateView(StaffRequiredMixin, UpdateView):
    model = SiteSettings
    form_class = SiteSettingsForm
    template_name = "backoffice/site_settings_form.html"

    def get_object(self, queryset=None):
        slug = self.kwargs.get("section")
        self.section = SETTINGS_BY_SLUG.get(slug)
        if slug and self.section is None:
            raise Http404
        settings = SiteSettings.current()
        if settings is None:
            raise Http404("Website settings have not been initialized.")
        return settings

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        if self.section:
            kwargs["section_fields"] = self.section.fields
        return kwargs

    def form_valid(self, form):
        self.object = form.save(commit=False)
        self.object.updated_by = self.request.user
        self.object.save(update_fields=[*form.changed_data, "updated_by", "updated_at"])
        messages.success(self.request, _("Website settings updated."))
        return redirect(self.get_success_url())

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        form = context["form"]
        context["site_section"] = self.section
        context["settings_fieldsets"] = [
            {
                "title": section.title,
                "description": section.description,
                "fields": [form[field_name] for field_name in section.fields],
            }
            for section in ((self.section,) if self.section else SITE_SETTINGS_FIELDSETS)
        ]
        return context

    def get_success_url(self):
        if self.section:
            return reverse("backoffice:site_settings_section", args=(self.section.slug,))
        return reverse("backoffice:site_content")


class ContentCollectionMixin(StaffRequiredMixin):
    collection = None

    def dispatch(self, request, *args, **kwargs):
        self.collection = get_content_collection(kwargs["collection"])
        if self.collection is None:
            raise Http404("Unknown website content collection.")
        return super().dispatch(request, *args, **kwargs)

    def get_form_class(self):
        return self.collection.form_class

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["collection"] = self.collection
        return context


class ContentCollectionListView(ContentCollectionMixin, TemplateView):
    template_name = "backoffice/site_content_list.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        entries = self.collection.model.objects.select_related("updated_by").order_by("order", "id")
        if self.collection.slug == "slides":
            groups = {kind: [] for kind in HomeSlideKind.values}
            for entry in entries:
                groups[entry.kind].append(entry)
            context["slide_carousels"] = [
                {
                    "kind": kind,
                    "label": label,
                    "entries": groups[kind],
                    "revision": order_revision(groups[kind]),
                }
                for kind, label in HomeSlideKind.choices
            ]
        else:
            context["content_entries"] = entries
        return context


class ContentEntryEditorMixin(ContentCollectionMixin):
    template_name = "backoffice/site_content_form.html"
    initial_image_url = ""
    fallback_image_url = ""
    saved_visibility = None

    def post(self, request, *args, **kwargs):
        if self.collection.slug != "slides":
            return super().post(request, *args, **kwargs)
        with transaction.atomic():
            lock_slide_edits()
            return super().post(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        form = context["form"]
        language = "pt" if (get_language() or "").startswith("pt") else "en"
        preview = None
        if self.collection.preview_fields:
            title, body = self.collection.preview_fields

            def preview_value(name):
                key = f"{name}_{language}"
                field = form[key] if key in form.fields else form[name]
                return field.value() or ""

            preview = {
                "language": language,
                "title_field": title,
                "body_field": body,
                "title": preview_value(title),
                "body": preview_value(body),
                "alt": preview_value("image_alt") if "image" in form.fields else "",
            }
        context.update(
            {
                "image_field": form["image"] if "image" in form.fields else None,
                "initial_image_url": self.initial_image_url,
                "fallback_image_url": self.fallback_image_url,
                "saved_visibility": self.saved_visibility,
                "preview": preview,
                "preview_languages": (("pt", _("Portuguese")), ("en", _("English"))),
                "max_image_bytes": settings.FRONTOFFICE_IMAGE_MAX_UPLOAD_BYTES,
                "shared_fields": [
                    field
                    for field in form
                    if field.name not in {"image", "order", "is_active"}
                    and not field.name.endswith(("_pt", "_en"))
                ],
                "bilingual_fields": [
                    (language_code, language_label, fields)
                    for language_code, language_label in (
                        ("pt", _("Portuguese")),
                        ("en", _("English")),
                    )
                    if (
                        fields := [
                            field for field in form if field.name.endswith("_" + language_code)
                        ]
                    )
                ],
            }
        )
        return context

    def get_success_url(self):
        return reverse(
            "backoffice:site_content_collection",
            kwargs={"collection": self.collection.slug},
        )


class ContentEntryCreateView(ContentEntryEditorMixin, CreateView):
    initial = {"is_active": False}

    def get_initial(self):
        initial = super().get_initial()
        if self.collection.slug == "slides":
            initial["order"] = 1
        return initial

    def form_valid(self, form):
        form.instance.updated_by = self.request.user
        messages.success(
            self.request,
            _("The %(content_type)s was created.") % {"content_type": self.collection.singular},
        )
        if self.collection.slug == "slides":
            self.object = save_slide_form(form, self.request.user)
            return redirect(self.get_success_url())
        return super().form_valid(form)


class ContentEntryUpdateView(ContentEntryEditorMixin, UpdateView):
    def get_object(self, queryset=None):
        if self.collection.slug == "slides":
            queryset = self.get_queryset().order_by("order", "pk")
            if self.request.method == "POST":
                queryset = queryset.select_for_update()
            slides = list(queryset)
            entry = next((slide for slide in slides if slide.pk == self.kwargs["pk"]), None)
            if entry is None:
                raise Http404
            self.slide_kind = entry.kind
            group = [slide for slide in slides if slide.kind == entry.kind]
            self.slide_revision = order_revision(group)
            self.slide_position = group.index(entry) + 1
        else:
            entry = super().get_object(queryset)
        self.initial_image_url = getattr(entry, "image_url", "")
        if getattr(entry, "static_image_path", ""):
            self.fallback_image_url = static(entry.static_image_path)
        self.saved_visibility = entry.is_active
        return entry

    def get_initial(self):
        initial = super().get_initial()
        if self.collection.slug == "slides":
            initial["order"] = self.slide_position
        return initial

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        if self.collection.slug == "slides":
            context["slide_revision"] = (
                self.request.POST.get("slide_revision", "")
                if self.request.method == "POST"
                else self.slide_revision
            )
        return context

    def get_queryset(self):
        return self.collection.model.objects.all()

    def form_valid(self, form):
        if (
            self.collection.slug == "slides"
            and self.request.POST.get("slide_revision") != self.slide_revision
        ):
            form.add_error(
                None,
                _("The carousel changed. Return to the list and reopen the slide before saving."),
            )
            response = self.form_invalid(form)
            response.status_code = 409
            return response
        form.instance.updated_by = self.request.user
        messages.success(
            self.request,
            _("The %(content_type)s was updated.") % {"content_type": self.collection.singular},
        )
        if self.collection.slug == "slides":
            self.object = save_slide_form(form, self.request.user, self.slide_kind)
            return redirect(self.get_success_url())
        return super().form_valid(form)


class ActivitiesDashboardView(StaffRequiredMixin, TemplateView):
    template_name = "backoffice/activities_dashboard.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        today = timezone.localdate()
        form = ActivityReservationFilterForm(self.request.GET or None)
        filters = form.cleaned_data if form.is_valid() else {}
        reservations = ActivityReservation.objects.select_related(
            "session",
            "session__catalog_type",
            "pet",
            "entitlement__customer__user",
            "entitlement__offering__catalog_offer__catalog_item",
        ).order_by("session__starts_at", "pet__name")
        query = " ".join(filters.get("q", "").split())
        if query:
            reservations = reservations.alias(
                customer_name=Concat(
                    "entitlement__customer__user__first_name",
                    Value(" "),
                    "entitlement__customer__user__last_name",
                ),
            ).filter(
                Q(pet__name__icontains=query)
                | Q(customer_name__icontains=query)
                | Q(entitlement__customer__user__email__icontains=query)
            )
        if filters.get("start_date"):
            reservations = reservations.filter(session__starts_at__date__gte=filters["start_date"])
        if filters.get("end_date"):
            reservations = reservations.filter(session__starts_at__date__lte=filters["end_date"])
        if filters.get("catalog_type"):
            reservations = reservations.filter(session__catalog_type=filters["catalog_type"])
        if filters.get("status"):
            reservations = reservations.filter(status=filters["status"])
        if filters.get("medical_priority"):
            reservations = reservations.filter(~Q(pet__medication="") | ~Q(pet__allergies=""))

        fulfilments = (
            ServiceFulfilment.objects.exclude(
                status__in=(
                    ServiceFulfilmentStatus.AWAITING_PAYMENT,
                    ServiceFulfilmentStatus.COMPLETED,
                    ServiceFulfilmentStatus.CANCELLED,
                )
            )
            .select_related(
                "pet",
                "entitlement__customer__user",
                "entitlement__offering__catalog_offer__catalog_type",
                "booking_service__stay__booking__customer__user",
                "booking_service__catalog_offer__catalog_type",
            )
            .order_by("scheduled_starts_at", "created_at")
        )
        if query:
            fulfilments = fulfilments.alias(
                purchase_customer_name=Concat(
                    "entitlement__customer__user__first_name",
                    Value(" "),
                    "entitlement__customer__user__last_name",
                ),
                stay_customer_name=Concat(
                    "booking_service__stay__booking__customer__user__first_name",
                    Value(" "),
                    "booking_service__stay__booking__customer__user__last_name",
                ),
            ).filter(
                Q(pet__name__icontains=query)
                | Q(purchase_customer_name__icontains=query)
                | Q(stay_customer_name__icontains=query)
                | Q(entitlement__customer__user__email__icontains=query)
                | Q(booking_service__stay__booking__customer__user__email__icontains=query)
            )
        if filters.get("catalog_type"):
            catalog_type = filters["catalog_type"]
            fulfilments = fulfilments.filter(
                Q(entitlement__catalog_type_reference=catalog_type.pk)
                | Q(booking_service__catalog_type_reference=catalog_type.pk)
            )
        if filters.get("medical_priority"):
            fulfilments = fulfilments.filter(~Q(pet__medication="") | ~Q(pet__allergies=""))

        paginator = Paginator(reservations, 30)
        page_obj = paginator.get_page(self.request.GET.get("page"))
        now = timezone.now()
        _prepare_reservation_actions(page_obj.object_list, now=now)
        today_sessions = ActivitySession.objects.filter(
            starts_at__date=today,
            is_cancelled=False,
        )
        today_reservations = ActivityReservation.objects.filter(
            session__starts_at__date=today,
            status__in=RESERVED_PLACE_STATUSES,
        )
        context.update(
            {
                "filter_form": form,
                "reservations": page_obj.object_list,
                "page_obj": page_obj,
                "paginator": paginator,
                "is_paginated": page_obj.has_other_pages(),
                "stats": {
                    "sessions_today": today_sessions.count(),
                    "dogs_today": today_reservations.count(),
                    "medical_today": today_reservations.filter(pet__medication__gt="").count(),
                    "payment_attention": ServiceEntitlement.objects.filter(
                        Q(status=EntitlementStatus.PAST_DUE)
                        | Q(access_blocked_at__isnull=False)
                        | ~Q(last_payment_error="")
                    )
                    .distinct()
                    .count(),
                },
                "upcoming_sessions": ActivitySession.objects.filter(
                    starts_at__gte=timezone.now(),
                    is_cancelled=False,
                )
                .select_related("catalog_type")
                .prefetch_related("trainers", "eligible_levels")
                .annotate(
                    booked_places=Count(
                        "reservations",
                        filter=Q(reservations__status__in=RESERVED_PLACE_STATUSES),
                    )
                )
                .order_by("starts_at")[:12],
                "open_fulfilments": fulfilments.distinct()[:20],
            }
        )
        return context


class ServiceFulfilmentDetailView(StaffRequiredMixin, FormView):
    template_name = "backoffice/service_fulfilment_detail.html"
    form_class = ServiceFulfilmentManagementForm

    def dispatch(self, request, *args, **kwargs):
        self.fulfilment = get_object_or_404(
            ServiceFulfilment.objects.select_related(
                "pet",
                "entitlement__customer__user",
                "entitlement__offering__catalog_offer__catalog_type",
                "booking_service__stay__booking__customer__user",
                "booking_service__catalog_offer__catalog_type",
            ),
            pk=kwargs["pk"],
        )
        return super().dispatch(request, *args, **kwargs)

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["fulfilment"] = self.fulfilment
        return kwargs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(
            fulfilment=self.fulfilment,
            events=self.fulfilment.events.select_related("actor"),
            return_url=self.return_url(),
        )
        return context

    def form_valid(self, form):
        action = form.cleaned_data["action"]
        reason = form.cleaned_data["reason"]
        try:
            if action == form.SCHEDULE:
                schedule_fulfilment(
                    self.fulfilment,
                    starts_at=form.cleaned_data["starts_at"],
                    ends_at=form.cleaned_data.get("ends_at"),
                    actor=self.request.user,
                    reason=reason,
                    internal_notes=form.cleaned_data.get("internal_notes", ""),
                    override_closure=form.cleaned_data.get("override_policy", False),
                )
                success_message = _("The service appointment was saved.")
            elif action == form.COMPLETE:
                complete_fulfilment(
                    self.fulfilment,
                    actor=self.request.user,
                    reason=reason,
                    internal_notes=form.cleaned_data.get("internal_notes", ""),
                )
                success_message = _("The service was marked as completed.")
            elif action == form.CANCEL:
                cancel_fulfilment(
                    self.fulfilment,
                    actor=self.request.user,
                    reason=reason,
                    override_policy=form.cleaned_data.get("override_policy", False),
                )
                success_message = _("The service was cancelled.")
            else:
                raise ServiceFulfilmentError(_("Choose a valid management action."))
        except ServiceFulfilmentError as exc:
            form.add_error(None, exc.messages[0])
            return self.form_invalid(form)
        messages.success(self.request, success_message)
        return_url = _operations_next_url(self.request)
        return redirect(
            reverse(
                "backoffice:service_fulfilment_detail",
                args=(self.fulfilment.pk,),
                query={"next": return_url} if return_url else None,
            )
        )

    def return_url(self):
        return _operations_return_url(self.request, "backoffice:activities_dashboard")


class SubscriptionDashboardView(StaffRequiredMixin, TemplateView):
    template_name = "backoffice/subscription_dashboard.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        today = timezone.localdate()
        form = SubscriptionFilterForm(
            self.request.GET or None,
            initial={
                "start_date": today,
                "end_date": today + timedelta(days=30),
            },
        )
        filters = form.cleaned_data if form.is_valid() else {}
        start_date = filters.get("start_date") or today
        end_date = filters.get("end_date") or today + timedelta(days=30)

        subscriptions = ServiceEntitlement.objects.filter(
            offering_mode_snapshot=OfferingMode.SUBSCRIPTION,
        ).select_related(
            "customer__user",
            "pet",
            "offering__catalog_offer__catalog_item",
        )
        query = " ".join(filters.get("q", "").split())
        if query:
            subscriptions = subscriptions.alias(
                customer_name=Concat(
                    "customer__user__first_name", Value(" "), "customer__user__last_name"
                ),
            ).filter(
                Q(pet__name__icontains=query)
                | Q(customer_name__icontains=query)
                | Q(customer__user__username__icontains=query)
                | Q(customer__user__email__icontains=query)
            )
        if filters.get("catalog_type"):
            subscriptions = subscriptions.filter(catalog_type_reference=filters["catalog_type"].pk)
        if filters.get("catalog_level"):
            subscriptions = subscriptions.filter(
                catalog_level_reference=filters["catalog_level"].pk
            )
        if filters.get("status"):
            subscriptions = subscriptions.filter(status=filters["status"])
        if filters.get("medical_priority"):
            subscriptions = subscriptions.filter(~Q(pet__medication="") | ~Q(pet__allergies=""))

        now = timezone.now()
        week_start = subscription_week_start(now)
        week_end = week_start + timedelta(days=7)
        weekly_extra_uses = (
            WeeklyUsageAdjustment.objects.filter(
                entitlement_id=OuterRef("pk"),
                week_start=week_start.date(),
            )
            .values("entitlement_id")
            .annotate(total=Sum("extra_uses"))
            .values("total")
        )
        subscriptions = subscriptions.annotate(
            weekly_usage=Count(
                "reservations",
                filter=Q(
                    reservations__status__in=CONSUMED_WEEKLY_USAGE_STATUSES,
                    reservations__session__starts_at__gte=week_start,
                    reservations__session__starts_at__lt=week_end,
                ),
                distinct=True,
            ),
            weekly_extra_uses=Coalesce(
                Subquery(weekly_extra_uses, output_field=IntegerField()),
                Value(0),
                output_field=IntegerField(),
            ),
        ).order_by(
            "customer__user__last_name",
            "customer__user__first_name",
            "customer_id",
            "pet__name",
            "pk",
        )

        active_subscriptions = subscriptions.filter(
            status__in=(
                EntitlementStatus.ACTIVE,
                EntitlementStatus.PAST_DUE,
                EntitlementStatus.CANCEL_AT_PERIOD_END,
            )
        ).filter(Q(current_period_end__isnull=True) | Q(current_period_end__gt=now))

        sessions = ActivitySession.objects.select_related("catalog_type").filter(
            starts_at__date__gte=start_date,
            starts_at__date__lte=end_date,
            is_cancelled=False,
        )
        if filters.get("catalog_type"):
            sessions = sessions.filter(catalog_type=filters["catalog_type"])
        if filters.get("catalog_level"):
            sessions = sessions.filter(eligible_levels=filters["catalog_level"])
        sessions = sessions.annotate(
            booked_places=Count(
                "reservations",
                filter=Q(reservations__status__in=RESERVED_PLACE_STATUSES),
            )
        ).order_by("starts_at")

        daily_capacity = {}
        type_capacity = defaultdict(int)
        type_booked = defaultdict(int)
        total_capacity = 0
        total_booked = 0
        for session in sessions:
            key = (timezone.localtime(session.starts_at).date(), session.catalog_type_id)
            daily_capacity.setdefault(
                key,
                {
                    "activity_label": session.catalog_type.name,
                    "capacity": 0,
                    "booked": 0,
                },
            )
            daily_capacity[key]["capacity"] += session.capacity
            daily_capacity[key]["booked"] += session.booked_places
            type_capacity[session.catalog_type_id] += session.capacity
            type_booked[session.catalog_type_id] += session.booked_places
            total_capacity += session.capacity
            total_booked += session.booked_places
        capacity_rows = [
            {
                "date": date,
                "catalog_type_id": catalog_type_id,
                "activity_label": values["activity_label"],
                "capacity": values["capacity"],
                "booked": values["booked"],
                "available": max(values["capacity"] - values["booked"], 0),
                "utilization": round(values["booked"] / values["capacity"] * 100)
                if values["capacity"]
                else 0,
            }
            for (date, catalog_type_id), values in sorted(daily_capacity.items())
        ]

        type_subscriptions = defaultdict(int)
        type_allowances = defaultdict(int)
        for entitlement in active_subscriptions:
            type_id = entitlement.catalog_type_reference
            type_subscriptions[type_id] += 1
            type_allowances[type_id] += entitlement.sessions_per_week_snapshot or 0
        contracted_visits = sum(type_allowances.values())
        period_days = (end_date - start_date).days + 1
        period_weeks = max(period_days / 7, 1)
        demand_rows = []
        scheduled_types = CatalogType.objects.filter(
            is_active=True,
            workflow__in=("full_day_slot", "timed_slot"),
        ).order_by("order", "name")
        for catalog_type in scheduled_types:
            demand_rows.append(
                {
                    "activity_label": catalog_type.name,
                    "active_dogs": type_subscriptions[catalog_type.pk],
                    "contracted_visits": type_allowances[catalog_type.pk],
                    "weekly_capacity": round(type_capacity[catalog_type.pk] / period_weeks, 1),
                    "weekly_booked": round(type_booked[catalog_type.pk] / period_weeks, 1),
                }
            )
        paginator = Paginator(subscriptions, 30)
        page_obj = paginator.get_page(self.request.GET.get("page"))
        for entitlement in page_obj.object_list:
            entitlement.weekly_allowance = (
                entitlement.sessions_per_week_snapshot or 0
            ) + entitlement.weekly_extra_uses
        context.update(
            {
                "filter_form": form,
                "start_date": start_date,
                "end_date": end_date,
                "subscriptions": page_obj.object_list,
                "page_obj": page_obj,
                "paginator": paginator,
                "is_paginated": page_obj.has_other_pages(),
                "show_capacity": bool(
                    self.request.GET.get("start_date") or self.request.GET.get("end_date")
                ),
                "show_advanced_filters": any(
                    self.request.GET.get(name)
                    for name in ("catalog_type", "catalog_level", "status", "medical_priority")
                ),
                "capacity_rows": capacity_rows,
                "demand_rows": demand_rows,
                "stats": {
                    "active_subscriptions": active_subscriptions.count(),
                    "scheduled_types": scheduled_types.count(),
                    "contracted_visits": contracted_visits,
                    "available_places": max(total_capacity - total_booked, 0),
                    "utilization": round(total_booked / total_capacity * 100)
                    if total_capacity
                    else 0,
                    "payment_attention": subscriptions.filter(
                        Q(status=EntitlementStatus.PAST_DUE)
                        | Q(access_blocked_at__isnull=False)
                        | Q(subscription_cycles__status=SubscriptionCycleStatus.DISPUTED)
                        | Q(provider_operation__isnull=False)
                        | ~Q(last_payment_error="")
                    )
                    .distinct()
                    .count(),
                },
            }
        )
        return context


class SubscriptionDetailView(StaffRequiredMixin, DetailView):
    template_name = "backoffice/subscription_detail.html"
    context_object_name = "entitlement"

    def get_queryset(self):
        return ServiceEntitlement.objects.filter(
            offering_mode_snapshot=OfferingMode.SUBSCRIPTION,
        ).select_related(
            "customer__user",
            "pet",
            "offering__catalog_offer__catalog_item",
        )

    def get_context_data(self, *, management_form=None, **kwargs):
        context = super().get_context_data(**kwargs)
        return_url = _operations_return_url(self.request, "backoffice:subscriptions")
        context.update(
            {
                "management_form": (
                    SubscriptionManagementForm(entitlement=self.object)
                    if management_form is None
                    else management_form
                ),
                "refund_form": SubscriptionRefundForm(),
                "cycles": mark_credit_notes_awaiting_verification(
                    self.object.subscription_cycles.all(),
                    activity_cycle_credit_reference,
                ),
                "management_events": self.object.management_events.select_related("actor"),
                "upcoming_reservations": future_termination_reservations(
                    self.object
                ).select_related("session", "pet"),
                "weekly_adjustments": self.object.weekly_usage_adjustments.select_related(
                    "created_by"
                ),
                "subscriptions_url": return_url,
                "subscription_back_label": (
                    _("Back to payments")
                    if urlsplit(return_url).path == reverse("backoffice:payments")
                    else _("Back to subscriptions")
                ),
            }
        )
        return context


class SubscriptionActionView(SubscriptionDetailView):
    http_method_names = ["post", "options"]

    def post(self, request, pk):
        self.object = entitlement = self.get_object()
        form = SubscriptionManagementForm(request.POST, entitlement=entitlement)
        if not form.is_valid():
            return self.render_to_response(self.get_context_data(management_form=form), status=400)

        action = form.cleaned_data["action"]
        reason = form.cleaned_data["reason"]
        try:
            if action == form.SUSPEND:
                suspend_subscription(entitlement, actor=request.user, reason=reason)
            elif action == form.RESUME:
                schedule_subscription_resume(
                    entitlement,
                    actor=request.user,
                    reason=reason,
                    resume_at=form.cleaned_data["resume_at"],
                )
            elif action == form.CANCEL_AT_PERIOD_END:
                cancel_subscription_at_period_end(
                    entitlement,
                    actor=request.user,
                    reason=reason,
                )
            elif action == form.TERMINATE:
                review = self._review_termination(request, entitlement, reason)
                if review is not None:
                    return review
                terminate_subscription(entitlement, actor=request.user, reason=reason)
            elif action == form.BLOCK_ACCESS:
                set_subscription_access_block(
                    entitlement,
                    actor=request.user,
                    reason=reason,
                    blocked=True,
                )
            elif action == form.RESTORE_ACCESS:
                set_subscription_access_block(
                    entitlement,
                    actor=request.user,
                    reason=reason,
                    blocked=False,
                )
            elif action == form.SYNCHRONIZE:
                synchronize_subscription(entitlement, actor=request.user, reason=reason)
            elif action == form.RETRY_DOCUMENTS:
                retry_subscription_documents(entitlement, actor=request.user, reason=reason)
        except Exception as exc:
            logger.exception(
                "Subscription administration action failed",
                extra={"entitlement_id": entitlement.pk, "action": action},
            )
            messages.error(request, str(exc))
        else:
            messages.success(request, _("Subscription updated."))
        return redirect("backoffice:subscription_detail", pk=pk)

    def _review_termination(self, request, entitlement, reason):
        sessions = list(
            future_termination_reservations(entitlement).select_related("session").order_by("pk")
        )
        signature = salted_hmac(
            "activity.subscription.termination.review",
            json.dumps(
                [
                    entitlement.pk,
                    request.user.pk,
                    reason,
                    [
                        (booking.pk, booking.session_id, booking.session.starts_at.isoformat())
                        for booking in sessions
                    ],
                ]
            ),
            algorithm="sha256",
        ).hexdigest()
        if compare_digest(request.POST.get("termination_review", "").encode(), signature.encode()):
            return None
        return render(
            request,
            "backoffice/subscription_termination_review.html",
            {
                "entitlement": entitlement,
                "reason": reason,
                "reservations": sessions,
                "termination_review": signature,
            },
        )


def _review_activity_refund_retry(
    request, record, *, amount, reference, version, action_url, back_url
):
    if amount is None or not reference:
        messages.error(request, _("The original refund amount or reference is unavailable."))
        return redirect(back_url)
    signature = salted_hmac(
        "activity.refund.retry.review",
        json.dumps(
            [record._meta.label, record.pk, request.user.pk, str(amount), reference, version],
        ),
        algorithm="sha256",
    ).hexdigest()
    if request.POST.get("action") == "confirm_retry" and compare_digest(
        request.POST.get("review_signature", "").encode(), signature.encode()
    ):
        return None
    return render(
        request,
        "backoffice/activity_refund_retry_review.html",
        {
            "refund_amount": amount,
            "refund_reference": reference,
            "action_url": action_url,
            "back_url": back_url,
            "review_signature": signature,
            "refund_id": record.pk if isinstance(record, EntitlementRefund) else None,
        },
    )


class SubscriptionCycleRefundView(StaffRequiredMixin, View):
    def post(self, request, pk):
        cycle = get_object_or_404(
            SubscriptionCycle.objects.select_related("entitlement"),
            pk=pk,
            status=SubscriptionCycleStatus.PAID,
        )
        back_url = reverse("backoffice:subscription_detail", args=(cycle.entitlement_id,))
        review_version = None
        if cycle.refund_requires_manual_retry:
            review_version = refund_submission_version(cycle)
            response = _review_activity_refund_retry(
                request,
                cycle,
                amount=cycle.refund_amount_eur,
                reference=cycle.refund_reference,
                version=review_version,
                action_url=reverse("backoffice:subscription_cycle_refund", args=(cycle.pk,)),
                back_url=back_url,
            )
            if response is not None:
                return response
            amount = cycle.refund_amount_eur
            reason = _("Manual refund retry")
        else:
            if request.POST.get("action") == "confirm_retry":
                return redirect(back_url)
            form = SubscriptionRefundForm(request.POST)
            if not form.is_valid():
                for errors in form.errors.values():
                    for error in errors:
                        messages.error(request, error)
                return redirect(back_url)
            amount = form.cleaned_data["amount"]
            reason = form.cleaned_data["reason"]
        try:
            request_subscription_cycle_refund(
                cycle,
                amount=amount,
                actor=request.user,
                reason=reason,
                review_version=review_version,
            )
        except Exception as exc:
            logger.exception(
                "Subscription cycle refund request failed",
                extra={"cycle_id": cycle.pk},
            )
            messages.error(request, str(exc))
        else:
            messages.success(request, _("The refund was requested."))
        return redirect(back_url)


class EntitlementDetailView(StaffRequiredMixin, DetailView):
    """Administrative view of one immutable one-off or pack purchase."""

    template_name = "backoffice/entitlement_detail.html"
    context_object_name = "entitlement"

    def get_queryset(self):
        return ServiceEntitlement.objects.filter(
            offering_mode_snapshot__in=(OfferingMode.ONE_OFF, OfferingMode.PACK),
        ).select_related(
            "customer__user",
            "pet",
            "offering__catalog_offer__catalog_item",
            "offering__catalog_offer__catalog_type",
            "offering__catalog_offer__level",
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        return_url = _operations_next_url(self.request)
        if return_url and urlsplit(return_url).path == reverse("backoffice:payments"):
            context["payments_return_url"] = return_url
            context["entitlement_profile_origin"] = self.request.get_full_path()
        refunds = mark_credit_notes_awaiting_verification(
            self.object.refunds.select_related("requested_by"),
            activity_refund_reference,
        )
        refundable_balance = refundable_entitlement_balance(self.object)
        reservations = future_refund_reservations(self.object).select_related("session")
        for reservation in reservations:
            reservation.access_warning = reservation_access_warning(
                self.object, reservation.session.starts_at, for_staff=True
            )
        context.update(
            {
                "credit_entries": self.object.credit_entries.select_related("created_by"),
                "fulfilments": self.object.fulfilments.order_by("source_unit_number", "id"),
                "upcoming_reservations": reservations,
                "management_events": self.object.management_events.select_related("actor"),
                "refunds": refunds,
                "refundable_balance": refundable_balance,
                "can_request_refund": bool(
                    self.object.paid_at
                    and self.object.provider_capture_id
                    and refundable_balance > Decimal("0.00")
                ),
                "refund_form": EntitlementRefundForm(
                    auto_id="id_purchase_refund_%s",
                    initial={
                        "amount": refundable_balance,
                        "request_token": uuid4(),
                        "revoke_remaining_access": True,
                    },
                ),
                "access_form": EntitlementAccessForm(
                    initial={
                        "action": (
                            EntitlementAccessForm.RESTORE
                            if self.object.access_blocked_at
                            else EntitlementAccessForm.BLOCK
                        )
                    }
                ),
            }
        )
        return context


class EntitlementRefundView(StaffRequiredMixin, View):
    def post(self, request, pk):
        entitlement = get_object_or_404(
            ServiceEntitlement,
            pk=pk,
            offering_mode_snapshot__in=(OfferingMode.ONE_OFF, OfferingMode.PACK),
        )
        action = request.POST.get("action")
        if action in {"recover", "confirm_retry"}:
            try:
                refund_id = int(request.POST.get("refund_id", ""))
            except ValueError as exc:
                raise Http404 from exc
            refund = get_object_or_404(entitlement.refunds, pk=refund_id)
            review_version = None
            if refund.refund_requires_manual_retry:
                review_version = refund_submission_version(refund)
                response = _review_activity_refund_retry(
                    request,
                    refund,
                    amount=refund.amount_eur,
                    reference=refund.refund_reference,
                    version=review_version,
                    action_url=reverse("backoffice:entitlement_refund", args=(entitlement.pk,)),
                    back_url=reverse("backoffice:entitlement_detail", args=(entitlement.pk,)),
                )
                if response is not None:
                    return response
            elif action == "confirm_retry":
                return redirect("backoffice:entitlement_detail", pk=entitlement.pk)
            return self._recover(request, entitlement, refund, review_version=review_version)

        form = EntitlementRefundForm(request.POST)
        if not form.is_valid():
            for errors in form.errors.values():
                for error in errors:
                    messages.error(request, error)
            return redirect("backoffice:entitlement_detail", pk=entitlement.pk)

        values = form.cleaned_data
        signature = salted_hmac(
            "activity.refund.review",
            json.dumps(
                [
                    entitlement.pk,
                    request.user.pk,
                    str(values["request_token"]),
                    format(values["amount"], ".2f"),
                    values["reason"],
                    values["revoke_remaining_access"],
                ]
            ),
            algorithm="sha256",
        ).hexdigest()
        if request.POST.get("action") != "confirm" or not compare_digest(
            values["review_signature"], signature
        ):
            return render(
                request,
                "backoffice/entitlement_refund_review.html",
                {
                    "entitlement": entitlement,
                    "refund": values,
                    "request_token": values["request_token"],
                    "review_signature": signature,
                    "refundable_balance": refundable_entitlement_balance(entitlement),
                    "future_reservation_count": (
                        future_refund_reservations(entitlement).count()
                        if values["revoke_remaining_access"]
                        else None
                    ),
                },
            )

        try:
            refund = request_entitlement_refund(
                entitlement,
                amount=values["amount"],
                actor=request.user,
                reason=values["reason"],
                revoke_remaining_access=values["revoke_remaining_access"],
                request_token=values["request_token"],
            )
        except PaymentGatewayError as exc:
            logger.exception(
                "Activity purchase refund request failed",
                extra={"entitlement_id": entitlement.pk},
            )
            messages.error(request, str(exc))
        else:
            self._report(request, refund)
        return redirect("backoffice:entitlement_detail", pk=entitlement.pk)

    def _recover(self, request, entitlement, refund, *, review_version):
        try:
            if refund.status == RefundStatus.PENDING and refund.provider_refund_id:
                refund = reconcile_entitlement_refund(refund)
            else:
                refund = retry_entitlement_refund_request(
                    refund, actor=request.user, review_version=review_version
                )
        except PaymentGatewayError as exc:
            messages.error(request, str(exc))
        else:
            self._report(request, refund)
        return redirect("backoffice:entitlement_detail", pk=entitlement.pk)

    def _report(self, request, refund):
        if refund.status == RefundStatus.REFUNDED:
            messages.success(request, _("This refund has already been confirmed."))
        elif refund.status == RefundStatus.FAILED:
            messages.warning(
                request, _("The refund needs review or recovery before any new request.")
            )
        else:
            messages.success(
                request, _("The refund is awaiting confirmation by the payment provider.")
            )


class EntitlementAccessView(StaffRequiredMixin, View):
    def post(self, request, pk):
        entitlement = get_object_or_404(ServiceEntitlement, pk=pk)
        form = EntitlementAccessForm(request.POST)
        if not form.is_valid():
            messages.error(request, _("Choose an access action and provide a reason."))
            return redirect(self._return_url(request, entitlement))

        blocked = form.cleaned_data["action"] == EntitlementAccessForm.BLOCK
        set_entitlement_access_block(
            entitlement,
            actor=request.user,
            reason=form.cleaned_data["reason"],
            blocked=blocked,
        )
        messages.success(
            request,
            _("Operational access was blocked.")
            if blocked
            else _("Operational access was restored."),
        )
        return redirect(self._return_url(request, entitlement))

    @staticmethod
    def _return_url(request, entitlement):
        fallback = (
            reverse("backoffice:subscription_detail", kwargs={"pk": entitlement.pk})
            if entitlement.offering_mode_snapshot == OfferingMode.SUBSCRIPTION
            else reverse("backoffice:entitlement_detail", kwargs={"pk": entitlement.pk})
        )
        return _safe_return_url(request, request.POST.get("next"), fallback=fallback)


def _prepare_reservation_actions(reservations, *, now):
    actionable = [
        reservation
        for reservation in reservations
        if not reservation.session.is_cancelled
        and (
            reservation.status == ReservationStatus.BOOKED
            or (
                reservation.status in (ReservationStatus.ATTENDED, ReservationStatus.NO_SHOW)
                and reservation.session.starts_at <= now
            )
        )
    ]
    with_history = [
        reservation
        for reservation in actionable
        if reservation.status != ReservationStatus.ATTENDED
        and (reservation.session.starts_at <= now or reservation.entitlement.access_blocked_at)
    ]
    prefetch_related_objects(with_history, *reservation_attendance_prefetches())
    for reservation in actionable:
        has_started = reservation.session.starts_at <= now
        is_booked = reservation.status == ReservationStatus.BOOKED
        reservation.can_record_attendance = is_booked and has_started
        reservation.can_cancel = is_booked and not has_started
        if reservation.status == ReservationStatus.ATTENDED:
            reservation.can_correct_attendance = True
            continue
        reservation.access_warning = reservation_access_warning(
            reservation.entitlement,
            reservation.session.starts_at,
            check_history=has_started,
            for_staff=True,
        )
        reservation.can_correct_attendance = (
            reservation.status == ReservationStatus.NO_SHOW and not reservation.access_warning
        )


class ActivitySessionDetailView(StaffRequiredMixin, DetailView):
    template_name = "backoffice/activity_session_detail.html"
    context_object_name = "session"

    def get_queryset(self):
        return (
            ActivitySession.objects.select_related("catalog_type")
            .prefetch_related("trainers")
            .annotate(
                reserved_places_value=Count(
                    "reservations", filter=Q(reservations__status__in=RESERVED_PLACE_STATUSES)
                )
            )
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        session = self.object
        now = timezone.now()
        reservations = list(
            session.reservations.select_related(
                "pet__species", "pet__owner__user", "entitlement__customer__user"
            ).order_by("pet__name", "pk")
        )
        _prepare_reservation_actions(reservations, now=now)
        participants, cancellations = [], []
        for reservation in reservations:
            if reservation.status in (
                ReservationStatus.CANCELLED,
                ReservationStatus.LATE_CANCELLED,
            ):
                cancellations.append(reservation)
                continue
            owner = reservation.pet.owner.user
            if not owner.is_staff or owner.pk == self.request.user.pk:
                reservation.owner_profile_url = reverse("backoffice:user_detail", args=(owner.pk,))
            participants.append(reservation)

        origin = _operations_next_url(self.request)
        return_url = origin or reverse(
            "backoffice:calendar",
            query={
                "from": timezone.localdate(session.starts_at),
                "service": session.catalog_type_id,
            },
        )
        if urlsplit(return_url).path == reverse("backoffice:calendar"):
            return_url = _calendar_url_for_session(return_url, session)
        session_url = reverse(
            "backoffice:activity_session_detail",
            args=(session.pk,),
            query={"next": return_url} if origin else None,
        )
        roster_notice_tag = _roster_notice_tag(session.pk, "participants")
        notices = {roster_notice_tag: []}
        for reservation in participants:
            reservation.anchor = _participant_anchor(reservation)
            reservation.attendance_return_url = f"{session_url}#{reservation.anchor}"
            notice_tag = _roster_notice_tag(session.pk, reservation.anchor)
            reservation.roster_messages = notices[notice_tag] = []
        page_messages = []
        for message in messages.get_messages(self.request):
            if message.extra_tags in notices:
                notices[message.extra_tags].append(message)
            else:
                page_messages.append(message)
        attendance_counts = Counter(reservation.status for reservation in participants)
        context.update(
            participants=participants,
            cancellations=cancellations,
            can_accept_reservations=not session.is_cancelled and session.starts_at > now,
            attendance_counts=attendance_counts
            if session.starts_at <= now and not session.is_cancelled
            else None,
            roster_page_messages=page_messages,
            roster_messages=notices[roster_notice_tag],
            return_url=return_url,
            session_url=session_url,
            cancellation_return_url=f"{session_url}#participants",
            edit_url=reverse(
                "backoffice:activity_session_edit",
                args=(session.pk,),
                query={"next": session_url},
            ),
        )
        return context


class ActivitySessionPageMixin(StaffRequiredMixin):
    model = ActivitySession
    form_class = ActivitySessionForm
    template_name = "backoffice/activity_session_form.html"
    default_success_route = "backoffice:calendar"
    success_message_tag = ""

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["return_url"] = _operations_return_url(self.request, "backoffice:calendar")
        return context

    def get_success_url(self):
        next_url = _operations_next_url(self.request)
        if not next_url:
            return reverse(self.default_success_route)
        if urlsplit(next_url).path != reverse("backoffice:calendar"):
            return next_url
        self.success_message_tag = _calendar_session_anchor(self.object)
        return _calendar_url_for_session(next_url, self.object)


class ActivitySessionCreateView(ActivitySessionPageMixin, CreateView):
    default_success_route = "backoffice:activities_dashboard"

    @transaction.atomic
    def form_valid(self, form):
        if not form.lock_and_check_trainers():
            return self.form_invalid(form)
        form.instance.created_by = self.request.user
        response = super().form_valid(form)
        _record_activity_session_change(
            form,
            actor=self.request.user,
            action="created",
        )
        messages.success(self.request, _("Session scheduled."), extra_tags=self.success_message_tag)
        return response


class ActivitySessionUpdateView(ActivitySessionPageMixin, UpdateView):
    def get_initial(self):
        return {**super().get_initial(), "edit_revision": self._edit_revision(self.object)}

    def _edit_revision(self, session):
        values = (
            self.request.user.pk,
            session.pk,
            session.updated_at,
            session.source_series_id,
            session.is_cancelled,
            session.title,
            session.catalog_type_id,
            session.starts_at,
            session.ends_at,
            session.capacity,
            session.notes,
            sorted(session.eligible_levels.values_list("pk", flat=True)),
            sorted(session.trainers.values_list("pk", flat=True)),
        )
        return salted_hmac(
            "activity-session-edit", json.dumps(values, default=str), algorithm="sha256"
        ).hexdigest()

    def form_valid(self, form):
        with transaction.atomic():
            if form.original_series_id is not None:
                SessionSeries.objects.select_for_update().get(pk=form.original_series_id)
            if not form.lock_and_check_trainers():
                return self.form_invalid(form)
            locked_session = get_object_or_404(
                ActivitySession.objects.select_for_update(), pk=form.instance.pk
            )
            self.object = locked_session
            if not locked_session.is_cancelled and not compare_digest(
                form.cleaned_data["edit_revision"], self._edit_revision(locked_session)
            ):
                form.add_error(
                    "edit_revision",
                    _("This session changed while you were editing. Reload and try again."),
                )
                return self.form_invalid(form)
            if not form.validate_locked_session(locked_session):
                return self.form_invalid(form)
            previous_session = copy(locked_session)
            form.instance = construct_instance(form, locked_session, form._meta.fields)
            response = super().form_valid(form)
            event = _record_activity_session_change(
                form,
                actor=self.request.user,
                action="updated",
                previous_session=previous_session,
            )
            if event.details["schedule_changed"]:
                queue_session_notices(
                    event,
                    self.object.reservations.filter(status=ReservationStatus.BOOKED).values_list(
                        "pk", flat=True
                    ),
                )
        messages.success(self.request, _("Session updated."), extra_tags=self.success_message_tag)
        return response

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["cancellation_form"] = ActivitySessionCancellationForm()
        context["can_cancel_session"] = self.object.starts_at > timezone.now()
        context["session_events"] = self.object.events.select_related("actor")
        return context


class ActivitySessionCancelView(StaffRequiredMixin, View):
    def post(self, request, pk):
        session = get_object_or_404(ActivitySession, pk=pk)
        form = ActivitySessionCancellationForm(request.POST)
        if not form.is_valid():
            for errors in form.errors.values():
                for error in errors:
                    messages.error(request, error)
            return_url = _operations_next_url(request)
            return redirect(
                reverse(
                    "backoffice:activity_session_edit",
                    args=(session.pk,),
                    query={"next": return_url} if return_url else None,
                )
            )
        try:
            _cancelled_session, reservation_count = cancel_activity_session(
                session,
                actor=request.user,
                reason=form.cleaned_data["reason"],
            )
        except ActivityReservationError as exc:
            messages.error(request, exc.messages[0])
        else:
            messages.success(
                request,
                _("Session cancelled; %(count)s customer reservations were released.")
                % {"count": reservation_count},
            )
        return redirect(_operations_return_url(request, "backoffice:calendar"))


def _record_activity_session_change(form, *, actor, action, previous_session=None):
    session = form.instance
    previous_schedule = None
    schedule_changed = False
    if previous_session is not None:
        schedule_changed = (session.starts_at, session.ends_at) != (
            previous_session.starts_at,
            previous_session.ends_at,
        )
        previous_schedule = {
            "starts_at": previous_session.starts_at.isoformat(),
            "ends_at": previous_session.ends_at.isoformat(),
            "capacity": previous_session.capacity,
            "catalog_type_id": previous_session.catalog_type_id,
        }
    return ActivitySessionEvent.objects.create(
        session=session,
        action=action,
        actor=actor,
        details={
            "title": session.title,
            "schedule_changed": schedule_changed,
            "catalog_type_id": session.catalog_type_id,
            "starts_at": session.starts_at.isoformat(),
            "ends_at": session.ends_at.isoformat(),
            "capacity": session.capacity,
            "trainer_ids": list(session.trainers.values_list("pk", flat=True)),
            "eligible_level_ids": list(session.eligible_levels.values_list("pk", flat=True)),
            "operational_override": bool(form.cleaned_data.get("override_operational_rules")),
            "override_reason": str(form.cleaned_data.get("override_reason") or ""),
            "conflicts": [
                str(conflict) for conflict in form.cleaned_data.get("operational_conflicts", ())
            ],
            "previous_schedule": previous_schedule,
        },
    )


def bounded_day(day, offset):
    ordinal = min(date.max.toordinal(), max(date.min.toordinal(), day.toordinal() + offset))
    return date.fromordinal(ordinal)


def _calendar_session_anchor(session):
    return f"calendar-session-{session.pk}"


def _calendar_url_for_session(calendar_url, session):
    destination = urlsplit(calendar_url)
    today = timezone.localdate()
    query = QueryDict(destination.query, mutable=True)
    filters = getattr(_calendar_filter_form(query, today=today), "cleaned_data", {})
    start = filters.get("from") or today
    service = filters.get("service")
    matching_service = (
        service.pk == session.catalog_type_id if service else not query.get("service")
    )
    session_day = timezone.localdate(session.starts_at)
    if not matching_service or not start <= session_day <= bounded_day(start, 41):
        query["from"] = session_day.isoformat()
        if not matching_service:
            query.pop("service", None)
        destination = destination._replace(query=query.urlencode())
    return destination._replace(fragment=_calendar_session_anchor(session)).geturl()


def _calendar_filter_form(data, *, today):
    data = data.copy()
    requested_date = data.get("from")
    if requested_date:
        try:
            data["from"] = timezone.datetime.fromisoformat(requested_date).date().isoformat()
        except ValueError:
            pass
    form = CalendarFilterForm(data or None, initial={"from": today})
    form.is_valid()
    return form


class CalendarView(StaffRequiredMixin, TemplateView):
    template_name = "backoffice/calendar.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        today = timezone.localdate()
        filter_form = _calendar_filter_form(self.request.GET, today=today)
        filters = getattr(filter_form, "cleaned_data", {})
        start_date = filters.get("from") or today
        end_date = bounded_day(start_date, 41)
        service = filters.get("service")
        sessions = (
            ActivitySession.objects.filter(
                starts_at__date__range=(start_date, end_date),
            )
            .select_related("catalog_type")
            .prefetch_related("trainers")
            .annotate(
                booked_places=Count(
                    "reservations",
                    filter=Q(reservations__status__in=RESERVED_PLACE_STATUSES),
                ),
                participant_count=Count(
                    "reservations",
                    filter=Q(
                        reservations__status__in=(
                            *RESERVED_PLACE_STATUSES,
                            ReservationStatus.NO_SHOW,
                        )
                    ),
                ),
            )
            .order_by("starts_at", "pk")
        )
        closures = OperationalClosure.objects.filter(
            is_active=True,
            starts_at__date__lte=end_date,
            ends_at__date__gte=start_date,
        )
        if service:
            sessions = sessions.filter(catalog_type=service)
            closures = closures.filter(
                Q(all_operational_services=True) | Q(catalog_types=service),
            ).distinct()

        now = timezone.now()
        by_day = {}
        by_anchor = {}
        for session in sessions:
            day = timezone.localtime(session.starts_at).date()
            session.open_places = max(0, session.capacity - session.booked_places)
            session.has_started = session.starts_at <= now
            session.has_ended = session.ends_at <= now
            session.calendar_anchor = _calendar_session_anchor(session)
            session.calendar_messages = []
            by_day.setdefault(day, []).append(session)
            by_anchor[session.calendar_anchor] = session
        calendar_page_messages = []
        for message in messages.get_messages(self.request):
            session = (
                by_anchor.get(message.extra_tags) if message.level == messages.SUCCESS else None
            )
            if session is None:
                calendar_page_messages.append(message)
            else:
                session.calendar_messages.append(message)
        weeks = {}
        for offset in range((end_date - start_date).days + 1):
            day = bounded_day(start_date, offset)
            week = weeks.setdefault(bounded_day(day, -day.weekday()), [None] * 7)
            week[day.weekday()] = {"date": day, "sessions": by_day.get(day, ())}
        active_weeks = [
            week for week in weeks.values() if any(item and item["sessions"] for item in week)
        ]
        week_sections = []
        for days in active_weeks:
            dates = [day["date"] for day in days if day]
            week_sections.append(
                {
                    "days": days,
                    "first_date": dates[0],
                    "last_date": dates[-1],
                    "is_partial": len(dates) < 7,
                    "anchor": f"calendar-week-{dates[0].isoformat()}",
                }
            )

        def page_url(day):
            query = {"from": day.isoformat()}
            if service:
                query["service"] = service.pk
            return "?" + urlencode(query)

        context.update(
            calendar_page_messages=calendar_page_messages,
            filter_form=filter_form,
            start_date=start_date,
            end_date=end_date,
            weeks=active_weeks,
            week_sections=week_sections,
            previous_url=page_url(bounded_day(start_date, -42)) if start_date > date.min else "",
            next_url=page_url(bounded_day(start_date, 42)) if end_date < date.max else "",
            today_url=page_url(today),
            closures=closures,
        )
        return context


class TrainerListView(StaffRequiredMixin, ListView):
    model = Trainer
    context_object_name = "trainers"
    template_name = "backoffice/trainer_list.html"


class TrainerPhotoView(StaffRequiredMixin, DetailView):
    model = Trainer

    def get(self, request, *args, **kwargs):
        return private_image_response(self.get_object().image)


class TrainerFormMixin(StaffRequiredMixin):
    model = Trainer
    form_class = TrainerForm
    template_name = "backoffice/trainer_form.html"

    def form_valid(self, form):
        messages.success(
            self.request,
            _("Trainer updated.") if self.object else _("Trainer created."),
        )
        return super().form_valid(form)

    def get_success_url(self):
        return reverse("backoffice:trainers")


class TrainerCreateView(TrainerFormMixin, CreateView):
    pass


class TrainerUpdateView(TrainerFormMixin, UpdateView):
    pass


class SessionSeriesListView(StaffRequiredMixin, ListView):
    model = SessionSeries
    context_object_name = "series_list"
    template_name = "backoffice/session_series_list.html"

    def get_queryset(self):
        return (
            SessionSeries.objects.select_related("catalog_type")
            .prefetch_related("trainers", "eligible_levels")
            .annotate(
                latest_session_starts_at=Max(
                    "sessions__starts_at", filter=Q(sessions__is_cancelled=False)
                )
            )
            .order_by("starts_on", "starts_at_time", "pk")
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        for series in context["series_list"]:
            series.planned_sessions, series.long_schedule = weekly_schedule_size(
                series.starts_on, series.ends_on, series.weekdays
            )
            series.confirmation_version = series.updated_at.isoformat()
        return context


class SessionSeriesFormMixin(StaffRequiredMixin):
    model = SessionSeries
    form_class = SessionSeriesForm
    template_name = "backoffice/session_series_form.html"

    def form_valid(self, form):
        if form.instance.created_by_id is None:
            form.instance.created_by = self.request.user
        original_object = self.object
        try:
            with transaction.atomic():
                response = super().form_valid(form)
                result = materialize_session_series(self.object)
        except ValidationError as exc:
            self.object = original_object
            form.add_error(None, ValidationError(exc.messages))
            return self.form_invalid(form)
        messages.success(
            self.request,
            _("Schedule saved: %(created)s sessions created and %(skipped)s closed days skipped.")
            % {"created": result.created, "skipped": result.skipped_closed},
        )
        if result.trainer_conflicts:
            messages.warning(
                self.request,
                _(
                    "Some sessions could not be generated because a trainer is already booked. "
                    "Review the weekly schedule to resolve overlaps."
                ),
            )
        return response

    def get_success_url(self):
        return _operations_return_url(self.request, "backoffice:session_series")

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["return_url"] = self.get_success_url()
        return context


class SessionSeriesCreateView(SessionSeriesFormMixin, CreateView):
    pass


class SessionSeriesUpdateView(SessionSeriesFormMixin, UpdateView):
    pass


class SessionSeriesMaterializeView(StaffRequiredMixin, View):
    @transaction.atomic
    def post(self, request, pk):
        series = get_object_or_404(SessionSeries.objects.select_for_update(), pk=pk)
        _count, long_schedule = weekly_schedule_size(
            series.starts_on, series.ends_on, series.weekdays
        )
        confirmed = request.POST.get("confirm_long_schedule") == "on" and (
            request.POST.get("expected_updated_at") == series.updated_at.isoformat()
        )
        if series.is_active and long_schedule and not confirmed:
            messages.error(request, _("Confirm a schedule that spans more than one year."))
            return redirect(_operations_return_url(request, "backoffice:session_series"))
        try:
            result = materialize_session_series(series)
        except ValidationError as exc:
            messages.error(request, "; ".join(exc.messages))
        else:
            messages.success(
                request,
                _(
                    "Calendar updated: %(created)s created, %(existing)s already existed, "
                    "%(closed)s closed days skipped and %(conflicts)s trainer conflicts skipped."
                )
                % {
                    "created": result.created,
                    "existing": result.existing,
                    "closed": result.skipped_closed,
                    "conflicts": result.trainer_conflicts,
                },
            )
        return redirect(_operations_return_url(request, "backoffice:session_series"))


class ClosureListView(StaffRequiredMixin, ListView):
    model = OperationalClosure
    context_object_name = "closures"
    template_name = "backoffice/closure_list.html"

    def get_queryset(self):
        return OperationalClosure.objects.prefetch_related("catalog_types")


class ClosureFormMixin(StaffRequiredMixin):
    model = OperationalClosure
    form_class = OperationalClosureForm
    template_name = "backoffice/closure_form.html"

    def form_valid(self, form):
        if form.instance.created_by_id is None:
            form.instance.created_by = self.request.user
        response = super().form_valid(form)
        impacted_sessions = ActivitySession.objects.filter(
            starts_at__lt=self.object.ends_at,
            ends_at__gt=self.object.starts_at,
        )
        if not self.object.all_operational_services:
            impacted_sessions = impacted_sessions.filter(
                catalog_type__in=self.object.catalog_types.all()
            )
        impacted_reservations = ActivityReservation.objects.filter(
            session__in=impacted_sessions,
            status__in=RESERVED_PLACE_STATUSES,
        ).count()
        messages.warning(
            self.request,
            _(
                "Closure saved. %(sessions)s existing sessions and %(reservations)s reservations "
                "need an explicit operational decision; none were silently changed."
            )
            % {
                "sessions": impacted_sessions.count(),
                "reservations": impacted_reservations,
            },
        )
        return response

    def get_success_url(self):
        return reverse("backoffice:closures")


class ClosureCreateView(ClosureFormMixin, CreateView):
    pass


class ClosureUpdateView(ClosureFormMixin, UpdateView):
    pass


class WeeklyUsageAdjustmentCreateView(StaffRequiredMixin, FormView):
    form_class = WeeklyUsageAdjustmentForm
    template_name = "backoffice/weekly_usage_adjustment_form.html"

    def dispatch(self, request, *args, **kwargs):
        self.entitlement = get_object_or_404(
            ServiceEntitlement,
            pk=kwargs["pk"],
            offering_mode_snapshot=OfferingMode.SUBSCRIPTION,
        )
        return super().dispatch(request, *args, **kwargs)

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["entitlement"] = self.entitlement
        return kwargs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["entitlement"] = self.entitlement
        return context

    def form_valid(self, form):
        adjustment = form.save(commit=False)
        adjustment.created_by = self.request.user
        adjustment.full_clean()
        adjustment.save()
        messages.success(self.request, _("Extra uses granted for the selected week."))
        return redirect("backoffice:subscription_detail", pk=self.entitlement.pk)


CATALOG_VISIBILITY = {
    "public": _("On the website"),
    "extra": _("Extra"),
    "team": _("Team only"),
    "paused": _("Inactive"),
}


def catalog_management_offers():
    """Classify offers by the public purchase and reservation paths."""
    available = CatalogOffer.objects.available().filter(pk=OuterRef("pk"))
    public = Q(is_public=True) & (
        Q(catalog_type__workflow=CatalogWorkflow.DATE_RANGE, catalog_item__currency__iexact="EUR")
        | Q(is_standalone=True, activity_offering__is_published=True) & online_activity_prices()
    )
    assignments = AddOnAvailability.objects.filter(
        add_on_id=OuterRef("pk"),
        is_active=True,
        target_type__is_active=True,
    ).filter(Q(target_level__isnull=True) | Q(target_level__is_active=True))
    hotel_assignment = assignments.filter(target_type__workflow=CatalogWorkflow.DATE_RANGE)
    activity_assignment = assignments.filter(
        target_type__workflow__in=(CatalogWorkflow.FULL_DAY_SLOT, CatalogWorkflow.TIMED_SLOT),
    )
    extra = Q(
        catalog_type__workflow=CatalogWorkflow.FLEXIBLE,
        activity_offering__mode=OfferingMode.ONE_OFF,
        activity_offering__is_published=True,
    ) & (
        (Q(is_public=True, catalog_item__currency__iexact="EUR") & Q(Exists(hotel_assignment)))
        | (online_activity_prices() & Q(Exists(activity_assignment)))
    )
    return CatalogOffer.objects.select_related(
        "catalog_type",
        "level",
        "catalog_item",
        "activity_offering",
    ).annotate(
        management_visibility=Case(
            When(~Exists(available), then=Value("paused")),
            When(public, then=Value("public")),
            When(extra, then=Value("extra")),
            default=Value("team"),
        ),
    )


def catalog_hotel_photo_sources(offers):
    if not any(offer.catalog_item.supersedes_id for offer in offers):
        return {}
    return {
        pk: (code, previous)
        for pk, code, previous in CatalogItem.objects.filter(
            booking_kind=hotel_models.CatalogBookingKind.STAY,
        ).values_list("pk", "item_code", "supersedes_id")
    }


def catalog_management_image(service, offers, hotel_sources):
    if service.image:
        return service.image_url
    for offer in offers:
        if offer.image or (offer.level_id and offer.level.image):
            return offer.image_url
    if service.workflow == CatalogWorkflow.DATE_RANGE:
        for offer in offers:
            item = offer.catalog_item
            code, previous = item.item_code, item.supersedes_id
            seen = {item.pk}
            while True:
                if photo := HOTEL_PHOTOS.get(code):
                    return static(photo)
                if previous not in hotel_sources or previous in seen:
                    break
                seen.add(previous)
                code, previous = hotel_sources[previous]
        return ""
    return service.workflow_image_url


class CatalogListView(StaffRequiredMixin, TemplateView):
    template_name = "backoffice/catalog_list.html"

    visibility_labels = {"all": _("All"), **CATALOG_VISIBILITY}
    workflow_labels = {
        CatalogWorkflow.DATE_RANGE: _("Overnight stay"),
        CatalogWorkflow.FULL_DAY_SLOT: _("Full day"),
        CatalogWorkflow.TIMED_SLOT: _("Timed session"),
        CatalogWorkflow.FLEXIBLE: _("Date to be arranged"),
    }

    @staticmethod
    def matching_offers(offers, search, price):
        if not search:
            return []
        can_match_code_part = any(character.isalpha() for character in search)
        matches = []
        for offer in offers:
            item = offer.catalog_item
            code = item.item_code.casefold()
            code_matches = code == search or (can_match_code_part and search in code)
            price_matches = item.currency.upper() == "EUR" and item.unit_price_eur == price
            name_matches = price is None and search in offer.name.casefold()
            if code_matches or price_matches or name_matches:
                matches.append(
                    {
                        "offer": offer,
                        "show_code": code_matches,
                        "visibility": CATALOG_VISIBILITY[offer.management_visibility],
                    }
                )
        return matches

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        search = self.request.GET.get("q", "").strip()
        needle = search.casefold()
        amount = re.fullmatch(r"([0-9]{1,10}(?:[.,][0-9]{1,2})?)(?:\s*€)?", search)
        price = Decimal(amount[1].replace(",", ".")) if amount else None
        selected_visibility = self.request.GET.get("visibility", "all")
        if selected_visibility not in self.visibility_labels:
            selected_visibility = "all"
        catalog = list(
            CatalogType.objects.prefetch_related(
                Prefetch(
                    "offers",
                    queryset=catalog_management_offers(),
                ),
            )
            .exclude(slug=EXTRA_CATALOG_SLUG)
            .order_by("order", "name")
        )
        hotel_sources = catalog_hotel_photo_sources(
            offer
            for service in catalog
            if service.workflow == CatalogWorkflow.DATE_RANGE
            for offer in service.offers.all()
        )

        rows = []
        for service in catalog:
            offers = list(service.offers.all())
            matches = self.matching_offers(offers, needle, price)
            service_matches = price is None and needle in service.name.casefold()
            if needle and not matches and not service_matches:
                continue
            available = [offer for offer in offers if offer.management_visibility != "paused"]
            visible = [offer for offer in available if offer.management_visibility == "public"]
            extras = [offer for offer in available if offer.management_visibility == "extra"]
            visibility = "public" if visible else "extra" if extras else "team"
            if not service.is_active:
                visibility = "paused"
            if selected_visibility != "all" and selected_visibility != visibility:
                continue
            selected = visible or extras or available or offers
            currencies = {offer.catalog_item.currency.upper() for offer in selected}
            currency = next(iter(currencies)) if len(currencies) == 1 else None
            prices = [offer.catalog_item.unit_price_eur for offer in selected] if currency else []
            rows.append(
                {
                    "service": service,
                    "workflow": self.workflow_labels[service.workflow],
                    "image_url": catalog_management_image(service, offers, hotel_sources),
                    "price": min(prices, default=None),
                    "currency": currency,
                    "price_range": len(set(prices)) > 1,
                    "offer_count": len(offers),
                    "matches": matches,
                    "visibility": self.visibility_labels[visibility],
                    "is_public": visibility == "public",
                }
            )

        context.update(
            catalog_rows=rows,
            catalog_query=search,
            visibility_filters=[
                {
                    "value": state,
                    "label": label,
                    "selected": state == selected_visibility,
                    "url": "?" + urlencode({"q": search, "visibility": state}),
                }
                for state, label in self.visibility_labels.items()
            ],
            selected_visibility=selected_visibility,
            usable_import_count=usable_imports().count(),
            sync_attention_count=CatalogItem.objects.filter(
                sync_status__in=CATALOG_SYNC_ATTENTION_STATUSES
            ).count(),
            pending_sync_count=CatalogItem.objects.filter(
                sync_status=CatalogSyncStatus.PENDING
            ).count(),
        )
        return context


class CatalogOptionalServicesView(StaffRequiredMixin, FormView):
    """Manage reusable optional services from one catalog-level workspace."""

    form_class = OptionalServiceConfigurationForm
    template_name = "backoffice/catalog_optional_services.html"

    def get_initial(self):
        initial = super().get_initial()
        requested_target = self.request.GET.get("target", "").strip()
        if not requested_target:
            return {**initial, "target": ""}
        try:
            target_type, target_level = resolve_optional_service_target(requested_target)
        except ValidationError:
            return {**initial, "target": ""}
        initial["target"] = requested_target
        initial["add_on_ids"] = AddOnAvailability.objects.filter(
            target_type=target_type,
            target_level=target_level,
            is_active=True,
        ).values_list("add_on_id", flat=True)
        return initial

    def form_valid(self, form):
        target = form.cleaned_data["target"]
        baseline = read_selection(
            self.request.user, self.request.POST.get("baseline", ""), target, baseline=True
        )
        if baseline is None:
            messages.warning(self.request, OUTDATED_SELECTION)
            return redirect(extras_url(target))
        try:
            result = replace_optional_services(
                target_type=form.target_type,
                target_level=form.target_level,
                optional_service_ids=list(
                    form.cleaned_data["add_on_ids"].values_list("pk", flat=True)
                ),
                actor=self.request.user,
                baseline_ids=set(baseline["added"]),
                baseline_inherited_ids=set(baseline["inherited"]),
            )
        except OptionalServiceSelectionChanged:
            messages.warning(self.request, OUTDATED_SELECTION)
            return redirect(extras_url(target))
        except InvalidOptionalServiceConfiguration:
            form.add_error(
                "add_on_ids",
                _("The optional-service selection is no longer valid. Refresh and try again."),
            )
            return self.form_invalid(form)

        logger.info(
            "catalog optional services updated",
            extra={
                "actor_id": self.request.user.pk,
                "catalog_type_id": form.target_type.pk,
                "catalog_level_id": getattr(form.target_level, "pk", None),
                "activated_count": result.activated,
                "deactivated_count": result.deactivated,
            },
        )
        if result.activated or result.deactivated:
            messages.success(self.request, _("Extras updated."))
        else:
            messages.info(self.request, _("There were no changes to save."))
        return redirect(extras_url(target))

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        form = context["form"]
        target_value = form.data.get("target") if form.is_bound else form.initial.get("target")
        try:
            target_type, target_level = resolve_optional_service_target(target_value)
        except ValidationError:
            target_type, target_level = None, None

        context.update(
            {
                "target_type": target_type,
                "target_level": target_level,
                "unavailable_target": target_type is None
                and not form.is_bound
                and bool(self.request.GET.get("target", "").strip()),
                "available_optional_services": (),
                "selected_optional_services": (),
                "inherited_optional_services": (),
            }
        )
        if target_type is None:
            return context

        direct_assignments = AddOnAvailability.objects.filter(
            target_type=target_type,
            target_level=target_level,
            is_active=True,
        )
        direct_ids = set(direct_assignments.values_list("add_on_id", flat=True))
        inherited_ids = set()
        if target_level is not None:
            inherited_ids = set(
                AddOnAvailability.objects.filter(
                    target_type=target_type,
                    target_level__isnull=True,
                    is_active=True,
                ).values_list("add_on_id", flat=True)
            )

        offers = optional_service_offers()
        available_offers = offers.exclude(catalog_type=target_type)
        saved_ids = direct_ids
        if not form.is_bound:
            draft = read_selection(
                self.request.user,
                self.request.GET.get("draft", ""),
                target_value,
            )
            if draft:
                added = set(
                    available_offers.filter(pk__in=draft["added"]).values_list("pk", flat=True)
                )
                direct_ids = (saved_ids | added) - set(draft["removed"]) - inherited_ids
        context.update(
            {
                "discard_extras_url": extras_url(target_value),
                "baseline_selection": signed_selection(
                    self.request.user,
                    target_value,
                    added=saved_ids,
                    baseline=True,
                    inherited=inherited_ids,
                ),
                "saved_optional_service_ids": sorted(saved_ids),
                "selected_optional_services": offers.filter(pk__in=direct_ids),
                "inherited_optional_services": offers.filter(pk__in=inherited_ids),
                "available_optional_services": available_offers.exclude(
                    pk__in=direct_ids | inherited_ids
                ),
                "editable_extras": [
                    {"offer": offer, "selected": offer.pk in direct_ids}
                    for offer in available_offers.exclude(pk__in=inherited_ids)
                ],
            }
        )
        return context


class CatalogTypeDetailView(StaffRequiredMixin, DetailView):
    model = CatalogType
    context_object_name = "catalog_type"
    template_name = "backoffice/catalog_type_detail.html"

    def get_queryset(self):
        offers = catalog_management_offers()
        extras = AddOnAvailability.objects.filter(is_active=True).select_related(
            "add_on__catalog_item",
            "add_on__catalog_type",
            "add_on__level",
            "target_level",
        )
        return CatalogType.objects.prefetch_related(
            Prefetch("levels__offers", queryset=offers),
            Prefetch("offers", queryset=offers),
            Prefetch("available_add_ons", queryset=extras, to_attr="configured_extras"),
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        service = self.object
        offers = list(service.offers.all())
        states = {offer.management_visibility for offer in offers}
        visibility = next((state for state in ("public", "extra") if state in states), "team")
        if not service.is_active:
            visibility = "paused"
        hotel_sources = (
            catalog_hotel_photo_sources(offers)
            if service.workflow == CatalogWorkflow.DATE_RANGE
            else {}
        )
        context.update(
            workflow=WORKFLOW_LABELS[service.workflow],
            service_image_url=catalog_management_image(service, offers, hotel_sources),
            direct_offers=[offer for offer in offers if offer.level_id is None],
            service_visibility=CATALOG_VISIBILITY[visibility],
            can_configure_extras=reservable_targets().filter(pk=service.pk).exists(),
        )
        return context


class CatalogTypeCreateView(StaffRequiredMixin, CreateView):
    model = CatalogType
    form_class = CatalogTypeForm
    template_name = "backoffice/catalog_type_form.html"

    def form_valid(self, form):
        form.instance.created_by = self.request.user
        messages.success(self.request, _("Catalog type created."))
        return super().form_valid(form)

    def get_success_url(self):
        return reverse("backoffice:catalog_type_detail", kwargs={"pk": self.object.pk})


class CatalogTypeUpdateView(StaffRequiredMixin, UpdateView):
    model = CatalogType
    form_class = CatalogTypeForm
    template_name = "backoffice/catalog_type_form.html"

    def form_valid(self, form):
        messages.success(self.request, _("Catalog type updated."))
        return super().form_valid(form)

    def get_success_url(self):
        return reverse("backoffice:catalog_type_detail", kwargs={"pk": self.object.pk})


class CatalogLevelFormMixin(StaffRequiredMixin, FormView):
    form_class = CatalogLevelForm
    template_name = "backoffice/catalog_level_form.html"
    level = None

    def dispatch(self, request, *args, **kwargs):
        self.catalog_type = get_object_or_404(CatalogType, pk=kwargs["type_pk"])
        if "pk" in kwargs:
            self.level = get_object_or_404(
                CatalogLevel,
                pk=kwargs["pk"],
                catalog_type=self.catalog_type,
            )
        return super().dispatch(request, *args, **kwargs)

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs.update({"catalog_type": self.catalog_type, "instance": self.level})
        return kwargs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update({"catalog_type": self.catalog_type, "level": self.level})
        return context

    def form_valid(self, form):
        level = form.save(commit=False)
        if level.created_by_id is None:
            level.created_by = self.request.user
        level.save()
        messages.success(
            self.request,
            _("Catalog level updated.") if self.level else _("Catalog level created."),
        )
        return redirect("backoffice:catalog_type_detail", pk=self.catalog_type.pk)


class CatalogLevelCreateView(CatalogLevelFormMixin):
    pass


class CatalogLevelUpdateView(CatalogLevelFormMixin):
    pass


class CatalogLevelOrderView(StaffRequiredMixin, View):
    """Persist the complete visual order of a catalog type's levels."""

    http_method_names = ("post",)

    def post(self, request, *args, **kwargs):
        catalog_type = get_object_or_404(CatalogType, pk=kwargs["type_pk"])
        try:
            payload = json.loads(request.body)
            ordered_level_ids = payload["level_ids"]
        except (json.JSONDecodeError, KeyError, TypeError, UnicodeDecodeError):
            return JsonResponse({"error": _("Invalid level order.")}, status=400)

        if not isinstance(ordered_level_ids, list) or any(
            isinstance(level_id, bool) or not isinstance(level_id, int)
            for level_id in ordered_level_ids
        ):
            return JsonResponse({"error": _("Invalid level order.")}, status=400)

        try:
            reorder_catalog_levels(
                catalog_type=catalog_type,
                ordered_level_ids=ordered_level_ids,
            )
        except InvalidCatalogLevelOrder:
            return JsonResponse({"error": _("Invalid level order.")}, status=400)

        logger.info(
            "catalog levels reordered",
            extra={
                "actor_id": request.user.pk,
                "catalog_type_id": catalog_type.pk,
                "catalog_level_ids": ordered_level_ids,
            },
        )
        return JsonResponse({"message": _("Catalog level order saved.")})


class CatalogOfferFormMixin(StaffRequiredMixin, FormView):
    form_class = ManagedCatalogOfferForm
    template_name = "backoffice/catalog_offer_form.html"
    confirmation_salt = "backoffice.catalog.price-or-plan"
    confirmation_max_age = 24 * 60 * 60
    offer = None
    creation_token = None

    def dispatch(self, request, *args, **kwargs):
        self.catalog_type = get_object_or_404(CatalogType, pk=kwargs["type_pk"])
        if "pk" in kwargs:
            self.offer = get_object_or_404(
                CatalogOffer.objects.select_related("catalog_item", "level", "activity_offering"),
                pk=kwargs["pk"],
                catalog_type=self.catalog_type,
            )
        return super().dispatch(request, *args, **kwargs)

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs.update(catalog_type=self.catalog_type, instance=copy(self.offer))
        return kwargs

    def get_initial(self):
        initial = super().get_initial()
        if not self.offer and self.request.GET.get("level"):
            initial["level"] = self.request.GET["level"]
        if self.request.method in {"GET", "HEAD"}:
            initial["edit_confirmation"] = signing.dumps(
                {
                    "scope": self._offer_scope(),
                    "revision": self._offer_revision(),
                    "creation": None if self.offer else str(uuid4()),
                },
                salt=self.confirmation_salt,
            )
        return initial

    def _offer_scope(self):
        return [self.request.user.pk, self.catalog_type.pk, getattr(self.offer, "pk", None)]

    def _offer_revision(self):
        revision = [
            self.catalog_type.updated_at.isoformat(),
            self.catalog_type.workflow,
            self.catalog_type.is_active,
            self.catalog_type.default_cancellation_notice_hours,
        ]
        if self.offer:
            offer, item = self.offer, self.offer.catalog_item
            sales_terms = getattr(offer, "activity_offering", None)
            revision.extend(
                [
                    offer.updated_at.isoformat(),
                    *(
                        getattr(offer, offer._meta.get_field(field).attname)
                        for field in ManagedCatalogOfferForm._meta.fields
                    ),
                    offer.catalog_item_id,
                    offer.effective_cancellation_notice_hours,
                    item.toconline_id,
                    item.origin,
                    item.name,
                    item.description,
                    item.toconline_type,
                    item.unit_price_eur,
                    item.tax_code,
                    item.currency,
                    item.is_public,
                    item.is_active,
                    item.is_configured,
                    (
                        (
                            sales_terms.updated_at.isoformat(),
                            sales_terms.mode,
                            sales_terms.included_sessions,
                            sales_terms.sessions_per_week,
                            sales_terms.validity_days,
                            sales_terms.billing_frequency,
                            sales_terms.cancellation_notice_hours,
                            sales_terms.is_published,
                        )
                        if sales_terms
                        else None
                    ),
                ]
            )
        return salted_hmac(
            self.confirmation_salt, json.dumps(revision, default=str), algorithm="sha256"
        ).hexdigest()

    def post(self, request, *args, **kwargs):
        token = request.POST.get("edit_confirmation", "")
        try:
            if not token or len(token) > 2048:
                raise ValueError
            confirmation = signing.loads(
                token,
                salt=self.confirmation_salt,
                max_age=self.confirmation_max_age,
            )
            if confirmation["scope"] != self._offer_scope():
                raise ValueError
            if not self.offer:
                self.creation_token = UUID(confirmation["creation"])
        except (signing.BadSignature, KeyError, TypeError, ValueError):
            return self._offer_conflict(_("Open the latest form before saving this price or plan."))

        with transaction.atomic():
            self.catalog_type = get_object_or_404(
                CatalogType.objects.select_for_update(), pk=self.catalog_type.pk
            )
            if self.offer:
                self._lock_offer()
            else:
                created_offer = CatalogOffer.objects.filter(
                    catalog_type=self.catalog_type,
                    creation_token=self.creation_token,
                    created_by=request.user,
                ).first()
                if created_offer:
                    messages.info(request, _("This form has already created a price or plan."))
                    return redirect(
                        "backoffice:catalog_offer_edit",
                        type_pk=self.catalog_type.pk,
                        pk=created_offer.pk,
                    )

            if confirmation.get("revision") != self._offer_revision():
                return self._offer_conflict(
                    _(
                        "This price or plan changed while you were editing. "
                        "Open the latest version and apply your changes there."
                    )
                )
            return super().post(request, *args, **kwargs)

    def _lock_offer(self):
        # Activity checkout locks the sales terms before the offer and its fiscal item.
        sales_terms = (
            ServiceOffering.objects.select_for_update()
            .filter(catalog_offer_id=self.offer.pk)
            .first()
        )
        self.offer = get_object_or_404(
            CatalogOffer.objects.select_for_update(),
            pk=self.offer.pk,
            catalog_type=self.catalog_type,
        )
        self.offer.catalog_item = CatalogItem.objects.select_for_update().get(
            pk=self.offer.catalog_item_id
        )
        if sales_terms:
            self.offer.activity_offering = sales_terms

    def _offer_conflict(self, message):
        form = self.get_form()
        form.add_error(None, message)
        return self.render_to_response(
            self.get_context_data(form=form, reload_form_url=self.request.path), status=409
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(
            {
                "catalog_type": self.catalog_type,
                "offer": self.offer,
                "catalog_versions": (
                    catalog_version_history(self.offer.catalog_item) if self.offer else ()
                ),
            }
        )
        return context

    def form_valid(self, form):
        if form.instance.created_by_id is None:
            form.instance.created_by = self.request.user
        if self.creation_token:
            form.instance.creation_token = self.creation_token
        try:
            offer = form.save()
        except ValidationError as exc:
            form.add_error(None, " ".join(exc.messages))
            return self.form_invalid(form)
        if not self.offer:
            feedback = _("Price or plan created and queued for TOConline synchronization.")
        elif offer.catalog_item.sync_status == CatalogSyncStatus.PENDING:
            feedback = _("Price or plan updated and queued for TOConline synchronization.")
        else:
            feedback = _("Price or plan updated.")
        messages.success(self.request, feedback)
        return redirect("backoffice:catalog_type_detail", pk=self.catalog_type.pk)


class CatalogOfferCreateView(CatalogOfferFormMixin):
    pass


class CatalogOfferUpdateView(CatalogOfferFormMixin):
    pass


class CatalogProjectionListView(StaffRequiredMixin, ListView):
    template_name = "backoffice/catalog_projection_list.html"
    context_object_name = "catalog_items"
    paginate_by = 40

    def get_queryset(self):
        queryset = CatalogItem.objects.select_related("catalog_offer").annotate(
            can_link=Exists(usable_imports(CatalogItem.objects.filter(pk=OuterRef("pk")))),
        )
        state = self.request.GET.get("state")
        if state == "available":
            queryset = queryset.filter(can_link=True)
        elif state == "attention":
            queryset = queryset.filter(sync_status__in=CATALOG_SYNC_ATTENTION_STATUSES)
        query = self.request.GET.get("q", "").strip()
        if query:
            queryset = queryset.filter(
                Q(name__icontains=query)
                | Q(item_code__icontains=query)
                | Q(toconline_id__icontains=query)
            )
        return queryset.order_by("family_name", "name", "id")

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["query"] = self.request.GET.get("q", "").strip()
        state = self.request.GET.get("state")
        context["projection_state"] = state if state in {"available", "attention"} else ""
        return context


class CatalogSyncView(StaffRequiredMixin, View):
    def post(self, request):
        try:
            result = TocOnlineCatalogSynchronizer().synchronize()
        except CatalogSyncError as exc:
            logger.warning("TOConline catalog synchronization rejected: %s", exc)
            messages.error(request, _("The TOConline catalog could not be synchronized."))
        except Exception:
            logger.exception("Unexpected TOConline catalog synchronization failure")
            messages.error(request, _("The TOConline catalog could not be synchronized."))
        else:
            messages.success(
                request,
                _(
                    "TOConline synchronized: %(published)s published, %(created)s imported, "
                    "%(updated)s refreshed, %(deactivated)s unavailable and "
                    "%(diverged)s divergent."
                )
                % {
                    "created": result.created,
                    "updated": result.updated,
                    "deactivated": result.deactivated,
                    "published": result.published,
                    "diverged": result.diverged,
                },
            )
        return redirect("backoffice:catalog")


def _participant_anchor(reservation):
    return f"participant-{reservation.pk}"


def _roster_notice_tag(session_id, anchor):
    return f"activity-session-{session_id}-{anchor}"


def _roster_message_tag(return_url, reservation):
    destination = urlsplit(return_url)
    roster = reverse("backoffice:activity_session_detail", args=(reservation.session_id,))
    if destination.path == roster and destination.fragment in (
        _participant_anchor(reservation),
        "participants",
    ):
        return _roster_notice_tag(reservation.session_id, destination.fragment)
    return ""


class ActivityReservationStatusView(StaffRequiredMixin, View):
    allowed_statuses = {
        ReservationStatus.ATTENDED,
        ReservationStatus.NO_SHOW,
        ReservationStatus.BOOKED,
    }

    def post(self, request, pk):
        reservation = get_object_or_404(ActivityReservation, pk=pk)
        return_url = _safe_return_url(
            request, request.POST.get("next"), fallback=reverse("backoffice:activities_dashboard")
        )
        message_tag = _roster_message_tag(return_url, reservation)
        status = request.POST.get("status")
        if status not in self.allowed_statuses or reservation.status in {
            ReservationStatus.CANCELLED,
            ReservationStatus.LATE_CANCELLED,
        }:
            if message_tag and reservation.status in (
                ReservationStatus.CANCELLED,
                ReservationStatus.LATE_CANCELLED,
            ):
                return_url = urlsplit(return_url)._replace(fragment="participants").geturl()
                message_tag = _roster_notice_tag(reservation.session_id, "participants")
            messages.error(
                request, _("That reservation status change is not allowed."), extra_tags=message_tag
            )
        else:
            try:
                set_reservation_attendance(
                    reservation,
                    status=status,
                    actor=request.user,
                )
            except ActivityReservationError as exc:
                messages.error(request, exc.messages[0], extra_tags=message_tag)
            else:
                messages.success(request, _("Reservation status updated."), extra_tags=message_tag)
        return redirect(return_url)


class ActivityReservationCancelView(StaffRequiredMixin, View):
    template_name = "backoffice/activity_reservation_cancel.html"

    def get(self, request, pk):
        reservation = self._reservation(pk)
        return render(
            request,
            self.template_name,
            {
                "reservation": reservation,
                "form": ActivityReservationCancellationForm(),
                "return_url": self._return_url(request),
            },
        )

    def post(self, request, pk):
        reservation = self._reservation(pk)
        form = ActivityReservationCancellationForm(request.POST)
        return_url = self._return_url(request)
        if not form.is_valid():
            return render(
                request,
                self.template_name,
                {
                    "reservation": reservation,
                    "form": form,
                    "return_url": return_url,
                },
            )
        try:
            cancelled, credit_returned = cancel_reservation(
                reservation,
                actor=request.user,
                override_policy=form.cleaned_data["restore_entitlement"],
                reason=form.cleaned_data["reason"],
            )
        except ActivityReservationError as exc:
            form.add_error(None, exc.messages[0])
            return render(
                request,
                self.template_name,
                {
                    "reservation": reservation,
                    "form": form,
                    "return_url": return_url,
                },
            )
        message_tag = _roster_message_tag(return_url, reservation)
        if credit_returned:
            success_message = _("Reservation cancelled and the use was returned.")
        elif cancelled.status == ReservationStatus.LATE_CANCELLED:
            success_message = _(
                "Reservation cancelled after the deadline without returning the use."
            )
        else:
            success_message = _("Reservation cancelled.")
        messages.success(request, success_message, extra_tags=message_tag)
        return redirect(return_url)

    @staticmethod
    def _reservation(pk):
        return get_object_or_404(
            ActivityReservation.objects.select_related(
                "session",
                "pet",
                "entitlement__customer__user",
            ),
            pk=pk,
            status=ReservationStatus.BOOKED,
        )

    @staticmethod
    def _return_url(request):
        return _safe_return_url(
            request,
            request.POST.get("next") or request.GET.get("next"),
            fallback=reverse("backoffice:activities_dashboard"),
        )


class DashboardView(StaffRequiredMixin, TemplateView):
    template_name = "backoffice/dashboard.html"

    MOVEMENT_GROUPS = (
        ("arrivals", _("Arrivals today"), _("No arrivals expected today.")),
        ("staying", _("Stays in progress"), _("No stays carried over from a previous day.")),
        ("departures", _("Departures today"), _("No departures expected today.")),
        ("care", _("Care today"), _("No care notes for today's stays.")),
    )
    VIEWS = ("today", "upcoming", "all", *(key for key, _title, _empty in MOVEMENT_GROUPS))

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        today = timezone.localdate()
        form = BookingStayFilterForm(self.request.GET or None)
        requested_view = self.request.GET.get("view")
        has_search_filters = any(self.request.GET.get(name) for name in (*form.fields, "page"))
        view = (
            requested_view
            if requested_view in self.VIEWS
            else ("all" if has_search_filters else "today")
        )
        groups = hotel_movement_groups(today) if view not in ("all", "upcoming") else {}
        filters = form.cleaned_data if view == "all" and form.is_valid() else {}
        if view == "all":
            stays = filtered_booking_stays(filters)
        elif view == "upcoming":
            stays = upcoming_hotel_movements(today)
        else:
            stays = groups.get(view, ())
        paginator = Paginator(stays, 25)
        page_obj = paginator.get_page(self.request.GET.get("page"))
        payment_attention_count = movement_queryset(
            {"type": "hotel", "state": "attention"}, timezone.now()
        ).count()
        document_attention_bookings = list(
            hotel_document_errors_without_movement()
            .annotate(total=Window(Count("pk")))
            .order_by("pk")
            .values("pk", "total")[:3]
        )
        catalog_sync_attention_count = CatalogItem.objects.filter(
            sync_status__in=CATALOG_SYNC_ATTENTION_STATUSES
        ).count()
        customer_sync_attention_count = (
            get_user_model().objects.filter(CUSTOMER_SYNC_FAILURE).count()
        )
        activity_document_attention_count = (
            ServiceEntitlement.objects.filter(
                document_status=hotel_models.BookingDocumentStatus.FAILED
            ).count()
            + SubscriptionCycle.objects.filter(
                document_status=hotel_models.BookingDocumentStatus.FAILED
            ).count()
        )
        document_attention_count = (
            document_attention_bookings[0]["total"] if document_attention_bookings else 0
        )
        results_anchor = "#stay-results-title" if view == "all" else "#hotel-results"
        movement_groups = [
            {
                "key": key,
                "title": title,
                "empty": empty,
                "count": len(group),
                "preview": group[:3],
                "url": reverse("backoffice:dashboard", query={"view": key}),
            }
            for key, title, empty in self.MOVEMENT_GROUPS
            if (group := groups.get(key)) is not None
        ]
        advanced_stay_filters = any(
            field.value() and (field.name != "date_mode" or field.value() != "overlap")
            for field in form
            if field.name != "q"
        )

        context.update(
            {
                "filter_form": form,
                "advanced_stay_filters": advanced_stay_filters,
                "hotel_view": view,
                "hotel_return_url": self.request.get_full_path() + results_anchor,
                "hotel_attention_count": (
                    payment_attention_count
                    + document_attention_count
                    + catalog_sync_attention_count
                    + customer_sync_attention_count
                    + activity_document_attention_count
                ),
                "movement_groups": movement_groups,
                "selected_movement_group": next(
                    (group for group in movement_groups if group["key"] == view), None
                ),
                "upcoming_last_day": today + timedelta(days=7),
                "stays": page_obj.object_list,
                "page_obj": page_obj,
                "paginator": paginator,
                "is_paginated": page_obj.has_other_pages(),
                "payment_attention_count": payment_attention_count,
                "document_attention_bookings": document_attention_bookings,
                "document_attention_count": document_attention_count,
                "catalog_sync_attention_count": catalog_sync_attention_count,
                "customer_sync_attention_count": customer_sync_attention_count,
                "activity_document_attention_count": activity_document_attention_count,
                "today": today,
            }
        )
        return context


def active_customer_dogs():
    return (
        Pet.objects.filter(
            deleted_at__isnull=True,
        )
        .filter(
            Q(species__name__iexact="Dog")
            | Q(species__name_en__iexact="Dog")
            | Q(species__name_pt__iexact="Cão"),
        )
        .order_by("name", "pk")
    )


class UsersListView(StaffRequiredMixin, ListView):
    template_name = "backoffice/users_list.html"
    context_object_name = "users"
    paginate_by = 20

    def get_queryset(self):
        queryset = (
            get_user_model()
            .objects.select_related("customer_profile")
            .filter(
                is_staff=False,
            )
            .prefetch_related(
                Prefetch(
                    "customer_profile__pets",
                    queryset=active_customer_dogs(),
                    to_attr="active_dogs",
                )
            )
        )
        self.filter_form = CustomerListFilterForm(self.request.GET or None)
        if self.filter_form.is_valid():
            filters = self.filter_form.cleaned_data
            query = " ".join(filters["q"].split())
            if query:
                named_dog = active_customer_dogs().filter(
                    owner__user_id=OuterRef("pk"),
                    name__icontains=query,
                )
                queryset = queryset.alias(
                    full_name=Concat("first_name", Value(" "), "last_name"),
                ).filter(
                    Q(full_name__icontains=query)
                    | Q(username__icontains=query)
                    | Q(email__icontains=query)
                    | Q(customer_profile__billing_phone__icontains=query)
                    | Q(customer_profile__tax_number__icontains=query)
                    | Q(Exists(named_dog))
                )
            if filters["status"] == "active":
                queryset = queryset.filter(is_active=True).exclude(
                    password__startswith=UNUSABLE_PASSWORD_PREFIX,
                )
            elif filters["status"] == "inactive":
                queryset = queryset.filter(is_active=False)
            elif filters["status"] == "invited":
                queryset = queryset.filter(
                    is_active=True,
                    password__startswith=UNUSABLE_PASSWORD_PREFIX,
                )
            elif filters["status"] == "sync_failed":
                queryset = queryset.filter(CUSTOMER_SYNC_FAILURE)
        return queryset.order_by("first_name", "last_name", "username")

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["filter_form"] = self.filter_form
        return context


class UserCreateView(StaffRequiredMixin, FormView):
    template_name = "backoffice/user_create.html"
    form_class = CustomerInvitationForm

    def form_valid(self, form):
        try:
            user = form.save()
        except ValidationError as exc:
            form.add_error("email", exc)
            return self.form_invalid(form)
        try:
            send_customer_invitation(user)
        except Exception:
            messages.warning(
                self.request,
                _("The customer was created, but the invitation email could not be sent."),
            )
        else:
            messages.success(self.request, _("Customer created and invitation sent."))

        return redirect("backoffice:user_detail", pk=user.pk)


class CustomerInvitationResendView(StaffRequiredMixin, View):
    def post(self, request, pk):
        User = get_user_model()
        user = get_object_or_404(
            User.objects.select_related("customer_profile"),
            pk=pk,
            is_staff=False,
        )
        if user.has_usable_password():
            messages.info(request, _("This customer has already created a password."))
        else:
            try:
                send_customer_invitation(user)
            except Exception:
                messages.error(request, _("The invitation email could not be sent."))
            else:
                messages.success(request, _("Invitation sent."))
        return redirect("backoffice:user_detail", pk=user.pk)


class UserDetailMixin(LoginRequiredMixin, UserPassesTestMixin):
    def test_func(self):
        user_pk = self.kwargs.get("pk", self.request.user.pk)
        return self.request.user.is_staff or self.request.user.pk == user_pk

    def get_queryset(self):
        current = self.request.user
        queryset = get_user_model().objects.select_related("customer_profile")
        if current.is_staff:
            return queryset.filter(Q(is_staff=False) | Q(pk=current.pk))
        return queryset.filter(pk=current.pk)

    def get_object(self, queryset=None):
        if queryset is None:
            queryset = self.get_queryset()
        user_pk = self.kwargs.get("pk", self.request.user.pk)
        return get_object_or_404(queryset, pk=user_pk)


class UserDetailView(UserDetailMixin, DetailView):
    template_name = "backoffice/user_detail.html"
    context_object_name = "user_obj"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user = self.object
        directory = reverse("backoffice:users_list")
        destination = self.request.GET.get("next", "")
        label = operation_return_label(destination) if self.request.user.is_staff else None
        previous = destination if label else directory
        context["customer_return_url"] = previous
        context["customer_return_label"] = label or _("Customers and dogs")
        bookings_qs = (
            hotel_models.Booking.objects.filter(customer__user=user)
            .prefetch_related("stays__pet")
            .order_by("-created_at")
        )

        paginator = Paginator(bookings_qs, 10)
        page_number = self.request.GET.get("page")
        bookings_page = paginator.get_page(page_number)
        profile_query = {"next": previous}
        if bookings_page.number > 1:
            profile_query["page"] = bookings_page.number
        context["customer_profile_url"] = reverse(
            "backoffice:user_detail", args=(user.pk,), query=profile_query
        )

        user_pets = active_customer_dogs().select_related("species").filter(owner__user=user)
        activity_entitlements = (
            ServiceEntitlement.objects.filter(customer__user=user)
            .select_related(
                "pet",
                "offering__catalog_offer__catalog_item",
                "offering__catalog_offer__catalog_type",
                "offering__catalog_offer__level",
            )
            .annotate(
                credit_balance_value=Coalesce(
                    Sum("credit_entries__delta"),
                    Value(0),
                    output_field=IntegerField(),
                )
            )
        )

        context.update(
            {
                "customer_profile": getattr(user, "customer_profile", None),
                "bookings": bookings_page.object_list,
                "page_obj": bookings_page,
                "paginator": paginator,
                "is_paginated": bookings_page.has_other_pages(),
                "user_pets": user_pets,
                "activity_entitlements": activity_entitlements,
                "current_date": timezone.localdate(timezone=timezone.get_default_timezone()),
            }
        )
        return context


class CustomerDocumentsView(UserDetailMixin, DetailView):
    template_name = "backoffice/customer_documents.html"
    context_object_name = "user_obj"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        detail = reverse("backoffice:user_detail", args=(self.object.pk,))
        previous = self.request.GET.get("next", "")
        context["customer_detail_url"] = previous if is_profile_return(previous, detail) else detail
        profile = getattr(self.object, "customer_profile", None)
        context["documents"] = customer_documents(profile) if profile else []
        return context


class UserUpdateView(UserDetailMixin, UpdateView):
    template_name = "backoffice/user_form.html"
    form_class = UserChangeForm

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["return_url"] = self.get_success_url()
        return context

    def form_valid(self, form):
        try:
            return super().form_valid(form)
        except ValidationError as exc:
            form.add_error("email", exc)
            return self.form_invalid(form)

    def get_success_url(self):
        destination = self.request.GET.get("next") or self.request.POST.get("next") or ""
        profile = reverse("backoffice:user_detail", args=(self.object.pk,))
        if self.request.user.is_staff:
            return destination if is_profile_return(destination, profile) else profile
        return _safe_return_url(
            self.request,
            destination,
            fallback=profile,
        )


class CustomerPasswordSetView(StaffRequiredMixin, FormView):
    form_class = SetPasswordForm
    template_name = "backoffice/customer_password_form.html"

    def get_target_user(self):
        if not hasattr(self, "target_user"):
            self.target_user = get_object_or_404(
                get_user_model(),
                pk=self.kwargs["pk"],
                is_staff=False,
            )
        return self.target_user

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["user"] = self.get_target_user()
        return kwargs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["user_obj"] = self.get_target_user()
        return context

    def form_valid(self, form):
        target_user = form.save()
        logger.info(
            "Customer password set by staff",
            extra={
                "actor_user_id": self.request.user.pk,
                "target_user_id": target_user.pk,
            },
        )
        messages.success(self.request, _("The customer's password was updated."))
        return redirect("backoffice:user_detail", pk=target_user.pk)


class LegalDocumentListView(StaffRequiredMixin, ListView):
    queryset = LegalDocument.objects.filter(deleted_at__isnull=True).all()
    context_object_name = "legal_documents"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        publications = legal_publications()
        context.update(
            legal_publications=publications,
            current_document_ids={item.current.pk for item in publications if item.current},
            legal_effective_date=timezone.localdate(timezone=timezone.get_default_timezone()),
        )
        return context


class LegalDocumentCreateOrUpdateView(StaffRequiredMixin, TemplateView):
    template_name = "backoffice/legaldocument_form.html"
    success_url = reverse_lazy("backoffice:legal_documents")

    def get(self, request, pk=None):
        document = self._get_document(pk)
        doc_type = request.GET.get("type")
        initial = (
            {"doc_type": doc_type}
            if document is None and doc_type in LegalDocument.DocumentType.values
            else None
        )
        return render(
            request, self.template_name, self._build_context(document=document, initial=initial)
        )

    def post(self, request, pk=None):
        document = self._get_document(pk)
        context = self._build_context(data=request.POST, document=document)
        doc_form = context["doc_form"]
        section_formset = context["section_formset"]
        section_rows = context["section_rows"]

        document_is_valid = doc_form.is_valid()
        sections_are_valid = section_formset.is_valid()
        clauses_are_valid = self._validate_active_clause_formsets(
            section_rows,
            sections_are_valid=sections_are_valid,
        )

        if not all((document_is_valid, sections_are_valid, clauses_are_valid)):
            return render(request, self.template_name, context)

        with transaction.atomic():
            self._normalize_document_order(section_rows)
            doc_form.save()
            section_formset.save()
            for section_form, clause_formset in section_rows:
                if section_form.cleaned_data.get("DELETE"):
                    continue
                clause_formset.instance = section_form.instance
                clause_formset.save()

        message = _("Legal document created.") if pk is None else _("Legal document updated.")
        messages.success(self.request, message)

        return redirect(self.success_url)

    @staticmethod
    def _get_document(pk):
        if pk is None:
            return None
        return get_object_or_404(LegalDocument.objects_active, pk=pk)

    @staticmethod
    def _validate_active_clause_formsets(section_rows, *, sections_are_valid):
        if not sections_are_valid:
            for _, clause_formset in section_rows:
                clause_formset.is_valid()
            return False

        clause_formset_results = [
            clause_formset.is_valid()
            for section_form, clause_formset in section_rows
            if not section_form.cleaned_data.get("DELETE")
        ]
        return all(clause_formset_results)

    @staticmethod
    def _normalize_document_order(section_rows):
        active_section_order = 0
        for section_form, clause_formset in section_rows:
            if section_form.cleaned_data.get("DELETE"):
                continue

            section_form.cleaned_data["order"] = active_section_order
            section_form.instance.order = active_section_order
            active_section_order += 1

            active_clause_order = 0
            for clause_form in clause_formset.forms:
                if clause_form.cleaned_data.get("DELETE"):
                    continue
                clause_form.cleaned_data["order"] = active_clause_order
                clause_form.instance.order = active_clause_order
                active_clause_order += 1

    @staticmethod
    def _build_context(*, document, data=None, initial=None):
        doc_form = LegalDocumentForm(data, instance=document, initial=initial)
        section_formset_class = create_section_formset()
        clause_formset_class = create_lineitem_formset()
        section_formset = section_formset_class(
            data,
            instance=doc_form.instance,
            prefix="sections",
        )
        clause_formsets = [
            clause_formset_class(
                data,
                instance=section_form.instance,
                prefix=f"lineitems-{index}",
            )
            for index, section_form in enumerate(section_formset)
        ]
        empty_clause_form = clause_formset_class(
            instance=LegalDocumentSection(),
            prefix="lineitems-__section__",
        ).empty_form

        return {
            "object": document,
            "doc_form": doc_form,
            "section_formset": section_formset,
            "section_rows": list(zip(section_formset.forms, clause_formsets, strict=True)),
            "empty_clause_form": empty_clause_form,
        }


class LegalDocumentDeleteView(StaffRequiredMixin, DeleteView):
    queryset = LegalDocument.objects.all()
    success_url = reverse_lazy("backoffice:legal_documents")

    def form_valid(self, form):
        success_url = self.get_success_url()

        self.object.deleted_at = timezone.now()
        self.object.save()

        messages.success(self.request, _("Legal Document deleted."))

        return HttpResponseRedirect(success_url)


class ContactRequestListView(StaffRequiredMixin, ListView):
    model = ContactRequest
    context_object_name = "contacts_requests"
    template_name = "backoffice/contactrequest_list.html"
    paginate_by = 10

    def get_queryset(self):
        requests = (
            super()
            .get_queryset()
            .select_related("subject")
            .annotate(
                has_been_read=Case(When(read_at__isnull=True, then=Value(0)), default=Value(1))
            )
        )
        self.filter_form = ContactRequestFilterForm(self.request.GET or None)
        if self.filter_form.is_valid():
            filters = self.filter_form.cleaned_data
            if query := filters["q"]:
                requests = requests.filter(
                    Q(name__icontains=query)
                    | Q(email__icontains=query)
                    | Q(phone__icontains=query)
                    | Q(message__icontains=query)
                )
            if filters["status"]:
                requests = requests.filter(read_at__isnull=filters["status"] == "unread")
            if filters["subject"]:
                requests = requests.filter(subject=filters["subject"])
        return requests.order_by("has_been_read", "-created_at", "-pk")

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["filter_form"] = self.filter_form
        context["filtered"] = any(self.request.GET.get(name) for name in ("q", "status", "subject"))
        parameters = self.request.GET.copy()
        parameters.pop("page", None)
        context["return_url"] = reverse("backoffice:contacts_requests", query=parameters)
        return context


class ContactRequestMarkReadView(StaffRequiredMixin, View):
    def post(self, request):
        # A row action applies to that request even when other rows are selected.
        selected = request.POST.get("request_id")
        ids = [selected] if selected else request.POST.getlist("selected_requests")
        ids = [value for value in ids if value.isascii() and value.isdecimal() and len(value) < 19]

        if ids:
            updated = ContactRequest.objects.filter(id__in=ids, read_at__isnull=True)
            updated_count = updated.update(read_at=timezone.now())
            if updated_count:
                messages.success(request, _("Marked as read."))
            else:
                messages.info(request, _("No unread requests selected."))
        else:
            messages.warning(request, _("No requests selected."))

        directory = reverse("backoffice:contacts_requests")
        destination = _safe_return_url(request, request.POST.get("next"), fallback=directory)
        return redirect(destination if urlsplit(destination).path == directory else directory)


class UserToggleActiveView(StaffRequiredMixin, View):
    def post(self, request, pk):
        target = get_object_or_404(get_user_model(), pk=pk, is_staff=False)

        target.is_active = not target.is_active
        target.save(update_fields=["is_active"])

        msg = _("User deactivated") if not target.is_active else _("User activated")
        messages.success(request, msg)

        next_url = _safe_return_url(
            request,
            request.POST.get("next"),
            request.META.get("HTTP_REFERER"),
            fallback=reverse("backoffice:user_detail", kwargs={"pk": pk}),
        )

        return redirect(next_url)


class AssistedBookingStartView(StaffRequiredMixin, View):
    destinations = {
        "hotel": "hotel:booking_stay",
        "activities": "activities:offering_list",
    }

    def post(self, request, pk):
        if not request.user.is_authenticated or not request.user.is_staff:
            messages.error(request, _("Unauthorized"))
            return redirect("backoffice:dashboard")

        User = get_user_model()
        target = (
            User.objects.select_related("customer_profile")
            .filter(pk=pk, is_active=True, is_staff=False)
            .first()
        )
        customer_profile = getattr(target, "customer_profile", None) if target else None
        if customer_profile is None:
            messages.error(request, _("This user is not an active customer."))
            return redirect("backoffice:users_list")

        request.session["assisted_customer_id"] = customer_profile.pk
        request.session.pop("booking_data", None)

        messages.info(request, _("You are now assisting the selected customer."))
        destination = self.destinations.get(request.POST.get("destination"), "hotel:booking_stay")
        return redirect(destination)


class AssistedBookingStopView(StaffRequiredMixin, View):
    def post(self, request):
        request.session.pop("assisted_customer_id", None)
        request.session.pop("booking_data", None)
        messages.info(request, _("Assisted booking mode ended."))
        return redirect("backoffice:users_list")


def _safe_return_url(request, *candidates, fallback):
    allowed_hosts = {request.get_host()}
    for candidate in candidates:
        if candidate and url_has_allowed_host_and_scheme(
            candidate,
            allowed_hosts=allowed_hosts,
            require_https=request.is_secure(),
        ):
            return candidate
    return fallback


def _operations_return_url(request, default_route):
    return _operations_next_url(request) or reverse(default_route)


def _operations_next_url(request):
    return _safe_return_url(request, request.POST.get("next"), request.GET.get("next"), fallback="")
