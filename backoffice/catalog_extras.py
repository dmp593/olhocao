"""Create a reusable optional service and attach it without replacing other extras."""

from urllib.parse import urlencode
from uuid import UUID, uuid4

from django import forms
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.core import signing
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.translation import gettext_lazy as _
from django.views import View

from activities.models import OfferingMode
from catalog.models import (
    EXTRA_CATALOG_SLUG,
    AddOnAvailability,
    CatalogLevel,
    CatalogOffer,
    CatalogType,
    CatalogWorkflow,
)
from catalog.services.add_ons import optional_service_offers, reservable_targets
from hotel.models import CatalogItemType
from hotel.services.payments import MINIMUM_ONLINE_PAYMENT_EUR
from olhocao.mixins import StaffRequiredMixin

from .catalog_forms import (
    MINIMUM_ACTIVITY_PRICE_ERROR,
    MISSING_EXEMPTION_REASON_ERROR,
    VAT_RATE_CHOICES,
    CatalogOfferForm,
    resolve_optional_service_target,
)

MAX_DRAFT_AGE = 3600
DRAFT_SALT = "backoffice.optional-service-selection"
BASELINE_SALT = "backoffice.optional-service-baseline"
REVIEW_SALT = "backoffice.new-optional-service"
OUTDATED_SELECTION = _(
    "This selection is out of date. Review the current optional services and save again."
)


def signed_selection(user, target, added=(), removed=(), *, baseline=False, inherited=()):
    data = {"user": user.pk, "target": target, "added": sorted(added), "removed": sorted(removed)}
    if baseline:
        data["inherited"] = sorted(inherited)
    return signing.dumps(
        data,
        salt=BASELINE_SALT if baseline else DRAFT_SALT,
        compress=True,
    )


def read_selection(user, token, target, *, baseline=False):
    try:
        data = signing.loads(
            token, salt=BASELINE_SALT if baseline else DRAFT_SALT, max_age=MAX_DRAFT_AGE
        )
    except signing.BadSignature:
        return None
    if data["user"] != user.pk or data["target"] != target:
        return None
    return data


def extras_url(target="", draft=""):
    params = {}
    if target:
        params["target"] = target
    if draft:
        params["draft"] = draft
    url = reverse("backoffice:catalog_optional_services")
    return f"{url}?{urlencode(params)}" if params else url


