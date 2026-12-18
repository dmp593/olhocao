"""Create deterministic data for the isolated Playwright database."""

# Django must be initialized before importing models used by this standalone script.
# ruff: noqa: E402

import os
from datetime import timedelta

if os.environ.get("E2E_TESTING") != "True":
    raise RuntimeError("E2E seed data may only be created by the isolated E2E server.")

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "olhocao.settings")

import django

django.setup()

from django.conf import settings
from django.contrib.auth import get_user_model
from django.utils import timezone

from activities.models import (
    CreditLedgerEntry,
    EntitlementStatus,
    LedgerReason,
    OfferingMode,
    ServiceOffering,
    SubscriptionCycle,
    SubscriptionCycleStatus,
)
from activities.services.reservations import reserve_session
from activities.tests.factories import (
    create_catalog_level,
    create_catalog_type,
    create_offering,
    create_session,
)
from catalog.models import AddOnAvailability, CatalogType, CatalogWorkflow
from hotel.models import (
    BookingStatus,
    CatalogBookingKind,
    CatalogItem,
    CatalogItemOrigin,
    CatalogItemType,
    CatalogSyncStatus,
    PaymentAttempt,
    PaymentStatus,
)
from hotel.tests.factories import (
    add_booking_extra,
    create_account,
    create_booking,
    create_catalog_item,
    create_catalog_offer,
    create_pet,
)


def seed_users():
    user_model = get_user_model()
    administrator = user_model.objects.create_superuser(
        username="e2e-admin",
        email="admin@example.com",
        password="e2e-admin-password",
    )
    customer = create_account(username="e2e-customer")
    customer.user.first_name = "Joana"
    customer.user.last_name = "Silva"
    customer.user.save(update_fields=("first_name", "last_name"))
    dog = create_pet(customer, name="Bolinhas")
    operator = user_model.objects.create_user(
        username="e2e-operator",
        email="operator@example.com",
        password="e2e-operator-password",
        is_staff=True,
    )
    return administrator, operator, customer, dog


def seed_hotel(customer, dog):
    demo = os.environ.get("E2E_DEMO_MODE") == "True"
    accommodation = create_catalog_item(
        remote_id="hotel-ci" if demo else "e2e-accommodation",
        name="Canil interior" if demo else "Canil jardim",
        price="26.00" if demo else "25.00",
        booking_kind=CatalogBookingKind.STAY,
    )
    accommodation.origin = CatalogItemOrigin.WEBSITE
    accommodation.sync_status = CatalogSyncStatus.PENDING
    accommodation.is_public = True
    accommodation.is_configured = True
    accommodation.save()
    if demo:
        hotel_type = CatalogType.objects.get(slug="hotel")
        create_catalog_offer(accommodation, catalog_type=hotel_type, name="Canil interior")

    booking, stay = create_booking(
        customer,
        duration=1,
        stay_item=accommodation,
        pet=dog,
    )
    add_booking_extra(stay, price="6.50", quantity=1)
    PaymentAttempt.objects.create(
        booking=booking,
        merchant_reference="e2e-pending-booking-payment",
        # The demo never exposes a hosted checkout link. E2E uses a fake path
        # on the approved sandbox origin; the server blocks outgoing network.
        provider_link_id="",
        payment_url=(
            ""
            if os.environ.get("E2E_DEMO_MODE") == "True"
            else "https://shortener.test.easypay.pt/e2e-not-real"
        ),
        link_creation_started_at=(
            timezone.now() if os.environ.get("E2E_DEMO_MODE") == "True" else None
        ),
        amount_eur=booking.total_price_eur,
        expires_at=timezone.now() + timedelta(days=1),
    )

    cancelled_booking, _ = create_booking(
        customer,
        status=BookingStatus.CANCELLED,
        start_in_days=30,
        duration=2,
        stay_item=accommodation,
        pet=dog,
    )
    PaymentAttempt.objects.create(
        booking=cancelled_booking,
        merchant_reference="e2e-cancelled-stale-payment",
        provider_link_id="" if os.environ.get("E2E_DEMO_MODE") == "True" else "e2e-cancelled-link",
        payment_url=(
            ""
            if os.environ.get("E2E_DEMO_MODE") == "True"
            else "https://shortener.test.easypay.pt/e2e-stale-not-real"
        ),
        amount_eur=cancelled_booking.total_price_eur,
        expires_at=timezone.now() + timedelta(days=1),
    )
    return booking


