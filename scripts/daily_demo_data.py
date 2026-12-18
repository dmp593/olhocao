"""Extend the E2E demo base with fictional day-to-day service histories."""

import os
from datetime import datetime, time, timedelta
from decimal import Decimal
from functools import partial
from hashlib import sha256
from pathlib import Path

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import F
from django.utils import timezone, translation

from accounts.models import CustomerProfile
from activities.models import (
    ActivityReservation,
    ActivityReservationEvent,
    ActivitySession,
    CreditLedgerEntry,
    EntitlementRefund,
    EntitlementStatus,
    LedgerReason,
    OfferingMode,
    ReservationStatus,
    ServiceEntitlement,
    ServiceFulfilment,
    ServiceFulfilmentEvent,
    ServiceFulfilmentStatus,
    SessionSeries,
    SubscriptionCycle,
    SubscriptionCycleStatus,
    Trainer,
)
from activities.services.calendar import (
    is_closed,
    materialize_session_series,
    trainers_have_conflict,
)
from backoffice.models import LegalDocument, LegalDocumentSection, LegalDocumentSectionLineItem
from catalog.models import AddOnAvailability, CatalogOffer, CatalogType, CatalogWorkflow
from discounts.models import DiscountType, Promotion, SaleChannel
from frontoffice.models import ContactRequest, ContactSubject
from hotel.models import (
    Booking,
    BookingEvent,
    BookingEventType,
    BookingRefund,
    BookingRefundStatus,
    BookingService,
    BookingStatus,
    BookingStay,
    CatalogBookingKind,
    CatalogItem,
    PaymentAttempt,
    PaymentStatus,
    ServiceSchedulePreference,
)
from hotel.services.bookings import ensure_booking_capacity_available
from hotel.tests.factories import create_booking
from pets.models import Pet, PetSpecies
from scripts.demo_environment import DEMO_PET_PROFILE_DIRECTORY, PROJECT_ROOT, require_isolated_demo
from scripts.demo_login import TUTOR_PASSWORD

DEMO_SCHEDULE_DAYS = 100

TUTORS = (
    ("demo-ines", "Inês", "Exemplo", ("Pipa", "Figo")),
    ("demo-miguel", "Miguel", "Exemplo", ("Tico", "Baga")),
    ("demo-rita", "Rita", "Exemplo", ("Nuvem", "Caju")),
    ("demo-tiago", "Tiago", "Exemplo", ("Pingo",)),
    ("demo-sem-caes", "Lara", "Exemplo", ()),
)

DOG_PROFILE_IMAGES = {
    "Tico": "border-collie.webp",
    "Pipa": "golden-retriever.webp",
    "Nuvem": "white-shepherd.webp",
}


def at_hour(day, hour):
    return timezone.make_aware(datetime.combine(day, time(hour)))


def seed_tutors(today):
    species = PetSpecies.get_dog_species()
    dogs = {}
    for username, first_name, last_name, names in TUTORS:
        user = get_user_model().objects.create_user(
            username=username,
            first_name=first_name,
            last_name=last_name,
            password=TUTOR_PASSWORD,
            email=f"{username}@example.invalid",
        )
        tutor = CustomerProfile.objects.create(user=user)
        for index, name in enumerate(names):
            dogs[name] = Pet.objects.create(
                owner=tutor,
                species=species,
                breed="Sem raça definida" if index == 0 else "Labrador Retriever",
                gender="F" if name in {"Pipa", "Baga", "Nuvem"} else "M",
                name=name,
                birthdate=today - timedelta(days=700 + index * 400),
                weight_kg=Decimal("12.50") + index * 7,
                is_sterilized=index == 1,
            )
    return dogs


def seed_dog_profiles(dogs):
    image_source = PROJECT_ROOT / "assets" / "images" / "testimonials"
    profile_directory = Path(settings.MEDIA_ROOT) / DEMO_PET_PROFILE_DIRECTORY
    profile_directory.mkdir(mode=0o700, exist_ok=True)
    for dog_name, source_file in DOG_PROFILE_IMAGES.items():
        content = (image_source / source_file).read_bytes()
        filename = f"{dog_name.lower()}-{sha256(content).hexdigest()[:16]}.webp"
        path = profile_directory / filename
        try:
            with path.open("xb") as photo:
                os.fchmod(photo.fileno(), 0o600)
                photo.write(content)
        except FileExistsError:
            if path.read_bytes() != content:
                raise
        dog = dogs[dog_name]
        dog.photo = f"{DEMO_PET_PROFILE_DIRECTORY}/{filename}"
        dog.save(update_fields=("photo",))

    tico = dogs["Tico"]
    tico.medication = "A ficha fictícia de medicação está com a equipa."
    tico.allergies = "Alergia fictícia registada na ficha de cuidados de exemplo."
    tico.notes = "Na chegada, prefere ficar perto da equipa."
    tico.save(update_fields=("medication", "allergies", "notes"))
    tico.owner.billing_phone = "+447700900111"
    tico.owner.save(update_fields=("billing_phone",))


