"""Read-only preflight and post-deploy checks for the current mobile layout."""

from __future__ import annotations

import json
import os
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from . import ops_profile

PAID_GATES_CLOSED = (
    "MOBILE_ANALYSIS_ENABLED",
    "MOBILE_HIGHLIGHTS_ENABLED",
    "MOBILE_HIGHLIGHT_REANALYSIS_ENABLED",
)
PAID_GATES_EXPECTED_TRUE = (
    "MOBILE_UPLOAD_ONLY_ENABLED",
    "MOBILE_SINGLE_JOB_GATE_ENABLED",
)


def _bool_env(values: dict[str, str], key: str) -> bool | None:
    raw = values.get(key)
    if raw is None or raw == "":
        return None
    lowered = raw.strip().lower()
    if lowered in {"1", "true", "yes", "on"}:
        return True
    if lowered in {"0", "false", "no", "off"}:
        return False
    return None


def _cert_days_left(cert_path: str, now_ms: int) -> tuple[float | None, str]:
    if not cert_path:
        return None, "not_configured"
    try:
        from cryptography import x509

        raw = Path(cert_path).read_bytes()
        try:
            cert = x509.load_pem_x509_certificate(raw)
        except ValueError:
            cert = x509.load_der_x509_certificate(raw)
        not_after = cert.not_valid_after_utc.timestamp()
        return round((not_after * 1000 - now_ms) / 86_400_000, 1), "ok"
    except Exception:
        return None, "unreadable"


def _nginx_cert_path(conf_path: str) -> str:
    try:
        lines = Path(conf_path).read_text(encoding="utf-8").splitlines()
    except OSError:
        return ""
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        parts = stripped.split()
        if len(parts) >= 2 and parts[0] == "ssl_certificate":
            return parts[1].rstrip(";")
    return ""


def probe_health(
    url: str, timeout: float = 5.0, ca_file: str = ""
) -> dict[str, Any]:
    started = time.perf_counter()
    result: dict[str, Any] = {
        "url": url,
        "status_code": None,
        "error": None,
        "duration_ms": 0.0,
        "payload": {},
    }
    if not url:
        result["error"] = "not_configured"
        return result
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in {"https"} and not (
        parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "localhost", "::1"}
    ):
        result["error"] = "invalid_url"
        return result
    try:
        context = ssl.create_default_context(cafile=ca_file or None)
        if parsed.scheme == "https":
            opener = urllib.request.build_opener(
                urllib.request.HTTPSHandler(context=context)
            )
        else:
            opener = urllib.request.build_opener()
        request = urllib.request.Request(url, method="GET")
        with opener.open(request, timeout=timeout) as response:
            body = response.read(256 * 1024)
            result["status_code"] = int(response.status)
            try:
                payload = json.loads(body.decode("utf-8"))
                if isinstance(payload, dict):
                    result["payload"] = {
                        "status": payload.get("status"),
                        "release": payload.get("release"),
                        "worker_enabled": payload.get("worker_enabled"),
                        "missing_configuration": payload.get(
                            "missing_configuration"
                        ),
                    }
            except (UnicodeDecodeError, ValueError):
                result["error"] = "invalid_json"
    except urllib.error.HTTPError as exc:
        result["status_code"] = int(exc.code)
        result["error"] = f"http_error:{int(exc.code)}"
    except urllib.error.URLError as exc:
        reason = str(exc.reason).lower()
        if isinstance(exc.reason, ssl.SSLError) or "certificate" in reason:
            result["error"] = "tls_error"
        elif isinstance(exc.reason, TimeoutError) or "timed out" in reason:
            result["error"] = "timeout"
        else:
            result["error"] = "connection_error"
    except TimeoutError:
        result["error"] = "timeout"
    except OSError:
        result["error"] = "connection_error"
    result["duration_ms"] = round((time.perf_counter() - started) * 1000.0, 1)
    return result


