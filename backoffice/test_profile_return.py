from urllib.parse import parse_qs, urlsplit

from django.test import TestCase
from django.urls import reverse
from django.utils.html import escape

from hotel.tests.factories import create_account, create_pet


class StaffProfileReturnTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.staff = create_account(username="profile-staff", staff=True)
        cls.owner = create_account(username="profile-owner")
        cls.other_owner = create_account(username="other-profile-owner")
        cls.dog = create_pet(cls.owner)
        cls.customer_url = reverse("backoffice:user_detail", args=(cls.owner.user_id,))
        cls.dog_url = reverse("pets:detail", args=(cls.dog.pk,))
        cls.directory = reverse("backoffice:users_list")

    def setUp(self):
        self.client.force_login(self.staff.user)

    def test_staff_profiles_preserve_each_management_origin_and_its_label(self):
        calendar = reverse(
            "backoffice:calendar",
            query={"from": "2027-01-03", "trainer": "15"},
            fragment="calendar-session-30",
        )
        payments = reverse("backoffice:payments", query={"type": "hotel", "q": "Ação e gestão"})
        for origin, label in (
            (
                reverse(
                    "backoffice:activity_session_detail",
                    args=(30,),
                    query={"next": calendar},
                    fragment="participant-51",
                ),
                "Back to session",
            ),
            (
                reverse(
                    "backoffice:dashboard",
                    query={"view": "stays", "q": "Nome do cão"},
                    fragment="hotel-dog-70",
                ),
                "Back to hotel bookings",
            ),
            (reverse("backoffice:overview", fragment="hotel-dog-70"), "Back to today"),
            (
                reverse(
                    "hotel:booking_detail",
                    args=(12,),
                    query={"next": payments},
                    fragment="booking-customer-title",
                ),
                "Back to booking",
            ),
            (
                reverse("backoffice:subscriptions", query={"status": "suspended", "page": 2}),
                "Back to subscriptions",
            ),
        ):
            with self.subTest(origin=origin):
                customer = self.client.get(
                    self.customer_url, {"next": origin}, HTTP_ACCEPT_LANGUAGE="en"
                )
                self.assertEqual(customer.context["customer_return_url"], origin)
                self.assertContains(customer, f'href="{escape(origin)}"')
                self.assertContains(customer, label)

                dog = self.client.get(self.dog_url, {"next": origin}, HTTP_ACCEPT_LANGUAGE="en")
                self.assertEqual(dog.context["management_back_url"], origin)
                self.assertContains(dog, f'href="{escape(origin)}"')
                self.assertContains(dog, label)
                cust_link = urlsplit(dog.context["dog_customer_url"])
                self.assertEqual(cust_link.path, self.customer_url)
                self.assertEqual(parse_qs(cust_link.query), {"next": [origin]})

    def test_dog_edit_and_customer_documents_keep_the_original_work(self):
        origin = reverse("backoffice:dashboard", query={"q": self.dog.name}, fragment="hotel-dog-4")
        customer = self.client.get(self.customer_url, {"next": origin})
        profile = customer.context["customer_profile_url"]
        customer_dogs_url = f"{profile}#customer-dogs-title"
        dog = self.client.get(self.dog_url, {"next": customer_dogs_url})
        self.assertEqual(dog.context["management_back_url"], customer_dogs_url)
        self.assertEqual(dog.context["dog_customer_url"], profile)
        edit = self.client.get(dog.context["dog_edit_url"])
        self.assertEqual(
            edit.context["management_return_url"],
            reverse("pets:detail", args=(self.dog.pk,), query={"next": customer_dogs_url}),
        )

        edit_customer = reverse("backoffice:user_edit", args=(self.owner.user_id,))
        self.assertEqual(
            self.client.get(edit_customer, {"next": profile}).context["return_url"], profile
        )
        documents = reverse("backoffice:customer_documents", args=(self.owner.user_id,))
        self.assertEqual(
            self.client.get(documents, {"next": profile}).context["customer_detail_url"], profile
        )

    def test_profile_returns_reject_external_links_wrong_profiles_and_cycles(self):
        session = reverse("backoffice:activity_session_detail", args=(3,))
        for invalid in (
            "https://outside.invalid/backoffice/dashboard/",
            "//outside.invalid/backoffice/",
            reverse("backoffice:activity_session_edit", args=(3,)),
            reverse("backoffice:user_detail", args=(self.other_owner.user_id,)),
            self.dog_url,
            f"{session}?next={self.customer_url}",
            f"{session}?next={session}",
            f"{session}?next=/backoffice/activities/calendar/&next=//outside.invalid/",
            f"{self.directory}?q={'a' * 4097}",
        ):
            with self.subTest(invalid=invalid[:120]):
                client = self.client.get(self.customer_url, {"next": invalid})
                self.assertEqual(client.context["customer_return_url"], self.directory)
                dog = self.client.get(self.dog_url, {"next": invalid})
                self.assertEqual(dog.context["management_back_url"], self.customer_url)

        self.assertEqual(
            self.client.get(self.customer_url, {"next": self.customer_url}).context[
                "customer_return_url"
            ],
            self.directory,
        )
        owner_loop = f"{self.customer_url}?next={self.dog_url}#customer-dogs-title"
        dog = self.client.get(self.dog_url, {"next": owner_loop})
        self.assertEqual(dog.context["management_back_url"], self.customer_url)

    def test_tutors_still_return_to_their_own_dogs(self):
        self.client.force_login(self.owner.user)
        origin = reverse("backoffice:overview", fragment="today-sessions")
        dog = self.client.get(self.dog_url, {"next": origin})
        self.assertContains(dog, "Back to my dogs")
        self.assertNotContains(dog, f'href="{origin}"')
        self.assertNotIn("management_back_url", dog.context)
        customer = self.client.get(self.customer_url, {"next": origin})
        self.assertNotContains(customer, f'href="{origin}"')
