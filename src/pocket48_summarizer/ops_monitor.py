"""Read-only production ops monitor and alert dispatcher.

Runs from a systemd timer (or interactively for isolated drills), reads only
local health endpoints, systemd state, readiness/heartbeat files, the SQLite
database in read-only mode, disk usage and backup metadata, then delivers
deduplicated firing/recovery alerts to a webhook configured through
environment variables. No user content, transcripts, audio, signed URLs,
tokens or credentials are included in alert payloads or logs.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import logging
import math
import os
import shutil
import sqlite3
import ssl
import statistics
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from . import alert_notify, alert_outbox, logsafe, ops_profile
from .mobile.safety_gate import GATE_FILENAME

log = logging.getLogger("pocket48_summarizer.ops_monitor")

DEFAULT_OWNER = "unassigned (待所有者确认)"
LATENCY_BUCKETS_MS = (50, 100, 250, 500, 1000, 2000, 5000)
MAX_RESPONSE_BYTES = 256 * 1024
STATE_VERSION = 1
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}

RUNBOOK = {
    "api_unavailable": "deploy/OPERATIONS-RUNBOOK.md#api-unavailable",
    "api_version_mismatch": "deploy/OPERATIONS-RUNBOOK.md#api-version-mismatch",
    "api_latency_high": "deploy/OPERATIONS-RUNBOOK.md#api-latency",
    "api_p95_latency_high": "deploy/OPERATIONS-RUNBOOK.md#api-latency",
    "api_5xx_rate_high": "deploy/OPERATIONS-RUNBOOK.md#api-error-rate",
    "api_4xx_rate_high": "deploy/OPERATIONS-RUNBOOK.md#api-error-rate",
    "api_metrics_unavailable": "deploy/OPERATIONS-RUNBOOK.md#api-metrics",
    "worker_unhealthy": "deploy/OPERATIONS-RUNBOOK.md#worker",
    "worker_heartbeat_stale": "deploy/OPERATIONS-RUNBOOK.md#worker",
    "queue_backlog": "deploy/OPERATIONS-RUNBOOK.md#queue",
    "database_unhealthy": "deploy/OPERATIONS-RUNBOOK.md#database",
    "database_wal_large": "deploy/OPERATIONS-RUNBOOK.md#database",
    "disk_space_low": "deploy/OPERATIONS-RUNBOOK.md#disk",
    "backup_stale": "deploy/OPERATIONS-RUNBOOK.md#backup",
    "backup_invalid": "deploy/OPERATIONS-RUNBOOK.md#backup",
    "budget_guard": "deploy/OPERATIONS-RUNBOOK.md#budget",
    "budget_unknown_calls": "deploy/OPERATIONS-RUNBOOK.md#budget",
    "budget_usage_high": "deploy/OPERATIONS-RUNBOOK.md#budget",
    "budget_spend_anomaly": "deploy/OPERATIONS-RUNBOOK.md#budget",
    "monitor_interrupted": "deploy/OPERATIONS-RUNBOOK.md#monitoring",
    "monitor_state_corrupt": "deploy/OPERATIONS-RUNBOOK.md#monitoring",
    "api_service_unhealthy": "deploy/OPERATIONS-RUNBOOK.md#api-service",
    "api_worker_role_mismatch": "deploy/OPERATIONS-RUNBOOK.md#api-service",
    "tls_cert_invalid": "deploy/OPERATIONS-RUNBOOK.md#tls-certificate",
    "tls_cert_expiry_30": "deploy/OPERATIONS-RUNBOOK.md#tls-certificate",
    "tls_cert_expiry_14": "deploy/OPERATIONS-RUNBOOK.md#tls-certificate",
    "tls_cert_expiry_7": "deploy/OPERATIONS-RUNBOOK.md#tls-certificate",
    "memory_pressure_low": "deploy/OPERATIONS-RUNBOOK.md#memory",
    "oom_kill_detected": "deploy/OPERATIONS-RUNBOOK.md#memory",
    "api_memory_high": "deploy/OPERATIONS-RUNBOOK.md#memory",
    "worker_memory_high": "deploy/OPERATIONS-RUNBOOK.md#memory",
    "restore_safety_gate_active": "deploy/OPERATIONS-RUNBOOK.md#restore-gate",
    "monitor_stopped": "deploy/OPERATIONS-RUNBOOK.md#monitoring",
}


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class Alert:
    key: str
    severity: str
    title: str
    message: str
    value: Any = None
    threshold: Any = None

    @property
    def runbook(self) -> str:
        return RUNBOOK.get(self.key, "deploy/OPERATIONS-RUNBOOK.md")


@dataclass(frozen=True)
class ProbeResult:
    ok: bool
    status_code: int | None
    error: str | None
    body: bytes
    duration_ms: float


@dataclass
class OpsConfig:
    health_url: str = "https://api.snh48stats.top/healthz"
    metrics_url: str = "https://api.snh48stats.top/metrics"
    metrics_token: str = ""
    expected_release: str = ""
    deploy_profile: str = "mobile"
    app_env_file: str = "/etc/pocket48-mobile/app.env"
    api_unit: str = "pocket48-mobile-api.service"
    api_release_link: str = ""
    api_release_dir: str = ""
    api_worker_enabled_expected: bool | None = False
    active_slot_file: str = "/var/lib/pocket48-summarizer/deploy/active-slot"
    slots_dir: str = "/opt/pocket48-summarizer-slots"
    http_timeout_seconds: float = 5.0
    connect_check_timeout_seconds: float = 4.0
    api_latency_threshold_ms: float = 2000.0
    api_5xx_threshold_ratio: float = 0.05
    api_4xx_threshold_ratio: float = 0.25
    api_window_seconds: int = 300
    api_min_requests: int = 20
    worker_unit: str = "pocket48-mobile-worker.service"
    worker_expected: bool = True
    maintenance_dir: str = "/run/pocket48-mobile"
    maintenance_file: str = "/run/pocket48-mobile/ops-maintenance"
    worker_ready_file: str = "/run/pocket48-mobile/worker-ready"
    worker_heartbeat_file: str = "/run/pocket48-mobile/worker-heartbeat"
    mobile_worker_ready_file: str = (
        "/run/pocket48-mobile/mobile-worker-ready"
    )
    mobile_worker_heartbeat_file: str = (
        "/run/pocket48-mobile/mobile-worker-heartbeat"
    )
    worker_heartbeat_stale_seconds: int = 120
    systemctl_bin: str = "systemctl"
    database_path: str = ""
    database_source: str = "unknown"
    backup_dir: str = "/var/backups/pocket48-mobile"
    backup_max_age_hours: float = 26.0
    backup_hash_verify_interval_seconds: int = 86400
    queue_backlog_threshold: int = 20
    queue_max_wait_seconds: int = 900
    db_wal_max_bytes: int = 256 * 1024 * 1024
    disk_usage_threshold_percent: float = 85.0
    disk_min_free_bytes: int = 5 * 1024 * 1024 * 1024
    budget_usage_threshold_ratio: float = 0.80
    budget_unknown_threshold: int = 1
    budget_daily_spike_multiplier: float = 3.0
    budget_daily_spike_floor_micros: int = 500_000
    monitor_max_gap_seconds: int = 180
    state_dir: str = "/var/lib/pocket48-mobile/ops-monitor"
    webhook_url: str = ""
    webhook_header: str = "Authorization"
    webhook_token: str = ""
    alert_owner: str = DEFAULT_OWNER
    alert_timeout_seconds: float = 5.0
    renotify_p0_minutes: int = 15
    renotify_p1_minutes: int = 60
    renotify_p2_minutes: int = 240
    alert_max_attempts: int = 5
    alert_retry_base_seconds: int = 60
    alert_retry_max_seconds: int = 900
    alert_dead_letter_retry_seconds: int = 3600
    maintenance_suppress_keys: tuple[str, ...] = (
        "worker_unhealthy",
        "worker_heartbeat_stale",
        "queue_backlog",
    )
    tls_cert_path: str = ""
    tls_hostname: str = ""
    tls_ca_file: str = ""
    tls_cert_notice_days: int = 30
    tls_cert_warn_days: int = 14
    tls_cert_critical_days: int = 7
    cert_check_timeout_seconds: float = 4.0
    meminfo_path: str = "/proc/meminfo"
    vmstat_path: str = "/proc/vmstat"
    proc_root: str = "/proc"
    memory_min_available_bytes: int = 300 * 1024 * 1024
    memory_low_consecutive: int = 3
    api_memory_max_bytes: int = 512 * 1024 * 1024
    worker_memory_max_bytes: int = 1024 * 1024 * 1024
    restore_gate_file: str = ""
    dry_run: bool = False


def _env_bool(env: dict[str, str], key: str, default: bool) -> bool:
    raw = env.get(key)
    if raw is None or raw == "":
        return default
    value = raw.strip().lower()
    if value in {"1", "true", "yes", "on"}:
        return True
    if value in {"0", "false", "no", "off"}:
        return False
    raise ConfigError(f"{key} must be a boolean")


def _env_int(env: dict[str, str], key: str, default: int) -> int:
    raw = env.get(key)
    if raw is None or raw == "":
        return default
    try:
        return int(raw.strip())
    except ValueError as exc:
        raise ConfigError(f"{key} must be an integer") from exc


def _env_float(env: dict[str, str], key: str, default: float) -> float:
    raw = env.get(key)
    if raw is None or raw == "":
        return default
    try:
        return float(raw.strip())
    except ValueError as exc:
        raise ConfigError(f"{key} must be a number") from exc


def _validate_probe_url(key: str, url: str) -> None:
    if not url:
        return
    parsed = urllib.parse.urlsplit(url)
    if parsed.username or parsed.password:
        raise ConfigError(f"{key} must not contain credentials")
    if parsed.scheme == "https" and parsed.hostname:
        return
    if parsed.scheme == "http" and parsed.hostname in LOOPBACK_HOSTS:
        return
    raise ConfigError(
        f"{key} must use https (http is allowed only for loopback drills)"
    )


def _env_optional_bool(env: dict[str, str], key: str, default: bool | None) -> bool | None:
    if env.get(key) in (None, ""):
        return default
    return _env_bool(env, key, bool(default))


def load_config(env: dict[str, str] | None = None) -> OpsConfig:
    env = dict(os.environ if env is None else env)
    profile_name = env.get("OPS_DEPLOY_PROFILE", "mobile")
    try:
        profile = ops_profile.get_profile(profile_name)
    except ValueError as exc:
        raise ConfigError(str(exc)) from exc
    app_env_file = env.get("OPS_APP_ENV_FILE", profile.app_env_file)
    app_env = ops_profile.read_env_file_if_present(app_env_file)
    database_path, database_source = ops_profile.resolve_database_path(
        profile,
        explicit=env.get("OPS_DATABASE_PATH", ""),
        app_env_path=app_env_file,
        process_env=env,
    )
    if not database_path:
        raise ConfigError(
            "database path unknown: set OPS_DATABASE_PATH or provide "
            f"DATA_DIR and DATABASE_NAME in {app_env_file}"
        )
    runtime_dir = env.get("OPS_RUNTIME_DIR", profile.default_runtime_dir)
    health_url = env.get(
        "OPS_HEALTH_URL", "https://api.snh48stats.top/healthz"
    )
    health_host = urllib.parse.urlsplit(health_url).hostname or ""
    tls_hostname = env.get("OPS_TLS_HOSTNAME", "")
    if not tls_hostname and health_host not in LOOPBACK_HOSTS:
        tls_hostname = health_host
    state_dir = env.get(
        "OPS_STATE_DIR", str(Path(profile.default_data_dir) / "ops-monitor")
    )
    config = OpsConfig(
        health_url=health_url,
        metrics_url=env.get(
            "OPS_METRICS_URL", "https://api.snh48stats.top/metrics"
        ),
        metrics_token=env.get("OPS_METRICS_TOKEN", ""),
        expected_release=env.get("OPS_EXPECTED_RELEASE", ""),
        deploy_profile=profile.name,
        app_env_file=app_env_file,
        api_unit=env.get(
            "OPS_API_UNIT",
            profile.api_units[0] if profile.api_units else "",
        ),
        api_release_link=env.get("OPS_API_RELEASE_LINK", ""),
        api_release_dir=env.get("OPS_API_RELEASE_DIR", ""),
        api_worker_enabled_expected=_env_optional_bool(
            env, "OPS_EXPECT_API_WORKER_ENABLED", False
        ),
        active_slot_file=env.get(
            "OPS_ACTIVE_SLOT_FILE",
            "/var/lib/pocket48-summarizer/deploy/active-slot",
        ),
        slots_dir=env.get(
            "OPS_SLOTS_DIR", "/opt/pocket48-summarizer-slots"
        ),
        http_timeout_seconds=_env_float(
            env, "OPS_HTTP_TIMEOUT_SECONDS", 5.0
        ),
        api_latency_threshold_ms=_env_float(
            env, "OPS_API_LATENCY_THRESHOLD_MS", 2000.0
        ),
        api_5xx_threshold_ratio=_env_float(
            env, "OPS_API_5XX_THRESHOLD_RATIO", 0.05
        ),
        api_4xx_threshold_ratio=_env_float(
            env, "OPS_API_4XX_THRESHOLD_RATIO", 0.25
        ),
        api_window_seconds=_env_int(env, "OPS_API_WINDOW_SECONDS", 300),
        api_min_requests=_env_int(env, "OPS_API_MIN_REQUESTS", 20),
        worker_unit=env.get(
            "OPS_WORKER_UNIT",
            profile.worker_units[0] if profile.worker_units else "",
        ),
        worker_expected=_env_bool(env, "OPS_WORKER_EXPECTED", True),
        maintenance_dir=env.get("OPS_MAINTENANCE_DIR", runtime_dir),
        maintenance_file=env.get(
            "OPS_MAINTENANCE_FILE",
            str(Path(runtime_dir) / "ops-maintenance"),
        ),
        worker_ready_file=env.get(
            "OPS_WORKER_READY_FILE",
            str(Path(runtime_dir) / "worker-ready"),
        ),
        worker_heartbeat_file=env.get(
            "OPS_WORKER_HEARTBEAT_FILE",
            str(Path(runtime_dir) / "worker-heartbeat"),
        ),
        mobile_worker_ready_file=env.get(
            "OPS_MOBILE_WORKER_READY_FILE",
            str(Path(runtime_dir) / "mobile-worker-ready"),
        ),
        mobile_worker_heartbeat_file=env.get(
            "OPS_MOBILE_WORKER_HEARTBEAT_FILE",
            str(Path(runtime_dir) / "mobile-worker-heartbeat"),
        ),
        worker_heartbeat_stale_seconds=_env_int(
            env, "OPS_WORKER_HEARTBEAT_STALE_SECONDS", 120
        ),
        systemctl_bin=env.get("OPS_SYSTEMCTL_BIN", "systemctl"),
        database_path=database_path,
        database_source=database_source,
        backup_dir=env.get("OPS_BACKUP_DIR", profile.default_backup_dir),
        backup_max_age_hours=_env_float(
            env, "OPS_BACKUP_MAX_AGE_HOURS", 26.0
        ),
        backup_hash_verify_interval_seconds=_env_int(
            env, "OPS_BACKUP_HASH_VERIFY_INTERVAL_SECONDS", 86400
        ),
        queue_backlog_threshold=_env_int(
            env, "OPS_QUEUE_BACKLOG_THRESHOLD", 20
        ),
        queue_max_wait_seconds=_env_int(
            env, "OPS_QUEUE_MAX_WAIT_SECONDS", 900
        ),
        db_wal_max_bytes=_env_int(
            env, "OPS_DB_WAL_MAX_BYTES", 256 * 1024 * 1024
        ),
        disk_usage_threshold_percent=_env_float(
            env, "OPS_DISK_USAGE_THRESHOLD_PERCENT", 85.0
        ),
        disk_min_free_bytes=_env_int(
            env, "OPS_DISK_MIN_FREE_BYTES", 5 * 1024 * 1024 * 1024
        ),
        budget_usage_threshold_ratio=_env_float(
            env, "OPS_BUDGET_USAGE_THRESHOLD_RATIO", 0.80
        ),
        budget_unknown_threshold=_env_int(
            env, "OPS_BUDGET_UNKNOWN_THRESHOLD", 1
        ),
        budget_daily_spike_multiplier=_env_float(
            env, "OPS_BUDGET_DAILY_SPIKE_MULTIPLIER", 3.0
        ),
        budget_daily_spike_floor_micros=_env_int(
            env, "OPS_BUDGET_DAILY_SPIKE_FLOOR_MICROS", 500_000
        ),
        monitor_max_gap_seconds=_env_int(
            env, "OPS_MONITOR_MAX_GAP_SECONDS", 180
        ),
        state_dir=state_dir,
        webhook_url=env.get("OPS_ALERT_WEBHOOK_URL", ""),
        webhook_header=env.get("OPS_ALERT_WEBHOOK_HEADER", "Authorization"),
        webhook_token=env.get("OPS_ALERT_WEBHOOK_TOKEN", ""),
        alert_owner=env.get("OPS_ALERT_OWNER", DEFAULT_OWNER) or DEFAULT_OWNER,
        alert_timeout_seconds=_env_float(
            env, "OPS_ALERT_TIMEOUT_SECONDS", 5.0
        ),
        renotify_p0_minutes=_env_int(env, "OPS_RENOTIFY_P0_MINUTES", 15),
        renotify_p1_minutes=_env_int(env, "OPS_RENOTIFY_P1_MINUTES", 60),
        renotify_p2_minutes=_env_int(env, "OPS_RENOTIFY_P2_MINUTES", 240),
        alert_max_attempts=_env_int(env, "OPS_ALERT_MAX_ATTEMPTS", 5),
        alert_retry_base_seconds=_env_int(
            env, "OPS_ALERT_RETRY_BASE_SECONDS", 60
        ),
        alert_retry_max_seconds=_env_int(
            env, "OPS_ALERT_RETRY_MAX_SECONDS", 900
        ),
        alert_dead_letter_retry_seconds=_env_int(
            env, "OPS_ALERT_DEAD_LETTER_RETRY_SECONDS", 3600
        ),
        tls_cert_path=env.get("OPS_TLS_CERT_PATH", ""),
        tls_hostname=tls_hostname,
        tls_ca_file=env.get("OPS_TLS_CA_FILE", ""),
        tls_cert_notice_days=_env_int(env, "OPS_TLS_CERT_NOTICE_DAYS", 30),
        tls_cert_warn_days=_env_int(env, "OPS_TLS_CERT_WARN_DAYS", 14),
        tls_cert_critical_days=_env_int(env, "OPS_TLS_CERT_CRITICAL_DAYS", 7),
        meminfo_path=env.get("OPS_MEMINFO_PATH", "/proc/meminfo"),
        vmstat_path=env.get("OPS_VMSTAT_PATH", "/proc/vmstat"),
        proc_root=env.get("OPS_PROC_ROOT", "/proc"),
        memory_min_available_bytes=_env_int(
            env, "OPS_MEMORY_MIN_AVAILABLE_BYTES", 300 * 1024 * 1024
        ),
        memory_low_consecutive=_env_int(
            env, "OPS_MEMORY_LOW_CONSECUTIVE", 3
        ),
        api_memory_max_bytes=_env_int(
            env, "OPS_API_MEMORY_MAX_BYTES", 512 * 1024 * 1024
        ),
        worker_memory_max_bytes=_env_int(
            env, "OPS_WORKER_MEMORY_MAX_BYTES", 1024 * 1024 * 1024
        ),
        restore_gate_file=env.get(
            "OPS_RESTORE_GATE_FILE",
            str(Path(database_path).parent / GATE_FILENAME),
        ),
        dry_run=_env_bool(env, "OPS_DRY_RUN", False),
    )
    _validate_probe_url("OPS_HEALTH_URL", config.health_url)
    _validate_probe_url("OPS_METRICS_URL", config.metrics_url)
    _validate_probe_url("OPS_ALERT_WEBHOOK_URL", config.webhook_url)
    suppress = env.get("OPS_MAINTENANCE_SUPPRESS_KEYS")
    if suppress is not None:
        config.maintenance_suppress_keys = tuple(
            item.strip() for item in suppress.split(",") if item.strip()
        )
    return config


def _default_state() -> dict[str, Any]:
    return {
        "version": STATE_VERSION,
        "last_run_ms": None,
        "last_success_ms": None,
        "alerts": {},
        "pending_notifications": [],
        "dead_letters": [],
        "outbox_sequences": {},
        "outbox_version": alert_outbox.OUTBOX_VERSION,
        "metrics_samples": [],
    }


def _load_state(path: Path) -> tuple[dict[str, Any], bool]:
    if not path.exists():
        return _default_state(), False
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or not isinstance(
            data.get("alerts"), dict
        ):
            raise ValueError("invalid state")
        state = _default_state()
        state.update(data)
        if not isinstance(state["pending_notifications"], list):
            state["pending_notifications"] = []
        if not isinstance(state["dead_letters"], list):
            state["dead_letters"] = []
        if not isinstance(state["metrics_samples"], list):
            state["metrics_samples"] = []
        return state, False
    except (OSError, ValueError, json.JSONDecodeError, TypeError):
        return _default_state(), True


def _save_state(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(
        json.dumps(state, ensure_ascii=False, sort_keys=True),
        encoding="utf-8",
    )
    try:
        os.chmod(temporary, 0o600)
    except OSError:
        pass
    temporary.replace(path)


def _parse_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return default


class OpsMonitor:
    def __init__(
        self,
        config: OpsConfig,
        clock_ms: Callable[[], int] | None = None,
        sender: Callable[[dict[str, Any]], tuple[bool, str]] | None = None,
    ) -> None:
        self.config = config
        self.clock_ms = clock_ms or (
            lambda: time.time_ns() // 1_000_000
        )
        self._sender = sender or self._send_webhook
        self.state_file = Path(config.state_dir) / "state.json"
        self.stats: dict[str, float] = {}

    def _stat_add(self, key: str, amount: float = 1.0) -> None:
        self.stats[key] = float(self.stats.get(key, 0.0)) + amount

    # ------------------------------------------------------------------
    # HTTP helpers
    # ------------------------------------------------------------------
    def _http_get(
        self, url: str, timeout: float, headers: dict[str, str] | None = None
    ) -> ProbeResult:
        if not url:
            return ProbeResult(False, None, "not_configured", b"", 0.0)
        self._stat_add("network_requests")
        request = urllib.request.Request(
            url,
            headers=headers or {},
            method="GET",
        )
        started = time.perf_counter()
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                status = int(response.status)
                body = response.read(MAX_RESPONSE_BYTES + 1)
                duration_ms = (time.perf_counter() - started) * 1000.0
                if len(body) > MAX_RESPONSE_BYTES:
                    return ProbeResult(
                        False, status, "response_too_large", b"", duration_ms
                    )
                return ProbeResult(
                    200 <= status < 300, status, None, body, duration_ms
                )
        except urllib.error.HTTPError as exc:
            duration_ms = (time.perf_counter() - started) * 1000.0
            code = int(exc.code)
            with contextlib.suppress(Exception):
                exc.close()
            return ProbeResult(
                False, code, f"http_error:{code}", b"", duration_ms
            )
        except urllib.error.URLError as exc:
            duration_ms = (time.perf_counter() - started) * 1000.0
            reason = exc.reason
            lowered = str(reason).lower()
            if isinstance(reason, ssl.SSLError) or "certificate" in lowered:
                error = "tls_error"
            elif isinstance(reason, TimeoutError) or "timed out" in lowered:
                error = "timeout"
            else:
                error = "connection_error"
            return ProbeResult(False, None, error, b"", duration_ms)
        except TimeoutError:
            duration_ms = (time.perf_counter() - started) * 1000.0
            return ProbeResult(False, None, "timeout", b"", duration_ms)
        except OSError:
            duration_ms = (time.perf_counter() - started) * 1000.0
            return ProbeResult(False, None, "connection_error", b"", duration_ms)

    def _send_webhook(self, payload: dict[str, Any]) -> tuple[bool, str]:
        config = self.config
        self._stat_add("network_requests")
        return alert_notify.send_feishu_alert(
            config.webhook_url,
            payload,
            config.alert_timeout_seconds,
            header=config.webhook_header,
            token=config.webhook_token,
            user_agent="pocket48-ops-monitor/1",
        )

    # ------------------------------------------------------------------
    # Signal collection
    # ------------------------------------------------------------------
    def _systemd_info(self, unit: str) -> dict[str, Any]:
        if not unit:
            return {"available": False, "error": "not_configured"}
        return ops_profile.systemd_show(
            unit,
            systemctl_bin=self.config.systemctl_bin,
            timeout=self.config.connect_check_timeout_seconds,
        )

    def _expected_release(self) -> str:
        if self.config.expected_release:
            return self.config.expected_release
        try:
            profile = ops_profile.get_profile(self.config.deploy_profile)
        except ValueError:
            profile = ops_profile.MOBILE_PROFILE
        info = self._systemd_info(self.config.api_unit)
        resolved = ops_profile.resolve_release(
            profile,
            explicit=self.config.api_release_dir,
            explicit_link=self.config.api_release_link,
            app_env=ops_profile.read_env_file_if_present(
                self.config.app_env_file
            ),
            systemd_info=info,
        )
        if resolved.get("version"):
            return str(resolved["version"])
        try:
            active_slot = Path(
                self.config.active_slot_file
            ).read_text(encoding="utf-8").strip()
            if not active_slot:
                return ""
            target = Path(self.config.slots_dir) / active_slot
            resolved_slot = target.resolve(strict=True)
            return resolved_slot.name
        except OSError:
            return ""

    def _collect_api_service_alerts(self) -> list[Alert]:
        config = self.config
        if not config.api_unit:
            return []
        info = self._systemd_info(config.api_unit)
        state = ops_profile.classify_unit(info)
        if state in {"active", "activating"}:
            return []
        return [
            Alert(
                key="api_service_unhealthy",
                severity="P1",
                title="API systemd 服务状态异常",
                message=(
                    "api service unhealthy: "
                    f"unit={config.api_unit} state={state}"
                ),
                value=state,
                threshold="active",
            )
        ]

    def _collect_api_alerts(self, now_ms: int) -> list[Alert]:
        config = self.config
        alerts: list[Alert] = []
        alerts.extend(self._collect_api_service_alerts())
        result = self._http_get(
            config.health_url, config.http_timeout_seconds
        )
        if not result.ok:
            alerts.append(
                Alert(
                    key="api_unavailable",
                    severity="P0",
                    title="生产 API 健康检查失败",
                    message=(
                        "health probe failed: "
                        f"reason={result.error or 'unknown'} "
                        f"status={result.status_code}"
                    ),
                    value=result.status_code or result.error,
                    threshold=200,
                )
            )
            return alerts
        try:
            payload = json.loads(result.body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            alerts.append(
                Alert(
                    key="api_unavailable",
                    severity="P0",
                    title="生产 API 健康检查返回无效 JSON",
                    message="health probe failed: reason=invalid_json",
                    value="invalid_json",
                    threshold="status=ok",
                )
            )
            return alerts
        if not isinstance(payload, dict):
            alerts.append(
                Alert(
                    key="api_unavailable",
                    severity="P0",
                    title="生产 API 健康检查返回异常结构",
                    message="health probe failed: reason=invalid_payload",
                    value="invalid_payload",
                    threshold="status=ok",
                )
            )
            return alerts
        missing = payload.get("missing_configuration")
        if (
            payload.get("status") != "ok"
            or not isinstance(missing, list)
            or bool(missing)
        ):
            reason = (
                "missing_configuration"
                if isinstance(missing, list) and missing
                else "unhealthy_status"
            )
            alerts.append(
                Alert(
                    key="api_unavailable",
                    severity="P0",
                    title="生产 API 健康状态异常",
                    message=(
                        "health probe failed: "
                        f"reason={reason} "
                        f"status={payload.get('status')} "
                        f"missing_configuration_count={len(missing) if isinstance(missing, list) else -1}"
                    ),
                    value=reason,
                    threshold="status=ok,missing_configuration=[]",
                )
            )
            return alerts
        expected_worker_enabled = config.api_worker_enabled_expected
        if expected_worker_enabled is not None:
            actual_worker_enabled = payload.get("worker_enabled")
            if bool(actual_worker_enabled) != expected_worker_enabled:
                alerts.append(
                    Alert(
                        key="api_worker_role_mismatch",
                        severity="P1",
                        title="API 进程 Worker 角色与部署基线不一致",
                        message=(
                            "api worker_enabled mismatch: "
                            f"expected={str(expected_worker_enabled).lower()} "
                            f"actual={str(actual_worker_enabled).lower()}"
                        ),
                        value=actual_worker_enabled,
                        threshold=expected_worker_enabled,
                    )
                )
        expected = self._expected_release()
        release = str(payload.get("release", ""))
        if expected and release != expected:
            alerts.append(
                Alert(
                    key="api_version_mismatch",
                    severity="P1",
                    title="生产 API 版本与 active slot 不一致",
                    message=(
                        "health release mismatch: "
                        f"active_slot_release={expected[:12]} "
                        f"api_release={release[:12]}"
                    ),
                    value=release[:12],
                    threshold=expected[:12],
                )
            )
        if result.duration_ms > config.api_latency_threshold_ms:
            alerts.append(
                Alert(
                    key="api_latency_high",
                    severity="P1",
                    title="生产 API 健康检查延迟过高",
                    message=(
                        "health probe latency exceeded threshold: "
                        f"latency_ms={result.duration_ms:.0f} "
                        f"threshold_ms={config.api_latency_threshold_ms:.0f}"
                    ),
                    value=round(result.duration_ms, 1),
                    threshold=config.api_latency_threshold_ms,
                )
            )
        return alerts

    @staticmethod
    def _valid_metrics_snapshot(payload: Any) -> dict[str, Any] | None:
        if not isinstance(payload, dict):
            return None
        started = payload.get("started_at_ms")
        total = payload.get("requests_total")
        classes = payload.get("status_classes")
        buckets = payload.get("latency_buckets")
        if (
            not isinstance(started, int)
            or not isinstance(total, int)
            or total < 0
            or not isinstance(classes, dict)
            or not isinstance(buckets, dict)
        ):
            return None
        for name in ("2xx", "3xx", "4xx", "5xx", "other"):
            value = classes.get(name)
            if not isinstance(value, int) or value < 0:
                return None
        normalized_buckets: dict[str, int] = {}
        for label in [str(x) for x in LATENCY_BUCKETS_MS] + ["+Inf"]:
            value = buckets.get(label)
            if not isinstance(value, int) or value < 0:
                return None
            normalized_buckets[label] = value
        return {
            "started_at_ms": started,
            "requests_total": total,
            "status_classes": {name: int(classes[name]) for name in ("2xx", "3xx", "4xx", "5xx", "other")},
            "latency_buckets": normalized_buckets,
        }

    def _collect_metrics_alerts(
        self, now_ms: int, state: dict[str, Any]
    ) -> list[Alert]:
        config = self.config
        if not config.metrics_url:
            return []
        headers = {}
        if config.metrics_token:
            headers["X-Ops-Token"] = config.metrics_token
        result = self._http_get(
            config.metrics_url, config.http_timeout_seconds, headers
        )
        if not result.ok:
            return [
                Alert(
                    key="api_metrics_unavailable",
                    severity="P1",
                    title="API 指标端点不可用",
                    message=(
                        "metrics probe failed: "
                        f"reason={result.error or 'unknown'} "
                        f"status={result.status_code}"
                    ),
                    value=result.status_code or result.error,
                    threshold=200,
                )
            ]
        try:
            raw_payload = json.loads(result.body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raw_payload = None
        snapshot = self._valid_metrics_snapshot(raw_payload)
        if snapshot is None:
            return [
                Alert(
                    key="api_metrics_unavailable",
                    severity="P1",
                    title="API 指标端点返回无效数据",
                    message="metrics probe failed: reason=invalid_payload",
                    value="invalid_payload",
                    threshold="metrics schema",
                )
            ]
        sample = {"ts_ms": now_ms, **snapshot}
        samples = list(state.get("metrics_samples") or [])
        samples.append(sample)
        samples = samples[-30:]
        state["metrics_samples"] = samples
        same_process = [
            item
            for item in samples
            if item.get("started_at_ms") == snapshot["started_at_ms"]
            and _parse_int(item.get("ts_ms")) <= now_ms
        ]
        if len(same_process) < 2:
            return []
        window_start = now_ms - config.api_window_seconds * 1000
        earlier = [
            item
            for item in same_process
            if _parse_int(item.get("ts_ms")) <= window_start
        ]
        baseline = earlier[-1] if earlier else same_process[0]
        if baseline.get("ts_ms") == now_ms:
            return []
        requests_delta = (
            snapshot["requests_total"] - baseline["requests_total"]
        )
        if requests_delta < config.api_min_requests:
            return []
        alerts: list[Alert] = []
        five_xx = (
            snapshot["status_classes"]["5xx"]
            - baseline["status_classes"]["5xx"]
        )
        five_xx_ratio = five_xx / requests_delta
        if five_xx_ratio > config.api_5xx_threshold_ratio:
            alerts.append(
                Alert(
                    key="api_5xx_rate_high",
                    severity="P0",
                    title="API 5xx 比例超过阈值",
                    message=(
                        "api 5xx ratio exceeded threshold: "
                        f"ratio={five_xx_ratio:.3f} "
                        f"threshold={config.api_5xx_threshold_ratio:.3f} "
                        f"requests={requests_delta} window_s={config.api_window_seconds}"
                    ),
                    value=round(five_xx_ratio, 4),
                    threshold=config.api_5xx_threshold_ratio,
                )
            )
        four_xx = (
            snapshot["status_classes"]["4xx"]
            - baseline["status_classes"]["4xx"]
        )
        four_xx_ratio = four_xx / requests_delta
        if four_xx_ratio > config.api_4xx_threshold_ratio:
            alerts.append(
                Alert(
                    key="api_4xx_rate_high",
                    severity="P2",
                    title="API 4xx 比例超过阈值",
                    message=(
                        "api 4xx ratio exceeded threshold: "
                        f"ratio={four_xx_ratio:.3f} "
                        f"threshold={config.api_4xx_threshold_ratio:.3f} "
                        f"requests={requests_delta} window_s={config.api_window_seconds}"
                    ),
                    value=round(four_xx_ratio, 4),
                    threshold=config.api_4xx_threshold_ratio,
                )
            )
        bucket_deltas = {
            label: snapshot["latency_buckets"][label]
            - baseline["latency_buckets"][label]
            for label in snapshot["latency_buckets"]
        }
        total_latency = sum(max(0, value) for value in bucket_deltas.values())
        if total_latency:
            target = math.ceil(total_latency * 0.95)
            cumulative = 0
            p95_upper = 5001
            for label in [str(x) for x in LATENCY_BUCKETS_MS] + ["+Inf"]:
                cumulative += max(0, bucket_deltas[str(label)])
                if cumulative >= target:
                    p95_upper = 5001 if label == "+Inf" else int(label)
                    break
            if p95_upper > config.api_latency_threshold_ms:
                alerts.append(
                    Alert(
                        key="api_p95_latency_high",
                        severity="P1",
                        title="API P95 延迟超过阈值",
                        message=(
                            "api p95 latency exceeded threshold: "
                            f"p95_upper_ms={p95_upper} "
                            f"threshold_ms={config.api_latency_threshold_ms:.0f} "
                            f"requests={total_latency} window_s={config.api_window_seconds}"
                        ),
                        value=p95_upper,
                        threshold=config.api_latency_threshold_ms,
                    )
                )
        return alerts

    def _systemd_state(self) -> str:
        info = self._systemd_info(self.config.worker_unit)
        return ops_profile.classify_unit(info)

    @staticmethod
    def _heartbeat_age_seconds(path: Path, now_ms: int) -> int | None:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        updated_ms = _parse_int(payload.get("updated_ms"), -1)
        if updated_ms <= 0:
            return None
        return max(0, (now_ms - updated_ms) // 1000)

    def _in_maintenance(self) -> bool:
        config = self.config
        candidates = [Path(config.maintenance_dir) / "worker-maintenance"]
        if config.maintenance_file:
            candidates.append(Path(config.maintenance_file))
        return any(path.exists() for path in candidates)

    def _collect_worker_alerts(self, now_ms: int) -> list[Alert]:
        config = self.config
        if not config.worker_expected:
            return []
        if self._in_maintenance():
            return []
        service_state = self._systemd_state()
        main_ready = Path(config.worker_ready_file)
        main_heartbeat = Path(config.worker_heartbeat_file)
        mobile_ready = Path(config.mobile_worker_ready_file)
        mobile_heartbeat = Path(config.mobile_worker_heartbeat_file)
        if main_heartbeat.exists() or main_ready.exists():
            heartbeat = main_heartbeat
            ready = main_ready
            role = "worker"
        elif mobile_heartbeat.exists() or mobile_ready.exists():
            heartbeat = mobile_heartbeat
            ready = mobile_ready
            role = "mobile-worker"
        else:
            heartbeat = None
            ready = None
            role = "worker"
        if service_state in {"inactive", "failed"}:
            return [
                Alert(
                    key="worker_unhealthy",
                    severity="P1",
                    title="Worker 服务已失联",
                    message=(
                        "worker unhealthy: reason=process_lost "
                        f"role={role} service_state={service_state} "
                        "maintenance=false"
                    ),
                    value=service_state,
                    threshold="active",
                )
            ]
        if service_state in {
            "not_found",
            "query_failed",
            "unavailable",
            "timeout",
            "permission_denied",
            "systemd_unavailable",
            "unknown",
        }:
            return [
                Alert(
                    key="worker_unhealthy",
                    severity="P1",
                    title="Worker 服务状态无法确认",
                    message=(
                        "worker unhealthy: reason=service_status_unknown "
                        f"role={role} service_state={service_state}"
                    ),
                    value=service_state,
                    threshold="active",
                )
            ]
        if service_state == "activating":
            return []
        if service_state in {"deactivating", "reloading"}:
            return [
                Alert(
                    key="worker_unhealthy",
                    severity="P1",
                    title="Worker 服务正在切换且无维护标记",
                    message=(
                        "worker unhealthy: reason=transitioning "
                        f"role={role} service_state={service_state}"
                    ),
                    value=service_state,
                    threshold="active",
                )
            ]
        if heartbeat is None or not heartbeat.exists():
            if ready is not None and ready.exists() and service_state == "active":
                reason = "heartbeat_missing"
            else:
                reason = "worker_not_running"
            return [
                Alert(
                    key="worker_unhealthy",
                    severity="P1",
                    title="Worker 缺少心跳或就绪标记",
                    message=(
                        "worker unhealthy: "
                        f"role={role} reason={reason} "
                        f"service_state={service_state or 'unknown'}"
                    ),
                    value=reason,
                    threshold="fresh heartbeat",
                )
            ]
        age_seconds = self._heartbeat_age_seconds(heartbeat, now_ms)
        if age_seconds is None:
            return [
                Alert(
                    key="worker_heartbeat_stale",
                    severity="P1",
                    title="Worker 心跳文件不可读",
                    message=(
                        "worker heartbeat unreadable: "
                        f"role={role} reason=invalid_heartbeat"
                    ),
                    value="invalid_heartbeat",
                    threshold=config.worker_heartbeat_stale_seconds,
                )
            ]
        if age_seconds > config.worker_heartbeat_stale_seconds:
            return [
                Alert(
                    key="worker_heartbeat_stale",
                    severity="P1",
                    title="Worker 心跳超时",
                    message=(
                        "worker heartbeat stale: "
                        f"role={role} age_seconds={age_seconds} "
                        f"threshold_seconds={config.worker_heartbeat_stale_seconds}"
                    ),
                    value=age_seconds,
                    threshold=config.worker_heartbeat_stale_seconds,
                )
            ]
        return []

    @staticmethod
    def _parse_iso_ms(value: Any) -> int | None:
        if not isinstance(value, str) or not value.strip():
            return None
        from datetime import UTC, datetime

        text = value.strip().replace("Z", "+00:00")
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return int(parsed.timestamp() * 1000)

    @contextlib.contextmanager
    def _readonly_db(self):
        path = Path(self.config.database_path)
        connection: sqlite3.Connection | None = None
        started = time.perf_counter()
        try:
            connection = sqlite3.connect(
                path.resolve().as_uri() + "?mode=ro",
                uri=True,
                timeout=2.0,
                isolation_level=None,
            )
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA query_only = ON")
            connection.execute("PRAGMA busy_timeout = 2000")
            connection.execute("BEGIN")
            yield connection
        finally:
            if connection is not None:
                with contextlib.suppress(sqlite3.Error):
                    connection.execute("ROLLBACK")
                with contextlib.suppress(sqlite3.Error):
                    connection.close()
            self._stat_add(
                "db_query_ms", (time.perf_counter() - started) * 1000.0
            )

    @staticmethod
    def _has_table(connection: sqlite3.Connection, name: str) -> bool:
        row = connection.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name=?",
            (name,),
        ).fetchone()
        return bool(row and row[0])

    def _collect_database_alerts(self, now_ms: int) -> list[Alert]:
        config = self.config
        path = Path(config.database_path)
        if not path.is_file():
            return [
                Alert(
                    key="database_unhealthy",
                    severity="P0",
                    title="生产 SQLite 数据库不可访问",
                    message="database check failed: reason=missing",
                    value="missing",
                    threshold="readable",
                )
            ]
        alerts: list[Alert] = []
        try:
            with self._readonly_db() as connection:
                check_rows = connection.execute(
                    "PRAGMA quick_check"
                ).fetchall()
                if len(check_rows) != 1 or check_rows[0][0] != "ok":
                    alerts.append(
                        Alert(
                            key="database_unhealthy",
                            severity="P0",
                            title="生产 SQLite 数据库完整性检查失败",
                            message="database check failed: reason=quick_check",
                            value="quick_check",
                            threshold="ok",
                        )
                    )
                    return alerts
                queue_count = 0
                oldest_ms: int | None = None
                if self._has_table(connection, "jobs"):
                    row = connection.execute(
                        "SELECT COUNT(*) FROM jobs WHERE status='queued'"
                    ).fetchone()
                    queue_count += int(row[0] or 0)
                    row = connection.execute(
                        "SELECT MIN(created_at) FROM jobs WHERE status='queued'"
                    ).fetchone()
                    parsed = self._parse_iso_ms(row[0] if row else None)
                    if parsed is not None:
                        oldest_ms = parsed
                if self._has_table(connection, "mobile_jobs"):
                    row = connection.execute(
                        "SELECT COUNT(*), MIN(created_ms) FROM mobile_jobs "
                        "WHERE state='queued'"
                    ).fetchone()
                    queue_count += int(row[0] or 0)
                    mobile_oldest = _parse_int(row[1], 0) if row else 0
                    if mobile_oldest > 0:
                        oldest_ms = (
                            mobile_oldest
                            if oldest_ms is None
                            else min(oldest_ms, mobile_oldest)
                        )
                oldest_wait_seconds = (
                    max(0, (now_ms - oldest_ms) // 1000)
                    if oldest_ms is not None
                    else 0
                )
                if (
                    queue_count > config.queue_backlog_threshold
                    or oldest_wait_seconds > config.queue_max_wait_seconds
                ):
                    alerts.append(
                        Alert(
                            key="queue_backlog",
                            severity="P1",
                            title="任务队列积压",
                            message=(
                                "queue backlog exceeded threshold: "
                                f"queued={queue_count} "
                                f"oldest_wait_seconds={oldest_wait_seconds} "
                                f"count_threshold={config.queue_backlog_threshold} "
                                f"wait_threshold_seconds={config.queue_max_wait_seconds}"
                            ),
                            value=queue_count,
                            threshold=config.queue_backlog_threshold,
                        )
                    )
                alerts.extend(self._collect_budget_alerts(connection, now_ms))
        except sqlite3.Error:
            return [
                Alert(
                    key="database_unhealthy",
                    severity="P0",
                    title="生产 SQLite 数据库不可读或被锁",
                    message="database check failed: reason=unreadable_or_locked",
                    value="unreadable_or_locked",
                    threshold="readable",
                )
            ]
        wal = Path(str(path) + "-wal")
        try:
            wal_size = wal.stat().st_size if wal.exists() else 0
        except OSError:
            wal_size = 0
        if wal_size > config.db_wal_max_bytes:
            alerts.append(
                Alert(
                    key="database_wal_large",
                    severity="P2",
                    title="SQLite WAL 文件过大",
                    message=(
                        "database wal exceeded threshold: "
                        f"wal_bytes={wal_size} "
                        f"threshold_bytes={config.db_wal_max_bytes}"
                    ),
                    value=wal_size,
                    threshold=config.db_wal_max_bytes,
                )
            )
        return alerts

    def _collect_budget_alerts(
        self, connection: sqlite3.Connection, now_ms: int
    ) -> list[Alert]:
        config = self.config
        if not self._has_table(connection, "mobile_budget"):
            return []
        alerts: list[Alert] = []
        ledger = connection.execute(
            "SELECT currency, limit_micros, spent_micros, reserved_micros, "
            "unknown_micros, guard_state FROM mobile_budget WHERE id=1"
        ).fetchone()
        has_calls = self._has_table(connection, "mobile_budget_calls")
        if ledger is None:
            return [
                Alert(
                    key="budget_guard",
                    severity="P1",
                    title="预算账本缺失",
                    message="budget guard abnormal: reason=ledger_missing",
                    value="ledger_missing",
                    threshold="guarded",
                )
            ]
        limit_micros = int(ledger["limit_micros"])
        spent = int(ledger["spent_micros"])
        reserved = int(ledger["reserved_micros"])
        unknown = int(ledger["unknown_micros"])
        if ledger["guard_state"] != "ok":
            alerts.append(
                Alert(
                    key="budget_guard",
                    severity="P1",
                    title="预算门禁处于 fail_closed",
                    message=(
                        "budget guard abnormal: "
                        f"guard_state={ledger['guard_state']}"
                    ),
                    value=ledger["guard_state"],
                    threshold="ok",
                )
            )
        if has_calls:
            sums = {
                "calling": 0,
                "unknown": 0,
                "settled": 0,
            }
            for row in connection.execute(
                """SELECT state,
                    coalesce(sum(CASE WHEN state='calling' THEN reserved_micros ELSE 0 END),0) AS calling,
                    coalesce(sum(CASE WHEN state='unknown' THEN reserved_micros ELSE 0 END),0) AS unknown,
                    coalesce(sum(CASE WHEN state='settled' THEN actual_micros ELSE 0 END),0) AS settled
                FROM mobile_budget_calls GROUP BY state"""
            ):
                for name in sums:
                    sums[name] += int(row[name] or 0)
            if (
                sums["calling"] != reserved
                or sums["unknown"] != unknown
                or sums["settled"] != spent
            ):
                alerts.append(
                    Alert(
                        key="budget_guard",
                        severity="P1",
                        title="预算账本与调用记录不一致",
                        message="budget guard abnormal: reason=ledger_inconsistent",
                        value="ledger_inconsistent",
                        threshold="consistent",
                    )
                )
            unknown_row = connection.execute(
                "SELECT COUNT(*), COALESCE(SUM(reserved_micros),0) "
                "FROM mobile_budget_calls WHERE state='unknown'"
            ).fetchone()
            unknown_count = int(unknown_row[0] or 0)
            frozen_micros = int(unknown_row[1] or 0)
            if unknown_count >= config.budget_unknown_threshold:
                alerts.append(
                    Alert(
                        key="budget_unknown_calls",
                        severity="P1",
                        title="AI 调用结果未知并已冻结预算",
                        message=(
                            "budget unknown calls detected: "
                            f"unknown_calls={unknown_count} "
                            f"frozen_cny={frozen_micros / 1_000_000:.4f} "
                            f"threshold={config.budget_unknown_threshold}"
                        ),
                        value=unknown_count,
                        threshold=config.budget_unknown_threshold,
                    )
                )
        used = spent + reserved + unknown
        ratio = used / limit_micros if limit_micros > 0 else 1.0
        app_env = ops_profile.read_env_file_if_present(self.config.app_env_file)
        single_task_policy = (
            (app_env.get("MOBILE_AUTHORIZATION_POLICY") or "").strip()
            == "g4b-multi-grant-v2"
            or app_env.get("MOBILE_SINGLE_JOB_GATE_ENABLED", "").strip().lower()
            in {"false", "0", "off", "no"}
        )
        # In per-job mode limit_micros is a single-task cap, not a
        # cumulative ceiling; cumulative spend is for statistics/audit only.
        if not single_task_policy and ratio >= config.budget_usage_threshold_ratio:
            alerts.append(
                Alert(
                    key="budget_usage_high",
                    severity="P1",
                    title="预算使用率超过阈值",
                    message=(
                        "budget usage exceeded threshold: "
                        f"ratio={ratio:.3f} "
                        f"threshold={config.budget_usage_threshold_ratio:.3f} "
                        f"used_cny={used / 1_000_000:.4f} "
                        f"limit_cny={limit_micros / 1_000_000:.2f}"
                    ),
                    value=round(ratio, 4),
                    threshold=config.budget_usage_threshold_ratio,
                )
            )
        if has_calls:
            day_ms = 86_400_000
            today_day = now_ms // day_ms
            rows = connection.execute(
                "SELECT CAST(updated_ms / 86400000 AS INTEGER) AS day, "
                "COALESCE(SUM(actual_micros),0) "
                "FROM mobile_budget_calls WHERE state='settled' AND updated_ms >= ? "
                "GROUP BY day",
                (now_ms - 8 * day_ms,),
            ).fetchall()
            by_day = {int(row[0]): int(row[1] or 0) for row in rows}
            today_spend = by_day.get(today_day, 0)
            history = [
                by_day.get(today_day - offset, 0)
                for offset in range(1, 8)
            ]
            median = statistics.median(history) if history else 0
            spike = (
                today_spend > limit_micros
                or (
                    median > 0
                    and today_spend
                    > median * config.budget_daily_spike_multiplier
                    and today_spend
                    >= config.budget_daily_spike_floor_micros
                )
            )
            if spike:
                alerts.append(
                    Alert(
                        key="budget_spend_anomaly",
                        severity="P1",
                        title="AI 日费用异常",
                        message=(
                            "budget daily spend anomaly: "
                            f"today_cny={today_spend / 1_000_000:.4f} "
                            f"median_7d_cny={median / 1_000_000:.4f} "
                            f"limit_cny={limit_micros / 1_000_000:.2f}"
                        ),
                        value=round(today_spend / 1_000_000, 4),
                        threshold=round(limit_micros / 1_000_000, 4),
                    )
                )
        return alerts

    def _collect_disk_alerts(self) -> list[Alert]:
        config = self.config
        alerts: list[Alert] = []
        targets = [
            ("data", Path(config.database_path).parent),
            ("backup", Path(config.backup_dir)),
        ]
        for label, path in targets:
            probe = path
            while not probe.exists() and probe != probe.parent:
                probe = probe.parent
            if not probe.exists():
                continue
            try:
                usage = shutil.disk_usage(probe)
            except OSError:
                continue
            percent = (usage.used / usage.total * 100.0) if usage.total else 0.0
            if (
                percent >= config.disk_usage_threshold_percent
                or usage.free < config.disk_min_free_bytes
            ):
                alerts.append(
                    Alert(
                        key="disk_space_low",
                        severity="P1",
                        title="磁盘空间不足",
                        message=(
                            "disk usage exceeded threshold: "
                            f"target={label} used_percent={percent:.1f} "
                            f"free_bytes={usage.free} "
                            f"threshold_percent={config.disk_usage_threshold_percent:.0f} "
                            f"threshold_free_bytes={config.disk_min_free_bytes}"
                        ),
                        value=round(percent, 1),
                        threshold=config.disk_usage_threshold_percent,
                    )
                )
                break
        return alerts

    def _backup_sha256(self, path: Path) -> str:
        digest = hashlib.sha256()
        started = time.perf_counter()
        size = 0
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                size += len(chunk)
                digest.update(chunk)
        self._stat_add("backup_hash_ms", (time.perf_counter() - started) * 1000.0)
        self._stat_add("backup_hash_bytes", float(size))
        return digest.hexdigest()

    def _collect_backup_alerts(
        self, now_ms: int, state: dict[str, Any]
    ) -> list[Alert]:
        config = self.config
        backup_dir = Path(config.backup_dir)
        if not backup_dir.is_dir():
            return [
                Alert(
                    key="backup_stale",
                    severity="P1",
                    title="备份目录不存在",
                    message="backup check failed: reason=backup_dir_missing",
                    value="backup_dir_missing",
                    threshold=config.backup_max_age_hours,
                )
            ]
        marker = backup_dir / "last-success.json"
        if not marker.exists():
            return [
                Alert(
                    key="backup_invalid",
                    severity="P1",
                    title="缺少最近备份成功标记",
                    message="backup invalid: reason=marker_missing",
                    value="marker_missing",
                    threshold="valid marker with sha256",
                )
            ]
        try:
            metadata = json.loads(marker.read_text(encoding="utf-8"))
            if not isinstance(metadata, dict):
                raise ValueError("invalid marker")
            finished_ms = _parse_int(metadata.get("finished_ms"), 0)
            filename = metadata.get("filename")
            size_bytes = _parse_int(metadata.get("size_bytes"), 0)
            integrity = metadata.get("integrity")
            sha256 = metadata.get("sha256")
            if (
                finished_ms <= 0
                or not isinstance(filename, str)
                or not filename.startswith("pocket48-")
                or not filename.endswith(".sqlite3")
                or integrity != "ok"
                or not isinstance(sha256, str)
                or len(sha256) != 64
                or any(ch not in "0123456789abcdef" for ch in sha256.lower())
            ):
                raise ValueError("invalid marker fields")
            backup_file = backup_dir / filename
            stat = backup_file.stat()
            if stat.st_size <= 0 or (
                size_bytes > 0 and stat.st_size != size_bytes
            ):
                return [
                    Alert(
                        key="backup_invalid",
                        severity="P1",
                        title="最近备份文件无效",
                        message=(
                            "backup invalid: reason=size_mismatch "
                            f"size_bytes={stat.st_size}"
                        ),
                        value=stat.st_size,
                        threshold="non-empty matching marker",
                    )
                ]
        except (OSError, ValueError, json.JSONDecodeError, TypeError):
            return [
                Alert(
                    key="backup_invalid",
                    severity="P1",
                    title="最近备份标记无效",
                    message="backup invalid: reason=invalid_marker",
                    value="invalid_marker",
                    threshold="valid marker with sha256",
                )
            ]
        hash_state = state.get("backup_hash_check")
        if not isinstance(hash_state, dict):
            hash_state = {}
        last_verified = _parse_int(hash_state.get("last_verified_ms"), 0)
        due = (
            hash_state.get("filename") != filename
            or hash_state.get("sha256") != sha256
            or last_verified <= 0
            or now_ms - last_verified
            >= config.backup_hash_verify_interval_seconds * 1000
        )
        if due:
            try:
                computed = self._backup_sha256(backup_file)
            except OSError:
                return [
                    Alert(
                        key="backup_invalid",
                        severity="P1",
                        title="最近备份文件不可读",
                        message="backup invalid: reason=unreadable",
                        value="unreadable",
                        threshold="readable",
                    )
                ]
            if computed.lower() != sha256.lower():
                return [
                    Alert(
                        key="backup_invalid",
                        severity="P1",
                        title="备份 SHA-256 与成功标记不一致",
                        message=(
                            "backup invalid: reason=hash_mismatch "
                            f"size_bytes={stat.st_size}"
                        ),
                        value="hash_mismatch",
                        threshold="sha256_match",
                    )
                ]
            state["backup_hash_check"] = {
                "filename": filename,
                "sha256": sha256,
                "last_verified_ms": now_ms,
            }
        age_hours = max(0.0, (now_ms - finished_ms) / 3_600_000)
        if age_hours > config.backup_max_age_hours:
            return [
                Alert(
                    key="backup_stale",
                    severity="P1",
                    title="数据库备份过期",
                    message=(
                        "backup stale: "
                        f"age_hours={age_hours:.2f} "
                        f"threshold_hours={config.backup_max_age_hours:.2f}"
                    ),
                    value=round(age_hours, 2),
                    threshold=config.backup_max_age_hours,
                )
            ]
        return []

    def _collect_memory_alerts(
        self, now_ms: int, state: dict[str, Any]
    ) -> list[Alert]:
        config = self.config
        alerts: list[Alert] = []
        meminfo = Path(config.meminfo_path)
        if meminfo.is_file():
            values: dict[str, int] = {}
            try:
                for line in meminfo.read_text(encoding="utf-8").splitlines():
                    if ":" not in line:
                        continue
                    key, raw = line.split(":", 1)
                    parts = raw.strip().split()
                    if parts and parts[0].isdigit():
                        values[key.strip()] = int(parts[0]) * 1024
            except OSError:
                values = {}
            available = values.get("MemAvailable")
            if available is None and "MemFree" in values:
                available = (
                    values.get("MemFree", 0)
                    + values.get("Buffers", 0)
                    + values.get("Cached", 0)
                )
            if available is not None:
                samples = [
                    item
                    for item in (state.get("memory_pressure_samples") or [])
                    if isinstance(item, dict)
                ]
                samples.append(
                    {
                        "ts_ms": now_ms,
                        "available_bytes": available,
                        "low": available < config.memory_min_available_bytes,
                    }
                )
                state["memory_pressure_samples"] = samples[-50:]
                consecutive = 0
                for item in reversed(state["memory_pressure_samples"]):
                    if item.get("low"):
                        consecutive += 1
                    else:
                        break
                if consecutive >= max(1, config.memory_low_consecutive):
                    alerts.append(
                        Alert(
                            key="memory_pressure_low",
                            severity="P1",
                            title="系统可用内存持续不足",
                            message=(
                                "memory pressure low: "
                                f"available_bytes={available} "
                                f"threshold_bytes={config.memory_min_available_bytes} "
                                f"consecutive_samples={consecutive}"
                            ),
                            value=available,
                            threshold=config.memory_min_available_bytes,
                        )
                    )
        vmstat = Path(config.vmstat_path)
        if vmstat.is_file():
            try:
                oom_kill = None
                for line in vmstat.read_text(encoding="utf-8").splitlines():
                    if line.startswith("oom_kill "):
                        parts = line.split()
                        if len(parts) == 2 and parts[1].isdigit():
                            oom_kill = int(parts[1])
                        break
                if oom_kill is not None:
                    previous = state.get("oom_kill_last")
                    if previous is None:
                        state["oom_kill_last"] = oom_kill
                    elif oom_kill > int(previous):
                        alerts.append(
                            Alert(
                                key="oom_kill_detected",
                                severity="P1",
                                title="发生 OOM Kill 事件",
                                message=(
                                    "oom kill detected: "
                                    f"delta={oom_kill - int(previous)} "
                                    f"total={oom_kill}"
                                ),
                                value=oom_kill - int(previous),
                                threshold=0,
                            )
                        )
                        state["oom_kill_last"] = oom_kill
                    elif oom_kill < int(previous):
                        state["oom_kill_last"] = oom_kill
            except OSError:
                pass
        process_specs = (
            (config.api_unit, "api", config.api_memory_max_bytes, "api_memory_high"),
            (
                config.worker_unit,
                "worker",
                config.worker_memory_max_bytes,
                "worker_memory_high",
            ),
        )
        for unit, label, limit_bytes, key in process_specs:
            if not unit:
                continue
            info = self._systemd_info(unit)
            pid = int(info.get("main_pid") or 0)
            if pid <= 0:
                continue
            status_file = Path(config.proc_root) / str(pid) / "status"
            try:
                rss_kb = None
                for line in status_file.read_text(encoding="utf-8").splitlines():
                    if line.startswith("VmRSS:"):
                        parts = line.split()
                        if len(parts) >= 2 and parts[1].isdigit():
                            rss_kb = int(parts[1])
                        break
            except OSError:
                rss_kb = None
            if rss_kb is not None:
                rss_bytes = rss_kb * 1024
                if rss_bytes > limit_bytes:
                    alerts.append(
                        Alert(
                            key=key,
                            severity="P1",
                            title=f"{label} 进程内存占用过高",
                            message=(
                                "process memory high: "
                                f"role={label} rss_bytes={rss_bytes} "
                                f"threshold_bytes={limit_bytes}"
                            ),
                            value=rss_bytes,
                            threshold=limit_bytes,
                        )
                    )
        return alerts

    @staticmethod
    def _hostname_matches(cert, hostname: str) -> bool:
        if not hostname:
            return True
        import fnmatch

        try:
            from cryptography import x509

            san = cert.extensions.get_extension_for_class(
                x509.SubjectAlternativeName
            ).value
            names = list(san.get_values_for_type(x509.DNSName))
            names.extend(
                str(ip) for ip in san.get_values_for_type(x509.IPAddress)
            )
            if not names:
                from cryptography.x509.oid import NameOID

                names = [
                    attr.value
                    for attr in cert.subject.get_attributes_for_oid(
                        NameOID.COMMON_NAME
                    )
                ]
        except Exception:
            names = []
        host = hostname.lower()
        for name in names:
            pattern = str(name).lower()
            if pattern.startswith("*."):
                if host.endswith(pattern[1:]) and host.count(".") == pattern.count("."):
                    return True
            elif fnmatch.fnmatch(host, pattern):
                return True
        return False

    def _collect_cert_alerts(self, now_ms: int) -> list[Alert]:
        config = self.config
        not_after: float | None = None
        hostname_ok = True
        hostname = config.tls_hostname
        if config.tls_cert_path:
            try:
                from cryptography import x509

                raw = Path(config.tls_cert_path).read_bytes()
                try:
                    cert = x509.load_pem_x509_certificate(raw)
                except ValueError:
                    cert = x509.load_der_x509_certificate(raw)
                not_after = cert.not_valid_after_utc.timestamp()
                hostname_ok = self._hostname_matches(cert, hostname)
            except Exception:
                return [
                    Alert(
                        key="tls_cert_invalid",
                        severity="P1",
                        title="TLS 证书文件不可读或无效",
                        message="tls certificate invalid: reason=cert_read_error",
                        value="cert_read_error",
                        threshold="valid certificate",
                    )
                ]
        else:
            parsed = urllib.parse.urlsplit(config.health_url)
            if parsed.scheme != "https" or not parsed.hostname:
                return []
            port = parsed.port or 443
            try:
                import socket

                context = ssl.create_default_context(
                    cafile=config.tls_ca_file or None
                )
                context.check_hostname = True
                context.verify_mode = ssl.CERT_REQUIRED
                with socket.create_connection(
                    (parsed.hostname, port),
                    timeout=config.cert_check_timeout_seconds,
                ) as raw_socket:
                    with context.wrap_socket(
                        raw_socket, server_hostname=parsed.hostname
                    ) as tls_socket:
                        peer = tls_socket.getpeercert()
                not_after = float(ssl.cert_time_to_seconds(peer["notAfter"]))
                hostname = parsed.hostname
                hostname_ok = True
            except ssl.SSLError:
                return [
                    Alert(
                        key="tls_cert_invalid",
                        severity="P1",
                        title="TLS 证书校验失败",
                        message="tls certificate invalid: reason=tls_error",
                        value="tls_error",
                        threshold="valid certificate",
                    )
                ]
            except TimeoutError:
                return [
                    Alert(
                        key="tls_cert_invalid",
                        severity="P1",
                        title="TLS 证书检查超时",
                        message="tls certificate invalid: reason=timeout",
                        value="timeout",
                        threshold="valid certificate",
                    )
                ]
            except OSError:
                return [
                    Alert(
                        key="tls_cert_invalid",
                        severity="P1",
                        title="TLS 证书检查连接失败",
                        message="tls certificate invalid: reason=connection_error",
                        value="connection_error",
                        threshold="valid certificate",
                    )
                ]
        if not hostname_ok:
            return [
                Alert(
                    key="tls_cert_invalid",
                    severity="P1",
                    title="TLS 证书域名不匹配",
                    message=(
                        "tls certificate invalid: reason=hostname_mismatch "
                        f"host={hostname}"
                    ),
                    value="hostname_mismatch",
                    threshold="hostname_match",
                )
            ]
        if not_after is None:
            return []
        days_left = (not_after * 1000 - now_ms) / 86_400_000
        if days_left < 0:
            return [
                Alert(
                    key="tls_cert_invalid",
                    severity="P1",
                    title="TLS 证书已过期",
                    message=(
                        "tls certificate invalid: reason=expired "
                        f"days_left={days_left:.1f}"
                    ),
                    value=round(days_left, 1),
                    threshold=0,
                )
            ]
        alerts: list[Alert] = []
        for key, threshold_days, severity in (
            (
                "tls_cert_expiry_30",
                config.tls_cert_notice_days,
                "P2",
            ),
            ("tls_cert_expiry_14", config.tls_cert_warn_days, "P1"),
            ("tls_cert_expiry_7", config.tls_cert_critical_days, "P0"),
        ):
            if days_left <= threshold_days:
                alerts.append(
                    Alert(
                        key=key,
                        severity=severity,
                        title=f"TLS 证书将在 {threshold_days} 天内到期",
                        message=(
                            "tls certificate expiring: "
                            f"days_left={days_left:.1f} "
                            f"threshold_days={threshold_days} host={hostname}"
                        ),
                        value=round(days_left, 1),
                        threshold=threshold_days,
                    )
                )
        return alerts

    def _collect_restore_gate_alert(self) -> list[Alert]:
        path = Path(self.config.restore_gate_file)
        try:
            exists = path.exists()
        except OSError:
            exists = True
        if not exists:
            return []
        return [
            Alert(
                key="restore_safety_gate_active",
                severity="P1",
                title="恢复安全门禁生效，付费能力保持关闭",
                message=(
                    "restore safety gate active: paid capabilities disabled "
                    "pending manual external reconciliation"
                ),
                value="active",
                threshold="cleared",
            )
        ]

    def _collect_monitor_gap_alerts(
        self, now_ms: int, state: dict[str, Any]
    ) -> list[Alert]:
        previous = _parse_int(state.get("last_run_ms"), 0)
        if previous <= 0:
            return []
        gap_seconds = (now_ms - previous) // 1000
        if gap_seconds > self.config.monitor_max_gap_seconds:
            return [
                Alert(
                    key="monitor_interrupted",
                    severity="P1",
                    title="监控自身中断后恢复运行",
                    message=(
                        "ops monitor gap exceeded threshold: "
                        f"gap_seconds={gap_seconds} "
                        f"threshold_seconds={self.config.monitor_max_gap_seconds}"
                    ),
                    value=gap_seconds,
                    threshold=self.config.monitor_max_gap_seconds,
                )
            ]
        return []

    def _collect_all(
        self, now_ms: int, state: dict[str, Any], state_corrupt: bool
    ) -> list[Alert]:
        alerts: list[Alert] = []
        if state_corrupt:
            alerts.append(
                Alert(
                    key="monitor_state_corrupt",
                    severity="P1",
                    title="监控状态文件损坏并已重置",
                    message="ops monitor state invalid: reason=state_corrupt",
                    value="state_corrupt",
                    threshold="valid_state",
                )
            )
        alerts.extend(self._collect_monitor_gap_alerts(now_ms, state))
        alerts.extend(self._collect_restore_gate_alert())
        alerts.extend(self._collect_api_alerts(now_ms))
        alerts.extend(self._collect_metrics_alerts(now_ms, state))
        alerts.extend(self._collect_worker_alerts(now_ms))
        alerts.extend(self._collect_database_alerts(now_ms))
        alerts.extend(self._collect_disk_alerts())
        alerts.extend(self._collect_backup_alerts(now_ms, state))
        alerts.extend(self._collect_memory_alerts(now_ms, state))
        alerts.extend(self._collect_cert_alerts(now_ms))
        return alerts

    # ------------------------------------------------------------------
    # Alert lifecycle: suppression, dedup, recovery, delivery retries
    # ------------------------------------------------------------------
    def _renotify_ms(self, severity: str) -> int:
        config = self.config
        minutes = {
            "P0": config.renotify_p0_minutes,
            "P1": config.renotify_p1_minutes,
            "P2": config.renotify_p2_minutes,
        }.get(severity, config.renotify_p1_minutes)
        return minutes * 60_000

    def _payload(
        self,
        alert: Alert,
        event: str,
        now_ms: int,
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "version": 1,
            "event": event,
            "key": alert.key,
            "severity": alert.severity,
            "title": logsafe.scrub(alert.title),
            "message": logsafe.scrub(alert.message),
            "runbook": alert.runbook,
            "value": alert.value,
            "threshold": alert.threshold,
            "timestamp_ms": now_ms,
            "owner": logsafe.scrub(self.config.alert_owner),
        }
        if extra:
            payload.update(extra)
        return payload

    def _enqueue(
        self,
        state: dict[str, Any],
        alert: Alert,
        event: str,
        now_ms: int,
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        pending = state["pending_notifications"]
        details = dict(extra or {})
        first_seen_ms = _parse_int(details.get("first_seen_ms"), now_ms)
        renotify = bool(details.get("renotify", False))
        details.setdefault("first_seen_ms", first_seen_ms)
        if event == "firing":
            details.setdefault("renotify", renotify)
        for item in pending:
            item_payload = item.get("payload") or {}
            if (
                item.get("key") == alert.key
                and item.get("event") == event
                and _parse_int(item.get("first_seen_ms")) == first_seen_ms
                and bool(item_payload.get("renotify", False)) == renotify
            ):
                return item
        item = alert_outbox.create_event(
            state,
            key=alert.key,
            event=event,
            payload=self._payload(alert, event, now_ms, details),
            now_ms=now_ms,
            first_seen_ms=first_seen_ms,
        )
        pending.append(item)
        return item

    def _dispatch_pending(
        self,
        state: dict[str, Any],
        now_ms: int,
        summary: dict[str, Any],
        *,
        requeue_dead_letters: bool = False,
    ) -> None:
        config = self.config

        def on_not_configured(item: dict[str, Any]) -> None:
            payload = item.get("payload") or {}
            log.warning(
                "ALERT not_configured key=%s event=%s severity=%s "
                "reason=OPS_ALERT_WEBHOOK_URL_missing",
                item.get("key"),
                item.get("event"),
                payload.get("severity"),
            )
            summary["not_configured"] += 1
            entry = state["alerts"].get(item.get("key"))
            if entry is not None:
                entry["last_delivery"] = "not_configured"

        def entry_matches(
            entry: dict[str, Any], item: dict[str, Any]
        ) -> bool:
            if item.get("event") == "recovery":
                expected = entry.get("recovery_sequence")
            else:
                expected = entry.get("firing_sequence")
            if expected is None:
                return True
            return item.get("sequence") == expected

        def on_failure(
            item: dict[str, Any],
            error: str,
            attempts: int,
            dead_lettered: bool,
        ) -> None:
            summary["delivery_failures"] += 1
            log.warning(
                "ALERT delivery failed key=%s event=%s attempt=%s error=%s",
                item.get("key"),
                item.get("event"),
                attempts,
                error,
            )
            if dead_lettered:
                summary["dead_letters"] += 1
            entry = state["alerts"].get(item.get("key"))
            if entry is None or not entry_matches(entry, item):
                return
            entry["last_attempt_ms"] = now_ms
            if dead_lettered:
                if item.get("event") == "recovery":
                    entry["recovery_delivery_state"] = (
                        alert_outbox.STATE_DEAD_LETTER
                    )
                else:
                    entry["delivery_state"] = (
                        alert_outbox.STATE_DEAD_LETTER
                    )
                    entry["last_delivery"] = alert_outbox.STATE_DEAD_LETTER
            else:
                if item.get("event") == "recovery":
                    entry["recovery_delivery_state"] = (
                        alert_outbox.STATE_RETRY_WAIT
                    )
                else:
                    entry["delivery_state"] = (
                        alert_outbox.STATE_RETRY_WAIT
                    )

        def on_delivered(item: dict[str, Any], delivered_ms: int) -> None:
            summary["delivered"] += 1
            if summary.get("events") is not None:
                payload = item.get("payload") or {}
                summary["events"].append(
                    {
                        "key": item.get("key"),
                        "event": item.get("event"),
                        "severity": payload.get("severity"),
                    }
                )
            entry = state["alerts"].get(item.get("key"))
            if entry is None or not entry_matches(entry, item):
                return
            if item.get("event") == "recovery":
                entry["resolved_notified_ms"] = delivered_ms
                entry["recovery_delivery_state"] = alert_outbox.STATE_DELIVERED
                entry["last_delivery"] = alert_outbox.STATE_DELIVERED
            else:
                entry["last_notified_ms"] = delivered_ms
                entry["delivery_state"] = alert_outbox.STATE_DELIVERED
                entry["notify_count"] = (
                    _parse_int(entry.get("notify_count")) + 1
                )
                entry["last_delivery"] = alert_outbox.STATE_DELIVERED

        result = alert_outbox.dispatch_outbox(
            state["pending_notifications"],
            state["dead_letters"],
            now_ms=now_ms,
            sender=self._sender,
            persist=(
                None
                if config.dry_run
                else (lambda: _save_state(self.state_file, state))
            ),
            max_attempts=config.alert_max_attempts,
            retry_base_seconds=config.alert_retry_base_seconds,
            retry_max_seconds=config.alert_retry_max_seconds,
            dead_letter_retry_seconds=config.alert_dead_letter_retry_seconds,
            webhook_configured=bool(config.webhook_url),
            dry_run=config.dry_run,
            requeue_dead_letters=requeue_dead_letters,
            on_delivered=on_delivered,
            on_failure=on_failure,
            on_not_configured=on_not_configured,
        )
        summary["dry_run_pending"] += result["dry_run_pending"]
        summary["requeued_dead_letters"] = result[
            "requeued_dead_letters"
        ]
        summary["outbox_states"] = result["outbox_states"]

    def _process_alerts(
        self,
        state: dict[str, Any],
        alerts: list[Alert],
        now_ms: int,
        summary: dict[str, Any],
    ) -> None:
        config = self.config
        maintenance_active = self._in_maintenance() or (
            bool(config.maintenance_file)
            and Path(config.maintenance_file).exists()
        )
        suppressed_keys: set[str] = set()
        if maintenance_active:
            suppressed_keys = set(config.maintenance_suppress_keys)
            for key in sorted(suppressed_keys):
                summary["suppressed"].append(key)
        effective: dict[str, Alert] = {}
        for alert in alerts:
            if (
                maintenance_active
                and alert.severity != "P0"
                and alert.key in config.maintenance_suppress_keys
            ):
                summary["suppressed"].append(alert.key)
                continue
            effective[alert.key] = alert
        for alert in effective.values():
            summary["active"][alert.key] = alert.severity
        entries: dict[str, Any] = state["alerts"]
        for key, alert in effective.items():
            entry = entries.get(key)
            if not isinstance(entry, dict) or not entry.get("active"):
                entry = {
                    "active": True,
                    "severity": alert.severity,
                    "title": alert.title,
                    "first_seen_ms": now_ms,
                    "last_seen_ms": now_ms,
                    "last_notified_ms": None,
                    "notify_count": 0,
                    "resolved_at_ms": None,
                    "resolved_notified_ms": None,
                    "recovery_enqueued": False,
                    "delivery_state": alert_outbox.STATE_PENDING,
                    "recovery_delivery_state": None,
                    "firing_sequence": None,
                    "recovery_sequence": None,
                    "last_attempt_ms": None,
                    "message": alert.message,
                }
                entries[key] = entry
                item = self._enqueue(
                    state,
                    alert,
                    "firing",
                    now_ms,
                    {"first_seen_ms": now_ms},
                )
                entry["firing_sequence"] = item.get("sequence")
                continue
            entry.update(
                {
                    "severity": alert.severity,
                    "title": alert.title,
                    "message": alert.message,
                    "last_seen_ms": now_ms,
                }
            )
            last_notified = entry.get("last_notified_ms")
            if last_notified is None:
                pending_exists = alert_outbox.has_unresolved_event(
                    state["pending_notifications"],
                    state["dead_letters"],
                    key,
                    "firing",
                )
                if not pending_exists:
                    entry["delivery_state"] = alert_outbox.STATE_PENDING
                    item = self._enqueue(
                        state,
                        alert,
                        "firing",
                        now_ms,
                        {"first_seen_ms": entry["first_seen_ms"]},
                    )
                    entry["firing_sequence"] = item.get("sequence")
            elif now_ms - _parse_int(last_notified) >= self._renotify_ms(
                alert.severity
            ) and not alert_outbox.has_unresolved_event(
                state["pending_notifications"],
                state["dead_letters"],
                key,
                "firing",
            ):
                entry["delivery_state"] = alert_outbox.STATE_PENDING
                item = self._enqueue(
                    state,
                    alert,
                    "firing",
                    now_ms,
                    {
                        "first_seen_ms": entry["first_seen_ms"],
                        "renotify": True,
                    },
                )
                entry["firing_sequence"] = item.get("sequence")
        for key, entry in entries.items():
            if not isinstance(entry, dict) or not entry.get("active"):
                continue
            if key in effective or key in suppressed_keys:
                continue
            entry["active"] = False
            entry["resolved_at_ms"] = now_ms
            entry["resolved_notified_ms"] = None
            if not entry.get("recovery_enqueued"):
                if alert_outbox.has_unresolved_event(
                    state["pending_notifications"],
                    state["dead_letters"],
                    key,
                    "recovery",
                ):
                    entry["recovery_enqueued"] = True
                    entry["recovery_delivery_state"] = (
                        alert_outbox.STATE_PENDING
                    )
                    continue
                old_alert = Alert(
                    key=key,
                    severity=str(entry.get("severity", "P1")),
                    title=str(entry.get("title", key)),
                    message=(
                        f"recovered: {key} no longer active "
                        f"first_seen_ms={entry.get('first_seen_ms')} "
                        f"resolved_ms={now_ms}"
                    ),
                )
                item = self._enqueue(
                    state,
                    old_alert,
                    "recovery",
                    now_ms,
                    {"first_seen_ms": entry.get("first_seen_ms")},
                )
                entry["recovery_enqueued"] = True
                entry["recovery_sequence"] = item.get("sequence")
                entry["recovery_delivery_state"] = (
                    alert_outbox.STATE_PENDING
                )
                summary["recoveries"].append(key)
        # Prune long-resolved entries to keep state small.
        cutoff = now_ms - 7 * 86_400_000
        for key in list(entries):
            entry = entries[key]
            if (
                isinstance(entry, dict)
                and not entry.get("active")
                and _parse_int(entry.get("resolved_at_ms"), 0) < cutoff
            ):
                del entries[key]

    def run_once(
        self, *, requeue_dead_letters: bool = False
    ) -> dict[str, Any]:
        with alert_outbox.state_lock(self.state_file):
            return self._run_once_locked(
                requeue_dead_letters=requeue_dead_letters
            )

    def _run_once_locked(
        self, *, requeue_dead_letters: bool = False
    ) -> dict[str, Any]:
        started = time.perf_counter()
        self.stats = {
            "network_requests": 0.0,
            "db_query_ms": 0.0,
            "backup_hash_ms": 0.0,
            "backup_hash_bytes": 0.0,
        }
        now_ms = int(self.clock_ms())
        state, state_corrupt = _load_state(self.state_file)
        alert_outbox.normalize_outbox(
            state, "pending_notifications", "dead_letters", now_ms
        )
        summary: dict[str, Any] = {
            "timestamp_ms": now_ms,
            "active": {},
            "suppressed": [],
            "recoveries": [],
            "events": [],
            "delivered": 0,
            "delivery_failures": 0,
            "not_configured": 0,
            "dead_letters": 0,
            "dry_run_pending": 0,
            "pending": 0,
            "requeued_dead_letters": 0,
            "outbox_states": {},
        }
        alerts = self._collect_all(now_ms, state, state_corrupt)
        self._process_alerts(state, alerts, now_ms, summary)
        self._dispatch_pending(
            state,
            now_ms,
            summary,
            requeue_dead_letters=requeue_dead_letters,
        )
        state["last_run_ms"] = now_ms
        state["last_success_ms"] = now_ms
        summary["pending"] = len(state["pending_notifications"])
        summary["dead_letter_total"] = len(state["dead_letters"])
        if not self.config.dry_run:
            _save_state(self.state_file, state)
        try:
            state_bytes = self.state_file.stat().st_size
        except OSError:
            state_bytes = 0
        summary["duration_ms"] = round(
            (time.perf_counter() - started) * 1000.0, 1
        )
        summary["db_query_ms"] = round(self.stats.get("db_query_ms", 0.0), 2)
        summary["network_requests"] = int(
            self.stats.get("network_requests", 0.0)
        )
        summary["backup_hash_ms"] = round(
            self.stats.get("backup_hash_ms", 0.0), 2
        )
        summary["backup_hash_bytes"] = int(
            self.stats.get("backup_hash_bytes", 0.0)
        )
        summary["state_bytes"] = state_bytes
        return summary


def _load_env_file(path: str, env: dict[str, str]) -> None:
    for raw_line in Path(path).read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            raise ConfigError("invalid env file line")
        key, value = line.split("=", 1)
        key = key.strip()
        if key in env:
            continue
        value = value.strip()
        if (
            len(value) >= 2
            and value[0] == value[-1]
            and value[0] in {"'", '"'}
        ):
            value = value[1:-1]
        env[key] = value


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--env-file",
        help="optional KEY=VALUE env file (existing environment wins)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="collect/process in memory without saving state or sending",
    )
    parser.add_argument(
        "--print-summary",
        action="store_true",
        help="print the sanitized run summary as JSON",
    )
    parser.add_argument(
        "--requeue-dead-letters",
        action="store_true",
        help=(
            "safely requeue recoverable dead-letter alert events before "
            "dispatching; existing ordering/idempotency rules still apply"
        ),
    )
    args = parser.parse_args(argv)
    logsafe.install()
    try:
        env = dict(os.environ)
        if args.env_file:
            _load_env_file(args.env_file, env)
        if args.dry_run:
            env["OPS_DRY_RUN"] = "true"
        config = load_config(env)
    except (ConfigError, OSError) as exc:
        print(f"ops monitor configuration error: {exc}", file=sys.stderr)
        return 2
    monitor = OpsMonitor(config)
    try:
        summary = monitor.run_once(
            requeue_dead_letters=args.requeue_dead_letters
        )
    except OSError as exc:
        log.error(
            "ops monitor run failed: %s", type(exc).__name__
        )
        return 1
    if args.print_summary:
        print(json.dumps(summary, ensure_ascii=False, sort_keys=True))
    else:
        log.info(
            "ops monitor run complete active=%s delivered=%s failures=%s pending=%s",
            sorted(summary["active"]),
            summary["delivered"],
            summary["delivery_failures"],
            summary["pending"],
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
