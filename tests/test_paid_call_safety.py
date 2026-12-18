"""Deterministic mock-provider tests for the G4-B no-paid-retry invariant."""

from __future__ import annotations

import asyncio
import json
import sys
from contextlib import closing
from pathlib import Path

import httpx
import pytest

from pocket48_summarizer.app import create_app
from pocket48_summarizer.auth import AuthRepository, hash_password
from pocket48_summarizer.config import Settings
from pocket48_summarizer.db import Database
from pocket48_summarizer.mobile import budget
from pocket48_summarizer.mobile.analysis import MobileAnalysis
from pocket48_summarizer.mobile.api import MobileService
from pocket48_summarizer.mobile.schemas import Provenance
from pocket48_summarizer.mobile.worker import MobileWorker
from pocket48_summarizer.repository import JobRepository
from pocket48_summarizer.services import ApplicationServices

DOCS = Path(__file__).parents[1] / "docs/phase-11.1"
SAMPLE = json.loads((DOCS / "examples.json").read_text())
BASE = "https://testserver/api/mobile/v1/"
KEY = {"Idempotency-Key": "same"}
PASSWORD = "test-password-only"


class Store:
    def __init__(self):
        self.headers = {}
        self.objects = {}

    def sign(self, key, headers, seconds):
        self.headers[key] = {k.lower(): v for k, v in headers.items()}
        return "https://example.invalid/" + key + "?signature=sensitive"

    def put(self, key, size=12000000):
        self.objects[key] = {**self.headers[key], "content-length": str(size)}

    async def head(self, key):
        return self.objects.get(key)

    async def delete(self, key):
        self.objects.pop(key, None)


class Adapter:
    provenance = Provenance.model_validate(SAMPLE["Result"]["provenance"])
    sample_rates = (44100,)
    channels = (2,)
    highlights = True

    async def execute(self, stage, operation_id, inputs):
        raise AssertionError("fake adapter must be replaced before running")


class AsyncTransport(httpx.AsyncBaseTransport):
    def __init__(self, handler):
        self.handler = handler

    async def handle_async_request(self, request):
        return await self.handler(request)


def _llm(request, answer, *, usage=(60, 21), finish_reason="stop", status=200):
    if status != 200:
        return httpx.Response(status, json={}, request=request)
    content = answer if isinstance(answer, str) else json.dumps(answer)
    body = {
        "choices": [
            {
                "finish_reason": finish_reason,
                "message": {"content": content},
            }
        ]
    }
    if usage is not None:
        body["usage"] = {
            "prompt_tokens": usage[0],
            "completion_tokens": usage[1],
            "total_tokens": sum(usage),
        }
    return httpx.Response(200, headers={"x-request-id": "provider_123"}, json=body, request=request)


