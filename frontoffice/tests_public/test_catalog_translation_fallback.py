from django.test import TestCase
from django.urls import reverse
from django.utils import translation

from catalog.models import CatalogLevel, CatalogOffer, CatalogType
from hotel.tests.factories import create_catalog_item, create_catalog_offer


class CatalogTranslationFallbackTests(TestCase):
    def test_pricing_shows_available_language_without_changing_fiscal_names(self):
        item_pt = create_catalog_item(remote_id="fallback-pt", name="Fiscal PT")
        item_pt.is_public = True
        item_pt.save(update_fields=["is_public"])
        offer_pt = create_catalog_offer(item_pt)
        CatalogOffer.objects.filter(pk=offer_pt.pk).update(name_pt="Estadia portuguesa", name_en="")
        CatalogType.objects.filter(pk=offer_pt.catalog_type_id).update(
            name_pt="Hotel português", name_en=""
        )
        item_en = create_catalog_item(remote_id="fallback-en", name="Fiscal EN")
        item_en.is_public = True
        item_en.save(update_fields=["is_public"])
        offer_en = create_catalog_offer(item_en)
        CatalogOffer.objects.filter(pk=offer_en.pk).update(name_pt="", name_en="English stay")
        CatalogType.objects.filter(pk=offer_en.catalog_type_id).update(
            name_pt="", name_en="English hotel"
        )
        for language in ("en", "pt"):
            with self.subTest(language=language):
                response = self.client.get(
                    reverse("frontoffice:pricing"), HTTP_ACCEPT_LANGUAGE=language
                )
                for name in (
                    "Hotel português",
                    "Estadia portuguesa",
                    "English hotel",
                    "English stay",
                ):
                    self.assertContains(response, name)
        item_pt.refresh_from_db()
        item_en.refresh_from_db()
        self.assertEqual(item_pt.name, "Fiscal PT")
        self.assertEqual(item_en.name, "Fiscal EN")

    def test_levels_use_second_language_only_when_current_is_empty(self):
        item = create_catalog_item(remote_id="fallback-level", name="Fiscal level")
        offer = create_catalog_offer(item)
        level = CatalogLevel.objects.create(
            catalog_type=offer.catalog_type, slug="fallback-level", name_pt="Nível PT", name_en=""
        )
        with translation.override("en"):
            self.assertEqual(CatalogLevel.objects.get(pk=level.pk).name, "Nível PT")
        CatalogLevel.objects.filter(pk=level.pk).update(name_en="English level")
        with translation.override("en"):
            self.assertEqual(CatalogLevel.objects.get(pk=level.pk).name, "English level")
        with translation.override("pt"):
            self.assertEqual(CatalogLevel.objects.get(pk=level.pk).name, "Nível PT")
