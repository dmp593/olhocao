"""Verify that demo-only integrations run in the offline development server."""

import os
import socket
import sqlite3
import stat
import sys
from contextlib import closing
from pathlib import Path
from urllib.parse import urlsplit

DEMO_APPLICATION_ID = 0x4F4C484F
DEMO_PET_PROFILE_DIRECTORY = "demo-pet-profiles"
PROJECT_ROOT = Path(__file__).resolve().parent.parent


def installed_demo_media_root(project_root, *, create=False):
    """Use a private uploads directory inside the checkout, with no linked parents."""
    directory = project_root
    for name in (".demo", "daily", "media"):
        directory /= name
        if create:
            directory.mkdir(mode=0o700, exist_ok=True)
        info = directory.lstat()
        mode = stat.S_IMODE(info.st_mode)
        if (
            not stat.S_ISDIR(info.st_mode)
            or info.st_uid != os.getuid()
            or (mode & 0o022 if name == ".demo" else mode != 0o700)
        ):
            raise RuntimeError(f"Unsafe demo directory: {directory}. Set permissions to 0700.")
    return directory


def verify_installed_demo_uploads(directory):
    """Reject pre-existing entries that could escape the private uploads directory."""
    for entry in directory.rglob("*"):
        info = entry.lstat()
        is_file = stat.S_ISREG(info.st_mode) and info.st_nlink == 1
        if (
            not (is_file or stat.S_ISDIR(info.st_mode))
            or info.st_uid != os.getuid()
            or info.st_mode & 0o022
        ):
            raise RuntimeError(f"Unsafe entry in the demo uploads directory: {entry}")


def is_installed_demo_database(database_path):
    if database_path != PROJECT_ROOT / "db.sqlite3" or database_path.is_symlink():
        return False
    try:
        info = database_path.stat()
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_nlink != 1
            or stat.S_IMODE(info.st_mode) != 0o600
        ):
            return False
        with closing(sqlite3.connect(f"{database_path.as_uri()}?mode=ro", uri=True)) as database:
            return database.execute("PRAGMA application_id").fetchone() == (DEMO_APPLICATION_ID,)
    except (OSError, sqlite3.Error):
        return False


def require_isolated_demo(*, allow_installed_database=False):
    from django.conf import settings

    guard = sys.modules.get("sitecustomize")
    expected_guard = Path(__file__).with_name("e2e_guard") / "sitecustomize.py"
    block = getattr(guard, "_blocked_connection", None)
    if (
        not settings.DEBUG
        or os.environ.get("E2E_TESTING") != "True"
        or os.environ.get("E2E_DEMO_MODE") != "True"
        or os.environ.get("DJANGO_ENV_FILE") != "/dev/null"
        or settings.EASYPAY_ENVIRONMENT != "sandbox"
        or settings.MAILERS["default"]["BACKEND"] != "django.core.mail.backends.locmem.EmailBackend"
        or not guard
        or Path(getattr(guard, "__file__", "")).resolve() != expected_guard.resolve()
        or block is None
        or socket.socket.connect is not block
        or socket.socket.connect_ex is not block
        or socket.socket.sendto is not block
        or socket.create_connection is not block
        or socket.getaddrinfo is not getattr(guard, "_local_addresses_only", None)
    ):
        raise RuntimeError("Demo documents require the isolated offline demo environment.")

    origin = urlsplit(settings.PUBLIC_BASE_URL)
    if (
        origin.scheme != "http"
        or origin.hostname != "127.0.0.1"
        or origin.username is not None
        or not set(settings.ALLOWED_HOSTS) <= {"127.0.0.1", "localhost"}
    ):
        raise RuntimeError("Demo documents require the loopback server.")

    if set(settings.DATABASES) != {"default"}:
        raise RuntimeError("Demo documents require the isolated SQLite database.")
    database = settings.DATABASES["default"]
    database_path = Path(database["NAME"])
    media_root = Path(settings.MEDIA_ROOT)
    static_root = Path(settings.STATIC_ROOT)
    directory = static_root.parent
    if (
        database["ENGINE"] != "django.db.backends.sqlite3"
        or directory.is_symlink()
        or directory.resolve().parent != Path("/tmp").resolve()
        or not directory.name.startswith("olhocao-isolated-")
        or not directory.is_dir()
        or directory.stat().st_uid != os.getuid()
        or stat.S_IMODE(directory.stat().st_mode) != 0o700
        or static_root.is_symlink()
        or static_root != directory / "static"
    ):
        raise RuntimeError("Demo documents require the isolated SQLite database.")

    if (
        database_path == directory / "db.sqlite3"
        and not database_path.is_symlink()
        and database_path.is_file()
        and media_root == directory / "media"
        and not media_root.is_symlink()
    ):
        return
    if (
        allow_installed_database
        and os.environ.get("E2E_INSTALLED_DEMO") == "True"
        and origin.port == 8001
        and is_installed_demo_database(database_path)
        and media_root == installed_demo_media_root(PROJECT_ROOT)
    ):
        return
    raise RuntimeError("Demo documents require the isolated SQLite database.")