def record_booking_event(booking, event_type, actor, at):
    event = BookingEvent.objects.create(booking=booking, event_type=event_type, actor=actor)
    BookingEvent.objects.filter(pk=event.pk).update(created_at=at)


def seed_hotel_history(dogs, operator, now, first_booking):
    offers = CatalogOffer.objects.filter(
        catalog_item__item_code__startswith="HOTEL-"
    ).select_related("catalog_item")
    rooms = {offer.catalog_item.item_code: offer for offer in offers}
    walk = first_booking.stays.get().services.get()
    CatalogItem.objects.filter(pk=walk.catalog_item_id).update(
        booking_kind=CatalogBookingKind.OTHER
    )
    walk.schedule_preference = ServiceSchedulePreference.DATE
    walk.preferred_date = walk.stay.start_date
    walk.save(update_fields=("schedule_preference", "preferred_date"))
    ServiceFulfilment.objects.create(
        booking_service=walk,
        pet=walk.pet,
        status=ServiceFulfilmentStatus.AWAITING_PAYMENT,
        preferred_date=walk.stay.start_date,
        customer_notes="Passeio incluído na reserva de demonstração.",
    )
    cases = (
        ("Pipa", "HOTEL-EF", BookingStatus.PAID, PaymentStatus.PAID, 12, 3),
        ("Tico", "HOTEL-CE", BookingStatus.PAID, PaymentStatus.PAID, 0, 2),
        ("Baga", "HOTEL-CI", BookingStatus.PAID, PaymentStatus.PAID, -13, 3),
        ("Nuvem", "HOTEL-EF", BookingStatus.CANCELLED, PaymentStatus.REFUNDED, 19, 2),
        ("Caju", "HOTEL-CE", BookingStatus.PENDING, PaymentStatus.FAILED, 10, 4),
        ("Pingo", "HOTEL-CI", BookingStatus.PENDING, PaymentStatus.EXPIRED, 21, 2),
        ("Figo", "HOTEL-CE", BookingStatus.COMPLIMENTARY, None, 2, 1),
        ("Tico", "HOTEL-CI", BookingStatus.PAYMENT_DISPUTED, PaymentStatus.DISPUTED, -6, 2),
    )
    for name, code, booking_status, payment_status, offset, nights in cases:
        pet, offer = dogs[name], rooms[code]
        booking, stay = create_booking(
            pet.owner,
            status=booking_status,
            start_in_days=offset,
            duration=nights,
            stay_item=offer.catalog_item,
            pet=pet,
        )
        today = timezone.localdate(now)
        stay.start_date = today + timedelta(days=offset)
        stay.end_date = stay.start_date + timedelta(days=nights)
        stay.item_code_snapshot = code
        stay.tax_code_snapshot = offer.catalog_item.tax_code
        stay.save(
            update_fields=("start_date", "end_date", "item_code_snapshot", "tax_code_snapshot")
        )
        created_at = min(now - timedelta(days=3), at_hour(stay.start_date, 12) - timedelta(days=3))
        Booking.objects.filter(pk=booking.pk).update(created_at=created_at, created_by=operator)
        record_booking_event(booking, BookingEventType.CREATED, operator, created_at)
        if name == "Pipa":
            BookingStay.objects.create(
                booking=booking,
                pet=dogs["Figo"],
                catalog_item=stay.catalog_item,
                catalog_offer=offer,
                catalog_type_reference=stay.catalog_type_reference,
                catalog_type_name_snapshot=stay.catalog_type_name_snapshot,
                toconline_item_id=stay.toconline_item_id,
                toconline_item_type=stay.toconline_item_type,
                item_name_snapshot=stay.item_name_snapshot,
                item_code_snapshot=code,
                tax_code_snapshot=stay.tax_code_snapshot,
                unit_price_eur_snapshot=stay.unit_price_eur_snapshot,
                currency_snapshot=stay.currency_snapshot,
                start_date=stay.start_date,
                end_date=stay.end_date,
            )
            stay_walk = BookingService.objects.create(
                stay=stay,
                pet=pet,
                catalog_item=walk.catalog_item,
                catalog_offer=walk.catalog_offer,
                catalog_type_reference=walk.catalog_type_reference,
                catalog_type_name_snapshot=walk.catalog_type_name_snapshot,
                toconline_item_id=walk.toconline_item_id,
                toconline_item_type=walk.toconline_item_type,
                item_name_snapshot=walk.item_name_snapshot,
                item_code_snapshot=walk.catalog_item.item_code,
                tax_code_snapshot=walk.catalog_item.tax_code,
                unit_price_eur_snapshot=walk.unit_price_eur_snapshot,
                currency_snapshot=walk.currency_snapshot,
                quantity=1,
                schedule_preference=ServiceSchedulePreference.DATE,
                preferred_date=stay.start_date,
            )
            ServiceFulfilment.objects.create(
                booking_service=stay_walk,
                pet=pet,
                status=ServiceFulfilmentStatus.REQUESTED,
                preferred_date=stay.start_date,
                customer_notes="Primeiro passeio da estadia de demonstração.",
            )
        if payment_status is None:
            Booking.objects.filter(pk=booking.pk).update(confirmed_at=created_at)
            record_booking_event(
                booking, BookingEventType.COMPLIMENTARY_CONFIRMED, operator, created_at
            )
            continue

        captured = payment_status in {
            PaymentStatus.PAID,
            PaymentStatus.REFUNDED,
            PaymentStatus.DISPUTED,
        }
        paid_at = created_at + timedelta(hours=2) if captured else None
        ref = f"demo-hotel-{booking.pk}"
        payment = PaymentAttempt.objects.create(
            booking=booking,
            merchant_reference=ref,
            provider_payment_id=f"{ref}-payment" if captured else "",
            provider_capture_id=f"{ref}-capture" if captured else "",
            payment_method="CC" if captured else "",
            payment_language="pt",
            status=payment_status,
            amount_eur=booking.total_price_eur,
            expires_at=created_at + timedelta(days=1),
            paid_at=paid_at,
        )
        PaymentAttempt.objects.filter(pk=payment.pk).update(created_at=created_at)
        if captured:
            Booking.objects.filter(pk=booking.pk).update(paid_at=paid_at, confirmed_at=paid_at)
            record_booking_event(booking, BookingEventType.PAYMENT_CONFIRMED, operator, paid_at)
        if payment_status == PaymentStatus.DISPUTED:
            record_booking_event(booking, BookingEventType.PAYMENT_DISPUTED, operator, now)
        if name == "Pipa":
            for refund_status, amount, error in (
                (BookingRefundStatus.FAILED, "5.00", "Recusa simulada do prestador"),
                (BookingRefundStatus.PENDING, "6.50", ""),
            ):
                BookingRefund.objects.create(
                    payment_attempt=payment,
                    amount_eur=Decimal(amount),
                    status=refund_status,
                    reason="Ajuste parcial de uma reserva fictícia",
                    refund_reference=f"{ref}-{refund_status}",
                    provider_error=error,
                    requested_by=operator,
                )
        if payment_status == PaymentStatus.REFUNDED:
            refunded_at = paid_at + timedelta(days=1)
            refund = BookingRefund.objects.create(
                payment_attempt=payment,
                amount_eur=payment.amount_eur,
                status=BookingRefundStatus.REFUNDED,
                reason="Cancelamento antecipado da reserva fictícia",
                refund_reference=f"{ref}-refund",
                provider_refund_id=f"{ref}-refund-id",
                refunded_at=refunded_at,
                requested_by=operator,
            )
            BookingRefund.objects.filter(pk=refund.pk).update(requested_at=refunded_at)
            PaymentAttempt.objects.filter(pk=payment.pk).update(refunded_at=refunded_at)
            record_booking_event(booking, BookingEventType.CANCELLED, operator, refunded_at)
            record_booking_event(booking, BookingEventType.REFUND_CONFIRMED, operator, refunded_at)


