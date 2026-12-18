import shutil
import socket
import sqlite3
import stat
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from PIL import Image

from scripts.demo_environment import (
    DEMO_PET_PROFILE_DIRECTORY,
    installed_demo_media_root,
    is_installed_demo_database,
    verify_installed_demo_uploads,
)
from scripts.isolated_e2e import PROJECT_ROOT, isolated_environment
from scripts.refresh_demo_database import (
    build_database,
    install_demo_database,
    replace_database,
    reserve_install_port,
)

CHECKOUT_NOTICE_CHECKS = """
from datetime import timedelta
from django.utils import timezone
from activities.models import ServiceOffering
from catalog.models import CatalogOffer
from pets.models import Pet
client = Client(HTTP_HOST='127.0.0.1')
assert client.login(username='e2e-customer', password='test-password-123')
pet = Pet.objects.filter(owner__user__username='e2e-customer').first()
hotel = CatalogOffer.objects.get(catalog_item__item_code='HOTEL-CI')
pack = ServiceOffering.objects.get(catalog_offer__catalog_item__item_code='DEMO-ATL-5')
start = timezone.localdate() + timedelta(days=17)
selection = {'offer_id': hotel.pk, 'pet_ids': [pet.pk], 'start_date': start.isoformat(),
             'end_date': (start + timedelta(days=2)).isoformat()}
assert client.post(reverse('hotel:booking_stay'), selection).status_code == 302
token = client.session['booking_data']['intent_token']
next_page = client.post(reverse('hotel:booking_services'), {'intent_token': token})
assert next_page.status_code == 302 and next_page.url == reverse('hotel:booking_review')
for language, notice, retry_notice in (
    ('pt', 'Podes rever preços e descontos.', 'Podes consultar o estado da reserva.'),
    ('en', 'You can review prices and discounts.', 'You can review the booking status.'),
):
    client.cookies[settings.LANGUAGE_COOKIE_NAME] = language
    for path, wants in (
        (reverse('activities:purchase', args=(pack.pk,)), notice),
        (reverse('hotel:booking_review'), notice),
        (reverse('hotel:booking_retry', args=(1,)), retry_notice),
    ):
        page = client.get(path)
        assert page.status_code == 200, (path, page.status_code)
        html = page.content.decode()
        assert html.count('data-demo-payment-notice') == int(expected_notice), path
        assert (wants in html) == expected_notice, path
"""


class DemoInstallPortTests(TestCase):
    def test_refuses_a_running_server_even_when_the_server_reuses_addresses(self):
        for host in ("127.0.0.1", "0.0.0.0"):
            with self.subTest(host=host), socket.socket() as server:
                server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                server.bind((host, 0))
                server.listen(1)
                port = server.getsockname()[1]
                with self.assertRaisesRegex(RuntimeError, "Stop the server"):
                    with reserve_install_port(port):
                        self.fail("An active listener must block installation.")

    def test_prevents_another_listener_while_installation_holds_the_port(self):
        with reserve_install_port(0) as guard:
            port = guard.getsockname()[1]
            with self.assertRaisesRegex(RuntimeError, "Stop the server"):
                with reserve_install_port(port):
                    self.fail("Two installers must not reserve the same port.")
        with reserve_install_port(port):
            pass


