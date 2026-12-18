from django.test import TestCase
from django.urls import reverse

from activities.models import CreditLedgerEntry, EntitlementStatus, LedgerReason
from activities.tests.factories import create_catalog_type, create_offering, create_session
from catalog.models import CatalogWorkflow
from hotel.tests.factories import create_account, create_pet


class OfferingPlanShortcutTests(TestCase):
    def setUp(self):
        self.customer = create_account()
        self.dog = create_pet(self.customer, name="Pingo")
        self.catalogue = reverse("activities:offering_list")
        self.daycare = create_offering(remote_id="shortcut-daycare")
        self.daycare_plan = self.create_plan(self.daycare, credits=5)

    def create_plan(self, offering, credits):
        entitlement = offering.entitlements.create(
            customer=self.customer,
            pet=self.dog,
            status=EntitlementStatus.ACTIVE,
            item_name_snapshot=offering.catalog_offer.name,
            unit_price_eur_snapshot=offering.price_eur,
            merchant_reference=f"plan-{offering.pk}-{credits}",
        )
        if credits:
            CreditLedgerEntry.objects.create(
                entitlement=entitlement,
                delta=credits,
                reason=LedgerReason.PURCHASE,
                idempotency_key=f"shortcut-test-{entitlement.pk}",
            )
        return entitlement

    def test_bookable_owned_plan_appears_without_removing_purchase(self):
        self.client.force_login(self.customer.user)
        amount = "5 daycare days left"
        self.assertNotContains(self.client.get(self.catalogue), amount)

        create_session(catalog_type=self.daycare.catalog_type)
        self.create_plan(self.daycare, credits=0)
        response = self.client.get(self.catalogue)
        booking = reverse("activities:session_list", query={"entitlement": self.daycare_plan.pk})
        purchase = reverse("activities:purchase", args=(self.daycare.pk,))

        self.assertContains(response, f'href="{booking}"', count=1)
        self.assertContains(response, f'href="{purchase}"', count=1)
        self.assertContains(response, amount)
        self.assertContains(response, self.dog.name)

    def test_many_plans_offer_one_portal_shortcut_and_filtering_preserves_the_plan(self):
        training_type = create_catalog_type(workflow=CatalogWorkflow.TIMED_SLOT)
        training = create_offering(catalog_type=training_type, remote_id="shortcut-training")
        self.create_plan(training, credits=2)
        create_session(catalog_type=self.daycare.catalog_type)
        create_session(catalog_type=training_type)
        self.client.force_login(self.customer.user)

        response = self.client.get(self.catalogue)
        self.assertContains(response, "Use an existing plan", count=1)
        self.assertNotContains(response, self.dog.name)

        scoped = self.client.get(self.catalogue, {"type": self.daycare.catalog_type.slug})
        self.assertContains(scoped, "5 daycare days left")
        self.assertNotContains(scoped, "Use an existing plan")

    def test_visitors_and_staff_never_see_the_customers_plan(self):
        create_session(catalog_type=self.daycare.catalog_type)
        booking = reverse("activities:session_list", query={"entitlement": self.daycare_plan.pk})
        visitor = self.client.get(self.catalogue)
        self.assertNotContains(visitor, booking)
        self.assertNotContains(visitor, self.dog.name)

        staff = create_account(username="shortcut-operator", staff=True)
        self.client.force_login(staff.user)
        session = self.client.session
        session["assisted_customer_id"] = self.customer.pk
        session.save()
        assisted = self.client.get(self.catalogue)
        self.assertNotContains(assisted, booking)
        self.assertNotContains(assisted, self.dog.name)
