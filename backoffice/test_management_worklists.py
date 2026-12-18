from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from activities.models import EntitlementStatus, ServiceFulfilment, ServiceFulfilmentStatus
from activities.tests.factories import create_offering
from backoffice.models import LegalDocument
from frontoffice.models import ContactRequest, ContactSubject
from hotel.tests.factories import create_account, create_pet


class ManagementWorklistTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.staff = create_account(username="worklist-staff", staff=True)
        cls.customer = create_account(username="worklist-customer")
        cls.dog = create_pet(cls.customer, name="Pingo")
        cls.subject = ContactSubject.objects.create(name="Visits")
        cls.first = cls.request_contact("Sofia", cls.subject, "A visit on Saturday")
        cls.second = cls.request_contact("Miguel", cls.subject, "Another visit")
        cls.read = cls.request_contact("Inês", None, "Question about training")
        cls.read.read_at = timezone.now()
        cls.read.save(update_fields=["read_at"])
        offering = create_offering(remote_id="worklist-pack")
        cls.pack = offering.entitlements.create(
            customer=cls.customer,
            pet=cls.dog,
            status=EntitlementStatus.PENDING,
            item_name_snapshot="Five-day pack",
            unit_price_eur_snapshot=offering.price_eur,
            merchant_reference="worklist-pack-payment",
        )

    @classmethod
    def request_contact(cls, name, subject, message):
        return ContactRequest.objects.create(
            name=name,
            email=f"contact-{ContactRequest.objects.count()}@example.invalid",
            phone="912345678",
            subject=subject,
            message=message,
        )

    def setUp(self):
        self.client.force_login(self.staff.user)

    def test_contact_filters_and_single_row_action_keep_the_queue_context(self):
        queue = reverse("backoffice:contacts_requests")
        query = {"q": "Saturday", "status": "unread", "subject": self.subject.pk}
        response = self.client.get(queue, query)
        self.assertEqual(list(response.context["contacts_requests"]), [self.first])
        self.assertContains(response, 'Mark as Read<span class="sr-only"> · Sofia</span>')

        filtered_url = reverse("backoffice:contacts_requests", query=query)
        mark_url = reverse("backoffice:contactrequest_mark_read")
        response = self.client.post(
            mark_url,
            {
                "request_id": self.first.pk,
                "selected_requests": [self.second.pk],
                "next": filtered_url,
            },
        )
        self.assertRedirects(response, filtered_url)
        self.first.refresh_from_db()
        self.second.refresh_from_db()
        self.assertIsNotNone(self.first.read_at)
        self.assertIsNone(self.second.read_at)
        self.assertContains(
            self.client.get(filtered_url), "No contact requests match these filters"
        )

        response = self.client.post(mark_url, {"selected_requests": [self.second.pk], "next": "/"})
        self.assertRedirects(response, queue)
        self.second.refresh_from_db()
        self.assertIsNotNone(self.second.read_at)

    def test_customer_and_dog_records_preserve_search_for_staff_only(self):
        self.dog.medication = "With breakfast"
        self.dog.save(update_fields=["medication"])
        directory = reverse("backoffice:users_list", query={"q": self.dog.name})
        customer_url = reverse("backoffice:user_detail", args=(self.customer.user_id,))
        dog_url = reverse("pets:detail", args=(self.dog.pk,))
        customer = self.client.get(customer_url, {"next": directory})
        self.assertEqual(customer.context["customer_return_url"], directory)
        self.assertContains(customer, f"mailto:{self.customer.user.email}")
        self.assertContains(customer, f"tel:{self.customer.billing_phone}")
        self.assertContains(customer, 'href="#customer-bookings-title"')
        self.assertContains(customer, '%23customer-dogs-title#dog-care-title"')

        dog = self.client.get(dog_url, {"next": directory})
        self.assertEqual(dog.context["management_back_url"], directory)
        self.assertContains(dog, "Edit dog profile")
        self.assertContains(dog, 'href="#dog-care-title"')
        self.assertNotContains(dog, "Back to my dogs")
        external = self.client.get(dog_url, {"next": "https://outside.invalid/backoffice/users/"})
        self.assertEqual(external.context["management_back_url"], customer_url)

        self.client.force_login(self.customer.user)
        own = self.client.get(dog_url, {"next": directory})
        self.assertContains(own, "Back to my dogs")
        self.assertNotContains(own, "Edit dog profile")

    def test_payment_filters_and_purchase_return_show_the_quoted_amount(self):
        payments = reverse("backoffice:payments", query={"q": self.dog.name})
        response = self.client.get(payments)
        self.assertFalse(response.context["show_advanced_filters"])
        movement = next(
            row for row in response.context["rows"] if row["move_parent"] == self.pack.pk
        )
        detail = urlsplit(movement["detail"])
        self.assertEqual(parse_qs(detail.query)["next"], [payments])
        self.assertTrue(
            self.client.get(reverse("backoffice:payments"), {"state": "pending"}).context[
                "show_advanced_filters"
            ]
        )

        purchase = self.client.get(movement["detail"])
        self.assertContains(purchase, "Purchase total")
        self.assertContains(purchase, "49.90 €")
        self.assertContains(purchase, "Remaining credits")
        self.assertContains(purchase, "Back to payments")
        self.assertNotContains(purchase, "Paid total")

    def test_service_request_keeps_contact_and_action_ahead_of_history(self):
        service = ServiceFulfilment.objects.create(entitlement=self.pack, pet=self.dog)
        url = reverse("backoffice:service_fulfilment_detail", args=(service.pk,))
        page = self.client.get(url)
        self.assertContains(page, f"tel:{self.customer.billing_phone}")
        self.assertContains(page, f"mailto:{self.customer.user.email}")
        self.assertContains(page, reverse("pets:detail", args=(self.dog.pk,)))
        content = page.content.decode()
        self.assertLess(
            content.index('id="fulfilment-action-title"'),
            content.index('id="fulfilment-history-title"'),
        )
        self.assertContains(page, 'data-service-actions="schedule"')
        self.assertContains(page, 'data-service-actions="schedule complete"')
        self.assertContains(page, 'data-service-actions="schedule cancel"')
        day = timezone.localdate() + timedelta(days=2)
        params = {
            "action": "schedule",
            "starts_at": f"{day}T14:00",
            "ends_at": f"{day}T13:00",
            "reason": "Agreed by phone",
        }
        rejected = self.client.post(url, params, HTTP_ACCEPT_LANGUAGE="en")
        self.assertFormError(
            rejected.context["form"], "ends_at", "The appointment end must be after its start."
        )
        self.assertContains(rejected, "data-error-focus")
        self.assertContains(rejected, 'href="#id_ends_at"')
        service.refresh_from_db()
        self.assertEqual(service.status, ServiceFulfilmentStatus.REQUESTED)

        updated = self.client.post(url, params | {"ends_at": f"{day}T15:00"}, follow=True)
        self.assertRedirects(updated, url)
        self.assertContains(updated, "The service appointment was saved.")
        service.refresh_from_db()
        self.assertEqual(service.status, ServiceFulfilmentStatus.SCHEDULED)
        self.assertEqual(service.events.get().reason, params["reason"])

    def test_legal_version_list_matches_public_selection(self):
        today = timezone.localdate(timezone=timezone.get_default_timezone())
        kind = LegalDocument.DocumentType.TERMS
        current = LegalDocument.objects.create(
            name_en="Current terms", doc_type=kind, effective_date=today
        )
        LegalDocument.objects.create(
            name_en="Old terms", doc_type=kind, effective_date=today - timedelta(days=1)
        )
        LegalDocument.objects.create(
            name_en="New terms", doc_type=kind, effective_date=today + timedelta(days=1)
        )
        response = self.client.get(reverse("backoffice:legal_documents"), HTTP_ACCEPT_LANGUAGE="en")
        self.assertEqual(response.context["current_document_ids"], {current.pk})
        self.assertContains(response, "In effect")
        self.assertContains(response, "Historical version")
        self.assertContains(response, "Future version")
        self.assertNotContains(response, f"Current terms ({today})")