def seed_daytime_session(*, catalog_type, starts_in_days, capacity, today, operator):
    day = today + timedelta(days=starts_in_days)
    if catalog_type.workflow == CatalogWorkflow.FULL_DAY_SLOT:
        start, end = 9, 17
    else:
        start, end = 10, 11
    starts_at, ends_at = demo_session_times(catalog_type, day, start, end)
    return ActivitySession.objects.create(
        catalog_type=catalog_type,
        title="Happy dogs",
        starts_at=starts_at,
        ends_at=ends_at,
        capacity=capacity,
        created_by=operator,
    )


def demo_session_times(catalog_type, day, start, end, *, backwards=False):
    increment = timedelta(days=-1 if backwards else 1)
    while True:
        starts_at, ends_at = at_hour(day, start), at_hour(day, end)
        if (
            not is_closed(catalog_type, starts_at, ends_at)
            and not ActivitySession.objects.filter(
                source_series__isnull=True,
                is_cancelled=False,
                starts_at__lt=ends_at,
                ends_at__gt=starts_at,
            ).exists()
        ):
            return starts_at, ends_at
        day += increment


def seed_programme(pack, subscription, operator, today):
    trainers = (
        Trainer.objects.create(name="Marta Exemplo", user=operator, email="marta@example.invalid"),
        Trainer.objects.create(name="Manuel Exemplo", email="manuel@example.invalid"),
    )
    for offering, title, days, start, end, trainer in (
        (pack, "ATL · jardim e brincadeira", [1, 3, 5], 9, 17, trainers[0]),
        (pack, "ATL · jardim e brincadeira", [2, 4, 6], 8, 15, trainers[1]),
        (subscription, "Treino · atenção e chamada", [2, 4, 6], 15, 16, trainers[1]),
    ):
        series = SessionSeries.objects.create(
            catalog_type=offering.catalog_type,
            title=title,
            starts_on=today - timedelta(days=5),
            ends_on=today + timedelta(days=DEMO_SCHEDULE_DAYS),
            weekdays=days,
            starts_at_time=time(start),
            ends_at_time=time(end),
            created_by=operator,
        )
        series.trainers.add(trainer)
        series.eligible_levels.add(offering.catalog_offer.level)
        if materialize_session_series(series).trainer_conflicts:
            raise RuntimeError(f"Trainer overlap in the demo series {series.title}.")

    sessions = {}
    for title, offering, offset, start, end, capacity, cancelled in (
        ("ATL · primeiro dia", pack, -3, 9, 17, 8, False),
        ("ATL · circuito sensorial", pack, 0, 9, 17, 8, False),
        ("ATL · grupo pequeno", pack, 9, 9, 17, 1, False),
        ("ATL · sessão cancelada", pack, 5, 9, 17, 6, True),
        ("Treino · passeio com trela", subscription, 2, 18, 19, 5, False),
    ):
        starts_at, ends_at = demo_session_times(
            offering.catalog_type, today + timedelta(days=offset), start, end, backwards=offset < 0
        )
        sessions[title] = ActivitySession.objects.create(
            catalog_type=offering.catalog_type,
            title=title,
            starts_at=starts_at,
            ends_at=ends_at,
            capacity=capacity,
            is_cancelled=cancelled,
            created_by=operator,
        )
    for session in ActivitySession.objects.filter(trainers__isnull=True):
        trainer = next(
            (
                trainer
                for trainer in trainers
                if not trainers_have_conflict([trainer], session.starts_at, session.ends_at)
            ),
            None,
        )
        if trainer is None:
            raise RuntimeError(f"No trainer is available for demo session {session}.")
        session.trainers.add(trainer)
    return sessions


