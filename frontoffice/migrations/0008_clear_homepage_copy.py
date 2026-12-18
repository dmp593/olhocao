"""Refresh only untouched, recognisable factory copy on the public homepage."""

from django.db import migrations

# Each replacement checks all three stored values, not the currently active language.
# Identifiers are the stable factory attributes from 0005; updated_by also protects edits.
CHANGES = (
    (
        "SiteSettings",
        {"pk": 1},
        "home_services_subtitle",
        (
            "Simple online management for customers, with the operational detail our team needs.",
            "Simple online management for customers, with the operational detail our team needs.",
            "Gestão online simples para os clientes, com o detalhe operacional de "
            "que a nossa equipa precisa.",
        ),
        (
            "Explore hotel stays, daycare, training and grooming for your dog.",
            "Explore hotel stays, daycare, training and grooming for your dog.",
            "Conheça o hotel, o ATL, o treino e os cuidados de higiene para o seu cão.",
        ),
    ),
    (
        "ServiceHighlight",
        {"icon": "hotel", "order": 0, "title_en": "Dog hotel", "title_pt": "Hotel canino"},
        "description",
        (
            "Overnight stays with each dog's care information available to the team.",
            "Overnight stays with each dog's care information available to the team.",
            "Estadias com a informação de cuidados de cada cão disponível para a equipa.",
        ),
        (
            "Overnight stays with your dog's care details shared with the team.",
            "Overnight stays with your dog's care details shared with the team.",
            "Estadias com os cuidados do seu cão partilhados com a equipa.",
        ),
    ),
    (
        "ServiceHighlight",
        {"icon": "daycare", "order": 1, "title_en": "Dog daycare", "title_pt": "ATL canino"},
        "description",
        (
            "Scheduled sessions with controlled capacity and configurable access.",
            "Scheduled sessions with controlled capacity and configurable access.",
            "Sessões agendadas com capacidade controlada e acessos configuráveis.",
        ),
        (
            "Daycare sessions for your dog's routine.",
            "Daycare sessions for your dog's routine.",
            "Sessões de ATL para a rotina do seu cão.",
        ),
    ),
    (
        "ServiceHighlight",
        {"icon": "daycare", "order": 1, "title_en": "Dog daycare", "title_pt": "ATL canino"},
        "features",
        (
            "Session packs\nRecurring weekly plans\nCustomer-managed schedule",
            "Session packs\nRecurring weekly plans\nCustomer-managed schedule",
            "Packs de sessões\nPlanos semanais recorrentes\nAgenda gerida pelo cliente",
        ),
        (
            "Session packs\nRecurring plans\nOnline reservations",
            "Session packs\nRecurring plans\nOnline reservations",
            "Packs de sessões\nPlanos recorrentes\nReservas online",
        ),
    ),
    (
        "ServiceHighlight",
        {
            "icon": "training",
            "order": 2,
            "title_en": "Training and obedience",
            "title_pt": "Treino e obediência",
        },
        "features",
        (
            "Clear service level\nWeekly usage limits\nOnline reservations",
            "Clear service level\nWeekly usage limits\nOnline reservations",
            "Nível de serviço claro\nLimites de utilização semanais\nReservas online",
        ),
        (
            "Session packs\nRecurring plans\nOnline reservations",
            "Session packs\nRecurring plans\nOnline reservations",
            "Packs de sessões\nPlanos recorrentes\nReservas online",
        ),
    ),
    (
        "ServiceHighlight",
        {
            "icon": "grooming",
            "order": 3,
            "title_en": "Baths and grooming",
            "title_pt": "Banhos e grooming",
        },
        "description",
        (
            "Care services managed centrally in the Olhó Cão catalog.",
            "Care services managed centrally in the Olhó Cão catalog.",
            "Serviços de cuidado geridos centralmente no catálogo do Olhó Cão.",
        ),
        (
            "Bath and grooming services for your dog.",
            "Bath and grooming services for your dog.",
            "Banhos e cuidados de higiene para o seu cão.",
        ),
    ),
    (
        "Testimonial",
        {
            "order": 0,
            "headline_en": "Individual attention",
            "headline_pt": "Atenção individual",
            "static_image_path": "images/testimonials/golden-retriever.webp",
        },
        "body",
        (
            "Medication, allergies, routines and special notes stay visible to the "
            "operational team.",
            "Medication, allergies, routines and special notes stay visible to the "
            "operational team.",
            "Medicação, alergias, rotinas e notas especiais permanecem visíveis "
            "para a equipa operacional.",
        ),
        (
            "Share your dog's medication, allergies, routines and care notes with the team.",
            "Share your dog's medication, allergies, routines and care notes with the team.",
            "Partilhe com a equipa a medicação, alergias, rotinas e cuidados do seu cão.",
        ),
    ),
    (
        "Testimonial",
        {
            "order": 1,
            "headline_en": "Safe socialization",
            "headline_pt": "Socialização segura",
            "static_image_path": "images/testimonials/white-shepherd.webp",
        },
        "body",
        (
            "Session capacity and service compatibility are checked before each "
            "reservation is accepted.",
            "Session capacity and service compatibility are checked before each "
            "reservation is accepted.",
            "A capacidade da sessão e a compatibilidade do serviço são verificadas "
            "antes de cada reserva.",
        ),
        (
            "Reservations depend on session availability and service compatibility.",
            "Reservations depend on session availability and service compatibility.",
            "As reservas dependem da disponibilidade da sessão e da compatibilidade do serviço.",
        ),
    ),
    (
        "Testimonial",
        {
            "order": 2,
            "headline_en": "Simple communication",
            "headline_pt": "Comunicação simples",
            "static_image_path": "images/testimonials/border-collie.webp",
        },
        "body",
        (
            "Customers manage bookings and plans online, while the team can assist "
            "whenever needed.",
            "Customers manage bookings and plans online, while the team can assist "
            "whenever needed.",
            "Os clientes gerem reservas e planos online, com apoio da equipa "
            "sempre que necessário.",
        ),
        (
            "Manage your bookings and plans online, with support from our team.",
            "Manage your bookings and plans online, with support from our team.",
            "Gira as suas reservas e planos online, com o apoio da nossa equipa.",
        ),
    ),
    (
        "HomeSlide",
        {
            "kind": "benefit",
            "order": 5,
            "title_en": "Play and movement",
            "title_pt": "Brincadeira e movimento",
            "static_image_path": "images/services/park-play.webp",
        },
        "description",
        (
            "Activities adjusted to the session, the group and the needs recorded for each dog.",
            "Activities adjusted to the session, the group and the needs recorded for each dog.",
            "Atividades adaptadas à sessão, ao grupo e às necessidades registadas de cada cão.",
        ),
        (
            "Activities adapted to the session, the group and each dog's needs.",
            "Activities adapted to the session, the group and each dog's needs.",
            "Atividades adaptadas à sessão, ao grupo e às necessidades de cada cão.",
        ),
    ),
)


def replace_copy(apps, schema_editor, *, reverse=False):
    for model_name, identity, field, old, new in CHANGES:
        source, target = (new, old) if reverse else (old, new)
        fields = (field, f"{field}_en", f"{field}_pt")
        filters = {**identity, "updated_by__isnull": True, **dict(zip(fields, source, strict=True))}
        model = apps.get_model("frontoffice", model_name)
        model.objects.using(schema_editor.connection.alias).filter(**filters).update(
            **dict(zip(fields, target, strict=True))
        )


def forwards(apps, schema_editor):
    replace_copy(apps, schema_editor)


def backwards(apps, schema_editor):
    replace_copy(apps, schema_editor, reverse=True)


class Migration(migrations.Migration):
    dependencies = [("frontoffice", "0007_portable_site_settings_key")]
    operations = [migrations.RunPython(forwards, backwards)]