def seed_activities(customer, dog, *, session_factory=create_session):
    pack = create_offering(remote_id="e2e-daycare-pack")
    pack.catalog_type.name = "ATL E2E"
    pack.catalog_type.name_pt = "ATL E2E"
    pack.catalog_type.name_en = "E2E daycare"
    pack.catalog_type.save(update_fields=("name", "name_pt", "name_en", "updated_at"))
    second_level = create_catalog_level(
        pack.catalog_type,
        name="Premium E2E",
        slug="premium-e2e-ordering",
    )
    second_level.order = 1
    second_level.save(update_fields=("order", "updated_at"))
    pack.catalog_item.name = "ATL cinco sessões"
    pack.catalog_item.is_public = True
    pack.catalog_item.is_configured = True
    pack.catalog_item.save()

    subscription = create_offering(
        mode=OfferingMode.SUBSCRIPTION,
        catalog_type=create_catalog_type(
            workflow=CatalogWorkflow.TIMED_SLOT,
            slug="e2e-training",
            name="Training",
        ),
        remote_id="e2e-training-subscription",
    )
    subscription.catalog_item.name = "Treino duas vezes por semana"
    subscription.catalog_item.is_public = True
    subscription.catalog_item.is_configured = True
    subscription.catalog_item.save()

    entitlement = pack.entitlements.create(
        customer=customer,
        pet=dog,
        status=EntitlementStatus.ACTIVE,
        item_name_snapshot=pack.catalog_item.name,
        unit_price_eur_snapshot=pack.price_eur,
        merchant_reference="e2e-active-pack",
        current_period_start=timezone.now(),
        current_period_end=timezone.now() + timedelta(days=90),
        paid_at=timezone.now(),
    )
    CreditLedgerEntry.objects.create(
        entitlement=entitlement,
        delta=5,
        reason=LedgerReason.PURCHASE,
        idempotency_key="e2e-pack-credit",
    )
    customer_cancelled_session = session_factory(
        catalog_type=pack.catalog_type,
        starts_in_days=2,
        capacity=8,
    )
    reserve_session(
        entitlement=entitlement,
        session=customer_cancelled_session,
        actor=customer.user,
    )
    management_cancelled_session = session_factory(
        catalog_type=pack.catalog_type,
        starts_in_days=4,
        capacity=8,
    )
    reserve_session(
        entitlement=entitlement,
        session=management_cancelled_session,
        actor=customer.user,
    )
    subscription_entitlement = subscription.entitlements.create(
        customer=customer,
        pet=dog,
        status=EntitlementStatus.ACTIVE,
        item_name_snapshot=subscription.catalog_item.name,
        item_code_snapshot=subscription.catalog_item.item_code,
        tax_code_snapshot=subscription.catalog_item.tax_code,
        unit_price_eur_snapshot=subscription.price_eur,
        currency_snapshot=subscription.catalog_item.currency,
        merchant_reference="e2e-active-subscription",
        provider_subscription_id="e2e-provider-subscription",
        current_period_start=timezone.now(),
        current_period_end=timezone.now() + timedelta(days=30),
        paid_at=timezone.now(),
    )
    SubscriptionCycle.objects.create(
        entitlement=subscription_entitlement,
        provider_cycle_id="e2e-subscription-cycle",
        status=SubscriptionCycleStatus.PAID,
        amount_eur=subscription.price_eur,
        provider_capture_id="e2e-subscription-capture",
        period_start=timezone.now(),
        period_end=timezone.now() + timedelta(days=30),
    )
    session_factory(
        catalog_type=subscription.catalog_type,
        starts_in_days=3,
        capacity=6,
    )
    grooming_type = create_catalog_type(
        workflow=CatalogWorkflow.FLEXIBLE,
        slug="e2e-grooming",
        name="Grooming",
    )
    grooming = create_offering(
        mode=OfferingMode.ONE_OFF,
        catalog_type=grooming_type,
        level_name="",
        remote_id="e2e-grooming-one-off",
    )
    grooming.catalog_offer.name = "Banho e grooming"
    grooming.catalog_offer.name_pt = "Banho e grooming"
    grooming.catalog_offer.name_en = "Bath and grooming"
    grooming.catalog_offer.save(update_fields=("name", "name_pt", "name_en", "updated_at"))
    grooming.catalog_item.name = "Banho e grooming"
    grooming.catalog_item.is_public = True
    grooming.catalog_item.is_configured = True
    grooming.catalog_item.save()
    return pack, subscription, grooming


