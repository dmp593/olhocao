"""Run the E2E or demo server in a fresh temporary, offline environment."""

import argparse
import os
import signal
import subprocess
import sys
import tempfile
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def isolated_environment(directory, *, port, demo):
    """Use an allowlist, not the developer's credentials or environment files."""
    return {
        "PATH": os.defpath,
        "HOME": str(directory),
        "TMPDIR": str(directory),
        "PYTHONUTF8": "1",
        "PYTHONPATH": os.pathsep.join((str(PROJECT_ROOT / "scripts/e2e_guard"), str(PROJECT_ROOT))),
        "DJANGO_ENV_FILE": "/dev/null",
        "DATABASE_URL": f"sqlite:///{directory / 'db.sqlite3'}",
        "MEDIA_ROOT": str(directory / "media"),
        "STATIC_ROOT": str(directory / "static"),
        "DEBUG": "True",
        "E2E_TESTING": "True",
        "E2E_DEMO_MODE": "True" if demo else "False",
        "ALLOWED_HOSTS": "localhost,127.0.0.1",
        "CSRF_TRUSTED_ORIGINS": f"http://127.0.0.1:{port}",
        "SECURE_SSL_REDIRECT": "off",
        "PUBLIC_BASE_URL": f"http://127.0.0.1:{port}",
        "SECRET_KEY": "isolated-demo-only-secret-key-not-used-in-any-other-environment",
        "EASYPAY_ENVIRONMENT": "sandbox",
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--demo", action="store_true", help="Start the interactive demo on 8766")
    mode.add_argument(
        "--fixture", choices=("daily", "capacity", "empty"), help="Seed a browser test fixture"
    )
    parser.add_argument("--port", type=int, help="Use another loopback port for isolated testing")
    args = parser.parse_args()
    port = args.port if args.port is not None else (8766 if args.demo else 8765)
    if not 1024 <= port <= 65535:
        parser.error("The port must be between 1024 and 65535.")
    if args.fixture and port in (8001, 8766):
        parser.error("Browser fixtures cannot use the interactive demo ports.")

    with tempfile.TemporaryDirectory(prefix="olhocao-isolated-", dir="/tmp") as name:
        directory = Path(name)
        os.chmod(directory, 0o700)
        (directory / "media").mkdir(mode=0o700)
        demo = args.demo or bool(args.fixture)
        env = isolated_environment(directory, port=port, demo=demo)
        command = [sys.executable]
        subprocess.run(
            command
            + [
                "-c",
                "import sitecustomize, socket; "
                "assert socket.socket.connect is sitecustomize._blocked_connection; "
                "assert socket.create_connection is sitecustomize._blocked_connection",
            ],
            cwd=PROJECT_ROOT,
            env=env,
            check=True,
        )
        subprocess.run(
            command + ["manage.py", "migrate", "--noinput"], cwd=PROJECT_ROOT, env=env, check=True
        )
        seed_args = ["tests/e2e/seed_data.py"]
        if args.fixture:
            seed_args = [
                "manage.py",
                "shell",
                "--no-imports",
                "-c",
                "from tests.e2e.browser_fixtures import seed_browser_fixture; "
                f"seed_browser_fixture({args.fixture!r})",
            ]
        subprocess.run(command + seed_args, cwd=PROJECT_ROOT, env=env, check=True)
        mode_label = f"E2E ({args.fixture})" if args.fixture else "demo" if args.demo else "E2E"
        print(f"Isolated {mode_label}: http://127.0.0.1:{port}/", flush=True)
        print("Temporary database and uploads are removed when the server stops.", flush=True)
        server_args = (
            ["scripts/run_demo_server.py", str(port)]
            if demo
            else ["manage.py", "runserver", "--noreload", f"127.0.0.1:{port}"]
        )
        server = subprocess.Popen(
            command + server_args,
            cwd=PROJECT_ROOT,
            env=env,
        )

        def stop_server(signum, frame):
            if server.poll() is None:
                server.terminate()
            raise SystemExit(128 + signum)

        previous = signal.signal(signal.SIGTERM, stop_server)
        try:
            return server.wait()
        except KeyboardInterrupt:
            if server.poll() is None:
                server.terminate()
            server.wait()
            return 130
        finally:
            signal.signal(signal.SIGTERM, previous)
            if server.poll() is None:
                server.terminate()
                server.wait()


if __name__ == "__main__":
    sys.exit(main())
