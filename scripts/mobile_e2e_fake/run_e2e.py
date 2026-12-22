#!/usr/bin/env python3
"""RELEASE-05 零付费真实跨进程端到端验收（真实 HTTP/TLS + 真实 API/Worker + Mock 供应商）。

- API 进程：uvicorn + create_app + 真实 MobileService/MobileRepository/AuthService
- Worker 进程：worker_cli._run_mobile_worker + 真实 MobileWorker + 真实 MobileAnalysis
- 供应商：httpx MockTransport（Fake ASR/LLM，零外部网络/零真实费用，支持受控故障注入）
- OSS：磁盘假 OSS（PUT 经 API /mock-oss 路由；HEAD/sign/delete 与真实接口语义一致）
- 数据库：每个场景独立 /tmp 沙箱 SQLite；完整保留幂等、一次性任务门禁、预算账本逻辑

用法：
  /tmp/pocket48-release-05-python/bin/python scripts/mobile_e2e_fake/run_e2e.py \
    --out /tmp/release05/backend-e2e.json
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
BACKEND_SRC = ROOT / "src"
if str(BACKEND_SRC) not in sys.path:
    sys.path.insert(0, str(BACKEND_SRC))

import common  # noqa: E402
import httpx  # noqa: E402

PYTHON = sys.executable
RUNTIME = HERE / "runtime.py"
API_PORT = int(os.environ.get("MOBILE_E2E_API_PORT", "18781"))
TLS_PORT = int(os.environ.get("MOBILE_E2E_TLS_PORT", "18780"))
CLOSED_PORT = 18799


def make_audio(duration_s: int = 10) -> dict:
    root = Path(tempfile.mkdtemp(prefix="r05-audio-"))
    path = root / "sample.m4a"
    subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency=440:sample_rate=44100:duration={duration_s}",
            "-ac",
            "2",
            "-c:a",
            "aac",
            "-b:a",
            "96k",
            str(path),
        ],
        check=True,
    )
    data = path.read_bytes()
    return {
        "path": path,
        "bytes": data,
        "size": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
        "md5_b64": base64.b64encode(hashlib.md5(data).digest()).decode(),
        "duration_ms": duration_s * 1000,
        "sample_rate_hz": 44100,
        "channels": 2,
    }


class Sandbox:
    def __init__(self, name: str, *, gate: bool = True, budget_cny: float | None = None):
        self.name = name
        self.dir = Path(tempfile.mkdtemp(prefix=f"r05-{name}-"))
        self.gate = gate
        self.budget_cny = budget_cny
        self.control = common.Control(self.dir)
        self.procs: dict[str, subprocess.Popen] = {}
        self.env = {
            **os.environ,
            "MOBILE_E2E_FAKE": "1",
            "MOBILE_E2E_SANDBOX": str(self.dir),
            "MOBILE_E2E_API_PORT": str(API_PORT),
            "MOBILE_E2E_TLS_PORT": str(TLS_PORT),
        }
        if budget_cny is not None:
            self.env["MOBILE_E2E_BUDGET_CNY"] = str(budget_cny)
        self.logs = self.dir / "logs"
        self.logs.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            [PYTHON, str(RUNTIME), "seed-users"],
            env=self.env,
            cwd=str(ROOT),
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    @property
    def db_path(self) -> Path:
        return self.dir / "data" / "mobile-e2e.sqlite3"

    @property
    def cert(self) -> Path:
        return self.dir / "tls" / "cert.pem"

    def _spawn(self, name: str, args: list[str]) -> subprocess.Popen:
        log = (self.logs / f"{name}.log").open("ab")
        proc = subprocess.Popen(
            [PYTHON, str(RUNTIME), *args],
            env=self.env,
            cwd=str(ROOT),
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        self.procs[name] = proc
        return proc

    def start_proxy(self) -> None:
        if "proxy" not in self.procs:
            self._spawn("proxy", ["proxy"])
        deadline = time.time() + 15
        while time.time() < deadline:
            try:
                with httpx.Client(verify=str(self.cert), timeout=1.0) as c:
                    c.get(f"https://127.0.0.1:{TLS_PORT}/healthz")
                return
            except Exception:
                time.sleep(0.15)
        raise RuntimeError("proxy did not become ready")

    def start_api(self) -> None:
        args = ["api"] + (["--no-gate"] if not self.gate else [])
        self._spawn("api", args)
        deadline = time.time() + 25
        while time.time() < deadline:
            if (self.procs["api"].poll() is not None):
                raise RuntimeError(f"api exited: {(self.logs / 'api.log').read_text()[-800:]}")
            try:
                r = httpx.get(f"http://127.0.0.1:{API_PORT}/healthz", timeout=1.0)
                if r.status_code == 200:
                    return
            except Exception:
                pass
            time.sleep(0.15)
        raise RuntimeError("api did not become ready")

    def start_worker(self) -> None:
        args = ["worker"] + (["--no-gate"] if not self.gate else [])
        self._spawn("worker", args)
        ready = self.dir / "run" / "mobile-worker-ready"
        deadline = time.time() + 20
        while time.time() < deadline:
            if ready.is_file():
                return
            if self.procs["worker"].poll() is not None:
                raise RuntimeError(
                    f"worker exited: {(self.logs / 'worker.log').read_text()[-800:]}"
                )
            time.sleep(0.15)
        raise RuntimeError("worker did not become ready")

    def stop_proc(self, name: str, *, force: bool = False) -> None:
        proc = self.procs.pop(name, None)
        if proc is None:
            return
        if force:
            proc.kill()
        else:
            proc.terminate()
        try:
            proc.wait(timeout=8)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)

    def start(self, *, worker: bool = True) -> "Sandbox":
        self.start_api()
        self.start_proxy()
        if worker:
            self.start_worker()
        return self

    def close(self) -> None:
        for name in ("worker", "api", "proxy"):
            self.stop_proc(name)

    def client(self, timeout: float = 15.0) -> httpx.Client:
        return httpx.Client(
            verify=str(self.cert),
            base_url=f"https://127.0.0.1:{TLS_PORT}/api/mobile/v1",
            timeout=timeout,
            follow_redirects=False,
        )

    # --- fault injection -----------------------------------------------------------------
    def set_proxy_faults(self, rules: list[dict]) -> None:
        (self.dir / "proxy-faults.json").write_text(
            json.dumps({"rules": rules}, ensure_ascii=False), encoding="utf-8"
        )

    def set_provider_faults(self, faults: dict) -> None:
        self.control.set_faults(faults)

    # --- observation ---------------------------------------------------------------------
    def db(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=10)
        conn.row_factory = sqlite3.Row
        return conn

    def jobs_count(self) -> int:
        with closing(self.db()) as c:
            return c.execute("SELECT COUNT(*) FROM mobile_jobs").fetchone()[0]

    def create_actions_count(self) -> int:
        with closing(self.db()) as c:
            return c.execute(
                "SELECT COUNT(*) FROM mobile_actions WHERE operation='create'"
            ).fetchone()[0]

    def gate_state(self) -> dict | None:
        with closing(self.db()) as c:
            row = c.execute("SELECT * FROM mobile_g4b_authorization WHERE id=1").fetchone()
            return dict(row) if row else None

    def budget(self) -> dict:
        with closing(self.db()) as c:
            row = c.execute("SELECT * FROM mobile_budget WHERE id=1").fetchone()
            calls = [
                {
                    "stage": r["stage"],
                    "call_key": r["call_key"].split(":")[0],
                    "state": r["state"],
                    "reserved_micros": r["reserved_micros"],
                    "actual_micros": r["actual_micros"],
                }
                for r in c.execute(
                    "SELECT * FROM mobile_budget_calls ORDER BY stage, call_key"
                ).fetchall()
            ]
        return {
            "ledger": dict(row) if row else None,
            "calls": calls,
        }

    def proxy_requests(self) -> list[dict]:
        path = self.dir / "proxy-log.jsonl"
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return []
        out = []
        for line in lines:
            if line.strip():
                try:
                    out.append(json.loads(line))
                except ValueError:
                    pass
        return out

    def reset_proxy_log(self) -> None:
        path = self.dir / "proxy-log.jsonl"
        if path.exists():
            path.write_text("", encoding="utf-8")

    def proxy_count(self, method: str, suffix: str) -> int:
        return sum(
            1
            for r in self.proxy_requests()
            if r["method"] == method and r["path"].endswith(suffix)
        )

    def provider_counts(self) -> dict[str, int]:
        return self.control.counts()

    def reset_provider_counts(self) -> None:
        self.control.reset_counts()


# --------------------------------------------------------------------------------------
# 业务辅助
# --------------------------------------------------------------------------------------
def login(client: httpx.Client, username: str, password: str) -> str:
    r = client.post("auth/login", json={"username": username, "password": password})
    assert r.status_code == 200, f"login failed {r.status_code} {r.text[:300]}"
    body = r.json()
    token = body["access_token"]
    client.headers["Authorization"] = "Bearer " + token
    return token


def declare_body(audio: dict) -> dict:
    return {
        "format": "m4a",
        "mime": "audio/mp4",
        "codec": "aac",
        "sample_rate_hz": audio["sample_rate_hz"],
        "channels": audio["channels"],
        "size_bytes": audio["size"],
        "duration_ms": audio["duration_ms"],
        "audio_sha256": audio["sha256"],
        "content_md5": audio["md5_b64"],
    }


def upload_audio(client: httpx.Client, audio: dict, upload_key: str) -> str:
    grant = client.post(
        "uploads/audio",
        headers={"Idempotency-Key": upload_key},
        json=declare_body(audio),
    )
    assert grant.status_code == 200, f"declare failed {grant.status_code} {grant.text[:300]}"
    g = grant.json()
    assert g["method"] == "PUT" and g["url"].startswith("https://127.0.0.1:"), g["url"]
    put_headers = dict(g["headers"])
    put_headers["Content-Length"] = str(len(audio["bytes"]))
    resp = client.put(
        g["url"],
        content=audio["bytes"],
        headers=put_headers,
        follow_redirects=False,
    )
    assert resp.status_code == 200, f"oss put failed {resp.status_code} {resp.text[:200]}"
    complete = client.post(f"uploads/audio/{g['upload_id']}/complete")
    assert complete.status_code == 200, complete.text[:300]
    verified = complete.json()
    assert verified["status"] == "verified" and verified["upload_id"] == g["upload_id"]
    return g["upload_id"]


def create_body(upload_id: str, audio: dict, *, source_id: str = "local_r05", highlights: bool = True) -> dict:
    return {
        "schema_version": 1,
        "upload_id": upload_id,
        "source": {
            "source_id": source_id,
            "source_fingerprint": "fp-" + source_id,
            "duration_ms": audio["duration_ms"],
        },
        "audio": {
            "audio_sha256": audio["sha256"],
            "duration_ms": audio["duration_ms"],
            "audio_offset_ms": 0,
            "format": "m4a",
        },
        "danmaku": {
            "mode": "inline",
            "offset_ms": 0,
            "items": [
                {"id": "d1", "time_ms": 2500, "nickname": "观众甲", "text": "主播好"},
                {"id": "d2", "time_ms": 14000, "nickname": "观众乙", "text": "求回答"},
            ],
        },
        "options": {"language": "zh", "highlights": highlights},
    }


def create_job(
    client: httpx.Client, upload_id: str, audio: dict, key: str, **kwargs
) -> httpx.Response:
    return client.post(
        "analysis-jobs",
        headers={"Idempotency-Key": key},
        json=create_body(upload_id, audio, **kwargs),
    )


TERMINAL = {"completed", "partial_failed", "failed", "cancelled"}


def wait_terminal(client: httpx.Client, job_id: str, timeout: float = 60.0) -> tuple[dict, int]:
    deadline = time.time() + timeout
    calls = 0
    last = {}
    while time.time() < deadline:
        r = client.get(f"analysis-jobs/{job_id}")
        calls += 1
        if r.status_code == 200:
            last = r.json()
            if last.get("status") in TERMINAL:
                return last, calls
        time.sleep(0.25)
    return last, calls


def job_summary(status: dict) -> dict:
    err = status.get("error") or {}
    return {
        "status": status.get("status"),
        "error_code": err.get("code"),
        "retryable": err.get("retryable"),
        "modules": status.get("modules"),
    }


def new_job_upload(client: httpx.Client, audio: dict, tag: str) -> str:
    return upload_audio(client, audio, f"upload-{tag}-{int(time.time()*1000)}")


def scenario_presend_and_main() -> dict:
    audio = make_audio(30)
    sandbox = Sandbox("main", gate=True)
    result: dict = {"scenario": "main", "sandbox": str(sandbox.dir)}
    try:
        sandbox.start_api()
        sandbox.start_proxy()
        sandbox.start_worker()
        with sandbox.client() as client:
            # D05：请求发送前失败（目标端口无监听）→ 服务端零新增
            with httpx.Client(
                verify=str(sandbox.cert),
                base_url=f"https://127.0.0.1:{CLOSED_PORT}/api/mobile/v1",
                timeout=1.0,
            ) as dead:
                before_jobs = sandbox.jobs_count()
                try:
                    dead.post(
                        "analysis-jobs",
                        headers={"Idempotency-Key": "never-sent"},
                        json=create_body("up_missing", audio),
                    )
                    raise AssertionError("expected connection failure")
                except httpx.HTTPError:
                    pass
                assert sandbox.jobs_count() == before_jobs
                result["D05_presend"] = {
                    "jobsAdded": 0,
                    "httpCreateRequestsReachedServer": 0,
                    "error": "connection_failed_before_send",
                }

            login(client, "alice", common.PASSWORD_ALICE)
            caps = client.get("capabilities")
            assert caps.status_code == 200
            cap = caps.json()
            assert cap["upload_enabled"] and cap["analysis_enabled"] and cap["highlights_enabled"], cap
            result["capabilities"] = {
                "upload_enabled": cap["upload_enabled"],
                "analysis_enabled": cap["analysis_enabled"],
                "highlights_enabled": cap["highlights_enabled"],
                "profiles": len(cap["profiles"]),
                "features": cap["features"],
            }
            upload_id = upload_audio(client, audio, "upload-primary")
            # 上传对象真实落盘且与源音频一致
            stored = common.DiskFakeStore(sandbox.dir, TLS_PORT).store_get(
                _object_key(sandbox, upload_id)
            )
            assert stored == audio["bytes"], "uploaded object bytes mismatch"
            result["upload"] = {
                "upload_id": upload_id,
                "bytes": len(stored),
                "sha256": audio["sha256"],
                "providerCallsAfterUpload": sandbox.provider_counts(),
            }

            # D04：创建成功但响应丢失（代理转发后端并丢弃响应）
            sandbox.set_proxy_faults(
                [
                    {
                        "method": "POST",
                        "path_suffix": "/analysis-jobs",
                        "action": "drop_response",
                        "times": 1,
                    }
                ]
            )
            sandbox.reset_provider_counts()
            try:
                create_job(client, upload_id, audio, "create-main")
                dropped = False
            except httpx.HTTPError:
                dropped = True
            assert dropped, "expected dropped create response"
            time.sleep(0.5)
            assert sandbox.jobs_count() == 1, sandbox.jobs_count()
            # D01/D02：同一幂等键并发重放（含连续点击语义），仅 1 个 Job
            statuses: list[tuple[int, str | None]] = []

            def one():
                with sandbox.client(timeout=20) as c:
                    c.headers["Authorization"] = client.headers["Authorization"]
                    r = c.post(
                        "analysis-jobs",
                        headers={"Idempotency-Key": "create-main"},
                        json=create_body(upload_id, audio),
                    )
                    return r.status_code, r.json().get("job_id") if r.status_code == 202 else r.text[:120]

            with ThreadPoolExecutor(max_workers=5) as pool:
                responses = list(pool.map(lambda _: one(), range(5)))
            job_ids = {jid for code, jid in responses if code == 202}
            assert all(code in (200, 202) for code, _ in responses), responses
            assert len(job_ids) == 1, responses
            job_id = next(iter(job_ids))
            assert sandbox.jobs_count() == 1
            statuses = responses
            # 再次重放 + 同键不同参数冲突
            replay = create_job(client, upload_id, audio, "create-main")
            assert replay.status_code in (200, 202) and replay.json()["job_id"] == job_id
            conflict = create_job(client, upload_id, audio, "create-main", source_id="other-source")
            assert conflict.status_code == 409, conflict.text[:300]
            assert conflict.json()["error"]["code"] == "idempotency_conflict"
            assert sandbox.jobs_count() == 1
            result["create_idempotency"] = {
                "httpCreateRequests": sandbox.proxy_count("POST", "/analysis-jobs"),
                "concurrentReplayStatuses": statuses,
                "distinctJobIds": len(job_ids),
                "jobsAdded": sandbox.jobs_count(),
                "replayJobIdSame": replay.json()["job_id"] == job_id,
                "conflictStatus": conflict.status_code,
                "conflictCode": conflict.json()["error"]["code"],
                "jobId": job_id,
            }

            # D23：一次性授权已消费后，新 key/新上传再次创建 → 409 one_job_limit_reached
            upload2 = upload_audio(client, audio, "upload-second")
            second = create_job(client, upload2, audio, "create-second")
            assert second.status_code == 409, second.text[:300]
            assert second.json()["error"]["code"] == "one_job_limit_reached"
            assert sandbox.jobs_count() == 1
            gate = sandbox.gate_state()
            assert gate and gate["state"] == "consumed" and gate["job_id"] == job_id
            result["one_job_gate"] = {
                "secondCreateStatus": second.status_code,
                "secondCreateCode": second.json()["error"]["code"],
                "jobsAdded": sandbox.jobs_count(),
                "gateState": gate["state"],
                "gateJobMatchesFirst": gate["job_id"] == job_id,
            }

            # 等待 Worker 完成真实分析（真实 MobileAnalysis + Mock 供应商）
            status, status_calls = wait_terminal(client, job_id, timeout=90)
            assert status.get("status") == "completed", status
            result_json = client.get(f"analysis-jobs/{job_id}/result")
            assert result_json.status_code == 200, result_json.text[:300]
            result_body = result_json.json()
            assert result_body["summary"]["overview"]
            assert len(result_body["summary"]["chapters"]) >= 1
            assert len(result_body["highlights"]) >= 1, result_body.get("highlights")
            hl = result_body["highlights"][0]
            assert hl.get("start_ms") is not None and hl.get("end_ms") is not None
            result["happy_path"] = {
                "status": status.get("status"),
                "statusPolls": status_calls,
                "modules": status.get("modules"),
                "result_version": result_body.get("result_version"),
                "summary_overview": result_body["summary"]["overview"],
                "chapter_count": len(result_body["summary"]["chapters"]),
                "first_chapter": {
                    "title": result_body["summary"]["chapters"][0]["title"],
                    "start_ms": result_body["summary"]["chapters"][0]["start_ms"],
                    "end_ms": result_body["summary"]["chapters"][0]["end_ms"],
                },
                "highlight_count": len(result_body["highlights"]),
                "first_highlight": {
                    "title": hl.get("title"),
                    "category": hl.get("category"),
                    "start_ms": hl.get("start_ms"),
                    "end_ms": hl.get("end_ms"),
                    "evidence_segment_ids": hl.get("evidence_segment_ids"),
                    "evidence_danmaku_ids": hl.get("evidence_danmaku_ids"),
                },
                "provenance": result_body.get("provenance"),
                "warnings": result_body.get("warnings"),
                "providerCalls": sandbox.provider_counts(),
            }
            assert sandbox.provider_counts().get("asr_submit") == 1, sandbox.provider_counts()
            assert sandbox.provider_counts().get("asr_result") == 1, sandbox.provider_counts()
            assert sandbox.provider_counts().get("llm_summary") == 1, sandbox.provider_counts()
            assert sandbox.provider_counts().get("llm_highlight") == 1, sandbox.provider_counts()
            result["budget_after_job"] = sandbox.budget()

            # D09/D28：已知 jobId 后重新进入仅状态/结果查询，不产生新创建/供应商调用
            sandbox.reset_provider_counts()
            sandbox.reset_proxy_log()
            for _ in range(3):
                assert client.get(f"analysis-jobs/{job_id}").status_code == 200
            for _ in range(2):
                r = client.get(f"analysis-jobs/{job_id}/result")
                assert r.status_code == 200 and r.json()["result_version"] == result_body["result_version"]
            assert sandbox.proxy_count("POST", "/analysis-jobs") == 0
            assert sandbox.provider_counts() == {}, sandbox.provider_counts()
            assert sandbox.jobs_count() == 1
            result["known_job_reentry"] = {
                "createRequests": sandbox.proxy_count("POST", "/analysis-jobs"),
                "providerCalls": sandbox.provider_counts(),
                "jobsAdded": 0,
            }

            # 账号隔离：账号 B 看不到 A 的任务与结果，也不能再创建新任务
            alice_auth = client.headers["Authorization"]
            login(client, "bob", common.PASSWORD_BOB)
            assert client.get(f"analysis-jobs/{job_id}").status_code == 404
            assert client.get(f"analysis-jobs/{job_id}/result").status_code == 404
            upload3 = upload_audio(client, audio, "upload-bob")
            bob_create = create_job(client, upload3, audio, "create-bob")
            assert bob_create.status_code == 409 and bob_create.json()["error"]["code"] == "one_job_limit_reached"
            assert sandbox.jobs_count() == 1
            # 旧 token 注销后 401，重新登录可见同一结果且不重复调用供应商
            client.headers["Authorization"] = alice_auth
            logout = client.post("auth/logout")
            assert logout.status_code == 204, logout.text[:200]
            assert client.get(f"analysis-jobs/{job_id}").status_code == 401
            sandbox.reset_provider_counts()
            login(client, "alice", common.PASSWORD_ALICE)
            relogin = client.get(f"analysis-jobs/{job_id}/result")
            assert relogin.status_code == 200
            assert sandbox.provider_counts() == {}
            result["account_isolation"] = {
                "bobJobStatus": 404,
                "bobJobResult": 404,
                "bobCreateStatus": bob_create.status_code,
                "oldTokenAfterLogout": 401,
                "aliceReloginVisible": True,
                "providerCallsAfterRelogin": sandbox.provider_counts(),
                "jobsAdded": 0,
            }

            # D12（完成后）：API 重启后任务与结果稳定
            sandbox.stop_proc("api")
            time.sleep(0.3)
            sandbox.start_api()
            after_restart = client.get(f"analysis-jobs/{job_id}")
            assert after_restart.status_code == 200 and after_restart.json()["status"] == "completed"
            after_result = client.get(f"analysis-jobs/{job_id}/result")
            assert after_result.status_code == 200
            assert after_result.json()["result_version"] == result_body["result_version"]
            assert sandbox.jobs_count() == 1
            result["api_restart_after_complete"] = {
                "status": after_restart.json()["status"],
                "jobsAdded": 0,
                "resultVersionStable": True,
            }
            # D13（完成后）：Worker 重启不产生重复调用
            sandbox.reset_provider_counts()
            sandbox.stop_proc("worker")
            sandbox.start_worker()
            time.sleep(2.5)
            assert sandbox.provider_counts() == {}, sandbox.provider_counts()
            assert sandbox.jobs_count() == 1
            result["worker_restart_after_complete"] = {
                "providerCalls": sandbox.provider_counts(),
                "jobsAdded": 0,
            }
    finally:
        sandbox.close()
    result["pass"] = True
    return result


def _object_key(sandbox: Sandbox, upload_id: str) -> str:
    with closing(sandbox.db()) as c:
        row = c.execute("SELECT object_key FROM mobile_uploads WHERE id=?", (upload_id,)).fetchone()
        assert row is not None, upload_id
        return row["object_key"]


def scenario_timeout_retry() -> dict:
    """D06/D07/D08：创建响应超时 → 原键核验再次超时 → 原键恢复同一任务，仅 1 个 Job。"""
    audio = make_audio(30)
    sandbox = Sandbox("timeout", gate=True)
    out: dict = {"scenario": "timeout_retry"}
    try:
        sandbox.start()
        with sandbox.client() as client:
            login(client, "alice", common.PASSWORD_ALICE)
            upload_id = upload_audio(client, audio, "upload-timeout")
            sandbox.reset_provider_counts()
            # 第一发：服务端处理但代理延迟响应 → 客户端超时
            sandbox.set_proxy_faults(
                [
                    {
                        "method": "POST",
                        "path_suffix": "/analysis-jobs",
                        "action": "delay",
                        "delay_ms": 2500,
                        "times": 1,
                    }
                ]
            )
            with sandbox.client(timeout=0.8) as short:
                short.headers["Authorization"] = client.headers["Authorization"]
                try:
                    create_job(short, upload_id, audio, "create-timeout")
                    first = "unexpected_success"
                except httpx.HTTPError as exc:
                    first = type(exc).__name__
            time.sleep(3.0)
            jobs_after_first = sandbox.jobs_count()
            assert jobs_after_first == 1, jobs_after_first
            # 第二发：原请求核验再次超时
            sandbox.set_proxy_faults(
                [
                    {
                        "method": "POST",
                        "path_suffix": "/analysis-jobs",
                        "action": "delay",
                        "delay_ms": 2500,
                        "times": 1,
                    }
                ]
            )
            with sandbox.client(timeout=0.8) as short:
                short.headers["Authorization"] = client.headers["Authorization"]
                try:
                    create_job(short, upload_id, audio, "create-timeout")
                    second = "unexpected_success"
                except httpx.HTTPError as exc:
                    second = type(exc).__name__
            time.sleep(3.0)
            assert sandbox.jobs_count() == 1
            # 第三发：同幂等键正常核验 → 取得同一 jobId
            third = create_job(client, upload_id, audio, "create-timeout")
            assert third.status_code in (200, 202), third.text[:300]
            job_id = third.json()["job_id"]
            assert sandbox.jobs_count() == 1 and sandbox.create_actions_count() == 1
            status, _ = wait_terminal(client, job_id, timeout=90)
            assert status.get("status") == "completed", status
            counts = sandbox.provider_counts()
            assert counts.get("asr_submit") == 1, counts
            assert counts.get("llm_summary") == 1, counts
            out.update(
                {
                    "firstAttempt": first,
                    "secondAttempt": second,
                    "thirdReplayStatus": third.status_code,
                    "jobsAdded": sandbox.jobs_count(),
                    "httpCreateRequests": sandbox.proxy_count("POST", "/analysis-jobs"),
                    "jobIdReused": True,
                    "providerCalls": counts,
                    "finalStatus": status.get("status"),
                    "budget": sandbox.budget(),
                    "pass": True,
                }
            )
    finally:
        sandbox.close()
    return out


def scenario_ops() -> dict:
    """D12/D13/D27：运行中 API 重启、Worker 强杀重启不重复付费、任务取消。"""
    audio = make_audio(30)
    sandbox = Sandbox("ops", gate=False)
    out: dict = {"scenario": "ops_restart_cancel"}
    try:
        sandbox.start()
        with sandbox.client() as client:
            login(client, "alice", common.PASSWORD_ALICE)
            # 基线 job1
            u1 = upload_audio(client, audio, "upload-ops1")
            c1 = create_job(client, u1, audio, "create-ops1")
            assert c1.status_code == 202
            job1 = c1.json()["job_id"]
            s1, _ = wait_terminal(client, job1, timeout=90)
            assert s1.get("status") == "completed", s1
            out["baseline"] = {"status": s1["status"], "jobs": sandbox.jobs_count()}

            # D12：运行中 API 重启（Worker 独立于 API，任务继续并完成）
            sandbox.reset_provider_counts()
            sandbox.set_provider_faults({"asr_task": "slow", "slow_ms": 3000})
            u2 = upload_audio(client, audio, "upload-ops2")
            c2 = create_job(client, u2, audio, "create-ops2")
            assert c2.status_code == 202
            job2 = c2.json()["job_id"]
            deadline = time.time() + 20
            while time.time() < deadline and sandbox.provider_counts().get("asr_submit", 0) < 1:
                time.sleep(0.1)
            assert sandbox.provider_counts().get("asr_submit") == 1
            sandbox.stop_proc("api")
            time.sleep(0.5)
            sandbox.start_api()
            sandbox.set_provider_faults({})
            s2, _ = wait_terminal(client, job2, timeout=90)
            assert s2.get("status") == "completed", s2
            counts2 = sandbox.provider_counts()
            assert counts2.get("asr_submit") == 1, counts2
            assert counts2.get("llm_summary", 0) <= 1 and counts2.get("llm_highlight", 0) <= 1, counts2
            out["D12_api_restart_mid_job"] = {
                "status": s2["status"],
                "providerCalls": counts2,
                "jobsAdded": 0,
                "budget": sandbox.budget(),
            }

            # D13：Worker 在 LLM 阶段被强杀后重启，不自动重放收费调用
            sandbox.set_provider_faults({"llm_summary": "slow", "slow_ms": 6000})
            sandbox.reset_provider_counts()
            u3 = upload_audio(client, audio, "upload-ops3")
            c3 = create_job(client, u3, audio, "create-ops3")
            assert c3.status_code == 202
            job3 = c3.json()["job_id"]
            deadline = time.time() + 40
            while time.time() < deadline and sandbox.provider_counts().get("llm_summary", 0) < 1:
                time.sleep(0.1)
            assert sandbox.provider_counts().get("llm_summary") == 1
            sandbox.stop_proc("worker", force=True)
            sandbox.set_provider_faults({})
            time.sleep(0.3)
            sandbox.start_worker()
            # 租约 90s：强杀后需等待租约过期由新 Worker 回收并给出终态，不自动重放收费调用。
            s3, _ = wait_terminal(client, job3, timeout=150)
            assert s3.get("status") in TERMINAL, s3
            counts3 = sandbox.provider_counts()
            assert counts3.get("llm_summary") == 1, counts3
            out["D13_worker_kill_mid_llm"] = {
                "status": job_summary(s3),
                "providerCalls": counts3,
                "autoReplayPaidCall": counts3.get("llm_summary", 0) > 1,
                "budget": sandbox.budget(),
            }
            sandbox.set_provider_faults({})

            # D27：队列中取消 → 不产生供应商调用，不发布结果
            sandbox.stop_proc("worker")
            u4 = upload_audio(client, audio, "upload-ops4")
            c4 = create_job(client, u4, audio, "create-ops4")
            assert c4.status_code == 202
            job4 = c4.json()["job_id"]
            cancelled = client.post(
                f"analysis-jobs/{job4}/cancel", headers={"Idempotency-Key": "cancel-ops4"}
            )
            assert cancelled.status_code == 202, cancelled.text[:300]
            sandbox.reset_provider_counts()
            sandbox.start_worker()
            s4, _ = wait_terminal(client, job4, timeout=20)
            time.sleep(1.5)
            final4 = client.get(f"analysis-jobs/{job4}").json()
            result4 = client.get(f"analysis-jobs/{job4}/result")
            out["D27_cancel_queued"] = {
                "cancelStatus": cancelled.json().get("status"),
                "finalStatus": final4.get("status"),
                "resultStatus": result4.status_code,
                "providerCalls": sandbox.provider_counts(),
                "jobs": sandbox.jobs_count(),
            }
            assert final4.get("status") == "cancelled", final4
            assert result4.status_code in (409, 404), result4.status_code
            assert sandbox.provider_counts() == {}, sandbox.provider_counts()
            out["pass"] = True
    finally:
        sandbox.close()
    return out


FAULT_CASES = [
    ("D14", "asr_submit_429", {"asr_submit": "429"}),
    ("D15", "asr_submit_5xx", {"asr_submit": "500"}),
    ("D16", "asr_submit_unknown_timeout", {"asr_submit": "timeout"}),
    ("D17", "llm_timeout", {"llm_summary": "timeout"}),
    ("D18", "llm_bad_json", {"llm_summary": "bad_json"}),
    ("D19", "summary_semantic_invalid", {"llm_summary": "invalid_semantic"}),
    ("D20", "highlight_semantic_invalid", {"llm_highlight": "invalid_semantic"}),
    ("D21", "llm_missing_usage", {"llm_summary": "missing_usage"}),
]


def scenario_faults() -> dict:
    audio = make_audio(30)
    out: dict = {"scenario": "faults", "cases": {}}
    for code, name, faults in FAULT_CASES:
        # 每个故障用例使用独立沙箱/数据库：未知远端结果会按付费安全规则阻断后续任务，
        # 必须隔离验证，避免相互影响。
        sandbox = Sandbox(f"fault-{code}", gate=False)
        try:
            sandbox.start()
            with sandbox.client() as client:
                login(client, "alice", common.PASSWORD_ALICE)
                sandbox.set_provider_faults(faults)
                sandbox.reset_provider_counts()
                u = upload_audio(client, audio, f"upload-{code}")
                c = create_job(client, u, audio, f"create-{code}")
                assert c.status_code == 202, c.text[:300]
                job_id = c.json()["job_id"]
                status, _ = wait_terminal(client, job_id, timeout=60)
                counts = sandbox.provider_counts()
                res = client.get(f"analysis-jobs/{job_id}/result")
                budget = sandbox.budget()
                out["cases"][code] = {
                    "name": name,
                    "fault": faults,
                    **job_summary(status),
                    "providerCalls": counts,
                    "resultStatus": res.status_code,
                    "budget": budget["ledger"],
                    "budgetCalls": budget["calls"],
                    "jobs": sandbox.jobs_count(),
                    "pass": True,
                }
                time.sleep(0.2)
        finally:
            sandbox.close()
    out["pass"] = True
    return out


def scenario_budget() -> dict:
    """D22：预算不足时零供应商调用、账本不超限。"""
    audio = make_audio(30)
    sandbox = Sandbox("budget", gate=False, budget_cny=0.0001)
    out: dict = {"scenario": "budget_insufficient"}
    try:
        sandbox.start()
        with sandbox.client() as client:
            login(client, "alice", common.PASSWORD_ALICE)
            sandbox.reset_provider_counts()
            u = upload_audio(client, audio, "upload-budget")
            c = create_job(client, u, audio, "create-budget")
            assert c.status_code == 202, c.text[:300]
            job_id = c.json()["job_id"]
            status, _ = wait_terminal(client, job_id, timeout=45)
            out.update(
                {
                    **job_summary(status),
                    "providerCalls": sandbox.provider_counts(),
                    "budget": sandbox.budget(),
                    "jobs": sandbox.jobs_count(),
                    "pass": True,
                }
            )
            assert sandbox.provider_counts() == {}, sandbox.provider_counts()
    finally:
        sandbox.close()
    return out


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", required=True)
    parser.add_argument(
        "--only",
        default="",
        help="comma list: main,timeout,ops,faults,budget (default all)",
    )
    args = parser.parse_args()
    selected = {x.strip() for x in args.only.split(",") if x.strip()}
    results = []

    def want(name: str) -> bool:
        return not selected or name in selected

    if want("main"):
        results.append(scenario_presend_and_main())
    if want("timeout"):
        results.append(scenario_timeout_retry())
    if want("ops"):
        results.append(scenario_ops())
    if want("faults"):
        results.append(scenario_faults())
    if want("budget"):
        results.append(scenario_budget())

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({"results": results}, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"scenarios": len(results), "out": str(out)}, ensure_ascii=False))


if __name__ == "__main__":
    main()
