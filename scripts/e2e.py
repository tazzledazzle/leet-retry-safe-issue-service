"""Starts the real adapter and two service instances per approach, then drives them."""

import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import psycopg

from mint_token import mint

ROOT = Path(__file__).resolve().parent.parent
TMP = Path(sys.argv[1])
SECRET = "e2e-" + "x" * 32


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def call(base, method, path, body=None, headers=None):
    request = urllib.request.Request(base + path, method=method, headers=headers or {})
    if body is not None:
        request.data = json.dumps(body).encode()
        request.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            raw = response.read()
            return response.status, json.loads(raw) if raw else None, response.headers
    except urllib.error.HTTPError as error:
        raw = error.read()
        return error.code, json.loads(raw) if raw else None, error.headers


def wait_ready(base):
    for _ in range(100):
        try:
            if call(base, "GET", "/readyz")[0] == 200:
                return
        except OSError:
            pass
        time.sleep(0.1)
    raise RuntimeError(f"{base} never became ready")


def run(approach: str, binary: Path):
    env = {**os.environ, "DATABASE_URL": os.environ["TEST_DATABASE_URL"], "ISSUE_STORE": approach,
           "INTERNAL_TOKEN": SECRET, "CURSOR_SECRET": SECRET, "JWT_SECRET": SECRET}
    ports = [free_port(), free_port()]
    processes = []
    try:
        for port in ports:
            processes.append(subprocess.Popen(
                [sys.executable, "-m", "gunicorn", "--bind", f"127.0.0.1:{port}", "--workers", "2",
                 "--threads", "8", "--log-level", "warning", "issue_service.wsgi:application"],
                cwd=ROOT / "service", env=env))
        for port in ports:
            wait_ready(f"http://127.0.0.1:{port}")

        adapters = []
        for port in ports:  # one adapter per service instance, sharing one database
            listen = free_port()
            processes.append(subprocess.Popen(
                [str(binary)], stderr=subprocess.DEVNULL,
                env={**env, "LISTEN_ADDR": f"127.0.0.1:{listen}", "SERVICE_URL": f"http://127.0.0.1:{port}"}))
            adapters.append(f"http://127.0.0.1:{listen}")
            wait_ready(adapters[-1])

        project = f"e2e-{approach}"
        with psycopg.connect(env["DATABASE_URL"]) as conn:
            conn.execute("INSERT INTO projects (id) VALUES (%s)", (project,))
            conn.execute("INSERT INTO memberships VALUES (%s, 'alice', 'member')", (project,))
        auth = {"Authorization": f"Bearer {mint('alice', SECRET)}"}
        issues = f"/v1/projects/{project}/issues"

        with ThreadPoolExecutor(30) as pool:
            results = list(pool.map(lambda n: call(adapters[n % 2], "POST", issues, {"title": "Bug"},
                                                   {**auth, "Idempotency-Key": "same"}), range(60)))
        assert {r[0] for r in results} == {201}, results
        assert len({r[1]["id"] for r in results}) == 1
        assert sum(r[2].get("Idempotent-Replayed") is None for r in results) == 1
        issue = results[0][1]

        with ThreadPoolExecutor(20) as pool:
            codes = list(pool.map(lambda n: call(adapters[n % 2], "PATCH", f"{issues}/{issue['id']}/status",
                                                 {"status": "in_progress"}, {**auth, "If-Match": '"1"'})[0],
                                  range(20)))
        assert sorted(codes) == [200] + [412] * 19, codes

        status, body, headers = call(adapters[1], "GET", f"{issues}/{issue['id']}", headers=auth)
        assert (status, body["status"], headers["ETag"]) == (200, "in_progress", '"2"')
        for n in range(4):
            call(adapters[0], "POST", issues, {"title": f"t{n}"}, {**auth, "Idempotency-Key": f"k{n}"})
        seen, cursor = [], ""
        while cursor is not None:
            status, page, _ = call(adapters[0], "GET", f"{issues}?limit=2{'&cursor=' + cursor if cursor else ''}",
                                   headers=auth)
            assert status == 200, page
            seen += [i["id"] for i in page["items"]]
            cursor = page["nextCursor"]
        assert len(seen) == len(set(seen)) == 5
        print(f"e2e {approach}: ok")
    finally:
        for process in processes:
            process.terminate()
        for process in processes:
            process.wait(timeout=20)


binary = TMP / "adapter"
subprocess.run(["go", "build", "-o", str(binary), "."], cwd=ROOT / "adapter", check=True)
for name in ("relational", "eventlog"):
    run(name, binary)
