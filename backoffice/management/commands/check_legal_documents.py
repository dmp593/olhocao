from django.core.management.base import BaseCommand, CommandError
from django.utils.formats import date_format
from django.utils.translation import gettext as _

from backoffice.legal_readiness import legal_publications


class Command(BaseCommand):
    help = "Check that the public legal documents are in effect and have content in PT and EN."

    def handle(self, *args, **options):
        problems = []
        for status in legal_publications():
            title = status.document_type.label
            if status.current is None:
                problems.append(
                    _("Publish %(document)s and verify its effective date.") % {"document": title}
                )
                if status.scheduled:
                    problems.append(
                        _("Next scheduled date is %(effective_date)s.")
                        % {"effective_date": date_format(status.scheduled.effective_date)}
                    )
            elif status.missing_languages:
                problems.append(
                    _("Add text to %(document)s in %(languages)s.")
                    % {"document": title, "languages": ", ".join(status.missing_languages)}
                )

        if problems:
            management = _("Review these documents in Management → Legal documents.")
            raise CommandError("\n".join([management, *problems]))

        self.stdout.write(
            self.style.SUCCESS(
                _("Both legal documents in effect have text in Portuguese and English.")
            )
        )
