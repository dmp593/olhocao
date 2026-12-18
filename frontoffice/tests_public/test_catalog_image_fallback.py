import os
import re
import runpy
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from django.conf import settings
from django.template.loader import render_to_string
from django.templatetags.static import static
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from catalog.models import CatalogLevel, CatalogOffer, CatalogType, CatalogWorkflow


class CatalogImageFallbackTests(TestCase):
    def test_only_recognized_flexible_types_use_grooming_and_other_workflows_keep_images(self):
        for slug in ("banho", "banhos-e-bem-estar", "dog-grooming"):
            with self.subTest(slug=slug):
                service = CatalogType(slug=slug, workflow=CatalogWorkflow.FLEXIBLE)
                self.assertEqual(
                    service.workflow_image_url, static("images/services/grooming.webp")
                )
        for slug in ("passeio-acompanhado", "creche", "banhopet", "outro-servico"):
            with self.subTest(slug=slug):
                service = CatalogType(slug=slug, workflow=CatalogWorkflow.FLEXIBLE)
                self.assertEqual(service.workflow_image_url, "")
        for workflow, path in (
            (CatalogWorkflow.DATE_RANGE, "hotel-stay.webp"),
            (CatalogWorkflow.FULL_DAY_SLOT, "park-play.webp"),
            (CatalogWorkflow.TIMED_SLOT, "training.webp"),
        ):
            self.assertEqual(
                CatalogType(slug="service", workflow=workflow).workflow_image_url,
                static(f"images/services/{path}"),
            )

    def test_uploaded_offer_level_and_type_images_keep_priority(self):
        service = CatalogType(pk=1, slug="passeio", workflow=CatalogWorkflow.FLEXIBLE)
        level = CatalogLevel(pk=2, catalog_type=service)
        offer = CatalogOffer(pk=3, catalog_type=service, level=level)
        self.assertEqual(offer.image_url, "")
        service.image.name = "types/custom.webp"
        self.assertEqual(offer.image_url, service.image.url)
        level.image.name = "levels/custom.webp"
        self.assertEqual(offer.image_url, level.image.url)
        offer.image.name = "offers/custom.webp"
        self.assertEqual(offer.image_url, offer.image.url)

    def test_unknown_extra_renders_without_image_in_all_affected_cards(self):
        with patch.dict(os.environ, {"E2E_TESTING": "True", "E2E_DEMO_MODE": "True"}):
            seed = runpy.run_path(str(Path(settings.BASE_DIR) / "tests/e2e/seed_data.py"))
            _, _, customer, dog = seed["seed_users"]()
            booking = seed["seed_hotel"](customer, dog)
            pack, subscription, grooming = seed["seed_activities"](customer, dog)
            seed["seed_demo_catalog"](booking)
            seed["seed_demo_presentation"](booking, customer, dog, pack, subscription, grooming)
        walk = CatalogOffer.objects.get(catalog_item__item_code="DEMO-PASSEIO")
        self.assertEqual(walk.image_url, "")
        picker = render_to_string(
            "backoffice/partials/optional_service_picker_item.html", {"offer": walk}
        )
        self.assertIn(walk.name, picker)
        self.assertNotIn("<img", picker)
        family = SimpleNamespace(id=1, name="Extras", services=[walk], action_url="")
        card = render_to_string("ui/catalog_family_card.html", {"family": family})
        self.assertNotIn("<img", card)
        walk.is_standalone = True
        walk.save(update_fields=["is_standalone"])
        activity = self.client.get(reverse("activities:offering_list"))
        self.assertEqual(activity.status_code, 200)
        groups = re.findall(
            r'<section class="ui-card.*?</section>', activity.content.decode(), re.S
        )
        group = next(group for group in groups if "Guided walk" in group)
        self.assertNotIn("<img", group)
        self.assertNotContains(activity, 'src=""')
        reservation = SimpleNamespace(
            pk=1, session=SimpleNamespace(title="Session", starts_at=timezone.now()), pet=dog
        )
        add_on = render_to_string(
            "activities/add_on_list.html",
            {"reservation": reservation, "offerings": [walk.activity_offering]},
        )
        self.assertNotIn('src=""', add_on)
        add_on_card = re.search(r'<article class="ui-card flex h-full.*?</article>', add_on, re.S)
        self.assertIsNotNone(add_on_card)
        self.assertNotIn("<img", add_on_card.group())
        self.assertNotIn("images/services/grooming.webp", add_on)

        self.client.force_login(customer.user)
        start = timezone.localdate() + timedelta(days=60)
        response = self.client.post(
            reverse("hotel:booking_stay"),
            {
                "offer_id": booking.stays.get().catalog_offer_id,
                "pet_ids": [dog.pk],
                "start_date": start,
                "end_date": start + timedelta(days=2),
            },
        )
        self.assertEqual(response.status_code, 302)
        extras = self.client.get(reverse("hotel:booking_services"), HTTP_ACCEPT_LANGUAGE="pt")
        self.assertEqual(extras.status_code, 200)
        article = re.search(
            r"<article[^>]*data-service-row.*?</article>", extras.content.decode(), re.S
        )
        self.assertIsNotNone(article)
        self.assertIn("Passeio", article.group())
        self.assertNotIn("<img", article.group())
        self.assertNotContains(extras, 'src=""')
