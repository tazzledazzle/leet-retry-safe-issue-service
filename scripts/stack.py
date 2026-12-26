"""Starts real adapter and service processes over TLS, for end-to-end and load tests."""

import json
import os
import socket
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from pathlib import Path

import psycopg

from issue_service.migrate import migrate

ROOT = Path(__file__).resolve().parent.parent
SECRET = "local-" + "x" * 32


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def client(ca: Path | None):
    """call(base, method, path, ...) -> (status, parsed body, headers)."""
    context = ssl.create_default_context(cafile=str(ca) if ca else None)
    opener = urllib.request.build_opener(NoRedirect, urllib.request.HTTPSHandler(context=context))

    def call(base, method, path, body=None, headers=None, form=None):
        request = urllib.request.Request(base + path, method=method, headers=dict(headers or {}))
        if body is not None:
            request.data = json.dumps(body).encode()
            request.add_header("Content-Type", "application/json")
        if form is not None:
            request.data = urllib.parse.urlencode(form).encode()
        try:
            response = opener.open(request, timeout=15)
        except urllib.error.HTTPError as error:
            response = error
        with response:
            raw = response.read()
            is_json = response.headers.get("Content-Type", "").startswith("application/json")
            return response.status, json.loads(raw) if is_json else raw.decode(), response.headers

    return call


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def seed(dsn: str, project: str, users: list[str]) -> None:
    with psycopg.connect(dsn) as conn:
        conn.execute("INSERT INTO projects (id) VALUES (%s)", (project,))
        for user in users:
            conn.execute("INSERT INTO memberships VALUES (%s, %s, 'member')", (project, user))


@contextmanager
def stack(approach: str, tmp: Path, instances: int = 2, **adapter_env):
    """Yields (adapter URLs, metrics URLs of adapters and services, call)."""
    dsn = os.environ["TEST_DATABASE_URL"]
    migrate(dsn)
    certs = tmp / "certs"
    subprocess.run([str(ROOT / "scripts/dev_cert.sh"), str(certs)], check=True, stdout=subprocess.DEVNULL)
    crt, key = str(certs / "tls.crt"), str(certs / "tls.key")
    binary = tmp / "adapter-bin"
    subprocess.run(["go", "build", "-o", str(binary), "."], cwd=ROOT / "adapter", check=True)

    env = {**os.environ, "DATABASE_URL": dsn, "ISSUE_STORE": approach, "PYTHONPATH": str(ROOT / "service"),
           "INTERNAL_TOKEN": SECRET, "CURSOR_SECRET": SECRET, "JWT_SECRET": SECRET,
           "TLS_CERT_FILE": crt, "TLS_KEY_FILE": key, "UPSTREAM_CA_FILE": crt, **adapter_env}
    call = client(certs / "tls.crt")
    processes, adapters, metrics = [], [], []

    def wait_ready(base):
        for _ in range(150):
            try:
                if call(base, "GET", "/readyz")[0] == 200:
                    return
            except OSError:
                pass
            time.sleep(0.1)
        raise RuntimeError(f"{base} never became ready")

    try:
        for _ in range(instances):
            port, listen, metrics_port = free_port(), free_port(), free_port()
            service = f"https://127.0.0.1:{port}"
            processes.append(subprocess.Popen(
                [sys.executable, "-m", "gunicorn", "--bind", f"127.0.0.1:{port}", "--workers", "2",
                 "--threads", "8", "--log-level", "warning", "--certfile", crt, "--keyfile", key,
                 "issue_service.wsgi:application"], cwd=ROOT / "service", env=env))
            wait_ready(service)
            processes.append(subprocess.Popen(
                [str(binary)], stderr=subprocess.DEVNULL,
                env={**env, "LISTEN_ADDR": f"127.0.0.1:{listen}", "SERVICE_URL": service,
                     "METRICS_ADDR": f"127.0.0.1:{metrics_port}"}))
            adapters.append(f"https://127.0.0.1:{listen}")
            wait_ready(adapters[-1])
            metrics += [f"http://127.0.0.1:{metrics_port}", service]
        yield adapters, metrics, call
    finally:
        for process in processes:
            process.terminate()
        for process in processes:
            process.wait(timeout=20)