class ExtraCreateForm(forms.Form):
    name_pt = forms.CharField(label=_("Name in Portuguese"), max_length=180)
    name_en = forms.CharField(label=_("Name in English (optional)"), max_length=180, required=False)
    unit_price_eur = forms.DecimalField(
        label=_("Price (EUR, VAT included)"),
        min_value=0,
        max_digits=12,
        decimal_places=2,
    )
    tax_code = forms.ChoiceField(label=_("VAT rate"), choices=VAT_RATE_CHOICES)
    destinations = forms.MultipleChoiceField(
        label=_("Reservations that can include this extra"),
        required=False,
        widget=forms.CheckboxSelectMultiple,
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.groups = []
        self.destination_index = {}
        choices = []
        types = reservable_targets().prefetch_related("levels")
        for service in types:
            service_key = f"type:{service.pk}"
            levels = [
                (f"level:{level.pk}", level) for level in service.levels.all() if level.is_active
            ]
            entries = [
                (service_key, _("Whole service")),
                *((key, level.name) for key, level in levels),
            ]
            self.groups.append((service, entries))
            choices.extend(entries)
            self.destination_index[service_key] = (service, None)
            self.destination_index.update({key: (service, level) for key, level in levels})
        self.fields["destinations"].choices = choices

    def clean_destinations(self):
        selected = dict.fromkeys(self.cleaned_data["destinations"])
        destinations = []
        for key in selected:
            service, level = self.destination_index[key]
            if level is None or f"type:{service.pk}" not in selected:
                destinations.append(key)
        return destinations

    def clean(self):
        data = super().clean()
        price = data.get("unit_price_eur")
        if (
            price is not None
            and price < MINIMUM_ONLINE_PAYMENT_EUR
            and any(
                self.destination_index[key][0].is_scheduled for key in data.get("destinations", ())
            )
        ):
            self.add_error("unit_price_eur", MINIMUM_ACTIVITY_PRICE_ERROR)
        if data.get("tax_code") == "ISE":
            self.add_error("tax_code", MISSING_EXEMPTION_REASON_ERROR)
        return data


@transaction.atomic
def save_extra(form, actor, token):
    """Use the catalog offer form to create the item and its fiscal projection."""
    # A signed review belongs to one staff account. Serialize its submissions before
    # validating potentially changed destinations or creating a fiscal projection.
    get_user_model().objects.select_for_update().values_list("pk", flat=True).get(pk=actor.pk)
    existing = CatalogOffer.objects.filter(creation_token=token).first()
    if existing is not None:
        return existing
    if not form.is_valid():
        return None

    data = form.cleaned_data
    destinations = [form.destination_index[key] for key in data["destinations"]]
    type_ids = {service.pk for service, _level in destinations}
    level_ids = {level.pk for _service, level in destinations if level}
    locked_types = {
        service.pk: service
        for service in reservable_targets()
        .select_for_update()
        .filter(pk__in=type_ids)
        .order_by("pk")
    }
    locked_levels = {
        level.pk: level
        for level in CatalogLevel.objects.select_for_update()
        .filter(
            pk__in=level_ids,
            catalog_type_id__in=type_ids,
            is_active=True,
        )
        .order_by("catalog_type_id", "pk")
    }
    if set(locked_types) != type_ids or set(locked_levels) != level_ids:
        raise ValidationError(
            _("A selected destination is no longer available. Review your selection.")
        )
    if data["unit_price_eur"] < MINIMUM_ONLINE_PAYMENT_EUR and any(
        service.is_scheduled for service in locked_types.values()
    ):
        raise ValidationError(MINIMUM_ACTIVITY_PRICE_ERROR)

    source, _created = CatalogType.objects.get_or_create(
        slug=EXTRA_CATALOG_SLUG,
        defaults={
            "workflow": CatalogWorkflow.FLEXIBLE,
            "name": "Extras",
            "name_pt": "Extras",
            "name_en": "Extras",
            "created_by": actor,
        },
    )
    source = CatalogType.objects.select_for_update().get(pk=source.pk)
    if source.workflow != CatalogWorkflow.FLEXIBLE or not source.is_active:
        raise ValidationError(
            _("The catalog group for booking extras must be active and flexible.")
        )

    offer_form = CatalogOfferForm(
        {
            "name_pt": data["name_pt"],
            "name_en": data["name_en"] or data["name_pt"],
            "toconline_type": CatalogItemType.SERVICE,
            "unit_price_eur": data["unit_price_eur"],
            "tax_code": data["tax_code"],
            "sale_mode": OfferingMode.ONE_OFF,
            "is_public": "on",
            "is_active": "on",
            "order": 0,
        },
        catalog_type=source,
    )
    offer_form.instance.created_by = actor
    offer_form.instance.creation_token = token
    if not offer_form.is_valid():
        raise ValidationError(
            [message for errors in offer_form.errors.values() for message in errors]
        )
    offer = offer_form.save()

    for service, level in destinations:
        assignment = AddOnAvailability(
            add_on=offer,
            target_type=locked_types[service.pk],
            target_level=locked_levels.get(level.pk) if level else None,
            created_by=actor,
        )
        assignment.full_clean()
        assignment.save()
    return offer


class CatalogExtraCreateView(StaffRequiredMixin, View):
    template_name = "backoffice/catalog_extra_form.html"

    def get(self, request):
        target = request.GET.get("target", "")
        return self.editor(target=target)

    def post(self, request):
        action = request.POST.get("action")
        target = request.POST.get("return_target", "")
        draft = request.POST.get("draft", "")
        if action == "begin":
            target = request.POST.get("target", "")
            try:
                service, _level = resolve_optional_service_target(target)
            except ValidationError:
                return redirect(extras_url())
            baseline = read_selection(
                request.user, request.POST.get("baseline", ""), target, baseline=True
            )
            if baseline is None:
                messages.warning(request, OUTDATED_SELECTION)
                return redirect(extras_url(target))
            saved = set(baseline["added"])
            eligible = optional_service_offers().exclude(catalog_type=service)
            submitted = request.POST.getlist("add_on_ids")
            chosen = set(
                eligible.filter(
                    pk__in=[
                        int(value)
                        for value in submitted
                        if value.isascii() and value.isdigit() and len(value) <= 18
                    ]
                ).values_list("pk", flat=True)
            )
            draft = ""
            if chosen != saved:
                draft = signed_selection(
                    request.user, target, added=chosen - saved, removed=saved - chosen
                )
            return self.editor(target=target, draft=draft)

        if action == "save":
            try:
                review = signing.loads(
                    request.POST.get("review", ""), salt=REVIEW_SALT, max_age=MAX_DRAFT_AGE
                )
            except signing.BadSignature:
                form = ExtraCreateForm(request.POST)
                form.is_valid()
                form.add_error(None, _("Review the extra again before creating it."))
                return self.editor(form, target=target, draft=draft)
            if review["user"] != request.user.pk:
                return redirect(extras_url())
            form = ExtraCreateForm(review["data"])
            target, draft = review["target"], review["draft"]
            try:
                token = UUID(review["intent"])
            except (KeyError, TypeError, ValueError):
                form.is_valid()
                form.add_error(None, _("Review the extra again before creating it."))
                return self.editor(form, target=target, draft=draft)
            try:
                offer = save_extra(form, request.user, token)
            except (ValidationError, IntegrityError):
                form.add_error(
                    None,
                    _("The extra could not be created. Check its destinations and try again."),
                )
            else:
                if offer is not None:
                    destinations = review["data"]["destinations"]
                    if destinations:
                        if not draft:
                            target = destinations[0]
                        message = _("Extra created and ready to use in the selected reservations.")
                    else:
                        message = _("Extra created. Choose a service to make it available.")
                    messages.success(request, message)
                    return redirect(extras_url(target, draft))
            return self.editor(form, target=target, draft=draft)

        form = ExtraCreateForm(request.POST)
        if action == "review" and form.is_valid():
            if not read_selection(request.user, draft, target):
                draft = ""
            data = {**form.cleaned_data, "unit_price_eur": str(form.cleaned_data["unit_price_eur"])}
            review = signing.dumps(
                {
                    "data": data,
                    "target": target,
                    "draft": draft,
                    "user": request.user.pk,
                    "intent": str(uuid4()),
                },
                salt=REVIEW_SALT,
                compress=True,
            )
            return self.editor(form, target=target, draft=draft, review=review)
        return self.editor(form, target=target, draft=draft)

    def editor(self, form=None, *, target="", draft="", review=""):
        if form is None:
            form = ExtraCreateForm(initial={"destinations": [target] if target else []})
        selected = form["destinations"].value() or ()
        destination_groups = [
            (service, [(key, label, key in selected) for key, label in entries])
            for service, entries in form.groups
        ]
        destinations = []
        if review:
            for key in form.cleaned_data["destinations"]:
                service, level = form.destination_index[key]
                destinations.append((service, level))
        return render(
            self.request,
            self.template_name,
            {
                "form": form,
                "destination_groups": destination_groups,
                "destinations": destinations,
                "tax_label": dict(VAT_RATE_CHOICES).get(form["tax_code"].value()),
                "return_target": target,
                "draft": draft,
                "review": review,
                "back_url": extras_url(target, draft),
            },
        )
