"""Internal WSGI API. Only the Go adapter may call it."""

import hmac
import json
import logging
import re
from http import HTTPStatus
from urllib.parse import parse_qs

from . import domain
from .cursor import CursorCodec
from .errors import Invalid, NotFound, ServiceError

log = logging.getLogger("issue_service")

MAX_BODY = 64 * 1024
_ROUTE = re.compile(r"/internal/projects/([^/]+)/issues(?:/([^/]+)(/status)?)?")


def _read_json(environ) -> object:
    try:
        length = int(environ.get("CONTENT_LENGTH") or 0)
        if not 0 < length <= MAX_BODY:
            raise Invalid("body is missing or too large")
        return json.loads(environ["wsgi.input"].read(length))
    except (ValueError, RecursionError):
        raise Invalid("body is not valid JSON") from None


class Application:
    def __init__(self, store, internal_token: str, cursors: CursorCodec):
        self.store = store
        self.cursors = cursors
        self._token = internal_token.encode()

    def __call__(self, environ, start_response):
        headers: list[tuple[str, str]] = []
        try:
            status, body = self._dispatch(environ, headers)
        except ServiceError as exc:
            status, body = exc.status, {"error": {"code": exc.code, "message": exc.message}}
            if status == 503:
                headers.append(("Retry-After", "1"))
        except Exception:
            log.exception("unhandled error request_id=%s", environ.get("HTTP_X_REQUEST_ID"))
            status, body = 500, {"error": {"code": "internal", "message": "internal error"}}
        payload = json.dumps(body).encode()
        headers += [("Content-Type", "application/json"), ("Content-Length", str(len(payload)))]
        start_response(f"{status} {HTTPStatus(status).phrase}", headers)
        return [payload]

    def _dispatch(self, environ, headers):
        method, path = environ["REQUEST_METHOD"], environ.get("PATH_INFO", "")
        if method == "GET" and path == "/healthz":
            return 200, {"status": "ok"}
        if method == "GET" and path == "/readyz":
            self.store.ping()
            return 200, {"status": "ready"}

        given = environ.get("HTTP_X_INTERNAL_TOKEN", "").encode("latin-1")
        user = environ.get("HTTP_X_USER_ID", "")
        match = _ROUTE.fullmatch(path)
        if not hmac.compare_digest(given, self._token) or not user or not match:
            raise NotFound("not found")
        project = domain.project_id(match[1])
        issue, status_path = match[2], match[3]

        if issue is None and method == "POST":
            key = domain.idempotency_key(environ.get("HTTP_IDEMPOTENCY_KEY"))
            title, description = domain.new_issue(_read_json(environ))
            result, replayed = self.store.create_issue(
                project, user, key, domain.fingerprint(title, description), title, description
            )
            # A replay is the original snapshot, so its ETag may be out of date.
            headers.append(("ETag", f'"{result["version"]}"'))
            if replayed:
                headers.append(("Idempotent-Replayed", "true"))
            return 201, result

        if issue is None and method == "GET":
            query = parse_qs(environ.get("QUERY_STRING", ""), keep_blank_values=True)
            limit = domain.page_size(query.get("limit", [None])[0])
            cursor = query.get("cursor", [None])[0]
            after = self.cursors.decode(project, cursor) if cursor is not None else 0
            items, last = self.store.list_issues(project, user, after, limit)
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
