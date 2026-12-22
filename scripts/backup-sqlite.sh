#!/usr/bin/env bash

set -euo pipefail

script_dir="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
python_bin="${POCKET48_BACKUP_PYTHON:-python3}"
exec "$python_bin" "$script_dir/backup_sqlite.py"
