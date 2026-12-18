from decimal import Decimal

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db import IntegrityError, transaction
from django.db.models import Count, Min, Q
from django.db.models.functions import Lower
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.utils.translation import gettext_lazy as _
from django.views import View
from django.views.generic import CreateView, ListView, UpdateView

from accounts.models import CustomerProfile
from discounts.forms import (
    AUDIENCE_FIELDS,
    PROMOTION_CHANNELS,
    PROMOTION_CODE_IN_USE,
    PROMOTION_VERSION_REQUIRED,
    PromotionAvailabilityForm,
    PromotionFilterForm,
    PromotionForm,
)
from discounts.models import (
    Promotion,
    PromotionChangeEvent,
    PromotionChangeType,
    RedemptionStatus,
    SaleChannel,
)
from discounts.services import calculate_discount_amount
from olhocao.mixins import StaffRequiredMixin
from pets.models import Pet

AUDITED_FIELDS = (
    "code",
    "name",
    "discount_type",
    "value",
    "eligible_sale_channels",
    "eligible_breeds",
    "starts_at",
    "ends_at",
    "service_starts_on",
    "service_ends_on",
    "minimum_eligible_amount_eur",
    "max_redemptions",
    "max_redemptions_per_customer",
    "is_active",
)

AUDIENCE_PAGE_SIZE = 20
PROMOTION_CHANGED = _("This discount changed. Reload the page before editing again.")


class PromotionAudienceSearchView(StaffRequiredMixin, View):
    """Return one bounded page for the promotion audience picker."""

    search_kinds = {"customers", "pets", "breeds"}

    def get(self, request, kind):
        if kind not in self.search_kinds:
            raise Http404
        query = request.GET.get("q", "").strip()[:100]
        page_number = request.GET.get("page", 1)
        paginator = Paginator(self._items(kind, query), AUDIENCE_PAGE_SIZE)
        page = paginator.get_page(page_number)
        response = JsonResponse(
            {
                "results": [self._serialize(kind, item) for item in page.object_list],
                "next_page": page.next_page_number() if page.has_next() else None,
            }
        )
        response["Cache-Control"] = "no-store"
        return response

    @staticmethod
    def _items(kind, query):
        if kind == "customers":
            customers = CustomerProfile.objects.select_related("user").filter(
                user__is_staff=False,
                user__is_active=True,
            )
            if query:
                customers = customers.filter(
                    Q(user__first_name__icontains=query)
                    | Q(user__last_name__icontains=query)
                    | Q(user__username__icontains=query)
                    | Q(user__email__icontains=query)
                    | Q(billing_phone__icontains=query)
                    | Q(tax_number__icontains=query)
                )
            return customers.order_by("user__first_name", "user__last_name", "user__email", "pk")

        pets = Pet.objects.select_related("owner__user").filter(
            deleted_at__isnull=True,
            owner__user__is_active=True,
        )
        if kind == "pets":
            if query:
                pets = pets.filter(
                    Q(name__icontains=query)
                    | Q(breed__icontains=query)
                    | Q(owner__user__first_name__icontains=query)
                    | Q(owner__user__last_name__icontains=query)
                    | Q(owner__user__email__icontains=query)
                )
            return pets.order_by("name", "owner__user__email", "pk")

        if query:
            pets = pets.filter(breed__icontains=query)
        return (
            pets.exclude(breed="")
            .annotate(normalized_breed=Lower("breed"))
            .values("normalized_breed")
            .annotate(label=Min("breed"))
            .order_by("normalized_breed")
        )

    @staticmethod
    def _serialize(kind, item):
        if kind == "customers":
            return {
                "id": item.pk,
                "label": item.user.get_full_name() or item.user.username,
                "description": item.user.email,
            }
        if kind == "pets":
            return {
                "id": item.pk,
                "label": item.name,
                "description": _("%(breed)s · %(owner)s")
                % {"breed": item.breed, "owner": str(item.owner)},
            }
        return {
            "id": item["label"],
            "label": item["label"],
            "description": "",
        }


class PromotionListView(StaffRequiredMixin, ListView):
    template_name = "discounts/promotion_list.html"
    context_object_name = "promotions"
    paginate_by = 30

    def get_queryset(self):
        self.filter_form = PromotionFilterForm(self.request.GET)
        queryset = _promotions_with_usage()
        return self.filter_form.filter(queryset).order_by("-is_active", "code", "id")

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["filter_form"] = self.filter_form
        for promotion in context["promotions"]:
            promotion.purchase_channels = [
                PROMOTION_CHANNELS[channel][0]
                for channel in promotion.eligible_sale_channels
                if channel in PROMOTION_CHANNELS
            ]
        return context


