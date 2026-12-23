from __future__ import annotations

import json
import os
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from pocket48_summarizer import alert_notify
from pocket48_summarizer.ops_monitor import (
    Alert,
    OpsConfig,
    OpsMonitor,
    _default_state,
    _save_state,
)

ROOT = Path(__file__).parents[1]
T0 = 1_800_000_000_000
HOOK_PATH = "/open-apis/bot/v2/hook/secret-hook-token-123"


class MockFeishuServer:
    def __init__(self):
        self.status = 200
        self.body: bytes = json.dumps(
            {"code": 0, "msg": "success"}
        ).encode("utf-8")
        self.delay = 0.0
        self.requests: list[dict] = []
        self.lock = threading.Lock()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_POST(self):  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length)
                if outer.delay:
                    time.sleep(outer.delay)
                with outer.lock:
                    outer.requests.append(
                        {
                            "headers": dict(self.headers),
                            "body": raw,
                        }
                    )
                self.send_response(outer.status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(outer.body)))
                self.end_headers()
                if outer.body:
                    self.wfile.write(outer.body)

            def log_message(self, *_args):
                return

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(
            target=self.server.serve_forever, daemon=True
        )
        self.thread.start()
        self.base_url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.url = f"{self.base_url}{HOOK_PATH}"

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def texts(self) -> list[str]:
        with self.lock:
            return [
                json.loads(item["body"])["content"]["text"]
                for item in self.requests
            ]


@pytest.fixture
def feishu_server():
    server = MockFeishuServer()
    try:
        yield server
    finally:
        server.close()


def _payload(**overrides) -> dict:
    payload = {
        "version": 1,
        "event": "firing",
        "key": "api_unavailable",
        "severity": "P0",
        "title": "API 服务异常",
        "message": "health probe failed: reason=timeout status=None",
        "runbook": "deploy/OPERATIONS-RUNBOOK.md#api-unavailable",
        "value": None,
        "threshold": 200,
        "timestamp_ms": T0,
        "owner": "ops-owner-test",
    }
    payload.update(overrides)
    return payload


def assert_safe_error(error: str, *secrets: str) -> None:
    assert error
    for secret in secrets:
        assert secret not in error
    assert "http://" not in error
    assert "https://" not in error


@pytest.mark.parametrize("severity", ["P0", "P1", "P2"])
def test_feishu_message_formats_firing_levels(severity):
    message = alert_notify.build_feishu_message(
        _payload(severity=severity, event="firing", title="API 服务异常")
    )
    assert message["msg_type"] == "text"
    text = message["content"]["text"]
    lines = text.splitlines()
    assert lines[0] == "Pocket48"
    assert "环境：Production" in lines
    assert f"级别：{severity}" in lines
    assert "事件：FIRING" in lines
    assert "标题：API 服务异常" in lines
    assert (
        "详情：health probe failed: reason=timeout status=None" in lines
    )
    expected_time = datetime.fromtimestamp(
        T0 / 1000.0, tz=timezone.utc
    ).strftime("%Y-%m-%d %H:%M:%S UTC")
    assert f"时间：{expected_time}" in lines
    assert "负责人：ops-owner-test" in lines
    assert "告警键：api_unavailable" in lines
    assert "Runbook：deploy/OPERATIONS-RUNBOOK.md#api-unavailable" in lines


def test_feishu_message_recovery_marker_and_chinese_special_chars():
    firing = alert_notify.format_feishu_text(
        _payload(event="firing", title="标题<&>\"'", message="中文内容")
    )
    recovery = alert_notify.format_feishu_text(
        _payload(
            event="recovery",
            title="标题<&>\"'",
            message="中文内容：已恢复\n第二行",
        )
    )
    assert "事件：FIRING" in firing
    assert "事件：RECOVERY" in recovery
    assert "FIRING" not in recovery
    assert "标题：标题<&>\"'" in recovery
    assert "详情：中文内容：已恢复\n第二行" in recovery


def test_feishu_message_truncates_long_content():
    payload = _payload(
        title="标" * 500,
        message="详" * 5000,
        owner="负" * 500,
        environment="环" * 500,
    )
    text = alert_notify.format_feishu_text(payload)
    assert len(text) <= alert_notify.MAX_TEXT_CHARS
    assert alert_notify.TRUNCATION_SUFFIX in text
    detail_line = next(
        line for line in text.splitlines() if line.startswith("详情：")
    )
    assert len(detail_line) <= alert_notify.MAX_DETAIL_CHARS + len("详情：")
    title_line = next(
        line for line in text.splitlines() if line.startswith("标题：")
    )
    assert len(title_line) <= alert_notify.MAX_TITLE_CHARS + len("标题：")


