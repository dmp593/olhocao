"""Run the loopback-only demo with locally generated sample documents."""

# Initialize Django before importing models.
# ruff: noqa: E402

import argparse
import os
import sys
from pathlib import Path

import django
from django.conf import settings
from django.core.management import execute_from_command_line

from scripts.demo_environment import require_isolated_demo, verify_installed_demo_uploads

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("port", type=int)
    parser.add_argument("--installed", action="store_true")
    args = parser.parse_args()
    if not 1024 <= args.port <= 65535 or (args.installed and args.port != 8001):
        parser.error(
            "The installed demo must use port 8001. Other demos require a port from 1024 to 65535."
        )

    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "olhocao.settings")
    require_isolated_demo(allow_installed_database=args.installed)
    django.setup()

    from accounts.models import CustomerProfile
    from tests.e2e.demo_documents import DEMO_USERNAME, demo_documents_gateway, seed_demo_documents

    runserver_args = [sys.argv[0], "runserver", f"127.0.0.1:{args.port}"]
    if args.installed:
        from scripts.demo_login import configure_installed_demo_login

        configure_installed_demo_login()
        verify_installed_demo_uploads(Path(settings.MEDIA_ROOT))
    else:
        seed_demo_documents(CustomerProfile.objects.get(user__username=DEMO_USERNAME))
        runserver_args.append("--noreload")
    with demo_documents_gateway(allow_installed_database=args.installed):
        execute_from_command_line(runserver_args)