class PromotionEditorMixin:
    model = Promotion
    form_class = PromotionForm
    template_name = "discounts/promotion_form.html"
    action = ""

    def post(self, request, *args, **kwargs):
        self.action = request.POST.get("action", "")
        if self.action not in {"", "edit", "review", "save"} and not self.action.startswith(
            "search:"
        ):
            raise Http404
        return super().post(request, *args, **kwargs)

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        if self.action.startswith("search:") or self.action == "edit":
            data = kwargs.pop("data")
            files = kwargs.pop("files")
            kwargs["initial"] = {
                name: field.widget.value_from_datadict(data, files, name)
                for name, field in self.form_class.base_fields.items()
            }
        return kwargs

    def form_valid(self, form):
        if self.action == "review":
            return self.render_to_response(self.get_context_data(form=form, reviewing=True))
        try:
            return self.save_promotion(form)
        except IntegrityError as error:
            if not _is_promotion_code_collision(error):
                raise
            form.add_error("code", ValidationError(PROMOTION_CODE_IN_USE, code="unique"))
            return self.form_invalid(form)

    def form_invalid(self, form):
        if not form.is_bound:
            self._configure_fallback_search(form)
        return super().form_invalid(form)

    def get_success_url(self):
        return reverse("discounts:promotion_update", kwargs={"pk": self.object.pk})

    def _configure_fallback_search(self, form):
        _, _, action = self.action.partition(":")
        field, _, page_number = action.partition(":")
        if field not in AUDIENCE_FIELDS:
            return

        kind = AUDIENCE_FIELDS[field]
        query = self.request.POST.get(f"search-{field}", "").strip()[:100]
        paginator = Paginator(PromotionAudienceSearchView._items(kind, query), AUDIENCE_PAGE_SIZE)
        page = paginator.get_page(page_number or 1)
        widget = form.fields[field].widget
        selected = {str(item["value"]) for item in widget.selected_options}
        results = [PromotionAudienceSearchView._serialize(kind, item) for item in page.object_list]
        widget.fallback_search = {
            "query": query,
            "options": [option for option in results if str(option["id"]) not in selected],
            "next_page": page.next_page_number() if page.has_next() else None,
        }

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        form = context["form"]
        context["audience_searching"] = self.action.startswith("search:")
        context["subscription_channel"] = SaleChannel.SUBSCRIPTION
        if context.get("reviewing"):
            preview = form.instance
            data = form.cleaned_data
            context["review"] = {
                "channels": [
                    PROMOTION_CHANNELS[channel][0] for channel in preview.eligible_sale_channels
                ],
                "subscription": SaleChannel.SUBSCRIPTION in preview.eligible_sale_channels,
                "scopes": [
                    (form.fields[field].label, data[field])
                    for field in (
                        "catalog_types",
                        "catalog_levels",
                        "catalog_offers",
                        "host_catalog_types",
                        "customers",
                        "pets",
                        "eligible_breeds",
                    )
                    if data[field]
                ],
                "data": preview,
                "fields": [
                    (name, value)
                    for name, values in self.request.POST.lists()
                    if name in form.fields
                    and name != "expected_updated_at"
                    and not form.fields[name].disabled
                    for value in values
                ],
            }
        elif self.object:
            preview = self.object
        else:
            preview = None
        example_subtotal = (
            max(Decimal("60.00"), preview.minimum_eligible_amount_eur or 0)
            if preview
            else Decimal("60.00")
        )
        example_total = None
        if preview and preview.value is not None and preview.value > 0:
            example_total = example_subtotal - calculate_discount_amount(preview, example_subtotal)
        context.update(example_subtotal=example_subtotal, example_total=example_total)
        return context


class PromotionCreateView(StaffRequiredMixin, PromotionEditorMixin, CreateView):
    @transaction.atomic
    def save_promotion(self, form):
        form.instance.created_by = self.request.user
        response = CreateView.form_valid(self, form)
        PromotionChangeEvent.objects.create(
            promotion=self.object,
            change_type=PromotionChangeType.CREATED,
            actor=self.request.user,
            details={"current": _promotion_snapshot(self.object)},
        )
        messages.success(self.request, _("Promotion created."))
        return response


