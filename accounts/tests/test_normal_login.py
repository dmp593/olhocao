from django.test import TestCase
from django.urls import reverse

from scripts.demo_login import TEST_ACCOUNTS


class NormalLoginTests(TestCase):
    def test_demo_accounts_never_appear_in_regular_login(self):
        url = reverse("accounts:login")
        for language, welcome in (("pt", "Bem-vindo de volta"), ("en", "Welcome back")):
            for query in ({}, {"demo": "true", "test_accounts": "true"}):
                with self.subTest(language=language, query=query):
                    response = self.client.get(url, query, HTTP_ACCEPT_LANGUAGE=language)

                    self.assertContains(response, welcome)
                    self.assertContains(response, 'id="id_username"')
                    self.assertContains(response, 'id="id_password"')
                    for marker in (
                        "data-demo-test-accounts",
                        "data-demo-username",
                        "data-demo-password",
                        "Contas de teste",
                        "Test accounts",
                    ):
                        self.assertNotContains(response, marker)
                    for account in TEST_ACCOUNTS:
                        self.assertNotContains(response, account.username)
                        self.assertNotContains(response, account.password)
                        self.assertNotContains(response, f">{account.name}<")
