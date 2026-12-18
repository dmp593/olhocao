import logging
from collections import defaultdict
from uuid import UUID, uuid4

from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core import signing
from django.db.models import Q
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.functional import cached_property
from django.utils.translation import gettext_lazy as _
from django.views import View
from django.views.generic import DetailView, FormView, ListView, TemplateView

from accounts.models import CustomerProfile
from activities.booking_schedule import (
    activity_group_key,
    booking_horizon,
    end_of_day,
    group_calendar,
    schedule_pk,
    schedule_url,
    start_of_day,
)
from activities.customer_payments import (
    can_check_customer_payment,
    customer_payment,
    with_customer_payment_history,
)
from activities.forms import (
    CancelFlexibleServiceForm,
    FlexibleServiceRequestForm,
    PurchaseServiceForm,
    ReserveSessionForm,
)
from activities.models import (
    ActivityCheckoutIntent,
    ActivityReservation,
    EntitlementRefund,
    EntitlementStatus,
    OfferingMode,
    ReservationStatus,
    ServiceEntitlement,
    ServiceFulfilment,
    ServiceFulfilmentStatus,
    ServiceOffering,
    SubscriptionCycle,
)
from activities.services.add_ons import (
    ActivityAddOnError,
    available_activity_add_ons,
    validate_activity_add_on_purchase,
)
from activities.services.billing import (
    cancel_subscription,
    create_entitlement,
    reconcile_activity_payment_if_due,
    send_entitlement_payment_link_email,
)
from activities.services.booking_availability import (
    active_trainer_prefetch,
    booking_options,
    partition_customer_plans,
    session_availability,
    sessions_with_booking_details,
    upcoming_booking_options,
    with_credit_balance,
)
from activities.services.checkout import (
    activity_checkout_quote,
    activity_checkout_url,
    activity_payment_requires_review,
    checkout_scope_revision,
    has_reviewable_pending_checkout,
    has_submitted_checkout,
)
from activities.services.discounts import preview_activity_promotion
from activities.services.fulfilments import (
    ServiceFulfilmentError,
    cancel_fulfilment,
    request_entitlement_fulfilment,
)
from activities.services.invoicing import (
    activity_cycle_credit_reference,
    activity_refund_reference,
    activity_sale_identity,
)
from activities.services.reservations import (
    ActivityReservationError,
    can_return_cancelled_reservation_credit,
    cancel_reservation,
    reservation_access_warning,
    reservation_cancellation_deadline,
    reserve_session,
)
from catalog.models import CatalogOffer, CatalogWorkflow
from catalog.online_prices import activity_base_price_error, online_activity_prices
from discounts.services import PromotionUnavailable
from hotel.models import ServiceSchedulePreference
from hotel.services.billing_identity import (
    billing_correction_needed,
    billing_details_for_review,
    snapshot_billing_customer,
)
from hotel.services.invoicing import credit_identity
from hotel.services.payments import PaymentGatewayError
from olhocao.integrations.toconline import toconline_gateway
from olhocao.views import fiscal_document_pdf_response, fiscal_document_pdf_unavailable

logger = logging.getLogger(__name__)


def get_activity_customer(request):
    if request.user.is_staff:
        customer_id = request.session.get("assisted_customer_id")
        if not customer_id:
            return None
        return CustomerProfile.objects.filter(
            pk=customer_id,
            user__is_active=True,
            user__is_staff=False,
        ).first()
    return getattr(request.user, "customer_profile", None)


def available_standalone_offerings(*, require_online_price=True):
    offers = CatalogOffer.objects.available().filter(is_public=True, is_standalone=True)
    if require_online_price:
        offers = offers.filter(online_activity_prices())
    return ServiceOffering.objects.select_related(
        "catalog_offer__catalog_item",
        "catalog_offer__catalog_type",
        "catalog_offer__level",
    ).filter(
        catalog_offer__in=offers,
        is_published=True,
    )