def seed_entitlement(offering, pet, status, now, *, start=-7, end=23):
    ref = f"demo-{offering.mode}-{pet.pk}-{status}"
    item = offering.catalog_item
    pending = status == EntitlementStatus.PENDING
    period_start = now + timedelta(days=start)
    period_end = now + timedelta(days=end)
    entitlement = offering.entitlements.create(
        customer=pet.owner,
        pet=pet,
        status=status,
        item_name_snapshot=item.name,
        commercial_names_snapshot={
            "pt": offering.catalog_offer.name_pt,
            "en": offering.catalog_offer.name_en,
        },
        item_code_snapshot=item.item_code,
        tax_code_snapshot=item.tax_code,
        unit_price_eur_snapshot=offering.price_eur,
        currency_snapshot=item.currency,
        merchant_reference=ref,
        provider_payment_id=f"{ref}-payment" if not pending else "",
        provider_capture_id=f"{ref}-capture" if not pending else "",
        provider_subscription_id=f"{ref}-subscription"
        if offering.mode == OfferingMode.SUBSCRIPTION
        else "",
        current_period_start=None if pending else period_start,
        current_period_end=None if pending else period_end,
        paid_at=None if pending else period_start,
        cancelled_at=period_end if status == EntitlementStatus.CANCELLED else None,
        payment_expires_at=now + timedelta(days=1) if pending else None,
        payment_language="pt",
    )
    if not pending and offering.mode == OfferingMode.SUBSCRIPTION:
        SubscriptionCycle.objects.create(
            entitlement=entitlement,
            provider_cycle_id=f"{ref}-cycle",
            status=SubscriptionCycleStatus.PAID,
            amount_eur=offering.price_eur,
            provider_capture_id=entitlement.provider_capture_id,
            period_start=period_start,
            period_end=period_end,
        )
    elif not pending:
        CreditLedgerEntry.objects.create(
            entitlement=entitlement,
            delta=offering.included_sessions or 1,
            reason=LedgerReason.PURCHASE,
            idempotency_key=f"{ref}-purchase",
        )
    return entitlement


