from datetime import timedelta
from decimal import Decimal

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from activities.models import EntitlementStatus, OfferingMode, SubscriptionProviderOperation
from activities.tests.factories import create_offering
from hotel.tests.factories import create_account, create_pet


class SubscriptionHelpTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.staff = create_account(username="subscription-staff", staff=True).user
        customer = create_account(username="subscription-customer")
        offering = create_offering(mode=OfferingMode.SUBSCRIPTION)
        cls.entitlement = offering.entitlements.create(
            customer=customer,
            pet=create_pet(customer),
            merchant_reference="subscription-help",
            item_name_snapshot="Daycare subscription",
            unit_price_eur_snapshot=Decimal("65.00"),
            status=EntitlementStatus.ACTIVE,
            provider_subscription_id="help-provider-id",
            current_period_end=timezone.now() + timedelta(days=7),
        )

    def setUp(self):
        self.client.force_login(self.staff)
        self.detail_url = reverse("backoffice:subscription_detail", args=(self.entitlement.pk,))
        self.action_url = reverse("backoffice:subscription_action", args=(self.entitlement.pk,))

    def test_each_subscription_state_has_an_explanation(self):
        for state, wording in {
            EntitlementStatus.PENDING: "The first payment still needs confirmation",
            EntitlementStatus.ACTIVE: "The subscription is running.",
            EntitlementStatus.PAST_DUE: "The last payment failed or was not confirmed.",
            EntitlementStatus.CANCEL_AT_PERIOD_END: "Automatic renewal has stopped.",
            EntitlementStatus.SUSPENDED: "Automatic charges and access are paused.",
            EntitlementStatus.CANCELLED: "The subscription has ended and access has closed.",
            EntitlementStatus.EXPIRED: "The validity period ended and access has closed.",
        }.items():
            with self.subTest(state=state):
                self.entitlement.status = state
                self.entitlement.save(update_fields=("status",))
                response = self.client.get(self.detail_url)
                self.assertContains(response, wording)
                if state == EntitlementStatus.SUSPENDED:
                    self.assertContains(response, 'name="resume_at"')
                    self.assertContains(response, "Fill this in only when resuming")
                else:
                    self.assertNotContains(response, 'name="resume_at"')

    def test_action_descriptions_match_available_actions_and_start_without_selection(self):
        response = self.client.get(self.detail_url)
        self.assertContains(
            response, '<option value="" selected>Choose an action</option>', html=True
        )
        self.assertContains(response, 'aria-describedby="id_action_helptext"')
        self.assertContains(response, 'role="status" aria-atomic="true"')
        self.assertContains(response, "What each action does")
        for action in (
            "suspend",
            "cancel_at_period_end",
            "terminate",
            "block_access",
            "synchronize",
            "retry_documents",
        ):
            self.assertContains(response, f'data-action-value="{action}"')
        self.assertNotContains(response, 'data-action-value="resume"')
        self.assertNotContains(response, 'data-action-value="restore_access"')

        self.entitlement.access_blocked_at = timezone.now()
        self.entitlement.access_blocked_reason = "Awaiting a call"
        self.entitlement.save(update_fields=("access_blocked_at", "access_blocked_reason"))
        SubscriptionProviderOperation.objects.create(
            entitlement=self.entitlement,
            action=SubscriptionProviderOperation.Action.SUSPEND,
            actor=self.staff,
        )
        response = self.client.get(self.detail_url)
        self.assertContains(response, "The subscription is running.")
        self.assertContains(response, "Operational access blocked")
        self.assertContains(response, "Awaiting a call")
        self.assertContains(response, 'data-action-value="restore_access"')
        self.assertContains(response, 'data-action-value="synchronize"')
        self.assertNotContains(response, 'data-action-value="block_access"')
        self.assertNotContains(response, 'data-action-value="suspend"')
        self.assertContains(self.client.get(reverse("backoffice:subscriptions")), "Access blocked")

    def test_scheduled_resume_is_shown_as_a_distinct_action_without_a_date_field(self):
        self.entitlement.status = EntitlementStatus.SUSPENDED
        self.entitlement.resume_scheduled_at = timezone.now() + timedelta(days=1)
        self.entitlement.save(update_fields=("status", "resume_scheduled_at"))
        response = self.client.get(self.detail_url)
        self.assertContains(response, "A new charge is scheduled.")
        self.assertContains(response, "Cancel scheduled resume")
        self.assertContains(response, "Cancels the scheduled charge once Easypay confirms.")
        self.assertNotContains(response, 'name="resume_at"')

    def test_invalid_submission_keeps_values_and_links_errors_to_the_fields(self):
        self.entitlement.status = EntitlementStatus.SUSPENDED
        self.entitlement.save(update_fields=("status",))
        invalid = self.client.post(
            self.action_url,
            {"action": "resume", "reason": "Agreed with the customer"},
        )
        self.assertContains(invalid, "Choose the next charge date.", status_code=400)
        self.assertContains(invalid, "Agreed with the customer", status_code=400)
        self.assertContains(invalid, 'href="#id_resume_at"', status_code=400)
        self.assertContains(
            invalid, 'aria-describedby="id_resume_at_helptext id_resume_at_error"', status_code=400
        )
        self.assertContains(invalid, 'id="id_resume_at_error"', status_code=400)

        empty = self.client.post(self.action_url, {})
        self.assertContains(empty, "Choose an action for this subscription.", status_code=400)
        self.assertContains(empty, "Enter a reason for this action.", status_code=400)
        self.assertFalse(self.entitlement.management_events.exists())