class Provider:
    def __init__(self, settings):
        self.settings = settings
        self.calls = []
        self.bodies = []
        self.transcriptions = 0
        self.summaries = 0
        self.highlights = 0
        self.sentences = [
            {"begin_time": 100, "end_time": 500, "text": "示例"}
        ]
        self.remote_calls = 0
        self.remote_first_503 = False
        self.summary_responder = None
        self.highlight_responder = None
        self.transport = AsyncTransport(self.handle)

    async def handle(self, request):
        path = request.url.path
        self.calls.append(path)
        if path.endswith("/transcription"):
            self.transcriptions += 1
            return httpx.Response(
                200,
                json={"output": {"task_id": "remote1", "task_status": "PENDING"}},
                request=request,
            )
        if path.endswith("/remote1"):
            self.remote_calls += 1
            if self.remote_first_503 and self.remote_calls == 1:
                return httpx.Response(503, json={}, request=request)
            return httpx.Response(
                200,
                json={
                    "output": {
                        "task_id": "remote1",
                        "task_status": "SUCCEEDED",
                        "results": [
                            {
                                "subtask_status": "SUCCEEDED",
                                "transcription_url": f"https://{self.settings.mobile_result_host}/result",
                            }
                        ],
                    }
                },
                request=request,
            )
        if path == "/result":
            return httpx.Response(
                200,
                json={
                    "transcripts": [
                        {"channel_id": 0, "sentences": self.sentences}
                    ]
                },
                request=request,
            )
        assert path.endswith("/chat/completions")
        body = json.loads(request.content)
        self.bodies.append(body)
        rows = json.loads(body["messages"][1]["content"])
        if rows and isinstance(rows[0], dict) and "main" in rows[0]:
            self.highlights += 1
            if self.highlight_responder:
                return await self.highlight_responder(request, rows)
            main = next(r["id"] for r in rows if r.get("main"))
            return _llm(
                request,
                {
                    "events": [
                        {
                            "title": "问答",
                            "category": "interaction",
                            "reason": "回答问题",
                            "refs": [main],
                            "has_setup": True,
                            "has_outcome": True,
                            "interest": 3,
                        }
                    ]
                },
            )
        self.summaries += 1
        if self.summary_responder:
            return await self.summary_responder(request, rows)
        return _llm(
            request,
            {
                "overview": "概述",
                "chapters": [
                    {"title": "介绍", "description": "示例", "evidence": [rows[0]["id"]]}
                ],
            },
        )


def _settings(tmp_path):
    return Settings(
        _env_file=None,
        data_dir=tmp_path,
        ffmpeg_path=sys.executable,
        enable_worker=False,
        aliyun_access_key_id="test-id",
        aliyun_access_key_secret="test-secret",
        aliyun_oss_endpoint="https://oss-cn-beijing.aliyuncs.com",
        aliyun_oss_bucket="test-bucket",
        dashscope_api_key="test-dashscope",
        llm_base_url="https://llm.example/v1",
        llm_api_key="test-llm",
        llm_model="test-model",
        external_retry_attempts=1,
        mobile_api_enabled=True,
        auth_required=True,
        mobile_oss_verified=False,
        mobile_highlights_enabled=True,
        mobile_highlight_reanalysis_enabled=True,
    )


@pytest.fixture
async def paid(tmp_path):
    settings = _settings(tmp_path)
    settings.prepare_directories()
    database = Database(settings.database_path)
    database.initialize()
    auth = AuthRepository(database)
    auth.create_user("alice", "alice", hash_password(PASSWORD), is_admin=False)
    store = Store()
    service = MobileService(settings, database, store, Adapter())
    repository = JobRepository(database)
    app = create_app(
        settings, ApplicationServices(repository=repository, mobile=service)
    )
    provider = Provider(settings)
    store.sign_read = lambda key: "https://media.example.invalid/test"
    adapter = MobileAnalysis(settings, store)
    adapter.transport = provider.transport
    service.adapter = service.worker.adapter = adapter
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=BASE
    ) as client:
        response = await client.post(
            "auth/login", json={"username": "alice", "password": PASSWORD}
        )
        assert response.status_code == 200
        client.headers["Authorization"] = "Bearer " + response.json()["access_token"]
        yield client, service, settings, provider, store, repository


async def _create(client, service, *, highlights=True):
    grant = (
        await client.post("uploads/audio", headers=KEY, json=SAMPLE["Declare"])
    ).json()
    service.store.put(grant["object_key"])
    assert (
        await client.post(f"uploads/audio/{grant['upload_id']}/complete")
    ).status_code == 200
    payload = {
        **SAMPLE["Create"],
        "upload_id": grant["upload_id"],
        "options": {"language": "zh", "highlights": highlights},
    }
    created = await client.post("analysis-jobs", headers=KEY, json=payload)
    assert created.status_code == 202, created.text
    return "analysis-jobs/" + created.json()["job_id"]


