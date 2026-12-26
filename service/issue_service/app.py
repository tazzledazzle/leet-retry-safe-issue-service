"""Internal WSGI app: the JSON API and the HTML UI. Only the Go adapter may call it."""

import hmac
import json
import logging
import re
import time
from http import HTTPStatus
from urllib.parse import parse_qs

from . import domain, metrics
from .cursor import CursorCodec
from .errors import Invalid, NotFound, ServiceError
from .ui import UI

log = logging.getLogger("issue_service")

MAX_BODY = 64 * 1024
_ROUTE = re.compile(r"/internal/projects/([^/]+)/issues(?:/([^/]+)(/status)?)?")


def read_body(environ) -> bytes:
    try:
        length = int(environ.get("CONTENT_LENGTH") or 0)
    except ValueError:
        raise Invalid("bad Content-Length") from None
    if not 0 < length <= MAX_BODY:
        raise Invalid("body is missing or too large")
    return environ["wsgi.input"].read(length)


def _read_json(environ) -> object:
    try:
        return json.loads(read_body(environ))
    except (ValueError, RecursionError):
        raise Invalid("body is not valid JSON") from None


def query_param(environ, name: str) -> str | None:
    return parse_qs(environ.get("QUERY_STRING", ""), keep_blank_values=True).get(name, [None])[0]


class Application:
    def __init__(self, store, internal_token: str, cursors: CursorCodec):
        self.store = store
        self.cursors = cursors
        self.ui = UI(store, cursors)
        self._token = internal_token.encode()

    def __call__(self, environ, start_response):
        started = time.perf_counter()
        environ["issue.route"] = "unmatched"
        headers: list[tuple[str, str]] = []
        is_ui = environ.get("PATH_INFO", "").startswith("/internal/ui/")
        try:
            status, body = self._dispatch(environ, headers)
        except ServiceError as exc:
            status, body = self._failure(is_ui, exc.status, exc.code, exc.message, headers)
        except Exception:
            log.exception("unhandled error request_id=%s", environ.get("HTTP_X_REQUEST_ID"))
            status, body = self._failure(is_ui, 500, "internal", "internal error", headers)

        if isinstance(body, dict):
            body = json.dumps(body).encode()
            headers.append(("Content-Type", "application/json"))
        headers.append(("Content-Length", str(len(body))))
        metrics.observe(environ["issue.route"], environ["REQUEST_METHOD"], status, time.perf_counter() - started)
        start_response(f"{status} {HTTPStatus(status).phrase}", headers)
        return [body]

    def _failure(self, is_ui, status, code, message, headers):
        if code == "version_conflict":
            metrics.CONFLICTS.inc()
        if status == 503:
            headers.append(("Retry-After", "1"))
        if is_ui:
            return status, self.ui.error(status, message, headers)
        return status, {"error": {"code": code, "message": message}}

    def _dispatch(self, environ, headers):
        method, path = environ["REQUEST_METHOD"], environ.get("PATH_INFO", "")
        if method == "GET" and path in ("/healthz", "/readyz", "/metrics"):
            environ["issue.route"] = path
            if path == "/metrics":
                body, content_type = metrics.render()
                headers.append(("Content-Type", content_type))
                return 200, body
            if path == "/readyz":
                self.store.ping()
            return 200, {"status": "ok"}

        given = environ.get("HTTP_X_INTERNAL_TOKEN", "").encode("latin-1")
        if not hmac.compare_digest(given, self._token):
            raise NotFound("not found")
        if path.startswith("/internal/ui/"):
            return self.ui.dispatch(environ, path.removeprefix("/internal/ui"), headers)

        user = environ.get("HTTP_X_USER_ID", "")
        match = _ROUTE.fullmatch(path)
        if not user or not match:
            raise NotFound("not found")
        project = domain.project_id(match[1])
        issue, status_path = match[2], match[3]
        environ["issue.route"] = "api:issues" if issue is None else "api:status" if status_path else "api:issue"

        if issue is None and method == "POST":
            key = domain.idempotency_key(environ.get("HTTP_IDEMPOTENCY_KEY"))
            title, description, origin = domain.new_issue(_read_json(environ))
            result, replayed = self.store.create_issue(
                project, user, key, domain.fingerprint(title, description, origin), title, description, origin
            )
            # A replay is the original snapshot, so its ETag may be out of date.
            headers.append(("ETag", f'"{result["version"]}"'))
            if replayed:
                metrics.REPLAYS.inc()
                headers.append(("Idempotent-Replayed", "true"))
            return 201, result

        if issue is None and method == "GET":
            limit = domain.page_size(query_param(environ, "limit"))
            cursor = query_param(environ, "cursor")
            after = self.cursors.decode(project, cursor) if cursor is not None else 0
            origin = query_param(environ, "regressionOf")
            if origin is not None:
                origin = domain.issue_id(origin)
            items, last = self.store.list_issues(project, user, after, limit, origin)
            next_cursor = self.cursors.encode(project, last) if last is not None else None
            return 200, {"items": items, "nextCursor": next_cursor}

        if issue is not None and not status_path and method == "GET":
            result = self.store.get_issue(project, user, domain.issue_id(issue))
        elif status_path and method == "PATCH":
            version = domain.expected_version(environ.get("HTTP_X_EXPECTED_VERSION"))
            status = domain.status_change(_read_json(environ))
            result = self.store.transition(project, user, domain.issue_id(issue), status, version)
        else:
            raise NotFound("not found")
        headers.append(("ETag", f'"{result["version"]}"'))
        return 200, result