def test_feishu_message_sanitizes_sensitive_information():
    webhook = f"https://open.feishu.cn{HOOK_PATH}?sign=abc"
    token = "receiver-bearer-secret-token"
    payload = _payload(
        title=f"key {webhook}",
        message=(
            "Authorization: Bearer supersecrettoken password=hunter2 "
            "token=plain-token-value "
            f"hook {HOOK_PATH}"
        ),
        owner=f"owner {token}",
        key="api_unavailable",
    )
    message = alert_notify.build_feishu_message(
        payload, secrets=(webhook, token)
    )
    encoded = json.dumps(message, ensure_ascii=False)
    for secret in (
        webhook,
        HOOK_PATH,
        "secret-hook-token-123",
        "sign=abc",
        "supersecrettoken",
        "hunter2",
        "plain-token-value",
        token,
    ):
        assert secret not in encoded
    assert "[REDACTED]" in message["content"]["text"]


def test_redact_sensitive_text_handles_prefixed_env_variables():
    text = "\n".join(
        [
            "OPS_ALERT_WEBHOOK_TOKEN=webhook-token-secret",
            "OPS_ALERT_WEBHOOK_URL=https://open.feishu.cn/open-apis/bot/v2/hook/hook-secret-id",
            "OPS_EXTERNAL_WATCHDOG_TOKEN=watchdog-secret",
            "OPS_METRICS_TOKEN=metrics-secret",
            "password=hunter2",
            "token='plain-token-value'",
            'password="quoted-secret"',
            "OPS_ALERT_OWNER=billjyc",
        ]
    )
    redacted = alert_notify.redact_sensitive_text(text)
    for secret in (
        "webhook-token-secret",
        "hook-secret-id",
        "watchdog-secret",
        "metrics-secret",
        "hunter2",
        "plain-token-value",
        "quoted-secret",
    ):
        assert secret not in redacted
    for expected in (
        "OPS_ALERT_WEBHOOK_TOKEN=[REDACTED]",
        "OPS_ALERT_WEBHOOK_URL=[REDACTED]",
        "OPS_EXTERNAL_WATCHDOG_TOKEN=[REDACTED]",
        "OPS_METRICS_TOKEN=[REDACTED]",
        "password=[REDACTED]",
        "token=[REDACTED]",
    ):
        assert expected in redacted
    assert "OPS_ALERT_OWNER=billjyc" in redacted

    message = alert_notify.format_feishu_text(_payload(message=text))
    for secret in (
        "webhook-token-secret",
        "hook-secret-id",
        "watchdog-secret",
        "metrics-secret",
        "hunter2",
        "plain-token-value",
        "quoted-secret",
    ):
        assert secret not in message


@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        (200, b'{"code":0,"msg":"success"}', (True, "")),
        (200, b'{"code":19021,"msg":"invalid"}', (False, "feishu_code_19021")),
        (400, b'{"code":0}', (False, "http_status_400")),
        (500, b'{"code":0}', (False, "http_status_500")),
        (200, b"not-json", (False, "invalid_json")),
        (200, b"", (False, "empty_response")),
        (200, b'{"msg":"success"}', (False, "invalid_response")),
        (200, b'{"code":"0"}', (False, "invalid_response")),
    ],
)
def test_send_feishu_alert_verifies_business_response(
    feishu_server, status, body, expected
):
    feishu_server.status = status
    feishu_server.body = body
    result = alert_notify.send_feishu_alert(
        feishu_server.url, _payload(), 2.0
    )
    assert result == expected
    if result[1]:
        assert_safe_error(
            result[1], feishu_server.url, "secret-hook-token-123"
        )


def test_send_feishu_alert_timeout(feishu_server):
    feishu_server.delay = 0.5
    result = alert_notify.send_feishu_alert(
        feishu_server.url, _payload(), 0.1
    )
    assert result == (False, "timeout")
    assert_safe_error(result[1], feishu_server.url, "secret-hook-token-123")


def test_send_feishu_alert_tls_error(monkeypatch):
    def raise_tls(*_args, **_kwargs):
        raise urllib.error.URLError(ssl.SSLError("certificate verify failed"))

    monkeypatch.setattr(alert_notify.urllib.request, "urlopen", raise_tls)
    result = alert_notify.send_feishu_alert(
        "https://open.feishu.cn" + HOOK_PATH, _payload(), 1.0
    )
    assert result == (False, "tls_error")
    assert_safe_error(result[1], HOOK_PATH, "secret-hook-token-123")


