"""Shared Feishu alert transport for the ops monitor and dead-man check.

Converts the internal alert payload into a Feishu custom-bot ``text`` message,
verifies the Feishu business response (HTTP 2xx, valid JSON, ``code == 0``)
and keeps webhook URLs and credentials out of messages, errors and logs.
"""

from __future__ import annotations

import contextlib
import json
import re
import ssl
import urllib.error
import urllib.request
from datetime import datetime, timezone
from typing import Any, Iterable

from . import logsafe

FEISHU_MSG_TYPE = "text"
MAX_TITLE_CHARS = 200
MAX_DETAIL_CHARS = 1200
MAX_ENVIRONMENT_CHARS = 60
MAX_OWNER_CHARS = 120
MAX_TEXT_CHARS = 3000
MAX_RESPONSE_BYTES = 64 * 1024
TRUNCATION_SUFFIX = "…（已截断）"

_FEISHU_HOOK_URL = re.compile(
    r"https?://[^\s\"'<>]*/open-apis/bot/v2/hook/[^\s\"'<>]+", re.IGNORECASE
)
_HOOK_PATH = re.compile(
    r"(?i)(open-apis/bot/v2/hook/)[A-Za-z0-9._-]+"
)
_GENERIC_SECRET_ASSIGNMENT = re.compile(
    r"(?i)(\b[A-Z0-9_]*(?:webhook(?:_url|_token)?|token|passwd|password|pwd)\b"
    r"\s*[:=]\s*)(?:\"[^\"]*\"|'[^']*'|[^\s,;\"']+)"
)


def _sanitize_text(value: Any, secrets: Iterable[str] = ()) -> str:
    text = "" if value is None else str(value)
    for secret in secrets:
        if secret:
            text = text.replace(secret, logsafe.MASK)
    text = logsafe.scrub(text)
    text = _FEISHU_HOOK_URL.sub(logsafe.MASK, text)
    text = _HOOK_PATH.sub(r"\1" + logsafe.MASK, text)
    text = _GENERIC_SECRET_ASSIGNMENT.sub(
        lambda match: match.group(1) + logsafe.MASK, text
    )
    return text.strip()


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    if limit <= len(TRUNCATION_SUFFIX):
        return TRUNCATION_SUFFIX[:limit]
    return text[: limit - len(TRUNCATION_SUFFIX)] + TRUNCATION_SUFFIX


def redact_sensitive_text(text: str, secrets: Iterable[str] = ()) -> str:
    """Redact credentials, webhook URLs and hook paths from arbitrary text."""

    return _sanitize_text(text, secrets)


def _format_timestamp(value: Any) -> str:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return "unknown"
    try:
        moment = datetime.fromtimestamp(float(value) / 1000.0, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return "unknown"
    return moment.strftime("%Y-%m-%d %H:%M:%S UTC")


def _event_label(event: Any) -> str:
    raw = str(event or "").strip().lower()
    if raw == "firing":
        return "FIRING"
    if raw == "recovery":
        return "RECOVERY"
    return raw.upper() or "UNKNOWN"


def format_feishu_text(
    payload: dict[str, Any], secrets: Iterable[str] = ()
) -> str:
    """Render an internal alert payload as Feishu plain text."""

    severity = _truncate(
        _sanitize_text(payload.get("severity") or "P1", secrets).upper(), 16
    )
    environment = _truncate(
        _sanitize_text(payload.get("environment") or "Production", secrets),
        MAX_ENVIRONMENT_CHARS,
    )
    title = _truncate(
        _sanitize_text(payload.get("title") or "", secrets), MAX_TITLE_CHARS
    )
    detail_value = payload.get("message")
    if detail_value is None:
        detail_value = payload.get("detail")
    detail = _truncate(
        _sanitize_text(detail_value or "", secrets), MAX_DETAIL_CHARS
    )
    owner = _truncate(
        _sanitize_text(payload.get("owner") or "unassigned", secrets),
        MAX_OWNER_CHARS,
    )
    event_label = _truncate(
        _sanitize_text(_event_label(payload.get("event")), secrets), 32
    )
    lines = [
        "Pocket48",
        f"环境：{environment}",
        f"级别：{severity}",
        f"事件：{event_label}",
        f"标题：{title}",
        f"详情：{detail}",
        f"时间：{_format_timestamp(payload.get('timestamp_ms'))}",
        f"负责人：{owner}",
    ]
    key = _sanitize_text(payload.get("key") or "", secrets)
    if key:
        lines.append(f"告警键：{_truncate(key, 120)}")
    event_id = _sanitize_text(payload.get("event_id") or "", secrets)
    if event_id:
        lines.append(f"事件ID：{_truncate(event_id, 160)}")
    runbook = _sanitize_text(payload.get("runbook") or "", secrets)
    if runbook:
        lines.append(f"Runbook：{_truncate(runbook, 200)}")
    return _truncate("\n".join(lines), MAX_TEXT_CHARS)


def build_feishu_message(
    payload: dict[str, Any], secrets: Iterable[str] = ()
) -> dict[str, Any]:
    """Build a Feishu custom-bot text message body."""

    return {
        "msg_type": FEISHU_MSG_TYPE,
        "content": {"text": format_feishu_text(payload, secrets)},
    }


def _verify_feishu_response(body: bytes) -> tuple[bool, str]:
    if not body or not body.strip():
        return False, "empty_response"
    try:
        data = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return False, "invalid_json"
    if not isinstance(data, dict):
        return False, "invalid_response"
    code = data.get("code")
    if isinstance(code, bool) or not isinstance(code, int):
        return False, "invalid_response"
    if code != 0:
        return False, f"feishu_code_{code}"
    return True, ""


def send_feishu_alert(
    url: str,
    payload: dict[str, Any],
    timeout: float,
    *,
    header: str = "Authorization",
    token: str = "",
    user_agent: str = "pocket48-ops-monitor/1",
) -> tuple[bool, str]:
    """Send an alert to a Feishu custom bot and verify its business code.

    Returns ``(ok, error_code)``. Error codes and messages never include the
    webhook URL, its hook token or any configured credentials.
    """

    if not url:
        return False, "webhook_not_configured"
    body = json.dumps(
        build_feishu_message(payload, secrets=(url, token)),
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "User-Agent": user_agent,
    }
    if token:
        name = header or "Authorization"
        value = token
        if name.lower() == "authorization" and not token.lower().startswith(
            "bearer "
        ):
            value = f"Bearer {token}"
        headers[name] = value
    try:
        request = urllib.request.Request(
            url, data=body, headers=headers, method="POST"
        )
    except ValueError:
        return False, "invalid_webhook_url"
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            status = int(response.status)
            if not 200 <= status < 300:
                return False, f"http_status_{status}"
            response_body = response.read(MAX_RESPONSE_BYTES + 1)
        if len(response_body) > MAX_RESPONSE_BYTES:
            return False, "response_too_large"
        return _verify_feishu_response(response_body)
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
    except ssl.SSLError:
        return False, "tls_error"
    except OSError:
        return False, "connection_error"
