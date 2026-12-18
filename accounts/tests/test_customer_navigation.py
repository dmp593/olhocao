from django.test import TestCase
from django.urls import reverse

from hotel.tests.factories import create_account


class CustomerNavigationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = create_account(username="customer-navigation").user

    def setUp(self):
        self.client.force_login(self.user)

    def test_account_menu_identifies_personal_pages_and_confirmations(self):
        for route, tab, current in (
            ("user_change", "user_change", "page"),
            ("user_change_done", "user_change", "location"),
            ("password_change", "password_change", "page"),
            ("password_change_done", "password_change", "location"),
        ):
            with self.subTest(route=route):
                response = self.client.get(reverse(f"accounts:{route}"))
                self.assertEqual(response.status_code, 200)
                body = response.content.decode()
                menu = body.split("data-account-menu>", 1)[1].split("</details>", 1)[0]
                portal_nav = body.split('<nav class="ui-portal-nav"', 1)[1].split("</nav>", 1)[0]
                self.assertEqual(portal_nav.count("<a "), 5)
                self.assertNotIn("aria-current", portal_nav)
                self.assertEqual(menu.count("aria-current"), 1)
                self.assertIn(f'href="{reverse(f"accounts:{tab}")}" aria-current="{current}"', menu)

    def test_account_form_exposes_password_change_only_in_user_menu(self):
        response = self.client.get(reverse("accounts:user_change"))
        self.assertContains(response, f'href="{reverse("accounts:password_change")}"', count=1)
