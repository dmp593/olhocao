from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import Client, TestCase
from django.urls import reverse

from activities.models import OfferingMode, ServiceOffering
from backoffice.catalog_extras import ExtraCreateForm
from backoffice.catalog_forms import CatalogOfferForm
from catalog.models import (
    AddOnAvailability,
    CatalogLevel,
    CatalogOffer,
    CatalogType,
    CatalogWorkflow,
)
from catalog.services.add_ons import optional_service_offers
from hotel.models import CatalogBookingKind, CatalogItem, CatalogItemOrigin, CatalogItemType
from hotel.tests.factories import create_catalog_item


class ImportedArticleTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.staff = users.create_user(username="catalog-adopter", is_staff=True)
        cls.other_staff = users.create_user(username="another-adopter", is_staff=True)
        cls.customer = users.create_user(username="regular-customer")
        cls.atl = CatalogType.objects.create(
            name="ATL test",
            workflow=CatalogWorkflow.FULL_DAY_SLOT,
            default_capacity=8,
        )
        cls.level = CatalogLevel.objects.create(catalog_type=cls.atl, name="Group")
        cls.flexible = CatalogType.objects.create(name="Baths", workflow=CatalogWorkflow.FLEXIBLE)
        cls.hotel = CatalogType.objects.create(
            name="Hotel test",
            workflow=CatalogWorkflow.DATE_RANGE,
            default_capacity=8,
        )
        cls.item = create_catalog_item(
            remote_id="imported-atl",
            name="ERP fiscal title",
            price="48.50",
            booking_kind=CatalogBookingKind.OTHER,
        )
        cls.item.description = "Source invoice description."
        cls.item.save(update_fields=("description",))

    def setUp(self):
        self.client.force_login(self.staff)
        self.url = reverse("backoffice:catalog_item_adopt", args=(self.item.pk,))

    def payload(self, **overrides):
        return {
            "action": "review",
            "service": self.atl.pk,
            "level": self.level.pk,
            "name_pt": "Pack de cinco idas ao ATL",
            "name_en": "Five daycare visits",
            "sale_mode": OfferingMode.PACK,
            "included_sessions": 5,
            "validity_days": 90,
            **overrides,
        }

    def review(self, client=None, **data):
        response = (client or self.client).post(self.url, self.payload(**data))
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["review"], response.context["form"].errors)
        return response.context["review"]

    def confirm(self, token, client=None):
        return (client or self.client).post(self.url, {"action": "save", "review": token})

    def test_staff_reviews_and_links_the_same_fiscal_article_hidden_by_default(self):
        articles_url = reverse("backoffice:catalog_projections")
        self.assertContains(self.client.get(reverse("backoffice:catalog")), articles_url)
        projections = self.client.get(articles_url)
        self.assertContains(projections, "?state=available")
        self.assertContains(projections, self.url)
        self.assertContains(projections, "ERP fiscal title")

        with patch("hotel.services.catalog.TocOnlineCatalogSynchronizer") as provider:
            token = self.review(
                unit_price_eur="0.01", tax_code="ISE", toconline_type=CatalogItemType.PRODUCT
            )
            self.assertFalse(CatalogOffer.objects.filter(catalog_item=self.item).exists())
            response = self.confirm(token)
            self.assertEqual(response.status_code, 302)
            provider.assert_not_called()

        self.item.refresh_from_db()
        offer = CatalogOffer.objects.get(catalog_item=self.item)
        self.assertEqual(offer.name_pt, "Pack de cinco idas ao ATL")
        self.assertEqual(offer.name_en, "Five daycare visits")
        self.assertEqual(offer.level_id, self.level.pk)
        self.assertEqual(offer.activity_offering.included_sessions, 5)
        self.assertFalse(offer.is_public)
        self.assertFalse(offer.activity_offering.is_published)
        self.assertTrue(self.item.is_configured)
        self.assertEqual(self.item.name, "ERP fiscal title")
        self.assertEqual(self.item.description, "Source invoice description.")
        self.assertEqual(self.item.tax_code, "NOR")
        self.assertEqual(self.item.toconline_id, "imported-atl")
        self.assertEqual(self.item.unit_price_eur, Decimal("48.50"))
        self.assertEqual(self.item.origin, CatalogItemOrigin.TOCONLINE)
        self.assertEqual(self.confirm(token).status_code, 409)
        self.assertEqual(CatalogOffer.objects.filter(catalog_item=self.item).count(), 1)

    def test_two_staff_reviews_cannot_claim_one_article_and_token_is_actor_bound(self):
        second = Client()
        second.force_login(self.other_staff)
        first_review = self.review()
        second_review = self.review(second, name_pt="Outra opção")
        self.assertEqual(self.confirm(first_review, second).status_code, 409)
        self.assertEqual(self.confirm(second_review + "corrupt", second).status_code, 409)
        self.assertEqual(self.confirm(first_review).status_code, 302)
        self.assertEqual(self.confirm(second_review, second).status_code, 409)
        self.assertEqual(CatalogOffer.objects.get(catalog_item=self.item).created_by, self.staff)

    def test_pending_price_or_level_change_requires_a_new_review(self):
        for model, pk, field, value in (
            (CatalogItem, self.item.pk, "unit_price_eur", Decimal("52.00")),
            (CatalogItem, self.item.pk, "is_active", False),
            (CatalogLevel, self.level.pk, "is_active", False),
        ):
            with self.subTest(field=field, model=model):
                token = self.review()
                old_value = model.objects.values_list(field, flat=True).get(pk=pk)
                model.objects.filter(pk=pk).update(**{field: value})
                self.assertEqual(self.confirm(token).status_code, 409)
                self.assertFalse(CatalogOffer.objects.filter(catalog_item=self.item).exists())
                model.objects.filter(pk=pk).update(**{field: old_value})

    def test_new_price_and_presentation_edits_have_separate_fiscal_effects(self):
        self.assertEqual(self.confirm(self.review()).status_code, 302)
        offer = CatalogOffer.objects.get(catalog_item=self.item)
        values = {
            "name_pt": "Um novo nome público",
            "description_pt": "Um novo texto no site",
            "level": self.level.pk,
            "toconline_type": CatalogItemType.SERVICE,
            "unit_price_eur": "48.50",
            "tax_code": "NOR",
            "sale_mode": OfferingMode.PACK,
            "included_sessions": 4,
            "validity_days": 30,
            "order": 0,
            "is_active": "on",
        }
        form = CatalogOfferForm(values, catalog_type=self.atl, instance=offer)
        self.assertTrue(form.is_valid(), form.errors)
        offer = form.save()
        self.assertEqual(offer.catalog_item_id, self.item.pk)
        self.assertEqual(offer.name_en, "Five daycare visits")
        self.assertEqual(offer.activity_offering.included_sessions, 4)
        self.assertEqual(offer.catalog_item.name, "ERP fiscal title")
        self.assertEqual(offer.catalog_item.description, "Source invoice description.")

        form = CatalogOfferForm(
            {**values, "unit_price_eur": "51.50", "fiscal_name": "Novo nome fiscal"},
            catalog_type=self.atl,
            instance=offer,
        )
        self.assertTrue(form.is_valid(), form.errors)
        successor = form.save().catalog_item
        self.assertEqual(successor.supersedes_id, self.item.pk)
        self.assertEqual(successor.unit_price_eur, Decimal("51.50"))
        self.assertEqual(successor.name, "Novo nome fiscal")
        self.assertEqual(successor.origin, CatalogItemOrigin.WEBSITE)
        self.assertTrue(successor.item_code.startswith("OC-S-"))
        self.assertEqual(self.client.get(self.url).status_code, 404)

    def test_flexible_attachment_can_be_selected_in_the_existing_extra_editor(self):
        review = self.review(
            service=self.flexible.pk,
            level="",
            sale_mode=OfferingMode.ONE_OFF,
            included_sessions="",
            validity_days="",
            is_public="on",
        )
        self.assertEqual(self.confirm(review).status_code, 302)
        offer = CatalogOffer.objects.get(catalog_item=self.item)
        self.assertTrue(optional_service_offers().filter(pk=offer.pk).exists())
        self.assertFalse(offer.is_standalone)
        self.assertTrue(offer.activity_offering.is_published)
        extras_url = reverse("backoffice:catalog_optional_services")
        target = f"type:{self.hotel.pk}"
        editor = self.client.get(extras_url, {"target": target})
        self.assertContains(editor, f'type="checkbox" name="add_on_ids" value="{offer.pk}"')
        self.client.post(
            extras_url,
            {
                "target": target,
                "baseline": editor.context["baseline_selection"],
                "add_on_ids": [offer.pk],
            },
        )
        self.assertTrue(
            AddOnAvailability.objects.filter(
                add_on=offer, target_type=self.hotel, is_active=True
            ).exists()
        )

    def test_exempt_article_stays_hidden_until_fiscal_reason_is_supported(self):
        CatalogItem.objects.filter(pk=self.item.pk).update(tax_code="ISE")
        response = self.client.post(self.url, self.payload(is_public="on"))
        self.assertIn("is_public", response.context["form"].errors)
        self.assertFalse(response.context["review"])
        self.assertEqual(self.confirm(self.review()).status_code, 302)
        offer = CatalogOffer.objects.get(catalog_item=self.item)
        self.assertFalse(offer.is_public)

    def test_wrong_level_and_non_staff_are_rejected(self):
        foreign_level = CatalogLevel.objects.create(catalog_type=self.hotel, name="Suite")
        response = self.client.post(self.url, self.payload(level=foreign_level.pk))
        self.assertIn("level", response.context["form"].errors)
        self.client.force_login(self.customer)
        self.assertEqual(self.client.get(self.url).status_code, 403)
        self.assertEqual(self.client.post(self.url, self.payload()).status_code, 403)

    def test_write_needs_csrf(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.staff)
        self.assertEqual(client.post(self.url, self.payload()).status_code, 403)

    def test_search_pagination_preserves_name_and_ready_filter(self):
        CatalogItem.objects.bulk_create(
            CatalogItem(
                name=f"Search example {number:02}",
                toconline_id=f"example-{number}",
                toconline_type=CatalogItemType.SERVICE,
                unit_price_eur=Decimal("3.00"),
                tax_code="NOR",
            )
            for number in range(43)
        )
        url = reverse("backoffice:catalog_projections")
        filters = {"q": "Search example", "state": "available"}
        first = self.client.get(url, filters)
        self.assertEqual(first.context["page_obj"].paginator.count, 43)
        self.assertContains(first, "?q=Search+example&amp;state=available&amp;page=2")
        second = self.client.get(url, {**filters, "page": 2})
        self.assertEqual(len(second.context["catalog_items"]), 3)
        self.assertNotContains(second, "ERP fiscal title")

    def test_catalog_price_limits_preserve_hotel_and_block_new_activity_sales(self):
        standard = {
            "name_pt": "Preço teste",
            "toconline_type": CatalogItemType.SERVICE,
            "tax_code": "NOR",
            "unit_price_eur": "0.19",
            "is_public": "on",
            "is_active": "on",
            "is_standalone": "on",
            "order": 0,
            "sale_mode": OfferingMode.ONE_OFF,
        }
        for destination in (self.atl, self.flexible):
            form = CatalogOfferForm(standard, catalog_type=destination)
            self.assertFalse(form.is_valid())
            self.assertIn("unit_price_eur", form.errors)
        self.assertTrue(CatalogOfferForm(standard, catalog_type=self.hotel).is_valid())
        hotel = ExtraCreateForm({**standard, "destinations": [f"type:{self.hotel.pk}"]})
        self.assertTrue(hotel.is_valid())
        atl = ExtraCreateForm({**standard, "destinations": [f"type:{self.atl.pk}"]})
        self.assertFalse(atl.is_valid())
        self.assertIn("unit_price_eur", atl.errors)
        exempt = ExtraCreateForm({**standard, "tax_code": "ISE"})
        self.assertFalse(exempt.is_valid())
        self.assertIn("tax_code", exempt.errors)
        exempt_hotel = CatalogOfferForm({**standard, "tax_code": "ISE"}, catalog_type=self.hotel)
        self.assertFalse(exempt_hotel.is_valid())
        self.assertIn("is_public", exempt_hotel.errors)
        legacy = CatalogOfferForm({**standard, "unit_price_eur": "2.00"}, catalog_type=self.atl)
        self.assertTrue(legacy.is_valid(), legacy.errors)
        old_offer = legacy.save()
        CatalogItem.objects.filter(pk=old_offer.catalog_item_id).update(unit_price_eur="0.19")
        old_offer.refresh_from_db()
        edit_old_title = CatalogOfferForm(
            {**standard, "name_pt": "Apresentação atualizada"},
            catalog_type=self.atl,
            instance=old_offer,
        )
        self.assertTrue(edit_old_title.is_valid(), edit_old_title.errors)
        self.assertFalse(
            ServiceOffering.objects.filter(catalog_offer__catalog_item=self.item).exists()
        )