def seed_demo_unclaimed_toconline_item():
    """An unlinked, fictional import for trying the website adoption flow."""
    if os.environ.get("E2E_DEMO_MODE") != "True":
        raise RuntimeError("The fictional TOConline item is only available in demo mode.")
    existing = CatalogItem.objects.filter(item_code="DEMO-ATL-SAB").first()
    if existing:
        if existing.toconline_id != "demo-atl-sab":
            raise RuntimeError("The demo item code is already used by another item.")
        return existing
    item, _ = CatalogItem.objects.get_or_create(
        toconline_id="demo-atl-sab",
        defaults={
            "item_code": "DEMO-ATL-SAB",
            "name": "ATL de sábado — demonstração",
            "toconline_type": CatalogItemType.SERVICE,
            "unit_price_eur": "12.30",
            "tax_code": "NOR",
            "origin": CatalogItemOrigin.TOCONLINE,
            "sync_status": CatalogSyncStatus.SYNCED,
            "is_active": True,
            "is_public": False,
            "is_configured": False,
        },
    )
    return item


def seed_demo_catalog(booking):
    """Additional fictional prices and promotion for the interactive demo only."""
    from discounts.models import DiscountType, Promotion, SaleChannel

    first_offer = booking.stays.first().catalog_offer
    item = first_offer.catalog_item
    item.item_code = "HOTEL-CI"
    item.name = "Canil interior"
    item.save(update_fields=("item_code", "name", "updated_at"))
    first_offer.name = "Canil interior"
    first_offer.name_pt = "Canil interior"
    first_offer.name_en = "Indoor kennel"
    first_offer.save(update_fields=("name", "name_pt", "name_en", "updated_at"))
    for code, name_pt, name_en, price in (
        ("HOTEL-CE", "Canil exterior", "Outdoor kennel", "25.00"),
        ("HOTEL-EF", "Estadia familiar", "Family accommodation", "38.00"),
    ):
        item = create_catalog_item(remote_id=code.lower(), name=name_pt, price=price)
        item.origin = CatalogItemOrigin.WEBSITE
        item.sync_status = CatalogSyncStatus.PENDING
        item.is_public = True
        item.is_configured = True
        item.save()
        offer = create_catalog_offer(item, catalog_type=first_offer.catalog_type)
        offer.name_pt = name_pt
        offer.name_en = name_en
        offer.save(update_fields=("name_pt", "name_en", "updated_at"))
    Promotion.objects.create(
        code="PATAS10",
        name="Demonstração: 10%",
        discount_type=DiscountType.PERCENTAGE,
        value="10.00",
        eligible_sale_channels=[SaleChannel.DATE_RANGE],
    )


