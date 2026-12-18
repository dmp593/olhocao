from django.core.management.base import BaseCommand, CommandError

from hotel.services.webhooks import drain_easypay_webhooks, retry_easypay_webhook


class Command(BaseCommand):
    help = "Process authenticated Easypay Generic notifications stored in the inbox"

    def add_arguments(self, parser):
        parser.add_argument("--limit", type=int, default=50)
        parser.add_argument("--retry", type=int, metavar="INBOX_ID")

    def handle(self, *args, **options):
        if options["limit"] < 1:
            raise CommandError("The batch limit must be positive.")
        if options["retry"] is not None:
            outcome = retry_easypay_webhook(options["retry"])
            if outcome is None:
                raise CommandError("This inbox notification is unavailable for manual retry.")
            if outcome == "review":
                raise CommandError("This inbox notification still requires review.")
            self.stdout.write("Notification processed.")
            return
        outcomes = drain_easypay_webhooks(options["limit"])
        self.stdout.write(
            f"Processed: {outcomes['processed']}; retry: {outcomes['retry']}; "
            f"review: {outcomes['review']}."
        )
