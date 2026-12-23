#!/usr/bin/env python3
"""Idempotent, transactional installer for current mobile-production ops assets.

Only writes pocket48-ops-*, pocket48-mobile-backup*, the trusted backup script
copy and (if missing) /etc/pocket48-mobile/ops-monitor.env. Never touches Nginx
or the API/Worker units.

Security model (FIX-01):

- systemd service/timer units and trusted ops scripts are ``root:root``
  (0644/0755); the service account must not be able to modify them or their
  parent directories.
- ``/etc/pocket48-mobile/ops-monitor.env`` is ``root:pocket48`` 0640 so the
  service account can read it but not rewrite alert/metrics configuration.
- ``/var/lib/pocket48-mobile/ops-monitor`` is ``pocket48:pocket48`` 0750.
- Targets and every parent component are rejected when they are symbolic
  links, contain ``..`` components, or fall outside the whitelisted paths.

Installation is transactional (FIX-02): pre-existing file content, UID/GID and
mode, directory existence/mode and timer enabled/active state are recorded
first, and any failure restores all of them. Existing files with unsafe
ownership/mode are repaired (or the install refuses with an explicit message).
``--enable`` is evaluated against the real timer state even when no file
changed (FIX-03). ``--dry-run`` performs no writes, chmod/chown, daemon-reload
or timer changes and prints the full plan.
"""

from __future__ import annotations

import argparse
import grp
import json
import os
import pwd
import shutil
import stat as stat_module
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from pocket48_summarizer import ops_profile

ASSETS = ROOT / "deploy" / "production-mobile"

SYSTEMD_DIR = "/etc/systemd/system"
LIB_DIR = "/usr/local/lib/pocket48-mobile"
ENV_DIR = "/etc/pocket48-mobile"
DATA_DIR = "/var/lib/pocket48-mobile"
STATE_DIR = DATA_DIR + "/ops-monitor"
BACKUP_ROOT = "/var/backups/pocket48-ops-installer"
SQLITE_BACKUP_DIR = "/var/backups/pocket48-mobile"
LOGICAL_ENV = ENV_DIR + "/ops-monitor.env"

LOGICAL_UNITS = (
    SYSTEMD_DIR + "/pocket48-ops-monitor-mobile.service",
    SYSTEMD_DIR + "/pocket48-ops-monitor-mobile.timer",
    SYSTEMD_DIR + "/pocket48-ops-deadman-mobile.service",
    SYSTEMD_DIR + "/pocket48-ops-deadman-mobile.timer",
    SYSTEMD_DIR + "/pocket48-mobile-backup.service",
    SYSTEMD_DIR + "/pocket48-mobile-backup.timer",
    LIB_DIR + "/backup-sqlite.sh",
    LIB_DIR + "/backup_sqlite.py",
)
TIMERS = (
    "pocket48-ops-monitor-mobile.timer",
    "pocket48-ops-deadman-mobile.timer",
    "pocket48-mobile-backup.timer",
)
ALLOWED_LOGICAL = frozenset(LOGICAL_UNITS) | {LOGICAL_ENV}
ALLOWED_DIRS = frozenset(
    {SYSTEMD_DIR, LIB_DIR, ENV_DIR, STATE_DIR, SQLITE_BACKUP_DIR, BACKUP_ROOT}
)

ROLE_ROOT_ROOT = "root:root"
ROLE_ROOT_SERVICE = "root:service"
ROLE_SERVICE_SERVICE = "service:service"

# (logical, mode, owner role, service_writable, ancestors allowed to be
# service-owned). Only the profile data directory above the ops state
# directory may be writable by the service account.
MANAGED_DIRECTORIES = (
    (ENV_DIR, 0o750, ROLE_ROOT_SERVICE, False, frozenset()),
    (SYSTEMD_DIR, 0o755, ROLE_ROOT_ROOT, False, frozenset()),
    (LIB_DIR, 0o755, ROLE_ROOT_ROOT, False, frozenset()),
    (STATE_DIR, 0o750, ROLE_SERVICE_SERVICE, True, frozenset({DATA_DIR})),
    # Daily SQLite backups are written by the backup service: the directory
    # must stay service-owned and writable, never root-only.
    (SQLITE_BACKUP_DIR, 0o750, ROLE_SERVICE_SERVICE, True, frozenset()),
)

# Installer transaction backups are written by root and must not be replaceable
# by the service account; /var, /var/backups and the transaction root are all
# checked, and the path is independent from the daily SQLite backup directory.
TRANSACTION_DIRECTORY = (BACKUP_ROOT, 0o700, ROLE_ROOT_ROOT, False, frozenset())
ALL_MANAGED_DIRECTORIES = MANAGED_DIRECTORIES + (TRANSACTION_DIRECTORY,)

# Every component of a managed path has its own explicit policy. Ancestors are
# never created with the leaf's owner/mode: /var/backups must stay 0755 so the
# service account can traverse it while remaining unable to write there.
ANCESTOR_DIRECTORY_POLICIES: dict[str, tuple[int, str]] = {
    "/etc": (0o755, ROLE_ROOT_ROOT),
    "/etc/systemd": (0o755, ROLE_ROOT_ROOT),
    "/usr": (0o755, ROLE_ROOT_ROOT),
    "/usr/local": (0o755, ROLE_ROOT_ROOT),
    "/usr/local/lib": (0o755, ROLE_ROOT_ROOT),
    "/var": (0o755, ROLE_ROOT_ROOT),
    "/var/lib": (0o755, ROLE_ROOT_ROOT),
    DATA_DIR: (0o750, ROLE_SERVICE_SERVICE),
    "/var/backups": (0o755, ROLE_ROOT_ROOT),
}
COMPONENT_POLICIES: dict[str, tuple[int, str]] = {
    **ANCESTOR_DIRECTORY_POLICIES,
    **{
        logical: (mode, role)
        for logical, mode, role, _service_writable, _trusted in ALL_MANAGED_DIRECTORIES
    },
}

