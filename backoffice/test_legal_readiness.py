from datetime import timedelta
from io import StringIO

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import override

from backoffice.models import LegalDocument, LegalDocumentSection, LegalDocumentSectionLineItem


class LegalReadinessTests(TestCase):
    def setUp(self):
        self.today = timezone.localdate(timezone=timezone.get_default_timezone())

    def document(self, kind, **overrides):
        return LegalDocument.objects.create(
            doc_type=kind,
            **({"effective_date": self.today} | overrides),
        )

    def test_command_flags_missing_publications_and_reports_a_future_date(self):
        self.document(
            LegalDocument.DocumentType.TERMS,
            effective_date=self.today + timedelta(days=3),
            heading_pt="Texto futuro.",
            heading_en="Future text.",
        )
        self.document(LegalDocument.DocumentType.PRIVACY, deleted_at=timezone.now())

        with override("en"), self.assertRaises(CommandError) as failure:
            call_command("check_legal_documents", stdout=StringIO())
        self.assertIn("Publish Terms and Conditions", str(failure.exception))
        self.assertIn("Next scheduled date", str(failure.exception))
        self.assertIn("Publish Privacy Policy", str(failure.exception))
        self.assertNotIn("Future text", str(failure.exception))

    def test_current_public_version_requires_body_text_in_each_language(self):
        kind = LegalDocument.DocumentType.TERMS
        self.document(
            kind,
            heading_pt="Texto antigo.",
            heading_en="Old text.",
            effective_date=self.today - timedelta(days=1),
        )
        current = self.document(
            kind, name_en="A title alone is insufficient.", heading_pt="Texto em vigor."
        )
        section = LegalDocumentSection.objects.create(
            document=current, title_pt="Cláusulas", title_en="Section title only"
        )
        LegalDocumentSectionLineItem.objects.create(section=section, text_en="\u00a0\n\u200b–")
        self.document(LegalDocument.DocumentType.PRIVACY, heading_pt="Texto.", heading_en="Text.")

        public = self.client.get(reverse("frontoffice:terms_and_conditions"))
        self.assertEqual(public.context["object"].pk, current.pk)
        with (
            override("en"),
            self.assertRaisesMessage(CommandError, "Add text to Terms and Conditions in English."),
        ):
            call_command("check_legal_documents", stdout=StringIO())

        LegalDocumentSectionLineItem.objects.create(section=section, text_en="A clause in English.")
        with override("pt"):
            output = StringIO()
            call_command("check_legal_documents", stdout=output)
        self.assertIn("têm texto em português e inglês", output.getvalue())
        self.assertNotIn("A clause in English", output.getvalue())
        current.refresh_from_db()
        self.assertEqual(current.heading_pt, "Texto em vigor.")

    def test_site_and_document_list_show_the_same_publication_states_and_edit_links(self):
        staff = get_user_model().objects.create_user(username="legal-reader", is_staff=True)
        self.client.force_login(staff)
        terms = self.document(LegalDocument.DocumentType.TERMS, heading_pt="Termos em vigor.")
        future = self.document(
            LegalDocument.DocumentType.PRIVACY,
            effective_date=self.today + timedelta(days=3),
        )

        for route in ("backoffice:site_content", "backoffice:legal_documents"):
            with self.subTest(route=route):
                response = self.client.get(reverse(route), HTTP_ACCEPT_LANGUAGE="pt")
                self.assertContains(response, "Falta conteúdo")
                self.assertContains(response, "Por publicar")
                self.assertContains(response, "Publicação prevista")
                self.assertContains(
                    response, reverse("backoffice:legal_document_update", args=[terms.pk])
                )
                self.assertContains(
                    response, reverse("backoffice:legal_document_update", args=[future.pk])
                )
                rows = response.context["legal_publications"]
                self.assertEqual(rows[0].missing_languages, ("Inglês",))
                self.assertIsNone(rows[1].current)

        for document in (terms, future):
            editor = self.client.get(
                reverse("backoffice:legal_document_update", args=[document.pk])
            )
            self.assertEqual(editor.context["object"].pk, document.pk)
        terms.heading_en = "Current terms."
        terms.save(update_fields=["heading_en"])
        response = self.client.get(reverse("backoffice:site_content"), HTTP_ACCEPT_LANGUAGE="pt")
        self.assertContains(response, "Em vigor", count=1)

    def test_new_document_link_opens_the_corresponding_type(self):
        staff = get_user_model().objects.create_user(username="legal-reader", is_staff=True)
        self.client.force_login(staff)
        response = self.client.get(reverse("backoffice:site_content"))
        url = reverse("backoffice:legal_document_create")
        for kind in LegalDocument.DocumentType.values:
            self.assertContains(response, f'{url}?type={kind}"')
            editor = self.client.get(url, {"type": kind})
            self.assertEqual(editor.context["doc_form"]["doc_type"].value(), kind)
        self.assertFalse(LegalDocument.objects.exists())