def test_send_feishu_alert_connection_error():
    with ThreadingHTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler) as dummy:
        port = dummy.server_address[1]
    result = alert_notify.send_feishu_alert(
        f"http://127.0.0.1:{port}{HOOK_PATH}", _payload(), 0.5
    )
    assert result[0] is False
    assert result[1] in {"connection_error", "timeout"}


def test_send_feishu_alert_request_shape_and_optional_header(feishu_server):
    ok, error = alert_notify.send_feishu_alert(
        feishu_server.url, _payload(), 2.0, token=""
    )
    assert (ok, error) == (True, "")
    request = feishu_server.requests[-1]
    headers = {key.lower(): value for key, value in request["headers"].items()}
    assert "authorization" not in headers
    assert headers["content-type"] == "application/json"
    body = json.loads(request["body"])
    assert body["msg_type"] == "text"
    assert "Pocket48" in body["content"]["text"]

    ok, error = alert_notify.send_feishu_alert(
        feishu_server.url, _payload(), 2.0, token="configured-token"
    )
    assert (ok, error) == (True, "")
    headers = {
        key.lower(): value
        for key, value in feishu_server.requests[-1]["headers"].items()
    }
    assert headers["authorization"] == "Bearer configured-token"


def test_send_feishu_alert_missing_webhook_url_is_sanitized():
    assert alert_notify.send_feishu_alert("", _payload(), 1.0) == (
        False,
        "webhook_not_configured",
    )


def make_monitor(
    tmp_path: Path, server: MockFeishuServer, **overrides
) -> OpsMonitor:
    config = OpsConfig(
        state_dir=str(tmp_path / "state"),
        webhook_url=server.url,
        webhook_header="Authorization",
        webhook_token="",
        alert_owner="ops-owner-test",
        alert_timeout_seconds=1.0,
        alert_max_attempts=2,
        alert_retry_base_seconds=60,
        alert_retry_max_seconds=900,
        renotify_p0_minutes=15,
        renotify_p1_minutes=60,
        renotify_p2_minutes=240,
        maintenance_file=str(tmp_path / "maintenance"),
        dry_run=overrides.pop("dry_run", False),
    )
    for key, value in overrides.items():
        setattr(config, key, value)
    return OpsMonitor(config, clock_ms=lambda: now_ms[0])


now_ms = [T0]


def _set_collected(monitor: OpsMonitor, alerts: list[Alert]) -> None:
    monitor._collect_all = lambda *_args: list(alerts)


def test_ops_monitor_feishu_firing_renotify_and_recovery(
    feishu_server, tmp_path
):
    now_ms[0] = T0
    monitor = make_monitor(tmp_path, feishu_server)
    alert = Alert(
        key="api_unavailable",
        severity="P0",
        title="API 服务异常",
        message="health probe failed: reason=timeout",
    )
    _set_collected(monitor, [alert])
    summary = monitor.run_once()
    assert summary["delivered"] == 1
    assert len(feishu_server.texts()) == 1
    text = feishu_server.texts()[-1]
    assert "事件：FIRING" in text
    assert "级别：P0" in text
    assert "告警键：api_unavailable" in text
    assert "负责人：ops-owner-test" in text
    assert "secret-hook-token-123" not in text

    now_ms[0] = T0 + 60_000
    summary = monitor.run_once()
    assert summary["delivered"] == 0
    assert len(feishu_server.texts()) == 1

    now_ms[0] = T0 + 15 * 60_000
    summary = monitor.run_once()
    assert summary["delivered"] == 1
    assert "事件：FIRING" in feishu_server.texts()[-1]
    assert len(feishu_server.texts()) == 2

    _set_collected(monitor, [])
    now_ms[0] = T0 + 16 * 60_000
    summary = monitor.run_once()
    assert summary["delivered"] == 1
    assert summary["recoveries"] == ["api_unavailable"]
    assert "事件：RECOVERY" in feishu_server.texts()[-1]
    assert "FIRING" not in feishu_server.texts()[-1]


