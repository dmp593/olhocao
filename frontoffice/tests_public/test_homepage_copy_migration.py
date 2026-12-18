import importlib
from types import SimpleNamespace

from django.contrib.auth import get_user_model
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TestCase
from django.urls import reverse

from frontoffice.models import ServiceHighlight

migration = importlib.import_module("frontoffice.migrations.0008_clear_homepage_copy")


class HomepageCopyMigrationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.staff = get_user_model().objects.create_user(username="homepage-editor", is_staff=True)

    def setUp(self):
        self.apps = (
            MigrationExecutor(connection)
            .loader.project_state([("frontoffice", "0007_portable_site_settings_key")])
            .apps
        )
        self.schema_editor = SimpleNamespace(connection=connection)
        migration.backwards(self.apps, self.schema_editor)

    def test_seed_values_change_only_exactly_and_reverse(self):
        for model_name, identity, field, old, _new in migration.CHANGES:
            model = self.apps.get_model("frontoffice", model_name)
            fields = (field, f"{field}_en", f"{field}_pt")
            original = {
                **identity,
                "updated_by__isnull": True,
                **dict(zip(fields, old, strict=True)),
            }
            self.assertEqual(model.objects.filter(**original).count(), 1, (model_name, field))
        migration.forwards(self.apps, self.schema_editor)
        migration.forwards(self.apps, self.schema_editor)
        for model_name, identity, field, _old, new in migration.CHANGES:
            model = self.apps.get_model("frontoffice", model_name)
            fields = (field, f"{field}_en", f"{field}_pt")
            changed = {
                **identity,
                "updated_by__isnull": True,
                **dict(zip(fields, new, strict=True)),
            }
            self.assertEqual(model.objects.filter(**changed).count(), 1, (model_name, field))
        migration.backwards(self.apps, self.schema_editor)
        for model_name, identity, field, old, _new in migration.CHANGES:
            model = self.apps.get_model("frontoffice", model_name)
            fields = (field, f"{field}_en", f"{field}_pt")
            original = {
                **identity,
                "updated_by__isnull": True,
                **dict(zip(fields, old, strict=True)),
            }
            self.assertEqual(model.objects.filter(**original).count(), 1, (model_name, field))

    def test_staff_edits_and_custom_translation_are_preserved(self):
        settings = self.apps.get_model("frontoffice", "SiteSettings").objects.get(pk=1)
        settings.updated_by_id = self.staff.pk
        settings.save(update_fields=["updated_by"])
        highlights = self.apps.get_model("frontoffice", "ServiceHighlight")
        daycare = highlights.objects.get(icon="daycare", order=1)
        original_base = daycare.description
        daycare.description_pt = "Uma descrição criada pela equipa."
        daycare.save(update_fields=["description_pt"])
        training = highlights.objects.get(icon="training", order=2)
        original_features = training.features_pt
        training.updated_by_id = self.staff.pk
        training.save(update_fields=["updated_by"])
        migration.forwards(self.apps, self.schema_editor)
        settings.refresh_from_db()
        daycare.refresh_from_db()
        training.refresh_from_db()
        self.assertIn("Gestão online simples", settings.home_services_subtitle_pt)
        self.assertEqual(daycare.description_pt, "Uma descrição criada pela equipa.")
        self.assertEqual(daycare.description, original_base)
        self.assertEqual(training.features_pt, original_features)
        migration.backwards(self.apps, self.schema_editor)
        daycare.refresh_from_db()
        self.assertEqual(daycare.description_pt, "Uma descrição criada pela equipa.")

    def test_daycare_and_training_use_their_configured_catalog_destinations(self):
        destinations = []
        for icon in ("daycare", "training"):
            service = ServiceHighlight.objects.get(icon=icon)
            self.assertIsNotNone(service.catalog_type)
            destinations.append(service.destination_url)
            self.assertEqual(
                service.destination_url,
                f"{reverse('activities:offering_list')}?type={service.catalog_type.slug}",
            )
        self.assertNotEqual(*destinations)
