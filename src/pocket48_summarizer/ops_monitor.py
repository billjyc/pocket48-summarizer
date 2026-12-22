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

from . import logsafe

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
    active_slot_file: str = "/var/lib/pocket48-summarizer/deploy/active-slot"
    slots_dir: str = "/opt/pocket48-summarizer-slots"
    http_timeout_seconds: float = 5.0
    connect_check_timeout_seconds: float = 4.0
    api_latency_threshold_ms: float = 2000.0
    api_5xx_threshold_ratio: float = 0.05
    api_4xx_threshold_ratio: float = 0.25
    api_window_seconds: int = 300
    api_min_requests: int = 20
    worker_unit: str = "pocket48-worker.service"
    worker_expected: bool = True
    maintenance_dir: str = "/run/pocket48-summarizer"
    maintenance_file: str = ""
    worker_ready_file: str = "/run/pocket48-summarizer/worker-ready"
    worker_heartbeat_file: str = (
        "/run/pocket48-summarizer/worker-heartbeat"
    )
    mobile_worker_ready_file: str = (
        "/run/pocket48-summarizer/mobile-worker-ready"
    )
    mobile_worker_heartbeat_file: str = (
        "/run/pocket48-summarizer/mobile-worker-heartbeat"
    )
    worker_heartbeat_stale_seconds: int = 120
    systemctl_bin: str = "systemctl"
    database_path: str = "/var/lib/pocket48-summarizer/pocket48.sqlite3"
    backup_dir: str = "/var/backups/pocket48-summarizer"
    backup_max_age_hours: float = 26.0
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
    state_dir: str = "/var/lib/pocket48-summarizer/ops-monitor"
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
    maintenance_suppress_keys: tuple[str, ...] = (
        "worker_unhealthy",
        "worker_heartbeat_stale",
        "queue_backlog",
    )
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


