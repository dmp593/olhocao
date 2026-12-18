from urllib.parse import urlparse

from django import forms
from django.contrib.auth import get_user_model
from django.core.validators import MinLengthValidator
from django.db import transaction
from django.db.models import Q
from django.forms import inlineformset_factory
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from accounts.forms import BillingPhoneField, TaxNumberField
from accounts.models import CustomerProfile
from accounts.services.emails import available_email, lock_available_email
from activities.models import (
    RESERVED_PLACE_STATUSES,
    ActivitySession,
    EntitlementStatus,
    ReservationStatus,
    ServiceFulfilment,
    ServiceFulfilmentStatus,
    Trainer,
)
from activities.services.calendar import (
    closure_reason,
    lock_session_trainers,
    trainers_have_conflict,
)
from activities.services.reservation_schedule import validate_reserved_session_move
from backoffice.schedule_widgets import ScheduleCheckboxes, ScheduleLevelCheckboxes
from catalog.models import AddOnAvailability, CatalogLevel, CatalogType, CatalogWorkflow
from frontoffice.models import (
    ContactSubject,
    HomeSlide,
    HomeSlideKind,
    Partner,
    ServiceHighlight,
    SiteSettings,
    SocialLink,
    TeamMember,
    Testimonial,
)
from hotel.models import (
    BookingDocumentStatus,
    BookingService,
    BookingStatus,
    CatalogBookingKind,
    CatalogItem,
    CatalogItemOrigin,
    PaymentStatus,
)
from olhocao.public_image_fields import FrontofficePublicImageField

from .translation import LegalDocument, LegalDocumentSection, LegalDocumentSectionLineItem


class CustomerInvitationForm(forms.Form):
    first_name = forms.CharField(max_length=50, label=_("First name"))
    last_name = forms.CharField(max_length=50, label=_("Last name"))
    email = forms.EmailField(max_length=254, label=_("Email address"))
    username = forms.CharField(
        max_length=150,
        label=_("Username"),
        help_text=_("The invitation email tells the customer which username to use."),
    )
    phone = BillingPhoneField(
        label=_("Phone number"),
        widget=forms.TextInput(attrs={"autocomplete": "off", "inputmode": "tel"}),
    )
    vat = TaxNumberField(label=_("VAT number"))

    def clean_email(self):
        return available_email(self.cleaned_data["email"])

    def clean_username(self):
        username = self.cleaned_data["username"].strip()
        User = get_user_model()
        if User.objects.filter(username__iexact=username).exists():
            raise forms.ValidationError(_("A user with this username already exists."))
        return username

    @transaction.atomic
    def save(self):
        User = get_user_model()
        user = User(
            username=self.cleaned_data["username"],
            first_name=self.cleaned_data["first_name"].strip(),
            last_name=self.cleaned_data["last_name"].strip(),
            email=lock_available_email(self.cleaned_data["email"]),
            is_active=True,
        )
        user.set_unusable_password()
        user.save()
        CustomerProfile.objects.create(
            user=user,
            billing_phone=self.cleaned_data["phone"],
            tax_number=self.cleaned_data["vat"],
        )
        return user


class ContactRequestFilterForm(forms.Form):
    q = forms.CharField(label=_("Search contact requests"), max_length=128, required=False)
    status = forms.ChoiceField(
        label=_("State"),
        choices=(("", _("All requests")), ("unread", _("Unread")), ("read", _("Read"))),
        required=False,
    )
    subject = forms.ModelChoiceField(
        label=_("Subject"),
        queryset=ContactSubject.objects.order_by("order", "id"),
        empty_label=_("All subjects"),
        required=False,
    )


class CustomerListFilterForm(forms.Form):
    q = forms.CharField(
        required=False,
        label=_("Search customers or dogs"),
        widget=forms.TextInput(attrs={"placeholder": _("Name, dog, email or VAT")}),
    )
    status = forms.ChoiceField(
        required=False,
        label=_("Account status"),
        choices=(
            ("", _("All customer accounts")),
            ("active", _("Active")),
            ("inactive", _("Inactive")),
            ("invited", _("Invitation pending")),
            ("sync_failed", _("TOConline synchronization failed")),
        ),
    )


