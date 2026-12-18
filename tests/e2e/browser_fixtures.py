"""Prepare dated demo scenarios for the isolated Playwright server."""

from django.contrib.auth import get_user_model
from django.db import transaction

from hotel.services.bookings import available_stays
from scripts.daily_demo_data import seed_daily_demo
from scripts.demo_environment import require_isolated_demo


def seed_browser_fixture(fixture):
    if fixture not in {"daily", "capacity", "empty"}:
        raise ValueError(f"Unknown browser fixture: {fixture}")
    require_isolated_demo()
    with transaction.atomic():
        seed_daily_demo()

        if fixture == "capacity":
            offer = available_stays().first()
            offer.catalog_type.default_capacity = 1
            offer.catalog_type.save(update_fields=("default_capacity",))
        elif fixture == "empty":
            available_stays().update(is_public=False)
            user = get_user_model().objects.get(username="demo-sem-caes")
            user.username = "no-dogs-test"
            user.set_password("test-password-123")
            user.save(update_fields=("username", "password"))
