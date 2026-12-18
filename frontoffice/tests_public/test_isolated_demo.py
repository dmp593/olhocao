import os
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.test import SimpleTestCase

from scripts.isolated_e2e import PROJECT_ROOT, isolated_environment


class IsolatedDemoTests(SimpleTestCase):
    def test_environment_discards_credentials_and_keeps_paths_private(self):
        with TemporaryDirectory() as name:
            directory = Path(name)
            with patch.dict(
                os.environ,
                {
                    "EASYPAY_API_KEY": "secret",
                    "DATABASE_URL": "postgres://outside.invalid/real",
                    "DJANGO_ENV_FILE": "/tmp/real.env",
                    "DJANGO_SETTINGS_MODULE": "external.settings",
                },
            ):
                env = isolated_environment(directory, port=18842, demo=True)
            self.assertNotIn("EASYPAY_API_KEY", env)
            self.assertNotIn("DJANGO_SETTINGS_MODULE", env)
            self.assertEqual(env["DJANGO_ENV_FILE"], "/dev/null")
            self.assertEqual(env["DATABASE_URL"], f"sqlite:///{directory / 'db.sqlite3'}")
            self.assertEqual(env["MEDIA_ROOT"], str(directory / "media"))
            self.assertEqual(env["E2E_DEMO_MODE"], "True")

    def test_network_guard_loads_in_child_and_blocks_external_dns(self):
        with TemporaryDirectory() as name:
            env = isolated_environment(Path(name), port=18842, demo=True)
            check = """
import sitecustomize, socket
assert socket.socket.connect is sitecustomize._blocked_connection
try:
    socket.getaddrinfo('outside.invalid', 443)
except socket.gaierror:
    pass
else:
    raise AssertionError('external DNS was allowed')
"""
            subprocess.run([sys.executable, "-c", check], cwd=PROJECT_ROOT, env=env, check=True)

    def test_cookie_names_are_isolated_only_in_explicit_debug_demo(self):
        with TemporaryDirectory() as name:
            env = isolated_environment(Path(name), port=18842, demo=True)
            env["DJANGO_SETTINGS_MODULE"] = "olhocao.settings"
            check = (
                "from django.conf import settings; "
                "print(settings.SESSION_COOKIE_NAME, settings.CSRF_COOKIE_NAME)"
            )
            for debug, testing, demo, expected in (
                ("True", "True", "True", "olhocao_demo_sessionid olhocao_demo_csrftoken"),
                ("True", "True", "False", "sessionid csrftoken"),
                ("True", "False", "True", "sessionid csrftoken"),
                ("False", "True", "True", "sessionid csrftoken"),
            ):
                with self.subTest(debug=debug, testing=testing, demo=demo):
                    result = subprocess.run(
                        [sys.executable, "-c", check],
                        cwd=PROJECT_ROOT,
                        env={**env, "DEBUG": debug, "E2E_TESTING": testing, "E2E_DEMO_MODE": demo},
                        check=True,
                        capture_output=True,
                        text=True,
                    )
                    self.assertEqual(result.stdout.strip(), expected)

    def test_sqlite_takes_the_writer_lock_before_reading_in_an_offline_transaction(self):
        with TemporaryDirectory() as name:
            env = isolated_environment(Path(name), port=18842, demo=True)
            env["DJANGO_SETTINGS_MODULE"] = "olhocao.settings"
            check = """
import sqlite3
from contextlib import closing

import django
from django.db import connection, transaction

django.setup()
with connection.cursor() as cursor:
    cursor.execute('CREATE TABLE lock_check (value INTEGER)')
with closing(sqlite3.connect(connection.settings_dict['NAME'], timeout=0)) as rival:
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute('SELECT value FROM lock_check')
        assert cursor.fetchall() == []
        try:
            rival.execute('BEGIN IMMEDIATE')
        except sqlite3.OperationalError as error:
            assert error.sqlite_errorcode == sqlite3.SQLITE_BUSY, error
        else:
            raise AssertionError('The reader did not hold the writer lock')
        cursor.execute('INSERT INTO lock_check VALUES (1)')
    with rival:
        rival.execute('INSERT INTO lock_check VALUES (2)')
    assert rival.execute('SELECT value FROM lock_check ORDER BY value').fetchall() == [(1,), (2,)]
"""
            subprocess.run([sys.executable, "-c", check], cwd=PROJECT_ROOT, env=env, check=True)

    def test_transaction_mode_only_applies_to_isolated_debug_sqlite(self):
        with TemporaryDirectory() as name:
            directory = Path(name)
            env = isolated_environment(directory, port=18842, demo=False)
            env["DJANGO_SETTINGS_MODULE"] = "olhocao.settings"
            check = (
                "from django.conf import settings; "
                "print(settings.DATABASES['default'].get('OPTIONS', {}).get('transaction_mode'))"
            )
            for overrides, expected in (
                ({}, "IMMEDIATE"),
                ({"E2E_TESTING": "False"}, "None"),
                ({"DEBUG": "False"}, "None"),
                ({"DJANGO_ENV_FILE": str(directory / "unused.env")}, "None"),
                ({"DATABASE_URL": "mysql://unused@127.0.0.1/unused"}, "None"),
            ):
                with self.subTest(overrides=overrides):
                    result = subprocess.run(
                        [sys.executable, "-c", check],
                        cwd=PROJECT_ROOT,
                        env={**env, **overrides},
                        capture_output=True,
                        text=True,
                        check=True,
                    )
                    self.assertEqual(result.stdout.strip(), expected)
