#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

if [[ -z "${PROBATUM_TEST_POSTGRES_DSN:-}" ]]; then
  echo "ERROR: PROBATUM_TEST_POSTGRES_DSN must point to a disposable PostgreSQL 16 database." >&2
  exit 2
fi

python - <<'PY'
import importlib.util
import sys
if importlib.util.find_spec("psycopg") is None:
    print("ERROR: psycopg 3 is not installed. Install requirements.txt first.", file=sys.stderr)
    raise SystemExit(2)
PY

python -m compileall -q probatum
python -m pytest -q tests/test_v020_persistence.py
python -m pytest -q tests/test_v020_budget.py tests/test_v020_durable_jobs.py tests/test_v020_ops.py

suite_timeout="${PROBATUM_TEST_SUITE_TIMEOUT_SECONDS:-1500}"
if ! command -v timeout >/dev/null 2>&1; then
  echo "ERROR: GNU timeout is required to bound the full repository test run." >&2
  exit 2
fi
timeout --signal=TERM --kill-after=30s "${suite_timeout}s" python -m pytest -q

echo "v0.20 PostgreSQL, focused persistence/worker, and full repository acceptance tests passed."
