#!/usr/bin/env bash

set -euo pipefail

commit="${SSH_ORIGINAL_COMMAND:-${1:-}}"
repository="/opt/pocket48-summarizer"
database="/var/lib/pocket48-summarizer/pocket48.sqlite3"
# shellcheck source=deploy-common.sh
source "$repository/scripts/deploy-common.sh"

if [[ ! "$commit" =~ ^[0-9a-f]{40}$ ]]; then
  echo "A full lowercase Git commit SHA is required." >&2
  exit 2
fi

cd "$repository"
git fetch --prune origin main
git cat-file -e "$commit^{commit}"
git merge-base --is-ancestor "$commit" origin/main
git checkout main
git merge --ff-only "$commit"
test "$(git rev-parse HEAD)" = "$commit"

CLIP_DRAIN_SECONDS=600 WORKER_DRAIN_SECONDS=600 \
  ./scripts/deploy-release.sh "$commit"

for attempt in 1 2 3 4 5; do
  if public_health_check "$commit"; then
    break
  fi
  if [[ "$attempt" == "5" ]]; then
    echo "Production health check failed for $commit at $PUBLIC_BASE_URL/healthz" >&2
    exit 1
  fi
  sleep 2
done

test "$(
  sqlite3 "$database" \
    "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='video_clip_exports';"
)" = "1"
test "$(
  sqlite3 "$database" \
    "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='clip_boundary_suggestions';"
)" = "1"
test "$(
  sqlite3 "$database" "
    SELECT COUNT(*)
    FROM video_clips AS legacy
    LEFT JOIN video_clip_exports AS exported
      ON exported.job_id = legacy.job_id
     AND exported.request_id = 'legacy:' || legacy.timeline_index
    WHERE exported.id IS NULL;
  "
)" = "0"

echo "Production deployment passed for $commit"
