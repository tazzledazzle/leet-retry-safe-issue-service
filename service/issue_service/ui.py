"""Server-rendered HTML. It calls the same store methods as the JSON API."""

import json
import re
import uuid
from urllib.parse import parse_qs, urlencode

from jinja2 import Environment, PackageLoader, StrictUndefined, select_autoescape

from . import domain, metrics
from .errors import Invalid, NotFound

_ISSUES = re.compile(r"/projects/([^/]+)/issues(?:/([^/]+)(/status)?)?")
_CSS = "text/css; charset=utf-8"


class UI:
    def __init__(self, store, cursors):
        self.store = store
        self.cursors = cursors
        self.env = Environment(
            loader=PackageLoader("issue_service"), autoescape=select_autoescape(), undefined=StrictUndefined
        )

    def _render(self, headers, template, **context) -> bytes:
        headers.append(("Content-Type", "text/html; charset=utf-8"))
        return self.env.get_template(template).render(**context).encode()

    def error(self, status, message, headers) -> bytes:
        return self._render(headers, "error.html", user=None, status=status, message=message)

    def dispatch(self, environ, path, headers):
        method = environ["REQUEST_METHOD"]
        user = environ.get("HTTP_X_USER_ID", "")
        if method == "GET" and path == "/static/style.css":
            environ["issue.route"] = "ui:static"
            headers.append(("Content-Type", _CSS))
            return 200, self.env.loader.get_source(self.env, "style.css")[0].encode()
        if method == "GET" and path == "/login":
            environ["issue.route"] = "ui:login"
            failed = "failed" in environ.get("QUERY_STRING", "")
            return 200, self._render(headers, "login.html", user=None, failed=failed)
        if not user:
            raise NotFound("not found")
        if method == "GET" and path == "/":
            environ["issue.route"] = "ui:projects"
            return 200, self._render(headers, "projects.html", user=user, projects=self.store.list_projects(user))
        if method == "GET" and path == "/status":
            environ["issue.route"] = "ui:status"
            return 200, self._status(environ, user, headers)

        match = _ISSUES.fullmatch(path)
        if not match:
            raise NotFound("page not found")
        project = domain.project_id(match[1])
        issue, status_path = match[2], match[3]
        environ["issue.route"] = "ui:issues" if issue is None else "ui:status-change" if status_path else "ui:issue"
        if method == "GET" and issue is None:
            return 200, self._list(environ, project, user, headers)
        if method == "GET" and not status_path:
            return 200, self._detail(project, user, domain.issue_id(issue), headers)
        if method == "POST" and issue is None:
            return self._create(environ, project, user, headers)
        if method == "POST" and status_path:
            form = self._form(environ)
            issue = domain.issue_id(issue)
            self.store.transition(
                project, user, issue, domain.status_change({"status": form.get("status")}),
                domain.expected_version(form.get("version")),
            )
            return self._redirect(headers, f"/ui/projects/{project}/issues/{issue}")
        raise NotFound("page not found")

    def _form(self, environ) -> dict[str, str]:
        # Imported here to avoid a cycle with app.
        from .app import read_body

        try:
            parsed = parse_qs(read_body(environ).decode("ascii"), keep_blank_values=True,
                              errors="strict", max_num_fields=10)
        except ValueError:
            raise Invalid("malformed form") from None
        return {name: values[0].replace("\r\n", "\n") for name, values in parsed.items()}

    def _redirect(self, headers, location):
        headers.append(("Location", location))
        return 303, b""

    def _list(self, environ, project, user, headers):
        from .app import query_param

        cursor = query_param(environ, "cursor")
        after = self.cursors.decode(project, cursor) if cursor else 0
        items, last = self.store.list_issues(project, user, after, domain.DEFAULT_PAGE)
        next_query = urlencode({"cursor": self.cursors.encode(project, last)}) if last else None
        return self._render(
            headers, "issues.html", user=user, project=project, items=items, next_query=next_query,
            can_write=self.store.role(project, user) == "member", key=uuid.uuid4().hex,
        )

    def _detail(self, project, user, issue_id, headers):
        issue = self.store.get_issue(project, user, issue_id)
        regressions, more = self.store.list_issues(project, user, 0, domain.MAX_PAGE, issue_id)
        return self._render(
            headers, "issue.html", user=user, project=project, issue=issue, regressions=regressions,
            more_regressions=more is not None, can_write=self.store.role(project, user) == "member",
            moves=sorted(domain.TRANSITIONS[issue["status"]]), key=uuid.uuid4().hex,
        )

    def _create(self, environ, project, user, headers):
        form = self._form(environ)
        # The key is minted when the form is rendered, so a double submit creates one issue.
        key = domain.idempotency_key(form.get("key"))
        body = {"title": form.get("title"), "description": form.get("description", "")}
        if origin := form.get("regressionOf"):
            body["regressionOf"] = origin
        title, description, origin = domain.new_issue(body)
        issue, replayed = self.store.create_issue(
            project, user, key, domain.fingerprint(title, description, origin), title, description, origin
        )
        if replayed:
            metrics.REPLAYS.inc()
        return self._redirect(headers, f"/ui/projects/{project}/issues/{issue['id']}")

    def _status(self, environ, user, headers):
        try:
            adapter = json.loads(environ.get("HTTP_X_ADAPTER_STATS", "{}"))
        except ValueError:
            adapter = {}
        try:
            self.store.ping()
            database = "reachable"
        except Exception:
            database = "unreachable"
        service = {"storage approach": type(self.store).__name__, "database": database}
        return self._render(headers, "status.html", user=user, adapter=adapter, service=service)
