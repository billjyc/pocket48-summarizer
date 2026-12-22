#!/usr/bin/env python3
"""Idempotent incremental installer for current mobile-production ops assets.

Only writes pocket48-ops-*, pocket48-mobile-backup*, the backup script copy and
(if missing) /etc/pocket48-mobile/ops-monitor.env. Never touches Nginx or other
systemd units. Supports --dry-run, --rollback <backup_dir>, --uninstall.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import pwd
import grp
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

from pocket48_summarizer import ops_profile  # noqa: E402

ASSETS = ROOT / "deploy" / "production-mobile"
LOGICAL_UNITS = (
    "/etc/systemd/system/pocket48-ops-monitor-mobile.service",
    "/etc/systemd/system/pocket48-ops-monitor-mobile.timer",
    "/etc/systemd/system/pocket48-ops-deadman-mobile.service",
    "/etc/systemd/system/pocket48-ops-deadman-mobile.timer",
    "/etc/systemd/system/pocket48-mobile-backup.service",
    "/etc/systemd/system/pocket48-mobile-backup.timer",
    "/usr/local/lib/pocket48-mobile/backup-sqlite.sh",
    "/usr/local/lib/pocket48-mobile/backup_sqlite.py",
)
LOGICAL_ENV = "/etc/pocket48-mobile/ops-monitor.env"


def _mapped(root: str, logical: str) -> Path:
    if root:
        return Path(root) / logical.lstrip("/")
    return Path(logical)


def startswith_slash_but_not_root(path_value: str, root: str) -> bool:
    return bool(path_value) and path_value.startswith("/") and not path_value.startswith(root + "/")


def _atomic_write(path: Path, data: bytes, mode: int, owner: tuple[int, int] | None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temporary.write_bytes(data)
    os.chmod(temporary, mode)
    if owner is not None:
        os.chown(temporary, owner[0], owner[1])
    fd = os.open(temporary, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    temporary.replace(path)


def _read(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def _resolve_owner(root: str, real_owner: bool) -> tuple[int, int] | None:
    if not real_owner:
        return None
    return pwd.getpwnam("pocket48").pw_uid, grp.getgrnam("pocket48").gr_gid


def _rollback_manifest(manifest_path: Path, root: str) -> None:
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    for entry in reversed(manifest.get("entries", [])):
        target = _mapped(root, entry["logical"])
        if entry["action"] == "created":
            target.unlink(missing_ok=True)
        elif entry["action"] == "modified":
            backup = manifest_path.parent / entry["backup"]
            if backup.exists():
                target.parent.mkdir(parents=True, exist_ok=True)
                temporary = target.with_name(f".{target.name}.rollback.tmp")
                temporary.write_bytes(backup.read_bytes())
                if entry.get("mode"):
                    os.chmod(temporary, int(entry["mode"], 8))
                temporary.replace(target)


def _install(args) -> dict[str, Any]:
    root = args.root.rstrip("/") if args.root else ""
    real_owner = not root
    if real_owner and not args.dry_run and os.geteuid() != 0:
        raise RuntimeError("incremental install must run as root")
    app_env_path = _mapped(root, "/etc/pocket48-mobile/app.env")
    app_env = ops_profile.read_env_file_if_present(app_env_path)
    if not app_env:
        raise RuntimeError("missing or unreadable /etc/pocket48-mobile/app.env")
    api_info = ops_profile.systemd_show(
        "pocket48-mobile-api.service",
        systemctl_bin=args.systemctl_bin,
    )
    explicit = args.release_dir or ""
    if root and explicit and not explicit.startswith(root):
        explicit = str(_mapped(root, explicit))
    resolved = ops_profile.resolve_release(
        ops_profile.MOBILE_PROFILE,
        explicit=explicit,
        app_env=app_env,
        systemd_info=api_info,
    )
    release_dir = str(resolved.get("release_dir") or "")
    version = str(resolved.get("version") or "")
    if not release_dir or not Path(release_dir).is_dir():
        raise RuntimeError("cannot resolve an existing current release directory")
    release_path = Path(release_dir)
    venv_dir = args.venv_dir or "/opt/pocket48-mobile/.venv"
    if root and startswith_slash_but_not_root(venv_dir, root):
        venv_dir = str(_mapped(root, venv_dir))
    venv_path = Path(venv_dir)
    monitor_bin = venv_path / "bin" / "pocket48-ops-monitor"
    python_bin = venv_path / "bin" / "python"
    if not venv_path.is_dir():
        raise RuntimeError(
            f"production virtualenv does not exist: {venv_path} "
            "(expected /opt/pocket48-mobile/.venv; do not assume "
            "/opt/pocket48/source/.venv)"
        )
    if not monitor_bin.exists():
        raise RuntimeError(
            f"production virtualenv missing {monitor_bin}; "
            "deploy a release containing RELEASE-03 ops code first"
        )
    if not python_bin.exists():
        raise RuntimeError(f"production virtualenv missing {python_bin}")
    if not (release_path / "scripts" / "ops_deadman.py").is_file():
        raise RuntimeError("target release is missing scripts/ops_deadman.py")
    if args.expected_release and version != args.expected_release:
        raise RuntimeError(
            f"target release SHA mismatch: expected={args.expected_release} "
            f"actual={version}"
        )
    if not version:
        raise RuntimeError("target release SHA could not be determined")
    templates = {
        "/etc/systemd/system/pocket48-ops-monitor-mobile.service": (
            ASSETS / "systemd" / "pocket48-ops-monitor-mobile.service.template"
        ),
        "/etc/systemd/system/pocket48-ops-deadman-mobile.service": (
            ASSETS / "systemd" / "pocket48-ops-deadman-mobile.service.template"
        ),
        "/etc/systemd/system/pocket48-mobile-backup.service": (
            ASSETS / "systemd" / "pocket48-mobile-backup.service.template"
        ),
    }
    copies = {
        "/etc/systemd/system/pocket48-ops-monitor-mobile.timer": (
            ASSETS / "systemd" / "pocket48-ops-monitor-mobile.timer"
        ),
        "/etc/systemd/system/pocket48-ops-deadman-mobile.timer": (
            ASSETS / "systemd" / "pocket48-ops-deadman-mobile.timer"
        ),
        "/etc/systemd/system/pocket48-mobile-backup.timer": (
            ASSETS / "systemd" / "pocket48-mobile-backup.timer"
        ),
        "/usr/local/lib/pocket48-mobile/backup-sqlite.sh": (
            ROOT / "scripts" / "backup-sqlite.sh"
        ),
        "/usr/local/lib/pocket48-mobile/backup_sqlite.py": (
            ROOT / "scripts" / "backup_sqlite.py"
        ),
    }
    planned: dict[str, tuple[bytes, int]] = {}
    for logical, template in templates.items():
        if not template.is_file():
            raise RuntimeError(f"missing asset template: {template}")
        text = (
            template.read_text(encoding="utf-8")
            .replace("@RELEASE_DIR@", str(release_path))
            .replace("@VENV_DIR@", str(venv_path))
        )
        planned[logical] = (text.encode("utf-8"), 0o644)
    for logical, source in copies.items():
        if not source.is_file():
            raise RuntimeError(f"missing asset: {source}")
        mode = 0o755 if logical.endswith((".sh", ".py")) else 0o644
        planned[logical] = (source.read_bytes(), mode)
    env_target = _mapped(root, LOGICAL_ENV)
    summary: dict[str, Any] = {
        "status": "dry-run" if args.dry_run else "unchanged",
        "release_dir": str(release_path),
        "release_version": version,
        "venv_dir": str(venv_path),
        "actions": [],
        "backup_dir": None,
        "enabled": [],
    }
    if not env_target.exists():
        template = ASSETS / "ops-monitor-mobile.env.example"
        if not template.is_file():
            raise RuntimeError("missing ops-monitor-mobile.env.example")
        planned[LOGICAL_ENV] = (template.read_bytes(), 0o640)
    changes: list[tuple[str, bytes, int, str]] = []
    for logical, (data, mode) in planned.items():
        target = _mapped(root, logical)
        existing = _read(target)
        if existing == data:
            summary["actions"].append({"logical": logical, "action": "unchanged"})
        elif existing is None:
            changes.append((logical, data, mode, "created"))
        else:
            changes.append((logical, data, mode, "modified"))
    if args.dry_run:
        for logical, _data, _mode, action in changes:
            summary["actions"].append({"logical": logical, "action": action})
        return summary
    if not changes:
        return summary
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    backup_dir = _mapped(
        root,
        f"/var/backups/pocket48-mobile/ops-install-{stamp}-{uuid.uuid4().hex[:6]}",
    )
    backup_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(backup_dir, 0o700)
    manifest = {
        "version": 1,
        "created_ms": int(time.time() * 1000),
        "release_dir": str(release_path),
        "release_version": version,
        "entries": [],
    }
    owner = _resolve_owner(root, real_owner)
    try:
        for logical, data, mode, action in changes:
            target = _mapped(root, logical)
            entry: dict[str, Any] = {"logical": logical, "action": action}
            if action == "modified":
                relative = "files/" + logical.lstrip("/")
                backup_file = backup_dir / relative
                backup_file.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(target, backup_file)
                entry["backup"] = relative
                entry["mode"] = oct(target.stat().st_mode & 0o777)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
            manifest["entries"].append(entry)
            file_owner = owner
            if logical.startswith("/etc/pocket48-mobile/"):
                if owner is None and not root:
                    file_owner = None
                elif owner is not None:
                    os.chmod(target.parent if target.parent.exists() else target.parent, 0o750)
            _atomic_write(target, data, mode, file_owner)
            summary["actions"].append({"logical": logical, "action": action})
        manifest_path = backup_dir / "manifest.json"
        manifest_path.write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        os.chmod(manifest_path, 0o600)
        summary["status"] = "installed"
        summary["backup_dir"] = str(backup_dir)
    except Exception:
        manifest_path = backup_dir / "manifest.json"
        if not manifest_path.exists():
            manifest_path.write_text(
                json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        _rollback_manifest(manifest_path, root)
        raise
    if args.enable:
        if root:
            raise RuntimeError("--enable cannot be used with --root")
        for argument in (
            ["daemon-reload"],
            [
                "enable",
                "--now",
                "pocket48-ops-monitor-mobile.timer",
                "pocket48-ops-deadman-mobile.timer",
                "pocket48-mobile-backup.timer",
            ],
        ):
            result = subprocess.run(
                [args.systemctl_bin, *argument],
                capture_output=True,
                text=True,
                check=False,
            )
            if result.returncode != 0:
                _rollback_manifest(backup_dir / "manifest.json", root)
                raise RuntimeError(
                    f"systemctl {' '.join(argument)} failed; changes rolled back"
                )
        summary["enabled"] = [
            "pocket48-ops-monitor-mobile.timer",
            "pocket48-ops-deadman-mobile.timer",
            "pocket48-mobile-backup.timer",
        ]
    return summary


def _rollback(args) -> dict[str, Any]:
    root = args.root.rstrip("/") if args.root else ""
    backup_dir = Path(args.rollback)
    manifest_path = backup_dir / "manifest.json"
    if not manifest_path.is_file():
        raise RuntimeError("backup manifest not found")
    _rollback_manifest(manifest_path, root)
    return {"status": "rolled_back", "backup_dir": str(backup_dir)}


def _uninstall(args) -> dict[str, Any]:
    root = args.root.rstrip("/") if args.root else ""
    if not root and os.geteuid() != 0:
        raise RuntimeError("uninstall must run as root")
    removed = []
    for logical in LOGICAL_UNITS:
        target = _mapped(root, logical)
        if target.exists():
            target.unlink()
            removed.append(logical)
    return {"status": "uninstalled", "removed": removed}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", default="")
    parser.add_argument("--release-dir")
    parser.add_argument("--venv-dir", default="/opt/pocket48-mobile/.venv")
    parser.add_argument("--expected-release")
    parser.add_argument("--systemctl-bin", default=os.environ.get("POCKET48_SYSTEMCTL_BIN", "systemctl"))
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--enable", action="store_true")
    parser.add_argument("--rollback")
    parser.add_argument("--uninstall", action="store_true")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.rollback:
            result = _rollback(args)
        elif args.uninstall:
            result = _uninstall(args)
        else:
            result = _install(args)
    except Exception as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    else:
        print(f"status={result['status']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
