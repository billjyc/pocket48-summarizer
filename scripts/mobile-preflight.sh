#!/bin/bash
# Read-only check of mobile jobs before any restart, slot switch or deploy.
# Prints counts only. Never prints tokens, URLs, keys or audio content.
# Exit 0: safe to stop. Exit 2: active leases or unknown remote outcomes exist.
set -euo pipefail
DATABASE="${1:-${DATABASE_PATH:-}}"
if [[ -z "$DATABASE" ]]; then
  echo "usage: mobile-preflight.sh <sqlite-path>" >&2
  exit 64
fi
if [[ ! -f "$DATABASE" ]]; then
  echo "no database; nothing to drain"
  exit 0
fi
query() { sqlite3 -readonly "$DATABASE" "$1"; }
has_table="$(query "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='mobile_jobs';")"
if [[ "$has_table" == "0" ]]; then
  echo "mobile tables absent; nothing to drain"
  exit 0
fi
now_ms="$(( $(date +%s) * 1000 ))"
active="$(query "SELECT COUNT(*) FROM mobile_jobs WHERE state IN ('queued','transcribing','normalizing','summarizing','highlighting','cancelling');")"
leased="$(query "SELECT COUNT(*) FROM mobile_jobs WHERE lease_until_ms > $now_ms;")"
unknown="$(query "SELECT COUNT(*) FROM mobile_stages WHERE submit_state IN ('submitting','submitted','unknown');")"
echo "mobile_jobs_active=$active mobile_jobs_leased=$leased mobile_stages_in_flight_or_unknown=$unknown"
if [[ "$active" != "0" || "$leased" != "0" || "$unknown" != "0" ]]; then
  echo "NOT SAFE: wait for drain; do not restart or switch slots" >&2
  exit 2
fi