class OfferingListView(ListView):
    template_name = "activities/offering_list.html"
    context_object_name = "offerings"

    def get_queryset(self):
        queryset = available_standalone_offerings()
        self.type_slug = self.request.GET.get("type", "").strip()
        if self.type_slug:
            queryset = queryset.filter(catalog_offer__catalog_type__slug=self.type_slug)
        return queryset.order_by(
            "catalog_offer__catalog_type__order",
            "catalog_offer__catalog_type__name",
            "catalog_offer__catalog_type_id",
            "catalog_offer__level__order",
            "catalog_offer__order",
            "mode",
            "catalog_offer__catalog_item__name",
            "catalog_offer_id",
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        groups = {}
        for offering in context["offerings"]:
            key = offering.catalog_type.pk
            if key not in groups:
                groups[key] = {
                    "type": offering.catalog_type,
                    "offerings": [],
                }
            groups[key]["offerings"].append(offering)
        ordered_groups = sorted(
            groups.values(),
            key=lambda group: (
                group["type"].workflow == CatalogWorkflow.FLEXIBLE,
                group["type"].order,
            ),
        )
        context["offering_groups"] = ordered_groups
        context["pricing_family_slug"] = (
            ordered_groups[0]["type"].slug if self.type_slug and ordered_groups else ""
        )
        plans = self.bookable_plans(groups)
        if len(plans) == 1:
            context["bookable_plan"] = plans[0]
        elif plans:
            context["multiple_bookable_plans"] = True
        return context

    def bookable_plans(self, groups):
        user = self.request.user
        if not user.is_authenticated or user.is_staff or not groups:
            return []
        customer = get_activity_customer(self.request)
        if customer is None:
            return []
        scheduled_types = [key for key, group in groups.items() if group["type"].is_scheduled]
        if not scheduled_types:
            return []
        entitlements = with_credit_balance(
            customer.service_entitlements.filter(
                catalog_type_reference__in=scheduled_types,
                pet__owner=customer,
                pet__deleted_at__isnull=True,
            ).select_related("pet", "offering__catalog_offer__catalog_type")
        )
        active, _other = partition_customer_plans(entitlements, customer)
        scheduled_plans = [plan for plan in active if getattr(plan, "booking_url", None)]
        available = {
            plan.pk
            for options in upcoming_booking_options(scheduled_plans, now=timezone.now()).values()
            for plan in options
        }
        return [plan for plan in scheduled_plans if plan.pk in available]


class CustomerRequiredMixin(LoginRequiredMixin):
    customer = None

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        self.customer = get_activity_customer(request)
        if self.customer is None:
            if request.user.is_staff:
                messages.info(request, _("Select a customer before managing an activity."))
                return redirect("backoffice:users_list")
            messages.error(request, _("Your customer profile is incomplete."))
            return redirect("frontoffice:home")
        return super().dispatch(request, *args, **kwargs)


class EntitlementCheckoutMixin:
    """Shared controller flow for standalone and reservation add-on checkout."""

    def complete_checkout(
        self,
        form,
        *,
        pet,
        schedule_preference="unscheduled",
        preferred_date=None,
        preferred_time=None,
        customer_notes="",
        source_activity_reservation=None,
    ):
        scope = {
            "customer": self.customer.pk,
            "actor": self.request.user.pk,
            "offering": self.offering.pk,
            "pet": pet.pk,
            "reservation": getattr(source_activity_reservation, "pk", None),
            "schedule": schedule_preference,
            "date": preferred_date.isoformat() if preferred_date else None,
            "time": preferred_time.isoformat() if preferred_time else None,
            "notes": customer_notes,
            "requested_code": form.cleaned_data["promotion_code"].strip().upper(),
        }
        confirmation = form.cleaned_data["checkout_review"]
        reviewed = None
        if self.request.POST.get("action") in ("purchase", None) and confirmation:
            try:
                reviewed = signing.loads(confirmation, salt="activity-checkout", max_age=604800)
                if reviewed["scope_revision"] != checkout_scope_revision(scope):
                    reviewed = None
                else:
                    UUID(reviewed["intent"])
            except (signing.BadSignature, KeyError, TypeError, ValueError):
                reviewed = None
        if not reviewed or not form.cleaned_data["terms_accepted"]:
            if reviewed:
                form.add_error(None, _("Accept the terms to continue to payment."))
            return self._render_checkout_review(
                form,
                pet=pet,
                reservation=source_activity_reservation,
                scope=scope,
                intent=reviewed["intent"] if reviewed else None,
            )
        try:
            entitlement = create_entitlement(
                customer=self.customer,
                pet=pet,
                offering=self.offering,
                actor=self.request.user,
                notify_customer=not self.request.user.is_staff,
                promotion_code=reviewed["code"],
                schedule_preference=schedule_preference,
                preferred_date=preferred_date,
                preferred_time=preferred_time,
                customer_notes=customer_notes,
                source_activity_reservation=source_activity_reservation,
                checkout_intent_token=UUID(reviewed["intent"]),
                reviewed_revision=reviewed["revision"],
            )
        except PaymentGatewayError as exc:
            form.add_error(None, str(exc))
            return self._render_checkout_review(
                form,
                pet=pet,
                reservation=source_activity_reservation,
                scope=scope,
                intent=reviewed["intent"],
            )
        if entitlement.status != EntitlementStatus.PENDING:
            if entitlement.paid_at:
                messages.success(self.request, _("This purchase has already been processed."))
            else:
                messages.info(self.request, _("This payment is no longer available."))
            if self.request.user.is_staff:
                self.request.session.pop("assisted_customer_id", None)
                return redirect("backoffice:user_detail", pk=self.customer.user_id)
            return redirect("activities:portal")
        checkout_url = activity_checkout_url(entitlement)
        if self.request.user.is_staff:
            if not checkout_url:
                if (
                    entitlement.offering_mode_snapshot == OfferingMode.SUBSCRIPTION
                    and activity_payment_requires_review(entitlement)
                ):
                    messages.info(self.request, _("Payment under review"))
                self.request.session.pop("assisted_customer_id", None)
                return redirect("backoffice:user_detail", pk=self.customer.user_id)
            try:
                send_entitlement_payment_link_email(entitlement)
            except PaymentGatewayError as exc:
                form.add_error(None, str(exc))
                return self.form_invalid(form)
            customer_user_id = self.customer.user_id
            self.request.session.pop("assisted_customer_id", None)
            messages.success(
                self.request,
                _("The payment link was sent to the customer by email."),
            )
            return redirect("backoffice:user_detail", pk=customer_user_id)
        if not checkout_url:
            return redirect("activities:payment_return", pk=entitlement.pk)
        return redirect(checkout_url)

    def _render_checkout_review(self, form, *, pet, reservation, scope, intent=None):
        pending = ServiceEntitlement.objects.filter(
            customer=self.customer,
            pet=pet,
            offering=self.offering,
            source_activity_reservation=reservation,
            status=EntitlementStatus.PENDING,
        ).first()
        if not has_reviewable_pending_checkout(pending):
            pending = None
        if (
            pending
            and pending.offering_mode_snapshot == OfferingMode.SUBSCRIPTION
            and activity_payment_requires_review(pending)
        ):
            if self.request.user.is_staff:
                messages.info(self.request, _("Payment under review"))
                self.request.session.pop("assisted_customer_id", None)
                return redirect("backoffice:user_detail", pk=self.customer.user_id)
            return redirect("activities:payment_return", pk=pending.pk)
        frozen_checkout = has_submitted_checkout(pending)
        if not frozen_checkout and (
            price_error := activity_base_price_error(self.offering.catalog_item)
        ):
            if price_error not in form.non_field_errors():
                form.add_error(None, price_error)
            return self.form_invalid(form)
        promotion = None
        if scope["requested_code"] and not pending:
            try:
                promotion = preview_activity_promotion(
                    offering=self.offering,
                    pet=pet,
                    customer=self.customer,
                    code=scope["requested_code"],
                    source_activity_reservation=reservation,
                )
            except PromotionUnavailable as exc:
                form.add_error("promotion_code", str(exc))
                return self.form_invalid(form)
        quote = activity_checkout_quote(self.offering, promotion=promotion, entitlement=pending)
        billing_snapshot = (
            pending.billing_customer_snapshot
            if frozen_checkout
            else snapshot_billing_customer(self.customer.pk)
        )
        confirmation = signing.dumps(
            {
                "scope_revision": checkout_scope_revision(scope),
                "audience": checkout_scope_revision(
                    {
                        "actor": self.request.user.pk,
                        "customer": self.customer.pk,
                    }
                ),
                "intent": intent or str(uuid4()),
                "revision": quote.revision(
                    source_activity_reservation=reservation,
                    billing=billing_snapshot,
                ),
                "code": quote.promotion_code,
            },
            salt="activity-checkout",
        )
        return self.render_to_response(
            self.get_context_data(
                form=form,
                checkout_quote=quote,
                checkout_pet=pet,
                checkout_workflow=(
                    self.offering.catalog_type.workflow
                    if not pending
                    or pending.catalog_type_reference == self.offering.catalog_type.pk
                    else None
                ),
                checkout_review=confirmation,
                pending_checkout=pending,
                billing_details=billing_details_for_review(billing_snapshot),
                billing_correction=(
                    billing_correction_needed(self.customer, self.request.user)
                    if not frozen_checkout
                    else None
                ),
            )
        )


class PurchaseServiceView(EntitlementCheckoutMixin, CustomerRequiredMixin, FormView):
    template_name = "activities/purchase.html"
    form_class = PurchaseServiceForm

    def dispatch(self, request, *args, **kwargs):
        self.offering = get_object_or_404(
            available_standalone_offerings(require_online_price=False), pk=kwargs["pk"]
        )
        return super().dispatch(request, *args, **kwargs)

    def get(self, request, *args, **kwargs):
        if activity_base_price_error(self.offering.catalog_item):
            raise Http404
        return super().get(request, *args, **kwargs)

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs.update(customer=self.customer, offering=self.offering)
        return kwargs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["offering"] = self.offering
        context["no_pets"] = not context["form"].fields["pet"].queryset.exists()
        return context

    def form_valid(self, form):
        return self.complete_checkout(
            form,
            pet=form.cleaned_data["pet"],
            schedule_preference=form.cleaned_data.get(
                "schedule_preference", ServiceSchedulePreference.UNSCHEDULED
            ),
            preferred_date=form.cleaned_data.get("preferred_date"),
            preferred_time=form.cleaned_data.get("preferred_time"),
            customer_notes=form.cleaned_data.get("customer_notes", ""),
        )


class ActivityAddOnListView(CustomerRequiredMixin, DetailView):
    template_name = "activities/add_on_list.html"
    context_object_name = "reservation"

    def get_queryset(self):
        return ActivityReservation.objects.filter(
            entitlement__customer=self.customer,
            status=ReservationStatus.BOOKED,
        ).select_related(
            "session__catalog_type",
            "entitlement__offering__catalog_offer__level",
            "pet",
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        already_attached = self.object.add_on_entitlements.filter(
            status__in=(
                EntitlementStatus.PENDING,
                EntitlementStatus.ACTIVE,
                EntitlementStatus.PAST_DUE,
                EntitlementStatus.CANCEL_AT_PERIOD_END,
                EntitlementStatus.SUSPENDED,
            )
        ).values_list("offering_id", flat=True)
        context["offerings"] = available_activity_add_ons(self.object).exclude(
            pk__in=already_attached
        )
        return context


class ActivityAddOnPurchaseView(
    EntitlementCheckoutMixin,
    CustomerRequiredMixin,
    FormView,
):
    template_name = "activities/purchase.html"
    form_class = PurchaseServiceForm

    def _load_purchase_context(self, reservation_pk, offering_pk):
        self.reservation = get_object_or_404(
            ActivityReservation.objects.select_related(
                "session__catalog_type",
                "entitlement__customer",
                "entitlement__offering__catalog_offer__level",
                "pet",
            ),
            pk=reservation_pk,
            entitlement__customer=self.customer,
            status=ReservationStatus.BOOKED,
        )
        self.offering = get_object_or_404(
            available_activity_add_ons(self.reservation, require_online_price=False),
            pk=offering_pk,
        )
        pending_id = (
            self.reservation.add_on_entitlements.filter(
                offering=self.offering,
                status=EntitlementStatus.PENDING,
            )
            .values_list("pk", flat=True)
            .first()
        )
        try:
            validate_activity_add_on_purchase(
                reservation=self.reservation,
                offering=self.offering,
                customer=self.customer,
                exclude_entitlement_id=pending_id,
            )
        except ActivityAddOnError as exc:
            raise Http404 from exc

    def get(self, request, *args, **kwargs):
        self._load_purchase_context(kwargs["reservation_pk"], kwargs["offering_pk"])
        return super().get(request, *args, **kwargs)

    def post(self, request, *args, **kwargs):
        confirmation = request.POST.get("checkout_review", "")
        try:
            data = signing.loads(confirmation, salt="activity-checkout", max_age=604800)
            if (
                data["audience"]
                == checkout_scope_revision(
                    {
                        "actor": request.user.pk,
                        "customer": self.customer.pk,
                    }
                )
                and ActivityCheckoutIntent.objects.filter(
                    token=UUID(data["intent"]),
                    entitlement__customer=self.customer,
                    entitlement__offering_id=kwargs["offering_pk"],
                    entitlement__source_activity_reservation_id=kwargs["reservation_pk"],
                )
                .exclude(entitlement__status=EntitlementStatus.PENDING)
                .exists()
            ):
                if request.user.is_staff:
                    return redirect("backoffice:user_detail", pk=self.customer.user_id)
                return redirect("activities:portal")
        except (signing.BadSignature, KeyError, TypeError, ValueError):
            pass
        self._load_purchase_context(kwargs["reservation_pk"], kwargs["offering_pk"])
        return super().post(request, *args, **kwargs)

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs.update(
            customer=self.customer,
            offering=self.offering,
            fixed_pet=self.reservation.pet,
            collect_schedule_preference=False,
        )
        return kwargs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["offering"] = self.offering
        context["activity_reservation"] = self.reservation
        return context

    def form_valid(self, form):
        session_date = timezone.localtime(self.reservation.session.starts_at).date()
        return self.complete_checkout(
            form,
            pet=self.reservation.pet,
            schedule_preference=ServiceSchedulePreference.DATE,
            preferred_date=session_date,
            customer_notes=form.cleaned_data.get("customer_notes", ""),
            source_activity_reservation=self.reservation,
        )


class ActivityPortalView(CustomerRequiredMixin, TemplateView):
    template_name = "activities/portal.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        now = timezone.now()
        context["entitlements"] = with_customer_payment_history(
            with_credit_balance(
                ServiceEntitlement.objects.filter(customer=self.customer).select_related(
                    "customer",
                    "pet",
                    "offering__catalog_offer__catalog_item",
                    "offering__catalog_offer__catalog_type",
                    "offering__catalog_offer__level",
                    "source_activity_reservation__session",
                )
            )
        )
        for entitlement in context["entitlements"]:
            entitlement.customer_payment = customer_payment(entitlement, self.request.user, now=now)
        active_entitlements, other_entitlements = partition_customer_plans(
            context["entitlements"], self.customer
        )
        context["active_entitlements"] = active_entitlements
        context["other_entitlements"] = other_entitlements
        context["entitlements"] = active_entitlements + other_entitlements
        context["has_schedule_plans"] = any(
            getattr(entitlement, "booking_url", None) for entitlement in active_entitlements
        )
        context["reservations"] = (
            ActivityReservation.objects.filter(
                Q(status=ReservationStatus.BOOKED)
                | Q(
                    status=ReservationStatus.CANCELLED,
                    entitlement__status=EntitlementStatus.CANCELLED,
                ),
                entitlement__customer=self.customer,
                session__starts_at__gte=now,
            )
            .select_related("session__catalog_type", "pet", "entitlement")
            .prefetch_related(active_trainer_prefetch("session__trainers"))
            .order_by("status", "session__starts_at", "pk")[:10]
        )
        for reservation in context["reservations"]:
            reservation.access_warning = reservation_access_warning(
                reservation.entitlement, reservation.session.starts_at
            )
        context["fulfilments"] = (
            ServiceFulfilment.objects.filter(
                Q(entitlement__customer=self.customer)
                | Q(booking_service__stay__booking__customer=self.customer)
            )
            .exclude(status=ServiceFulfilmentStatus.AWAITING_PAYMENT)
            .select_related(
                "pet",
                "entitlement__offering__catalog_offer",
                "booking_service__catalog_offer",
                "booking_service__stay__booking",
            )
            .distinct()[:20]
        )
        return context


class FlexibleServiceRequestView(CustomerRequiredMixin, FormView):
    template_name = "activities/fulfilment_request.html"
    form_class = FlexibleServiceRequestForm
    request_token_salt = "activities.flexible-service-request"

    def dispatch(self, request, *args, **kwargs):
        self.entitlement = get_object_or_404(
            ServiceEntitlement.objects.select_related(
                "offering__catalog_offer__catalog_type",
                "pet",
            ),
            pk=kwargs["pk"],
            customer=get_activity_customer(request),
        )
        workflow = self.entitlement.offering.catalog_offer.catalog_type.workflow
        if workflow != CatalogWorkflow.FLEXIBLE:
            raise Http404
        return super().dispatch(request, *args, **kwargs)

    def get_initial(self):
        initial = super().get_initial()
        initial["request_token"] = signing.dumps(
            [self.entitlement.pk, self.entitlement.customer_id, self.request.user.pk, str(uuid4())],
            salt=self.request_token_salt,
        )
        return initial

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["entitlement"] = self.entitlement
        return context

    def form_valid(self, form):
        try:
            entitlement_id, customer_id, actor_id, token = signing.loads(
                form.cleaned_data["request_token"], salt=self.request_token_salt
            )
            if (entitlement_id, customer_id, actor_id) != (
                self.entitlement.pk,
                self.entitlement.customer_id,
                self.request.user.pk,
            ):
                raise ValueError
            token = UUID(str(token))
        except (signing.BadSignature, TypeError, ValueError):
            form.add_error("request_token", _("Open a new service request form and try again."))
            return self.form_invalid(form)
        try:
            request_entitlement_fulfilment(
                self.entitlement,
                schedule_preference=form.cleaned_data["schedule_preference"],
                preferred_date=form.cleaned_data.get("preferred_date"),
                preferred_time=form.cleaned_data.get("preferred_time"),
                customer_notes=form.cleaned_data.get("customer_notes", ""),
                actor=self.request.user,
                request_token=token,
            )
        except ServiceFulfilmentError as exc:
            form.add_error("request_token" if exc.code == "request_token" else None, exc)
            return self.form_invalid(form)
        messages.success(self.request, _("The service request was sent to the team."))
        return redirect("activities:portal")


class CancelFlexibleServiceView(CustomerRequiredMixin, FormView):
    template_name = "activities/fulfilment_cancel.html"
    form_class = CancelFlexibleServiceForm

    def dispatch(self, request, *args, **kwargs):
        self.fulfilment = get_object_or_404(
            ServiceFulfilment.objects.filter(
                Q(entitlement__customer=get_activity_customer(request))
                | Q(booking_service__stay__booking__customer=get_activity_customer(request))
            ).distinct(),
            pk=kwargs["pk"],
        )
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["fulfilment"] = self.fulfilment
        return context

    def form_valid(self, form):
        try:
            _, credit_returned = cancel_fulfilment(
                self.fulfilment,
                actor=self.request.user,
                reason=form.cleaned_data["reason"],
            )
        except ServiceFulfilmentError as exc:
            form.add_error(None, exc.messages[0])
            return self.form_invalid(form)
        if credit_returned:
            messages.success(self.request, _("Service cancelled and the pack use was returned."))
        else:
            messages.success(self.request, _("Service cancelled."))
        return redirect("activities:portal")


class ActivityDocumentListView(CustomerRequiredMixin, TemplateView):
    template_name = "activities/documents.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        from activities.customer_documents import customer_documents

        context["documents"] = customer_documents(self.customer)
        return context


class ActivityDocumentDownloadView(LoginRequiredMixin, View):
    document_field = "toconline_sale_document_id"

    def document_identity(self, cycle):
        return activity_sale_identity(cycle.entitlement, cycle=cycle)

    def filename(self, cycle):
        return f"olhocao-subscription-{cycle.pk}.pdf"

    def get(self, request, pk):
        cycle = get_object_or_404(
            SubscriptionCycle.objects.select_related("entitlement__customer"),
            pk=pk,
        )
        if not request.user.is_staff and cycle.entitlement.customer.user_id != request.user.pk:
            raise Http404
        document_id = getattr(cycle, self.document_field)
        if not document_id:
            raise Http404
        return _download_activity_document(
            request,
            document_id=document_id,
            identity=lambda: self.document_identity(cycle),
            filename=self.filename(cycle),
            customer_user_id=cycle.entitlement.customer.user_id,
        )


class ActivityCreditNoteDownloadView(ActivityDocumentDownloadView):
    document_field = "toconline_amend_document_id"

    def document_identity(self, cycle):
        identity, _ = credit_identity(
            toconline_gateway,
            cycle.toconline_sale_document_id,
            activity_sale_identity(cycle.entitlement, cycle=cycle),
            activity_cycle_credit_reference(cycle),
            cycle.refund_amount_eur,
        )
        return identity

    def filename(self, cycle):
        return f"olhocao-subscription-credit-{cycle.pk}.pdf"


class PurchaseDocumentDownloadView(LoginRequiredMixin, View):
    def get(self, request, pk):
        entitlement = get_object_or_404(
            ServiceEntitlement.objects.select_related("customer"),
            pk=pk,
            offering_mode_snapshot__in=("one_off", "pack"),
        )
        if not request.user.is_staff and entitlement.customer.user_id != request.user.pk:
            raise Http404
        if not entitlement.toconline_sale_document_id:
            raise Http404
        return _download_activity_document(
            request,
            document_id=entitlement.toconline_sale_document_id,
            identity=lambda: activity_sale_identity(entitlement),
            filename=f"olhocao-service-{entitlement.pk}.pdf",
            customer_user_id=entitlement.customer.user_id,
        )


class PurchaseRefundDocumentDownloadView(LoginRequiredMixin, View):
    def get(self, request, pk):
        refund = get_object_or_404(
            EntitlementRefund.objects.select_related("entitlement__customer"),
            pk=pk,
            status="refunded",
        )
        entitlement = refund.entitlement
        if not request.user.is_staff and entitlement.customer.user_id != request.user.pk:
            raise Http404
        if not refund.toconline_amend_document_id:
            raise Http404

        def document_identity():
            identity, _ = credit_identity(
                toconline_gateway,
                entitlement.toconline_sale_document_id,
                activity_sale_identity(entitlement),
                activity_refund_reference(refund),
                refund.amount_eur,
            )
            return identity

        return _download_activity_document(
            request,
            document_id=refund.toconline_amend_document_id,
            identity=document_identity,
            filename=f"olhocao-service-refund-{refund.pk}.pdf",
            customer_user_id=entitlement.customer.user_id,
        )


def _download_activity_document(
    request,
    *,
    document_id,
    identity,
    filename,
    customer_user_id,
):
    try:
        return fiscal_document_pdf_response(
            request,
            toconline_gateway,
            document_id,
            identity(),
            filename=filename,
        )
    except Exception as exc:
        if request.user.is_staff:
            return fiscal_document_pdf_unavailable(
                request, exc, "backoffice:user_detail", pk=customer_user_id
            )
        return fiscal_document_pdf_unavailable(request, exc, "activities:documents")


class BookingScheduleMixin(CustomerRequiredMixin):
    conflicting_entitlement_id = None

    @cached_property
    def owned_entitlements(self):
        return ServiceEntitlement.objects.filter(
            customer=self.customer, pet__owner=self.customer, pet__deleted_at__isnull=True
        )

    @property
    def has_entitlement_scope(self):
        return self.conflicting_entitlement_id is not None or "entitlement" in self.request.GET

    @property
    def scoped_entitlement_id(self):
        return self.conflicting_entitlement_id or schedule_pk(self.request.GET.get("entitlement"))

    @property
    def scoped_entitlements(self):
        if self.has_entitlement_scope:
            return self.owned_entitlements.filter(pk=self.scoped_entitlement_id)
        return self.owned_entitlements

    def entitlements_with_credit(self, queryset):
        return with_credit_balance(queryset.select_related("pet"))

    @cached_property
    def scoped_entitlement(self):
        if self.has_entitlement_scope:
            return self.entitlements_with_credit(self.scoped_entitlements).first()
        return None


class SessionListView(BookingScheduleMixin, TemplateView):
    template_name = "activities/session_list.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(
            selected_entitlement=self.scoped_entitlement,
            groups=[],
            bookable_plans=False,
            back_url=reverse("activities:portal"),
        )
        if self.has_entitlement_scope:
            if self.scoped_entitlement is None or not self.scoped_entitlement.has_access:
                context["schedule_message"] = _("This service or pack is unavailable.")
                return context
            entitlements = [self.scoped_entitlement]
        else:
            entitlements = [
                entitlement
                for entitlement in self.entitlements_with_credit(
                    self.owned_entitlements.filter(
                        offering__catalog_offer__catalog_type__workflow__in=(
                            CatalogWorkflow.FULL_DAY_SLOT,
                            CatalogWorkflow.TIMED_SLOT,
                        )
                    )
                )
                if entitlement.has_access
            ]
            if not entitlements:
                context["schedule_message"] = _("You do not have a plan that can book sessions.")
                return context

        entitlement_id = self.scoped_entitlement.pk if self.scoped_entitlement else None
        now = timezone.now()
        today = timezone.localdate(now)
        selected_key = self.request.GET.get("group")
        sessions = sessions_with_booking_details().filter(
            catalog_type_id__in={plan.catalog_type_reference for plan in entitlements},
        )
        horizon = booking_horizon(entitlements)
        if horizon:
            sessions = sessions.filter(starts_at__lt=end_of_day(horizon))
        if selected_key:
            sessions = sessions.filter(starts_at__gte=start_of_day(today.replace(day=1)))
        else:
            sessions = sessions.filter(starts_at__gt=now, is_cancelled=False)

        group_slots = defaultdict(dict)
        group_bookable = defaultdict(list)
        for session, availability in session_availability(sessions, entitlements, now=now).items():
            key = activity_group_key(session)
            group_slots[key][session] = availability
            if availability.options:
                group_bookable[key].append(session)
        groups = {
            key: {
                "key": key,
                "title": sessions[0].title,
                "catalog_type": sessions[0].catalog_type,
                "next_session": sessions[0],
                "day_count": len({timezone.localdate(session.starts_at) for session in sessions}),
                "url": schedule_url(entitlement=entitlement_id, group=key),
            }
            for key, sessions in group_bookable.items()
        }
        groups_url = schedule_url(entitlement=entitlement_id)
        context.update(groups=list(groups.values()), schedule_url=groups_url, bookable_plans=True)
        if not selected_key:
            if not groups:
                context["schedule_message"] = _("There are no bookable sessions for your plans.")
            return context

        context["back_url"] = groups_url
        if selected_key not in group_slots:
            context["schedule_message"] = _("There are no bookable times for this activity.")
            return context

        selected_slots = group_slots[selected_key]
        if selected_key in groups:
            selected_group = groups[selected_key]
        else:
            known_session = next(iter(selected_slots))
            selected_group = {
                "key": selected_key,
                "title": known_session.title,
                "catalog_type": known_session.catalog_type,
                "next_session": None,
                "day_count": 0,
                "url": schedule_url(entitlement=entitlement_id, group=selected_key),
            }
        context.update(
            selected_group=selected_group,
            **group_calendar(
                selected_slots,
                self.request.GET,
                entitlement_id=entitlement_id,
                key=selected_key,
                today=today,
            ),
        )
        return context


class ReserveSessionView(BookingScheduleMixin, FormView):
    template_name = "activities/reserve.html"
    form_class = ReserveSessionForm

    @cached_property
    def session(self):
        return sessions_with_booking_details().filter(pk=self.kwargs["pk"]).first()

    @cached_property
    def matching_entitlements(self):
        if self.session is None:
            return ServiceEntitlement.objects.none()
        return self.scoped_entitlements.filter(catalog_type_reference=self.session.catalog_type_id)

    @cached_property
    def available_entitlements(self):
        if self.session is None:
            return []
        entitlements = (
            [self.scoped_entitlement]
            if self.scoped_entitlement
            else self.entitlements_with_credit(self.matching_entitlements)
        )
        options = booking_options([self.session], entitlements, now=timezone.now())
        return options.get(self.session, [])

    @property
    def selected_entitlement(self):
        if self.scoped_entitlement is not None:
            return self.scoped_entitlement
        if len(self.available_entitlements) == 1:
            return self.available_entitlements[0]
        return None

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs.update(
            booking_options=self.available_entitlements,
            submission_queryset=self.matching_entitlements,
            selected_entitlement=self.selected_entitlement,
        )
        return kwargs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        can_book = bool(self.available_entitlements)
        booking_message = ""
        if not can_book:
            form = context["form"]
            booking_message = next(
                iter(form.non_field_errors() or form.errors.get("entitlement", [])),
                _("This session is no longer available."),
            )
        query = {}
        if self.selected_entitlement is not None:
            query["entitlement"] = self.selected_entitlement.pk
        if self.session is not None:
            query.update(
                group=activity_group_key(self.session),
                date=timezone.localdate(self.session.starts_at),
                month=timezone.localdate(self.session.starts_at).replace(day=1),
                trainer=schedule_pk(self.request.GET.get("trainer")),
            )
        context.update(
            session=self.session,
            selected_entitlement=self.selected_entitlement,
            can_book=can_book,
            booking_message=booking_message,
            schedule_url=schedule_url(**query),
            confirmation_url=(
                schedule_url(session=self.session.pk, **query) if self.session else ""
            ),
        )
        return context

    def render_to_response(self, context, **response_kwargs):
        return super().render_to_response(
            context, status=404 if self.session is None else 200, **response_kwargs
        )

    def form_valid(self, form):
        entitlement = form.cleaned_data["entitlement"]
        if entitlement.customer_id != self.customer.pk:
            raise Http404
        try:
            reserve_session(
                entitlement=entitlement,
                session=self.session,
                actor=self.request.user,
                notes=form.cleaned_data["notes"],
            )
        except ActivityReservationError as exc:
            self.conflicting_entitlement_id = entitlement.pk
            for field in (
                "session",
                "scoped_entitlement",
                "matching_entitlements",
                "available_entitlements",
            ):
                self.__dict__.pop(field, None)
            form = self.get_form()
            form.add_error(None, exc.messages[0])
            return self.form_invalid(form)
        messages.success(self.request, _("Session booked."))
        return redirect("activities:portal")


class CancelReservationView(CustomerRequiredMixin, View):
    def get_reservation(self, pk):
        return get_object_or_404(
            ActivityReservation.objects.select_related(
                "session__catalog_type", "entitlement", "pet"
            ),
            pk=pk,
            entitlement__customer=self.customer,
        )

    def get(self, request, pk):
        reservation = self.get_reservation(pk)
        session = reservation.session
        entitlement = reservation.entitlement
        now = timezone.now()
        deadline = reservation_cancellation_deadline(session, entitlement)
        can_cancel = reservation.status == ReservationStatus.BOOKED and session.starts_at > now
        return render(
            request,
            "activities/reservation_cancel.html",
            {
                "reservation": reservation,
                "can_cancel": can_cancel,
                "past_deadline": now > deadline,
                "credit_return_expected": (
                    can_cancel
                    and now <= deadline
                    and can_return_cancelled_reservation_credit(entitlement)
                ),
            },
        )

    def post(self, request, pk):
        reservation = self.get_reservation(pk)
        try:
            cancelled, credit_returned = cancel_reservation(reservation, actor=request.user)
        except ActivityReservationError as exc:
            messages.error(request, exc.messages[0])
        else:
            if credit_returned is None:
                if cancelled.status in {
                    ReservationStatus.CANCELLED,
                    ReservationStatus.LATE_CANCELLED,
                }:
                    messages.info(request, _("This booking has already been cancelled."))
                else:
                    messages.error(
                        request, _("This booking cannot be cancelled in its current state.")
                    )
            elif cancelled.status == ReservationStatus.LATE_CANCELLED:
                messages.success(
                    request, _("Reservation cancelled. The cancellation deadline had passed.")
                )
            elif credit_returned:
                messages.success(request, _("Reservation cancelled and the use was returned."))
            else:
                messages.success(request, _("Reservation cancelled."))
        return redirect("activities:portal")


class CancelSubscriptionView(CustomerRequiredMixin, View):
    def post(self, request, pk):
        entitlement = get_object_or_404(
            ServiceEntitlement.objects.select_related("offering"),
            pk=pk,
            customer=self.customer,
            offering_mode_snapshot=OfferingMode.SUBSCRIPTION,
            status__in=(
                EntitlementStatus.PENDING,
                EntitlementStatus.ACTIVE,
                EntitlementStatus.PAST_DUE,
                EntitlementStatus.CANCEL_AT_PERIOD_END,
                EntitlementStatus.SUSPENDED,
            ),
        )
        try:
            cancel_subscription(entitlement, actor=request.user)
        except PaymentGatewayError as exc:
            logger.exception(
                "Could not stop activity subscription",
                extra={"entitlement_id": entitlement.pk},
            )
            messages.error(request, str(exc))
        else:
            if entitlement.status == EntitlementStatus.PENDING:
                messages.success(
                    request, _("The pending subscription authorisation was cancelled.")
                )
            else:
                messages.success(request, _("The subscription will not renew again."))
        return redirect("activities:portal")


class PaymentReturnView(CustomerRequiredMixin, DetailView):
    template_name = "activities/payment_return.html"
    context_object_name = "entitlement"

    def get_queryset(self):
        return with_customer_payment_history(
            with_credit_balance(
                ServiceEntitlement.objects.filter(customer=self.customer).select_related(
                    "customer",
                    "pet",
                    "offering__catalog_offer__catalog_type",
                    "source_activity_reservation__session",
                )
            )
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        active_plans, _ = partition_customer_plans([self.object], self.customer)
        context["active_plan"] = bool(active_plans)
        self.object.customer_payment = customer_payment(
            self.object, self.request.user, now=timezone.now()
        )
        context["payment"] = self.object.customer_payment
        return context

    def post(self, request, *args, **kwargs):
        self.object = self.get_object()
        if not can_check_customer_payment(self.object, request.user):
            raise Http404
        try:
            checked = reconcile_activity_payment_if_due(self.object, lookup_by_reference=True)
        except PaymentGatewayError:
            logger.warning(
                "Could not verify an activity payment requested by the customer",
                extra={"entitlement_id": self.object.pk},
            )
            messages.warning(
                request, _("We could not verify the payment right now. Please try again shortly.")
            )
        else:
            if checked:
                messages.success(request, _("Payment status checked."))
            else:
                messages.info(
                    request, _("The payment was checked recently. Please try again in a minute.")
                )
        return redirect("activities:payment_return", pk=self.object.pk)
