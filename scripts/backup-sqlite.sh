#!/usr/bin/env bash

set -euo pipefail

# Paths are overridable for isolated restore drills; production keeps the
# /var/lib + /var/backups defaults used by pocket48-summarizer-backup.service.
database="${POCKET48_DATABASE:-/var/lib/pocket48-summarizer/pocket48.sqlite3}"
backup_dir="${POCKET48_BACKUP_DIR:-/var/backups/pocket48-summarizer}"
retention_days="${POCKET48_BACKUP_RETENTION_DAYS:-14}"

if [[ ! -f "$database" ]]; then
  exit 0
fi

mkdir -p "$backup_dir"
timestamp="$(date -u +%Y%m%dT%H%M%SZ)"
temporary="$backup_dir/.pocket48-$timestamp.sqlite3.tmp"
destination="$backup_dir/pocket48-$timestamp.sqlite3"
marker_temporary="$backup_dir/.last-success.json.tmp"
marker="$backup_dir/last-success.json"

cleanup() {
  rm -f -- "$temporary" "$marker_temporary"
}
trap cleanup EXIT

rm -f -- "$temporary"
# SQLite .backup reads a consistent snapshot including committed WAL frames.
sqlite3 "$database" ".timeout 10000" ".backup '$temporary'"

integrity="$(sqlite3 "$temporary" "PRAGMA integrity_check;")"
if [[ "$integrity" != "ok" ]]; then
  echo "Backup integrity check failed." >&2
  exit 1
fi
foreign_keys="$(sqlite3 "$temporary" "PRAGMA foreign_key_check;")"
if [[ -n "$foreign_keys" ]]; then
  echo "Backup foreign key check failed." >&2
  exit 1
fi

if stat -c %s "$temporary" >/dev/null 2>&1; then
  size_bytes="$(stat -c %s "$temporary")"
else
  size_bytes="$(stat -f %z "$temporary")"
fi
if [[ "$size_bytes" -le 0 ]]; then
  echo "Backup file is empty." >&2
  exit 1
fi
if command -v sha256sum >/dev/null 2>&1; then
  sha256="$(sha256sum "$temporary" | awk '{print $1}')"
else
  sha256="$(shasum -a 256 "$temporary" | awk '{print $1}')"
fi
finished_ms="$(python3 -c 'import time; print(time.time_ns() // 1_000_000)')"

chmod 600 "$temporary"
mv -f "$temporary" "$destination"
printf '{"finished_ms":%s,"filename":"%s","size_bytes":%s,"sha256":"%s","integrity":"ok"}\n' \
  "$finished_ms" "${destination##*/}" "$size_bytes" "$sha256" \
  > "$marker_temporary"
chmod 600 "$marker_temporary"
mv -f "$marker_temporary" "$marker"

find "$backup_dir" -type f -name 'pocket48-*.sqlite3' -mtime +"$retention_days" \
  -exec rm -f -- {} +