def load_config(env: dict[str, str] | None = None) -> OpsConfig:
    env = dict(os.environ if env is None else env)
    config = OpsConfig(
        health_url=env.get(
            "OPS_HEALTH_URL", "https://api.snh48stats.top/healthz"
        ),
        metrics_url=env.get(
            "OPS_METRICS_URL", "https://api.snh48stats.top/metrics"
        ),
        metrics_token=env.get("OPS_METRICS_TOKEN", ""),
        expected_release=env.get("OPS_EXPECTED_RELEASE", ""),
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
        worker_unit=env.get("OPS_WORKER_UNIT", "pocket48-worker.service"),
        worker_expected=_env_bool(env, "OPS_WORKER_EXPECTED", True),
        maintenance_dir=env.get(
            "OPS_MAINTENANCE_DIR", "/run/pocket48-summarizer"
        ),
        maintenance_file=env.get(
            "OPS_MAINTENANCE_FILE",
            "/run/pocket48-summarizer/ops-maintenance",
        ),
        worker_ready_file=env.get(
            "OPS_WORKER_READY_FILE",
            "/run/pocket48-summarizer/worker-ready",
        ),
        worker_heartbeat_file=env.get(
            "OPS_WORKER_HEARTBEAT_FILE",
            "/run/pocket48-summarizer/worker-heartbeat",
        ),
        mobile_worker_ready_file=env.get(
            "OPS_MOBILE_WORKER_READY_FILE",
            "/run/pocket48-summarizer/mobile-worker-ready",
        ),
        mobile_worker_heartbeat_file=env.get(
            "OPS_MOBILE_WORKER_HEARTBEAT_FILE",
            "/run/pocket48-summarizer/mobile-worker-heartbeat",
        ),
        worker_heartbeat_stale_seconds=_env_int(
            env, "OPS_WORKER_HEARTBEAT_STALE_SECONDS", 120
        ),
        systemctl_bin=env.get("OPS_SYSTEMCTL_BIN", "systemctl"),
        database_path=env.get(
            "OPS_DATABASE_PATH",
            "/var/lib/pocket48-summarizer/pocket48.sqlite3",
        ),
        backup_dir=env.get(
            "OPS_BACKUP_DIR", "/var/backups/pocket48-summarizer"
        ),
        backup_max_age_hours=_env_float(
            env, "OPS_BACKUP_MAX_AGE_HOURS", 26.0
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
        state_dir=env.get(
            "OPS_STATE_DIR", "/var/lib/pocket48-summarizer/ops-monitor"
        ),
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

    # ------------------------------------------------------------------
    # HTTP helpers
    # ------------------------------------------------------------------
    def _http_get(
        self, url: str, timeout: float, headers: dict[str, str] | None = None
    ) -> ProbeResult:
        if not url:
            return ProbeResult(False, None, "not_configured", b"", 0.0)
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
        body = json.dumps(
            payload, ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "User-Agent": "pocket48-ops-monitor/1",
        }
        if config.webhook_token:
            header = config.webhook_header or "Authorization"
            token = config.webhook_token
            if header.lower() == "authorization" and not token.lower().startswith(
                "bearer "
            ):
                token = f"Bearer {token}"
            headers[header] = token
        request = urllib.request.Request(
            config.webhook_url,
            data=body,
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(
                request, timeout=config.alert_timeout_seconds
            ) as response:
                with contextlib.suppress(Exception):
                    response.read(512)
                if 200 <= int(response.status) < 300:
                    return True, ""
                return False, f"http_status_{int(response.status)}"
        except urllib.error.HTTPError as exc:
            code = int(exc.code)
            with contextlib.suppress(Exception):
                exc.close()
            return False, f"http_status_{code}"
        except urllib.error.URLError as exc:
            lowered = str(exc.reason).lower()
            if isinstance(exc.reason, ssl.SSLError) or "certificate" in lowered:
                return False, "tls_error"
            if isinstance(exc.reason, TimeoutError) or "timed out" in lowered:
                return False, "timeout"
            return False, "connection_error"
        except TimeoutError:
            return False, "timeout"
        except OSError:
            return False, "connection_error"

    # ------------------------------------------------------------------
    # Signal collection
    # ------------------------------------------------------------------
    def _expected_release(self) -> str:
        if self.config.expected_release:
            return self.config.expected_release
        try:
            active_slot = Path(
                self.config.active_slot_file
            ).read_text(encoding="utf-8").strip()
            if not active_slot:
                return ""
            target = Path(self.config.slots_dir) / active_slot
            resolved = target.resolve(strict=True)
            return resolved.name
        except OSError:
            return ""

    def _collect_api_alerts(self, now_ms: int) -> list[Alert]:
        config = self.config
        alerts: list[Alert] = []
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

    def _systemd_state(self) -> str | None:
        binary = self.config.systemctl_bin
        resolved = binary if os.path.sep in binary else shutil.which(binary)
        if not resolved or not Path(resolved).exists():
            return None
        try:
            result = subprocess.run(
                [
                    resolved,
                    "show",
                    "-p",
                    "ActiveState",
                    "--value",
                    self.config.worker_unit,
                ],
                capture_output=True,
                text=True,
                timeout=self.config.connect_check_timeout_seconds,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        if result.returncode != 0:
            return None
        value = result.stdout.strip().lower()
        if value in {"active", "inactive", "failed", "activating", "deactivating", "reloading"}:
            return value
        return None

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
        if service_state == "activating":
            return []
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
        if ratio >= config.budget_usage_threshold_ratio:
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

    def _collect_backup_alerts(self, now_ms: int) -> list[Alert]:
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
        age_hours: float | None = None
        if marker.exists():
            try:
                metadata = json.loads(marker.read_text(encoding="utf-8"))
                if not isinstance(metadata, dict):
                    raise ValueError("invalid marker")
                finished_ms = _parse_int(metadata.get("finished_ms"), 0)
                filename = metadata.get("filename")
                size_bytes = _parse_int(metadata.get("size_bytes"), 0)
                integrity = metadata.get("integrity")
                if (
                    finished_ms <= 0
                    or not isinstance(filename, str)
                    or not filename.startswith("pocket48-")
                    or not filename.endswith(".sqlite3")
                    or integrity != "ok"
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
                age_hours = max(0.0, (now_ms - finished_ms) / 3_600_000)
            except (OSError, ValueError, json.JSONDecodeError, TypeError):
                return [
                    Alert(
                        key="backup_invalid",
                        severity="P1",
                        title="最近备份标记无效",
                        message="backup invalid: reason=invalid_marker",
                        value="invalid_marker",
                        threshold="valid marker",
                    )
                ]
        else:
            candidates = sorted(
                backup_dir.glob("pocket48-*.sqlite3"),
                key=lambda item: item.stat().st_mtime,
            )
            if not candidates:
                return [
                    Alert(
                        key="backup_stale",
                        severity="P1",
                        title="未找到数据库备份",
                        message="backup check failed: reason=backup_missing",
                        value="backup_missing",
                        threshold=config.backup_max_age_hours,
                    )
                ]
            newest = candidates[-1]
            try:
                stat = newest.stat()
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
            if stat.st_size <= 0:
                return [
                    Alert(
                        key="backup_invalid",
                        severity="P1",
                        title="最近备份文件为空",
                        message="backup invalid: reason=empty",
                        value=0,
                        threshold="non-empty",
                    )
                ]
            age_hours = max(0.0, (now_ms / 1000 - stat.st_mtime) / 3600)
        if age_hours is not None and age_hours > config.backup_max_age_hours:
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
        alerts.extend(self._collect_api_alerts(now_ms))
        alerts.extend(self._collect_metrics_alerts(now_ms, state))
        alerts.extend(self._collect_worker_alerts(now_ms))
        alerts.extend(self._collect_database_alerts(now_ms))
        alerts.extend(self._collect_disk_alerts())
        alerts.extend(self._collect_backup_alerts(now_ms))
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
                and item.get("first_seen_ms") == first_seen_ms
                and bool(item_payload.get("renotify", False)) == renotify
            ):
                return item
        item = {
            "key": alert.key,
            "event": event,
            "first_seen_ms": first_seen_ms,
            "payload": self._payload(alert, event, now_ms, details),
            "attempts": 0,
            "created_ms": now_ms,
            "next_attempt_ms": now_ms,
            "last_error": "",
        }
        pending.append(item)
        return item

    def _dispatch_pending(
        self,
        state: dict[str, Any],
        now_ms: int,
        summary: dict[str, Any],
    ) -> None:
        config = self.config
        remaining: list[dict[str, Any]] = []
        dead_letters: list[dict[str, Any]] = state["dead_letters"]
        for item in state["pending_notifications"]:
            if _parse_int(item.get("next_attempt_ms")) > now_ms:
                remaining.append(item)
                continue
            payload = item["payload"]
            if not config.webhook_url:
                log.warning(
                    "ALERT not_configured key=%s event=%s severity=%s",
                    item.get("key"),
                    item.get("event"),
                    payload.get("severity"),
                )
                self._mark_delivered(
                    state, item, now_ms, delivered=False
                )
                summary["not_configured"] += 1
                continue
            if config.dry_run:
                remaining.append(item)
                summary["dry_run_pending"] += 1
                continue
            delivered, error = self._sender(payload)
            if delivered:
                self._mark_delivered(
                    state, item, now_ms, delivered=True, summary=summary
                )
                continue
            attempts = _parse_int(item.get("attempts")) + 1
            item["attempts"] = attempts
            item["last_error"] = error
            item["last_attempt_ms"] = now_ms
            summary["delivery_failures"] += 1
            log.warning(
                "ALERT delivery failed key=%s event=%s attempt=%s error=%s",
                item.get("key"),
                item.get("event"),
                attempts,
                error,
            )
            if attempts >= config.alert_max_attempts:
                dead = {
                    "key": item.get("key"),
                    "event": item.get("event"),
                    "severity": payload.get("severity"),
                    "first_seen_ms": item.get("first_seen_ms"),
                    "attempts": attempts,
                    "last_error": error,
                    "failed_at_ms": now_ms,
                }
                dead_letters.append(dead)
                if len(dead_letters) > 50:
                    del dead_letters[:-50]
                entry = state["alerts"].get(item.get("key"))
                if entry is not None and item.get("event") == "firing":
                    entry["last_notified_ms"] = now_ms
                    entry["last_delivery"] = "dead_letter"
                summary["dead_letters"] += 1
                continue
            delay = min(
                config.alert_retry_max_seconds,
                config.alert_retry_base_seconds * (2 ** (attempts - 1)),
            )
            item["next_attempt_ms"] = now_ms + delay * 1000
            remaining.append(item)
        state["pending_notifications"] = remaining

    def _mark_delivered(
        self,
        state: dict[str, Any],
        item: dict[str, Any],
        now_ms: int,
        *,
        delivered: bool,
        summary: dict[str, Any] | None = None,
    ) -> None:
        entry = state["alerts"].get(item.get("key"))
        if entry is not None:
            if item.get("event") == "recovery":
                entry["resolved_notified_ms"] = now_ms
                entry["last_delivery"] = (
                    "delivered" if delivered else "not_configured"
                )
            else:
                entry["last_notified_ms"] = now_ms
                entry["notify_count"] = (
                    _parse_int(entry.get("notify_count")) + 1
                )
                entry["last_delivery"] = (
                    "delivered" if delivered else "not_configured"
                )
        if summary is not None and delivered:
            summary["delivered"] += 1
            if summary.get("events") is not None:
                summary["events"].append(
                    {
                        "key": item.get("key"),
                        "event": item.get("event"),
                        "severity": item["payload"].get("severity"),
                    }
                )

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
                    "message": alert.message,
                }
                entries[key] = entry
                self._enqueue(
                    state,
                    alert,
                    "firing",
                    now_ms,
                    {"first_seen_ms": now_ms},
                )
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
                pending_exists = any(
                    item.get("key") == key and item.get("event") == "firing"
                    for item in state["pending_notifications"]
                )
                if not pending_exists:
                    self._enqueue(
                        state,
                        alert,
                        "firing",
                        now_ms,
                        {"first_seen_ms": entry["first_seen_ms"]},
                    )
            elif now_ms - _parse_int(last_notified) >= self._renotify_ms(
                alert.severity
            ):
                self._enqueue(
                    state,
                    alert,
                    "firing",
                    now_ms,
                    {
                        "first_seen_ms": entry["first_seen_ms"],
                        "renotify": True,
                    },
                )
        for key, entry in entries.items():
            if not isinstance(entry, dict) or not entry.get("active"):
                continue
            if key in effective or key in suppressed_keys:
                continue
            entry["active"] = False
            entry["resolved_at_ms"] = now_ms
            entry["resolved_notified_ms"] = None
            if not entry.get("recovery_enqueued"):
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
                self._enqueue(
                    state,
                    old_alert,
                    "recovery",
                    now_ms,
                    {"first_seen_ms": entry.get("first_seen_ms")},
                )
                entry["recovery_enqueued"] = True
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

    def run_once(self) -> dict[str, Any]:
        now_ms = int(self.clock_ms())
        state, state_corrupt = _load_state(self.state_file)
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
        }
        alerts = self._collect_all(now_ms, state, state_corrupt)
        self._process_alerts(state, alerts, now_ms, summary)
        self._dispatch_pending(state, now_ms, summary)
        state["last_run_ms"] = now_ms
        state["last_success_ms"] = now_ms
        summary["pending"] = len(state["pending_notifications"])
        summary["dead_letter_total"] = len(state["dead_letters"])
        if not self.config.dry_run:
            _save_state(self.state_file, state)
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
        summary = monitor.run_once()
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