def seed_activity_history(dogs, pack, subscription, grooming, sessions, operator, now):
    today = timezone.localdate(now)
    for name, status, start, end in (
        ("Pipa", EntitlementStatus.ACTIVE, -7, 23),
        ("Tico", EntitlementStatus.CANCEL_AT_PERIOD_END, -12, 18),
        ("Nuvem", EntitlementStatus.CANCELLED, -37, -7),
        ("Pingo", EntitlementStatus.EXPIRED, -50, -20),
        ("Baga", EntitlementStatus.PAST_DUE, -30, 0),
    ):
        entitlement = seed_entitlement(subscription, dogs[name], status, now, start=start, end=end)
        if status == EntitlementStatus.PAST_DUE:
            SubscriptionCycle.objects.create(
                entitlement=entitlement,
                provider_cycle_id=f"{entitlement.merchant_reference}-failed-cycle",
                status=SubscriptionCycleStatus.FAILED,
                amount_eur=subscription.price_eur,
                period_start=now,
                period_end=now + timedelta(days=30),
            )

    for name, session_name, status in (
        ("Caju", "ATL · primeiro dia", ReservationStatus.ATTENDED),
        ("Pipa", "ATL · primeiro dia", ReservationStatus.NO_SHOW),
        (
            "Tico",
            "ATL · circuito sensorial",
            ReservationStatus.ATTENDED
            if sessions["ATL · circuito sensorial"].ends_at <= now
            else ReservationStatus.BOOKED,
        ),
        ("Baga", "ATL · grupo pequeno", ReservationStatus.BOOKED),
        ("Pingo", "ATL · sessão cancelada", ReservationStatus.CANCELLED),
    ):
        purchase = seed_entitlement(pack, dogs[name], EntitlementStatus.ACTIVE, now, end=83)
        reservation = ActivityReservation.objects.create(
            session=sessions[session_name],
            entitlement=purchase,
            pet=dogs[name],
            status=status,
            created_by=operator,
            cancelled_at=now if status == ReservationStatus.CANCELLED else None,
        )
        ActivityReservationEvent.objects.create(
            reservation=reservation, actor=operator, to_status=status
        )
        ActivityReservation.objects.filter(pk=reservation.pk).update(
            created_at=min(now, reservation.session.starts_at - timedelta(days=1))
        )
        if status != ReservationStatus.CANCELLED:
            CreditLedgerEntry.objects.create(
                entitlement=purchase,
                delta=-1,
                reason=LedgerReason.RESERVATION,
                idempotency_key=f"demo-reservation-{reservation.pk}",
                created_by=operator,
            )

    for name, status in (
        ("Pipa", ServiceFulfilmentStatus.REQUESTED),
        ("Figo", ServiceFulfilmentStatus.SCHEDULED),
        ("Tico", ServiceFulfilmentStatus.COMPLETED),
        ("Nuvem", ServiceFulfilmentStatus.CANCELLED),
        ("Baga", ServiceFulfilmentStatus.AWAITING_PAYMENT),
    ):
        pending = status == ServiceFulfilmentStatus.AWAITING_PAYMENT
        purchase_status = EntitlementStatus.PENDING if pending else EntitlementStatus.ACTIVE
        purchase = seed_entitlement(grooming, dogs[name], purchase_status, now)
        fulfilled_at = {
            ServiceFulfilmentStatus.SCHEDULED: at_hour(today + timedelta(days=4), 11),
            ServiceFulfilmentStatus.COMPLETED: at_hour(today - timedelta(days=2), 14),
        }.get(status)
        finished = status == ServiceFulfilmentStatus.COMPLETED
        cancelled = status == ServiceFulfilmentStatus.CANCELLED
        end_time = fulfilled_at + timedelta(hours=1) if fulfilled_at else None
        consumes_credit = not (pending or cancelled)
        fulfilment = ServiceFulfilment.objects.create(
            entitlement=purchase,
            pet=dogs[name],
            status=status,
            preferred_date=(timezone.localdate(fulfilled_at) if fulfilled_at else today),
            scheduled_starts_at=fulfilled_at,
            scheduled_ends_at=end_time,
            completed_at=end_time if finished else None,
            completed_by=operator if finished else None,
            cancelled_at=now - timedelta(days=1) if cancelled else None,
            consumes_entitlement_use=consumes_credit,
            customer_notes="Pedido fictício de banho e escovagem.",
            created_by=dogs[name].owner.user,
        )
        event = ServiceFulfilmentEvent.objects.create(
            fulfilment=fulfilment,
            actor=operator,
            to_status=status,
            reason="Histórico fictício do pedido de serviço.",
        )
        if finished or cancelled:
            finished_at = fulfilment.completed_at or fulfilment.cancelled_at
            ServiceFulfilment.objects.filter(pk=fulfilment.pk).update(
                created_at=finished_at - timedelta(days=1)
            )
            ServiceFulfilmentEvent.objects.filter(pk=event.pk).update(created_at=finished_at)
        if consumes_credit:
            CreditLedgerEntry.objects.create(
                entitlement=purchase,
                delta=-1,
                reason=LedgerReason.RESERVATION,
                idempotency_key=f"demo-service-fulfilment-{fulfilment.pk}",
            )


