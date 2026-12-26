#!/usr/bin/env bash
# Runs every test against a throwaway PostgreSQL that is removed afterwards.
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
"$PGBIN/pg_ctl" -D "$TMP/data" -l "$TMP/pg.log" -o "-k $TMP -c listen_addresses=''" -w start >/dev/null
export TEST_DATABASE_URL="host=$TMP user=postgres dbname=postgres"

[ -d "$ROOT/.venv" ] || uv venv -q "$ROOT/.venv"
uv pip install -q --python "$ROOT/.venv/bin/python" -r "$ROOT/service/requirements-dev.txt"
(cd "$ROOT/service" && "$ROOT/.venv/bin/python" -m pytest -q tests)
if [ -f "$ROOT/adapter/go.mod" ]; then (cd "$ROOT/adapter" && go vet ./... && go test -race ./...); fi
if [ -f "$ROOT/scripts/e2e.py" ]; then "$ROOT/.venv/bin/python" "$ROOT/scripts/e2e.py" "$TMP"; fi
