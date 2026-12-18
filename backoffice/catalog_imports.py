"""Associate an existing and verified TOConline service with the public catalog."""

from django import forms
from django.contrib import messages
from django.core import signing
from django.core.exceptions import ValidationError
from django.db import IntegrityError, OperationalError, connection, transaction
from django.db.models import Exists, OuterRef
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.translation import gettext_lazy as _
from django.views import View

from activities.models import EasypayFrequency, OfferingMode
from backoffice.catalog_forms import VAT_RATE_CHOICES, CatalogOfferForm
from catalog.models import (
    EXTRA_CATALOG_SLUG,
    CatalogLevel,
    CatalogOffer,
    CatalogType,
    CatalogWorkflow,
)
from hotel.models import (
    BookingService,
    BookingStay,
    CatalogBookingKind,
    CatalogItem,
    CatalogItemOrigin,
    CatalogItemType,
    CatalogSyncStatus,
)
from hotel.services.payments import MINIMUM_ONLINE_PAYMENT_EUR
from olhocao.mixins import StaffRequiredMixin

REVIEW_SALT = "backoffice.catalog-import.review"
TAX_CODES = {code for code, _label in VAT_RATE_CHOICES if code}
REVIEW_CHANGED = _(
    "The article or its destination changed. Review the current details before linking."
)
TERMS = (
    "sale_mode",
    "included_sessions",
    "validity_days",
    "sessions_per_week",
    "billing_frequency",
    "cancellation_notice_hours",
)


def usable_imports(queryset=None):
    if queryset is None:
        queryset = CatalogItem.objects.all()
    return (
        queryset.filter(
            origin=CatalogItemOrigin.TOCONLINE,
            is_active=True,
            remote_deleted_at__isnull=True,
            toconline_id__isnull=False,
            sync_status=CatalogSyncStatus.SYNCED,
            supersedes_id__isnull=True,
            currency="EUR",
            tax_code__in=TAX_CODES,
            unit_price_eur__gte=0,
            toconline_type__in=CatalogItemType.values,
        )
        .exclude(toconline_id="")
        .exclude(
            Exists(CatalogOffer.objects.filter(catalog_item_id=OuterRef("pk")))
            | Exists(CatalogItem.objects.filter(supersedes_id=OuterRef("pk")))
            | Exists(BookingStay.objects.filter(catalog_item_id=OuterRef("pk")))
            | Exists(BookingService.objects.filter(catalog_item_id=OuterRef("pk")))
        )
    )


def destination_types(item):
    destinations = CatalogType.objects.filter(is_active=True)
    if item.toconline_type == CatalogItemType.PRODUCT:
        destinations = destinations.filter(workflow=CatalogWorkflow.FLEXIBLE)
    if item.unit_price_eur < MINIMUM_ONLINE_PAYMENT_EUR:
        destinations = destinations.filter(
            workflow__in=(CatalogWorkflow.DATE_RANGE, CatalogWorkflow.FLEXIBLE)
        )
    return destinations


