"""Deterministic mock-provider tests for the G4-B no-paid-retry invariant."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import textwrap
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


_UNSET = object()


def _llm(
    request,
    answer,
    *,
    usage=(60, 21),
    raw_usage=_UNSET,
    finish_reason="stop",
    status=200,
):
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
    if raw_usage is not _UNSET:
        body["usage"] = raw_usage
    elif usage is not None:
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
        self.transcription_error = None
        self.summary_responder = None
        self.highlight_responder = None
        self.transport = AsyncTransport(self.handle)

    async def handle(self, request):
        path = request.url.path
        self.calls.append(path)
        if path.endswith("/transcription"):
            self.transcriptions += 1
            if self.transcription_error is not None:
                raise self.transcription_error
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
        ("semantic", "highlight_invalid", 200, "failed", "highlight_invalid"),
        ("truncated", "highlight_invalid", 200, "failed", "highlight_invalid"),
        ("timeout", "highlight_outcome_unknown", None, "unknown", "highlight_outcome_unknown"),
        ("5xx", "highlight_outcome_unknown", 503, "unknown", "highlight_outcome_unknown"),
    ],
)
async def test_highlight_failures_make_exactly_one_provider_request(
    paid, mode, expected_code, expected_http, expected_state, expected_error
):
    client, service, _settings, provider, _store, _repository = paid

    async def responder(request, rows):
        if mode == "429":
            return httpx.Response(429, json={}, request=request)
        if mode == "json":
            return _llm(request, "not-json")
        if mode == "schema":
            return _llm(request, {"events": [{"bad": 1}]})
        if mode == "semantic":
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
                            "anchor": "missing-anchor",
                            "has_setup": True,
                            "has_outcome": True,
                            "interest": 3,
                        }
                    ]
                },
            )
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
    if mode in ("json", "schema", "semantic", "truncated"):
        # HTTP 200 with provider usage is a known failure whose actual cost is settled.
        assert highlight_budget[0]["state"] == "settled"
        assert snap["ledger"]["unknown_micros"] == 0
        assert snap["ledger"]["spent_micros"] > 0
    else:
        assert highlight_budget[0]["state"] == "unknown"
        assert snap["ledger"]["unknown_micros"] == highlight_budget[0]["reserved_micros"]
    assert snap["ledger"]["reserved_micros"] == 0


@pytest.mark.parametrize(
    ("mode", "expected_code", "expected_state", "expected_error", "expected_diagnostic"),
    [
        ("429", "summary_invalid", "failed", "summary_invalid", "http_429"),
        ("json", "summary_invalid", "failed", "summary_invalid", "llm_invalid_json"),
        ("schema", "summary_invalid", "failed", "summary_invalid", "schema_invalid"),
        ("semantic", "summary_invalid", "failed", "summary_invalid", "evidence_invalid"),
        (
            "truncated",
            "summary_invalid",
            "failed",
            "summary_invalid",
            "llm_output_truncated",
        ),
        (
            "timeout",
            "summary_outcome_unknown",
            "unknown",
            "summary_outcome_unknown",
            "timeout",
        ),
        (
            "5xx",
            "summary_outcome_unknown",
            "unknown",
            "summary_outcome_unknown",
            "http_503",
        ),
    ],
)
async def test_summary_failures_make_exactly_one_provider_request(
    paid, mode, expected_code, expected_state, expected_error, expected_diagnostic, caplog
):
    client, service, _settings, provider, _store, _repository = paid

    async def responder(request, rows):
        if mode == "429":
            return httpx.Response(429, json={}, request=request)
        if mode == "json":
            return _llm(request, "not-json")
        if mode == "schema":
            return _llm(request, {"overview": "x"})
        if mode == "semantic":
            return _llm(
                request,
                {
                    "overview": "概述",
                    "chapters": [
                        {
                            "title": "介绍",
                            "description": "示例",
                            "evidence": ["missing-segment"],
                        }
                    ],
                },
            )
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
        nodes = db.execute(
            "SELECT state,error_code FROM mobile_summary_nodes"
        ).fetchall()
    assert [r[0] for r in nodes] == [expected_state]
    assert [r[1] for r in nodes] == [expected_diagnostic]
    assert any(
        f"Mobile stage failed: stage=summarizing code={expected_error}"
        in record.getMessage()
        for record in caplog.records
    )
    snap = _assert_budget_consistent(service.repo.db)
    summary_budget = [c for c in snap["calls"] if c["stage"] == "summary"]
    assert len(summary_budget) == 1
    if mode in ("json", "schema", "semantic", "truncated"):
        assert summary_budget[0]["state"] == "settled"
        assert snap["ledger"]["unknown_micros"] == 0
        assert snap["ledger"]["spent_micros"] > 0
    else:
        assert summary_budget[0]["state"] == "unknown"
        assert snap["ledger"]["unknown_micros"] == summary_budget[0]["reserved_micros"]
    assert snap["ledger"]["reserved_micros"] == 0


async def test_parallel_partial_failure_drains_peers_caches_success_and_never_retries(paid):
    client, service, _settings, provider, _store, _repository = paid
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
    client, service, settings, provider, _store, _repository = paid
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
    client, service, settings, provider, _store, _repository = paid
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
    client, service, _settings, provider, _store, _repository = paid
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
    client, service, _settings, provider, _store, _repository = paid
    path = await _create(client, service, highlights=True)
    await _run(service, 5)
    assert (await client.get(path)).json()["status"] == "completed"
    assert len(provider.bodies) == 2
    limits = sorted(body["max_completion_tokens"] for body in provider.bodies)
    assert limits == [8192, 8192]
    assert all("max_tokens" not in body for body in provider.bodies)
    snap = _assert_budget_consistent(service.repo.db)
    highlight_body = next(
        body
        for body in provider.bodies
        if "main" in json.loads(body["messages"][1]["content"])[0]
    )
    highlight_call = next(c for c in snap["calls"] if c["stage"] == "highlight")
    highlight_settings = _settings.model_copy(
        update={
            "llm_max_output_tokens": 8192,
            "llm_token_limit_field": "max_completion_tokens",
        }
    )
    assert highlight_call["reserved_micros"] == budget.llm_quote_micros(
        highlight_settings,
        highlight_body["messages"][0]["content"],
        highlight_body["messages"][1]["content"],
    )
    # Summary/highlight reservations use requested max_completion_tokens + 10 tolerance.
    assert snap["ledger"]["spent_micros"] > 0
    assert snap["ledger"]["spent_micros"] < 1_000_000


def _summary_answer(rows):
    return {
        "overview": "概述",
        "chapters": [
            {"title": "介绍", "description": "示例", "evidence": [rows[0]["id"]]}
        ],
    }


def _highlight_answer(rows):
    main = next(r["id"] for r in rows if r.get("main"))
    return {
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
    }


@pytest.mark.parametrize(
    "usage_mode",
    ["missing_usage", "usage_wrong_type", "field_wrong_type", "missing_completion"],
)
@pytest.mark.parametrize("target", ["summary", "highlight"])
async def test_missing_or_invalid_usage_freezes_budget_and_never_resends(
    paid, target, usage_mode
):
    client, service, settings, provider, _store, _repository = paid

    def usage_kwargs():
        if usage_mode == "missing_usage":
            return {"usage": None}
        if usage_mode == "usage_wrong_type":
            return {"raw_usage": "invalid"}
        if usage_mode == "field_wrong_type":
            return {
                "raw_usage": {
                    "prompt_tokens": "60",
                    "completion_tokens": 21,
                    "total_tokens": 81,
                }
            }
        return {"raw_usage": {"prompt_tokens": 60, "total_tokens": 81}}

    if target == "summary":

        async def responder(request, rows):
            return _llm(request, _summary_answer(rows), **usage_kwargs())

        provider.summary_responder = responder
    else:

        async def responder(request, rows):
            return _llm(request, _highlight_answer(rows), **usage_kwargs())

        provider.highlight_responder = responder

    path = await _create(client, service, highlights=target == "highlight")
    await _run(service, 5)
    status = (await client.get(path)).json()
    assert status["status"] == "completed"
    assert provider.transcriptions == 1
    assert provider.summaries == 1
    if target == "summary":
        assert provider.highlights == 0
        assert provider.calls.count("/v1/chat/completions") == 1
    else:
        assert provider.highlights == 1
        assert provider.calls.count("/v1/chat/completions") == 2
    with closing(service.repo.db.connect()) as db:
        if target == "summary":
            nodes = db.execute("SELECT state FROM mobile_summary_nodes").fetchall()
            assert [r[0] for r in nodes] == ["done"]
            calls = db.execute(
                "SELECT stage,state FROM mobile_budget_calls ORDER BY id"
            ).fetchall()
            assert [tuple(r) for r in calls] == [
                ("asr", "settled"),
                ("summary", "unknown"),
            ]
        else:
            calls = db.execute(
                "SELECT state FROM mobile_highlight_calls"
            ).fetchall()
            assert [r[0] for r in calls] == ["done"]
            cached = db.execute(
                "SELECT count(*) FROM mobile_highlight_blocks WHERE payload_json IS NOT NULL"
            ).fetchone()[0]
            assert cached >= 1
            budget_rows = db.execute(
                "SELECT stage,state FROM mobile_budget_calls ORDER BY id"
            ).fetchall()
            assert [tuple(r) for r in budget_rows] == [
                ("asr", "settled"),
                ("summary", "settled"),
                ("highlight", "unknown"),
            ]
    snap = _assert_budget_consistent(service.repo.db)
    ledger = snap["ledger"]
    target_row = [c for c in snap["calls"] if c["stage"] == target]
    assert len(target_row) == 1
    assert target_row[0]["state"] == "unknown"
    assert target_row[0]["actual_micros"] is None
    assert ledger["reserved_micros"] == 0
    assert ledger["unknown_micros"] == target_row[0]["reserved_micros"]
    asr_actual = budget.asr_actual_micros(settings, 901_000)
    if target == "summary":
        assert ledger["spent_micros"] == asr_actual
    else:
        assert ledger["spent_micros"] > asr_actual
    # Repeated worker execution / retry never re-contacts the provider or releases unknown.
    unknown_before = ledger["unknown_micros"]
    before = list(provider.calls)
    assert not await service.worker.run_one()
    assert (
        await client.post(path + "/retry", headers={"Idempotency-Key": "retry"})
    ).status_code == 409
    assert provider.calls == before
    again = _assert_budget_consistent(service.repo.db)
    assert again["ledger"]["unknown_micros"] == unknown_before
    assert again["ledger"]["reserved_micros"] == 0


@pytest.mark.parametrize("target", ["summary", "highlight"])
async def test_generic_transport_error_is_unknown_and_never_resends(paid, target):
    client, service, _settings, provider, _store, _repository = paid

    async def failing(request, rows):
        raise httpx.ConnectError("connection refused")

    if target == "summary":
        provider.summary_responder = failing
    else:
        provider.highlight_responder = failing
    path = await _create(client, service, highlights=target == "highlight")
    await _run(service, 4)
    status = (await client.get(path)).json()
    assert status["status"] == "partial_failed"
    assert status["error"]["code"] == (
        "summary_outcome_unknown"
        if target == "summary"
        else "highlight_outcome_unknown"
    )
    assert not status["error"]["retryable"]
    assert provider.transcriptions == 1
    assert provider.calls.count("/v1/chat/completions") == (
        1 if target == "summary" else 2
    )
    with closing(service.repo.db.connect()) as db:
        if target == "summary":
            rows = db.execute("SELECT state FROM mobile_summary_nodes").fetchall()
            assert [r[0] for r in rows] == ["unknown"]
        else:
            rows = db.execute("SELECT state FROM mobile_highlight_calls").fetchall()
            assert [r[0] for r in rows] == ["unknown"]
    snap = _assert_budget_consistent(service.repo.db)
    target_row = [c for c in snap["calls"] if c["stage"] == target]
    assert len(target_row) == 1 and target_row[0]["state"] == "unknown"
    assert snap["ledger"]["reserved_micros"] == 0
    assert snap["ledger"]["unknown_micros"] == target_row[0]["reserved_micros"]
    before = list(provider.calls)
    assert not await service.worker.run_one()
    assert (
        await client.post(path + "/retry", headers={"Idempotency-Key": "retry"})
    ).status_code == 409
    assert provider.calls == before
    assert _assert_budget_consistent(service.repo.db)["ledger"]["unknown_micros"] == snap["ledger"]["unknown_micros"]


async def test_asr_unknown_submit_without_remote_id_survives_restart_without_resubmit(paid):
    client, service, settings, provider, _store, _repository = paid
    provider.transcription_error = httpx.ReadTimeout("response timeout after submit")
    clock = [service.repo.clock()]
    service.repo.clock = lambda: clock[0]
    path = await _create(client, service, highlights=False)
    assert await service.worker.run_one()
    status = (await client.get(path)).json()
    assert status["status"] == "failed"
    assert status["error"]["code"] == "remote_outcome_unknown"
    assert not status["error"]["retryable"]
    assert provider.transcriptions == 1
    with closing(service.repo.db.connect()) as db:
        stage = db.execute(
            "SELECT submit_state,remote_id FROM mobile_stages WHERE stage='transcribing'"
        ).fetchone()
    assert tuple(stage) == ("unknown", None)
    snap = _assert_budget_consistent(service.repo.db)
    asr = [c for c in snap["calls"] if c["stage"] == "asr"]
    assert len(asr) == 1 and asr[0]["state"] == "unknown"
    assert snap["ledger"]["reserved_micros"] == 0
    assert snap["ledger"]["unknown_micros"] == asr[0]["reserved_micros"]
    assert snap["ledger"]["spent_micros"] == 0
    # Worker restart and recovery must not release unknown or submit a second ASR task.
    clock[0] += 100_000
    budget.recover_after_restart(service.repo.db, clock[0])
    restarted = MobileWorker(settings, service.repo, service.store, service.worker.adapter)
    assert not await restarted.run_one()
    assert provider.transcriptions == 1
    assert (await client.post(path + "/retry", headers={"Idempotency-Key": "retry"})).status_code == 409
    again = _assert_budget_consistent(service.repo.db)
    assert again["ledger"]["unknown_micros"] == snap["ledger"]["unknown_micros"]
    assert again["ledger"]["reserved_micros"] == 0
    assert again["ledger"]["spent_micros"] == 0


async def test_asr_worker_restart_resumes_same_remote_task_without_new_submission(paid):
    client, service, settings, provider, _store, _repository = paid
    original_handle = provider.handle
    remote_entered = asyncio.Event()
    remote_gets = 0

    async def handler(request):
        nonlocal remote_gets
        if request.url.path.endswith("/remote1"):
            remote_gets += 1
            if remote_gets == 1:
                remote_entered.set()
                await asyncio.Event().wait()
        return await original_handle(request)

    provider.transport = AsyncTransport(handler)
    service.worker.adapter.transport = provider.transport
    clock = [service.repo.clock()]
    service.repo.clock = lambda: clock[0]
    path = await _create(client, service, highlights=False)
    task = asyncio.create_task(service.worker.run_one())
    await asyncio.wait_for(remote_entered.wait(), 5)
    assert provider.transcriptions == 1
    with closing(service.repo.db.connect()) as db:
        stage = db.execute(
            "SELECT submit_state,remote_id FROM mobile_stages WHERE stage='transcribing'"
        ).fetchone()
    assert tuple(stage) == ("submitted", "remote1")
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    snap = _assert_budget_consistent(service.repo.db)
    assert snap["ledger"]["reserved_micros"] > 0 and snap["ledger"]["unknown_micros"] == 0
    clock[0] += 100_000
    budget.recover_after_restart(service.repo.db, clock[0])
    mid = _assert_budget_consistent(service.repo.db)
    assert mid["ledger"]["reserved_micros"] > 0 and mid["ledger"]["unknown_micros"] == 0
    restarted = MobileWorker(settings, service.repo, service.store, service.worker.adapter)
    for _ in range(5):
        if not await restarted.run_one():
            break
    assert (await client.get(path)).json()["status"] == "completed"
    assert provider.transcriptions == 1
    assert remote_gets == 2
    assert provider.summaries == 1
    final = _assert_budget_consistent(service.repo.db)
    asr = [c for c in final["calls"] if c["stage"] == "asr"]
    assert len(asr) == 1 and asr[0]["state"] == "settled"
    assert final["ledger"]["reserved_micros"] == 0
    assert not await restarted.run_one()
    assert provider.transcriptions == 1


def _hanging_asr_transport(provider, entered):
    original_handle = provider.handle
    counter = {"transcriptions": 0}

    async def handler(request):
        if request.url.path.endswith("/transcription"):
            counter["transcriptions"] += 1
            provider.transcriptions = counter["transcriptions"]
            provider.calls.append(request.url.path)
            entered.set()
            await asyncio.Event().wait()
        return await original_handle(request)

    return AsyncTransport(handler), counter


# 以下两个测试限定在进程内协程范围：stop() 模拟 Worker 优雅停止路径，
# run_one().cancel() 模拟进程内任务丢失；它们不能证明操作系统级 SIGTERM/SIGKILL。
# 真实子进程信号覆盖见 test_worker_process_signal_during_asr_submit_*。
async def test_worker_graceful_stop_during_asr_submit_recovers_unknown_without_resubmit(paid):
    """In-process graceful stop (worker.stop) during ASR submit; not an OS signal test."""
    client, service, settings, provider, _store, _repository = paid
    entered = asyncio.Event()
    transport, counter = _hanging_asr_transport(provider, entered)
    provider.transport = transport
    service.worker.adapter.transport = transport
    clock = [service.repo.clock()]
    service.repo.clock = lambda: clock[0]
    path = await _create(client, service, highlights=False)

    await service.worker.start()
    try:
        await asyncio.wait_for(entered.wait(), 5)
        with closing(service.repo.db.connect()) as db:
            stage = db.execute(
                "SELECT submit_state,remote_id FROM mobile_stages WHERE stage='transcribing'"
            ).fetchone()
        assert tuple(stage) == ("submitting", None)
        assert _assert_budget_consistent(service.repo.db)["ledger"]["reserved_micros"] > 0
        await service.worker.stop()
    finally:
        await service.worker.stop()

    assert counter["transcriptions"] == 1
    with closing(service.repo.db.connect()) as db:
        stage = db.execute(
            "SELECT submit_state,remote_id FROM mobile_stages WHERE stage='transcribing'"
        ).fetchone()
    assert tuple(stage) == ("submitting", None)

    clock[0] += 100_000
    restarted = MobileWorker(settings, service.repo, service.store, service.worker.adapter)
    await restarted.start()
    try:
        async with asyncio.timeout(5):
            while True:
                status = (await client.get(path)).json()
                if status["status"] == "failed":
                    break
                await asyncio.sleep(0.025)
    finally:
        await restarted.stop()

    assert status["error"]["code"] == "remote_outcome_unknown"
    assert status["error"]["retryable"] is False
    assert counter["transcriptions"] == 1
    with closing(service.repo.db.connect()) as db:
        stage = db.execute(
            "SELECT submit_state,remote_id FROM mobile_stages WHERE stage='transcribing'"
        ).fetchone()
    assert tuple(stage) == ("unknown", None)
    assert (await client.post(path + "/retry", headers={"Idempotency-Key": "retry"})).status_code == 409
    snap = _assert_budget_consistent(service.repo.db)
    assert snap["ledger"]["reserved_micros"] == 0
    assert snap["ledger"]["unknown_micros"] > 0
    assert not await restarted.run_one()
    assert counter["transcriptions"] == 1


async def test_worker_killed_during_asr_submit_recovers_unknown_without_resubmit(paid):
    """In-process abrupt task cancellation during ASR submit; not an OS SIGKILL test."""
    client, service, settings, provider, _store, _repository = paid
    entered = asyncio.Event()
    transport, counter = _hanging_asr_transport(provider, entered)
    provider.transport = transport
    service.worker.adapter.transport = transport
    clock = [service.repo.clock()]
    service.repo.clock = lambda: clock[0]
    path = await _create(client, service, highlights=False)

    task = asyncio.create_task(service.worker.run_one())
    await asyncio.wait_for(entered.wait(), 5)
    with closing(service.repo.db.connect()) as db:
        stage = db.execute(
            "SELECT submit_state,remote_id FROM mobile_stages WHERE stage='transcribing'"
        ).fetchone()
    assert tuple(stage) == ("submitting", None)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert counter["transcriptions"] == 1

    clock[0] += 100_000
    budget.recover_after_restart(service.repo.db, clock[0])
    restarted = MobileWorker(settings, service.repo, service.store, service.worker.adapter)
    assert await restarted.run_one()
    status = (await client.get(path)).json()
    assert status["status"] == "failed"
    assert status["error"]["code"] == "remote_outcome_unknown"
    assert status["error"]["retryable"] is False
    assert counter["transcriptions"] == 1
    with closing(service.repo.db.connect()) as db:
        stage = db.execute(
            "SELECT submit_state,remote_id FROM mobile_stages WHERE stage='transcribing'"
        ).fetchone()
    assert tuple(stage) == ("unknown", None)
    assert (await client.post(path + "/retry", headers={"Idempotency-Key": "retry"})).status_code == 409
    snap = _assert_budget_consistent(service.repo.db)
    assert snap["ledger"]["reserved_micros"] == 0
    assert snap["ledger"]["unknown_micros"] > 0
    assert not await restarted.run_one()
    assert counter["transcriptions"] == 1


_WORKER_CHILD_SCRIPT = textwrap.dedent(
    """
    import asyncio
    import json
    import os
    import sys
    from contextlib import closing
    from pathlib import Path
    from types import SimpleNamespace

    import httpx

    from pocket48_summarizer import worker_cli
    from pocket48_summarizer.config import Settings
    from pocket48_summarizer.db import Database
    from pocket48_summarizer.mobile.analysis import MobileAnalysis
    from pocket48_summarizer.mobile.repository import MobileRepository
    from pocket48_summarizer.mobile.worker import MobileWorker

    data_dir, database_name, maintenance_dir, marker, call_marker = sys.argv[1:6]
    settings = Settings(
        _env_file=None,
        data_dir=Path(data_dir),
        database_name=database_name,
        maintenance_dir=Path(maintenance_dir),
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
        mobile_oss_verified=True,
        mobile_oss_region="cn-beijing",
        mobile_analysis_enabled=True,
        worker_mode="mobile",
    )
    settings.prepare_directories()
    database = Database(settings.database_path)
    database.initialize()

    class Store:
        def sign_read(self, key):
            return "https://media.example.invalid/test"

        async def head(self, key):
            with closing(database.connect()) as c:
                row = c.execute(
                    "SELECT u.id, u.size_bytes, u.created_ms, j.audio_json "
                    "FROM mobile_uploads u JOIN mobile_jobs j ON j.upload_id=u.id "
                    "WHERE u.object_key=?",
                    (key,),
                ).fetchone()
            if not row:
                return None
            audio = json.loads(row["audio_json"])
            return {
                "content-length": str(row["size_bytes"]),
                "x-oss-meta-upload-id": row["id"],
                "x-oss-meta-sha256": audio["audio_sha256"],
                "content-type": "audio/mp4",
            }

        async def delete(self, key):
            pass

    store = Store()
    adapter = MobileAnalysis(settings, store)
    marker_path = Path(marker)
    call_marker_path = Path(call_marker)

    async def handler(request):
        if request.url.path.endswith("/transcription"):
            with call_marker_path.open("a", encoding="utf-8") as f:
                f.write(str(os.getpid()) + "\\n")
            if not marker_path.exists():
                marker_path.write_text(str(os.getpid()), encoding="utf-8")
                await asyncio.Event().wait()
            return httpx.Response(503, json={}, request=request)
        return httpx.Response(500, json={}, request=request)

    adapter.transport = httpx.MockTransport(handler)
    worker = MobileWorker(settings, MobileRepository(database), store, adapter)
    worker_cli.create_mobile_service = lambda s, d: SimpleNamespace(worker=worker)
    try:
        asyncio.run(worker_cli.run_worker(settings, mode="mobile"))
    except KeyboardInterrupt:
        pass
    """
)


def _child_env() -> dict[str, str]:
    root = Path(__file__).parents[1]
    return {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": os.environ.get("HOME", "/tmp"),
        "PYTHONPATH": str(root / "src"),
        "PYTHONUNBUFFERED": "1",
    }


async def _wait_for_file(path: Path, proc, log_path: Path, timeout: float = 10.0) -> str:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if path.exists():
            return path.read_text(encoding="utf-8")
        if proc.returncode is not None:
            raise AssertionError(
                f"worker exited early rc={proc.returncode}: {log_path.read_text(errors='replace')}"
            )
        await asyncio.sleep(0.05)
    proc.kill()
    await proc.wait()
    raise AssertionError(f"marker timeout: {log_path.read_text(errors='replace')}")


async def _wait_for_job_failed(service, job_id: str, proc, log_path: Path, timeout: float = 10.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        with closing(service.repo.db.connect()) as c:
            row = c.execute("SELECT state FROM mobile_jobs WHERE id=?", (job_id,)).fetchone()
        if row and row[0] == "failed":
            return
        if proc.returncode is not None:
            raise AssertionError(
                f"worker exited early rc={proc.returncode}: {log_path.read_text(errors='replace')}"
            )
        await asyncio.sleep(0.05)
    proc.kill()
    await proc.wait()
    raise AssertionError(f"job did not fail: {log_path.read_text(errors='replace')}")


@pytest.mark.parametrize("signal_name", ["SIGTERM", "SIGKILL"])
async def test_worker_process_signal_during_asr_submit_recovers_unknown_without_resubmit(
    paid, tmp_path, signal_name
):
    """Real OS process signal while ASR submit is in flight (provider transport mocked)."""
    client, service, settings, _provider, _store, _repository = paid
    path = await _create(client, service, highlights=False)
    job_id = path.rsplit("/", 1)[-1]
    script = tmp_path / "worker_child.py"
    script.write_text(_WORKER_CHILD_SCRIPT, encoding="utf-8")
    marker = tmp_path / "submit_in_flight"
    call_marker = tmp_path / "provider_submit_calls"
    data_dir = str(settings.data_dir)
    maintenance_dir = str(settings.maintenance_dir or settings.data_dir)
    args = [data_dir, settings.database_name, maintenance_dir, str(marker), str(call_marker)]

    log1 = tmp_path / "worker1.log"
    log2 = tmp_path / "worker2.log"
    proc1 = proc2 = None
    try:
        with log1.open("ab") as out1:
            proc1 = await asyncio.create_subprocess_exec(
                sys.executable,
                str(script),
                *args,
                cwd=str(tmp_path),
                env=_child_env(),
                stdout=out1,
                stderr=asyncio.subprocess.STDOUT,
            )
        await _wait_for_file(marker, proc1, log1)
        with closing(service.repo.db.connect()) as c:
            stage = c.execute(
                "SELECT submit_state,remote_id FROM mobile_stages WHERE job_id=? AND stage='transcribing'",
                (job_id,),
            ).fetchone()
            ledger_row = c.execute(
                "SELECT reserved_micros,unknown_micros,spent_micros FROM mobile_budget WHERE id=1"
            ).fetchone()
        assert tuple(stage) == ("submitting", None)
        assert ledger_row[0] > 0 and ledger_row[1] == 0 and ledger_row[2] == 0
        reserved_before_signal = ledger_row[0]
        assert call_marker.read_text(encoding="utf-8").count("\n") == 1

        if signal_name == "SIGTERM":
            proc1.terminate()
            expected_rc = 0
        else:
            proc1.kill()
            expected_rc = -9
        await asyncio.wait_for(proc1.wait(), 10)
        assert proc1.returncode == expected_rc, log1.read_text(errors="replace")
        proc1 = None

        # Abrupt death leaves stage submitting + budget calling; a real restart must recover
        # fail-closed to UNKNOWN without another provider submission.
        with closing(service.repo.db.connect()) as c:
            stage = c.execute(
                "SELECT submit_state,remote_id FROM mobile_stages WHERE job_id=? AND stage='transcribing'",
                (job_id,),
            ).fetchone()
            assert tuple(stage) == ("submitting", None)
            c.execute("UPDATE mobile_slots SET lease_until_ms=0 WHERE id=1")
            c.execute("UPDATE mobile_jobs SET lease_until_ms=0 WHERE id=?", (job_id,))
            c.commit()

        with log2.open("ab") as out2:
            proc2 = await asyncio.create_subprocess_exec(
                sys.executable,
                str(script),
                *args,
                cwd=str(tmp_path),
                env=_child_env(),
                stdout=out2,
                stderr=asyncio.subprocess.STDOUT,
            )
        await _wait_for_job_failed(service, job_id, proc2, log2)
        proc2.terminate()
        await asyncio.wait_for(proc2.wait(), 10)
        assert proc2.returncode == 0, log2.read_text(errors="replace")
        proc2 = None

        status = (await client.get(path)).json()
        assert status["status"] == "failed"
        assert status["error"]["code"] == "remote_outcome_unknown"
        assert status["error"]["retryable"] is False
        with closing(service.repo.db.connect()) as c:
            stage = c.execute(
                "SELECT submit_state,remote_id FROM mobile_stages WHERE job_id=? AND stage='transcribing'",
                (job_id,),
            ).fetchone()
        assert tuple(stage) == ("unknown", None)
        # Restarted process never called /transcription again.
        assert call_marker.read_text(encoding="utf-8").count("\n") == 1
        snap = _assert_budget_consistent(service.repo.db)
        assert snap["ledger"]["reserved_micros"] == 0
        assert snap["ledger"]["unknown_micros"] == reserved_before_signal
        assert snap["ledger"]["spent_micros"] == 0
        asr = [c for c in snap["calls"] if c["stage"] == "asr"]
        assert len(asr) == 1 and asr[0]["state"] == "unknown"
        assert asr[0]["reserved_micros"] == snap["ledger"]["unknown_micros"]
        assert (await client.post(path + "/retry", headers={"Idempotency-Key": "retry"})).status_code == 409
    finally:
        for proc in (proc1, proc2):
            if proc is not None and proc.returncode is None:
                proc.kill()
                await proc.wait()


async def test_app_recovery_and_duplicate_actions_do_not_issue_new_requests(paid):
    client, service, _settings, provider, _store, _repository = paid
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


async def test_manual_retry_and_worker_recovery_reuse_original_call_keys(paid):
    client, service, settings, provider, _store, _repository = paid

    async def responder(request, rows):
        return _llm(
            request,
            {
                "overview": "概述",
                "chapters": [
                    {
                        "title": "介绍",
                        "description": "示例",
                        "evidence": ["missing-segment"],
                    }
                ],
            },
        )

    provider.summary_responder = responder
    path = await _create(client, service, highlights=False)
    job_id = path.rsplit("/", 1)[-1]
    await _run(service, 4)
    assert provider.transcriptions == 1 and provider.summaries == 1
    with closing(service.repo.db.connect()) as db:
        before = [
            tuple(row)
            for row in db.execute(
                "SELECT call_key,state FROM mobile_budget_calls ORDER BY id"
            )
        ]
    assert before == [
        (f"asr:{job_id}:transcribing:1", "settled"),
        (f"summary:{job_id}:v1:l0:n0:c1", "settled"),
    ]
    for key in ("retry-1", "retry-2", "retry-3"):
        assert (
            await client.post(
                path + "/retry", headers={"Idempotency-Key": key}
            )
        ).status_code == 409
    assert not await service.worker.run_one()
    restarted = MobileWorker(
        settings, service.repo, service.store, service.worker.adapter
    )
    assert not await restarted.run_one()
    assert provider.transcriptions == 1 and provider.summaries == 1
    with closing(service.repo.db.connect()) as db:
        after = [
            tuple(row)
            for row in db.execute(
                "SELECT call_key,state FROM mobile_budget_calls ORDER BY id"
            )
        ]
    assert after == before
