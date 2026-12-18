from django.contrib import admin
from django.db.models import ImageField
from modeltranslation.admin import TranslationAdmin

from olhocao.widgets import PrivateImageInput

from . import models


@admin.register(models.PetSpecies)
class PetSpeciesAdmin(TranslationAdmin):
    list_display = ("name",)
    ordering = ("name",)
    search_fields = ("name",)
    list_filter = ("name",)


@admin.register(models.Pet)
class PetAdmin(admin.ModelAdmin):
    formfield_overrides = {ImageField: {"widget": PrivateImageInput}}

    def get_form(self, request, obj=None, **kwargs):
        form = super().get_form(request, obj, **kwargs)
        if obj and "photo" in form.base_fields:
            form.base_fields["photo"].widget.initial_url = obj.photo_url
        return form
