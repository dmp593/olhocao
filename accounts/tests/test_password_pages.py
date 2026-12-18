from django.contrib.auth.tokens import default_token_generator
from django.test import TestCase
from django.urls import reverse
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode

from hotel.tests.factories import create_account


class PasswordPagesTests(TestCase):
    def test_completion_points_to_the_correct_area(self):
        for staff in (False, True):
            with self.subTest(staff=staff):
                account = create_account(username=f"password-profile-{staff}", staff=staff)
                self.client.force_login(account.user)
                response = self.client.get(reverse("accounts:password_change_done"))
                expected = reverse("backoffice:catalog" if staff else "accounts:dashboard")
                self.assertContains(response, f'href="{expected}"')
                self.assertContains(
                    response, "Back to management" if staff else "Back to customer area"
                )

    def test_reset_and_confirm_errors_remain_linked_to_fields(self):
        reset = self.client.post(reverse("accounts:password_reset"), {"email": "invalid"})
        self.assertContains(reset, "data-error-focus")
        self.assertContains(reset, 'href="#id_email"')
        self.assertContains(reset, 'aria-describedby="id_email_error"')
        self.assertContains(reset, 'id="id_email_error"', count=1)
        account = create_account(username="password-confirm-user")
        uid = urlsafe_base64_encode(force_bytes(account.user.pk))
        token = default_token_generator.make_token(account.user)
        url = reverse("accounts:password_reset_confirm", args=[uid, token])
        page = self.client.get(url, follow=True)
        self.assertTrue(page.context["validlink"])
        rejected = self.client.post(
            page.request["PATH_INFO"], {"new_password1": "short", "new_password2": "different"}
        )
        self.assertContains(rejected, "data-error-focus")
        self.assertContains(rejected, 'href="#id_new_password2"')
        self.assertContains(rejected, 'id="id_new_password2_error"', count=1)
