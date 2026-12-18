#!/bin/bash
# Read-only safety gate for mobile AI work before any restart, slot switch or deploy.
# Prints counts only. Never prints tokens, URLs, keys, paths of audio or audio content.
#
# Usage: mobile-preflight.sh <sqlite-path> [--first-deploy]
#
# Exit codes (fail closed; this script never restarts or changes anything):
#   0   safe: no active mobile work, no in-flight or unknown remote calls,
#       budget ledger consistent
#   2   NOT SAFE: active jobs, leases, in-flight/unknown ASR/summary/highlight/budget
#       calls, or budget guard fail_closed
#   3   NOT SAFE: database missing at the expected path, unreadable, locked, corrupt,
#       wrong Pocket48 database, or inconsistent budget ledger. Only an explicit
#       --first-deploy accepts a missing/empty database.
#   64  usage error
#   69  python3 is not installed
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

if [[ -n "${MOBILE_PREFLIGHT_PYTHON:-}" ]]; then
  PYTHON="$MOBILE_PREFLIGHT_PYTHON"
elif [[ -x "$SCRIPT_DIR/../.venv/bin/python" ]]; then
  PYTHON="$SCRIPT_DIR/../.venv/bin/python"
elif command -v python3 >/dev/null 2>&1; then
  PYTHON="$(command -v python3)"
else
  echo "NOT SAFE: python3 is not installed" >&2
  exit 69
fi

exec "$PYTHON" "$SCRIPT_DIR/mobile_preflight.py" "$@"
