#!/usr/bin/env bash
# Load tests both storage approaches locally. Options are passed to loadtest.py.
exec "$(dirname "$0")/with_postgres.sh" bash -c 'python "$ROOT/scripts/loadtest.py" "$@"' _ "$@"