def _assert_budget_consistent(database):
    snap = budget.snapshot(database)
    ledger = snap["ledger"]
    calls = snap["calls"]
    assert ledger is not None
    assert ledger["currency"] == "CNY"
    assert ledger["limit_micros"] == 5_000_000
    assert ledger["reserved_micros"] == sum(
        c["reserved_micros"] for c in calls if c["state"] == "calling"
    )
    assert ledger["unknown_micros"] == sum(
        c["reserved_micros"] for c in calls if c["state"] == "unknown"
    )
    assert ledger["spent_micros"] == sum(
        c["actual_micros"] for c in calls if c["state"] == "settled"
    )
    assert ledger["spent_micros"] + ledger["reserved_micros"] + ledger["unknown_micros"] <= ledger["limit_micros"]
    return snap


async def _run(service, count=4):
    for _ in range(count):
        if not await service.worker.run_one():
            break


@pytest.mark.parametrize(
    ("mode", "expected_code", "expected_http", "expected_state", "expected_error"),
    [
        ("429", "highlight_rate_limited", 429, "failed", "highlight_rate_limited"),
        ("json", "highlight_invalid", 200, "failed", "highlight_invalid"),
        ("schema", "highlight_invalid", 200, "failed", "highlight_invalid"),
        ("truncated", "highlight_invalid", 200, "failed", "highlight_invalid"),
        ("timeout", "highlight_outcome_unknown", None, "unknown", "highlight_outcome_unknown"),
        ("5xx", "highlight_outcome_unknown", 503, "unknown", "highlight_outcome_unknown"),
    ],
)
async def test_highlight_failures_make_exactly_one_provider_request(
    paid, mode, expected_code, expected_http, expected_state, expected_error
):
    client, service, settings, provider, store, repository = paid

    async def responder(request, rows):
        if mode == "429":
            return httpx.Response(429, json={}, request=request)
        if mode == "json":
            return _llm(request, "not-json")
        if mode == "schema":
            return _llm(request, {"events": [{"bad": 1}]})
        if mode == "truncated":
            return _llm(request, "{}", finish_reason="length")
        if mode == "timeout":
            raise httpx.ReadTimeout("timeout")
        return httpx.Response(503, json={}, request=request)

    provider.highlight_responder = responder
    path = await _create(client, service)
    await _run(service, 4)
    status = (await client.get(path)).json()
    assert status["status"] == "partial_failed"
    assert status["error"]["code"] == expected_error
    assert not status["error"]["retryable"]
    assert provider.transcriptions == 1
    assert provider.summaries == 1
    assert provider.highlights == 1
    assert provider.calls.count("/v1/chat/completions") == 2
    # Both retry click and repeated worker recovery cannot issue another request.
    for _ in range(2):
        assert (await client.post(path + "/retry", headers={"Idempotency-Key": "retry"})).status_code == 409
    assert not await service.worker.run_one()
    assert (await client.post(path + "/retry", headers={"Idempotency-Key": "other"})).status_code == 409
    assert provider.highlights == 1 and provider.calls.count("/v1/chat/completions") == 2
    with closing(service.repo.db.connect()) as db:
        calls = db.execute(
            "SELECT state FROM mobile_highlight_calls"
        ).fetchall()
        diagnostics = db.execute(
            "SELECT http_status,failure_code FROM mobile_highlight_diagnostics"
        ).fetchall()
    assert [r[0] for r in calls] == [expected_state]
    assert len(diagnostics) == 1 and diagnostics[0][0] == expected_http
    snap = _assert_budget_consistent(service.repo.db)
    highlight_budget = [c for c in snap["calls"] if c["stage"] == "highlight"]
    assert len(highlight_budget) == 1
    if mode in ("json", "schema", "truncated"):
        # HTTP 200 with provider usage is a known failure whose actual cost is settled.
        assert highlight_budget[0]["state"] == "settled"
        assert snap["ledger"]["unknown_micros"] == 0
        assert snap["ledger"]["spent_micros"] > 0
    else:
        assert highlight_budget[0]["state"] == "unknown"
        assert snap["ledger"]["unknown_micros"] == highlight_budget[0]["reserved_micros"]
    assert snap["ledger"]["reserved_micros"] == 0


