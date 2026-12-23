#!/usr/bin/env python3
"""Application-only release rollback for the current mobile layout.

Keeps the current database, budget ledger, one-shot authorization, restore
safety gate and app.env untouched. Refuses when the current database schema is
not compatible with the target release. Updates only API/Worker release path
systemd drop-ins, restarts services and verifies health; restores previous
systemd configuration if the switch fails.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from pocket48_summarizer import ops_profile, ops_preflight  # noqa: E402
from pocket48_summarizer.mobile.safety_gate import GATE_FILENAME  # noqa: E402

API_UNIT = "pocket48-mobile-api.service"
WORKER_UNIT = "pocket48-mobile-worker.service"


def _mapped(root: str, path: str) -> Path:
    if root and path.startswith("/") and not path.startswith(root + "/"):
        return Path(root) / path.lstrip("/")
    return Path(path)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _schema_versions(db_path: Path) -> set[str]:
    import sqlite3

    connection = sqlite3.connect(
        db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=3
    )
    try:
        connection.row_factory = sqlite3.Row
        if connection.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise RuntimeError("current database quick_check failed")
        return {
            str(row[0])
            for row in connection.execute("SELECT version FROM schema_migrations")
        }
    finally:
        connection.close()


def _dropin_content(unit: str, target_release: str, argv: list[str]) -> str:
    return (
        "[Service]\n"
        f"WorkingDirectory={target_release}\n"
        "ExecStart=\n"
        f"ExecStart={' '.join(argv)}\n"
    )


def _rewrite_argv(
    info: dict[str, Any], current_release: str, target_release: str, unit: str
) -> list[str]:
    argv = [str(item) for item in (info.get("exec_argv") or [])]
    if not argv and info.get("exec_path"):
        argv = [str(info["exec_path"])]
    if not argv:
        raise RuntimeError(f"cannot determine ExecStart for {unit}")
    rewritten: list[str] = []
    replaced = False
    current_prefix = current_release.rstrip("/")
    for arg in argv:
        if arg == current_prefix or arg.startswith(current_prefix + "/"):
            arg = target_release + arg[len(current_prefix):]
            replaced = True
        rewritten.append(arg)
    if not replaced:
        raise RuntimeError(
            f"ExecStart for {unit} does not reference current release; refusing"
        )
    if not Path(rewritten[0]).exists():
        raise RuntimeError(
            f"target executable for {unit} does not exist: {rewritten[0]}"
        )
    return rewritten


def _systemctl(systemctl_bin: str, args: list[str]) -> None:
    result = subprocess.run(
        [systemctl_bin, *args], capture_output=True, text=True, check=False
    )
    if result.returncode != 0:
        raise RuntimeError(f"systemctl {' '.join(args)} failed")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", default="")
    parser.add_argument("--target-release", required=True)
    parser.add_argument("--current-release", default="")
    parser.add_argument("--health-url", default="https://api.snh48stats.top/healthz")
    parser.add_argument("--health-ca-file", default="")
    parser.add_argument("--systemctl-bin", default=os.environ.get("POCKET48_SYSTEMCTL_BIN", "systemctl"))
    parser.add_argument("--confirm", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    result: dict[str, Any] = {"status": "failed", "attempted": False}
    try:
        if not args.confirm and not args.dry_run:
            raise RuntimeError("--confirm is required for application rollback")
        root = args.root.rstrip("/") if args.root else ""
        if not root and os.geteuid() != 0:
            raise RuntimeError("production rollback must run as root")
        app_env_path = _mapped(root, "/etc/pocket48-mobile/app.env")
        app_env = ops_profile.read_env_file_if_present(app_env_path)
        if not app_env:
            raise RuntimeError("missing /etc/pocket48-mobile/app.env")
        api_info = ops_profile.systemd_show(API_UNIT, systemctl_bin=args.systemctl_bin)
        worker_info = ops_profile.systemd_show(WORKER_UNIT, systemctl_bin=args.systemctl_bin)
        if ops_profile.classify_unit(api_info) != "active":
            raise RuntimeError("API service is not active; preflight failed")
        if ops_profile.classify_unit(worker_info) != "active":
            raise RuntimeError("Worker service is not active; preflight failed")
        current = ops_profile.resolve_release(
            ops_profile.MOBILE_PROFILE,
            explicit=args.current_release,
            app_env=app_env,
            systemd_info=api_info,
        )
        current_release = str(current.get("release_dir") or "")
        if not current_release:
            raise RuntimeError("cannot resolve current release")
        target_release = args.target_release
        if root and not target_release.startswith(root):
            target_release = str(_mapped(root, target_release))
        target_path = Path(target_release)
        if not target_path.is_dir():
            raise RuntimeError("target release directory does not exist")
        if target_path.resolve() == Path(current_release).resolve():
            raise RuntimeError("target release is already current")
        target_version = target_path.name if re.fullmatch(r"[0-9a-fA-F]{7,40}", target_path.name) else str(app_env.get("APP_RELEASE", ""))
        if not target_version:
            raise RuntimeError("target release version unknown")
        target_migrations = target_path / "src" / "pocket48_summarizer" / "migrations"
        if not target_migrations.is_dir():
            raise RuntimeError("target release migrations directory missing")
        target_migration_names = {p.name for p in target_migrations.glob("*.sql")}
        db_path, _source = ops_profile.resolve_database_path(
            ops_profile.MOBILE_PROFILE, app_env_path=app_env_path
        )
        if not db_path:
            raise RuntimeError("current database path unknown")
        db_path = str(_mapped(root, db_path))
        if not Path(db_path).is_file():
            raise RuntimeError("current database missing")
        migration_versions = _schema_versions(Path(db_path))
        incompatible = sorted(
            name for name in migration_versions if name not in target_migration_names
        )
        if incompatible:
            hint = ""
            if any(name.startswith("046_") for name in incompatible):
                hint = (
                    "; Migration 046 cannot be reverted: keep the current "
                    "release with paid capabilities disabled or deploy a "
                    "046-compatible forward fix"
                )
            raise RuntimeError(
                "current DB schema migrations are newer/incompatible with target "
                f"release ({incompatible[0]}); use separate DB disaster recovery"
                + hint
            )
        db_hash_before = _sha256(Path(db_path))
        gate_file = Path(db_path).parent / GATE_FILENAME
        gate_before = gate_file.read_bytes() if gate_file.exists() else None
        api_argv = _rewrite_argv(api_info, current_release, target_release, API_UNIT)
        worker_argv = _rewrite_argv(worker_info, current_release, target_release, WORKER_UNIT)
        result.update(
            {
                "current_release": current_release,
                "target_release": target_release,
                "target_version": target_version,
                "database": db_path,
                "schema_migrations": len(migration_versions),
            }
        )
        plans = {
            API_UNIT: _dropin_content(API_UNIT, target_release, api_argv),
            WORKER_UNIT: _dropin_content(WORKER_UNIT, target_release, worker_argv),
        }
        if args.dry_run:
            result.update({"status": "dry-run", "plans": plans})
            return _finish(args, result, 0)
        backup_dir = _mapped(
            root,
            "/var/backups/pocket48-mobile/"
            f"release-rollback-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}-{uuid.uuid4().hex[:6]}",
        )
        backup_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(backup_dir, 0o700)
        manifest = {"version": 1, "entries": [], "backup_dir": str(backup_dir)}
        created: list[Path] = []
        try:
            result["attempted"] = True
            for unit, content in plans.items():
                unit_dir = _mapped(root, f"/etc/systemd/system/{unit}.d")
                if unit_dir.is_dir():
                    for existing in sorted(unit_dir.glob("*.conf")):
                        relative = f"dropins/{unit}/{existing.name}"
                        (backup_dir / relative).parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(existing, backup_dir / relative)
                        manifest["entries"].append(
                            {"unit": unit, "file": existing.name, "backup": relative}
                        )
                target = unit_dir / "zz-pocket48-release-path.conf"
                target.parent.mkdir(parents=True, exist_ok=True)
                if not any(
                    entry["unit"] == unit
                    and entry["file"] == target.name
                    for entry in manifest["entries"]
                ):
                    created.append(target)
                temporary = target.with_name(f".{target.name}.tmp")
                temporary.write_text(content, encoding="utf-8")
                os.chmod(temporary, 0o644)
                temporary.replace(target)
            manifest_path = backup_dir / "manifest.json"
            manifest_path.write_text(
                json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            _systemctl(args.systemctl_bin, ["daemon-reload"])
            _systemctl(args.systemctl_bin, ["restart", API_UNIT, WORKER_UNIT])
            health = ops_preflight.probe_health(
                args.health_url, 5.0, args.health_ca_file
            )
            payload = health.get("payload") or {}
            if not (
                health.get("status_code") == 200
                and health.get("error") is None
                and payload.get("status") == "ok"
                and payload.get("release") == target_version
                and payload.get("missing_configuration") == []
                and payload.get("worker_enabled") is False
            ):
                raise RuntimeError("post-rollback health check failed")
            if _sha256(Path(db_path)) != db_hash_before:
                raise RuntimeError("database changed during application rollback")
            if (gate_file.read_bytes() if gate_file.exists() else None) != gate_before:
                raise RuntimeError("restore safety gate changed during rollback")
            result.update(
                {
                    "status": "rolled_back",
                    "health": {
                        "status_code": health["status_code"],
                        "release": payload.get("release"),
                        "missing_configuration_count": len(
                            payload.get("missing_configuration") or []
                        ),
                        "worker_enabled": payload.get("worker_enabled"),
                    },
                    "database_unchanged": True,
                    "safety_gate_unchanged": True,
                    "backup_dir": str(backup_dir),
                }
            )
            return _finish(args, result, 0)
        except Exception as exc:
            restore_ok = True
            manifest_path = backup_dir / "manifest.json"
            if manifest_path.exists():
                loaded = json.loads(manifest_path.read_text(encoding="utf-8"))
                for entry in loaded.get("entries", []):
                    unit_dir = _mapped(root, f"/etc/systemd/system/{entry['unit']}.d")
                    destination = unit_dir / entry["file"]
                    source = backup_dir / entry["backup"]
                    if source.exists():
                        destination.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(source, destination)
                for path in created:
                    if path.exists() and not any(
                        entry["unit"] in str(path) and entry["file"] == path.name
                        for entry in loaded.get("entries", [])
                    ):
                        path.unlink(missing_ok=True)
            else:
                for path in created:
                    path.unlink(missing_ok=True)
            try:
                _systemctl(args.systemctl_bin, ["daemon-reload"])
                _systemctl(args.systemctl_bin, ["restart", API_UNIT, WORKER_UNIT])
            except Exception:
                restore_ok = False
            result.update(
                {
                    "status": (
                        "failed_rollback_restored"
                        if restore_ok
                        else "failed_rollback_unknown"
                    ),
                    "error": str(exc),
                }
            )
            return _finish(args, result, 1)
    except Exception as exc:
        result.update({"status": "failed", "error": str(exc)})
        return _finish(args, result, 1)


def _finish(args, result: dict[str, Any], code: int) -> int:
    if args.json:
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    else:
        print(f"status={result.get('status')} error={result.get('error', '')}")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
