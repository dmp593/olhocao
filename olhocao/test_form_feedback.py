from django import forms
from django.template.loader import render_to_string
from django.test import SimpleTestCase


class FormFeedbackTests(SimpleTestCase):
    def test_form_links_visible_fields_and_groups_without_repeating_errors(self):
        class ExampleForm(forms.Form):
            email_internal = forms.CharField(
                required=False,
                label="Billing email",
                widget=forms.TextInput(attrs={"id": "billing-address"}),
            )
            weekdays = forms.MultipleChoiceField(
                required=False,
                label="Days of the week",
                choices=[("mon", "Monday"), ("tue", "Tuesday")],
                widget=forms.CheckboxSelectMultiple(attrs={"id": "weekday-choices"}),
            )
            internal_token = forms.CharField(required=False, widget=forms.HiddenInput())
            fixed_price = forms.CharField(required=False, disabled=True, label="Current price")

        form = ExampleForm(data={})
        form.add_error("email_internal", "Enter a valid address.")
        form.add_error("email_internal", "Use your billing address.")
        form.add_error("email_internal", "Enter a valid address.")
        form.add_error("weekdays", "Choose a day.")
        form.add_error("internal_token", "This form has expired.")
        form.add_error(None, "This form has expired.")
        form.add_error(None, "Review the updated details.")
        form.add_error("fixed_price", "Review the price in the fiscal catalog.")

        html = render_to_string("ui/form_errors.html", {"form": form, "title": "Review the form"})
        self.assertIn("Review the form", html)
        self.assertEqual(html.count("data-error-focus"), 1)
        self.assertEqual(html.count('href="#billing-address"'), 1)
        self.assertIn('href="#weekday-choices_0"', html)
        self.assertIn("Billing email", html)
        self.assertIn("Current price", html)
        self.assertIn("Use your billing address.", html)
        self.assertIn("Review the updated details.", html)
        self.assertEqual(html.count("Enter a valid address."), 1)
        self.assertEqual(html.count("This form has expired."), 1)
        self.assertNotIn("internal_token", html)
        self.assertNotIn("email_internal", html)
        self.assertNotIn("#id_fixed_price", html)
        self.assertNotIn("__all__", html)

    def test_legacy_error_list_preserves_title_and_focus_setting(self):
        form = forms.Form(data={})
        form.add_error(None, "Review the reservation.")
        html = render_to_string(
            "ui/form_errors.html",
            {"errors": form.non_field_errors(), "title": "Reservation error", "focus": True},
        )
        self.assertIn("Reservation error", html)
        self.assertIn("Review the reservation.", html)
        self.assertIn('tabindex="-1" data-error-focus', html)

    def test_legacy_error_dictionary_only_shows_messages(self):
        class ExampleForm(forms.Form):
            private_field_name = forms.CharField(required=False)

        form = ExampleForm(data={})
        form.add_error("private_field_name", "Correct the address.")
        form.add_error(None, "Check again.")
        html = render_to_string("ui/form_errors.html", {"errors": form.errors, "title": "Errors"})
        self.assertIn("Correct the address.", html)
        self.assertIn("Check again.", html)
        self.assertNotIn("private_field_name", html)
        self.assertNotIn("__all__", html)
        self.assertNotIn("data-error-focus", html)
