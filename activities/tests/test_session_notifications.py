from datetime import datetime, timedelta
from io import StringIO
from smtplib import SMTPException
from unittest.mock import patch

from django.core import mail
from django.core.mail.backends.locmem import EmailBackend
from django.core.management import call_command
from django.db import transaction
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone, translation

from accounts.models import NotificationDelivery
from activities.models import CreditLedgerEntry, EntitlementStatus, LedgerReason, ReservationStatus
from activities.services.reservations import cancel_activity_session, reserve_session
from activities.services.session_notifications import SESSION_NOTICE_PREFIX
from activities.tests.factories import create_offering, create_session
from hotel.tests.factories import create_account, create_pet


@override_settings(
    MAILERS={"default": {"BACKEND": "django.core.mail.backends.locmem.EmailBackend"}}
)
class SessionNotificationTests(TestCase):
    def setUp(self):
        self.enterContext(translation.override("en"))
        self.staff = create_account(username="session-notice-staff", staff=True)
        self.client.force_login(self.staff.user)
        self.offering = create_offering()
        self.session = create_session(catalog_type=self.offering.catalog_type)
        self.edit_url = reverse("backoffice:activity_session_edit", args=[self.session.pk])

    def book(self, username, language):
        customer = create_account(username=username)
        pet = create_pet(customer)
        entitlement = self.offering.entitlements.create(
            customer=customer,
            pet=pet,
            payment_language=language,
            status=EntitlementStatus.ACTIVE,
            item_name_snapshot=self.offering.catalog_item.name,
            unit_price_eur_snapshot=self.offering.price_eur,
            merchant_reference=f"session-notice-{pet.pk}",
        )
        CreditLedgerEntry.objects.create(
            entitlement=entitlement,
            delta=1,
            reason=LedgerReason.PURCHASE,
            idempotency_key=f"session-notice-credit-{entitlement.pk}",
        )
        return reserve_session(entitlement=entitlement, session=self.session, actor=customer.user)

    def cancel(self):
        return cancel_activity_session(
            self.session, actor=self.staff.user, reason="Centre is closed"
        )

    def move(self, starts_at):
        page = self.client.get(self.edit_url)
        starts_at = timezone.localtime(starts_at)
        response = self.client.post(
            self.edit_url,
            {
                "title": self.session.title,
                "edit_revision": page.context["form"]["edit_revision"].value(),
                "catalog_type": self.session.catalog_type_id,
                "capacity": self.session.capacity,
                "starts_at": starts_at.strftime("%Y-%m-%dT%H:%M"),
                "ends_at": (starts_at + timedelta(hours=4)).strftime("%Y-%m-%dT%H:%M"),
            },
        )
        self.assertRedirects(
            response, reverse("backoffice:calendar"), fetch_redirect_response=False
        )

    @staticmethod
    def retry():
        call_command("retry_payment_notifications", limit=10, stdout=StringIO())

    @staticmethod
    def deliveries():
        return NotificationDelivery.objects.filter(name__startswith=SESSION_NOTICE_PREFIX)

    def test_single_cancellation_survives_smtp_failure_without_resending(self):
        reservation = self.book("portuguese-notice", "pt")
        with (
            patch.object(EmailBackend, "send_messages", side_effect=SMTPException("mail down")),
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.cancel()
        self.assertIsNone(self.deliveries().get().sent_at)

        self.retry()
        self.retry()

        self.assertEqual(len(mail.outbox), 1)
        message = mail.outbox[0]
        self.assertTrue(message.subject.startswith("Sessão cancelada:"))
        self.assertIn("Centre is closed", message.body)
        self.assertEqual(message.to, [reservation.entitlement.customer.user.email])
        self.assertIsNotNone(self.deliveries().get().sent_at)

    def test_multiple_customers_are_queued_and_invalid_recipients_are_skipped(self):
        valid = self.book("valid-notice", "en")
        transferred = self.book("transferred-notice", "en")
        inactive = self.book("inactive-notice", "en")
        with self.captureOnCommitCallbacks(execute=True) as callbacks:
            self.cancel()
        self.assertEqual(callbacks, [])
        self.assertEqual(self.deliveries().count(), 3)

        transferred.pet.owner = create_account(username="new-owner-no-session-notice")
        transferred.pet.save(update_fields=("owner",))
        user = inactive.entitlement.customer.user
        user.is_active = False
        user.save(update_fields=("is_active",))
        self.retry()

        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [valid.entitlement.customer.user.email])
        self.assertEqual(self.deliveries().filter(discarded_at__isnull=False).count(), 2)

    def test_one_failed_notice_does_not_block_the_rest_of_the_batch(self):
        failing = self.book("failing-notice", "en")
        valid = self.book("remaining-notice", "en")
        self.cancel()
        send_messages = EmailBackend.send_messages

        def send(backend, messages):
            if messages[0].to == [failing.entitlement.customer.user.email]:
                raise SMTPException("mail down")
            return send_messages(backend, messages)

        with patch.object(EmailBackend, "send_messages", send):
            self.retry()
        self.retry()
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [valid.entitlement.customer.user.email])
        failed = self.deliveries().get(sent_at__isnull=True)
        self.assertGreater(failed.next_attempt_at, timezone.now())

        self.deliveries().filter(pk=failed.pk).update(next_attempt_at=timezone.now())
        self.retry()
        self.assertEqual(len(mail.outbox), 2)
        self.assertEqual(mail.outbox[1].to, [failing.entitlement.customer.user.email])

    def test_reschedule_returning_zero_is_retried_with_summer_time(self):
        self.book("summer-notice", "en")
        july = datetime(timezone.now().year + 1, 7, 5, 14, tzinfo=timezone.get_default_timezone())
        with (
            patch.object(EmailBackend, "send_messages", return_value=0),
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.move(july)
        self.assertIsNone(self.deliveries().get().sent_at)

        self.retry()

        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("05/07/", mail.outbox[0].body)
        self.assertIn("14:00–18:00", mail.outbox[0].body)

    def test_only_the_latest_reschedule_is_sent_even_when_returning_to_the_same_time(self):
        self.book("latest-notice", "en")
        first = self.session.starts_at + timedelta(days=1)
        self.move(first)
        self.move(first + timedelta(days=1))
        self.move(first)

        self.retry()

        self.assertEqual(len(mail.outbox), 1)
        self.assertTrue(mail.outbox[0].subject.startswith("Session rescheduled:"))
        self.assertEqual(self.deliveries().filter(discarded_at__isnull=False).count(), 2)

    def test_reschedule_followed_by_cancellation_sends_only_the_cancellation(self):
        self.book("obsolete-notice", "en")
        self.move(self.session.starts_at + timedelta(days=1))
        self.cancel()

        self.retry()

        self.assertEqual(len(mail.outbox), 1)
        self.assertTrue(mail.outbox[0].subject.startswith("Session cancelled:"))
        self.assertEqual(self.deliveries().filter(discarded_at__isnull=False).count(), 1)

    def test_cancellation_and_notice_roll_back_together(self):
        reservation = self.book("rolled-back-notice", "en")
        with self.assertRaises(RuntimeError), transaction.atomic():
            self.cancel()
            self.assertTrue(self.deliveries().exists())
            raise RuntimeError("An unrelated change could not be saved")

        reservation.refresh_from_db()
        self.assertEqual(reservation.status, ReservationStatus.BOOKED)
        self.assertFalse(self.session.events.exists())
        self.assertFalse(self.deliveries().exists())
        self.retry()
        self.assertEqual(len(mail.outbox), 0)