class BookingStayFilterForm(forms.Form):
    DATE_MODE_CHOICES = (
        ("overlap", _("Staying during period")),
        ("checkin", _("Check-in during period")),
        ("checkout", _("Check-out during period")),
    )
    MEDICAL_CHOICES = (
        ("", _("Any care profile")),
        ("medication", _("Medication")),
        ("allergies", _("Allergies")),
        ("notes", _("Special notes")),
    )

    q = forms.CharField(
        required=False,
        label=_("Find a booking"),
        widget=forms.TextInput(attrs={"placeholder": _("Booking no., dog or customer")}),
    )
    start_date = forms.DateField(
        required=False,
        label=_("From"),
        widget=forms.DateInput(attrs={"type": "date"}),
    )
    end_date = forms.DateField(
        required=False,
        label=_("To"),
        widget=forms.DateInput(attrs={"type": "date"}),
    )
    date_mode = forms.ChoiceField(
        required=False,
        choices=DATE_MODE_CHOICES,
        label=_("Date meaning"),
    )
    booking_status = forms.ChoiceField(
        required=False,
        choices=(("", _("Any booking status")), *BookingStatus.choices),
        label=_("Booking status"),
    )
    payment_status = forms.ChoiceField(
        required=False,
        choices=(("", _("Any payment status")), *PaymentStatus.choices),
        label=_("Payment status"),
    )
    document_status = forms.ChoiceField(
        required=False,
        choices=(("", _("Any TOConline status")), *BookingDocumentStatus.choices),
        label=_("TOConline document"),
    )
    medical = forms.ChoiceField(
        required=False,
        choices=MEDICAL_CHOICES,
        label=_("Care priority"),
    )
    accommodation = forms.ModelChoiceField(
        required=False,
        queryset=CatalogItem.objects.none(),
        label=_("Accommodation"),
        empty_label=_("All accommodation types"),
    )
    extra = forms.ModelChoiceField(
        required=False,
        queryset=CatalogItem.objects.none(),
        label=_("Extra service"),
        empty_label=_("All extra services"),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        available = CatalogItem.objects.filter(is_active=True).filter(
            Q(origin=CatalogItemOrigin.WEBSITE)
            | Q(remote_deleted_at__isnull=True, toconline_id__isnull=False)
        )
        self.fields["accommodation"].queryset = available.filter(
            booking_kind=CatalogBookingKind.STAY
        )
        # Booking lines are historical and may reference an archived fiscal version.
        booked_extras = BookingService.objects.values("catalog_item_id")
        hotel_extras = AddOnAvailability.objects.filter(
            target_type__workflow=CatalogWorkflow.DATE_RANGE,
            is_active=True,
        ).values("add_on__catalog_item_id")
        self.fields["extra"].queryset = CatalogItem.objects.filter(
            Q(pk__in=booked_extras)
            | Q(pk__in=available.filter(booking_kind=CatalogBookingKind.EXTRA))
            | Q(pk__in=available.filter(pk__in=hotel_extras)),
        )

    def clean(self):
        cleaned_data = super().clean()
        start_date = cleaned_data.get("start_date")
        end_date = cleaned_data.get("end_date")
        if start_date and end_date and start_date > end_date:
            self.add_error("end_date", _("The end date must not be before the start date."))
        return cleaned_data


class ActivityReservationFilterForm(forms.Form):
    q = forms.CharField(
        required=False,
        label=_("Customer or dog"),
        widget=forms.TextInput(attrs={"placeholder": _("Name, email or dog")}),
    )
    start_date = forms.DateField(
        required=False,
        label=_("From"),
        widget=forms.DateInput(attrs={"type": "date"}),
    )
    end_date = forms.DateField(
        required=False,
        label=_("To"),
        widget=forms.DateInput(attrs={"type": "date"}),
    )
    catalog_type = forms.ModelChoiceField(
        required=False,
        queryset=CatalogType.objects.none(),
        empty_label=_("All activities"),
        label=_("Activity"),
    )
    status = forms.ChoiceField(
        required=False,
        choices=(("", _("All statuses")), *ReservationStatus.choices),
        label=_("Reservation status"),
    )
    medical_priority = forms.BooleanField(required=False, label=_("Medication or allergies"))

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["catalog_type"].queryset = CatalogType.objects.filter(
            is_active=True,
        ).exclude(workflow=CatalogWorkflow.DATE_RANGE)

    def clean(self):
        cleaned_data = super().clean()
        start_date = cleaned_data.get("start_date")
        end_date = cleaned_data.get("end_date")
        if start_date and end_date and start_date > end_date:
            self.add_error("end_date", _("The end date must not be before the start date."))
        return cleaned_data


class SubscriptionFilterForm(forms.Form):
    q = forms.CharField(
        required=False,
        label=_("Customer or dog"),
        widget=forms.TextInput(attrs={"placeholder": _("Name, email or dog")}),
    )
    catalog_type = forms.ModelChoiceField(
        required=False,
        queryset=CatalogType.objects.none(),
        empty_label=_("All activities"),
        label=_("Activity"),
    )
    catalog_level = forms.ModelChoiceField(
        required=False,
        queryset=CatalogLevel.objects.none(),
        empty_label=_("All levels"),
        label=_("Level"),
    )
    status = forms.ChoiceField(
        required=False,
        choices=(("", _("All statuses")), *EntitlementStatus.choices),
        label=_("Subscription status"),
    )
    start_date = forms.DateField(
        required=False,
        label=_("Capacity from"),
        widget=forms.DateInput(attrs={"type": "date"}),
    )
    end_date = forms.DateField(
        required=False,
        label=_("Capacity to"),
        widget=forms.DateInput(attrs={"type": "date"}),
    )
    medical_priority = forms.BooleanField(required=False, label=_("Medication or allergies"))

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        types = CatalogType.objects.filter(
            workflow__in=(CatalogWorkflow.FULL_DAY_SLOT, CatalogWorkflow.TIMED_SLOT),
            is_active=True,
        )
        self.fields["catalog_type"].queryset = types
        self.fields["catalog_level"].queryset = CatalogLevel.objects.filter(
            catalog_type__in=types,
            is_active=True,
        ).select_related("catalog_type")

    def clean(self):
        cleaned_data = super().clean()
        start_date = cleaned_data.get("start_date")
        end_date = cleaned_data.get("end_date")
        if start_date and end_date and start_date > end_date:
            self.add_error("end_date", _("The end date must not be before the start date."))
        return cleaned_data


class SubscriptionManagementForm(forms.Form):
    SUSPEND = "suspend"
    RESUME = "resume"
    CANCEL_AT_PERIOD_END = "cancel_at_period_end"
    TERMINATE = "terminate"
    BLOCK_ACCESS = "block_access"
    RESTORE_ACCESS = "restore_access"
    SYNCHRONIZE = "synchronize"
    RETRY_DOCUMENTS = "retry_documents"

    ACTION_CHOICES = (
        (SUSPEND, _("Suspend subscription")),
        (RESUME, _("Resume subscription")),
        (CANCEL_AT_PERIOD_END, _("Cancel at period end")),
        (TERMINATE, _("Terminate immediately")),
        (BLOCK_ACCESS, _("Block operational access")),
        (RESTORE_ACCESS, _("Restore operational access")),
        (SYNCHRONIZE, _("Synchronize with Easypay")),
        (RETRY_DOCUMENTS, _("Retry missing documents")),
    )

    SELECT_ACTION = _("Choose an action")
    CHOOSE_ACTION_HELP = _("Review what the action changes before applying it.")
    ACTION_HELP = {
        SUSPEND: _(
            "Once Easypay confirms, recurring charges pause and existing bookings go on hold. "
            "The customer cannot make new bookings on this subscription."
        ),
        RESUME: _(
            "Schedules the next charge. After Easypay confirms payment, access resumes "
            "if there is no separate access block."
        ),
        CANCEL_AT_PERIOD_END: _(
            "Stops automatic renewal once Easypay confirms. The customer can use any "
            "remaining paid time if access is available. Existing bookings are kept."
        ),
        TERMINATE: _(
            "You will review the affected bookings first. After Easypay confirms termination, "
            "recurring charges and access end and future bookings are cancelled."
        ),
        BLOCK_ACCESS: _(
            "Prevents new bookings and puts existing bookings on hold. "
            "Recurring charges continue according to the subscription state."
        ),
        RESTORE_ACCESS: _(
            "Removes the access block. The subscription must still allow access for "
            "the customer to book or attend. Billing follows the subscription state."
        ),
        SYNCHRONIZE: _(
            "Checks the status in Easypay and can complete a pending subscription change."
        ),
        RETRY_DOCUMENTS: _(
            "Retries issuing missing receipts in TOConline for payments already confirmed."
        ),
    }

    action = forms.ChoiceField(
        choices=(("", SELECT_ACTION), *ACTION_CHOICES),
        label=_("Administrative action"),
        help_text=CHOOSE_ACTION_HELP,
        error_messages={
            "required": _("Choose an action for this subscription."),
            "invalid_choice": _("This action is no longer available for this subscription."),
        },
    )
    reason = forms.CharField(
        max_length=500,
        label=_("Reason"),
        widget=forms.Textarea(attrs={"rows": 3}),
        help_text=_("The reason is saved in the history."),
        error_messages={"required": _("Enter a reason for this action.")},
    )
    resume_at = forms.DateTimeField(
        required=False,
        label=_("Next charge date"),
        help_text=_("Fill this in only when resuming the subscription."),
        error_messages={"invalid": _("Enter a valid date and time for the next charge.")},
        widget=forms.DateTimeInput(
            format="%Y-%m-%dT%H:%M",
            attrs={"type": "datetime-local"},
        ),
    )

    def __init__(self, *args, entitlement=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.action_help = self.ACTION_HELP.copy()
        if entitlement is None:
            return

        allowed_actions = []
        pending_provider_change = hasattr(entitlement, "provider_operation")
        if not pending_provider_change:
            if entitlement.status in {EntitlementStatus.ACTIVE, EntitlementStatus.PAST_DUE}:
                allowed_actions.extend((self.SUSPEND, self.CANCEL_AT_PERIOD_END, self.TERMINATE))
            elif entitlement.status == EntitlementStatus.CANCEL_AT_PERIOD_END:
                allowed_actions.append(self.TERMINATE)
            elif entitlement.status == EntitlementStatus.SUSPENDED:
                billing_action = self.SUSPEND if entitlement.resume_scheduled_at else self.RESUME
                allowed_actions.extend((billing_action, self.CANCEL_AT_PERIOD_END, self.TERMINATE))
            elif entitlement.status == EntitlementStatus.PENDING:
                allowed_actions.append(self.TERMINATE)

        allowed_actions.append(
            self.RESTORE_ACCESS if entitlement.access_blocked_at else self.BLOCK_ACCESS
        )
        if entitlement.provider_subscription_id or pending_provider_change:
            allowed_actions.append(self.SYNCHRONIZE)
        allowed_actions.append(self.RETRY_DOCUMENTS)
        choices = [
            (action, label) for action, label in self.ACTION_CHOICES if action in allowed_actions
        ]
        if self.SUSPEND in allowed_actions and entitlement.resume_scheduled_at:
            choices = [
                (action, _("Cancel scheduled resume") if action == self.SUSPEND else label)
                for action, label in choices
            ]
            self.action_help[self.SUSPEND] = _(
                "Cancels the scheduled charge once Easypay confirms. "
                "Access stays suspended and existing bookings stay on hold."
            )
        self.fields["action"].choices = [("", self.SELECT_ACTION), *choices]

    @property
    def action_help_options(self):
        return [
            (action, label, self.action_help[action])
            for action, label in self.fields["action"].choices
            if action
        ]

    @property
    def selected_action_help(self):
        selected = self["action"].value()
        return next(
            (
                help_text
                for action, _label, help_text in self.action_help_options
                if action == selected
            ),
            self.CHOOSE_ACTION_HELP,
        )

    @property
    def resume_available(self):
        return any(action == self.RESUME for action, _label in self.fields["action"].choices)

    def clean(self):
        cleaned_data = super().clean()
        if cleaned_data.get("action") == self.RESUME:
            resume_at = cleaned_data.get("resume_at")
            if resume_at is None and not self.has_error("resume_at"):
                self.add_error("resume_at", _("Choose the next charge date."))
            elif resume_at and resume_at <= timezone.now():
                self.add_error("resume_at", _("The next charge date must be in the future."))
        return cleaned_data


class SubscriptionRefundForm(forms.Form):
    amount = forms.DecimalField(
        min_value=0.01,
        max_digits=12,
        decimal_places=2,
        label=_("Refund amount"),
    )
    reason = forms.CharField(
        max_length=500,
        label=_("Reason"),
        widget=forms.Textarea(attrs={"rows": 3}),
        help_text=_("Required for the immutable financial audit trail."),
    )


class EntitlementRefundForm(SubscriptionRefundForm):
    request_token = forms.UUIDField(widget=forms.HiddenInput)
    review_signature = forms.RegexField(
        r"\A[0-9a-f]{64}\Z", required=False, widget=forms.HiddenInput
    )
    revoke_remaining_access = forms.BooleanField(
        required=False,
        label=_("Revoke remaining unused access"),
        help_text=_(
            "Cancel future session reservations and open service requests and remove "
            "remaining credits after the refund is confirmed."
        ),
    )

    def clean_reason(self):
        return self.cleaned_data["reason"].replace("\r\n", "\n").replace("\r", "\n")


class EntitlementAccessForm(forms.Form):
    BLOCK = "block"
    RESTORE = "restore"

    action = forms.ChoiceField(
        choices=((BLOCK, _("Block access")), (RESTORE, _("Restore access"))),
        widget=forms.HiddenInput,
    )
    reason = forms.CharField(
        max_length=500,
        label=_("Reason"),
        help_text=_("Required for the immutable audit trail."),
    )


class ActivitySessionForm(forms.ModelForm):
    edit_revision = forms.RegexField(r"\A[0-9a-f]{64}\Z", max_length=64, widget=forms.HiddenInput)
    override_operational_rules = forms.BooleanField(
        required=False,
        label=_("Override closure or trainer conflict"),
        help_text=_(
            "Use only for an intentional management exception. The reason is permanently audited."
        ),
    )
    override_reason = forms.CharField(
        required=False,
        max_length=500,
        validators=(MinLengthValidator(5),),
        label=_("Override reason"),
        widget=forms.Textarea(attrs={"rows": 2}),
    )

    class Meta:
        model = ActivitySession
        fields = (
            "title",
            "catalog_type",
            "eligible_levels",
            "trainers",
            "starts_at",
            "ends_at",
            "capacity",
            "notes",
        )
        labels = {
            "title": _("Session name"),
            "catalog_type": _("Activity"),
            "eligible_levels": _("Who can book"),
            "trainers": _("Trainers"),
            "starts_at": _("Start"),
            "ends_at": _("End"),
            "capacity": _("Maximum number of dogs"),
            "notes": _("Internal notes"),
        }
        help_texts = {
            "capacity": _("Maximum number of dogs that can attend this session."),
            "eligible_levels": _(
                "Leave empty so every level of this activity can book, or select specific levels."
            ),
            "trainers": _("Timed training sessions require at least one trainer."),
            "notes": _("Optional information for the team. Customers do not see these notes."),
        }
        widgets = {
            "eligible_levels": ScheduleLevelCheckboxes(attrs={"class": "ui-checkbox"}),
            "trainers": ScheduleCheckboxes(attrs={"class": "ui-checkbox"}),
            "starts_at": forms.DateTimeInput(
                format="%Y-%m-%dT%H:%M",
                attrs={"type": "datetime-local"},
            ),
            "ends_at": forms.DateTimeInput(
                format="%Y-%m-%dT%H:%M",
                attrs={"type": "datetime-local"},
            ),
            "notes": forms.Textarea(attrs={"rows": 4}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if not self.instance.pk:
            self.fields.pop("edit_revision")
        self.original_series_id = self.instance.source_series_id
        self.original_trainer_ids = (
            set(self.instance.trainers.values_list("pk", flat=True)) if self.instance.pk else set()
        )
        scheduled_types = CatalogType.objects.filter(
            workflow__in=(CatalogWorkflow.FULL_DAY_SLOT, CatalogWorkflow.TIMED_SLOT),
            is_active=True,
        )
        self.fields["catalog_type"].queryset = scheduled_types
        self.fields["eligible_levels"].queryset = (
            CatalogLevel.objects.filter(catalog_type__in=scheduled_types, is_active=True)
            .select_related("catalog_type")
            .order_by("catalog_type__order", "catalog_type__name", "order", "name", "pk")
        )
        self.fields["trainers"].queryset = Trainer.objects.filter(is_active=True)
        if self.instance.pk and self.instance.is_cancelled:
            for field in self.fields.values():
                field.disabled = True

    def clean_starts_at(self):
        starts_at = self.cleaned_data["starts_at"]
        if starts_at <= timezone.now():
            raise forms.ValidationError(_("The session must start in the future."))
        return starts_at

    def clean(self):
        cleaned_data = super().clean()
        if self.instance.pk and self.instance.is_cancelled:
            raise forms.ValidationError(_("A cancelled session cannot be changed."))
        catalog_type = cleaned_data.get("catalog_type")
        levels = cleaned_data.get("eligible_levels")
        trainers = cleaned_data.get("trainers")
        starts_at = cleaned_data.get("starts_at")
        ends_at = cleaned_data.get("ends_at")
        override = cleaned_data.get("override_operational_rules")
        override_reason = str(cleaned_data.get("override_reason") or "").strip()
        if catalog_type and levels:
            invalid_levels = levels.exclude(catalog_type=catalog_type)
            if invalid_levels.exists():
                self.add_error(
                    "eligible_levels",
                    _("Every selected level must belong to the chosen activity."),
                )
        self._validate_existing_reservations(
            self.instance,
            catalog_type=catalog_type,
            levels=levels,
            capacity=cleaned_data.get("capacity"),
        )
        self._validate_series_slot(self.instance, starts_at)
        if catalog_type and catalog_type.workflow == CatalogWorkflow.TIMED_SLOT and not trainers:
            self.add_error("trainers", _("Choose at least one trainer."))
        operational_conflicts = []
        if catalog_type and starts_at and ends_at:
            closed_message = closure_reason(catalog_type, starts_at, ends_at)
            if closed_message:
                operational_conflicts.append(
                    _("The centre is closed for this service: %(reason)s")
                    % {"reason": closed_message}
                )
            if trainer_conflict := self._trainer_conflict(trainers, starts_at, ends_at):
                operational_conflicts.append(trainer_conflict)
        if operational_conflicts and not override:
            self.add_error(
                "override_operational_rules",
                _("Resolve the conflict or explicitly authorize an override."),
            )
            for conflict in operational_conflicts:
                self.add_error(None, conflict)
        if override and not override_reason:
            self.add_error("override_reason", _("Explain why this exception is authorized."))
        cleaned_data["operational_conflicts"] = operational_conflicts
        return cleaned_data

    def lock_and_check_trainers(self):
        data = self.cleaned_data
        trainer_ids = {trainer.pk for trainer in data["trainers"]}
        locked_trainers = lock_session_trainers(trainer_ids | self.original_trainer_ids)
        trainers = [trainer for trainer in locked_trainers if trainer.pk in trainer_ids]
        conflict = self._trainer_conflict(
            trainers, data["starts_at"], data["ends_at"], current=True
        )
        if not conflict:
            return True
        if data["override_operational_rules"]:
            if conflict not in data["operational_conflicts"]:
                data["operational_conflicts"].append(conflict)
            return True
        self.add_error(
            "override_operational_rules",
            _("Resolve the conflict or explicitly authorize an override."),
        )
        self.add_error(None, conflict)
        return False

    def validate_locked_session(self, session):
        if session.is_cancelled:
            self.add_error(None, _("A cancelled session cannot be changed."))
            return False
        data = self.cleaned_data
        catalog_type, starts_at, ends_at = data["catalog_type"], data["starts_at"], data["ends_at"]
        if starts_at <= timezone.now():
            self.add_error("starts_at", _("The session must start in the future."))
            return False
        if session.source_series_id and session.source_series.catalog_type_id != catalog_type.pk:
            self.add_error("catalog_type", _("The schedule rule belongs to another catalog type."))
        self._validate_series_slot(session, starts_at)
        self._validate_existing_reservations(
            session,
            catalog_type=catalog_type,
            levels=data["eligible_levels"],
            capacity=data["capacity"],
        )
        if self.errors:
            return False

        if session.starts_at.replace(second=0, microsecond=0) == starts_at:
            starts_at = data["starts_at"] = session.starts_at
        if session.ends_at.replace(second=0, microsecond=0) == ends_at:
            ends_at = data["ends_at"] = session.ends_at
        if (starts_at, ends_at) != (session.starts_at, session.ends_at):
            if error := validate_reserved_session_move(
                session, starts_at=starts_at, ends_at=ends_at
            ):
                self.add_error("starts_at", error)
        return not self.errors

    def _update_errors(self, errors):
        if hasattr(errors, "error_dict") and "source_series" in errors.error_dict:
            error_dict = errors.error_dict.copy()
            error_dict.setdefault("catalog_type", []).extend(error_dict.pop("source_series"))
            errors = forms.ValidationError(error_dict)
        super()._update_errors(errors)

    def _validate_series_slot(self, session, starts_at):
        if (
            session.source_series_id
            and starts_at
            and ActivitySession.objects.filter(
                source_series_id=session.source_series_id, starts_at=starts_at
            )
            .exclude(pk=session.pk)
            .exists()
        ):
            self.add_error(
                "starts_at", _("Another session in this series already starts at that time.")
            )

    def _trainer_conflict(self, trainers, starts_at, ends_at, *, current=False):
        if trainers and trainers_have_conflict(
            trainers, starts_at, ends_at, exclude_session_id=self.instance.pk, current=current
        ):
            return _("One or more selected trainers already have an overlapping session.")
        return None

    def _validate_existing_reservations(self, session, *, catalog_type, levels, capacity):
        """Do not silently invalidate places already promised to customers."""

        if not session.pk:
            return
        reservations = session.reservations.filter(
            status__in=RESERVED_PLACE_STATUSES,
        )
        reserved_count = reservations.count()
        if not reserved_count:
            return
        if capacity is not None and capacity < reserved_count:
            self.add_error(
                "capacity",
                _(
                    "This session already has %(count)s reserved places. "
                    "Cancel or move reservations before reducing its capacity."
                )
                % {"count": reserved_count},
            )
        if catalog_type and catalog_type.pk != session.catalog_type_id:
            self.add_error(
                "catalog_type",
                _(
                    "The activity cannot be changed while the session has reservations. "
                    "Cancel or move those reservations first."
                ),
            )
        if not levels:
            return
        selected_level_ids = {level.pk for level in levels}
        reserved_level_ids = set(
            reservations.values_list(
                "entitlement__catalog_level_reference",
                flat=True,
            )
        )
        if None in reserved_level_ids or not reserved_level_ids.issubset(selected_level_ids):
            self.add_error(
                "eligible_levels",
                _(
                    "The selected access levels exclude one or more existing reservations. "
                    "Cancel or move those reservations first."
                ),
            )


class ActivitySessionCancellationForm(forms.Form):
    reason = forms.CharField(
        max_length=500,
        validators=(MinLengthValidator(5),),
        label=_("Cancellation reason"),
        help_text=_(
            "This reason is emailed to affected customers and kept in the operational audit "
            "history."
        ),
        widget=forms.Textarea(attrs={"class": "ui-field", "rows": 3}),
    )


class ActivityReservationCancellationForm(forms.Form):
    reason = forms.CharField(
        max_length=500,
        validators=(MinLengthValidator(5),),
        label=_("Cancellation reason"),
        help_text=_("Required for the permanent customer-care history."),
        widget=forms.Textarea(attrs={"rows": 3}),
    )
    restore_entitlement = forms.BooleanField(
        required=False,
        initial=True,
        label=_("Return this use to the customer"),
        help_text=_(
            "When the normal deadline has passed, return the pack credit or weekly use "
            "as a management exception."
        ),
    )


class ServiceFulfilmentManagementForm(forms.Form):
    SCHEDULE = "schedule"
    COMPLETE = "complete"
    CANCEL = "cancel"

    ACTION_CHOICES = (
        (SCHEDULE, _("Schedule or reschedule")),
        (COMPLETE, _("Mark as completed")),
        (CANCEL, _("Cancel service")),
    )

    action = forms.ChoiceField(choices=ACTION_CHOICES, label=_("Action"))
    starts_at = forms.DateTimeField(
        required=False,
        label=_("Appointment start"),
        widget=forms.DateTimeInput(
            format="%Y-%m-%dT%H:%M",
            attrs={"type": "datetime-local"},
        ),
    )
    ends_at = forms.DateTimeField(
        required=False,
        label=_("Appointment end"),
        widget=forms.DateTimeInput(
            format="%Y-%m-%dT%H:%M",
            attrs={"type": "datetime-local"},
        ),
    )
    reason = forms.CharField(
        max_length=500,
        label=_("Reason"),
        widget=forms.Textarea(attrs={"rows": 3}),
        help_text=_("Explain the change. The reason is saved in the history."),
    )
    internal_notes = forms.CharField(
        required=False,
        label=_("Internal notes"),
        widget=forms.Textarea(attrs={"rows": 3}),
    )
    override_policy = forms.BooleanField(
        required=False,
        label=_("Override closure or cancellation policy"),
        help_text=_("Use only when the team has approved an exception. The reason is recorded."),
    )

    def __init__(self, *args, fulfilment: ServiceFulfilment, **kwargs):
        self.fulfilment = fulfilment
        super().__init__(*args, **kwargs)
        if fulfilment.status == ServiceFulfilmentStatus.REQUESTED:
            allowed = {self.SCHEDULE, self.COMPLETE, self.CANCEL}
        elif fulfilment.status == ServiceFulfilmentStatus.SCHEDULED:
            allowed = {self.SCHEDULE, self.COMPLETE, self.CANCEL}
            self.initial.update(
                starts_at=fulfilment.scheduled_starts_at,
                ends_at=fulfilment.scheduled_ends_at,
            )
        else:
            allowed = set()
        self.fields["action"].choices = [
            choice for choice in self.ACTION_CHOICES if choice[0] in allowed
        ]

    def clean(self):
        cleaned_data = super().clean()
        if cleaned_data.get("action") == self.SCHEDULE:
            starts_at = cleaned_data.get("starts_at")
            ends_at = cleaned_data.get("ends_at")
            if starts_at is None:
                self.add_error("starts_at", _("Choose the appointment start."))
            if ends_at and starts_at and ends_at <= starts_at:
                self.add_error("ends_at", _("The appointment end must be after its start."))
        return cleaned_data


class LegalDocumentForm(forms.ModelForm):
    class Meta:
        model = LegalDocument
        fields = ["doc_type", "name_pt", "name_en", "heading_pt", "heading_en", "effective_date"]
        labels = {
            "name_pt": _("Name in Portuguese"),
            "name_en": _("Name in English"),
            "heading_pt": _("Introduction in Portuguese"),
            "heading_en": _("Introduction in English"),
        }
        help_texts = {"heading_pt": "", "heading_en": ""}
        widgets = {
            "effective_date": forms.DateInput(
                format="%Y-%m-%d",
                attrs={
                    "type": "date",
                    "class": (
                        "block w-full px-4 py-3 border border-primary-200 "
                        "rounded-lg focus:ring-2 focus:ring-accent-500 "
                        "focus:border-transparent font-sans bg-white"
                    ),
                },
            ),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["doc_type"].choices = (
            ("", _("Choose a document type")),
            *LegalDocument.DocumentType.choices,
        )


class LegalDocumentSectionForm(forms.ModelForm):
    class Meta:
        model = LegalDocumentSection
        fields = ["title_pt", "title_en", "order"]
        labels = {"title_pt": _("Title in Portuguese"), "title_en": _("Title in English")}
        help_texts = {"title_pt": "", "title_en": ""}
        widgets = {"order": forms.HiddenInput()}


class LegalDocumentSectionLineItemForm(forms.ModelForm):
    class Meta:
        model = LegalDocumentSectionLineItem
        fields = ["text_pt", "text_en", "order"]
        labels = {"text_pt": _("Clause in Portuguese"), "text_en": _("Clause in English")}
        help_texts = {"text_pt": "", "text_en": ""}
        widgets = {
            "text_pt": forms.Textarea(
                attrs={
                    "rows": 3,
                }
            ),
            "text_en": forms.Textarea(
                attrs={
                    "rows": 3,
                }
            ),
            "order": forms.HiddenInput(),
        }


def create_lineitem_formset(extra: int = 0, can_delete: bool = True):
    return inlineformset_factory(
        LegalDocumentSection,
        LegalDocumentSectionLineItem,
        form=LegalDocumentSectionLineItemForm,
        extra=extra,
        can_delete=can_delete,
    )


def create_section_formset(extra: int = 0, can_delete: bool = True):
    return inlineformset_factory(
        LegalDocument,
        LegalDocumentSection,
        form=LegalDocumentSectionForm,
        extra=extra,
        can_delete=can_delete,
    )


class LocalizedContentForm(forms.ModelForm):
    """Give both supported languages explicit, predictable labels and requirements."""

    translated_labels = {}
    required_translations = ()

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        language_labels = {"pt": _("Portuguese"), "en": _("English")}
        for field_name, label in self.translated_labels.items():
            for language_code, language_label in language_labels.items():
                translated_name = f"{field_name}_{language_code}"
                if translated_name in self.fields:
                    self.fields[translated_name].label = _("%(field)s (%(language)s)") % {
                        "field": label,
                        "language": language_label,
                    }
                    self.fields[translated_name].required = field_name in self.required_translations


def validate_https_url(url):
    """Keep links published by staff on encrypted public destinations."""

    if urlparse(url).scheme != "https":
        raise forms.ValidationError(_("Use an HTTPS URL."))
    return url


class ManagedImageContentForm(LocalizedContentForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        widget = self.fields["image"].widget
        widget.template_name = "backoffice/widgets/site_image.html"
        widget.clear_checkbox_label = _("Remove uploaded image")
        widget.attrs.update({"data-site-upload": "true", "accept": ".gif,.jpeg,.jpg,.png,.webp"})
        self.fields["image"].help_text = _("Accepted formats: JPEG, PNG, GIF or WebP.")

    def clean(self):
        cleaned_data = super().clean()
        fallback_image = bool(self.instance.pk and self.instance.static_image_path)
        is_being_published = cleaned_data.get("is_active", True)
        if (
            is_being_published
            and not cleaned_data.get("image")
            and not fallback_image
            and "image" not in self.errors
        ):
            self.add_error("image", _("Choose an image before publishing this content."))
        return cleaned_data


class SiteSettingsForm(LocalizedContentForm):
    translated_labels = {
        "weekday_hours": _("Weekday hours"),
        "weekend_hours": _("Weekend and holiday hours"),
        "home_services_eyebrow": _("Services eyebrow"),
        "home_services_title": _("Services title"),
        "home_services_subtitle": _("Services introduction"),
        "home_testimonials_eyebrow": _("Testimonials eyebrow"),
        "home_testimonials_title": _("Testimonials title"),
        "home_testimonials_subtitle": _("Testimonials introduction"),
        "about_eyebrow": _("About eyebrow"),
        "about_title": _("About title"),
        "about_subtitle": _("About introduction"),
        "about_history_title": _("History title"),
        "about_history": _("History"),
        "facility_title": _("Facility title"),
        "facility_description": _("Facility description"),
        "team_title": _("Team title"),
        "team_subtitle": _("Team introduction"),
        "contact_eyebrow": _("Contact eyebrow"),
        "contact_title": _("Contact title"),
        "contact_subtitle": _("Contact introduction"),
        "contact_visit_notice": _("Visit notice"),
        "pricing_eyebrow": _("Pricing eyebrow"),
        "pricing_title": _("Pricing title"),
        "pricing_subtitle": _("Pricing introduction"),
    }
    required_translations = tuple(translated_labels)

    def __init__(self, *args, section_fields=None, **kwargs):
        super().__init__(*args, **kwargs)
        if section_fields is not None:
            self.fields = {name: self.fields[name] for name in section_fields}

    class Meta:
        model = SiteSettings
        labels = {
            "company_name": _("Public business name"),
            "public_email": _("Public email address"),
            "primary_phone": _("Main phone number"),
            "secondary_phone": _("Alternative phone number"),
            "address_line_1": _("Street and number"),
            "address_line_2": _("Postcode and town"),
            "maps_embed_url": _("Google Maps embed URL"),
            "directions_url": _("Directions link"),
        }
        fields = (
            "company_name",
            "public_email",
            "primary_phone",
            "secondary_phone",
            "address_line_1",
            "address_line_2",
            "maps_embed_url",
            "directions_url",
            "weekday_hours_pt",
            "weekday_hours_en",
            "weekend_hours_pt",
            "weekend_hours_en",
            "home_services_eyebrow_pt",
            "home_services_eyebrow_en",
            "home_services_title_pt",
            "home_services_title_en",
            "home_services_subtitle_pt",
            "home_services_subtitle_en",
            "home_testimonials_eyebrow_pt",
            "home_testimonials_eyebrow_en",
            "home_testimonials_title_pt",
            "home_testimonials_title_en",
            "home_testimonials_subtitle_pt",
            "home_testimonials_subtitle_en",
            "about_eyebrow_pt",
            "about_eyebrow_en",
            "about_title_pt",
            "about_title_en",
            "about_subtitle_pt",
            "about_subtitle_en",
            "about_history_title_pt",
            "about_history_title_en",
            "about_history_pt",
            "about_history_en",
            "facility_title_pt",
            "facility_title_en",
            "facility_description_pt",
            "facility_description_en",
            "team_title_pt",
            "team_title_en",
            "team_subtitle_pt",
            "team_subtitle_en",
            "contact_eyebrow_pt",
            "contact_eyebrow_en",
            "contact_title_pt",
            "contact_title_en",
            "contact_subtitle_pt",
            "contact_subtitle_en",
            "contact_visit_notice_pt",
            "contact_visit_notice_en",
            "pricing_eyebrow_pt",
            "pricing_eyebrow_en",
            "pricing_title_pt",
            "pricing_title_en",
            "pricing_subtitle_pt",
            "pricing_subtitle_en",
        )
        widgets = {
            field_name: forms.Textarea(attrs={"rows": 3})
            for field_name in (
                "home_services_subtitle_pt",
                "home_services_subtitle_en",
                "home_testimonials_subtitle_pt",
                "home_testimonials_subtitle_en",
                "about_history_pt",
                "about_history_en",
                "contact_visit_notice_pt",
                "contact_visit_notice_en",
                "pricing_subtitle_pt",
                "pricing_subtitle_en",
            )
        }

    def clean_maps_embed_url(self):
        url = self.cleaned_data["maps_embed_url"]
        parsed = urlparse(url)
        if parsed.scheme != "https" or parsed.hostname not in {
            "google.com",
            "www.google.com",
            "maps.google.com",
        }:
            raise forms.ValidationError(_("Use an HTTPS Google Maps embed URL."))
        return url

    def clean_directions_url(self):
        return validate_https_url(self.cleaned_data["directions_url"])


class HomeSlideForm(ManagedImageContentForm):
    translated_labels = {
        "title": _("Title"),
        "description": _("Description"),
        "cta_text": _("Button text"),
        "image_alt": _("Image description"),
    }
    required_translations = ("title", "description", "image_alt")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["kind"].choices = (
            ("", _("Choose a carousel")),
            *HomeSlideKind.choices,
        )

    class Meta:
        model = HomeSlide
        field_classes = {"image": FrontofficePublicImageField}
        labels = {"kind": _("Carousel"), "cta_destination": _("Button destination")}
        fields = (
            "kind",
            "title_pt",
            "title_en",
            "description_pt",
            "description_en",
            "image",
            "image_alt_pt",
            "image_alt_en",
            "cta_text_pt",
            "cta_text_en",
            "cta_destination",
            "order",
            "is_active",
        )
        widgets = {
            "description_pt": forms.Textarea(attrs={"rows": 4}),
            "description_en": forms.Textarea(attrs={"rows": 4}),
        }

    def clean(self):
        cleaned_data = super().clean()
        has_destination = bool(cleaned_data.get("cta_destination"))
        has_any_label = bool(cleaned_data.get("cta_text_pt") or cleaned_data.get("cta_text_en"))
        if has_destination and not all(
            (cleaned_data.get("cta_text_pt"), cleaned_data.get("cta_text_en"))
        ):
            self.add_error("cta_text_pt", _("Add button text in both languages."))
        elif has_any_label and not has_destination:
            self.add_error("cta_destination", _("Choose where this button should lead."))
        is_active_hero = cleaned_data.get("kind") == HomeSlideKind.HERO and cleaned_data.get(
            "is_active"
        )
        another_active_hero_exists = (
            HomeSlide.objects.filter(kind=HomeSlideKind.HERO, is_active=True)
            .exclude(pk=self.instance.pk)
            .exists()
        )
        if not is_active_hero and not another_active_hero_exists:
            self.add_error(
                "is_active",
                _("Publish at least one main carousel slide so the homepage has a heading."),
            )
        return cleaned_data


class ServiceHighlightForm(LocalizedContentForm):
    translated_labels = {
        "title": _("Title"),
        "description": _("Description"),
        "features": _("Features, one per line"),
        "action_text": _("Button text"),
    }
    required_translations = tuple(translated_labels)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["icon"].choices = (
            ("", _("Choose an icon")),
            *ServiceHighlight.Icon.choices,
        )
        self.fields["catalog_type"].empty_label = _("No catalog service")

    class Meta:
        model = ServiceHighlight
        labels = {
            "icon": _("Icon"),
            "catalog_type": _("Catalog service"),
            "destination": _("Other website page"),
        }
        fields = (
            "icon",
            "title_pt",
            "title_en",
            "description_pt",
            "description_en",
            "features_pt",
            "features_en",
            "action_text_pt",
            "action_text_en",
            "catalog_type",
            "destination",
            "order",
            "is_active",
        )
        widgets = {
            "description_pt": forms.Textarea(attrs={"rows": 3}),
            "description_en": forms.Textarea(attrs={"rows": 3}),
            "features_pt": forms.Textarea(attrs={"rows": 5}),
            "features_en": forms.Textarea(attrs={"rows": 5}),
        }

    def clean(self):
        cleaned_data = super().clean()
        if cleaned_data.get("catalog_type") and cleaned_data.get("destination"):
            self.add_error(
                "destination",
                _("Choose either a catalog type or another website page, not both."),
            )
        if (
            cleaned_data.get("is_active")
            and (cleaned_data.get("action_text_pt") or cleaned_data.get("action_text_en"))
            and not cleaned_data.get("catalog_type")
            and not cleaned_data.get("destination")
        ):
            self.add_error(
                "catalog_type",
                _("Choose where the button should lead."),
            )
        return cleaned_data


class TestimonialForm(ManagedImageContentForm):
    translated_labels = {
        "headline": _("Headline"),
        "body": _("Text"),
        "attribution": _("Attribution"),
        "image_alt": _("Image description"),
    }
    required_translations = ("headline", "body", "image_alt")

    class Meta:
        model = Testimonial
        field_classes = {"image": FrontofficePublicImageField}
        fields = (
            "headline_pt",
            "headline_en",
            "body_pt",
            "body_en",
            "attribution_pt",
            "attribution_en",
            "image",
            "image_alt_pt",
            "image_alt_en",
            "order",
            "is_active",
        )
        widgets = {
            "body_pt": forms.Textarea(attrs={"rows": 4}),
            "body_en": forms.Textarea(attrs={"rows": 4}),
        }


class TeamMemberForm(ManagedImageContentForm):
    translated_labels = {
        "role": _("Role"),
        "description": _("Description"),
        "specialization": _("Specialization"),
        "image_alt": _("Image description"),
    }
    required_translations = tuple(translated_labels)

    class Meta:
        model = TeamMember
        field_classes = {"image": FrontofficePublicImageField}
        labels = {"name": _("Name")}
        fields = (
            "name",
            "role_pt",
            "role_en",
            "description_pt",
            "description_en",
            "specialization_pt",
            "specialization_en",
            "image",
            "image_alt_pt",
            "image_alt_en",
            "order",
            "is_active",
        )
        widgets = {
            "description_pt": forms.Textarea(attrs={"rows": 4}),
            "description_en": forms.Textarea(attrs={"rows": 4}),
        }


class PartnerForm(LocalizedContentForm):
    translated_labels = {"category": _("Category"), "tagline": _("Tagline")}
    required_translations = ("category",)

    class Meta:
        model = Partner
        labels = {
            "name": _("Name"),
            "website_url": _("Website link"),
            "symbol": _("Symbol"),
        }
        fields = (
            "name",
            "category_pt",
            "category_en",
            "website_url",
            "symbol",
            "tagline_pt",
            "tagline_en",
            "order",
            "is_active",
        )

    def clean_website_url(self):
        return validate_https_url(self.cleaned_data["website_url"])


class SocialLinkForm(forms.ModelForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["platform"].choices = (
            ("", _("Choose a social platform")),
            *SocialLink.Platform.choices,
        )

    class Meta:
        model = SocialLink
        fields = ("platform", "url", "order", "is_active")
        labels = {"platform": _("Platform"), "url": _("Profile link")}

    def clean_url(self):
        return validate_https_url(self.cleaned_data["url"])


class ContactSubjectForm(LocalizedContentForm):
    translated_labels = {"name": _("Name")}
    required_translations = ("name",)

    class Meta:
        model = ContactSubject
        fields = ("name_pt", "name_en", "order", "is_active")