class PromotionUpdateView(StaffRequiredMixin, PromotionEditorMixin, UpdateView):
    def get_queryset(self):
        return _promotions_with_usage()

    def form_valid(self, form):
        if self.action == "review" and not self._matches_version(self.object, form):
            form.add_error("expected_updated_at", ValidationError(PROMOTION_CHANGED, code="stale"))
            return self.form_invalid(form)
        return super().form_valid(form)

    def form_invalid(self, form):
        if form.is_bound:
            # Validation may have copied editable fields onto the model form's instance.
            self.object = self.get_object()
        return super().form_invalid(form)

    @staticmethod
    def _matches_version(promotion, form):
        return form.cleaned_data["expected_updated_at"] == promotion.updated_at.isoformat()

    @transaction.atomic
    def save_promotion(self, form):
        locked_promotion = get_object_or_404(
            Promotion.objects.select_for_update(), pk=self.object.pk
        )
        if not self._matches_version(locked_promotion, form):
            form.add_error("expected_updated_at", ValidationError(PROMOTION_CHANGED, code="stale"))
            return self.form_invalid(form)
        before = _promotion_snapshot(locked_promotion)
        response = UpdateView.form_valid(self, form)
        after = _promotion_snapshot(self.object)
        changes = {
            field: {"from": before.get(field), "to": after.get(field)}
            for field in after
            if before.get(field) != after.get(field)
        }
        if changes:
            PromotionChangeEvent.objects.create(
                promotion=self.object,
                change_type=PromotionChangeType.UPDATED,
                actor=self.request.user,
                details={"changes": changes},
            )
        messages.success(self.request, _("Promotion updated."))
        return response

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["redemptions"] = self.object.redemptions.select_related("customer__user")[:50]
        context["change_events"] = self.object.change_events.select_related("actor")[:30]
        return context


class PromotionToggleView(StaffRequiredMixin, View):
    @transaction.atomic
    def post(self, request, pk):
        promotion = get_object_or_404(Promotion.objects.select_for_update(), pk=pk)
        form = PromotionAvailabilityForm(request.POST)
        if not form.is_valid():
            messages.error(request, PROMOTION_VERSION_REQUIRED)
            return redirect("discounts:promotion_update", pk=pk)
        target = form.cleaned_data["state"] == "active"
        expected = form.cleaned_data["expected_updated_at"]
        current = promotion.updated_at.isoformat()
        change_type = PromotionChangeType.ACTIVATED if target else PromotionChangeType.DEACTIVATED
        if expected != current:
            if (
                promotion.is_active == target
                and promotion.change_events.filter(
                    actor=request.user,
                    change_type=change_type,
                    details__previous_updated_at=expected,
                    details__updated_at=current,
                ).exists()
            ):
                return redirect("discounts:promotion_list")
            messages.error(request, PROMOTION_CHANGED)
            return redirect("discounts:promotion_update", pk=pk)
        if promotion.is_active == target:
            return redirect("discounts:promotion_list")
        promotion.is_active = target
        promotion.save(update_fields=("is_active", "updated_at"))
        PromotionChangeEvent.objects.create(
            promotion=promotion,
            change_type=change_type,
            actor=request.user,
            details={
                "is_active": target,
                "previous_updated_at": current,
                "updated_at": promotion.updated_at.isoformat(),
            },
        )
        messages.success(
            request,
            _("Promotion activated.") if promotion.is_active else _("Promotion deactivated."),
        )
        return redirect("discounts:promotion_list")


def _is_promotion_code_collision(error):
    cause = error.__cause__ or error
    table = Promotion._meta.db_table
    if getattr(cause, "sqlite_errorname", None) == "SQLITE_CONSTRAINT_UNIQUE":
        return str(cause) == f"UNIQUE constraint failed: {table}.code"
    if cause.args and cause.args[0] == 1062 and len(cause.args) == 2:
        _, separator, key = str(cause.args[1]).rpartition(" for key ")
        return bool(separator) and key.strip("'`\"") in {"code", f"{table}.code"}
    return getattr(getattr(cause, "diag", None), "constraint_name", None) == f"{table}_code_key"


def _promotions_with_usage():
    return Promotion.objects.annotate(
        active_use_count=Count(
            "redemptions",
            filter=Q(
                redemptions__status__in=(RedemptionStatus.RESERVED, RedemptionStatus.CONSUMED)
            ),
            distinct=True,
        ),
        consumed_use_count=Count(
            "redemptions",
            filter=Q(redemptions__status=RedemptionStatus.CONSUMED),
            distinct=True,
        ),
        reserved_use_count=Count(
            "redemptions",
            filter=Q(redemptions__status=RedemptionStatus.RESERVED),
            distinct=True,
        ),
    )


def _promotion_snapshot(promotion):
    snapshot = {field: _serializable(getattr(promotion, field)) for field in AUDITED_FIELDS}
    snapshot.update(
        catalog_types=list(promotion.catalog_types.values_list("pk", flat=True)),
        catalog_levels=list(promotion.catalog_levels.values_list("pk", flat=True)),
        catalog_offers=list(promotion.catalog_offers.values_list("pk", flat=True)),
        host_catalog_types=list(promotion.host_catalog_types.values_list("pk", flat=True)),
        customers=list(promotion.customers.values_list("pk", flat=True)),
        pets=list(promotion.pets.values_list("pk", flat=True)),
    )
    return snapshot


def _serializable(value):
    if value is None or isinstance(value, (str, int, float, bool, list, dict)):
        return value
    return str(value)