MANIFEST_VERSION = 2


class InstallError(RuntimeError):
    """Installer failure carrying an optional machine-readable payload."""

    def __init__(self, message: str, *, payload: dict[str, Any] | None = None):
        super().__init__(message)
        self.payload = payload or {}


@dataclass(frozen=True)
class Identities:
    enforced: bool
    service_uid: int | None
    service_gid: int | None
    service_user: str
    service_group: str
    service_groups: tuple[int, ...] = ()

    def owner_for(self, role: str) -> tuple[int, int] | None:
        if not self.enforced:
            return None
        if role == ROLE_ROOT_ROOT:
            return (0, 0)
        if role == ROLE_ROOT_SERVICE:
            return (0, self.service_gid)  # type: ignore[return-value]
        return (self.service_uid, self.service_gid)  # type: ignore[return-value]

    def label(self, role: str) -> str:
        if role == ROLE_ROOT_ROOT:
            return "root:root"
        if role == ROLE_ROOT_SERVICE:
            return f"root:{self.service_group}"
        return f"{self.service_user}:{self.service_group}"


@dataclass(frozen=True)
class FileAsset:
    logical: str
    kind: str
    data: bytes
    mode: int
    role: str


def _mapped(root: str, logical: str) -> Path:
    if root:
        return Path(root) / logical.lstrip("/")
    return Path(logical)


def _map_abs(root: str, value: str) -> Path:
    if root and value.startswith("/") and not value.startswith(root.rstrip("/") + "/"):
        return _mapped(root, value)
    return Path(value)


def _parse_logical(logical: str) -> PurePosixPath:
    pure = PurePosixPath(logical)
    if not pure.is_absolute():
        raise InstallError(f"install target must be absolute: {logical}")
    if ".." in pure.parts or "." in pure.parts:
        raise InstallError(f"install target contains unsafe path components: {logical}")
    return pure


def _target(root: str, logical: str) -> Path:
    """Resolve a logical path and reject symlinked components."""
    pure = _parse_logical(logical)
    base = Path(root) if root else Path("/")
    current = base
    for part in pure.parts[1:]:
        current = current / part
        if current.is_symlink():
            raise InstallError(f"refusing to write through symbolic link: {current}")
    return current


def _ensure_allowed_file(logical: str) -> str:
    if logical not in ALLOWED_LOGICAL:
        raise InstallError(f"refusing to manage unexpected path: {logical}")
    return logical


def _ensure_allowed_dir(logical: str) -> str:
    if logical in ALLOWED_DIRS:
        return logical
    # Parents of a managed directory (e.g. /usr/local/lib) are only ever
    # removed when empty during rollback.
    for allowed in ALLOWED_DIRS:
        if allowed.startswith(logical.rstrip("/") + "/"):
            return logical
    raise InstallError(f"refusing to manage unexpected directory: {logical}")