def seed_additional_promotions(pack, grooming, dogs, now):
    for code, name, channel, start, end in (
        ("ATL5", "Cinco euros no pack ATL", SaleChannel.PACK, -2, 23),
        ("BANHO5", "Oferta futura de banho", SaleChannel.ONE_OFF, 10, 35),
        ("INVERNO5", "Campanha terminada", SaleChannel.DATE_RANGE, -30, -10),
    ):
        promotion = Promotion.objects.create(
            code=code,
            name=name,
            discount_type=DiscountType.FIXED,
            value=Decimal("5.00"),
            eligible_sale_channels=[channel],
            starts_at=now + timedelta(days=start),
            ends_at=now + timedelta(days=end),
        )
        if channel == SaleChannel.PACK:
            promotion.catalog_offers.add(pack.catalog_offer)
        if channel == SaleChannel.ONE_OFF:
            promotion.catalog_offers.add(grooming.catalog_offer)
            promotion.customers.add(dogs["Pipa"].owner)


def seed_catalog_copy_and_prices(pack, subscription, grooming):
    from activities.tests.factories import create_offering

    day = create_offering(
        catalog_type=pack.catalog_type,
        mode=OfferingMode.ONE_OFF,
        remote_id="demo-atl-day",
    )
    item = day.catalog_item
    item.item_code = "DEMO-ATL-DIA"
    item.is_public = item.is_configured = True
    item.save()

    for offering, pt, en in (
        (
            pack,
            "Dias em grupo com brincadeira no exterior e pausas para descansar.",
            "Group daycare with outdoor play and time to rest.",
        ),
        (
            subscription,
            "Aulas em grupo para melhorar a comunicação entre o cão e o tutor.",
            "Group classes to improve communication between dogs and their owners.",
        ),
        (
            grooming,
            "Cuidados de higiene ajustados ao pelo e ao ritmo de cada cão.",
            "Coat care tailored to each dog's needs and pace.",
        ),
    ):
        catalog_type = offering.catalog_type
        catalog_type.description_pt, catalog_type.description_en = pt, en
        catalog_type.save(update_fields=("description_pt", "description_en"))

    for offering, price, name_pt, name_en, description_pt, description_en in (
        (
            day,
            "15.00",
            "Um dia de ATL",
            "Single day of daycare",
            "Reserve um dia de brincadeira e descanso com o grupo.",
            "Book one day of play and rest with the group.",
        ),
        (
            pack,
            "49.90",
            "Pack de 5 dias de ATL",
            "Five-day daycare pack",
            "Escolha no calendário as datas que se ajustam à sua rotina.",
            "Choose daycare dates that fit your routine.",
        ),
        (
            subscription,
            "69.00",
            "Mensalidade de treino",
            "Training membership",
            "Exercícios de atenção, chamada e passeio à trela.",
            "Exercises for focus, recall and walking on a lead.",
        ),
        (
            grooming,
            "24.50",
            "Banho e escovagem",
            "Bath and brush",
            "Inclui banho, secagem e escovagem. Indique o dia que prefere no pedido.",
            "Includes a bath, drying and brushing. Tell us your preferred date in the request.",
        ),
    ):
        offer = offering.catalog_offer
        offer.name_pt, offer.name_en = name_pt, name_en
        offer.description_pt, offer.description_en = description_pt, description_en
        offer.save(update_fields=("name_pt", "name_en", "description_pt", "description_en"))
        amount = Decimal(price)
        item = offering.catalog_item
        item.name = name_pt
        item.description = description_pt
        item.unit_price_eur = amount
        item.save(update_fields=("name", "description", "unit_price_eur"))
        ServiceEntitlement.objects.filter(offering=offering).update(
            item_name_snapshot=name_pt,
            commercial_names_snapshot={"pt": name_pt, "en": name_en},
            unit_price_eur_snapshot=amount,
        )
        SubscriptionCycle.objects.filter(entitlement__offering=offering).update(amount_eur=amount)

    for code, pt, en in (
        (
            "HOTEL-CI",
            "Cama elevada entre divisórias de madeira.",
            "A raised bed between wooden partitions.",
        ),
        (
            "HOTEL-CE",
            "Espaço coberto com frente em rede metálica.",
            "Covered space with a wire-mesh front.",
        ),
        (
            "HOTEL-EF",
            "Sofá para descansar num ambiente de casa.",
            "A sofa to rest on in a home setting.",
        ),
        (
            "DEMO-PASSEIO",
            "Um passeio acompanhado durante a estadia no hotel.",
            "A guided walk during the hotel stay.",
        ),
    ):
        CatalogOffer.objects.filter(catalog_item__item_code=code).update(
            description_pt=pt,
            description_en=en,
        )
    return day


