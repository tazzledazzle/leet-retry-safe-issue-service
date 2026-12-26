#!/usr/bin/env bash
# Runs a command against a throwaway PostgreSQL and a Python venv, then removes the database.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
TMP="$(mktemp -d /tmp/issuesvc.XXXXXX)"
PGBIN="${PGBIN:-$(dirname "$(command -v pg_ctl)")}"
cleanup() {
  "$PGBIN/pg_ctl" -D "$TMP/data" -m immediate stop >/dev/null 2>&1 || true
  rm -rf "$TMP"
}
trap cleanup EXIT

"$PGBIN/initdb" -D "$TMP/data" -U postgres --auth=trust >/dev/null
"$PGBIN/pg_ctl" -D "$TMP/data" -l "$TMP/pg.log" -o "-k $TMP -c listen_addresses='' -c max_connections=200" -w start >/dev/null
export TEST_DATABASE_URL="host=$TMP user=postgres dbname=postgres" TEST_TMP="$TMP" ROOT

[ -d "$ROOT/.venv" ] || uv venv -q "$ROOT/.venv"
uv pip install -q --python "$ROOT/.venv/bin/python" -r "$ROOT/service/requirements-dev.txt"
export PATH="$ROOT/.venv/bin:$PATH"
"$@"
