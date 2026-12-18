from django import forms
from django.db import models, transaction
from django.db.models import Q
from django.utils.translation import gettext_lazy as _

from activities.models import EasypayFrequency, OfferingMode, ServiceEntitlement, ServiceOffering
from catalog.models import (
    CatalogLevel,
    CatalogOffer,
    CatalogType,
    CatalogWorkflow,
)
from catalog.services.add_ons import optional_service_offers, reservable_targets
from hotel.models import (
    CatalogBookingKind,
    CatalogItem,
    CatalogItemOrigin,
    CatalogItemType,
    CatalogSyncStatus,
)
from hotel.services.payments import MINIMUM_ONLINE_PAYMENT_EUR
from olhocao.public_image_fields import PublicImageField

VAT_RATE_CHOICES = (
    ("", _("Choose a VAT rate")),
    ("NOR", _("Normal VAT rate")),
    ("INT", _("Intermediate VAT rate")),
    ("RED", _("Reduced VAT rate")),
    ("ISE", _("VAT exempt")),
)
MINIMUM_ACTIVITY_PRICE_ERROR = _("An activity paid separately needs a price of at least €0.50.")
MISSING_EXEMPTION_REASON_ERROR = _(
    "This price uses VAT exemption. Publishing requires an exemption reason in the fiscal record."
)

# Match the ranges of the unsigned integer columns in the production catalog.
MAX_SMALL_INTEGER = 65_535
MAX_INTEGER = 4_294_967_295


def catalog_formfield(model_field, **kwargs):
    if isinstance(model_field, models.PositiveSmallIntegerField):
        kwargs["max_value"] = MAX_SMALL_INTEGER
    elif isinstance(model_field, models.PositiveIntegerField):
        kwargs["max_value"] = MAX_INTEGER
    return model_field.formfield(**kwargs)


