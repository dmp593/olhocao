from dataclasses import dataclass

from django.utils.translation import gettext_lazy as _

from backoffice.models import LegalDocument, LegalDocumentSectionLineItem

LANGUAGES = (("pt", _("Portuguese")), ("en", _("English")))
PUBLIC_ROUTES = {
    LegalDocument.DocumentType.TERMS: "frontoffice:terms_and_conditions",
    LegalDocument.DocumentType.PRIVACY: "frontoffice:privacy_policy",
}


@dataclass(frozen=True)
class LegalPublication:
    document_type: LegalDocument.DocumentType
    current: LegalDocument | None
    scheduled: LegalDocument | None
    missing_languages: tuple[str, ...]
    public_route: str

    @property
    def edit_target(self):
        return self.current or self.scheduled


def has_text(value):
    return any(character.isalnum() for character in (value or ""))


def missing_content_languages(document):
    covered = {code for code, _label in LANGUAGES if has_text(getattr(document, f"heading_{code}"))}
    if len(covered) < len(LANGUAGES):
        language_fields = [f"text_{code}" for code, _label in LANGUAGES]
        clauses = LegalDocumentSectionLineItem.objects.filter(
            section__document=document
        ).values_list(*language_fields)
        for texts in clauses.iterator():
            covered.update(
                code
                for (code, _label), text in zip(LANGUAGES, texts, strict=True)
                if has_text(text)
            )
            if len(covered) == len(LANGUAGES):
                break
    return tuple(str(label) for code, label in LANGUAGES if code not in covered)


def legal_publications():
    effective_documents = LegalDocument.currently_effective()
    publications = []
    for document_type, public_route in PUBLIC_ROUTES.items():
        # Match the selection used by the public document page.
        current = effective_documents.filter(doc_type=document_type).first()
        scheduled = None
        if current is None:
            scheduled = (
                LegalDocument.objects_active.filter(doc_type=document_type)
                .exclude(pk__in=effective_documents.order_by().values("pk"))
                .order_by("effective_date", "-updated_at")
                .first()
            )
        publications.append(
            LegalPublication(
                document_type=document_type,
                current=current,
                scheduled=scheduled,
                missing_languages=missing_content_languages(current) if current else (),
                public_route=public_route,
            )
        )
    return publications