def _read(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def _mode_str(mode: int) -> str:
    return format(mode & 0o777, "04o")


def _atomic_write(
    path: Path,
    data: bytes,
    mode: int,
    owner: tuple[int, int] | None,
) -> None:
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


def _resolve_identities(args, *, strict: bool) -> Identities:
    service_uid: int | None = None
    service_gid: int | None = None
    try:
        service_uid = pwd.getpwnam(args.service_user).pw_uid
        service_gid = grp.getgrnam(args.service_group).gr_gid
    except KeyError:
        service_uid = None
        service_gid = None
    resolved = service_uid is not None and service_gid is not None
    enforced = os.geteuid() == 0 and resolved
    if strict and os.geteuid() == 0 and not resolved:
        raise InstallError(
            f"cannot resolve service account {args.service_user}:{args.service_group} "
            "while running as root; create it or pass --service-user/--service-group"
        )
    return Identities(
        enforced=enforced,
        service_uid=service_uid,
        service_gid=service_gid,
        service_user=args.service_user,
        service_group=args.service_group,
        service_groups=_service_group_ids(args.service_user, service_uid, service_gid),
    )


def _service_group_ids(user: str, uid: int | None, gid: int | None) -> tuple[int, ...]:
    """All groups the service account belongs to (primary plus supplementary)."""
    if uid is None or gid is None:
        return ()
    try:
        groups = os.getgrouplist(user, gid)
    except OSError:
        return (gid,)
    return tuple(dict.fromkeys(groups))


SERVICE_WRITABLE_DIRS = frozenset({DATA_DIR, STATE_DIR, SQLITE_BACKUP_DIR})
SERVICE_TRAVERSE_DIRS = frozenset(
    {
        ENV_DIR,
        "/var",
        "/var/lib",
        "/var/backups",
        "/usr",
        "/usr/local",
        "/usr/local/lib",
        LIB_DIR,
        DATA_DIR,
        STATE_DIR,
        SQLITE_BACKUP_DIR,
    }
)


def _service_can_write(st: os.stat_result, identities: Identities) -> bool:
    if st.st_mode & 0o002:
        return True
    if (
        identities.service_uid is not None
        and st.st_uid == identities.service_uid
        and st.st_mode & 0o200
    ):
        return True
    return bool(st.st_mode & 0o020) and st.st_gid in identities.service_groups


def _service_can_traverse(st: os.stat_result, identities: Identities) -> bool:
    if identities.service_uid is None:
        return True
    if st.st_uid == identities.service_uid and st.st_mode & 0o100:
        return True
    if st.st_gid in identities.service_groups and st.st_mode & 0o010:
        return True
    return bool(st.st_mode & 0o001)


def _service_write_reason(st: os.stat_result, identities: Identities) -> str | None:
    if st.st_mode & 0o002:
        return "world-writable directory"
    if (
        identities.service_uid is not None
        and st.st_uid == identities.service_uid
        and st.st_mode & 0o200
    ):
        return "directory owned and writable by the service account"
    if st.st_gid in identities.service_groups and st.st_mode & 0o020:
        return "group-writable for the service group"
    return None


def _component_logical(current: Path, base: Path, root: str) -> str:
    if root:
        return "/" + str(current.relative_to(base))
    return str(current)


def _component_unsafe(
    st: os.stat_result,
    identities: Identities,
    *,
    logical: str,
) -> str | None:
    """Return why an existing directory component violates its policy.

    The policy for every component is explicit (owner role and mode). The
    service account must never gain write access on root-managed paths, and it
    must be able to traverse every path its services depend on.
    """
    expected_mode, role = COMPONENT_POLICIES[logical]
    service_write_required = logical in SERVICE_WRITABLE_DIRS
    if st.st_mode & 0o002:
        return "world-writable directory"
    if identities.service_uid is None:
        # Service identity unresolved: service access cannot be evaluated.
        return None
    write_reason = _service_write_reason(st, identities)
    if write_reason and not service_write_required:
        return write_reason
    if service_write_required and not _service_can_write(st, identities):
        return "directory is not writable by the service account"
    if identities.enforced:
        expected_owner = identities.owner_for(role)
        assert expected_owner is not None  # enforced implies resolvable identities
        expected_uid, expected_gid = expected_owner
        if st.st_uid != expected_uid:
            return f"owned by uid {st.st_uid}, policy requires uid {expected_uid}"
        if expected_gid is not None and st.st_gid != expected_gid:
            return f"owned by gid {st.st_gid}, policy requires gid {expected_gid}"
        service_bits = 0
        if st.st_uid == identities.service_uid:
            service_bits |= 0o700
        if st.st_gid in identities.service_groups:
            service_bits |= 0o070
        extra = st.st_mode & ~expected_mode & ~service_bits & 0o777
        if extra:
            return (
                f"mode {_mode_str(st.st_mode)} is more permissive than policy "
                f"{_mode_str(expected_mode)}"
            )
    if logical in SERVICE_TRAVERSE_DIRS and not _service_can_traverse(st, identities):
        return "service account cannot traverse this directory"
    return None


def _unsafe_directory_error(
    path: Path, reason: str, st: os.stat_result, logical: str, identities: Identities
) -> InstallError:
    expected_mode, role = COMPONENT_POLICIES[logical]
    return InstallError(
        f"unsafe directory {path}: {reason}; "
        f"actual {st.st_uid}:{st.st_gid} mode {_mode_str(st.st_mode)}; "
        f"expected {identities.label(role)} mode {_mode_str(expected_mode)}; "
        "fix ownership/mode manually (the installer never recurses into "
        "/etc, /opt or /var/lib permissions)"
    )


def _verify_directory_chain(
    root: str,
    logical: str,
    identities: Identities,
) -> None:
    """Read-only check of every existing component from root down to the leaf."""
    pure = _parse_logical(logical)
    base = Path(root) if root else Path("/")
    current = base
    parts = list(pure.parts[1:])
    for part in parts:
        current = current / part
        if current.is_symlink():
            raise InstallError(f"refusing to use symbolic link directory: {current}")
        if not current.exists():
            continue
        if not current.is_dir():
            raise InstallError(f"install target is not a directory: {current}")
        component = _component_logical(current, base, root)
        st = current.stat()
        reason = _component_unsafe(st, identities, logical=component)
        if reason:
            raise _unsafe_directory_error(current, reason, st, component, identities)


def _ensure_directory(
    root: str,
    logical: str,
    *,
    identities: Identities,
    created: list[dict[str, Any]],
    existing: list[dict[str, Any]],
) -> Path:
    """Create a directory (recording every created ancestor) or verify it."""
    pure = _parse_logical(logical)
    base = Path(root) if root else Path("/")
    current = base
    parts = list(pure.parts[1:])
    for index, part in enumerate(parts):
        current = current / part
        if current.is_symlink():
            raise InstallError(f"refusing to use symbolic link directory: {current}")
        component = _component_logical(current, base, root)
        if current.exists():
            if not current.is_dir():
                raise InstallError(f"install target is not a directory: {current}")
            st = current.stat()
            reason = _component_unsafe(st, identities, logical=component)
            if reason:
                raise _unsafe_directory_error(
                    current, reason, st, component, identities
                )
            existing.append(
                {
                    "logical": component,
                    "kind": "directory",
                    "action": "exists",
                    "mode": _mode_str(st.st_mode),
                    "uid": st.st_uid,
                    "gid": st.st_gid,
                }
            )
            continue
        policy = COMPONENT_POLICIES.get(component)
        if policy is None:
            raise InstallError(
                f"refusing to create {current}: no explicit directory policy "
                "for this path component"
            )
        mode, role = policy
        current.mkdir(mode=mode)
        os.chmod(current, mode)
        owner = identities.owner_for(role)
        if owner is not None:
            os.chown(current, owner[0], owner[1])
        stat_result = current.stat()
        created.append(
            {
                "logical": component,
                "kind": "directory",
                "action": "created",
                "mode": _mode_str(mode),
                "uid": stat_result.st_uid,
                "gid": stat_result.st_gid,
            }
        )
    return current


def _build_assets(
    root: str, release_path: Path, venv_path: Path
) -> dict[str, FileAsset]:
    templates = {
        SYSTEMD_DIR + "/pocket48-ops-monitor-mobile.service": (
            ASSETS / "systemd" / "pocket48-ops-monitor-mobile.service.template"
        ),
        SYSTEMD_DIR + "/pocket48-ops-deadman-mobile.service": (
            ASSETS / "systemd" / "pocket48-ops-deadman-mobile.service.template"
        ),
        SYSTEMD_DIR + "/pocket48-mobile-backup.service": (
            ASSETS / "systemd" / "pocket48-mobile-backup.service.template"
        ),
    }
    copies = {
        SYSTEMD_DIR + "/pocket48-ops-monitor-mobile.timer": (
            ASSETS / "systemd" / "pocket48-ops-monitor-mobile.timer"
        ),
        SYSTEMD_DIR + "/pocket48-ops-deadman-mobile.timer": (
            ASSETS / "systemd" / "pocket48-ops-deadman-mobile.timer"
        ),
        SYSTEMD_DIR + "/pocket48-mobile-backup.timer": (
            ASSETS / "systemd" / "pocket48-mobile-backup.timer"
        ),
        LIB_DIR + "/backup-sqlite.sh": ROOT / "scripts" / "backup-sqlite.sh",
        LIB_DIR + "/backup_sqlite.py": ROOT / "scripts" / "backup_sqlite.py",
    }
    assets: dict[str, FileAsset] = {}
    for logical, template in templates.items():
        if not template.is_file():
            raise InstallError(f"missing asset template: {template}")
        text = (
            template.read_text(encoding="utf-8")
            .replace("@RELEASE_DIR@", str(release_path))
            .replace("@VENV_DIR@", str(venv_path))
        )
        assets[logical] = FileAsset(
            logical, "systemd_service", text.encode("utf-8"), 0o644, ROLE_ROOT_ROOT
        )
    for logical, source in copies.items():
        if not source.is_file():
            raise InstallError(f"missing asset: {source}")
        kind = "systemd_timer" if logical.endswith(".timer") else "trusted_script"
        mode = 0o755 if kind == "trusted_script" else 0o644
        assets[logical] = FileAsset(
            logical, kind, source.read_bytes(), mode, ROLE_ROOT_ROOT
        )
    env_target = _target(root, LOGICAL_ENV)
    existing_env = _read(env_target)
    if existing_env is None:
        template = ASSETS / "ops-monitor-mobile.env.example"
        if not template.is_file():
            raise InstallError("missing ops-monitor-mobile.env.example")
        existing_env = template.read_bytes()
    # Existing operator configuration is preserved byte-for-byte; only its
    # ownership/mode are normalised to root:pocket48 0640 (never overwritten).
    assets[LOGICAL_ENV] = FileAsset(
        LOGICAL_ENV, "ops_env", existing_env, 0o640, ROLE_ROOT_SERVICE
    )
    return assets


def _resolve_venv(
    root: str, args, api_info: dict[str, Any], release_path: Path
) -> Path:
    candidates: list[Path] = []
    if args.venv_dir:
        candidates.append(_map_abs(root, args.venv_dir))
    exec_path = str(api_info.get("exec_path") or "")
    if exec_path:
        mapped = _map_abs(root, exec_path)
        if mapped.parent.name == "bin":
            candidates.append(mapped.parent.parent)
    candidates.append(release_path / ".venv")
    candidates.append(_map_abs(root, "/opt/pocket48-mobile/.venv"))
    seen: list[Path] = []
    for candidate in candidates:
        if candidate in seen:
            continue
        seen.append(candidate)
        if (candidate / "bin" / "pocket48-ops-monitor").exists() and (
            candidate / "bin" / "python"
        ).exists():
            return candidate
    detail = ", ".join(str(item) for item in seen)
    if args.venv_dir:
        raise InstallError(
            f"explicit --venv-dir {args.venv_dir} is not a usable virtualenv "
            "(needs bin/pocket48-ops-monitor and bin/python)"
        )
    raise InstallError(
        "no usable production virtualenv found; checked: "
        f"{detail}. Deploy a release containing RELEASE-03 ops code first."
    )


def _systemctl(systemctl_bin: str, *arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [systemctl_bin, *arguments], capture_output=True, text=True, check=False
    )


def _timer_state(systemctl_bin: str, unit: str) -> dict[str, Any]:
    enabled = _systemctl(systemctl_bin, "is-enabled", unit)
    active = _systemctl(systemctl_bin, "is-active", unit)
    return {
        "unit": unit,
        "enabled": enabled.returncode == 0,
        "active": active.returncode == 0,
    }


def _units_loaded(systemctl_bin: str, units: tuple[str, ...]) -> bool:
    for unit in units:
        result = _systemctl(systemctl_bin, "show", "-p", "LoadState", unit)
        if result.returncode != 0:
            return False
        value = ""
        for line in result.stdout.splitlines():
            if line.startswith("LoadState="):
                value = line.split("=", 1)[1].strip()
        if value != "loaded":
            return False
    return True


def _plan_timers(systemctl_bin: str) -> list[dict[str, Any]]:
    plan: list[dict[str, Any]] = []
    for unit in TIMERS:
        state = _timer_state(systemctl_bin, unit)
        if state["enabled"] and state["active"]:
            action = "already_enabled"
        elif state["enabled"]:
            action = "start"
        else:
            action = "enable"
        plan.append({**state, "action": action})
    return plan


def _restore_timers(systemctl_bin: str, timers: list[dict[str, Any]]) -> list[str]:
    """Restore the recorded enabled *and* active state of each timer.

    ``enabled`` and ``active`` are independent systemd dimensions, so all four
    combinations must be reproduced rather than assumed consistent.
    """
    errors: list[str] = []
    for item in timers:
        before = item.get("before") or {}
        if not item.get("changed"):
            continue
        unit = str(item["unit"])
        want_enabled = bool(before.get("enabled"))
        want_active = bool(before.get("active"))
        try:
            current_enabled = (
                _systemctl(systemctl_bin, "is-enabled", unit).returncode == 0
            )
            current_active = (
                _systemctl(systemctl_bin, "is-active", unit).returncode == 0
            )
        except OSError as exc:
            errors.append(f"systemctl unavailable while restoring {unit}: {exc}")
            continue
        if current_active and not want_active:
            result = _systemctl(systemctl_bin, "stop", unit)
            if result.returncode != 0:
                errors.append(f"systemctl stop {unit} failed")
                continue
            current_active = False
        if want_enabled and not current_enabled:
            result = _systemctl(systemctl_bin, "enable", unit)
            if result.returncode != 0:
                errors.append(f"systemctl enable {unit} failed")
                continue
            current_enabled = True
        elif current_enabled and not want_enabled:
            result = _systemctl(systemctl_bin, "disable", unit)
            if result.returncode != 0:
                errors.append(f"systemctl disable {unit} failed")
                continue
            current_enabled = False
        if want_active and not current_active:
            result = _systemctl(systemctl_bin, "start", unit)
            if result.returncode != 0:
                errors.append(f"systemctl start {unit} failed")
    return errors


def _restore_manifest(
    manifest: dict[str, Any],
    backup_dir: Path,
    root: str,
    identities: Identities,
    systemctl_bin: str,
) -> dict[str, Any]:
    """Restore files/directories/timers recorded in ``manifest``."""
    restored: list[str] = []
    errors: list[str] = []
    manual: list[str] = []
    unit_touched = False
    pending_removals: list[tuple[str, Path]] = []
    for entry in reversed(manifest.get("entries", [])):
        logical = str(entry.get("logical") or "")
        try:
            _ensure_allowed_file(logical)
            target = _target(root, logical)
        except InstallError as exc:
            errors.append(str(exc))
            manual.append(f"manual restore required for {logical}: {exc}")
            continue
        action = entry.get("action")
        if action == "created":
            # Timer state is restored before unit files disappear so that
            # systemd can still stop/disable a unit created by this run.
            pending_removals.append((logical, target))
            if logical.startswith(SYSTEMD_DIR + "/"):
                unit_touched = True
            continue
        owner = None
        if identities.enforced and entry.get("uid") is not None:
            owner = (int(entry["uid"]), int(entry["gid"]))
        if action == "repaired":
            # Content was untouched: only ownership/mode need restoring.
            try:
                os.chmod(target, int(str(entry.get("mode") or "0o644"), 8))
                if owner is not None:
                    os.chown(target, owner[0], owner[1])
                restored.append(logical)
                if logical.startswith(SYSTEMD_DIR + "/"):
                    unit_touched = True
            except OSError as exc:
                errors.append(f"cannot restore metadata for {logical}: {exc}")
                manual.append(
                    f"restore owner/mode of {target} manually to "
                    f"{entry.get('uid')}:{entry.get('gid')} {entry.get('mode')}: {exc}"
                )
            continue
        backup_name = entry.get("backup")
        if not backup_name:
            errors.append(f"missing backup reference for {logical}")
            manual.append(f"restore {target} from an external copy")
            continue
        backup = backup_dir / str(backup_name)
        if not backup.exists():
            errors.append(f"missing backup file for {logical}: {backup}")
            manual.append(f"restore {target} from an external copy")
            continue
        try:
            data = backup.read_bytes()
            mode = int(str(entry.get("mode") or "0o644"), 8)
            _atomic_write(target, data, mode, owner)
            restored.append(logical)
            if logical.startswith(SYSTEMD_DIR + "/"):
                unit_touched = True
        except OSError as exc:
            errors.append(f"cannot restore {logical}: {exc}")
            manual.append(f"restore {target} from {backup}: {exc}")
    timers = manifest.get("timers") or []
    if timers:
        errors.extend(_restore_timers(systemctl_bin, timers))
    for logical, target in pending_removals:
        try:
            target.unlink(missing_ok=True)
            restored.append(logical)
        except OSError as exc:
            errors.append(f"cannot remove {logical}: {exc}")
            manual.append(f"remove {target} manually: {exc}")
    for entry in reversed(manifest.get("directories", [])):
        if entry.get("action") != "created":
            continue
        logical = str(entry.get("logical") or "")
        try:
            _ensure_allowed_dir(logical)
            target = _target(root, logical)
        except InstallError as exc:
            errors.append(str(exc))
            continue
        if not target.exists():
            continue
        if not target.is_dir():
            errors.append(f"created path is no longer a directory: {logical}")
            continue
        try:
            target.rmdir()
            restored.append(logical)
        except OSError as exc:
            # Non-empty directories may hold operator data: never delete them.
            manual.append(f"directory {logical} kept (not empty or busy): {exc}")
    if unit_touched:
        result = _systemctl(systemctl_bin, "daemon-reload")
        if result.returncode != 0:
            errors.append("systemctl daemon-reload failed during rollback")
    return {
        "restored": restored,
        "errors": errors,
        "manual_recovery": manual,
        "status": "rolled_back" if not errors else "rollback_failed",
    }


def _verify_file(path: Path, asset: FileAsset, identities: Identities) -> list[str]:
    problems: list[str] = []
    st = path.lstat()
    if stat_module.S_ISLNK(st.st_mode):
        return [f"{asset.logical} is a symbolic link after install"]
    if (st.st_mode & 0o777) != asset.mode:
        problems.append(
            f"{asset.logical} mode {_mode_str(st.st_mode)} != {_mode_str(asset.mode)}"
        )
    owner = identities.owner_for(asset.role)
    if owner is not None and (st.st_uid, st.st_gid) != owner:
        problems.append(
            f"{asset.logical} owner {st.st_uid}:{st.st_gid} != {owner[0]}:{owner[1]}"
        )
    return problems


def _verify_state_dir(root: str, identities: Identities) -> list[str]:
    path = _target(root, STATE_DIR)
    if not path.is_dir():
        return [f"state directory missing after install: {STATE_DIR}"]
    reason = _component_unsafe(path.stat(), identities, logical=STATE_DIR)
    return [f"{STATE_DIR}: {reason}"] if reason else []


def _write_manifest(backup_dir: Path, manifest: dict[str, Any]) -> Path:
    manifest_path = backup_dir / "manifest.json"
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    os.chmod(manifest_path, 0o600)
    return manifest_path


def _apply_changes(
    root: str,
    assets: dict[str, FileAsset],
    changes: list[str],
    manifest: dict[str, Any],
    identities: Identities,
) -> None:
    actions = {
        str(entry.get("logical")): str(entry.get("action"))
        for entry in manifest.get("entries", [])
    }
    for logical in changes:
        asset = assets[logical]
        target = _target(root, logical)
        owner = identities.owner_for(asset.role)
        if actions.get(logical) == "repaired":
            os.chmod(target, asset.mode)
            if owner is not None:
                os.chown(target, owner[0], owner[1])
            continue
        _atomic_write(target, asset.data, asset.mode, owner)


def _install(args) -> dict[str, Any]:
    root = args.root.rstrip("/") if args.root else ""
    if not root and not args.dry_run and os.geteuid() != 0:
        raise InstallError("incremental install must run as root")
    if args.enable and root and os.path.sep not in args.systemctl_bin:
        raise InstallError(
            "--enable with --root requires an explicit --systemctl-bin path "
            "(refusing to touch the host systemd instance)"
        )
    identities = _resolve_identities(args, strict=not args.dry_run)
    # Fail closed on an unsafe ancestor chain before any systemd query or
    # filesystem write, so a writable parent can never be "repaired" by us.
    for (
        logical,
        _mode,
        _role,
        service_writable,
        trusted_ancestors,
    ) in ALL_MANAGED_DIRECTORIES:
        _verify_directory_chain(root, logical, identities)
    app_env_path = _mapped(root, ENV_DIR + "/app.env")
    app_env = ops_profile.read_env_file_if_present(app_env_path)
    if not app_env:
        raise InstallError("missing or unreadable /etc/pocket48-mobile/app.env")
    api_info = ops_profile.systemd_show(
        "pocket48-mobile-api.service",
        systemctl_bin=args.systemctl_bin,
    )
    explicit = args.release_dir or ""
    if root and explicit and not explicit.startswith(root):
        explicit = str(_map_abs(root, explicit))
    resolved = ops_profile.resolve_release(
        ops_profile.MOBILE_PROFILE,
        explicit=explicit,
        app_env=app_env,
        systemd_info=api_info,
    )
    release_dir = str(resolved.get("release_dir") or "")
    version = str(resolved.get("version") or "")
    if not release_dir or not Path(release_dir).is_dir():
        raise InstallError("cannot resolve an existing current release directory")
    release_path = Path(release_dir)
    if not (release_path / "scripts" / "ops_deadman.py").is_file():
        raise InstallError("target release is missing scripts/ops_deadman.py")
    if args.expected_release and version != args.expected_release:
        raise InstallError(
            f"target release SHA mismatch: expected={args.expected_release} "
            f"actual={version}"
        )
    if not version:
        raise InstallError("target release SHA could not be determined")
    venv_path = _resolve_venv(root, args, api_info, release_path)
    assets = _build_assets(root, release_path, venv_path)

    summary: dict[str, Any] = {
        "status": "dry-run" if args.dry_run else "unchanged",
        "root": root or "/",
        "release_dir": str(release_path),
        "release_version": version,
        "venv_dir": str(venv_path),
        "ownership_enforced": identities.enforced,
        "actions": [],
        "backup_dir": None,
        "enabled": [],
        "verified": None,
    }

    file_plan: list[dict[str, Any]] = []
    changes: list[str] = []
    for logical, asset in assets.items():
        target = _target(root, logical)
        existing = _read(target)
        owner = identities.owner_for(asset.role)
        if existing == asset.data:
            action = "unchanged"
            needed = False
            if target.exists():
                st = target.stat()
                if (st.st_mode & 0o777) != asset.mode:
                    needed = True
                if owner is not None and (st.st_uid, st.st_gid) != owner:
                    needed = True
            if needed:
                action = "repaired"
                changes.append(logical)
        elif existing is None:
            action = "created"
            changes.append(logical)
        else:
            action = "modified"
            changes.append(logical)
        file_plan.append(
            {
                "logical": logical,
                "kind": asset.kind,
                "action": action,
                "owner": identities.label(asset.role),
                "uid": (owner or (None, None))[0],
                "gid": (owner or (None, None))[1],
                "mode": _mode_str(asset.mode),
            }
        )
        summary["actions"].append({"logical": logical, "action": action})

    directory_plan: list[dict[str, Any]] = []
    timer_plan = _plan_timers(args.systemctl_bin) if args.enable else []
    timer_changes = [item for item in timer_plan if item["action"] != "already_enabled"]
    unit_changed = any(
        entry["kind"] in {"systemd_service", "systemd_timer"}
        and entry["action"] in {"created", "modified"}
        for entry in file_plan
    )
    daemon_reload = bool(args.enable) and (
        unit_changed or not _units_loaded(args.systemctl_bin, TIMERS)
    )
    if args.dry_run:
        # Read-only directory inspection: report create/verify without writing.
        for (
            logical,
            mode,
            role,
            service_writable,
            _trusted_ancestors,
        ) in ALL_MANAGED_DIRECTORIES:
            target = _target(root, logical)
            directory_plan.append(
                {
                    "logical": logical,
                    "action": "exists" if target.is_dir() else "create",
                    "owner": identities.label(role),
                    "uid": (identities.owner_for(role) or (None, None))[0],
                    "gid": (identities.owner_for(role) or (None, None))[1],
                    "current_mode": _mode_str(target.stat().st_mode)
                    if target.is_dir()
                    else None,
                    "planned_mode": _mode_str(mode),
                    "writable_by_service": service_writable,
                }
            )
        summary["plan"] = {
            "files": file_plan,
            "directories": directory_plan,
            "timers": timer_plan,
            "daemon_reload": daemon_reload,
            "backup_dir": None,
        }
        return summary

    # --- transaction: record prior state before mutating anything -----------
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    backup_dir = _mapped(
        root, f"{BACKUP_ROOT}/ops-install-{stamp}-{uuid.uuid4().hex[:6]}"
    )
    state_dir_missing = not _target(root, STATE_DIR).exists()
    needs_backup = bool(changes) or bool(timer_changes) or state_dir_missing
    manifest: dict[str, Any] = {
        "version": MANIFEST_VERSION,
        "created_ms": int(time.time() * 1000),
        "root": root or "/",
        "release_dir": str(release_path),
        "release_version": version,
        "venv_dir": str(venv_path),
        "enable_requested": bool(args.enable),
        "identities": {
            "enforced": identities.enforced,
            "service_uid": identities.service_uid,
            "service_gid": identities.service_gid,
        },
        "entries": [],
        "directories": [],
        "timers": [
            {
                "unit": item["unit"],
                "before": {"enabled": item["enabled"], "active": item["active"]},
                "changed": item["action"] != "already_enabled",
            }
            for item in timer_plan
        ],
    }
    directory_changes: list[dict[str, Any]] = []
    directory_existing: list[dict[str, Any]] = []

    def _abort(exc: Exception) -> None:
        manifest["directories"] = directory_changes + directory_existing
        if backup_dir.exists() and manifest.get("entries"):
            _write_manifest(backup_dir, manifest)
        report = _restore_manifest(
            manifest, backup_dir, root, identities, args.systemctl_bin
        )
        if report["status"] != "rolled_back":
            raise InstallError(
                f"{exc}; automatic rollback incomplete: " + "; ".join(report["errors"]),
                payload={
                    "status": "rollback_failed",
                    "error": str(exc),
                    "backup_dir": str(backup_dir) if backup_dir.exists() else None,
                    **report,
                },
            ) from exc
        raise InstallError(
            f"{exc}; changes rolled back from "
            f"{backup_dir if backup_dir.exists() else 'in-memory transaction'}",
            payload={
                "status": "failed_rolled_back",
                "error": str(exc),
                "backup_dir": str(backup_dir) if backup_dir.exists() else None,
            },
        ) from exc

    try:
        if needs_backup:
            # Root-managed backup root: /var, /var/backups and the backup root
            # were already verified read-only before any systemd interaction.
            _ensure_directory(
                root,
                TRANSACTION_DIRECTORY[0],
                identities=identities,
                created=directory_changes,
                existing=directory_existing,
            )
            backup_dir.mkdir(parents=True, exist_ok=False)
            os.chmod(backup_dir, 0o700)
            owner = identities.owner_for(ROLE_ROOT_ROOT)
            if owner is not None:
                os.chown(backup_dir, owner[0], owner[1])
            for logical in changes:
                target = _target(root, logical)
                st = target.stat() if target.exists() else None
                action = "created" if st is None else "modified"
                if st is not None and _read(target) == assets[logical].data:
                    action = "repaired"
                entry: dict[str, Any] = {"logical": logical, "action": action}
                if st is not None:
                    entry["mode"] = _mode_str(st.st_mode)
                    entry["uid"] = st.st_uid
                    entry["gid"] = st.st_gid
                if action == "modified":
                    relative = "files/" + logical.lstrip("/")
                    backup_file = backup_dir / relative
                    backup_file.parent.mkdir(parents=True, exist_ok=True)
                    os.chmod(backup_file.parent, 0o700)
                    shutil.copy2(target, backup_file)
                    os.chmod(backup_file, 0o600)
                    entry["backup"] = relative
                manifest["entries"].append(entry)
        for (
            logical,
            _mode,
            _role,
            service_writable,
            trusted_ancestors,
        ) in MANAGED_DIRECTORIES:
            _ensure_directory(
                root,
                logical,
                identities=identities,
                created=directory_changes,
                existing=directory_existing,
            )
        manifest["directories"] = directory_changes + directory_existing
        if backup_dir.exists():
            _write_manifest(backup_dir, manifest)
        _apply_changes(root, assets, changes, manifest, identities)
        if daemon_reload:
            result = _systemctl(args.systemctl_bin, "daemon-reload")
            if result.returncode != 0:
                raise InstallError(
                    "systemctl daemon-reload failed: "
                    f"{(result.stderr or result.stdout).strip()}"
                )
        if args.enable:
            for item in timer_plan:
                unit = item["unit"]
                if item["action"] == "already_enabled":
                    continue
                if item["action"] == "enable":
                    result = _systemctl(args.systemctl_bin, "enable", unit)
                    if result.returncode != 0:
                        raise InstallError(
                            f"systemctl enable {unit} failed: "
                            f"{(result.stderr or result.stdout).strip()}"
                        )
                result = _systemctl(args.systemctl_bin, "start", unit)
                if result.returncode != 0:
                    raise InstallError(
                        f"systemctl start {unit} failed: "
                        f"{(result.stderr or result.stdout).strip()}"
                    )
                summary["enabled"].append(unit)
        problems: list[str] = []
        for logical, asset in assets.items():
            problems.extend(_verify_file(_target(root, logical), asset, identities))
        problems.extend(_verify_state_dir(root, identities))
        if problems:
            raise InstallError(
                "post-install verification failed: " + "; ".join(problems)
            )
        if backup_dir.exists():
            _write_manifest(backup_dir, manifest)
        summary["status"] = "installed" if changes else "unchanged"
        summary["backup_dir"] = str(backup_dir) if backup_dir.exists() else None
        summary["verified"] = {
            "files": len(assets),
            "ownership_enforced": identities.enforced,
            "problems": [],
        }
        summary["plan"] = {
            "files": file_plan,
            "directories": directory_changes + directory_existing,
            "timers": timer_plan,
            "daemon_reload": daemon_reload,
            "backup_dir": summary["backup_dir"],
        }
        return summary
    except Exception as exc:
        if (
            isinstance(exc, InstallError)
            and exc.payload.get("status") == "rollback_failed"
        ):
            raise
        _abort(exc)


def _rollback(args) -> dict[str, Any]:
    root = args.root.rstrip("/") if args.root else ""
    if not root and os.geteuid() != 0:
        raise InstallError("rollback must run as root")
    identities = _resolve_identities(args, strict=not args.dry_run)
    backup_dir = Path(args.rollback)
    manifest_path = backup_dir / "manifest.json"
    if not manifest_path.is_file():
        raise InstallError("backup manifest not found")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if int(manifest.get("version") or 0) != MANIFEST_VERSION:
        raise InstallError(
            "unsupported manifest version; restore the older installer to roll "
            "back this transaction"
        )
    report = _restore_manifest(
        manifest, backup_dir, root, identities, args.systemctl_bin
    )
    if report["status"] != "rolled_back":
        raise InstallError(
            "rollback incomplete: " + "; ".join(report["errors"]),
            payload={"backup_dir": str(backup_dir), **report},
        )
    return {
        "status": "rolled_back",
        "backup_dir": str(backup_dir),
        "restored": report["restored"],
        "manual_recovery": report["manual_recovery"],
    }


def _uninstall(args) -> dict[str, Any]:
    root = args.root.rstrip("/") if args.root else ""
    if not root and os.geteuid() != 0:
        raise InstallError("uninstall must run as root")
    removed = []
    for logical in LOGICAL_UNITS:
        _ensure_allowed_file(logical)
        target = _target(root, logical)
        if target.exists():
            target.unlink()
            removed.append(logical)
    return {"status": "uninstalled", "removed": removed}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", default="")
    parser.add_argument("--release-dir")
    parser.add_argument(
        "--venv-dir",
        default=None,
        help=(
            "production virtualenv; default resolves from the API unit ExecStart, "
            "then <release>/.venv, then /opt/pocket48-mobile/.venv"
        ),
    )
    parser.add_argument("--expected-release")
    parser.add_argument(
        "--service-user",
        default=os.environ.get("POCKET48_SERVICE_USER", "pocket48"),
    )
    parser.add_argument(
        "--service-group",
        default=os.environ.get("POCKET48_SERVICE_GROUP", "pocket48"),
    )
    parser.add_argument(
        "--systemctl-bin",
        default=os.environ.get("POCKET48_SYSTEMCTL_BIN", "systemctl"),
    )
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
    except InstallError as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        if args.json and exc.payload:
            print(json.dumps(exc.payload, ensure_ascii=False, sort_keys=True))
        return 1
    except Exception as exc:  # noqa: BLE001 - reported, never swallowed
        print(f"FAIL: {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    else:
        print(f"status={result['status']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
