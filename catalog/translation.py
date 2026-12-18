from modeltranslation.translator import TranslationOptions, translator

from .models import CatalogLevel, CatalogOffer, CatalogType


class CatalogTypeTranslationOptions(TranslationOptions):
    fields = ("name", "description", "image_alt")
    fallback_languages = {"pt": ("en",), "en": ("pt",), "default": ("pt", "en")}


class CatalogLevelTranslationOptions(TranslationOptions):
    fields = ("name", "description", "image_alt")
    fallback_languages = {"pt": ("en",), "en": ("pt",), "default": ("pt", "en")}


class CatalogOfferTranslationOptions(TranslationOptions):
    fields = ("name", "description", "image_alt")
    fallback_languages = {"pt": ("en",), "en": ("pt",), "default": ("pt", "en")}


translator.register(CatalogType, CatalogTypeTranslationOptions)
translator.register(CatalogLevel, CatalogLevelTranslationOptions)
translator.register(CatalogOffer, CatalogOfferTranslationOptions)
