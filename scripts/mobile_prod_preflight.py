#!/usr/bin/env python3
"""Read-only preflight for the current Tencent Cloud mobile production layout."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from pocket48_summarizer.ops_preflight import run_checks


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--mode", choices=["preflight", "post-deploy"], default="preflight"
    )
    parser.add_argument("--profile", choices=["mobile", "legacy"], default="mobile")
    parser.add_argument("--app-env")
    parser.add_argument("--health-url")
    parser.add_argument("--expected-release")
    parser.add_argument("--database-path")
    parser.add_argument("--runtime-dir")
    parser.add_argument("--backup-dir")
    parser.add_argument("--nginx-conf")
    parser.add_argument("--domain", default="api.snh48stats.top")
    parser.add_argument(
        "--venv-dir",
        default=None,
        help=(
            "production virtualenv; default resolves from the API unit ExecStart, "
            "then <release>/.venv, then /opt/pocket48-mobile/.venv"
        ),
    )
    parser.add_argument("--systemctl-bin", default="systemctl")
    parser.add_argument("--health-timeout", type=float, default=5.0)
    parser.add_argument("--health-ca-file", default="")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--strict", action="store_true")
    args = parser.parse_args(argv)
    result = run_checks(
        mode=args.mode,
        profile_name=args.profile,
        app_env_file=args.app_env,
        health_url=args.health_url,
        expected_release=args.expected_release or "",
        database_path=args.database_path,
        runtime_dir=args.runtime_dir,
        backup_dir=args.backup_dir,
        nginx_conf=args.nginx_conf,
        domain=args.domain,
        systemctl_bin=args.systemctl_bin,
        health_timeout=args.health_timeout,
        health_ca_file=args.health_ca_file,
        venv_dir=args.venv_dir,
    )
    if args.json:
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    else:
        print(
            f"status={result['status']} warnings={result['warnings']} errors={result['errors']}"
        )
    if result["status"] == "failed":
        return 1
    if args.strict and result["warnings"]:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
