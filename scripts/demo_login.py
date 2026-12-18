"""Expose fictional sign-in profiles to the guarded daily demo process."""

from pathlib import Path
from typing import NamedTuple

from django.conf import settings

from scripts.demo_environment import is_installed_demo_database, require_isolated_demo

TUTOR_PASSWORD = "demo-tutor-password"


class TestAccount(NamedTuple):
    username: str
    password: str
    name: str
    scenario_pt: str
    scenario_en: str


TEST_ACCOUNTS = (
    TestAccount(
        "e2e-admin",
        "e2e-admin-password",
        "Admin",
        "Administração e gestão do site",
        "Site administration and management",
    ),
    TestAccount(
        "e2e-operator",
        "e2e-operator-password",
        "Marta",
        "Operação, calendário e pedidos de contacto",
        "Operations, calendar and enquiries",
    ),
    TestAccount(
        "e2e-customer",
        "test-password-123",
        "Joana",
        "Dois cães, reserva #1 e documentos de exemplo",
        "Two dogs, booking #1 and sample documents",
    ),
    TestAccount(
        "demo-ines",
        TUTOR_PASSWORD,
        "Inês",
        "Estadia para dois cães, mensalidade e banhos",
        "Two dogs on one stay, membership and grooming",
    ),
    TestAccount(
        "demo-miguel",
        TUTOR_PASSWORD,
        "Miguel",
        "Estadia em curso e histórico de treino",
        "Current stay and training history",
    ),
    TestAccount(
        "demo-rita",
        TUTOR_PASSWORD,
        "Rita",
        "Estorno e mensalidade cancelada",
        "Refund and cancelled membership",
    ),
    TestAccount(
        "demo-tiago",
        TUTOR_PASSWORD,
        "Tiago",
        "Pagamento e mensalidade expirados",
        "Expired payment and membership",
    ),
    TestAccount(
        "demo-sem-caes",
        TUTOR_PASSWORD,
        "Lara",
        "Conta sem cães nem compras",
        "Account with no dogs or purchases",
    ),
)


def configure_installed_demo_login():
    require_isolated_demo(allow_installed_database=True)
    if not is_installed_demo_database(Path(settings.DATABASES["default"]["NAME"])):
        raise RuntimeError("The test account picker requires the installed daily demo.")

    from accounts.views import RoleAwareLoginView

    settings.TEMPLATES[0]["DIRS"].insert(0, Path(__file__).with_name("demo_templates"))
    RoleAwareLoginView.template_name = "demo/login.html"
    RoleAwareLoginView.extra_context = {"test_accounts": TEST_ACCOUNTS}