def seed_contact_requests(now):
    subjects = {subject.name_en: subject for subject in ContactSubject.objects.all()}
    for name, email, subject, message, days_ago, read in (
        (
            "Clara Exemplo",
            "clara.demo@example.invalid",
            "Hotel Questions",
            "Pedido de demonstração. Que informação devo trazer para a primeira estadia do cão?",
            0,
            False,
        ),
        (
            "Nuno Exemplo",
            "nuno.demo@example.invalid",
            "Dog Daycare",
            "Pedido de demonstração. Gostava de conhecer o ATL antes de comprar um pack.",
            2,
            True,
        ),
        (
            "Alex Example",
            "alex.demo@example.invalid",
            "Training and Classes",
            "Demo enquiry. Which class should we book to practise walking on a lead?",
            4,
            False,
        ),
    ):
        created_at = now - timedelta(days=days_ago)
        contact = ContactRequest.objects.create(
            name=name,
            email=email,
            phone="000000000",
            subject=subjects[subject],
            message=message,
            read_at=created_at + timedelta(hours=3) if read else None,
        )
        ContactRequest.objects.filter(pk=contact.pk).update(created_at=created_at)


def seed_example_documents(today):
    for kind, name_pt, name_en, section_pt, section_en, text_pt, text_en in (
        (
            LegalDocument.DocumentType.TERMS,
            "Termos e condições de exemplo",
            "Sample terms and conditions",
            "Reservas de exemplo",
            "Sample bookings",
            "Experimente uma reserva com dados fictícios. A demo offline não gera cobranças.",
            "Try making a booking with fictional data. The offline demo does not charge you.",
        ),
        (
            LegalDocument.DocumentType.PRIVACY,
            "Política de privacidade de exemplo",
            "Sample privacy policy",
            "Dados de exemplo",
            "Sample data",
            "Use dados fictícios nos formulários. A demo offline não gera cobranças.",
            "Use fictional data in forms. The offline demo does not charge you.",
        ),
    ):
        document = LegalDocument.objects.create(
            doc_type=kind,
            name_pt=name_pt,
            name_en=name_en,
            heading_pt="Exemplo da demo local para testar a interface.",
            heading_en="Local demo example for testing the interface.",
            effective_date=today,
        )
        section = LegalDocumentSection.objects.create(
            document=document, title_pt=section_pt, title_en=section_en
        )
        LegalDocumentSectionLineItem.objects.create(
            section=section, text_pt=text_pt, text_en=text_en
        )


