import re
from pathlib import Path
from urllib.parse import urlsplit

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core import mail
from django.template.loader import get_template
from django.test import TestCase, override_settings
from django.urls import reverse


@override_settings(
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend", SECURE_SSL_REDIRECT=False
)
class PasswordResetEmailTests(TestCase):
    def test_password_reset_email_has_site_and_username_and_link_is_single_use(self):
        for language in ("pt", "en"):
            with self.subTest(language=language):
                user = get_user_model().objects.create_user(
                    username=f"reset-{language}",
                    email=f"reset-{language}@example.com",
                    password="Original-password-945!",
                )
                response = self.client.post(
                    reverse("accounts:password_reset"),
                    {"email": user.email},
                    secure=True,
                    HTTP_ACCEPT_LANGUAGE=language,
                )
                self.assertEqual(response.status_code, 302)
                self.assertEqual(len(mail.outbox), 1)
                message = mail.outbox.pop()
                self.assertEqual(message.to, [user.email])
                self.assertIn("Olhó Cão", message.body)
                self.assertIn(user.username, message.body)
                self.assertNotIn("{{", message.body)
                if language == "pt":
                    self.assertIn("Solicitou a redefinição da palavra-passe", message.body)
                    self.assertIn(f"O seu nome de utilizador: {user.username}", message.body)
                else:
                    self.assertIn(f"Your username: {user.username}", message.body)
                url = re.search(r"https://[^\s]+/accounts/reset/[^\s]+", message.body).group(0)
                path = urlsplit(url).path
                self.assertEqual(urlsplit(url).scheme, "https")
                self.assertEqual(urlsplit(url).hostname, "testserver")
                reset = self.client.get(path, secure=True)
                self.assertEqual(reset.status_code, 302)
                confirmed = self.client.post(
                    reset.url,
                    {
                        "new_password1": "A-new-password-734!",
                        "new_password2": "A-new-password-734!",
                    },
                    secure=True,
                )
                self.assertRedirects(
                    confirmed,
                    reverse("accounts:password_reset_complete"),
                    target_status_code=200,
                    fetch_redirect_response=False,
                )
                user.refresh_from_db()
                self.assertTrue(user.check_password("A-new-password-734!"))
                reused = self.client.get(path, secure=True, follow=True)
                self.assertEqual(reused.status_code, 200)
                self.assertFalse(reused.context["validlink"])
                self.assertContains(reused, "This password link has expired or was already used.")

    def test_only_one_project_template_provides_the_email(self):
        template = get_template("registration/password_reset_email.html")
        self.assertEqual(
            Path(template.origin.name),
            settings.BASE_DIR / "templates/registration/password_reset_email.html",
        )
        self.assertFalse(
            (
                settings.BASE_DIR / "olhocao/templates/registration/password_reset_email.html"
            ).exists()
        )
