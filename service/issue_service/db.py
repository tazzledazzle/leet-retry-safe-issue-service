"""PostgreSQL plumbing and the steps both storage approaches share."""

from contextlib import contextmanager
import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool, PoolTimeout, TooManyRequests

from .errors import Forbidden, Invalid, KeyReused, NotDone, NotFound, Unavailable

KEY_TTL = "24 hours"


def public(row: dict) -> dict:
    """A fresh JSON-safe copy of an issue row; callers never share store state."""
    return {
        "id": str(row["id"]),
        "projectId": row["project_id"],
        "title": row["title"],
        "description": row["description"],
        "status": row["status"],
        "version": row["version"],
        "regressionOf": str(row["regression_of"]) if row["regression_of"] else None,
        "createdBy": row["created_by"],
        "createdAt": row["created_at"].isoformat(),
        "updatedAt": row["updated_at"].isoformat(),
    }


class PostgresStore:
    table: str  # where reads come from; a class constant, never user input

    def __init__(self, dsn: str, pool_size: int = 10):
        options = "-c timezone=UTC -c statement_timeout=5000 -c lock_timeout=3000 -c idle_in_transaction_session_timeout=10000"
        self._pool = ConnectionPool(
            dsn,
            min_size=1,
            max_size=pool_size,
            timeout=2,  # fail fast when saturated instead of queueing forever
            max_waiting=pool_size * 4,
            kwargs={"row_factory": dict_row, "options": options},
            check=ConnectionPool.check_connection,
            open=True,
        )

    def close(self) -> None:
        self._pool.close()

    @contextmanager
    def transaction(self):
        """Commits on success, rolls back everything on any exception."""
        try:
            with self._pool.connection() as conn, conn.transaction():
                yield conn
        except (psycopg.OperationalError, PoolTimeout, TooManyRequests) as exc:
            raise Unavailable("storage is busy, retry later") from exc

    def ping(self) -> None:
        with self.transaction() as conn:
            conn.execute("SELECT 1")

    def authorize(self, conn, project: str, user: str, *, write: bool = False) -> None:
        # FOR SHARE: a membership cannot be revoked while this write is in flight.
        row = conn.execute(
            "SELECT role FROM memberships WHERE project_id = %s AND user_id = %s"
            + (" FOR SHARE" if write else ""),
            (project, user),
        ).fetchone()
        if row is None:
            raise NotFound("project not found")  # don't reveal that it exists
        if write and row["role"] != "member":
            raise Forbidden("read-only access")

    def claim_key(self, conn, project: str, user: str, key: str, fingerprint: str) -> dict | None:
        """Returns None if this request now owns the key, else the saved response.

        A concurrent duplicate blocks on the INSERT until the first transaction
        ends: if it commits we replay it, if it rolls back we take over.
        """
        scope = (project, user, key)
        conn.execute(
            "DELETE FROM idempotency_keys WHERE project_id = %s AND user_id = %s AND key = %s"
            " AND created_at < now() - %s::interval",
            (*scope, KEY_TTL),
        )
        claimed = conn.execute(
            "INSERT INTO idempotency_keys (project_id, user_id, key, fingerprint)"
            " VALUES (%s, %s, %s, %s) ON CONFLICT DO NOTHING RETURNING key",
            (*scope, fingerprint),
        ).fetchone()
        if claimed:
            return None
        saved = conn.execute(
            "SELECT fingerprint, response FROM idempotency_keys"
            " WHERE project_id = %s AND user_id = %s AND key = %s",
            scope,
        ).fetchone()
        if saved is None:  # purged between the two statements
            raise Unavailable("retry the request")
        if saved["fingerprint"] != fingerprint:
            raise KeyReused("this Idempotency-Key was used with a different body")
        return saved["response"]

    def save_response(self, conn, project: str, user: str, key: str, response: dict) -> None:
        conn.execute(
            "UPDATE idempotency_keys SET response = %s"
            " WHERE project_id = %s AND user_id = %s AND key = %s",
            (Jsonb(response), project, user, key),
        )

    def next_seq(self, conn, project: str) -> int:
        # The row lock lasts until commit, so sequence order equals commit order
        # and a paginating reader can never skip a late-committing issue.
        return conn.execute(
            "UPDATE projects SET last_seq = last_seq + 1 WHERE id = %s RETURNING last_seq",
            (project,),
        ).fetchone()["last_seq"]

    def purge_expired_keys(self) -> int:
        with self.transaction() as conn:
            return conn.execute(
                "DELETE FROM idempotency_keys WHERE created_at < now() - %s::interval", (KEY_TTL,)
            ).rowcount

    def check_regression(self, conn, project: str, origin: str) -> None:
        row = conn.execute(
            f"SELECT status FROM {self.table} WHERE id = %s AND project_id = %s", (origin, project)
        ).fetchone()
        if row is None:
            raise Invalid("regressionOf does not match an issue in this project")
        if row["status"] != "done":  # safe without a lock: done is final
            raise NotDone("only done issues can have regressions")

    def list_projects(self, user: str) -> list[dict]:
        with self.transaction() as conn:
            return conn.execute(
                "SELECT project_id AS id, role FROM memberships WHERE user_id = %s ORDER BY project_id LIMIT 200",
                (user,),
            ).fetchall()

    def role(self, project: str, user: str) -> str | None:
        return next((p["role"] for p in self.list_projects(user) if p["id"] == project), None)

    def get_issue(self, project: str, user: str, issue: str) -> dict:
        with self.transaction() as conn:
            self.authorize(conn, project, user)
            row = conn.execute(
                f"SELECT * FROM {self.table} WHERE id = %s AND project_id = %s", (issue, project)
            ).fetchone()
        if row is None:
            raise NotFound("issue not found")
        return public(row)

    def list_issues(
        self, project: str, user: str, after: int, limit: int, regression_of: str | None = None
    ) -> tuple[list[dict], int | None]:
        with self.transaction() as conn:
            self.authorize(conn, project, user)
            where, params = "project_id = %s AND seq > %s", [project, after]
            if regression_of:
                where, params = where + " AND regression_of = %s", [*params, regression_of]
            rows = conn.execute(
                f"SELECT * FROM {self.table} WHERE {where} ORDER BY seq LIMIT %s",
                (*params, limit + 1),  # one extra row tells us if there is more
            ).fetchall()
        page = rows[:limit]
        return [public(r) for r in page], page[-1]["seq"] if len(rows) > limit else None