class CatalogTypeForm(forms.ModelForm):
    """Edits customer-facing taxonomy separately from fiscal sale records."""

    class Meta:
        model = CatalogType
        field_classes = {"image": PublicImageField}
        formfield_callback = catalog_formfield
        fields = (
            "name_pt",
            "name_en",
            "slug",
            "description_pt",
            "description_en",
            "workflow",
            "default_capacity",
            "default_cancellation_notice_hours",
            "closes_on_national_holidays",
            "image",
            "image_alt_pt",
            "image_alt_en",
            "order",
            "is_active",
        )
        labels = {
            "slug": _("URL identifier"),
            "workflow": _("Operational model"),
            "default_capacity": _("Default capacity"),
            "default_cancellation_notice_hours": _("Default cancellation notice in hours"),
            "closes_on_national_holidays": _("Close on national holidays"),
            "order": _("Display order"),
            "is_active": _("Active"),
        }
        widgets = {
            "description_pt": forms.Textarea(attrs={"rows": 3}),
            "description_en": forms.Textarea(attrs={"rows": 3}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["name_pt"].label = _("Name (Portuguese)")
        self.fields["name_en"].label = _("Name (English)")
        self.fields["description_pt"].label = _("Description (Portuguese)")
        self.fields["description_en"].label = _("Description (English)")
        self.fields["image_alt_pt"].label = _("Image description (Portuguese)")
        self.fields["image_alt_en"].label = _("Image description (English)")
        self.fields["workflow"].choices = [
            ("", _("Choose an operational model")),
            *CatalogWorkflow.choices,
        ]
        self.fields["workflow"].help_text = _(
            "This stable behavior controls nights, full days, timed sessions or a simple sale. "
            "The public name can be changed later without changing reservations."
        )


class CatalogLevelForm(forms.ModelForm):
    class Meta:
        model = CatalogLevel
        field_classes = {"image": PublicImageField}
        formfield_callback = catalog_formfield
        fields = (
            "name_pt",
            "name_en",
            "slug",
            "description_pt",
            "description_en",
            "capacity_override",
            "cancellation_notice_hours_override",
            "image",
            "image_alt_pt",
            "image_alt_en",
            "order",
            "is_active",
        )
        labels = {
            "slug": _("URL identifier"),
            "capacity_override": _("Capacity for this level"),
            "cancellation_notice_hours_override": _("Cancellation notice for this level in hours"),
            "order": _("Display order"),
            "is_active": _("Active"),
        }
        widgets = {
            "description_pt": forms.Textarea(attrs={"rows": 3}),
            "description_en": forms.Textarea(attrs={"rows": 3}),
        }

    def __init__(self, *args, catalog_type, **kwargs):
        super().__init__(*args, **kwargs)
        self.instance.catalog_type = catalog_type
        self.fields["name_pt"].label = _("Name (Portuguese)")
        self.fields["name_en"].label = _("Name (English)")
        self.fields["description_pt"].label = _("Description (Portuguese)")
        self.fields["description_en"].label = _("Description (English)")
        self.fields["image_alt_pt"].label = _("Image description (Portuguese)")
        self.fields["image_alt_en"].label = _("Image description (English)")

    def clean_slug(self):
        slug = self.cleaned_data["slug"]
        matching = self.instance.catalog_type.levels.filter(slug=slug)
        if matching.exclude(pk=self.instance.pk).exists():
            raise forms.ValidationError(_("This URL identifier is already in use for this type."))
        return slug


class CatalogOfferForm(forms.ModelForm):
    """Maintains one sellable price or plan and its TOConline projection.

    The taxonomy and presentation live on ``CatalogOffer``. Fiscal fields live
    on ``CatalogItem`` and get a successor instead of being rewritten once the
    item has been published or originated in TOConline.
    """

    toconline_type = forms.ChoiceField(
        choices=(("", _("Choose product or service")), *CatalogItemType.choices),
        label=_("Fiscal type"),
    )
    unit_price_eur = forms.DecimalField(
        min_value=0,
        max_digits=12,
        decimal_places=2,
        label=_("Price (EUR, VAT included)"),
    )
    tax_code = forms.ChoiceField(choices=VAT_RATE_CHOICES, label=_("VAT rate"))
    sale_mode = forms.ChoiceField(
        required=False,
        choices=(("", _("Choose how it is sold")), *OfferingMode.choices),
        label=_("Plan format"),
    )
    included_sessions = forms.IntegerField(
        required=False,
        min_value=1,
        max_value=MAX_SMALL_INTEGER,
        label=_("Sessions included in the pack"),
    )
    sessions_per_week = forms.IntegerField(
        required=False,
        min_value=1,
        max_value=MAX_SMALL_INTEGER,
        label=_("Uses per week"),
    )
    validity_days = forms.IntegerField(
        required=False,
        min_value=1,
        max_value=MAX_SMALL_INTEGER,
        label=_("Pack validity in days"),
    )
    billing_frequency = forms.ChoiceField(
        required=False,
        choices=(("", _("Choose a billing frequency")), *EasypayFrequency.choices),
        label=_("Billing frequency"),
    )
    cancellation_notice_hours = forms.IntegerField(
        required=False,
        min_value=0,
        max_value=MAX_SMALL_INTEGER,
        label=_("Cancellation notice in hours"),
    )

    FISCAL_FIELDS = ("toconline_type", "unit_price_eur", "tax_code")
    activity_price_error_field = "unit_price_eur"

    class Meta:
        model = CatalogOffer
        field_classes = {"image": PublicImageField}
        formfield_callback = catalog_formfield
        fields = (
            "name_pt",
            "name_en",
            "description_pt",
            "description_en",
            "level",
            "image",
            "image_alt_pt",
            "image_alt_en",
            "is_standalone",
            "is_public",
            "is_active",
            "order",
        )
        labels = {
            "level": _("Level"),
            "is_standalone": _("Available as a standalone purchase"),
            "is_public": _("Visible to customers"),
            "is_active": _("Active"),
            "order": _("Display order"),
        }
        widgets = {
            "description_pt": forms.Textarea(attrs={"rows": 3}),
            "description_en": forms.Textarea(attrs={"rows": 3}),
        }

    def __init__(self, *args, catalog_type, **kwargs):
        self.catalog_type = catalog_type
        super().__init__(*args, **kwargs)
        self.instance.catalog_type = catalog_type
        self.fields["level"].queryset = catalog_type.levels.filter(
            Q(is_active=True) | Q(pk=self.instance.level_id)
        )
        self.fields["level"].empty_label = _("No level")
        self.fields["name_pt"].label = _("Price or plan name (Portuguese)")
        self.fields["name_pt"].required = True
        self.fields["name_en"].label = _("Price or plan name (English)")
        self.fields["description_pt"].label = _("Description (Portuguese)")
        self.fields["description_en"].label = _("Description (English)")
        self.fields["image_alt_pt"].label = _("Image description (Portuguese)")
        self.fields["image_alt_en"].label = _("Image description (English)")
        self.fields["image"].help_text = _(
            "Optional. Without an image, the level image is used, then the catalog type image."
        )

        if self.instance.pk:
            item = self.instance.catalog_item
            self.fields["fiscal_name"] = forms.CharField(
                label=_("Fiscal name"),
                max_length=255,
                required=False,
                help_text=_("Used in TOConline. Leave empty to keep the current fiscal name."),
            )
            self.initial.update(
                {
                    "fiscal_name": item.name,
                    "toconline_type": item.toconline_type,
                    "unit_price_eur": item.unit_price_eur,
                    "tax_code": item.tax_code,
                }
            )
            offering = getattr(self.instance, "activity_offering", None)
            if offering:
                self.initial.update(
                    {
                        "sale_mode": offering.mode,
                        "included_sessions": offering.included_sessions,
                        "sessions_per_week": offering.sessions_per_week,
                        "validity_days": offering.validity_days,
                        "billing_frequency": offering.billing_frequency,
                        "cancellation_notice_hours": offering.cancellation_notice_hours,
                    }
                )
        elif catalog_type.workflow != CatalogWorkflow.DATE_RANGE:
            self.initial["toconline_type"] = CatalogItemType.SERVICE
            self.initial["cancellation_notice_hours"] = (
                catalog_type.default_cancellation_notice_hours
            )

    def clean_tax_code(self):
        tax_code = self.cleaned_data["tax_code"].strip().upper()
        if tax_code not in {"NOR", "INT", "RED", "ISE"}:
            raise forms.ValidationError(
                _("Use a supported Portuguese VAT code: NOR, INT, RED or ISE.")
            )
        return tax_code

    def clean(self):
        cleaned_data = super().clean()

        if cleaned_data.get("is_public"):
            self._validate_publication(cleaned_data)
        self._validate_sellable_terms(cleaned_data)

        if self.catalog_type.workflow != CatalogWorkflow.DATE_RANGE:
            if (
                self.catalog_type.is_scheduled
                and cleaned_data.get("toconline_type") != CatalogItemType.SERVICE
            ):
                self.add_error(
                    "toconline_type",
                    _("Services booked on a calendar must be fiscal services."),
                )
            self._validate_scheduling_terms(cleaned_data)
        return cleaned_data

    def _validate_publication(self, cleaned_data):
        if not cleaned_data.get("is_active"):
            self.add_error("is_public", _("Only an active price or plan can be public."))
            return
        if self.instance.pk and self.instance.is_public:
            return
        if not self.catalog_type.is_active:
            self.add_error("is_public", _("Activate the catalog type before publishing."))
        elif (level := cleaned_data.get("level")) and not level.is_active:
            self.add_error("is_public", _("Activate the level before publishing."))

    def _validate_sellable_terms(self, data):
        price = data.get("unit_price_eur")
        if price is None:
            return
        current = self.instance.catalog_item if self.instance.pk else None
        new_fiscal_terms = current is None or any(
            name in data and data[name] != getattr(current, name) for name in self.FISCAL_FIELDS
        )
        if current and data.get("fiscal_name") not in (None, "", current.name):
            new_fiscal_terms = True
        newly_sellable = any(
            data.get(name) and not getattr(self.instance, name)
            for name in ("is_public", "is_standalone", "is_active")
        )
        if not new_fiscal_terms and not newly_sellable:
            return
        if data.get("is_public") and data.get("tax_code") == "ISE":
            self.add_error("is_public", MISSING_EXEMPTION_REASON_ERROR)
        if (
            price >= MINIMUM_ONLINE_PAYMENT_EUR
            or self.catalog_type.workflow == CatalogWorkflow.DATE_RANGE
        ):
            return
        activity_destinations = (
            self.instance.pk
            and self.instance.add_on_availabilities.filter(
                is_active=True,
                target_type__workflow__in=(
                    CatalogWorkflow.FULL_DAY_SLOT,
                    CatalogWorkflow.TIMED_SLOT,
                ),
            ).exists()
        )
        if self.catalog_type.is_scheduled or data.get("is_standalone") or activity_destinations:
            self.add_error(self.activity_price_error_field, MINIMUM_ACTIVITY_PRICE_ERROR)

    def _validate_scheduling_terms(self, cleaned_data):
        mode = cleaned_data.get("sale_mode")
        if mode == OfferingMode.ONE_OFF:
            return
        if mode == OfferingMode.PACK:
            if "included_sessions" in cleaned_data and cleaned_data["included_sessions"] is None:
                self.add_error("included_sessions", _("Enter the pack size."))
            if "validity_days" in cleaned_data and cleaned_data["validity_days"] is None:
                self.add_error("validity_days", _("Enter the pack validity."))
        elif mode == OfferingMode.SUBSCRIPTION:
            if "sessions_per_week" in cleaned_data and cleaned_data["sessions_per_week"] is None:
                self.add_error("sessions_per_week", _("Enter the weekly allowance."))
            if cleaned_data.get("billing_frequency") == "":
                self.add_error("billing_frequency", _("Choose the billing frequency."))
        else:
            self.add_error(
                "sale_mode",
                _("Choose a one-off purchase, pack or subscription."),
            )

    @transaction.atomic
    def save(self, commit=True):
        if not commit:
            raise ValueError("CatalogOfferForm only supports commit=True.")

        offer = super().save(commit=False)
        if not offer.name_en:
            previous_english = self.initial.get("name_en") if "name_en" not in self.data else None
            offer.name_en = previous_english or offer.name_pt

        item = self._save_fiscal_projection(offer)
        offer.catalog_item = item
        offer.full_clean()
        offer.save()
        self.save_m2m()
        self._save_sales_terms(offer)
        self.instance = offer
        return offer

    def _save_fiscal_projection(self, offer):
        fiscal_values = {
            "toconline_type": self.cleaned_data["toconline_type"],
            "name": self.cleaned_data["name_pt"],
            "description": self.cleaned_data.get("description_pt", ""),
            "unit_price_eur": self.cleaned_data["unit_price_eur"],
            "tax_code": self.cleaned_data["tax_code"],
            "currency": "EUR",
            "is_active": self.cleaned_data["is_active"],
            "is_public": self.cleaned_data["is_public"],
            "is_configured": True,
            "booking_kind": (
                CatalogBookingKind.STAY
                if self.catalog_type.workflow == CatalogWorkflow.DATE_RANGE
                else CatalogBookingKind.OTHER
            ),
        }
        if not offer.pk:
            item = CatalogItem.objects.create(
                **fiscal_values,
                origin=CatalogItemOrigin.WEBSITE,
                sync_status=CatalogSyncStatus.PENDING,
            )
            self._assign_managed_item_code(item)
            return item

        current = CatalogItem.objects.select_for_update().get(pk=offer.catalog_item_id)
        fiscal_values["name"] = self.cleaned_data.get("fiscal_name") or current.name
        fiscal_values["description"] = current.description
        fiscal_changed = any(
            getattr(current, field_name) != fiscal_values[field_name]
            for field_name in (*self.FISCAL_FIELDS, "name")
        )
        immutable_projection = (
            current.origin == CatalogItemOrigin.TOCONLINE
            or bool(current.toconline_id)
            or bool(current.publication_started_at)
        )
        if fiscal_changed and (
            immutable_projection or self._projection_has_transaction_snapshots(current)
        ):
            successor = CatalogItem.objects.create(
                **fiscal_values,
                origin=CatalogItemOrigin.WEBSITE,
                sync_status=CatalogSyncStatus.PENDING,
                supersedes=current,
            )
            self._assign_managed_item_code(successor)
            current.is_active = False
            current.is_public = False
            current.save(update_fields=("is_active", "is_public", "updated_at"))
            return successor

        type_changed = current.toconline_type != fiscal_values["toconline_type"]
        for field_name, value in fiscal_values.items():
            if field_name == "is_active" and current.origin == CatalogItemOrigin.TOCONLINE:
                # Active state is owned by TOConline on imported projections.
                continue
            setattr(current, field_name, value)
        if fiscal_changed:
            current.sync_status = CatalogSyncStatus.PENDING
            current.sync_error = ""
        current.save()
        if type_changed:
            self._assign_managed_item_code(current)
        return current

    @staticmethod
    def _projection_has_transaction_snapshots(item):
        return (
            item.booking_stays.exists()
            or item.booking_services.exists()
            or (
                bool(item.item_code)
                and ServiceEntitlement.objects.filter(item_code_snapshot=item.item_code).exists()
            )
        )

    @staticmethod
    def _assign_managed_item_code(item):
        marker = "S" if item.toconline_type == CatalogItemType.SERVICE else "P"
        item.item_code = f"OC-{marker}-{item.pk:08d}"
        item.save(update_fields=("item_code", "updated_at"))

    def _save_sales_terms(self, offer):
        existing = getattr(offer, "activity_offering", None)
        if self.catalog_type.workflow == CatalogWorkflow.DATE_RANGE:
            if existing and existing.is_published:
                existing.is_published = False
                existing.save(update_fields=("is_published", "updated_at"))
            return

        mode = self.cleaned_data["sale_mode"]
        values = {
            "mode": mode,
            "included_sessions": (
                self.cleaned_data.get("included_sessions") if mode == OfferingMode.PACK else None
            ),
            "sessions_per_week": (
                self.cleaned_data.get("sessions_per_week")
                if mode == OfferingMode.SUBSCRIPTION
                else None
            ),
            "validity_days": (
                self.cleaned_data.get("validity_days") if mode == OfferingMode.PACK else None
            ),
            "billing_frequency": (
                self.cleaned_data.get("billing_frequency", "")
                if mode == OfferingMode.SUBSCRIPTION
                else ""
            ),
            "cancellation_notice_hours": (
                self.cleaned_data.get("cancellation_notice_hours")
                if self.cleaned_data.get("cancellation_notice_hours") is not None
                else offer.effective_cancellation_notice_hours
            ),
            "is_published": self.cleaned_data["is_public"],
        }
        offering = existing or ServiceOffering()
        offering.catalog_offer = offer
        for field_name, value in values.items():
            setattr(offering, field_name, value)
        offering.full_clean()
        offering.save()


class ManagedCatalogOfferForm(CatalogOfferForm):
    edit_confirmation = forms.CharField(widget=forms.HiddenInput, max_length=2048)


class OptionalServiceConfigurationForm(forms.Form):
    """Bulk editor for optional services attached to one catalog type or level."""

    target = forms.ChoiceField(
        label=_("Service or level"),
        error_messages={"invalid_choice": _("Choose a valid service destination.")},
    )
    add_on_ids = forms.ModelMultipleChoiceField(
        label=_("Extras attached to the service"),
        queryset=CatalogOffer.objects.none(),
        required=False,
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        catalog_types = reservable_targets().prefetch_related("levels")
        choices = self._target_choices(catalog_types)
        if choices and self.initial.get("target") == "":
            choices.insert(0, ("", _("Select a service")))
        self.fields["target"].choices = choices
        self.fields["add_on_ids"].queryset = optional_service_offers()
        self.target_type = None
        self.target_level = None

    @staticmethod
    def _target_choices(catalog_types):
        choices = []
        for catalog_type in catalog_types:
            type_label = _("Whole service")
            type_choices = [
                (f"type:{catalog_type.pk}", f"{catalog_type.name} · {type_label}"),
                *(
                    (f"level:{level.pk}", f"{catalog_type.name} · {level.name}")
                    for level in catalog_type.levels.all()
                    if level.is_active
                ),
            ]
            choices.append((catalog_type.name, type_choices))
        return choices

    def clean_target(self):
        value = self.cleaned_data["target"]
        self.target_type, self.target_level = resolve_optional_service_target(value)
        return value


def resolve_optional_service_target(value):
    """Resolve a signed-in staff selection without relying on commercial names."""

    try:
        target_kind, raw_pk = str(value).split(":", maxsplit=1)
        target_pk = int(raw_pk)
    except (TypeError, ValueError) as exc:
        raise forms.ValidationError(_("Choose a valid service destination.")) from exc

    if target_kind == "type":
        target_type = reservable_targets().filter(pk=target_pk).first()
        if target_type is not None:
            return target_type, None
    elif target_kind == "level":
        target_level = (
            CatalogLevel.objects.select_related("catalog_type")
            .filter(pk=target_pk, catalog_type__in=reservable_targets(), is_active=True)
            .first()
        )
        if target_level is not None:
            return target_level.catalog_type, target_level
    raise forms.ValidationError(_("Choose a valid service destination."))
