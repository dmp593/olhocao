"""Guided, atomic creation of a service and its first price."""

from datetime import timedelta
from uuid import uuid4

from django import forms
from django.contrib import messages
from django.core import signing
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.http import QueryDict
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.text import slugify
from django.utils.translation import gettext_lazy as _
from django.views import View

from activities.models import EasypayFrequency, OfferingMode, Trainer
from activities.services.calendar import validate_weekly_session_times
from catalog.models import CatalogType, CatalogWorkflow
from hotel.models import CatalogItemType
from hotel.services.payments import MINIMUM_ONLINE_PAYMENT_EUR
from olhocao.mixins import StaffRequiredMixin

from .calendar_forms import (
    LONG_SCHEDULE_CONFIRMATION,
    WEEKDAY_CHOICES,
    SessionSeriesForm,
    require_long_schedule_confirmation,
)
from .catalog_forms import (
    MAX_SMALL_INTEGER,
    VAT_RATE_CHOICES,
    CatalogLevelForm,
    CatalogOfferForm,
    CatalogTypeForm,
)

WORKFLOW_LABELS = {
    CatalogWorkflow.DATE_RANGE: (
        _("Overnight stay"),
        _("The customer chooses arrival and departure dates."),
    ),
    CatalogWorkflow.FULL_DAY_SLOT: (
        _("Full day"),
        _("The customer chooses a day with available places."),
    ),
    CatalogWorkflow.TIMED_SLOT: (
        _("Timed session"),
        _("The customer chooses a specific time on the calendar."),
    ),
    CatalogWorkflow.FLEXIBLE: (
        _("Date to be arranged"),
        _("The team arranges the appointment with the customer."),
    ),
}
SCHEDULED_WORKFLOWS = (CatalogWorkflow.FULL_DAY_SLOT, CatalogWorkflow.TIMED_SLOT)
REVIEW_SALT = "backoffice.guided-service-review"