class ImportDestinationForm(forms.Form):
    service = forms.ModelChoiceField(
        label=_("Service"),
        queryset=CatalogType.objects.none(),
        empty_label=_("Choose a service"),
    )

    def __init__(self, item, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["service"].queryset = destination_types(item)


class ImportedOfferForm(CatalogOfferForm):
    activity_price_error_field = "is_standalone"

    def __init__(self, item, *args, **kwargs):
        self.item = item
        super().__init__(*args, **kwargs)
        for name in (
            "description_pt",
            "description_en",
            "image",
            "image_alt_pt",
            "image_alt_en",
            "order",
        ):
            self.fields.pop(name)
        self.initial.update(
            name_pt=item.name[:180],
            is_active=True,
            is_public=False,
            is_standalone=(
                self.catalog_type.slug != EXTRA_CATALOG_SLUG
                and item.unit_price_eur >= MINIMUM_ONLINE_PAYMENT_EUR
            ),
            unit_price_eur=item.unit_price_eur,
            tax_code=item.tax_code,
            toconline_type=item.toconline_type,
            sale_mode=OfferingMode.ONE_OFF,
        )
        for field in ("is_active", *self.FISCAL_FIELDS):
            self.fields[field].disabled = True
        if self.catalog_type.workflow == CatalogWorkflow.DATE_RANGE:
            for field in (*TERMS, "is_standalone"):
                self.fields[field].disabled = True
            self.initial["is_standalone"] = True
        elif self.catalog_type.workflow == CatalogWorkflow.FLEXIBLE:
            self.fields["sale_mode"].choices = [(OfferingMode.ONE_OFF, _("One-off purchase"))]
            for field in TERMS:
                self.fields[field].disabled = True
        if self.catalog_type.slug == EXTRA_CATALOG_SLUG:
            self.fields["is_standalone"].disabled = True

    def clean(self):
        data = super().clean()
        level = data.get("level")
        if self.catalog_type.workflow != CatalogWorkflow.FLEXIBLE:
            capacity = level.effective_capacity if level else self.catalog_type.default_capacity
            if not capacity:
                self.add_error(
                    "level", _("Set a capacity for this service before linking the article.")
                )
        return data

    def _save_fiscal_projection(self, offer):
        # The calling transaction locks and revalidates this article. Only local
        # configuration is changed. Its tax, description and price stay intact.
        self.item.is_configured = True
        self.item.is_public = self.cleaned_data["is_public"]
        self.item.booking_kind = (
            CatalogBookingKind.STAY
            if self.catalog_type.workflow == CatalogWorkflow.DATE_RANGE
            else CatalogBookingKind.OTHER
        )
        self.item.save(update_fields=("is_configured", "is_public", "booking_kind", "updated_at"))
        return self.item

    def form_payload(self):
        return {
            name: self.data[name]
            for name, field in self.fields.items()
            if not field.disabled and name in self.data
        }


def reviewed_state(item, service, level):
    return {
        "article": [
            item.pk,
            item.origin,
            item.toconline_type,
            item.toconline_id,
            item.item_code,
            item.name,
            str(item.unit_price_eur),
            item.tax_code,
            item.currency,
            item.sync_status,
            item.is_active,
            item.remote_fingerprint,
        ],
        "service": [
            service.pk,
            service.name_pt,
            service.name_en,
            service.workflow,
            service.is_active,
            service.default_capacity,
            service.default_cancellation_notice_hours,
        ],
        "level": (
            [
                level.pk,
                level.name_pt,
                level.name_en,
                level.is_active,
                level.capacity_override,
                level.cancellation_notice_hours_override,
            ]
            if level
            else None
        ),
    }


@transaction.atomic
def link_reviewed_import(item_id, review, actor):
    item = CatalogItem.objects.select_for_update().get(pk=item_id)
    if not usable_imports(CatalogItem.objects.filter(pk=item.pk)).exists():
        raise ValidationError(REVIEW_CHANGED)
    service = destination_types(item).select_for_update().filter(pk=review["service"]).first()
    if service is None:
        raise ValidationError(REVIEW_CHANGED)
    data = review["data"]
    level = None
    if data.get("level"):
        level = (
            CatalogLevel.objects.select_for_update()
            .filter(
                pk=data["level"],
                catalog_type=service,
                is_active=True,
            )
            .first()
        )
        if level is None:
            raise ValidationError(REVIEW_CHANGED)
    if reviewed_state(item, service, level) != review["state"]:
        raise ValidationError(REVIEW_CHANGED)
    form = ImportedOfferForm(item, data, catalog_type=service)
    if not form.is_valid():
        raise ValidationError(REVIEW_CHANGED)
    form.instance.created_by = actor
    return form.save()


class CatalogImportView(StaffRequiredMixin, View):
    template_name = "backoffice/catalog_import_form.html"

    def get(self, request, pk):
        item = get_object_or_404(usable_imports(), pk=pk)
        return self.editor(item, ImportDestinationForm(item, request.GET or None))

    def post(self, request, pk):
        item = get_object_or_404(CatalogItem, pk=pk, origin=CatalogItemOrigin.TOCONLINE)
        action = request.POST.get("action")
        if action in ("edit", "save"):
            try:
                review = signing.loads(
                    request.POST.get("review", ""), salt=REVIEW_SALT, max_age=3600
                )
            except signing.BadSignature:
                return self.conflict(item)
            if review["actor"] != request.user.pk or review["item"] != item.pk:
                return self.conflict(item)
            if action == "save":
                try:
                    offer = link_reviewed_import(item.pk, review, request.user)
                except (IntegrityError, ValidationError, CatalogItem.DoesNotExist):
                    return self.conflict(item)
                except OperationalError as error:
                    if connection.vendor != "sqlite" or "locked" not in str(error).lower():
                        raise
                    return self.conflict(item)
                messages.success(request, _("TOConline article linked to the catalog."))
                return redirect("backoffice:catalog_type_detail", pk=offer.catalog_type_id)
            payload = review["data"]
            service_id = review["service"]
        elif action == "review":
            payload = request.POST
            service_id = request.POST.get("service")
        else:
            return self.conflict(item)

        if not usable_imports(CatalogItem.objects.filter(pk=item.pk)).exists():
            return self.conflict(item)
        selection = ImportDestinationForm(item, {"service": service_id})
        if not selection.is_valid():
            return self.editor(item, selection)
        service = selection.cleaned_data["service"]
        form = ImportedOfferForm(item, payload, catalog_type=service)
        if action == "edit" or not form.is_valid():
            return self.editor(item, selection, form)
        token = signing.dumps(
            {
                "actor": request.user.pk,
                "item": item.pk,
                "service": service.pk,
                "state": reviewed_state(item, service, form.cleaned_data.get("level")),
                "data": form.form_payload(),
            },
            salt=REVIEW_SALT,
            compress=True,
        )
        return self.editor(item, selection, form, token)

    def conflict(self, item):
        return self.editor(item, error=REVIEW_CHANGED, status=409)

    def editor(self, item, selection=None, form=None, review="", error=None, status=200):
        if form is None and selection is not None and selection.is_bound and selection.is_valid():
            form = ImportedOfferForm(item, catalog_type=selection.cleaned_data["service"])
        context = {
            "item": item,
            "selection": selection,
            "form": form,
            "review": review,
            "error": error,
            "vat_label": dict(VAT_RATE_CHOICES).get(item.tax_code),
        }
        if review:
            data = form.cleaned_data
            context.update(
                sale_mode_label=dict(OfferingMode.choices).get(data.get("sale_mode")),
                frequency_label=dict(EasypayFrequency.choices).get(data.get("billing_frequency")),
            )
        return render(self.request, self.template_name, context, status=status)
