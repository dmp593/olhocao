from django import forms
from django.contrib.auth import forms as auth_forms
from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils.translation import gettext_lazy as _

from . import models
from .billing_identifiers import normalize_billing_phone, normalize_tax_number
from .services.emails import available_email, lock_available_email, normalized_email


def save_billing_profile(user, *, phone=None, vat=None, identity_changed=False):
    profile, _created = models.CustomerProfile.objects.select_for_update().get_or_create(user=user)
    changed = {}
    if phone is not None and phone != profile.billing_phone:
        changed["billing_phone"] = phone
    if vat is not None and vat != profile.tax_number:
        changed["tax_number"] = vat
    if changed or identity_changed:
        changed.update(
            toconline_sync_status=models.CustomerSyncStatus.PENDING, toconline_sync_error=""
        )
        for field, value in changed.items():
            setattr(profile, field, value)
        profile.save(update_fields=changed)


class BillingIdentifierField(forms.CharField):
    previous_value = None

    def __init__(self, *, normalizer, **kwargs):
        super().__init__(max_length=30, **kwargs)
        self.normalizer = normalizer

    def clean(self, value):
        if self.previous_value is not None and self.to_python(value) == self.previous_value.strip():
            return self.previous_value
        return self.normalizer(super().clean(value))


class TaxNumberField(BillingIdentifierField):
    widget = forms.TextInput(
        attrs={"autocomplete": "off", "inputmode": "text", "spellcheck": "false"}
    )

    def __init__(self, **kwargs):
        super().__init__(normalizer=normalize_tax_number, **kwargs)


class BillingPhoneField(BillingIdentifierField):
    widget = forms.TextInput(attrs={"autocomplete": "tel", "inputmode": "tel"})

    def __init__(self, **kwargs):
        super().__init__(normalizer=normalize_billing_phone, **kwargs)


class AccountEmailField(forms.EmailField):
    widget = forms.EmailInput(attrs={"autocomplete": "email"})
    previous_email = None

    def clean(self, value):
        if self.previous_email is not None and normalized_email(value) == normalized_email(
            self.previous_email
        ):
            return self.previous_email
        return super().clean(value)


class SignUpForm(auth_forms.UserCreationForm):
    first_name = forms.CharField(
        max_length=50,
        required=True,
        label=_("First name"),
        widget=forms.TextInput(attrs={"autocomplete": "given-name"}),
    )

    last_name = forms.CharField(
        max_length=50,
        required=True,
        label=_("Last name"),
        widget=forms.TextInput(attrs={"autocomplete": "family-name"}),
    )

    vat = TaxNumberField(
        required=True,
        label=_("VAT Number"),
        help_text=_("For invoices."),
    )

    phone = BillingPhoneField(
        required=True,
        label=_("Phone number"),
    )

    email = AccountEmailField(
        required=True,
        max_length=254,
        label=_("Email address"),
    )

    class Meta:
        model = get_user_model()
        fields = (
            "first_name",
            "last_name",
            "vat",
            "phone",
            "email",
            "username",
            "password1",
            "password2",
        )
        widgets = {
            "username": forms.TextInput(
                attrs={"autocomplete": "username", "autocapitalize": "none", "spellcheck": "false"}
            ),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        username = self.fields[self._meta.model.USERNAME_FIELD]
        username.widget.attrs.pop("autofocus", None)
        username.help_text = _("Use letters, numbers or @ . + - _. No spaces.")
        self.fields["password1"].help_text = _(
            "Use at least 8 characters. Avoid common passwords, personal details and numbers alone."
        )
        self.fields["password2"].help_text = ""

    def clean_email(self):
        return available_email(self.cleaned_data["email"])

    @transaction.atomic
    def save(self, commit: bool = True):
        if not commit:
            return super().save(commit=False)
        self.instance.email = lock_available_email(self.cleaned_data["email"])
        instance = super().save()
        save_billing_profile(
            instance, phone=self.cleaned_data["phone"], vat=self.cleaned_data["vat"]
        )
        return instance


class UserChangeForm(forms.ModelForm):
    first_name = forms.CharField(
        max_length=50,
        required=True,
        label=_("First Name"),
        help_text=_("Enter your legal first name as it appears on official documents."),
        widget=forms.TextInput(attrs={"autocomplete": "given-name"}),
    )

    last_name = forms.CharField(
        max_length=50,
        required=True,
        label=_("Last Name"),
        help_text=_("Enter your legal last name as it appears on official documents."),
        widget=forms.TextInput(attrs={"autocomplete": "family-name"}),
    )

    vat = TaxNumberField(
        required=True,
        label=_("VAT Number"),
        help_text=_("Your tax identification number (required for invoicing)."),
    )

    phone = BillingPhoneField(
        required=True,
        label=_("Phone Number"),
        help_text=_("We'll use this to contact you about your account or services."),
    )

    email = AccountEmailField(
        required=True,
        max_length=254,
        label=_("Email Address"),
        help_text=_("Your primary email address for billing and account notifications."),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.previous_email = self.instance.email
        self.fields["email"].previous_email = self.previous_email
        if self.instance.is_staff:
            self.fields.pop("vat")
            self.fields.pop("phone")
        elif hasattr(self.instance, "customer_profile"):
            for name, value in (
                ("vat", self.instance.customer_profile.tax_number),
                ("phone", self.instance.customer_profile.billing_phone),
            ):
                field = self.fields[name]
                field.initial = field.previous_value = value
                field.required = bool(value.strip())

    def clean_email(self):
        email = self.cleaned_data["email"]
        if normalized_email(email) == normalized_email(self.previous_email):
            return self.previous_email
        return available_email(email, user_id=self.instance.pk)

    def _get_validation_exclusions(self):
        exclude = super()._get_validation_exclusions()
        if self.cleaned_data.get("email") == self.previous_email:
            exclude.add("email")
        return exclude

    class Meta:
        model = get_user_model()
        fields = [
            "username",
            "first_name",
            "last_name",
            "vat",
            "phone",
            "email",
        ]
        widgets = {
            "username": forms.TextInput(
                attrs={"autocomplete": "username", "autocapitalize": "none", "spellcheck": "false"}
            ),
        }

    @transaction.atomic
    def save(self, commit: bool = True):
        if not commit:
            return super().save(commit=False)
        instance = super().save(commit=False)
        current = get_user_model().objects.select_for_update().get(pk=instance.pk)
        update_fields = [
            name for name in ("username", "first_name", "last_name") if name in self.changed_data
        ]
        if normalized_email(instance.email) != normalized_email(self.previous_email):
            instance.email = lock_available_email(instance.email, user_id=instance.pk)
            update_fields.append("email")
        else:
            instance.email = current.email
        if update_fields:
            instance.save(update_fields=update_fields)
        if not instance.is_staff:
            save_billing_profile(
                instance,
                phone=self._billing_change("phone"),
                vat=self._billing_change("vat"),
                identity_changed=bool({"first_name", "last_name", "email"} & set(update_fields)),
            )
        return instance

    def _billing_change(self, name):
        value = self.cleaned_data[name]
        return value if self.fields[name].previous_value != value else None


class PasswordChangeForm(auth_forms.PasswordChangeForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["old_password"].widget.attrs.pop("autofocus", None)