def validate_daily_demo():
    for model in (
        CatalogOffer,
        Booking,
        BookingStay,
        BookingService,
        BookingRefund,
        PaymentAttempt,
        ServiceEntitlement,
        SubscriptionCycle,
        ActivitySession,
        ActivityReservation,
        ServiceFulfilment,
        ServiceFulfilmentEvent,
        AddOnAvailability,
        ContactRequest,
        LegalDocument,
        LegalDocumentSection,
        LegalDocumentSectionLineItem,
        Promotion,
    ):
        for instance in model.objects.iterator():
            try:
                instance.full_clean()
            except ValidationError as error:
                raise RuntimeError(
                    f"Invalid demo {model.__name__} #{instance.pk}: {error}"
                ) from error
    for booking in Booking.objects.all():
        pets = list(booking.stays.values_list("pet_id", flat=True))
        if len(pets) != len(set(pets)):
            raise RuntimeError(f"Demo booking #{booking.pk} lists the same dog twice.")
        ensure_booking_capacity_available(booking)
    sessions = ActivitySession.objects.select_related("catalog_type").prefetch_related("trainers")
    for session in sessions:
        start = timezone.localtime(session.starts_at)
        end = timezone.localtime(session.ends_at)
        if start.date() != end.date() or start.time() < time(8) or end.time() > time(19):
            raise RuntimeError(f"Demo session #{session.pk} must be during the day.")
        if not session.trainers.all():
            raise RuntimeError(f"Demo session #{session.pk} needs a trainer.")
        if is_closed(session.catalog_type, session.starts_at, session.ends_at):
            raise RuntimeError(f"Demo session #{session.pk} falls during a closure.")
        if not session.is_cancelled and trainers_have_conflict(
            session.trainers.all(),
            session.starts_at,
            session.ends_at,
            exclude_session_id=session.pk,
        ):
            raise RuntimeError(f"Demo session #{session.pk} overlaps a trainer's schedule.")


def seed_daily_demo():
    """Populate only a new migrated database in the existing offline demo sandbox."""
    require_isolated_demo()
    if get_user_model().objects.exists() or Booking.objects.exists():
        raise RuntimeError("The daily demo seed requires a fresh migrated SQLite database.")

    from tests.e2e import seed_data
    from tests.e2e.demo_documents import seed_demo_documents

    now = timezone.now()
    today = timezone.localdate(now)
    with transaction.atomic(), translation.override("pt"):
        CatalogType.objects.filter(slug="hotel").update(default_capacity=2)
        administrator, operator, customer, dog = seed_data.seed_users()
        for user, first_name in ((administrator, "Admin"), (operator, "Marta")):
            user.first_name = first_name
            user.last_name = "Exemplo"
            user.save(update_fields=("first_name", "last_name"))
        first_booking = seed_data.seed_hotel(customer, dog)
        pack, subscription, grooming = seed_data.seed_activities(
            customer,
            dog,
            session_factory=partial(seed_daytime_session, today=today, operator=operator),
        )
        seed_data.seed_demo_catalog(first_booking)
        seed_data.seed_demo_presentation(first_booking, customer, dog, pack, subscription, grooming)
        seed_data.seed_demo_unclaimed_toconline_item()
        day = seed_catalog_copy_and_prices(pack, subscription, grooming)
        _, demo_refund = seed_demo_documents(customer)
        EntitlementRefund.objects.filter(pk=demo_refund.pk).update(requested_at=F("refunded_at"))

        dogs = seed_tutors(today)
        seed_dog_profiles(dogs)
        seed_hotel_history(dogs, operator, now, first_booking)
        sessions = seed_programme(pack, subscription, operator, today)
        seed_activity_history(dogs, pack, subscription, grooming, sessions, operator, now)
        seed_entitlement(day, dogs["Figo"], EntitlementStatus.PENDING, now)
        ServiceEntitlement.objects.filter(paid_at__isnull=False).update(created_at=F("paid_at"))
        seed_additional_promotions(pack, grooming, dogs, now)
        seed_contact_requests(now)
        seed_example_documents(today)
        AddOnAvailability.objects.create(
            add_on=grooming.catalog_offer, target_type=pack.catalog_type
        )
        validate_daily_demo()
