"""Approach B: pure decisions, an append-only event stream per issue, and a read model."""

import uuid
from datetime import datetime, timezone

from psycopg.errors import UniqueViolation
from psycopg.types.json import Jsonb

from . import domain
from .db import PostgresStore, public
from .errors import NotFound, VersionConflict

CREATED = "issue_created"
STATUS_CHANGED = "status_changed"


# --- pure core: (state, command) -> event -> new state -------------------------

def decide_transition(state: dict, status: str, expected_version: int) -> tuple[str, dict]:
    domain.check_transition(state["status"], expected_version, state["version"], status)
    return STATUS_CHANGED, {"status": status}


def evolve(state: dict | None, event: dict) -> dict:
    """Returns a new state; the previous one is never modified."""
    at = event["occurred_at"]
    if event["type"] == CREATED:
        return {
            "id": event["issue_id"],
            "project_id": event["project_id"],
            "status": "open",
            "version": event["version"],
            "created_by": event["actor"],
            "created_at": at,
            "updated_at": at,
            "regression_of": None,  # events written before this field existed
            **event["data"],  # seq, title, description, regression_of
        }
    return {**state, **event["data"], "version": event["version"], "updated_at": at}


def fold(events: list[dict]) -> dict | None:
    state = None
    for event in events:
        state = evolve(state, event)
    return state


# --- imperative shell ----------------------------------------------------------

class EventLogStore(PostgresStore):
    table = "issue_views"

    def _append(self, conn, issue, version, project, type_, data, actor) -> dict:
        event = dict(
            issue_id=issue, version=version, project_id=project, type=type_,
            data=data, actor=actor, occurred_at=datetime.now(timezone.utc),
        )
        conn.execute(
            "INSERT INTO issue_events VALUES (%(issue_id)s, %(version)s, %(project_id)s,"
            " %(type)s, %(data)s, %(actor)s, %(occurred_at)s)",
            {**event, "data": Jsonb(data)},
        )
        return event

    def _project(self, conn, state: dict) -> None:
        conn.execute(
            "INSERT INTO issue_views (id, project_id, seq, title, description, status, version,"
            " created_by, created_at, updated_at, regression_of) VALUES (%(id)s, %(project_id)s, %(seq)s, %(title)s,"
            " %(description)s, %(status)s, %(version)s, %(created_by)s, %(created_at)s, %(updated_at)s,"
            " %(regression_of)s)"
            " ON CONFLICT (id) DO UPDATE SET status = EXCLUDED.status,"
            " version = EXCLUDED.version, updated_at = EXCLUDED.updated_at",
            state,
        )

    def create_issue(self, project, user, key, fingerprint, title, description, regression_of=None):
        with self.transaction() as conn:
            self.authorize(conn, project, user, write=True)
            if saved := self.claim_key(conn, project, user, key, fingerprint):
                return saved, True
            if regression_of:
                self.check_regression(conn, project, regression_of)
            data = {"seq": self.next_seq(conn, project), "title": title, "description": description,
                    "regression_of": regression_of}
            state = evolve(None, self._append(conn, uuid.uuid4(), 1, project, CREATED, data, user))
            self._project(conn, state)
            issue = public(state)
            self.save_response(conn, project, user, key, issue)
        return issue, False

    def transition(self, project, user, issue, status, expected_version):
        try:
            with self.transaction() as conn:
                self.authorize(conn, project, user, write=True)
                state = fold(conn.execute(
                    "SELECT * FROM issue_events WHERE issue_id = %s AND project_id = %s ORDER BY version",
                    (issue, project),
                ).fetchall())
                if state is None:
                    raise NotFound("issue not found")
                type_, data = decide_transition(state, status, expected_version)
                event = self._append(conn, issue, state["version"] + 1, project, type_, data, user)
                state = evolve(state, event)
                self._project(conn, state)
        except UniqueViolation:  # someone else appended this version first
            raise VersionConflict("issue was updated concurrently") from None
        return public(state)