class GuidedServiceForm(forms.Form):
    workflow = forms.ChoiceField(choices=[(key, item[0]) for key, item in WORKFLOW_LABELS.items()])
    name_pt = forms.CharField(label=_("Name in Portuguese"), max_length=120)
    name_en = forms.CharField(label=_("Name in English (optional)"), max_length=120, required=False)
    level_name = forms.CharField(
        label=_("Service variant (optional)"), max_length=120, required=False
    )
    offer_name = forms.CharField(
        label=_("Price or plan name (optional)"), max_length=180, required=False
    )
    capacity = forms.IntegerField(
        label=_("Places available"), min_value=1, max_value=MAX_SMALL_INTEGER, required=False
    )
    price = forms.DecimalField(
        label=_("Price (EUR, VAT included)"), min_value=0, max_digits=12, decimal_places=2
    )
    vat = forms.ChoiceField(label=_("VAT rate"), choices=VAT_RATE_CHOICES)
    sale_mode = forms.ChoiceField(
        label=_("How can the customer buy it?"), choices=OfferingMode.choices
    )
    pack_uses = forms.IntegerField(
        label=_("Sessions included in the pack"),
        min_value=1,
        max_value=MAX_SMALL_INTEGER,
        required=False,
    )
    pack_validity = forms.IntegerField(
        label=_("Pack validity in days"), min_value=1, max_value=MAX_SMALL_INTEGER, required=False
    )
    weekly_allowance = forms.IntegerField(
        label=_("Uses per week"), min_value=1, max_value=MAX_SMALL_INTEGER, required=False
    )
    frequency = forms.ChoiceField(
        label=_("Billing frequency"),
        choices=[("", _("Choose a billing frequency")), *EasypayFrequency.choices],
        required=False,
    )
    public = forms.ChoiceField(
        label=_("Who can see it?"),
        choices=[("team", _("Team only")), ("public", _("On the website"))],
    )
    add_schedule = forms.BooleanField(label=_("Set a weekly schedule now"), required=False)
    confirm_long_schedule = forms.BooleanField(label=LONG_SCHEDULE_CONFIRMATION, required=False)
    weekdays = forms.MultipleChoiceField(
        label=_("Days of the week"),
        choices=WEEKDAY_CHOICES,
        widget=forms.CheckboxSelectMultiple,
        required=False,
    )
    starts_on = forms.DateField(
        label=_("Start date"), widget=forms.DateInput(attrs={"type": "date"}), required=False
    )
    ends_on = forms.DateField(
        label=_("End date"), widget=forms.DateInput(attrs={"type": "date"}), required=False
    )
    starts_at = forms.TimeField(
        label=_("Start time"),
        widget=forms.TimeInput(format="%H:%M", attrs={"type": "time"}),
        required=False,
    )
    ends_at = forms.TimeField(
        label=_("End time"),
        widget=forms.TimeInput(format="%H:%M", attrs={"type": "time"}),
        required=False,
    )
    trainer = forms.ModelChoiceField(
        label=_("Trainer"),
        queryset=Trainer.objects.none(),
        required=False,
        empty_label=_("Select a trainer"),
    )

    def __init__(self, workflow, *args, **kwargs):
        self.selected_workflow = workflow
        self.scheduled = workflow in SCHEDULED_WORKFLOWS
        self.timed = workflow == CatalogWorkflow.TIMED_SLOT
        super().__init__(*args, **kwargs)
        self.fields["workflow"].widget = forms.HiddenInput()
        today = timezone.localdate()
        self.initial.update(
            {
                "workflow": workflow,
                "public": "team",
                "vat": "NOR",
                "sale_mode": OfferingMode.ONE_OFF,
                "starts_on": today,
                "ends_on": today + timedelta(days=27),
                "starts_at": "09:00",
                "ends_at": "10:00",
            }
        )
        if workflow == CatalogWorkflow.DATE_RANGE:
            self.initial["capacity"] = 1
            self.fields["price"].label = _("Price per night (EUR, VAT included)")
        elif workflow == CatalogWorkflow.FLEXIBLE:
            self.fields.pop("capacity")
        if not self.scheduled:
            self.fields["sale_mode"].choices = [(OfferingMode.ONE_OFF, _("One-off purchase"))]
            for name in (
                "pack_uses",
                "pack_validity",
                "weekly_allowance",
                "frequency",
                "add_schedule",
                "confirm_long_schedule",
                "weekdays",
                "starts_on",
                "ends_on",
                "starts_at",
                "ends_at",
                "trainer",
            ):
                self.fields.pop(name)
        elif self.timed:
            self.fields["trainer"].queryset = Trainer.objects.filter(is_active=True)
        else:
            self.fields.pop("trainer")

    def clean(self):
        data = super().clean()
        if self.selected_workflow != CatalogWorkflow.FLEXIBLE and data.get("capacity") is None:
            self.add_error("capacity", _("Enter the number of available places."))
        mode = data.get("sale_mode")
        match mode:
            case OfferingMode.PACK:
                required = ("pack_uses", "pack_validity")
            case OfferingMode.SUBSCRIPTION:
                required = ("weekly_allowance", "frequency")
            case _:
                required = ()
        for name in ("pack_uses", "pack_validity", "weekly_allowance", "frequency"):
            if name in required:
                if not data.get(name):
                    self.add_error(name, _("This field is required for this sale format."))
            else:
                data.pop(name, None)
        price = data.get("price")
        if (
            self.selected_workflow != CatalogWorkflow.DATE_RANGE
            and data.get("public") == "public"
            and price is not None
            and price < MINIMUM_ONLINE_PAYMENT_EUR
        ):
            self.add_error(
                "price", _("This price is below the minimum accepted for online payment.")
            )
        if data.get("add_schedule"):
            self.validate_schedule(data)
        return data

    def validate_schedule(self, data):
        required = ["weekdays", "starts_on", "ends_on", "starts_at", "ends_at"]
        if self.timed:
            required.append("trainer")
        for name in required:
            if not data.get(name):
                self.add_error(name, _("This field is required for a weekly schedule."))
        start, end = data.get("starts_on"), data.get("ends_on")
        if start and end:
            if start > end:
                self.add_error("ends_on", _("The final date must not be before the first date."))
            elif data.get("weekdays") and not any(
                str((start + timedelta(days=offset)).isoweekday()) in data["weekdays"]
                for offset in range(min(7, (end - start).days + 1))
            ):
                self.add_error("weekdays", _("None of these weekdays occur in the selected dates."))
        starts_at, ends_at = data.get("starts_at"), data.get("ends_at")
        if starts_at and ends_at and ends_at <= starts_at:
            self.add_error("ends_at", _("End time must be after start time."))
        if any(self.has_error(field) for field in required):
            return
        weekdays = [int(day) for day in data["weekdays"]]
        if not require_long_schedule_confirmation(self, start, end, weekdays):
            return
        try:
            validate_weekly_session_times(start, end, weekdays, starts_at, ends_at)
        except ValidationError as exc:
            for field, errors in exc.error_dict.items():
                self.add_error(field.removesuffix("_time"), ValidationError(errors))

    def review_data(self):
        return {key: self.data.getlist(key) for key in self.fields if key in self.data}

    @property
    def initial_offer_name(self):
        return (
            self.cleaned_data["offer_name"]
            or self.cleaned_data["level_name"]
            or self.cleaned_data["name_pt"]
        )


def _save_validated(form, actor):
    if not form.is_valid():
        raise ValidationError([message for errors in form.errors.values() for message in errors])
    form.instance.created_by = actor
    return form.save()


