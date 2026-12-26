"""Versioned, forward-only migrations: python -m issue_service.migrate

Files are named NNNN_description.sql. Applied files must never be edited.
"""

import hashlib
import os
from pathlib import Path

import psycopg

DIRECTORY = Path(__file__).parent / "migrations"


def available() -> list[tuple[int, str, str, str]]:
    """(version, name, sql, checksum) in order."""
    found = []
    for path in sorted(DIRECTORY.glob("[0-9]*.sql")):
        sql = path.read_text()
        found.append((int(path.name.split("_")[0]), path.name, sql, hashlib.sha256(sql.encode()).hexdigest()))
    if len({f[0] for f in found}) != len(found):
        raise RuntimeError("two migrations share a version number")
    return found


def _applied(conn) -> dict[int, str]:
    if conn.execute("SELECT to_regclass('schema_migrations')").fetchone()[0] is None:
        return {}
    return dict(conn.execute("SELECT version, checksum FROM schema_migrations").fetchall())


def _verify(version: int, name: str, checksum: str, applied: dict[int, str]) -> None:
    if applied[version] != checksum:
        raise RuntimeError(f"{name} was edited after being applied")


def migrate(dsn: str) -> list[str]:
    """Applies pending migrations in one transaction and returns their names."""
    ran = []
    with psycopg.connect(dsn) as conn:
        conn.execute("SELECT pg_advisory_xact_lock(727274)")  # one migrator at a time
        conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations (version int PRIMARY KEY, name text NOT NULL,"
            " checksum text NOT NULL, applied_at timestamptz NOT NULL DEFAULT now())"
        )
        applied = _applied(conn)
        for version, name, sql, checksum in available():
            if version in applied:
                _verify(version, name, checksum, applied)
                continue
            conn.execute(sql)
            conn.execute(
                "INSERT INTO schema_migrations (version, name, checksum) VALUES (%s, %s, %s)",
                (version, name, checksum),
            )
            ran.append(name)
    return ran


def require_current(dsn: str) -> None:
    """Refuses to start on an old schema. A newer schema is fine (rolling deploys)."""
    with psycopg.connect(dsn) as conn:
        applied = _applied(conn)
    for version, name, _, checksum in available():
        if version not in applied:
            raise RuntimeError(f"pending migration {name}: run python -m issue_service.migrate")
        _verify(version, name, checksum, applied)


if __name__ == "__main__":
    done = migrate(os.environ["DATABASE_URL"])
    print("applied: " + ", ".join(done) if done else "schema is up to date")
