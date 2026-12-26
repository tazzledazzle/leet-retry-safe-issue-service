#!/usr/bin/env bash
# Unit, contract and end-to-end tests.
set -euo pipefail
if [ -z "${TEST_TMP:-}" ]; then exec "$(dirname "$0")/with_postgres.sh" "$0"; fi
MIN_COVERAGE=86  # "greater than 85%", checked for each language
(cd "$ROOT/service" && COVERAGE_FILE="$TEST_TMP/.coverage" python -m pytest -q tests \
  --cov=issue_service --cov-branch --cov-report=term --cov-fail-under="$MIN_COVERAGE")
(cd "$ROOT/adapter" && go vet ./... && go test -race -coverprofile="$TEST_TMP/go.cov" ./... &&
  go tool cover -func="$TEST_TMP/go.cov" | awk -v min="$MIN_COVERAGE" '/^total:/ {
    print "adapter coverage: " $3; if ($3 + 0 < min) { print "below " min "%"; exit 1 } }')
python "$ROOT/scripts/e2e.py"