def _heartbeat_status(
    runtime_dir: Path, now_ms: int, stale_seconds: int
) -> dict[str, Any]:
    candidates = [
        runtime_dir / "mobile-worker-heartbeat",
        runtime_dir / "worker-heartbeat",
    ]
    for path in candidates:
        if not path.exists():
            continue
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            updated = int(payload.get("updated_ms", 0))
        except (OSError, ValueError, TypeError):
            updated = 0
        if updated <= 0:
            return {"file": path.name, "status": "invalid", "age_seconds": None}
        age = max(0, (now_ms - updated) // 1000)
        return {
            "file": path.name,
            "status": "ok" if age <= stale_seconds else "stale",
            "age_seconds": age,
        }
    ready_candidates = [
        runtime_dir / "mobile-worker-ready",
        runtime_dir / "worker-ready",
    ]
    ready = next((path for path in ready_candidates if path.exists()), None)
    return {
        "file": ready.name if ready else None,
        "status": "missing",
        "age_seconds": None,
    }


def run_checks(
    *,
    mode: str = "preflight",
    profile_name: str = "mobile",
    app_env_file: str | None = None,
    health_url: str | None = None,
    expected_release: str = "",
    data_dir: str | None = None,
    database_path: str | None = None,
    runtime_dir: str | None = None,
    backup_dir: str | None = None,
    nginx_conf: str | None = None,
    systemctl_bin: str = "systemctl",
    proc_root: str = "/proc",
    health_timeout: float = 5.0,
    health_ca_file: str = "",
    domain: str = "api.snh48stats.top",
    migrations_dir: str | None = None,
    venv_dir: str | None = None,
    now_ms: int | None = None,
) -> dict[str, Any]:
    now = int(time.time_ns() // 1_000_000) if now_ms is None else now_ms
    profile = ops_profile.get_profile(profile_name)
    app_env_path = app_env_file or profile.app_env_file
    runtime = Path(runtime_dir or profile.default_runtime_dir)
    backups = Path(backup_dir or profile.default_backup_dir)
    health = health_url or "https://api.snh48stats.top/healthz"
    nginx_path = nginx_conf or (profile.nginx_conf or "")
    warnings: list[str] = []
    errors: list[str] = []
    result: dict[str, Any] = {
        "mode": mode,
        "profile": profile.name,
        "app_env_file": app_env_path,
        "warnings": warnings,
        "errors": errors,
    }
    app_env = ops_profile.read_env_file_if_present(app_env_path)
    result["app_env_present"] = bool(app_env)
    if not app_env:
        errors.append("app_env_missing_or_unreadable")
    db_path, db_source = ops_profile.resolve_database_path(
        profile,
        explicit=database_path or "",
        app_env_path=app_env_path,
    )
    if not db_path and data_dir:
        db_path = str(Path(data_dir) / (app_env.get("DATABASE_NAME") or ""))
    result["database"] = {
        "path": db_path,
        "source": db_source,
        "exists": bool(db_path) and Path(db_path).is_file(),
        "quick_check": "not_run",
        "migrations": None,
    }
    if not db_path:
        errors.append("database_path_unknown")
    elif not Path(db_path).is_file():
        errors.append("database_missing")
    else:
        try:
            import sqlite3

            connection = sqlite3.connect(
                Path(db_path).resolve().as_uri() + "?mode=ro",
                uri=True,
                timeout=3,
            )
            try:
                check = connection.execute("PRAGMA quick_check").fetchone()[0]
                result["database"]["quick_check"] = str(check)
                if check != "ok":
                    errors.append("database_quick_check_failed")
                if connection.execute(
                    "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='schema_migrations'"
                ).fetchone()[0]:
                    result["database"]["migrations"] = int(
                        connection.execute(
                            "SELECT COUNT(*) FROM schema_migrations"
                        ).fetchone()[0]
                    )
            finally:
                connection.close()
        except Exception:
            result["database"]["quick_check"] = "error"
            errors.append("database_unreadable")

    gates: dict[str, Any] = {"actual": {}, "status": "ok"}
    for name in PAID_GATES_CLOSED:
        value = _bool_env(app_env, name)
        gates["actual"][name] = value
        if value is True:
            errors.append(f"paid_gate_enabled:{name}")
            gates["status"] = "mismatch"
    for name in PAID_GATES_EXPECTED_TRUE:
        value = _bool_env(app_env, name)
        gates["actual"][name] = value
        if value is False:
            warnings.append(f"expected_gate_disabled:{name}")
            gates["status"] = "warning"
    result["paid_gates"] = gates

    api_unit = profile.api_units[0] if profile.api_units else ""
    worker_unit = profile.worker_units[0] if profile.worker_units else ""
    api_info = ops_profile.systemd_show(
        api_unit, systemctl_bin=systemctl_bin
    )
    worker_info = ops_profile.systemd_show(
        worker_unit, systemctl_bin=systemctl_bin
    )
    api_state = ops_profile.classify_unit(api_info)
    worker_state = ops_profile.classify_unit(worker_info)
    result["services"] = {
        "api": {"unit": api_unit, "state": api_state},
        "worker": {"unit": worker_unit, "state": worker_state},
    }
    if api_state != "active":
        errors.append(f"api_service_{api_state}")
    if worker_state != "active":
        errors.append(f"worker_service_{worker_state}")

    resolved = ops_profile.resolve_release(
        profile,
        explicit="",
        explicit_link="",
        app_env=app_env,
        systemd_info=api_info,
    )
    release_dir = Path(resolved["release_dir"]) if resolved["release_dir"] else None
    # The production virtualenv lives inside the release directory; only fall
    # back to the shared path when no release-scoped venv exists. An explicit
    # --venv-dir is always honoured verbatim (never silently replaced).
    venv_source = "explicit"
    if venv_dir:
        venv_path = Path(venv_dir)
    else:
        candidates: list[tuple[str, Path]] = []
        exec_path = str(api_info.get("exec_path") or "")
        if exec_path:
            exec_candidate = Path(exec_path)
            if exec_candidate.parent.name == "bin":
                candidates.append(("systemd", exec_candidate.parent.parent))
        if release_dir:
            candidates.append(("release", release_dir / ".venv"))
        candidates.append(("default", Path("/opt/pocket48-mobile/.venv")))
        resolved_candidates = [
            (source, path)
            for source, path in candidates
            if (path / "bin" / "pocket48-summarizer").exists()
        ]
        if resolved_candidates:
            venv_source, venv_path = resolved_candidates[0]
        else:
            existing = [
                (source, path) for source, path in candidates if path.is_dir()
            ]
            if existing:
                venv_source, venv_path = existing[0]
            else:
                venv_source, venv_path = candidates[-1]
    executable = venv_path / "bin" / "pocket48-summarizer"
    result["release"] = {
        "directory": str(release_dir) if release_dir else "",
        "version": resolved.get("version", ""),
        "source": resolved.get("source", "unknown"),
        "exists": bool(release_dir and release_dir.is_dir()),
        "venv_dir": str(venv_path),
        "venv_source": venv_source,
        "venv_present": venv_path.is_dir(),
        "executable_present": executable.exists(),
    }
    if not release_dir or not release_dir.is_dir():
        errors.append("release_directory_unknown")
    elif not venv_path.is_dir():
        errors.append("production_venv_missing")
    elif not executable.exists():
        errors.append("release_executable_missing")
    if expected_release and resolved.get("version") != expected_release:
        errors.append("release_version_mismatch")

    heartbeat = _heartbeat_status(runtime, now, 120)
    result["worker_heartbeat"] = heartbeat
    if heartbeat["status"] == "missing":
        (errors if mode == "post-deploy" else warnings).append(
            "worker_heartbeat_missing"
        )
    elif heartbeat["status"] != "ok":
        (errors if mode == "post-deploy" else warnings).append(
            f"worker_heartbeat_{heartbeat['status']}"
        )

    health_result = probe_health(health, health_timeout, health_ca_file)
    payload = health_result.get("payload") or {}
    missing = payload.get("missing_configuration")
    health_checks = {
        "status": health_result["status_code"] == 200
        and payload.get("status") == "ok"
        and health_result.get("error") is None,
        "missing_configuration_empty": isinstance(missing, list)
        and len(missing) == 0,
        "worker_enabled_false": payload.get("worker_enabled") is False,
        "release_matches": (
            True
            if not resolved.get("version") or not payload.get("release")
            else str(payload.get("release")) == str(resolved.get("version"))
        ),
    }
    result["health"] = {
        "url": health,
        "status_code": health_result["status_code"],
        "error": health_result["error"],
        "duration_ms": health_result["duration_ms"],
        "release": payload.get("release"),
        "worker_enabled": payload.get("worker_enabled"),
        "missing_configuration_count": len(missing)
        if isinstance(missing, list)
        else -1,
        "checks": health_checks,
    }
    if not health_checks["status"]:
        errors.append("health_probe_failed")
    if not health_checks["missing_configuration_empty"]:
        errors.append("health_missing_configuration")
    if not health_checks["worker_enabled_false"]:
        errors.append("api_worker_enabled_not_false")
    if not health_checks["release_matches"]:
        errors.append("health_release_mismatch")

    nginx_result: dict[str, Any] = {
        "conf": nginx_path,
        "present": bool(nginx_path) and Path(nginx_path).is_file(),
        "domain_configured": False,
        "cert_path": "",
        "cert_status": "not_configured",
        "cert_days_left": None,
    }
    if nginx_path and Path(nginx_path).is_file():
        try:
            conf_text = Path(nginx_path).read_text(encoding="utf-8")
            nginx_result["domain_configured"] = domain in conf_text
        except OSError:
            errors.append("nginx_conf_unreadable")
        if not nginx_result["domain_configured"]:
            warnings.append("nginx_domain_not_found")
        cert_path = _nginx_cert_path(nginx_path)
        nginx_result["cert_path"] = cert_path
        if cert_path:
            days, status = _cert_days_left(cert_path, now)
            nginx_result["cert_status"] = status
            nginx_result["cert_days_left"] = days
            if status != "ok":
                warnings.append("nginx_cert_unreadable")
            elif days is not None and days < 0:
                errors.append("nginx_cert_expired")
            elif days is not None and days <= 14:
                warnings.append("nginx_cert_expiring_soon")
    else:
        warnings.append("nginx_conf_missing")
    result["nginx"] = nginx_result

    backup_result: dict[str, Any] = {
        "directory": str(backups),
        "exists": backups.is_dir(),
        "marker_present": False,
        "age_hours": None,
        "hash_present": False,
    }
    marker = backups / "last-success.json"
    if marker.is_file():
        backup_result["marker_present"] = True
        try:
            metadata = json.loads(marker.read_text(encoding="utf-8"))
            finished = int(metadata.get("finished_ms", 0))
            backup_result["age_hours"] = round(
                max(0.0, (now - finished) / 3_600_000), 2
            )
            backup_result["hash_present"] = (
                isinstance(metadata.get("sha256"), str)
                and len(metadata["sha256"]) == 64
            )
            if not backup_result["hash_present"]:
                warnings.append("backup_marker_missing_hash")
            if backup_result["age_hours"] > 26:
                warnings.append("backup_stale")
        except (OSError, ValueError, TypeError):
            warnings.append("backup_marker_invalid")
    else:
        warnings.append("backup_marker_missing")
    result["backup"] = backup_result

    gate_path = Path(db_path).parent / "restore-safety-gate.json" if db_path else None
    result["restore_safety_gate"] = {
        "active": bool(gate_path and gate_path.exists())
    }
    if result["restore_safety_gate"]["active"]:
        warnings.append("restore_safety_gate_active")
    result["external_watchdog"] = (
        "configured_unverified"
        if os.environ.get("OPS_EXTERNAL_WATCHDOG_PING_URL")
        else "not_configured_pending_authorization"
    )

    if errors:
        result["status"] = "failed"
    elif warnings:
        result["status"] = "warnings"
    else:
        result["status"] = "ok"
    return result
