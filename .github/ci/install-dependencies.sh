#!/usr/bin/env bash
set -euo pipefail

# setup-python uses a separate interpreter from Ubuntu's system Python.
# Install both sets concurrently, but require both to succeed before testing.
(
  python -m pip install --disable-pip-version-check -r requirements.lock "$@"
  python -m pip install --disable-pip-version-check --no-deps .
) &
pip_pid=$!

apt_status=0
sudo apt-get update && sudo apt-get install -y --allow-downgrades \
  ffmpeg \
  fontconfig \
  fonts-lxgw-wenkai \
  fonts-noto-cjk \
  fonts-noto-color-emoji=2.042-1 \
  sqlite3 || apt_status=$?

wait "$pip_pid"
exit "$apt_status"