@pytest.mark.parametrize(
    ("mode", "expected_code", "expected_state", "expected_error"),
    [
        ("429", "summary_invalid", "failed", "summary_invalid"),
        ("json", "summary_invalid", "failed", "summary_invalid"),
        ("schema", "summary_invalid", "failed", "summary_invalid"),
        ("truncated", "summary_invalid", "failed", "summary_invalid"),
        ("timeout", "summary_outcome_unknown", "unknown", "summary_outcome_unknown"),
        ("5xx", "summary_outcome_unknown", "unknown", "summary_outcome_unknown"),
    ],
)
async def test_summary_failures_make_exactly_one_provider_request(
    paid, mode, expected_code, expected_state, expected_error
):
    client, service, settings, provider, store, repository = paid

    async def responder(request, rows):
        if mode == "429":
            return httpx.Response(429, json={}, request=request)
        if mode == "json":
            return _llm(request, "not-json")
        if mode == "schema":
            return _llm(request, {"overview": "x"})
        if mode == "truncated":
            return _llm(request, "{}", finish_reason="length")
        if mode == "timeout":
            raise httpx.ReadTimeout("timeout")
        return httpx.Response(503, json={}, request=request)

    provider.summary_responder = responder
    path = await _create(client, service, highlights=False)
    await _run(service, 4)
    status = (await client.get(path)).json()
    assert status["status"] == "partial_failed"
    assert status["error"]["code"] == expected_error
    assert not status["error"]["retryable"]
    assert provider.summaries == 1 and provider.transcriptions == 1
    assert provider.calls.count("/v1/chat/completions") == 1
    assert (await client.post(path + "/retry", headers={"Idempotency-Key": "retry"})).status_code == 409
    assert not await service.worker.run_one()
    assert provider.summaries == 1
    with closing(service.repo.db.connect()) as db:
        nodes = db.execute("SELECT state FROM mobile_summary_nodes").fetchall()
    assert [r[0] for r in nodes] == [expected_state]
    snap = _assert_budget_consistent(service.repo.db)
    summary_budget = [c for c in snap["calls"] if c["stage"] == "summary"]
    assert len(summary_budget) == 1
    if mode in ("json", "schema", "truncated"):
        assert summary_budget[0]["state"] == "settled"
        assert snap["ledger"]["unknown_micros"] == 0
        assert snap["ledger"]["spent_micros"] > 0
    else:
        assert summary_budget[0]["state"] == "unknown"
        assert snap["ledger"]["unknown_micros"] == summary_budget[0]["reserved_micros"]
    assert snap["ledger"]["reserved_micros"] == 0