@transaction.atomic
def create_service(form, slug, actor):
    """Reuse the advanced forms and queue the first price for fiscal projection."""
    existing = CatalogType.objects.filter(slug=slug, created_by=actor).first()
    if existing is not None:
        return existing, False

    data = form.cleaned_data
    cancellation = {CatalogWorkflow.DATE_RANGE: 168, CatalogWorkflow.TIMED_SLOT: 48}.get(
        data["workflow"], 24
    )
    name_en = data["name_en"] or data["name_pt"]
    catalog_type = _save_validated(
        CatalogTypeForm(
            {
                "name_pt": data["name_pt"],
                "name_en": name_en,
                "slug": slug,
                "workflow": data["workflow"],
                "default_capacity": data.get("capacity"),
                "default_cancellation_notice_hours": cancellation,
                "is_active": "on",
                "order": 0,
            }
        ),
        actor,
    )
    level = None
    if data["level_name"]:
        level = _save_validated(
            CatalogLevelForm(
                {
                    "name_pt": data["level_name"],
                    "name_en": data["level_name"],
                    "slug": slugify(data["level_name"]) or "variant",
                    "is_active": "on",
                    "order": 0,
                },
                catalog_type=catalog_type,
            ),
            actor,
        )

    offer_name = form.initial_offer_name
    offer_name_en = offer_name if (data["offer_name"] or data["level_name"]) else name_en
    _save_validated(
        CatalogOfferForm(
            {
                "name_pt": offer_name,
                "name_en": offer_name_en,
                "level": level.pk if level else "",
                "toconline_type": CatalogItemType.SERVICE,
                "unit_price_eur": data["price"],
                "tax_code": data["vat"],
                "sale_mode": data["sale_mode"],
                "included_sessions": data.get("pack_uses"),
                "validity_days": data.get("pack_validity"),
                "sessions_per_week": data.get("weekly_allowance"),
                "billing_frequency": data.get("frequency", ""),
                "is_active": "on",
                "is_standalone": "on",
                "is_public": "on" if data["public"] == "public" else "",
                "order": 0,
            },
            catalog_type=catalog_type,
        ),
        actor,
    )

    if data.get("add_schedule"):
        _save_validated(
            SessionSeriesForm(
                {
                    "catalog_type": catalog_type.pk,
                    "title": data["name_pt"],
                    "weekdays": data["weekdays"],
                    "starts_on": data["starts_on"],
                    "ends_on": data["ends_on"],
                    "starts_at_time": data["starts_at"],
                    "ends_at_time": data["ends_at"],
                    "eligible_levels": [level.pk] if level else [],
                    "trainers": [data["trainer"].pk] if data.get("trainer") else [],
                    "skip_closed_days": "on",
                    "is_active": "on",
                    "confirm_long_schedule": data.get("confirm_long_schedule"),
                }
            ),
            actor,
        )
    return catalog_type, True


class CatalogServiceCreateView(StaffRequiredMixin, View):
    template_name = "backoffice/catalog_service_create.html"

    def get(self, request):
        workflow = request.GET.get("workflow")
        form = GuidedServiceForm(workflow) if workflow in WORKFLOW_LABELS else None
        return self.editor(form)

    def post(self, request):
        action = request.POST.get("action")
        payload = request.POST
        confirmation = None
        if action in ("edit", "save"):
            try:
                confirmation = signing.loads(
                    payload.get("review", ""), salt=REVIEW_SALT, max_age=3600
                )
            except signing.BadSignature:
                messages.error(request, _("Review the service again before creating it."))
                return redirect("backoffice:catalog_service_create")
            if confirmation["actor"] != request.user.pk:
                return redirect("backoffice:catalog_service_create")
            payload = QueryDict(mutable=True)
            for key, values in confirmation["data"].items():
                payload.setlist(key, values)

        workflow = payload.get("workflow")
        if workflow not in WORKFLOW_LABELS:
            return self.get(request)
        form = GuidedServiceForm(workflow, payload)
        if not form.is_valid():
            return self.editor(form)
        if action == "review":
            prefix = slugify(form.cleaned_data["name_pt"])[:125] or "service"
            slug = f"{prefix}-{uuid4().hex[:12]}"
            review = signing.dumps(
                {"data": form.review_data(), "actor": request.user.pk, "slug": slug},
                salt=REVIEW_SALT,
                compress=True,
            )
            return self.editor(form, review)
        if action == "save":
            slug = confirmation["slug"]
            try:
                service, created = create_service(form, slug, request.user)
            except IntegrityError:
                service = CatalogType.objects.filter(slug=slug, created_by=request.user).first()
                if service is None:
                    form.add_error(
                        None,
                        _("The service could not be created. Check the details and try again."),
                    )
                    return self.editor(form)
                created = False
            except ValidationError:
                form.add_error(
                    None, _("The service could not be created. Check the details and try again.")
                )
                return self.editor(form)
            if created:
                messages.success(request, _("Service and first price created."))
            return redirect("backoffice:catalog_type_detail", pk=service.pk)
        return self.editor(form)

    def editor(self, form=None, review=""):
        context = {
            "form": form,
            "review": review,
            "workflows": WORKFLOW_LABELS,
            "catalog_url": reverse("backoffice:catalog"),
        }
        if form:
            context["workflow"] = WORKFLOW_LABELS[form.selected_workflow]
        if review:
            data = form.cleaned_data
            context.update(
                sale_mode_label=dict(OfferingMode.choices)[data["sale_mode"]],
                frequency_label=dict(EasypayFrequency.choices).get(data.get("frequency")),
                vat_label=dict(VAT_RATE_CHOICES)[data["vat"]],
                weekday_labels=[
                    str(label)
                    for value, label in WEEKDAY_CHOICES
                    if str(value) in data.get("weekdays", [])
                ],
            )
        return render(self.request, self.template_name, context)
