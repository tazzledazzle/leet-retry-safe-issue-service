#!/usr/bin/env bash
# Unit, contract and end-to-end tests.
set -euo pipefail
if [ -z "${TEST_TMP:-}" ]; then exec "$(dirname "$0")/with_postgres.sh" "$0"; fi
(cd "$ROOT/service" && python -m pytest -q tests)
(cd "$ROOT/adapter" && go vet ./... && go test -race ./...)
python "$ROOT/scripts/e2e.py"
