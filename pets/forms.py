from django import forms
from django.utils.translation import gettext_lazy as _

from olhocao.widgets import PrivateImageInput

from .models import Pet, PetSpecies


class PetForm(forms.ModelForm):
    care_field_names = ("is_sterilized", "is_vaccinated", "medication", "allergies", "notes")

    class Meta:
        model = Pet
        fields = [
            "name",
            "breed",
            "gender",
            "birthdate",
            "microship_number",
            "height_cm",
            "weight_kg",
            "photo",
            "is_sterilized",
            "is_vaccinated",
            "medication",
            "allergies",
            "notes",
        ]
        labels = {
            "name": _("Name"),
            "breed": _("Breed"),
            "gender": _("Sex"),
            "birthdate": _("Birthdate"),
            "photo": _("Photograph"),
        }
        widgets = {
            "birthdate": forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
            "photo": PrivateImageInput,
            "notes": forms.Textarea(attrs={"rows": 3}),
            "medication": forms.Textarea(attrs={"rows": 3}),
            "allergies": forms.Textarea(attrs={"rows": 3}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            field.help_text = ""
        self.fields["birthdate"].help_text = _(
            "If you do not know the exact date, enter an estimate."
        )
        self.fields["medication"].help_text = _(
            "If applicable, include the medicine, dose and schedule."
        )
        self.fields["allergies"].help_text = _("List any known triggers and what to avoid.")
        if self.instance._state.adding:
            self.initial.setdefault("breed", _("Mixed Breed"))
        self.fields["photo"].widget.initial_url = self.instance.photo_url
        self.fields["gender"].choices = (
            ("", _("Select sex")),
            *Pet._meta.get_field("gender").choices,
        )

    @property
    def identity_fields(self):
        return [field for field in self if field.name not in self.care_field_names]

    @property
    def care_fields(self):
        return [self[name] for name in self.care_field_names]

    def save(self, commit=True):
        if not self.instance.species_id:
            self.instance.species = PetSpecies.get_dog_species()
        return super().save(commit=commit)


class PetAdminForm(PetForm):
    class Meta(PetForm.Meta):
        fields = ["owner"] + PetForm.Meta.fields
        labels = {**PetForm.Meta.labels, "owner": _("Customer")}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["owner"].empty_label = _("Choose a customer")
