"""Build, install or serve the offline Olhó Cão development demo."""

import argparse
import errno
import os
import shutil
import signal
import socket
import sqlite3
import stat
import subprocess
import sys
from contextlib import ExitStack, closing, contextmanager, suppress
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory, mkdtemp

from scripts.demo_environment import (
    DEMO_APPLICATION_ID,
    DEMO_PET_PROFILE_DIRECTORY,
    installed_demo_media_root,
    is_installed_demo_database,
    verify_installed_demo_uploads,
)
from scripts.isolated_e2e import PROJECT_ROOT, isolated_environment

DEMO_PORT = 8001


@contextmanager
def reserve_install_port(port):
    with socket.socket() as guard, socket.socket() as wildcard:
        # Permit recently closed connections while refusing existing listeners.
        for reservation in (guard, wildcard):
            reservation.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            guard.bind(("127.0.0.1", port))
            # macOS allows both addresses to bind independently. Only the
            # loopback socket listens, and the wildcard bind blocks other servers.
            wildcard.bind(("0.0.0.0", guard.getsockname()[1]))
            guard.listen(1)
        except OSError as error:
            if error.errno != errno.EADDRINUSE:
                raise
            raise RuntimeError(
                f"Stop the server on 127.0.0.1:{port} before installing the demo."
            ) from error
        yield guard


def verify_sqlite(database):
    if database.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
        raise RuntimeError("The SQLite integrity check failed.")
    if database.execute("PRAGMA foreign_key_check").fetchone():
        raise RuntimeError("The SQLite database contains invalid foreign keys.")


def build_database(directory):
    env = isolated_environment(directory, port=DEMO_PORT, demo=True)
    commands = (
        [
            "-c",
            "import sitecustomize, socket; "
            "assert socket.socket.connect is sitecustomize._blocked_connection",
        ],
        ["manage.py", "migrate", "--noinput", "--verbosity", "0"],
        [
            "manage.py",
            "shell",
            "--no-imports",
            "-c",
            "from scripts.daily_demo_data import seed_daily_demo; seed_daily_demo()",
        ],
    )
    for args in commands:
        subprocess.run([sys.executable, *args], cwd=PROJECT_ROOT, env=env, check=True)

    source = directory / "db.sqlite3"
    with closing(sqlite3.connect(source)) as database:
        verify_sqlite(database)
        database.execute(f"PRAGMA application_id = {DEMO_APPLICATION_ID}")
    source.chmod(0o600)
    return source


def ensure_local_database(path):
    for suffix in ("-wal", "-shm", "-journal"):
        if os.path.lexists(f"{path}{suffix}"):
            raise RuntimeError("Stop database users and close the SQLite journal first.")
    if os.path.lexists(path):
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
            raise RuntimeError("The development database must be a regular, user-owned file.")


def copy_database(source, destination):
    with source.open("rb") as original:
        shutil.copyfileobj(original, destination)
    destination.flush()
    os.fsync(destination.fileno())


def publish_database(source, target, *, replace):
    temporary = NamedTemporaryFile(dir=target.parent, prefix=".olhocao-demo-", delete=False)
    stage = Path(temporary.name)
    try:
        with temporary:
            copy_database(source, temporary)
        # Stage on the target filesystem to make the final publication atomic.
        if replace:
            os.replace(stage, target)
        else:
            os.link(stage, target)
    finally:
        stage.unlink(missing_ok=True)


def replace_database(source, project_root):
    """Keep the old database locked while backing up and atomically replacing it."""
    target = project_root / "db.sqlite3"
    ensure_local_database(target)
    if not target.exists():
        publish_database(source, target, replace=False)
        return None

    backup_root = project_root / ".backup"
    backup_root.mkdir(mode=0o700, exist_ok=True)
    info = backup_root.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
        raise RuntimeError("The backup directory must be owned and writable only by your user.")

    with closing(sqlite3.connect(f"{target.as_uri()}?mode=rw", uri=True, timeout=0)) as current:
        current.execute("BEGIN EXCLUSIVE")
        if current.execute("PRAGMA journal_mode").fetchone() == ("wal",):
            raise RuntimeError("Close the SQLite WAL and use rollback journaling first.")
        verify_sqlite(current)
        backup_dir = Path(mkdtemp(prefix="olhocao-sqlite-", dir=backup_root))
        backup = backup_dir / target.name
        try:
            with backup.open("xb") as output:
                os.fchmod(output.fileno(), 0o600)
                copy_database(target, output)
        except OSError:
            backup.unlink(missing_ok=True)
            backup_dir.rmdir()
            raise

        publish_database(source, target, replace=True)
    return backup