async def test_parallel_partial_failure_drains_peers_caches_success_and_never_retries(paid):
    client, service, settings, provider, store, repository = paid
    provider.sentences = [
        {"begin_time": 1000, "end_time": 1500, "text": "块0"},
        {"begin_time": 370000, "end_time": 371000, "text": "块1"},
        {"begin_time": 740000, "end_time": 741000, "text": "块2"},
    ]
    entered = 0
    three = asyncio.Event()

    async def responder(request, rows):
        nonlocal entered
        block = next(r["text"] for r in rows if r.get("main"))
        entered += 1
        if entered >= 3:
            three.set()
        if block == "块0":
            await asyncio.wait_for(three.wait(), 5)
            return httpx.Response(503, json={}, request=request)
        await asyncio.sleep(0.02)
        main = next(r["id"] for r in rows if r.get("main"))
        return _llm(
            request,
            {
                "events": [
                    {
                        "title": "问答",
                        "category": "interaction",
                        "reason": "回答",
                        "refs": [main],
                        "has_setup": True,
                        "has_outcome": True,
                        "interest": 3,
                    }
                ]
            },
        )

    provider.highlight_responder = responder
    path = await _create(client, service)
    await _run(service, 4)
    status = (await client.get(path)).json()
    assert status["status"] == "partial_failed"
    assert status["error"]["code"] == "highlight_outcome_unknown"
    assert entered == 3 and provider.highlights == 3
    # Three summary batches + one merge call for widely spaced segments.
    assert provider.summaries == 4
    assert provider.calls.count("/v1/chat/completions") == 7
    assert (await client.post(path + "/retry", headers={"Idempotency-Key": "retry"})).status_code == 409
    assert not await service.worker.run_one()
    assert provider.highlights == 3 and entered == 3
    with closing(service.repo.db.connect()) as db:
        call_rows = db.execute(
            "SELECT block_no,state,COUNT(*) OVER () FROM mobile_highlight_calls ORDER BY block_no"
        ).fetchall()
        cached = db.execute(
            "SELECT block_no FROM mobile_highlight_blocks WHERE payload_json IS NOT NULL ORDER BY block_no"
        ).fetchall()
    assert [(r[0], r[1]) for r in call_rows] == [
        (0, "unknown"),
        (1, "done"),
        (2, "done"),
    ]
    assert [r[0] for r in cached] == [1, 2]
    snap = _assert_budget_consistent(service.repo.db)
    hl = [c for c in snap["calls"] if c["stage"] == "highlight"]
    assert len(hl) == 3
    assert sorted(c["state"] for c in hl) == ["settled", "settled", "unknown"]
    assert snap["ledger"]["reserved_micros"] == 0


async def test_worker_restart_during_highlight_call_never_resends(paid):
    client, service, settings, provider, store, repository = paid
    entered = asyncio.Event()
    release = asyncio.Event()

    async def hanging(request, rows):
        entered.set()
        try:
            await asyncio.wait_for(release.wait(), 5)
        finally:
            pass
        return _llm(request, {"events": []})

    provider.highlight_responder = hanging
    path = await _create(client, service)
    clock = [service.repo.clock()]
    service.repo.clock = lambda: clock[0]
    await _run(service, 3)  # transcribing + normalizing + summarizing
    task = asyncio.create_task(service.worker.run_one())
    await asyncio.wait_for(entered.wait(), 5)
    assert provider.highlights == 1
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    snap = _assert_budget_consistent(service.repo.db)
    assert snap["ledger"]["reserved_micros"] > 0
    clock[0] += 100_000
    budget.recover_after_restart(service.repo.db, clock[0])
    frozen = _assert_budget_consistent(service.repo.db)
    assert frozen["ledger"]["reserved_micros"] == 0
    assert frozen["ledger"]["unknown_micros"] > 0
    restarted = MobileWorker(settings, service.repo, service.store, service.worker.adapter)
    assert await restarted.run_one()
    status = (await client.get(path)).json()
    assert status["status"] == "partial_failed"
    assert status["error"]["code"] == "highlight_outcome_unknown"
    assert not status["error"]["retryable"]
    assert provider.highlights == 1 and provider.calls.count("/v1/chat/completions") == 2
    assert (await client.post(path + "/retry", headers={"Idempotency-Key": "retry"})).status_code == 409
    assert not await restarted.run_one()
    assert provider.highlights == 1
    _assert_budget_consistent(service.repo.db)


