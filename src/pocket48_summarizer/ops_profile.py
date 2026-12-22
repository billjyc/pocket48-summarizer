"""Deployment profiles and read-only discovery for production operations.

Two profiles are intentionally distinct:

- ``mobile``: current Tencent Cloud lightweight server layout (Nginx TLS,
  ``pocket48-mobile-api.service``, ``pocket48-mobile-worker.service``,
  versioned release directories, ``/etc/pocket48-mobile/app.env``).
- ``legacy``: historical Caddy blue/green layout kept compatible for older
  deployments and tests.

Nothing here guesses a production database filename or release path when it
cannot be discovered from the deployment's own environment file or systemd
unit properties. Callers fail closed or report it as unknown instead.
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

SAFE_ENV_LINE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$")
RELEASE_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")
RELEASES_PATH_RE = re.compile(
    r"(/[^;\s\"']*?/releases/([^/\s;\"']+))(?=$|/|\s|;)"
)
EXEC_START_PATH_RE = re.compile(r"\bpath=([^ ;]+)")
QUERY_PROPERTIES = (
    "LoadState",
    "ActiveState",
    "SubState",
    "MainPID",
    "ExecStart",
    "WorkingDirectory",
    "DropInPaths",
)


@dataclass(frozen=True)
class DeploymentProfile:
    name: str
    app_env_file: str
    default_data_dir: str
    default_database_name: str | None
    default_backup_dir: str
    default_runtime_dir: str
    api_units: tuple[str, ...]
    worker_units: tuple[str, ...]
    backup_service: str
    backup_timer: str
    write_units: tuple[str, ...]
    nginx_conf: str | None
    tls_dir: str | None
    releases_dir: str
    deployment_env_file: str | None


MOBILE_PROFILE = DeploymentProfile(
    name="mobile",
    app_env_file="/etc/pocket48-mobile/app.env",
    default_data_dir="/var/lib/pocket48-mobile",
    # Actual filename must be discovered from app.env; never guessed here.
    default_database_name=None,
    default_backup_dir="/var/backups/pocket48-mobile",
    default_runtime_dir="/run/pocket48-mobile",
    api_units=("pocket48-mobile-api.service",),
    worker_units=("pocket48-mobile-worker.service",),
    backup_service="pocket48-mobile-backup.service",
    backup_timer="pocket48-mobile-backup.timer",
    write_units=(
        "pocket48-mobile-api.service",
        "pocket48-mobile-worker.service",
        "pocket48-mobile-backup.service",
        "pocket48-mobile-backup.timer",
    ),
    nginx_conf="/etc/nginx/conf.d/pocket48-api.conf",
    tls_dir="/etc/nginx/ssl/pocket48-api",
    releases_dir="/opt/pocket48-mobile/releases",
    deployment_env_file=None,
)

LEGACY_PROFILE = DeploymentProfile(
    name="legacy",
    app_env_file="/etc/pocket48-summarizer/app.env",
    default_data_dir="/var/lib/pocket48-summarizer",
    default_database_name="pocket48.sqlite3",
    default_backup_dir="/var/backups/pocket48-summarizer",
    default_runtime_dir="/run/pocket48-summarizer",
    api_units=(
        "pocket48-web@blue.service",
        "pocket48-web@green.service",
    ),
    worker_units=("pocket48-worker.service",),
    backup_service="pocket48-summarizer-backup.service",
    backup_timer="pocket48-summarizer-backup.timer",
    write_units=(
        "pocket48-web@blue.service",
        "pocket48-web@green.service",
        "pocket48-worker.service",
        "pocket48-voice-monitor.service",
        "pocket48-summarizer-backup.service",
        "pocket48-summarizer-backup.timer",
    ),
    nginx_conf=None,
    tls_dir=None,
    releases_dir="/opt/pocket48-summarizer-slots",
    deployment_env_file="/var/lib/pocket48-summarizer/deploy/active-slot",
)

PROFILES = {
    MOBILE_PROFILE.name: MOBILE_PROFILE,
    LEGACY_PROFILE.name: LEGACY_PROFILE,
}


def get_profile(name: str | None) -> DeploymentProfile:
    selected = (name or "mobile").strip().lower()
    if selected not in PROFILES:
        raise ValueError(
            "OPS_DEPLOY_PROFILE must be 'mobile' or 'legacy'"
        )
    return PROFILES[selected]


def parse_env_file(path: str | Path) -> dict[str, str]:
    """Read KEY=VALUE deployment env safely (no shell execution)."""
    target = Path(path)
    values: dict[str, str] = {}
    raw = target.read_text(encoding="utf-8", errors="replace")
    if len(raw.encode("utf-8")) > 2 * 1024 * 1024:
        raise ValueError("deployment env file is too large")
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        match = SAFE_ENV_LINE.match(stripped)
        if not match:
            continue
        key, value = match.groups()
        value = value.strip()
        if (
            len(value) >= 2
            and value[0] == value[-1]
            and value[0] in {"'", '"'}
        ):
            value = value[1:-1]
        values[key] = value
    return values


def read_env_file_if_present(path: str | Path | None) -> dict[str, str]:
    if not path:
        return {}
    try:
        return parse_env_file(path)
    except OSError:
        return {}


def resolve_database_path(
    profile: DeploymentProfile,
    *,
    explicit: str = "",
    app_env_path: str | Path | None = None,
    process_env: dict[str, str] | None = None,
) -> tuple[str, str]:
    """Return (database_path, source). Empty path means unknown."""
    env = dict(os.environ if process_env is None else process_env)
    if explicit:
        return explicit, "configured"
    if env.get("POCKET48_DATABASE"):
        return env["POCKET48_DATABASE"], "environment:POCKET48_DATABASE"
    app_values = read_env_file_if_present(
        app_env_path or profile.app_env_file
    )
    for source, values in (
        ("app_env", app_values),
        ("environment", env),
    ):
        data_dir = (values.get("DATA_DIR") or "").strip()
        database_name = (values.get("DATABASE_NAME") or "").strip()
        if data_dir and database_name:
            return str(Path(data_dir) / database_name), source
    if profile.default_database_name:
        data_dir = (
            app_values.get("DATA_DIR")
            or env.get("DATA_DIR")
            or profile.default_data_dir
        )
        return (
            str(Path(data_dir) / profile.default_database_name),
            "profile_default",
        )
    return "", "unknown"


def systemd_show(
    unit: str,
    *,
    systemctl_bin: str = "systemctl",
    timeout: float = 4.0,
) -> dict[str, Any]:
    resolved = (
        systemctl_bin
        if os.path.sep in systemctl_bin
        else shutil.which(systemctl_bin)
    )
    if not resolved or not Path(resolved).exists():
        return {
            "unit": unit,
            "available": False,
            "error": "systemd_unavailable",
        }
    command = [resolved, "show"]
    for prop in QUERY_PROPERTIES:
        command.extend(["-p", prop])
    command.append(unit)
    try:
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return {"unit": unit, "available": False, "error": "timeout"}
    except PermissionError:
        return {
            "unit": unit,
            "available": False,
            "error": "permission_denied",
        }
    except OSError:
        return {
            "unit": unit,
            "available": False,
            "error": "systemd_unavailable",
        }
    if result.returncode != 0:
        stderr = (result.stderr or "").lower()
        if "not been booted" in stderr or "failed to connect to bus" in stderr:
            return {
                "unit": unit,
                "available": False,
                "error": "systemd_unavailable",
            }
        if "permission" in stderr or "access denied" in stderr:
            return {
                "unit": unit,
                "available": False,
                "error": "permission_denied",
            }
        return {
            "unit": unit,
            "available": False,
            "error": "query_failed",
        }
    properties: dict[str, str] = {}
    for line in result.stdout.splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            properties[key.strip()] = value.strip()
    if not properties:
        # Test/drill fake systemctl scripts may print only the ActiveState.
        token = result.stdout.strip().splitlines()
        if token:
            properties["ActiveState"] = token[0].strip()
    main_pid = 0
    with_raw = properties.get("MainPID", "0").strip()
    if with_raw.isdigit():
        main_pid = int(with_raw)
    exec_start = properties.get("ExecStart", "")
    exec_path = ""
    match = EXEC_START_PATH_RE.search(exec_start)
    if match:
        exec_path = match.group(1)
    elif exec_start and os.path.sep in exec_start:
        exec_path = exec_start.split()[0]
    exec_argv: list[str] = []
    argv_match = re.search(r"argv\[\]=([^;]+)", exec_start)
    if argv_match:
        try:
            exec_argv = shlex.split(argv_match.group(1).strip())
        except ValueError:
            exec_argv = argv_match.group(1).split()
    elif exec_path:
        exec_argv = [exec_path]
    info = {
        "unit": unit,
        "available": True,
        "error": None,
        "load_state": properties.get("LoadState", "").lower(),
        "active_state": properties.get("ActiveState", "").lower(),
        "sub_state": properties.get("SubState", "").lower(),
        "main_pid": main_pid,
        "exec_start": exec_start,
        "exec_path": exec_path,
        "exec_argv": exec_argv,
        "working_directory": properties.get("WorkingDirectory", ""),
        "drop_in_paths": properties.get("DropInPaths", ""),
    }
    if not info["load_state"] and info["active_state"]:
        info["load_state"] = "unknown"
    if not info["sub_state"] and info["active_state"] == "active":
        info["sub_state"] = "running"
    return info


def classify_unit(info: dict[str, Any]) -> str:
    if not info.get("available"):
        return str(info.get("error") or "unavailable")
    load_state = info.get("load_state") or ""
    if load_state == "not-found":
        return "not_found"
    active = info.get("active_state") or ""
    if active == "active":
        return "active"
    if active == "activating":
        return "activating"
    if active == "deactivating":
        return "deactivating"
    if active == "reloading":
        return "reloading"
    if active == "failed":
        return "failed"
    if active == "inactive":
        return "inactive"
    return "unknown"


def is_confirmed_stopped(info: dict[str, Any]) -> bool:
    """Only an explicitly loaded, inactive/dead unit with no PID is safe."""
    if not info.get("available") or info.get("error"):
        return False
    return (
        info.get("load_state") == "loaded"
        and info.get("active_state") == "inactive"
        and info.get("sub_state") == "dead"
        and int(info.get("main_pid") or 0) == 0
    )


def resolve_release(
    profile: DeploymentProfile,
    *,
    explicit: str = "",
    explicit_link: str = "",
    app_env: dict[str, str] | None = None,
    systemd_info: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Resolve the running release directory/version from deployment facts."""
    values = app_env or {}
    if explicit:
        path = Path(explicit)
        return {
            "release_dir": str(path),
            "version": (
                path.name
                if RELEASE_SHA_RE.fullmatch(path.name)
                else values.get("APP_RELEASE", "")
            ),
            "source": "explicit",
        }
    if explicit_link:
        link = Path(explicit_link)
        if link.exists():
            resolved = link.resolve()
            return {
                "release_dir": str(resolved),
                "version": (
                    resolved.name
                    if RELEASE_SHA_RE.fullmatch(resolved.name)
                    else values.get("APP_RELEASE", "")
                ),
                "source": "link",
            }
    info = systemd_info or {}
    for candidate in (
        info.get("working_directory"),
        info.get("exec_path"),
        info.get("exec_start"),
    ):
        if not candidate:
            continue
        match = RELEASES_PATH_RE.search(str(candidate))
        if match:
            release_path = match.group(1)
            version = match.group(2)
            return {
                "release_dir": release_path,
                "version": (
                    version
                    if RELEASE_SHA_RE.fullmatch(version)
                    else values.get("APP_RELEASE", version)
                ),
                "source": "systemd",
            }
        path = Path(str(candidate))
        if path.name and RELEASE_SHA_RE.fullmatch(path.name):
            return {
                "release_dir": str(path),
                "version": path.name,
                "source": "systemd",
            }
    app_release = (values.get("APP_RELEASE") or "").strip()
    return {
        "release_dir": "",
        "version": app_release,
        "source": "unknown",
    }
