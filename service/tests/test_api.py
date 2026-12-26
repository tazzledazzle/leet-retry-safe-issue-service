"""The internal JSON API, startup entry points and failure paths."""

import io
import json
import os
import runpy
import uuid

import pytest

from issue_service import metrics
from issue_service import migrate as migrations
from issue_service.app import Application
from issue_service.cursor import CursorCodec
from issue_service.errors import Unavailable

DSN = os.environ.get("TEST_DATABASE_URL")
TOKEN = "t" * 32


@pytest.fixture
def api(store):
    app = Application(store, TOKEN, CursorCodec("s" * 32))

    def call(method, path, body=None, query="", raw=None, user="alice", **extra):
        data = raw if raw is not None else b"" if body is None else json.dumps(body).encode()
        environ = {"REQUEST_METHOD": method, "PATH_INFO": path, "QUERY_STRING": query,
                   "HTTP_X_INTERNAL_TOKEN": TOKEN, "HTTP_X_USER_ID": user,
                   "CONTENT_LENGTH": str(len(data)), "wsgi.input": io.BytesIO(data), **extra}
        seen = {}
        payload = b"".join(app(environ, lambda s, h: seen.update(status=int(s[:3]), headers=dict(h))))
        is_json = seen["headers"]["Content-Type"] == "application/json"
        return seen["status"], seen["headers"], json.loads(payload) if is_json else payload.decode()

    return call


def test_issue_lifecycle_over_the_api(api, project):
    base = f"/internal/projects/{project}/issues"
    key = {"HTTP_IDEMPOTENCY_KEY": "api-1"}

    status, headers, issue = api("POST", base, {"title": "Bug"}, **key)
    assert status == 201 and headers["ETag"] == '"1"' and "Idempotent-Replayed" not in headers
    status, headers, again = api("POST", base, {"title": "Bug"}, **key)
    assert (status, headers["Idempotent-Replayed"], again) == (201, "true", issue)

    one = f"{base}/{issue['id']}"
    status, headers, body = api("PATCH", one + "/status", {"status": "closed"}, HTTP_X_EXPECTED_VERSION="1")
    assert (status, body["status"], headers["ETag"]) == (200, "closed", '"2"')
    assert api("GET", one)[2] == body
    status, _, error = api("PATCH", one + "/status", {"status": "open"}, HTTP_X_EXPECTED_VERSION="1")
    assert (status, error["error"]["code"]) == (412, "version_conflict")

    api("POST", base, {"title": "Second"}, HTTP_IDEMPOTENCY_KEY="api-2")
    status, _, page = api("GET", base, query="limit=1")
    assert status == 200 and len(page["items"]) == 1 and page["nextCursor"]
    rest = api("GET", base, query=f"limit=1&cursor={page['nextCursor']}")[2]
    assert rest["items"][0]["title"] == "Second" and rest["nextCursor"] is None
    assert api("GET", base, query=f"regressionOf={issue['id']}")[2]["items"] == []


@pytest.mark.parametrize("method, suffix, kwargs, want", [
    ("POST", "", {"raw": b"{"}, 400),
    ("POST", "", {"raw": b""}, 400),
    ("POST", "", {"raw": b"{}", "CONTENT_LENGTH": "many"}, 400),
    ("POST", "", {"raw": b"x" * 70_000}, 400),
    ("POST", "", {"body": {"title": "a", "description": 5}}, 400),
    ("POST", "", {"body": {"title": "a", "regressionOf": 7}}, 400),
    ("GET", "", {"query": "limit=0"}, 400),
    ("GET", "", {"query": "limit=abc"}, 400),
    ("GET", "", {"query": "cursor=nope"}, 400),
    ("GET", "/not-a-uuid", {}, 400),
    ("GET", f"/{uuid.uuid4()}", {}, 404),
    ("DELETE", f"/{uuid.uuid4()}", {}, 404),
    ("PATCH", f"/{uuid.uuid4()}/status", {"body": {"status": "gone"}, "HTTP_X_EXPECTED_VERSION": "1"}, 400),
    ("PATCH", f"/{uuid.uuid4()}/status", {"body": {"status": "open"}}, 400),
    ("PATCH", f"/{uuid.uuid4()}/status", {"body": {"status": "open"}, "HTTP_X_EXPECTED_VERSION": "1"}, 404),
])
def test_rejected_requests(api, project, method, suffix, kwargs, want):
    kwargs.setdefault("HTTP_IDEMPOTENCY_KEY", "bad")
    assert api(method, f"/internal/projects/{project}/issues{suffix}", **kwargs)[0] == want


def test_bad_routes_and_project_ids(api):
    assert api("GET", "/internal/elsewhere")[0] == 404
    assert api("GET", "/internal/projects/NOPE/issues")[0] == 400


