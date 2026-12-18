from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils.translation import override

from accounts.forms import SignUpForm, UserChangeForm
from accounts.models import CustomerProfile, CustomerSyncStatus


class AccountFormTests(TestCase):
    def signup_data(self):
        return {
            "first_name": "Ana",
            "last_name": "Silva",
            "vat": "123456789",
            "phone": "912345678",
            "email": "ana@example.com",
            "username": "ana",
            "password1": "A-strong-test-password-123",
            "password2": "A-strong-test-password-123",
        }

    def test_signup_persists_local_billing_fields_needed_for_payment(self):
        form = SignUpForm(self.signup_data())

        self.assertTrue(form.is_valid(), form.errors)
        user = form.save()

        self.assertEqual(user.customer_profile.billing_phone, "912345678")
        self.assertEqual(user.customer_profile.tax_number, "123456789")
        self.assertEqual(
            user.customer_profile.toconline_sync_status,
            CustomerSyncStatus.PENDING,
        )

    def test_commit_false_does_not_try_to_create_account_for_unsaved_user(self):
        form = SignUpForm(self.signup_data())
        self.assertTrue(form.is_valid(), form.errors)

        user = form.save(commit=False)

        self.assertIsNone(user.pk)
        self.assertEqual(CustomerProfile.objects.count(), 0)

    def test_change_form_loads_and_updates_local_billing_fields(self):
        user = get_user_model().objects.create_user(
            username="customer",
            password="test-password-123",
            email="old@example.com",
        )
        account = CustomerProfile.objects.create(
            user=user,
            billing_phone="911111111",
            tax_number="111111111",
        )
        form = UserChangeForm(
            {
                "username": "customer",
                "first_name": "New",
                "last_name": "Name",
                "vat": "222222220",
                "phone": "922222222",
                "email": "new@example.com",
            },
            instance=user,
        )

        self.assertTrue(form.is_valid(), form.errors)
        form.save()

        account.refresh_from_db()
        self.assertEqual(account.billing_phone, "922222222")
        self.assertEqual(account.tax_number, "222222220")

    def test_registration_normalizes_local_and_explicit_international_numbers(self):
        for tax_number, phone, expected_tax, expected_phone in (
            ("PT 123.456-789", "+351 (912) 345-678", "123456789", "912345678"),
            ("123 456 789", "00351 912 345 678", "123456789", "912345678"),
            ("de 123.456.789", "0033 6 12 34 56 78", "DE123456789", "+33612345678"),
        ):
            with self.subTest(tax_number=tax_number, phone=phone):
                form = SignUpForm(self.signup_data() | {"vat": tax_number, "phone": phone})
                self.assertTrue(form.is_valid(), form.errors)
                self.assertEqual(form.cleaned_data["vat"], expected_tax)
                self.assertEqual(form.cleaned_data["phone"], expected_phone)

    def test_invalid_fiscal_and_contact_identifiers_have_localized_errors(self):
        for locale, message in (
            ("en", "Enter a valid Portuguese tax number."),
            ("pt", "Introduza um NIF português válido."),
        ):
            with self.subTest(locale=locale), override(locale):
                form = SignUpForm(self.signup_data() | {"vat": "PT 123456780", "phone": "1"})
                self.assertFalse(form.is_valid())
                self.assertIn(message, form.errors["vat"])
                self.assertEqual(form.errors.as_data()["phone"][0].code, "invalid_phone_number")
        for tax_number in ("zzz", "FAKE1234", "999999990", "PT 999.999.990", "000000000"):
            with self.subTest(tax_number=tax_number):
                form = SignUpForm(self.signup_data() | {"vat": tax_number, "phone": "sem telefone"})
                self.assertFalse(form.is_valid())
                self.assertIn("vat", form.errors)
                self.assertIn("phone", form.errors)

    def test_unchanged_legacy_billing_data_does_not_block_independent_edits(self):
        user = get_user_model().objects.create_user(username="legacy", email="legacy@example.com")
        profile = CustomerProfile.objects.create(user=user, tax_number="zzz", billing_phone="")
        form = UserChangeForm(
            {
                "username": user.username,
                "email": user.email,
                "first_name": "Ana",
                "last_name": "Silva",
                "vat": "zzz",
                "phone": "",
            },
            instance=user,
        )
        self.assertFalse(form.fields["phone"].required)
        self.assertTrue(form.is_valid(), form.errors)

        # A concurrent change to an untouched fiscal field must survive this form.
        CustomerProfile.objects.filter(pk=profile.pk).update(tax_number="245716351")
        form.save()

        user.refresh_from_db()
        profile.refresh_from_db()
        self.assertEqual(user.first_name, "Ana")
        self.assertEqual(user.email, "legacy@example.com")
        self.assertEqual(profile.tax_number, "245716351")
        self.assertEqual(profile.billing_phone, "")


class AccountViewTests(TestCase):
    def test_signup_queues_toconline_sync_without_calling_it_in_the_request(self):
        response = self.client.post(
            reverse("accounts:signup"),
            AccountFormTests().signup_data(),
        )

        self.assertRedirects(response, reverse("accounts:dashboard"))
        user = get_user_model().objects.get(username="ana")
        self.assertEqual(user.customer_profile.tax_number, "123456789")
        self.assertEqual(
            user.customer_profile.toconline_sync_status,
            CustomerSyncStatus.PENDING,
        )

    def test_profile_update_persists_locally_and_queues_toconline_sync(self):
        user = get_user_model().objects.create_user(
            username="customer",
            password="test-password-123",
            email="old@example.com",
        )
        account = CustomerProfile.objects.create(
            user=user,
            billing_phone="911111111",
            tax_number="111111111",
        )
        self.client.force_login(user)

        response = self.client.post(
            reverse("accounts:user_change"),
            {
                "username": "customer",
                "first_name": "New",
                "last_name": "Name",
                "vat": "222222220",
                "phone": "922222222",
                "email": "new@example.com",
            },
        )

        self.assertRedirects(response, reverse("accounts:user_change_done"))
        account.refresh_from_db()
        self.assertEqual(account.billing_phone, "922222222")
        self.assertEqual(account.tax_number, "222222220")
        self.assertEqual(account.toconline_sync_status, CustomerSyncStatus.PENDING)

    def test_signup_returns_to_safe_purchase_destination(self):
        destination = "/activities/offers/42/purchase/"
        data = AccountFormTests().signup_data() | {"next": destination}

        response = self.client.post(reverse("accounts:signup"), data)

        self.assertRedirects(response, destination, fetch_redirect_response=False)

    def test_signup_rejects_external_return_destination(self):
        data = AccountFormTests().signup_data() | {"next": "https://attacker.example/checkout"}

        response = self.client.post(reverse("accounts:signup"), data)

        self.assertRedirects(response, reverse("accounts:dashboard"))

    def test_customer_dashboard_is_the_default_customer_home(self):
        user = get_user_model().objects.create_user(
            username="customer-dashboard",
            password="test-password-123",
        )
        CustomerProfile.objects.create(user=user)
        self.client.force_login(user)

        response = self.client.get(reverse("accounts:dashboard"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Hotel bookings")
        self.assertContains(response, "Daycare and training")

    def test_staff_dashboard_route_redirects_to_management(self):
        staff = get_user_model().objects.create_user(
            username="staff-dashboard",
            password="test-password-123",
            is_staff=True,
        )
        self.client.force_login(staff)

        response = self.client.get(reverse("accounts:dashboard"))

        self.assertRedirects(response, reverse("backoffice:overview"))