async def test_lease_expiry_during_summary_call_never_resends(paid):
    client, service, settings, provider, store, repository = paid
    entered = asyncio.Event()
    release = asyncio.Event()

    async def hanging(request, rows):
        entered.set()
        await asyncio.wait_for(release.wait(), 5)
        return _llm(
            request,
            {
                "overview": "概述",
                "chapters": [
                    {"title": "介绍", "description": "示例", "evidence": [rows[0]["id"]]}
                ],
            },
        )

    provider.summary_responder = hanging
    path = await _create(client, service)
    clock = [service.repo.clock()]
    service.repo.clock = lambda: clock[0]
    await _run(service, 2)  # transcribing + normalizing
    task = asyncio.create_task(service.worker.run_one())
    await asyncio.wait_for(entered.wait(), 5)
    assert provider.summaries == 1
    clock[0] += 91_000
    other = MobileWorker(settings, service.repo, service.store, service.worker.adapter)
    assert await other.run_one()
    status = (await client.get(path)).json()
    assert status["status"] == "partial_failed"
    assert status["error"]["code"] == "summary_outcome_unknown"
    assert not status["error"]["retryable"]
    assert provider.summaries == 1
    assert (await client.post(path + "/retry", headers={"Idempotency-Key": "retry"})).status_code == 409
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    release.set()
    assert provider.summaries == 1
    snap = _assert_budget_consistent(service.repo.db)
    assert snap["ledger"]["reserved_micros"] == 0
    assert snap["ledger"]["unknown_micros"] > 0


async def test_asr_poll_resume_and_duplicate_retry_never_resubmit(paid):
    client, service, settings, provider, store, repository = paid
    provider.remote_first_503 = True
    path = await _create(client, service, highlights=False)
    assert await service.worker.run_one()  # transcribing poll gets 503
    status = (await client.get(path)).json()
    assert status["status"] == "failed"
    assert status["error"]["code"] == "result_fetch_failed"
    assert status["error"]["retryable"]
    assert provider.transcriptions == 1
    assert (await client.post(path + "/retry", headers={"Idempotency-Key": "retry"})).status_code == 202
    assert (await client.post(path + "/retry", headers={"Idempotency-Key": "retry"})).status_code == 202
    assert (await client.post(path + "/retry", headers={"Idempotency-Key": "other"})).status_code == 409
    await _run(service, 5)
    assert (await client.get(path)).json()["status"] == "completed"
    assert provider.transcriptions == 1
    assert provider.remote_calls == 2
    assert provider.summaries == 1
    assert provider.calls.count("/v1/chat/completions") == 1
    snap = _assert_budget_consistent(service.repo.db)
    assert snap["ledger"]["reserved_micros"] == 0
    asr = [c for c in snap["calls"] if c["stage"] == "asr"]
    assert len(asr) == 1 and asr[0]["state"] == "unknown"


async def test_mobile_llm_requests_use_provider_enforced_max_completion_tokens(paid):
    client, service, settings, provider, store, repository = paid
    path = await _create(client, service, highlights=True)
    await _run(service, 5)
    assert (await client.get(path)).json()["status"] == "completed"
    assert len(provider.bodies) == 2
    limits = sorted(body["max_completion_tokens"] for body in provider.bodies)
    assert limits == [1536, 2048]
    assert all("max_tokens" not in body for body in provider.bodies)
    snap = _assert_budget_consistent(service.repo.db)
    # Summary/highlight reservations use requested max_completion_tokens + 10 tolerance.
    assert snap["ledger"]["spent_micros"] > 0
    assert snap["ledger"]["spent_micros"] < 1_000_000


async def test_app_recovery_and_duplicate_actions_do_not_issue_new_requests(paid):
    client, service, settings, provider, store, repository = paid
    path = await _create(client, service, highlights=True)
    await _run(service, 5)
    assert (await client.get(path)).json()["status"] == "completed"
    assert provider.transcriptions == 1
    assert provider.summaries == 1 and provider.highlights == 1
    before = list(provider.calls)
    for _ in range(3):
        assert (await client.get(path)).status_code == 200
        assert (await client.get(path + "/result")).status_code == 200
    await client.post("auth/login", json={"username": "alice", "password": PASSWORD})
    assert (await client.get(path + "/result")).status_code == 200
    assert not await service.worker.run_one()
    assert (await client.post(path + "/retry", headers={"Idempotency-Key": "retry"})).status_code == 409
    assert provider.calls == before
    _assert_budget_consistent(service.repo.db)