def test_health_readiness_and_metrics(api):
    assert api("GET", "/healthz")[0] == api("GET", "/readyz")[0] == 200
    status, headers, text = api("GET", "/metrics")
    assert status == 200 and headers["Content-Type"].startswith("text/plain")
    assert 'issue_requests_total{method="GET",route="/healthz"' in text


def test_metrics_are_read_from_the_multiprocess_directory(monkeypatch, tmp_path):
    monkeypatch.setenv("PROMETHEUS_MULTIPROC_DIR", str(tmp_path))
    assert metrics.render()[0] == b""


@pytest.mark.parametrize("failure, status, code", [
    (Unavailable("busy"), 503, "unavailable"),
    (RuntimeError("password=hunter2"), 500, "internal"),
])
def test_failures_do_not_leak_details(api, store, monkeypatch, failure, status, code):
    def fail():
        raise failure

    monkeypatch.setattr(store, "ping", fail)
    got, headers, body = api("GET", "/readyz")
    assert (got, body["error"]["code"]) == (status, code)
    assert "hunter2" not in json.dumps(body)
    assert ("Retry-After" in headers) == (status == 503)


def test_ui_errors_and_odd_input(api, store, project, monkeypatch):
    def fail():
        raise RuntimeError("down")

    assert api("GET", "/internal/ui/nowhere")[0] == 404
    assert api("GET", "/internal/ui/", user="")[0] == 404
    assert api("DELETE", f"/internal/ui/projects/{project}/issues")[0] == 404
    status, _, page = api("POST", f"/internal/ui/projects/{project}/issues", raw=b"title=\xff")
    assert status == 400 and "malformed form" in page

    api("POST", f"/internal/projects/{project}/issues", {"title": "a"}, HTTP_IDEMPOTENCY_KEY="u")
    monkeypatch.setattr(store, "ping", fail)
    status, _, page = api("GET", "/internal/ui/status", HTTP_X_ADAPTER_STATS="not json")
    assert status == 200 and "unreachable" in page


def test_unreachable_database_is_reported_as_unavailable(store):
    broken = type(store)("host=/nonexistent user=x dbname=x", pool_size=1)
    try:
        with pytest.raises(Unavailable):
            broken.ping()
    finally:
        broken.close()


def test_wsgi_entry_point_checks_secrets_and_builds_the_app(monkeypatch, store):
    monkeypatch.setenv("DATABASE_URL", DSN)
    monkeypatch.setenv("INTERNAL_TOKEN", "short")
    monkeypatch.setenv("CURSOR_SECRET", "s" * 32)
    monkeypatch.setattr("atexit.register", lambda close: closers.append(close))
    closers = []
    with pytest.raises(RuntimeError, match="INTERNAL_TOKEN"):
        runpy.run_module("issue_service.wsgi")
    monkeypatch.setenv("INTERNAL_TOKEN", TOKEN)
    assert isinstance(runpy.run_module("issue_service.wsgi")["application"], Application)
    for close in closers:
        close()


def test_purge_and_migrate_commands(monkeypatch, capsys, store):
    monkeypatch.setenv("DATABASE_URL", DSN)
    runpy.run_module("issue_service.purge", run_name="__main__")
    runpy.run_module("issue_service.migrate", run_name="__main__")
    output = capsys.readouterr().out
    assert "expired keys" in output and "up to date" in output


def test_gunicorn_config_cleans_up_dead_workers(monkeypatch):
    monkeypatch.setenv("PROMETHEUS_MULTIPROC_DIR", "")
    monkeypatch.delenv("PROMETHEUS_MULTIPROC_DIR")
    config = runpy.run_path(os.path.join(os.path.dirname(__file__), "..", "gunicorn.conf.py"))
    assert os.path.isdir(os.environ["PROMETHEUS_MULTIPROC_DIR"])
    config["child_exit"](None, type("Worker", (), {"pid": 1})())
    os.rmdir(os.environ["PROMETHEUS_MULTIPROC_DIR"])


def test_startup_refuses_pending_or_clashing_migrations(monkeypatch, tmp_path, store):
    future = [*migrations.available(), (9999, "9999_later.sql", "SELECT 1", "x")]
    with monkeypatch.context() as patch:
        patch.setattr(migrations, "available", lambda: future)
        with pytest.raises(RuntimeError, match="pending migration"):
            migrations.require_current(DSN)
    (tmp_path / "0001_a.sql").write_text("SELECT 1")
    (tmp_path / "0001_b.sql").write_text("SELECT 1")
    monkeypatch.setattr(migrations, "DIRECTORY", tmp_path)
    with pytest.raises(RuntimeError, match="share a version"):
        migrations.available()
