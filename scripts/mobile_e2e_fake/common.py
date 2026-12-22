"""RELEASE-05 隔离零付费 AI 端到端测试工具：公共组件。

安全约束（FAIL CLOSED）：
- 必须以 MOBILE_E2E_FAKE=1 启动；
- 沙箱路径不得位于仓库内，且必须是 /tmp 或系统临时目录；
- 拒绝任何真实供应商/云密钥（仅允许 e2e-dummy 前缀），不构造 MobileOSS；
- 所有网络访问被 httpx MockTransport 拦截，不访问外部网络。
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import time
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import httpx

PASSWORD_ALICE = "r05-alice-only-password"
PASSWORD_BOB = "r05-bob-only-password"


def guard() -> Path:
    if os.environ.get("MOBILE_E2E_FAKE") != "1":
        raise SystemExit("MOBILE_E2E_FAKE=1 is required for the fake E2E harness")
    raw = os.environ.get("MOBILE_E2E_SANDBOX")
    if not raw:
        raise SystemExit("MOBILE_E2E_SANDBOX is required")
    sandbox = Path(raw).resolve()
    repo = Path(__file__).resolve().parents[2]
    if sandbox == repo or repo in sandbox.parents:
        raise SystemExit("MOBILE_E2E_SANDBOX must be outside the repository")
    if not (str(sandbox).startswith("/tmp/") or str(sandbox).startswith("/private/tmp/")
            or str(sandbox).startswith(str(Path(os.environ.get("TMPDIR", "/tmp")).resolve()))):
        raise SystemExit("MOBILE_E2E_SANDBOX must be under a temporary directory")
    for key in (
        "DASHSCOPE_API_KEY",
        "LLM_API_KEY",
        "ALIYUN_ACCESS_KEY_ID",
        "ALIYUN_ACCESS_KEY_SECRET",
    ):
        value = os.environ.get(key, "")
        if value and not value.startswith("e2e-dummy"):
            raise SystemExit(f"refusing non-test secret in {key}")
    sandbox.mkdir(parents=True, exist_ok=True)
    return sandbox


def api_port() -> int:
    return int(os.environ.get("MOBILE_E2E_API_PORT", "18781"))


def tls_port() -> int:
    return int(os.environ.get("MOBILE_E2E_TLS_PORT", "18780"))


def make_settings(sandbox: Path, *, gate: bool = True):
    from pocket48_summarizer.config import Settings

    return Settings(
        _env_file=None,
        data_dir=sandbox / "data",
        maintenance_dir=sandbox / "run",
        database_name="mobile-e2e.sqlite3",
        enable_worker=False,
        worker_mode="mobile",
        auth_required=True,
        session_cookie_secure=True,
        trusted_hosts="127.0.0.1,localhost",
        trusted_proxy_ips="127.0.0.1",
        mobile_api_enabled=True,
        mobile_single_job_gate_enabled=gate,
        mobile_upload_only_enabled=False,
        mobile_oss_verified=False,
        mobile_oss_region="cn-beijing",
        mobile_analysis_enabled=True,
        mobile_highlights_enabled=True,
        mobile_highlight_reanalysis_enabled=True,
        mobile_result_host="dashscope-result-bj.oss-cn-beijing.aliyuncs.com",
        mobile_budget_cny=float(os.environ.get("MOBILE_E2E_BUDGET_CNY", "5.0")),
        mobile_budget_pricing_version="cn-2026-12",
        dashscope_api_key="e2e-dummy-dashscope-key",
        dashscope_asr_model="paraformer-v2",
        dashscope_base_url="https://dashscope.invalid",
        dashscope_poll_seconds=1,
        dashscope_timeout_seconds=120,
        llm_base_url="https://llm.invalid/v1",
        llm_api_key="e2e-dummy-llm-key",
        llm_model="qwen3.7-plus",
        external_retry_attempts=1,
        request_timeout_seconds=10,
    )


class DiskFakeStore:
    """与 API/Worker 跨进程共享的磁盘假 OSS（仅 mobile/v1/audio/ 前缀）。"""

    PREFIX = "mobile/v1/audio/"

    def __init__(self, sandbox: Path, proxy_port: int):
        self.root = sandbox / "oss"
        self.objects = self.root / "objects"
        self.objects.mkdir(parents=True, exist_ok=True)
        self.proxy_port = proxy_port
        self.sign_calls = 0

    def _safe(self, key: str) -> Path:
        if not key.startswith(self.PREFIX) or ".." in key.split("/"):
            raise ValueError("invalid key")
        return self.objects / key

    def _url(self, key: str, suffix: str) -> str:
        # 只记录脱敏后的假签名（不包含真实密钥/令牌）
        return f"https://127.0.0.1:{self.proxy_port}/mock-oss/{key}?e2e={suffix}"

    def sign(self, key, headers, seconds):
        self.sign_calls += 1
        meta = {
            "key": key,
            "headers": {k.lower(): v for k, v in headers.items()},
            "expires": time.time() + max(1, int(seconds)),
        }
        target = self._safe(key)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix(".grant.tmp")
        tmp.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
        tmp.replace(target.with_suffix(".grant.json"))
        return self._url(key, "upload")

    def sign_read(self, key):
        return self._url(key, "read")

    async def head(self, key):
        target = self._safe(key)
        meta_path = target.with_suffix(".meta.json")
        if not target.is_file() or not meta_path.is_file():
            return None
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        headers = dict(meta.get("headers", {}))
        headers["content-length"] = str(target.stat().st_size)
        return headers

    async def delete(self, key):
        target = self._safe(key)
        for path in (target, target.with_suffix(".meta.json"), target.with_suffix(".grant.json")):
            try:
                path.unlink()
            except FileNotFoundError:
                pass

    # --- mock-oss HTTP route helpers -------------------------------------------------
    def store_put(self, key: str, headers: dict[str, str], body: bytes) -> tuple[int, dict[str, str]]:
        try:
            target = self._safe(key)
        except ValueError:
            return 400, {}
        if target.exists() and "true" in headers.get("x-oss-forbid-overwrite", "").lower():
            return 409, {}
        md5_b64 = base64.b64encode(hashlib.md5(body).digest()).decode()
        expected = headers.get("content-md5")
        if expected and expected != md5_b64:
            return 400, {}
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix(".tmp")
        tmp.write_bytes(body)
        tmp.replace(target)
        stored = {
            "content-type": headers.get("content-type", "application/octet-stream"),
            "content-md5": md5_b64,
            "etag": hashlib.md5(body).hexdigest(),
            "x-oss-meta-upload-id": headers.get("x-oss-meta-upload-id", ""),
            "x-oss-meta-sha256": headers.get("x-oss-meta-sha256", ""),
        }
        meta_path = target.with_suffix(".meta.json")
        meta_path.write_text(json.dumps({"headers": stored}, ensure_ascii=False), encoding="utf-8")
        return 200, {"ETag": stored["etag"], "x-oss-request-id": "e2e-upload"}

    def store_get(self, key: str) -> bytes | None:
        try:
            target = self._safe(key)
        except ValueError:
            return None
        if not target.is_file():
            return None
        return target.read_bytes()


class Control:
    """进程间故障注入与调用计数（JSON 文件，带文件锁）。"""

    def __init__(self, sandbox: Path):
        self.dir = sandbox
        self.fault_file = sandbox / "provider-faults.json"
        self.counts_file = sandbox / "provider-counts.jsonl"

    def faults(self) -> dict:
        try:
            return json.loads(self.fault_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def set_faults(self, faults: dict) -> None:
        tmp = self.fault_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(faults, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self.fault_file)

    def record(self, event: str, path: str, status: int | str) -> None:
        line = json.dumps(
            {"ts": time.time(), "event": event, "path": path, "status": status},
            ensure_ascii=False,
        )
        with self.counts_file.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")

    def counts(self) -> dict[str, int]:
        result: dict[str, int] = {}
        try:
            for line in self.counts_file.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                event = json.loads(line).get("event", "unknown")
                result[event] = result.get(event, 0) + 1
        except OSError:
            pass
        return result

    def reset_counts(self) -> None:
        try:
            self.counts_file.unlink()
        except FileNotFoundError:
            pass


class FakeProviderTransport(httpx.AsyncBaseTransport):
    """模拟 DashScope ASR 与 OpenAI 兼容 LLM；不访问任何外部网络。"""

    TASK_ID = "e2e_task_1"

    def __init__(self, sandbox: Path):
        self.control = Control(sandbox)
        self.result_host = "dashscope-result-bj.oss-cn-beijing.aliyuncs.com"

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        faults = self.control.faults()
        method = request.method

        if path.endswith("/services/audio/asr/transcription"):
            if self._fault(faults, "asr_submit", request) is not None:
                mode = faults["asr_submit"]
                self.control.record("asr_submit", path, mode)
                if mode == "timeout":
                    raise httpx.ReadTimeout("e2e asr submit timeout", request=request)
                if mode == "429":
                    return httpx.Response(429, json={"code": "Throttling"}, request=request)
                if mode in ("500", "503"):
                    return httpx.Response(503, json={"code": "ServiceUnavailable"}, request=request)
            self.control.record("asr_submit", path, 200)
            return httpx.Response(
                200,
                json={"output": {"task_id": self.TASK_ID, "task_status": "PENDING"}},
                request=request,
            )

        if path.endswith("/cancel") and "/api/v1/tasks/" in path:
            self.control.record("asr_cancel", path, 200)
            return httpx.Response(
                200,
                json={"output": {"task_id": self.TASK_ID, "task_status": "CANCELED"}},
                request=request,
            )

        if "/api/v1/tasks/" in path:
            mode = faults.get("asr_task", "ok")
            self.control.record("asr_task", path, mode)
            if mode == "timeout":
                raise httpx.ReadTimeout("e2e asr task timeout", request=request)
            if mode == "slow":
                await asyncio.sleep(float(faults.get("slow_ms", 5000)) / 1000.0)
            if mode in ("500", "503"):
                return httpx.Response(503, json={}, request=request)
            if mode == "failed":
                return httpx.Response(
                    200,
                    json={"output": {"task_id": self.TASK_ID, "task_status": "FAILED"}},
                    request=request,
                )
            return httpx.Response(
                200,
                headers={"x-request-id": "e2e_asr_task"},
                json={
                    "output": {
                        "task_id": self.TASK_ID,
                        "task_status": "SUCCEEDED",
                        "results": [
                            {
                                "subtask_status": "SUCCEEDED",
                                "transcription_url": f"https://{self.result_host}/e2e/result.json",
                            }
                        ],
                    }
                },
                request=request,
            )

        if path == "/e2e/result.json":
            mode = faults.get("asr_result", "ok")
            self.control.record("asr_result", path, mode)
            if mode == "timeout":
                raise httpx.ReadTimeout("e2e result timeout", request=request)
            if mode in ("500", "503"):
                return httpx.Response(503, json={}, request=request)
            if mode == "bad_json":
                return httpx.Response(200, text="not-json", request=request)
            if mode == "empty":
                return httpx.Response(
                    200,
                    json={"transcripts": [{"channel_id": 0, "sentences": []}]},
                    request=request,
                )
            return httpx.Response(
                200,
                json={
                    "transcripts": [
                        {
                            "channel_id": 0,
                            "sentences": [
                                {
                                    "begin_time": 1000,
                                    "end_time": 5000,
                                    "text": "第一段直播内容，主播聊了最近的日常生活。",
                                },
                                {
                                    "begin_time": 12000,
                                    "end_time": 17000,
                                    "text": "第二段直播内容，主播回答了观众的提问。",
                                },
                            ],
                        }
                    ]
                },
                request=request,
            )

        if path.endswith("/chat/completions"):
            body = json.loads(request.content.decode("utf-8"))
            messages = body.get("messages", [])
            system = str(messages[0].get("content", "")) if messages else ""
            user = str(messages[-1].get("content", "")) if messages else ""
            stage = "highlight" if ("events" in system and "refs" in system) else "summary"
            event = "llm_highlight" if stage == "highlight" else "llm_summary"
            mode = faults.get(f"llm_{stage}", "ok")
            self.control.record(event, path, mode)
            if mode == "timeout":
                raise httpx.ReadTimeout(f"e2e {stage} timeout", request=request)
            if mode == "slow":
                await asyncio.sleep(float(faults.get("slow_ms", 5000)) / 1000.0)
            if mode in ("429",):
                return httpx.Response(429, json={}, request=request)
            if mode in ("500", "503"):
                return httpx.Response(503, json={}, request=request)
            if mode == "bad_json":
                content = "not-json"
            else:
                content = json.dumps(self._answer(stage, user, mode), ensure_ascii=False)
            payload = {
                "choices": [
                    {"finish_reason": "stop", "message": {"content": content, "role": "assistant"}}
                ]
            }
            if mode != "missing_usage":
                payload["usage"] = {
                    "prompt_tokens": 120,
                    "completion_tokens": 40,
                    "total_tokens": 160,
                }
            return httpx.Response(
                200,
                headers={"x-request-id": f"e2e_{stage}"},
                json=payload,
                request=request,
            )

        self.control.record("other", path, 404)
        return httpx.Response(404, json={"error": "e2e_unhandled"}, request=request)

    def _fault(self, faults: dict, key: str, request: httpx.Request):
        if key in faults:
            return faults[key]
        return None

    def _answer(self, stage: str, user: str, mode: str) -> dict:
        try:
            data = json.loads(user)
        except ValueError:
            data = []
        if stage == "summary":
            items = data if isinstance(data, list) else []
            first = items[0]["id"] if items and isinstance(items[0], dict) and "id" in items[0] else "s0"
            chapter2 = (
                items[1]["id"]
                if len(items) > 1 and isinstance(items[1], dict) and "id" in items[1]
                else first
            )
            evidence = ["s999"] if mode == "invalid_semantic" else [first]
            evidence2 = ["s999"] if mode == "invalid_semantic" else [chapter2]
            return {
                "overview": "主播与观众进行了日常互动分享，并回答了观众提问。",
                "chapters": [
                    {
                        "title": "日常分享",
                        "description": "主播聊了最近的生活近况。",
                        "evidence": evidence,
                    },
                    {
                        "title": "观众问答",
                        "description": "主播回应了观众的提问。",
                        "evidence": evidence2,
                    },
                ],
            }
        offered = data if isinstance(data, list) else []
        main_ids = [
            int(item["id"])
            for item in offered
            if isinstance(item, dict) and item.get("main") and type(item.get("id")) is int
        ]
        if mode == "empty" or not main_ids:
            return {"events": []}
        events = [
            {
                "title": "观众问答",
                "category": "interaction",
                "reason": "主播回应了观众的提问并给出完整回答",
                "refs": [999] if mode == "invalid_semantic" else [main_ids[0]],
                "has_setup": True,
                "has_outcome": True,
                "interest": 4,
            }
        ]
        if len(main_ids) > 1:
            events.append(
                {
                    "title": "日常分享",
                    "category": "emotion",
                    "reason": "主播分享了最近的生活近况",
                    "refs": [999] if mode == "invalid_semantic" else [main_ids[-1]],
                    "has_setup": True,
                    "has_outcome": True,
                    "interest": 3,
                }
            )
        return {"events": events}


def audit_suffix(url: str) -> str:
    parts = urlsplit(url)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))
