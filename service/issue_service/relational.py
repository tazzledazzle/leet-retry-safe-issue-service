"""Approach A: mutable rows updated inside transactions."""

import uuid

from . import domain
from .db import PostgresStore, public
from .errors import NotFound, VersionConflict


class RelationalStore(PostgresStore):
    table = "issues"

    def create_issue(self, project, user, key, fingerprint, title, description, regression_of=None):
        with self.transaction() as conn:
            self.authorize(conn, project, user, write=True)
            if saved := self.claim_key(conn, project, user, key, fingerprint):
                return saved, True
            if regression_of:
                self.check_regression(conn, project, regression_of)
            row = conn.execute(
                "INSERT INTO issues (id, project_id, seq, title, description, status, version,"
                " created_by, created_at, updated_at, regression_of)"
                " VALUES (%s, %s, %s, %s, %s, 'open', 1, %s, now(), now(), %s) RETURNING *",
                (uuid.uuid4(), project, self.next_seq(conn, project), title, description, user, regression_of),
            ).fetchone()
            issue = public(row)
            self.save_response(conn, project, user, key, issue)
        return issue, False

    def transition(self, project, user, issue, status, expected_version):
        with self.transaction() as conn:
            self.authorize(conn, project, user, write=True)
            current = conn.execute(
                "SELECT status, version FROM issues WHERE id = %s AND project_id = %s", (issue, project)
            ).fetchone()
            if current is None:
                raise NotFound("issue not found")
            domain.check_transition(current["status"], expected_version, current["version"], status)
            # The version predicate is what actually stops a concurrent overwrite.
            row = conn.execute(
                "UPDATE issues SET status = %s, version = version + 1, updated_at = now()"
                " WHERE id = %s AND version = %s RETURNING *",
                (status, issue, expected_version),
            ).fetchone()
            if row is None:
                raise VersionConflict("issue was updated concurrently")
        return public(row)