def seed_demo_presentation(booking, customer, dog, pack, subscription, grooming):
    """Use clear, fictional names in the disposable demo without changing E2E fixtures."""
    from frontoffice.models import ServiceHighlight

    dog.breed = "Sem raça definida"
    dog.save(update_fields=("breed",))
    noz = create_pet(customer, name="Noz")
    noz.breed = "Sem raça definida"
    noz.save(update_fields=("breed",))
    stay = booking.stays.first()
    stay.item_name_snapshot = "Canil interior"
    stay.item_code_snapshot = "HOTEL-CI"
    stay.catalog_type_name_snapshot = "Hotel canino"
    stay.save(
        update_fields=("item_name_snapshot", "item_code_snapshot", "catalog_type_name_snapshot")
    )
    extra = stay.services.first()
    extra.item_name_snapshot = "Passeio acompanhado"
    extra.catalog_type_name_snapshot = "Passeios para o hotel"
    extra.save(update_fields=("item_name_snapshot", "catalog_type_name_snapshot"))
    walk = extra.catalog_offer
    walk.name_pt, walk.name_en = "Passeio acompanhado", "Guided walk"
    walk.description_pt = "Um passeio acompanhado para o seu cão."
    walk.description_en = "A guided walk for your dog."
    walk.is_standalone = False
    walk.save()
    walk.catalog_type.name_pt, walk.catalog_type.name_en = "Passeios para o hotel", "Hotel walks"
    walk.catalog_type.save()
    walk.catalog_item.name, walk.catalog_item.item_code = "Passeio acompanhado", "DEMO-PASSEIO"
    walk.catalog_item.save()
    walk_offering = ServiceOffering(
        catalog_offer=walk, mode=OfferingMode.ONE_OFF, is_published=True
    )
    walk_offering.full_clean()
    walk_offering.save()
    availability = AddOnAvailability(add_on=walk, target_type=stay.catalog_offer.catalog_type)
    availability.full_clean()
    availability.save()

    for offering, type_pt, type_en, offer_pt, offer_en, code in (
        (
            pack,
            "ATL ao ar livre",
            "Outdoor daycare",
            "Pack de 5 sessões de ATL",
            "Five daycare sessions",
            "DEMO-ATL-5",
        ),
        (
            subscription,
            "Escola de treino",
            "Training school",
            "Treino duas vezes por semana",
            "Training twice a week",
            "DEMO-TREINO",
        ),
        (
            grooming,
            "Banhos e bem-estar",
            "Bathing and care",
            "Banho e escovagem",
            "Bath and brush",
            "DEMO-BANHO",
        ),
    ):
        kind = offering.catalog_type
        kind.name_pt, kind.name_en = type_pt, type_en
        kind.description_pt = f"Serviços de {type_pt.lower()} para o seu cão."
        kind.description_en = f"{type_en} services for your dog."
        kind.save()
        offer = offering.catalog_offer
        offer.name_pt, offer.name_en = offer_pt, offer_en
        offer.description_pt = f"{offer_pt} para o seu cão."
        offer.description_en = f"{offer_en} for your dog."
        offer.save()
        item = offering.catalog_item
        item.name, item.item_code = offer_pt, code
        item.save()
        offering.entitlements.update(item_name_snapshot=offer_pt, item_code_snapshot=code)
        if offer.level:
            level = offer.level
            level.name_pt, level.name_en = (
                ("Dia em grupo", "Group daycare")
                if offering == pack
                else ("Treino acompanhado", "Guided training")
            )
            level.save()
        ServiceHighlight.objects.filter(
            icon={pack.pk: "daycare", subscription.pk: "training", grooming.pk: "grooming"}[
                offering.pk
            ]
        ).update(catalog_type=kind, destination="")
    extra_level = pack.catalog_type.levels.exclude(pk=pack.catalog_offer.level_id).first()
    if extra_level:
        extra_level.name_pt, extra_level.name_en = "Acompanhamento individual", "Individual care"
        extra_level.save()
    for session, title in zip(
        pack.catalog_type.sessions.order_by("starts_at"),
        ("ATL no jardim", "Brincadeiras e farejo"),
        strict=False,
    ):
        session.title = title
        session.save(update_fields=("title",))
    subscription.catalog_type.sessions.update(title="Treino de atenção e chamada")

    paid_booking, _ = create_booking(
        customer,
        status=BookingStatus.PAID,
        start_in_days=7,
        duration=2,
        stay_item=stay.catalog_item,
        pet=noz,
    )
    paid_booking.paid_at = timezone.now()
    paid_booking.save(update_fields=("paid_at",))
    PaymentAttempt.objects.create(
        booking=paid_booking,
        merchant_reference="demo-noz-paid",
        status=PaymentStatus.PAID,
        amount_eur=paid_booking.total_price_eur,
        paid_at=timezone.now(),
    )


def main():
    if settings.MAILERS["default"]["BACKEND"] != ("django.core.mail.backends.locmem.EmailBackend"):
        raise RuntimeError("E2E tests must use the in-memory email backend.")
    _, _, customer, dog = seed_users()
    booking = seed_hotel(customer, dog)
    pack, subscription, grooming = seed_activities(customer, dog)
    if os.environ.get("E2E_DEMO_MODE") != "True":
        # An independent booking stays pending even if another test changes booking #1.
        payment_customer = create_account(username="e2e-payment-customer")
        create_booking(payment_customer, duration=1)
    if os.environ.get("E2E_DEMO_MODE") == "True":
        seed_demo_catalog(booking)
        seed_demo_presentation(booking, customer, dog, pack, subscription, grooming)
        seed_demo_unclaimed_toconline_item()
        from tests.e2e.demo_documents import seed_demo_documents

        seed_demo_documents(customer)


if __name__ == "__main__":
    main()