def test_ops_monitor_feishu_business_error_retries_and_dead_letter(
    feishu_server, tmp_path
):
    now_ms[0] = T0
    feishu_server.body = json.dumps(
        {"code": 19001, "msg": "param invalid"}
    ).encode("utf-8")
    monitor = make_monitor(tmp_path, feishu_server)
    alert = Alert(
        key="api_unavailable",
        severity="P1",
        title="API 服务异常",
        message="reason=timeout",
    )
    _set_collected(monitor, [alert])
    summary = monitor.run_once()
    assert summary["delivery_failures"] == 1
    assert summary["pending"] == 1
    state = json.loads(
        (Path(tmp_path) / "state" / "state.json").read_text(encoding="utf-8")
    )
    item = state["pending_notifications"][0]
    assert item["attempts"] == 1
    assert item["last_error"] == "feishu_code_19001"
    assert "secret-hook-token-123" not in json.dumps(state)

    feishu_server.body = json.dumps({"code": 0}).encode("utf-8")
    now_ms[0] = T0 + 60_000
    summary = monitor.run_once()
    assert summary["delivered"] == 1
    assert summary["pending"] == 0

    # New state: always failing Feishu code exhausts attempts -> dead letter.
    state_dir = Path(tmp_path) / "state2"
    now_ms[0] = T0
    feishu_server.body = json.dumps({"code": 19001}).encode("utf-8")
    monitor = make_monitor(
        tmp_path, feishu_server, state_dir=str(state_dir)
    )
    alert_message = "reason=timeout"
    _set_collected(
        monitor,
        [
            Alert(
                key="api_unavailable",
                severity="P1",
                title="API 服务异常",
                message=alert_message,
            )
        ],
    )
    monitor.run_once()
    now_ms[0] = T0 + 60_000
    summary = monitor.run_once()
    assert summary["dead_letters"] == 1
    state = json.loads(
        (state_dir / "state.json").read_text(encoding="utf-8")
    )
    assert state["pending_notifications"] == []
    assert state["dead_letters"][0]["key"] == "api_unavailable"
    assert state["dead_letters"][0]["last_error"] == "feishu_code_19001"


def test_ops_monitor_delivers_legacy_pending_state_payload(
    feishu_server, tmp_path
):
    now_ms[0] = T0
    state_dir = tmp_path / "state"
    state = _default_state()
    state["alerts"]["api_unavailable"] = {
        "active": True,
        "severity": "P0",
        "title": "API 服务异常",
        "message": "legacy pending",
        "first_seen_ms": T0,
        "last_seen_ms": T0,
        "last_notified_ms": None,
        "notify_count": 0,
        "recovery_enqueued": False,
    }
    legacy_payload = {
        "version": 1,
        "event": "firing",
        "key": "api_unavailable",
        "severity": "P0",
        "title": "API 服务异常",
        "message": "legacy pending payload",
        "runbook": "deploy/OPERATIONS-RUNBOOK.md#api-unavailable",
        "value": None,
        "threshold": 200,
        "timestamp_ms": T0,
        "owner": "ops-owner-test",
    }
    state["pending_notifications"].append(
        {
            "key": "api_unavailable",
            "event": "firing",
            "first_seen_ms": T0,
            "payload": legacy_payload,
            "attempts": 0,
            "created_ms": T0,
            "next_attempt_ms": T0,
            "last_error": "",
        }
    )
    _save_state(state_dir / "state.json", state)
    monitor = make_monitor(tmp_path, feishu_server)
    _set_collected(
        monitor,
        [
            Alert(
                key="api_unavailable",
                severity="P0",
                title="API 服务异常",
                message="legacy pending",
            )
        ],
    )
    summary = monitor.run_once()
    assert summary["delivered"] == 1
    text = feishu_server.texts()[-1]
    assert "事件：FIRING" in text
    assert "详情：legacy pending payload" in text


def run_deadman(env_overrides: dict[str, str]) -> tuple[dict, str]:
    env = {**os.environ, **env_overrides}
    result = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts" / "ops_deadman.py"),
            "--print-summary",
        ],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout), result.stderr


