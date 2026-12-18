#!/bin/bash
# Read-only safety gate for mobile AI work before any restart, slot switch or deploy.
# Prints counts only. Never prints tokens, URLs, keys, paths of audio or audio content.
#
# Usage: mobile-preflight.sh <sqlite-path> [--first-deploy]
#
# Exit codes (fail closed; this script never restarts or changes anything):
#   0   safe: no active mobile work, no in-flight or unknown remote calls
#   2   NOT SAFE: active jobs, leases, or in-flight/unknown ASR, summary or highlight calls
#   3   NOT SAFE: database missing at the expected path, unreadable, corrupt, or not a
#       Pocket48 database. Only an explicit --first-deploy accepts a missing/empty database.
#   64  usage error
#   69  sqlite3 is not installed
set -uo pipefail

DATABASE=""
FIRST_DEPLOY=false
for arg in "$@"; do
  case "$arg" in
    --first-deploy) FIRST_DEPLOY=true ;;
    -*) echo "unknown option" >&2; exit 64 ;;
    *) if [[ -z "$DATABASE" ]]; then DATABASE="$arg"; else echo "usage error" >&2; exit 64; fi ;;
  esac
done
DATABASE="${DATABASE:-${DATABASE_PATH:-}}"
if [[ -z "$DATABASE" ]]; then
  echo "usage: mobile-preflight.sh <sqlite-path> [--first-deploy]" >&2
  exit 64
fi
command -v sqlite3 >/dev/null 2>&1 || { echo "NOT SAFE: sqlite3 not installed" >&2; exit 69; }

unsafe() { echo "NOT SAFE: $1" >&2; exit 3; }

if [[ ! -e "$DATABASE" ]]; then
  if [[ "$FIRST_DEPLOY" == true ]]; then
    echo "first deploy: no database at the expected path; nothing to drain"
    exit 0
  fi
  unsafe "database not found at the expected path (use --first-deploy only for an explicit empty first deployment)"
fi
[[ -f "$DATABASE" && -r "$DATABASE" ]] || unsafe "database path is not a readable file"

# Any sqlite error (corruption, permissions, locked) must fail closed rather than read as zero.
query() { sqlite3 -readonly -bail "$DATABASE" "$1" 2>/dev/null; }
count() {
  local out
  out="$(query "$1")" || return 1
  [[ "$out" =~ ^[0-9]+$ ]] || return 1
  printf '%s' "$out"
}
has_table() { count "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='$1';"; }

integrity="$(query "PRAGMA quick_check;")" || unsafe "database unreadable or corrupt"
[[ "$integrity" == "ok" ]] || unsafe "database integrity check failed"

migrations="$(has_table schema_migrations)" || unsafe "database unreadable"
if [[ "$migrations" == "0" ]]; then
  if [[ "$FIRST_DEPLOY" == true ]]; then
    echo "first deploy: database file has no schema yet; nothing to drain"
    exit 0
  fi
  unsafe "file exists but is not an initialized Pocket48 database (wrong path?)"
fi

now_ms="$(( $(date +%s) * 1000 ))"
total=0
report=""
# name | table | where-clause. Tables from migrations 038-041; a table that is genuinely absent
# means that migration has not run, so it cannot hold work.
checks=(
  "mobile_jobs_active|mobile_jobs|state IN ('queued','transcribing','normalizing','summarizing','highlighting','cancelling')"
  "mobile_jobs_leased|mobile_jobs|lease_until_ms > $now_ms"
  "mobile_stages_in_flight_or_unknown|mobile_stages|submit_state IN ('submitting','submitted','unknown')"
  "mobile_summary_nodes_calling_or_unknown|mobile_summary_nodes|state IN ('calling','unknown')"
  "mobile_highlight_calls_calling_or_unknown|mobile_highlight_calls|state IN ('calling','unknown')"
)
for entry in "${checks[@]}"; do
  IFS='|' read -r name table where <<<"$entry"
  present="$(has_table "$table")" || unsafe "database unreadable"
  if [[ "$present" == "0" ]]; then
    report+="$name=absent "
    continue
  fi
  value="$(count "SELECT COUNT(*) FROM $table WHERE $where;")" || unsafe "could not read $table"
  report+="$name=$value "
  total=$(( total + value ))
done
echo "${report% }"
if (( total != 0 )); then
  echo "NOT SAFE: wait for drain or resolve unknown calls; do not restart or switch slots" >&2
  exit 2
fi
exit 0