def _publish_profile_photo(source, destination):
    temporary = NamedTemporaryFile(dir=destination.parent, prefix=".olhocao-photo-", delete=False)
    stage = Path(temporary.name)
    try:
        with temporary:
            copy_database(source, temporary)
        try:
            os.link(stage, destination)
            return True
        except FileExistsError:
            if destination.read_bytes() != source.read_bytes():
                raise RuntimeError(f"A demo profile photo already exists: {destination}") from None
            return False
    finally:
        stage.unlink(missing_ok=True)


def install_demo_database(source, project_root):
    """Install the generated profiles before publishing their database references."""
    ensure_local_database(project_root / "db.sqlite3")
    photo_prefix = f"{DEMO_PET_PROFILE_DIRECTORY}/"
    with closing(sqlite3.connect(f"{source.as_uri()}?mode=ro", uri=True)) as database:
        references = database.execute(
            "SELECT DISTINCT photo FROM pets_pet WHERE substr(photo, 1, ?) = ?",
            (len(photo_prefix), photo_prefix),
        ).fetchall()
    staged_profiles = []
    for (reference,) in references:
        path = Path(reference)
        photo = source.parent / "media" / path
        if (
            path.parts != (DEMO_PET_PROFILE_DIRECTORY, path.name)
            or path.suffix != ".webp"
            or not photo.is_file()
            or photo.is_symlink()
        ):
            raise RuntimeError(f"Invalid staged demo profile photo: {reference}")
        staged_profiles.append(photo)
    uploads = installed_demo_media_root(project_root, create=True)
    verify_installed_demo_uploads(uploads)
    profiles = uploads / DEMO_PET_PROFILE_DIRECTORY
    profiles.mkdir(mode=0o700, exist_ok=True)

    with ExitStack() as cleanup:
        for photo in staged_profiles:
            installed = profiles / photo.name
            if _publish_profile_photo(photo, installed):
                cleanup.callback(installed.unlink, missing_ok=True)
        backup = replace_database(source, project_root)
        cleanup.pop_all()
    return backup


def serve_installed(directory):
    database = PROJECT_ROOT / "db.sqlite3"
    if not is_installed_demo_database(database):
        raise RuntimeError("The local db.sqlite3 is not a database installed by this demo command.")
    env = isolated_environment(directory, port=DEMO_PORT, demo=True)
    env["DATABASE_URL"] = f"sqlite:///{database}"
    env["E2E_INSTALLED_DEMO"] = "True"
    env["MEDIA_ROOT"] = str(installed_demo_media_root(PROJECT_ROOT, create=True))
    server = subprocess.Popen(
        [sys.executable, "scripts/run_demo_server.py", str(DEMO_PORT), "--installed"],
        cwd=PROJECT_ROOT,
        env=env,
        start_new_session=True,
    )

    def terminate(signum, frame):
        raise SystemExit(128 + signum)

    previous = signal.signal(signal.SIGTERM, terminate)
    try:
        status = server.wait()
        if status:
            raise RuntimeError(f"The installed demo server exited with status {status}.")
    finally:
        signal.signal(signal.SIGTERM, previous)
        with suppress(ProcessLookupError):
            os.killpg(server.pid, signal.SIGTERM)
        try:
            server.wait(timeout=5)
        except subprocess.TimeoutExpired:
            with suppress(ProcessLookupError):
                os.killpg(server.pid, signal.SIGKILL)
            server.wait()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--check", action="store_true", help="Validate a temporary demo (default)")
    modes.add_argument(
        "--install", action="store_true", help="Back up and replace local db.sqlite3"
    )
    modes.add_argument(
        "--serve", action="store_true", help="Serve the installed demo at 127.0.0.1:8001"
    )
    args = parser.parse_args()
    if (args.install or args.serve) and Path.cwd() != PROJECT_ROOT:
        parser.error("Run this command at the root of the development checkout.")

    try:
        with TemporaryDirectory(prefix="olhocao-isolated-", dir="/tmp") as name:
            directory = Path(name)
            (directory / "static").mkdir(mode=0o700)
            if args.serve:
                serve_installed(directory)
            else:
                (directory / "media").mkdir(mode=0o700)
                source = build_database(directory)
                if args.install:
                    with reserve_install_port(DEMO_PORT):
                        backup = install_demo_database(source, PROJECT_ROOT)
                    print("Installed the demo database.")
                    if backup:
                        print(f"Backup: {backup}")
                else:
                    print("Validated the demo in a temporary SQLite database.")
    except (OSError, sqlite3.Error, RuntimeError, subprocess.CalledProcessError) as error:
        parser.exit(1, f"Demo database: {error}\n")
    except KeyboardInterrupt:
        parser.exit(130)


if __name__ == "__main__":
    main()