def test_deadman_feishu_firing_recovery_and_dedup(
    feishu_server, tmp_path
):
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    monitor_state = state_dir / "state.json"
    now_real = time.time_ns() // 1_000_000
    monitor_state.write_text(
        json.dumps({"last_success_ms": now_real - 1_000_000}),
        encoding="utf-8",
    )
    env = {
        "OPS_STATE_DIR": str(state_dir),
        "OPS_MONITOR_STATE_FILE": str(monitor_state),
        "OPS_DEADMAN_STATE_FILE": str(state_dir / "deadman.json"),
        "OPS_MONITOR_STALE_SECONDS": "300",
        "OPS_ALERT_WEBHOOK_URL": feishu_server.url,
        "OPS_ALERT_WEBHOOK_TOKEN": "",
        "OPS_ALERT_OWNER": "ops-owner-test",
        "OPS_DEADMAN_MAX_ATTEMPTS": "2",
        "OPS_DEADMAN_RETRY_BASE_SECONDS": "0",
    }
    summary, stderr = run_deadman(env)
    assert summary["stale"] is True
    assert summary["delivered"] == 1
    assert "事件：FIRING" in feishu_server.texts()[-1]
    assert "告警键：monitor_stopped" in feishu_server.texts()[-1]
    assert "secret-hook-token-123" not in stderr

    second, _ = run_deadman(env)
    assert second["delivered"] == 0
    assert len(feishu_server.texts()) == 1

    monitor_state.write_text(
        json.dumps({"last_success_ms": time.time_ns() // 1_000_000}),
        encoding="utf-8",
    )
    third, _ = run_deadman(env)
    assert third["stale"] is False
    assert third["delivered"] == 1
    assert "事件：RECOVERY" in feishu_server.texts()[-1]
    assert "FIRING" not in feishu_server.texts()[-1]


def test_deadman_feishu_failure_retry_and_dead_letter(
    feishu_server, tmp_path
):
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    monitor_state = state_dir / "state.json"
    feishu_server.body = json.dumps(
        {"code": 19001, "msg": "param invalid"}
    ).encode("utf-8")
    env = {
        "OPS_STATE_DIR": str(state_dir),
        "OPS_MONITOR_STATE_FILE": str(monitor_state),
        "OPS_DEADMAN_STATE_FILE": str(state_dir / "deadman.json"),
        "OPS_MONITOR_STALE_SECONDS": "300",
        "OPS_ALERT_WEBHOOK_URL": feishu_server.url,
        "OPS_ALERT_WEBHOOK_TOKEN": "receiver-secret-token",
        "OPS_DEADMAN_MAX_ATTEMPTS": "2",
        "OPS_DEADMAN_RETRY_BASE_SECONDS": "0",
    }
    summary, _ = run_deadman(env)
    assert summary["delivered"] == 0
    assert summary["pending"] == 1
    state = json.loads(
        (state_dir / "deadman.json").read_text(encoding="utf-8")
    )
    assert state["pending"][0]["attempts"] == 1
    assert state["pending"][0]["last_error"] == "feishu_code_19001"
    assert "secret-hook-token-123" not in json.dumps(state)
    assert "receiver-secret-token" not in json.dumps(state)

    feishu_server.body = json.dumps({"code": 0}).encode("utf-8")
    summary, _ = run_deadman(env)
    assert summary["delivered"] == 1
    assert summary["pending"] == 0

    # Fresh state with persistent Feishu business failure -> dead letter.
    deadman_state = state_dir / "deadman2.json"
    feishu_server.body = json.dumps({"code": 19001}).encode("utf-8")
    env2 = {**env, "OPS_DEADMAN_STATE_FILE": str(deadman_state)}
    run_deadman(env2)
    summary, _ = run_deadman(env2)
    assert summary["dead_letters"] == 1
    assert summary["pending"] == 0
    state = json.loads(deadman_state.read_text(encoding="utf-8"))
    assert state["dead_letters"][0]["key"] == "monitor_stopped"
    assert state["dead_letters"][0]["last_error"] == "feishu_code_19001"


def test_deadman_runs_independently_when_monitor_state_missing(
    feishu_server, tmp_path
):
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    env = {
        "OPS_STATE_DIR": str(state_dir),
        "OPS_MONITOR_STATE_FILE": str(state_dir / "missing-state.json"),
        "OPS_DEADMAN_STATE_FILE": str(state_dir / "deadman.json"),
        "OPS_ALERT_WEBHOOK_URL": feishu_server.url,
        "OPS_ALERT_WEBHOOK_TOKEN": "",
    }
    summary, _ = run_deadman(env)
    assert summary["stale"] is True
    assert summary["reason"] == "monitor_state_missing"
    assert summary["delivered"] == 1
    assert "Pocket48" in feishu_server.texts()[-1]


def test_deadman_reports_missing_webhook_without_secrets(tmp_path):
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    env = {
        "OPS_STATE_DIR": str(state_dir),
        "OPS_MONITOR_STATE_FILE": str(state_dir / "missing-state.json"),
        "OPS_DEADMAN_STATE_FILE": str(state_dir / "deadman.json"),
        "OPS_ALERT_WEBHOOK_URL": "",
        "OPS_ALERT_WEBHOOK_TOKEN": "",
    }
    summary, stderr = run_deadman(env)
    assert summary["delivered"] == 0
    assert summary["not_configured"] == 1
    assert summary["pending"] == 1
    assert "OPS_ALERT_WEBHOOK_URL_missing" in stderr