class DailyDemoDatabaseTests(TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.sandbox = Path(
            cls.enterClassContext(TemporaryDirectory(prefix="olhocao-isolated-", dir="/tmp"))
        )
        (cls.sandbox / "media").mkdir(mode=0o700)
        (cls.sandbox / "static").mkdir(mode=0o700)
        cls.source = build_database(cls.sandbox)

    def test_seed_has_independent_tutors_dogs_and_financial_histories(self):
        with closing(sqlite3.connect(self.source)) as database:
            self.assertEqual(
                database.execute(
                    "SELECT username, first_name, last_name FROM auth_user "
                    "WHERE username IN ('e2e-admin', 'e2e-operator') ORDER BY username"
                ).fetchall(),
                [("e2e-admin", "Admin", "Exemplo"), ("e2e-operator", "Marta", "Exemplo")],
            )
            self.assertEqual(
                database.execute("SELECT count(*) FROM accounts_customerprofile").fetchone(), (6,)
            )
            self.assertEqual(database.execute("SELECT count(*) FROM pets_pet").fetchone(), (9,))
            self.assertEqual(
                database.execute("SELECT status FROM hotel_booking WHERE id = 1").fetchone(),
                ("pending",),
            )
            self.assertEqual(
                database.execute(
                    "SELECT DISTINCT status FROM hotel_bookingrefund ORDER BY status"
                ).fetchall(),
                [("failed",), ("pending",), ("refunded",)],
            )
            self.assertEqual(
                database.execute(
                    "SELECT count(*) FROM hotel_catalogitem WHERE item_code = 'HOTEL-EF'"
                ).fetchone(),
                (1,),
            )
            self.assertEqual(database.execute("PRAGMA foreign_key_check").fetchall(), [])
            self.assertEqual(
                database.execute(
                    "SELECT count(*), count(read_at) FROM frontoffice_contactrequest"
                ).fetchone(),
                (3, 1),
            )

    def test_seed_has_three_private_profile_photos_and_no_stay_gallery_uploads(self):
        with closing(sqlite3.connect(self.source)) as database:
            photos = database.execute(
                "SELECT name, photo FROM pets_pet WHERE photo != '' ORDER BY name"
            ).fetchall()
            self.assertEqual([name for name, _ in photos], ["Nuvem", "Pipa", "Tico"])
            self.assertEqual(
                database.execute("SELECT count(*) FROM hotel_bookingstaymedia").fetchone(), (0,)
            )
            details = database.execute(
                "SELECT medication, allergies, notes, billing_phone FROM pets_pet "
                "JOIN accounts_customerprofile ON pets_pet.owner_id = accounts_customerprofile.id "
                "WHERE pets_pet.name = 'Tico'"
            ).fetchone()
            self.assertTrue(all(details[:3]))
            self.assertEqual(details[3], "+447700900111")
        for _, name in photos:
            file = self.sandbox / "media" / name
            self.assertEqual(stat.S_IMODE(file.stat().st_mode), 0o600)
            with Image.open(file) as photo:
                self.assertEqual(photo.format, "WEBP")
                photo.verify()

    def test_install_copies_profile_photos_without_overwriting_existing_uploads(self):
        source_profiles = self.sandbox / "media" / DEMO_PET_PROFILE_DIRECTORY
        with TemporaryDirectory() as name:
            checkout = Path(name)
            uploads = installed_demo_media_root(checkout, create=True)
            earlier_upload = uploads / "previous.webp"
            earlier_upload.write_bytes(b"Already used by the local demo")
            self.assertIsNone(install_demo_database(self.source, checkout))
            profiles = uploads / DEMO_PET_PROFILE_DIRECTORY
            inode = {}
            for source_photo in source_profiles.iterdir():
                installed = profiles / source_photo.name
                self.assertEqual(installed.read_bytes(), source_photo.read_bytes())
                self.assertEqual(stat.S_IMODE(installed.stat().st_mode), 0o600)
                inode[installed] = installed.stat().st_ino

            self.assertIsNotNone(install_demo_database(self.source, checkout))
            self.assertEqual(earlier_upload.read_bytes(), b"Already used by the local demo")
            for installed, expected_inode in inode.items():
                self.assertEqual(installed.stat().st_ino, expected_inode)

    def test_install_cleans_up_only_new_profiles_if_database_publication_fails(self):
        with TemporaryDirectory() as name:
            checkout = Path(name)
            uploads = installed_demo_media_root(checkout, create=True)
            original = uploads / "previous.webp"
            original.write_bytes(b"Already used by the local demo")
            with (
                patch("scripts.refresh_demo_database.replace_database", side_effect=RuntimeError),
                self.assertRaises(RuntimeError),
            ):
                install_demo_database(self.source, checkout)
            self.assertEqual(original.read_bytes(), b"Already used by the local demo")
            self.assertFalse(list((uploads / DEMO_PET_PROFILE_DIRECTORY).iterdir()))
            self.assertFalse((checkout / "db.sqlite3").exists())

    def test_seed_supports_two_dogs_and_preserves_a_full_family_stay(self):
        commands = """
from datetime import timedelta
from django.db import transaction
from django.utils import translation
from accounts.models import CustomerProfile
from hotel.models import Booking, BookingStatus
from hotel.services.bookings import BookingValidationError, available_stays, create_booking
from pets.models import Pet

offers = {offer.catalog_item.item_code: offer for offer in available_stays()}
assert set(offers) == {'HOTEL-CI', 'HOTEL-CE', 'HOTEL-EF'}
assert all(offer.effective_capacity == 2 for offer in offers.values())
full = Booking.objects.get(pk=4)
family = offers['HOTEL-EF']
assert full.status == BookingStatus.PAID and full.stays.count() == 2
assert full.stays.filter(catalog_offer=family, start_date=full.earliest_start_date,
                         end_date=full.latest_end_date).count() == 2
miguel = CustomerProfile.objects.get(user__username='demo-miguel')
miguel_dogs = list(Pet.objects.filter(owner=miguel).values_list('pk', flat=True))
assert len(miguel_dogs) == 2

def selection(offer, pets, start):
    return {'offer_id': offer.pk, 'pet_ids': pets, 'start_date': start.isoformat(),
            'end_date': (start + timedelta(days=1)).isoformat()}

def assert_rejected(customer, payload, expected):
    try:
        create_booking(customer, payload)
    except BookingValidationError as error:
        assert expected in str(error), error
    else:
        raise AssertionError('The overbooked stay was accepted')

with translation.override('en'), transaction.atomic():
    assert_rejected(miguel, selection(family, miguel_dogs[:1], full.earliest_start_date),
                    'This accommodation is full')
    full_dogs = list(full.stays.values_list('pet_id', flat=True))
    overlap = selection(offers['HOTEL-CI'], full_dogs, full.earliest_start_date)
    assert_rejected(full.customer, overlap, 'already has a booking')
    for offer in offers.values():
        with transaction.atomic():
            free_date = full.latest_end_date + timedelta(days=14)
            booking = create_booking(miguel, selection(offer, miguel_dogs, free_date))
            assert booking.stays.count() == 2
            transaction.set_rollback(True)
        """
        result = subprocess.run(
            [sys.executable, "manage.py", "shell", "--no-imports", "-c", commands],
            cwd=PROJECT_ROOT,
            env=isolated_environment(self.sandbox, port=8893, demo=True),
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_new_checkout_and_replacement_use_private_files_and_keep_original(self):
        with TemporaryDirectory() as name:
            checkout = Path(name)
            uploads = installed_demo_media_root(checkout, create=True)
            photo = uploads / "demo-photo.webp"
            photo.write_bytes(b"Photo from the previous demo")
            target = checkout / "db.sqlite3"
            self.assertIsNone(replace_database(self.source, checkout))
            self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)
            with patch("scripts.demo_environment.PROJECT_ROOT", checkout):
                self.assertTrue(is_installed_demo_database(target))
                target.chmod(0o644)
                self.assertFalse(is_installed_demo_database(target))
            with closing(sqlite3.connect(target)) as database:
                database.execute("CREATE TABLE original_dev_content (example TEXT)")
            old_bytes = target.read_bytes()
            backup = replace_database(self.source, checkout)
            self.assertEqual(backup.read_bytes(), old_bytes)
            self.assertEqual(stat.S_IMODE(backup.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(backup.parent.stat().st_mode), 0o700)
            self.assertEqual(target.read_bytes(), self.source.read_bytes())
            self.assertFalse(list(checkout.glob(".olhocao-demo-*")))
            self.assertEqual(photo.read_bytes(), b"Photo from the previous demo")

    def test_persistent_uploads_reject_linked_and_unprotected_paths(self):
        with TemporaryDirectory() as name:
            checkout = Path(name)
            demo_dir = checkout / ".demo"
            demo_dir.symlink_to(self.sandbox)
            with self.assertRaises(RuntimeError):
                installed_demo_media_root(checkout, create=True)
            demo_dir.unlink()
            demo_dir.mkdir(mode=0o755)
            uploads = installed_demo_media_root(checkout, create=True)
            self.assertEqual(uploads, checkout / ".demo" / "daily" / "media")
            self.assertEqual(stat.S_IMODE(uploads.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(uploads.parent.stat().st_mode), 0o700)
            uploads.chmod(0o750)
            with self.assertRaises(RuntimeError):
                installed_demo_media_root(checkout, create=True)
            uploads.chmod(0o700)
            linked = uploads / "linked.txt"
            linked.symlink_to(self.source)
            with self.assertRaises(RuntimeError):
                verify_installed_demo_uploads(uploads)
            linked.unlink()
            verify_installed_demo_uploads(uploads)

    def test_replacement_refuses_symlinks_and_an_active_writer(self):
        with TemporaryDirectory() as name:
            checkout = Path(name)
            target = checkout / "db.sqlite3"
            target.symlink_to(self.source)
            with self.assertRaises(RuntimeError):
                replace_database(self.source, checkout)
            self.assertTrue(target.is_symlink())
            target.unlink()
            shutil.copyfile(self.source, target)
            old_bytes = target.read_bytes()
            with closing(sqlite3.connect(target)) as writer:
                writer.execute("BEGIN IMMEDIATE")
                with self.assertRaises(sqlite3.OperationalError):
                    replace_database(self.source, checkout)
            self.assertEqual(target.read_bytes(), old_bytes)

    def test_demo_owner_can_see_booking_payment_and_download_sample_pdf_offline(self):
        commands = """
from django.conf import settings
from django.test import Client
from django.urls import reverse
from activities.models import ServiceEntitlement
from tests.e2e.demo_documents import PURCHASE_REFERENCE, demo_documents_gateway
client = Client(HTTP_HOST='127.0.0.1')
assert settings.SESSION_COOKIE_NAME == 'olhocao_demo_sessionid'
login_page = client.get(reverse('accounts:login'))
assert b'data-demo-test-accounts' not in login_page.content
assert b'demo-tutor-password' not in login_page.content
assert client.login(username='e2e-customer', password='test-password-123')
page = client.get(reverse('hotel:booking_detail', args=(1,)))
assert page.status_code == 200 and b'id="booking-payment-title"' in page.content
purchase = ServiceEntitlement.objects.get(merchant_reference=PURCHASE_REFERENCE)
with demo_documents_gateway():
    from olhocao.integrations.toconline import toconline_gateway
    pdf = toconline_gateway.download_sales_document(purchase.toconline_sale_document_id)
assert pdf.startswith(b'%PDF') and b'SEM VALOR FISCAL' in pdf
expected_notice = False
        """
        commands += CHECKOUT_NOTICE_CHECKS
        result = subprocess.run(
            [sys.executable, "manage.py", "shell", "--no-imports", "-c", commands],
            cwd=PROJECT_ROOT,
            env=isolated_environment(self.sandbox, port=8893, demo=True),
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_marked_database_refuses_normal_django_connections(self):
        env = isolated_environment(self.sandbox, port=8893, demo=False)
        result = subprocess.run(
            [
                sys.executable,
                "manage.py",
                "shell",
                "--no-imports",
                "-c",
                "from django.db import connection; connection.ensure_connection()",
            ],
            cwd=PROJECT_ROOT,
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("scripts.refresh_demo_database --serve", result.stderr)

    def test_example_documents_render_in_public_and_editor(self):
        commands = """
from django.conf import settings
from django.test import Client
from django.urls import reverse
from backoffice.legal_readiness import legal_publications
client = Client(HTTP_HOST='127.0.0.1')
publications = legal_publications()
assert len(publications) == 2
for publication in publications:
    document = publication.current
    assert document and not publication.missing_languages
    section = document.sections.get()
    clause = section.items.get()
    for language in ('pt', 'en'):
        client.cookies[settings.LANGUAGE_COOKIE_NAME] = language
        response = client.get(reverse(publication.public_route))
        assert response.status_code == 200
        html = response.content.decode()
        assert getattr(document, f'name_{language}') in html
        assert getattr(section, f'title_{language}') in html
        assert getattr(clause, f'text_{language}') in html
assert client.login(username='e2e-admin', password='e2e-admin-password')
for publication in publications:
    document = publication.current
    response = client.get(reverse('backoffice:legal_document_update', args=(document.pk,)))
    assert response.status_code == 200
    html = response.content.decode()
    assert document.name_pt in html and document.name_en in html
    clause = document.sections.get().items.get()
    assert clause.text_pt in html and clause.text_en in html
        """
        result = subprocess.run(
            [sys.executable, "manage.py", "shell", "--no-imports", "-c", commands],
            cwd=PROJECT_ROOT,
            env=isolated_environment(self.sandbox, port=8893, demo=True),
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_installed_demo_test_accounts_use_the_normal_login_form(self):
        with TemporaryDirectory() as name:
            checkout = Path(name)
            database = checkout / "db.sqlite3"
            shutil.copyfile(self.source, database)
            database.chmod(0o600)
            env = isolated_environment(self.sandbox, port=8001, demo=True)
            env["E2E_INSTALLED_DEMO"] = "True"
            env["DATABASE_URL"] = f"sqlite:///{database}"
            env["MEDIA_ROOT"] = str(installed_demo_media_root(checkout, create=True))
            commands = f"""
from pathlib import Path
from django.conf import settings
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.db import connection
from django.test import Client
from django.urls import reverse
from scripts import demo_environment
from scripts.demo_login import TEST_ACCOUNTS, configure_installed_demo_login
demo_environment.PROJECT_ROOT = Path({str(checkout)!r})
connection.ensure_connection()
assert settings.SESSION_COOKIE_NAME == 'olhocao_daily_demo_sessionid'
assert settings.CSRF_COOKIE_NAME == 'olhocao_daily_demo_csrftoken'
configure_installed_demo_login()
client = Client(enforce_csrf_checks=True, HTTP_HOST='127.0.0.1')
path = reverse('accounts:login')
target = reverse('pets:list')
for language, title in (('pt', 'Contas de teste'), ('en', 'Test accounts')):
    client.cookies[settings.LANGUAGE_COOKIE_NAME] = language
    page = client.get(path, {{'next': target}})
    html = page.content.decode()
    assert title in html and 'data-demo-test-accounts' in html
    username = html.index('id="id_username"')
    form_end = html.index('</form>', username)
    panel = html.index('data-demo-test-accounts')
    details = html.rfind('<details', form_end, panel)
    assert form_end < details < panel
    assert ' open' not in html[details:html.index('>', panel)]
    assert html.count('id="id_username"') == html.count('id="id_password"') == 1
    notice = ('Use apenas dados fictícios nesta demo offline.' if language == 'pt'
              else 'Use fictional data in this offline demo.')
    assert notice in html
    assert all(account.username in html for account in TEST_ACCOUNTS)
    assert f'name="next" value="{{target}}"' in html
    assert 'nonce-' in page.headers['Content-Security-Policy']
    assert settings.SESSION_COOKIE_NAME not in client.cookies
payload = {{'username': 'demo-sem-caes', 'password': 'demo-tutor-password', 'next': target}}
assert client.post(path, payload).status_code == 403
payload['csrfmiddlewaretoken'] = client.cookies[settings.CSRF_COOKIE_NAME].value
assert client.post(path, {{**payload, 'password': 'invalid'}}).status_code == 200
success = client.post(path, payload)
assert success.status_code == 302 and success.url == target
assert default_storage.save('pets/demo-upload.txt', ContentFile(b'demo')) == 'pets/demo-upload.txt'
expected_notice = True
            """
            commands += CHECKOUT_NOTICE_CHECKS
            result = subprocess.run(
                [sys.executable, "manage.py", "shell", "--no-imports", "-c", commands],
                cwd=PROJECT_ROOT,
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)

            with TemporaryDirectory(prefix="olhocao-isolated-", dir="/tmp") as restarted:
                # Restarting renews the sandbox, while installed uploads retain their location.
                env["STATIC_ROOT"] = str(Path(restarted) / "static")
                restart_code = f"""
from pathlib import Path
from django.core.files.storage import default_storage
from django.db import connection
from scripts import demo_environment
demo_environment.PROJECT_ROOT = Path({str(checkout)!r})
connection.ensure_connection()
with default_storage.open('pets/demo-upload.txt') as upload:
    assert upload.read() == b'demo'
                """
                result = subprocess.run(
                    [sys.executable, "manage.py", "shell", "--no-imports", "-c", restart_code],
                    cwd=PROJECT_ROOT,
                    env=env,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
