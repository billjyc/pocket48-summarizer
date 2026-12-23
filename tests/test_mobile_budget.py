from __future__ import annotations

import json
import sys
import threading
from contextlib import closing
from pathlib import Path

import httpx
import pytest
from pydantic import ValidationError

from pocket48_summarizer.app import create_app
from pocket48_summarizer.auth import AuthRepository, hash_password
from pocket48_summarizer.config import Settings
from pocket48_summarizer.db import Database
from pocket48_summarizer.mobile import budget
from pocket48_summarizer.mobile.api import MobileService
from pocket48_summarizer.mobile.schemas import Provenance
from pocket48_summarizer.mobile.worker import StageFailure
from pocket48_summarizer.repository import JobRepository
from pocket48_summarizer.services import ApplicationServices

DOCS = Path(__file__).parents[1] / "docs/phase-11.1"
SAMPLE = json.loads((DOCS / "examples.json").read_text())
BASE = "https://testserver/api/mobile/v1/"
KEY = {"Idempotency-Key": "same"}
PASSWORD = "test-password-only"


def _settings(tmp_path, **overrides):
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
        llm_token_limit_field="max_completion_tokens",
        **overrides,
    )


def _database(tmp_path, **overrides):
    settings = _settings(tmp_path, **overrides)
    settings.prepare_directories()
    database = Database(settings.database_path)
    database.initialize()
    budget.ensure(database, settings, 1)
    return settings, database


def _reserve(database, settings, key, cost, *, job="job_a", stage="summary", now=1):
    with closing(database.connect()) as c, c:
        c.execute("BEGIN IMMEDIATE")
        budget.reserve(
            c,
            settings,
            job_id=job,
            stage=stage,
            call_key=key,
            cost_micros=cost,
            now=now,
        )


def _settle(database, key, actual, now=2):
    with closing(database.connect()) as c, c:
        c.execute("BEGIN IMMEDIATE")
        budget.settle_key(c, key, actual, now)


def _snapshot(database):
    return budget.snapshot(database, job_id="job_a")


def test_single_call_quotes_are_conservative_and_bounded(tmp_path):
    settings, _ = _database(tmp_path)
    assert budget.budget_limit_micros(settings) == 5_000_000
    # ASR reserves the protocol maximum duration (5 hours) * 0.00008 CNY/s.
    assert budget.asr_quote_micros(settings) == 1_440_000
    assert budget.asr_actual_micros(settings, 900_000) == 72_000
    # LLM input tokens are bounded by UTF-8 bytes + fixed overhead; output by the
    # provider-enforced max_completion_tokens limit + documented 10-token tolerance.
    assert budget.llm_quote_micros(settings, "s", "u") == 16_388 + (32_768 + 10) * 8
    usage = {"prompt_tokens": 1000, "completion_tokens": 2000}
    assert budget.usage_actual_micros(settings, usage) == 1000 * 2 + 2000 * 8
    assert budget.usage_actual_micros(settings, {"total_tokens": 81}) is None
    assert budget.usage_actual_micros(settings, {"prompt_tokens": 1}) is None


def test_budget_cannot_exceed_five_cny_or_use_unbounded_llm(tmp_path):
    with pytest.raises(ValidationError):
        _settings(tmp_path, mobile_budget_cny=5.01)
    with pytest.raises(ValidationError):
        _settings(tmp_path, mobile_budget_cny=0)
    with pytest.raises(ValidationError):
        _settings(
            tmp_path,
            mobile_analysis_enabled=True,
            mobile_llm_max_billable_output_tokens=1000,
        )
    settings = _settings(
        tmp_path,
        mobile_llm_max_billable_output_tokens=1024,
    )
    with pytest.raises(StageFailure) as exc:
        budget.llm_quote_micros(settings, "s", "u")
    assert exc.value.code == "budget_call_unbounded"
    # max_tokens does not bound reasoning tokens; mobile quotes require max_completion_tokens.
    legacy = _settings(tmp_path).model_copy(
        update={"llm_token_limit_field": "max_tokens"}
    )
    with pytest.raises(StageFailure) as exc:
        budget.llm_quote_micros(legacy, "s", "u")
    assert exc.value.code == "budget_call_unbounded"


def test_asr_and_llm_share_one_ledger_and_settle_actual(tmp_path):
    settings, database = _database(tmp_path, mobile_budget_cny=0.01)
    assert _snapshot(database)["ledger"]["limit_micros"] == 10_000
    _reserve(database, settings, "asr:j1:transcribing:1", 6_000, stage="asr")
    snap = _snapshot(database)
    assert snap["ledger"]["reserved_micros"] == 6_000
    assert snap["available_micros"] == 4_000
    # Shared budget: another stage of this job cannot reserve past the remaining limit.
    with pytest.raises(StageFailure) as exc:
        _reserve(database, settings, "summary:j2:v1:l0:n0:c1", 4_001)
    assert exc.value.code == "budget_exceeded"
    _settle(database, "asr:j1:transcribing:1", 3_500)
    snap = _snapshot(database)
    assert snap["ledger"]["spent_micros"] == 3_500
    assert snap["ledger"]["reserved_micros"] == 0
    assert snap["available_micros"] == 6_500
    _reserve(database, settings, "summary:j2:v1:l0:n0:c1", 5_000)
    _settle(database, "summary:j2:v1:l0:n0:c1", 1_200)
    snap = _snapshot(database)
    assert snap["ledger"]["spent_micros"] == 4_700
    assert snap["ledger"]["reserved_micros"] == 0
    assert snap["available_micros"] == 5_300
    assert [(c["stage"], c["state"], c["actual_micros"]) for c in snap["calls"]] == [
        ("asr", "settled", 3_500),
        ("summary", "settled", 1_200),
    ]


def test_duplicate_call_key_is_rejected_without_double_reservation(tmp_path):
    settings, database = _database(tmp_path, mobile_budget_cny=0.01)
    _reserve(database, settings, "summary:j1:v1:l0:n0:c1", 2_000)
    with pytest.raises(StageFailure) as exc:
        _reserve(database, settings, "summary:j1:v1:l0:n0:c1", 2_000)
    assert exc.value.code == "budget_duplicate_call"
    snap = _snapshot(database)
    assert snap["ledger"]["reserved_micros"] == 2_000
    assert len(snap["calls"]) == 1


def test_same_task_concurrent_reservations_are_atomic(tmp_path):
    settings, database = _database(tmp_path, mobile_budget_cny=0.001)
    # limit = 1000 micros, each reservation asks for 300: exactly three may succeed.
    barrier = threading.Barrier(8)
    results = []
    lock = threading.Lock()

    def worker(i):
        barrier.wait()
        try:
            _reserve(
                database,
                settings,
                f"summary:job{i}:v1:l0:n0:c1",
                300,
                job="same-job",
            )
            outcome = "ok"
        except StageFailure as exc:
            outcome = exc.code
        with lock:
            results.append(outcome)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert sorted(results) == ["budget_exceeded"] * 5 + ["ok"] * 3
    snap = _snapshot(database)
    assert snap["ledger"]["reserved_micros"] == 900
    assert len([c for c in snap["calls"] if c["state"] == "calling"]) == 3


def test_worker_restart_freezes_calling_calls_and_persists_counts(tmp_path):
    settings, database = _database(tmp_path, mobile_budget_cny=0.01)
    _reserve(database, settings, "summary:j1:v1:l0:n0:c1", 2_000, job="j1")
    _reserve(database, settings, "highlight:j2:s:b0:a1:r1", 3_000, stage="highlight", job="j2")
    budget.recover_after_restart(database, 50)
    snap = _snapshot(database)
    assert snap["ledger"]["reserved_micros"] == 0
    assert snap["ledger"]["unknown_micros"] == 5_000
    assert snap["ledger"]["spent_micros"] == 0
    assert budget.snapshot(database, job_id="j1")["available_micros"] == 8_000
    assert budget.snapshot(database, job_id="j2")["available_micros"] == 7_000
    assert {c["state"] for c in snap["calls"]} == {"unknown"}
    # Idempotent restart and persisted across new connections.
    budget.recover_after_restart(database, 60)
    assert _snapshot(database)["ledger"]["unknown_micros"] == 5_000
    _reserve(database, settings, "summary:j3:v1:l0:n0:c1", 10_000, job="j3")
    with pytest.raises(StageFailure) as exc:
        _reserve(database, settings, "summary:j1:retry", 8_001, job="j1")
    assert exc.value.code == "budget_exceeded"


def test_unknown_outcome_freezes_reservation_and_never_releases(tmp_path):
    settings, database = _database(tmp_path, mobile_budget_cny=0.01)
    _reserve(database, settings, "summary:j1:v1:l0:n0:c1", 2_000)
    with closing(database.connect()) as c, c:
        c.execute("BEGIN IMMEDIATE")
        budget.freeze_key(c, "summary:j1:v1:l0:n0:c1", 2)
        budget.freeze_key(c, "summary:j1:v1:l0:n0:c1", 3)
    snap = _snapshot(database)
    assert snap["ledger"]["unknown_micros"] == 2_000
    assert snap["ledger"]["reserved_micros"] == 0
    # A late settlement cannot release a frozen unknown reservation.
    _settle(database, "summary:j1:v1:l0:n0:c1", 100)
    snap = _snapshot(database)
    assert snap["ledger"]["unknown_micros"] == 2_000
    assert snap["ledger"]["spent_micros"] == 0
    assert snap["available_micros"] == 8_000


def test_freeze_stage_only_freezes_that_job_stage(tmp_path):
    settings, database = _database(tmp_path, mobile_budget_cny=0.01)
    _reserve(database, settings, "s1", 1_000, job="j1", stage="summary")
    _reserve(database, settings, "h1", 1_500, job="j1", stage="highlight")
    _reserve(database, settings, "s2", 2_000, job="j2", stage="summary")
    with closing(database.connect()) as c, c:
        c.execute("BEGIN IMMEDIATE")
        budget.freeze_stage(c, "j1", "summary", 5)
    snap = _snapshot(database)
    states = {c["call_key"]: c["state"] for c in snap["calls"]}
    assert states == {"s1": "unknown", "h1": "calling", "s2": "calling"}
    assert snap["ledger"]["unknown_micros"] == 1_000
    assert snap["ledger"]["reserved_micros"] == 3_500


def test_user_retry_reserves_new_call_within_remaining_budget(tmp_path):
    settings, database = _database(tmp_path, mobile_budget_cny=0.001)
    _reserve(database, settings, "summary:j1:v1:l0:n0:c1", 400)
    _settle(database, "summary:j1:v1:l0:n0:c1", 400)
    # An explicit retry is a new attempt with a new call key and is re-checked.
    _reserve(database, settings, "summary:j1:v1:l0:n0:c2", 600)
    with pytest.raises(StageFailure) as exc:
        _reserve(database, settings, "summary:j1:v1:l0:n0:c3", 1)
    assert exc.value.code == "budget_exceeded"
    snap = _snapshot(database)
    assert snap["ledger"]["spent_micros"] == 400
    assert snap["ledger"]["reserved_micros"] == 600
    assert snap["ledger"]["spent_micros"] + snap["ledger"]["reserved_micros"] == 1_000


def test_guard_corruption_or_update_failure_fails_closed(tmp_path):
    settings, database = _database(tmp_path, mobile_budget_cny=0.01)
    _reserve(database, settings, "ok", 1_000)
    # A failed ledger update must reject before inserting another call.
    with closing(database.connect()) as c, c:
        c.execute(
            "CREATE TRIGGER fail_budget BEFORE UPDATE ON mobile_budget "
            "BEGIN SELECT RAISE(ABORT, 'guard down'); END"
        )
    with pytest.raises(StageFailure) as exc:
        _reserve(database, settings, "blocked", 1_000)
    assert exc.value.code == "budget_guard_unavailable"
    with closing(database.connect()) as c:
        assert (
            c.execute(
                "SELECT count(*) FROM mobile_budget_calls WHERE call_key='blocked'"
            ).fetchone()[0]
            == 0
        )
    # Corrupted counters are also rejected fail-closed.
    with closing(database.connect()) as c, c:
        c.execute("DROP TRIGGER fail_budget")
        c.execute("UPDATE mobile_budget SET reserved_micros = reserved_micros + 1")
    with pytest.raises(StageFailure) as exc:
        _reserve(database, settings, "blocked2", 1_000)
    assert exc.value.code == "budget_guard_unavailable"


def test_provider_actual_above_naive_estimate_is_charged_truthfully(tmp_path):
    settings, database = _database(tmp_path, mobile_budget_cny=0.01)
    _reserve(database, settings, "summary:actual", 9_000)
    # 1000 prompt + 800 completion = 8400 micros, far above a small naive guess,
    # but still within the conservative 9000 reservation.
    actual = budget.usage_actual_micros(
        settings, {"prompt_tokens": 1000, "completion_tokens": 800}
    )
    assert actual == 8_400
    _settle(database, "summary:actual", actual)
    snap = _snapshot(database)
    assert snap["ledger"]["spent_micros"] == 8_400
    assert snap["ledger"]["reserved_micros"] == 0
    assert snap["ledger"]["guard_state"] == "ok"
    assert snap["available_micros"] == 1_600


def test_provider_actual_above_reserved_cap_triggers_fail_closed(tmp_path):
    settings, database = _database(tmp_path, mobile_budget_cny=0.01)
    _reserve(database, settings, "summary:over", 1_000)
    _settle(database, "summary:over", 1_001)
    snap = _snapshot(database)
    assert snap["ledger"]["spent_micros"] == 1_001
    assert snap["ledger"]["guard_state"] == "fail_closed"
    with pytest.raises(StageFailure) as exc:
        _reserve(database, settings, "summary:next", 1)
    assert exc.value.code == "budget_guard_unavailable"


# ---- End-to-end mock HTTP integration (no real ASR/LLM provider) ----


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
    highlights = False

    async def execute(self, stage, operation_id, inputs):
        raise AssertionError("fake adapter must be replaced before running")


async def _login(client):
    response = await client.post(
        "auth/login", json={"username": "alice", "password": PASSWORD}
    )
    assert response.status_code == 200, response.text
    client.headers["Authorization"] = "Bearer " + response.json()["access_token"]


@pytest.fixture
async def mobile_budget(tmp_path):
    settings = _settings(
        tmp_path,
        mobile_api_enabled=True,
        auth_required=True,
        mobile_oss_verified=False,
    )
    settings.prepare_directories()
    database = Database(settings.database_path)
    database.initialize()
    repository = JobRepository(database)
    auth = AuthRepository(database)
    auth.create_user("alice", "alice", hash_password(PASSWORD), is_admin=False)
    service = MobileService(settings, database, Store(), Adapter())
    app = create_app(
        settings, ApplicationServices(repository=repository, mobile=service)
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=BASE
    ) as client:
        await _login(client)
        yield client, service, settings


async def _create_job(client, service, *, highlights=False, headers=KEY):
    grant = (
        await client.post("uploads/audio", headers=headers, json=SAMPLE["Declare"])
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
    created = await client.post("analysis-jobs", headers=headers, json=payload)
    assert created.status_code == 202, created.text
    return "analysis-jobs/" + created.json()["job_id"]


def _mock_provider(settings, service, calls, observed, *, summary_usage=None, timeout_llm=False):
    def remote(request):
        path = request.url.path
        calls.append(path)
        if path.endswith("/transcription"):
            snap = budget.snapshot(service.repo.db)
            observed["asr_at_send"] = snap
            return httpx.Response(
                200, json={"output": {"task_id": "remote1", "task_status": "PENDING"}}
            )
        if path.endswith("/remote1"):
            return httpx.Response(
                200,
                json={
                    "output": {
                        "task_id": "remote1",
                        "task_status": "SUCCEEDED",
                        "results": [
                            {
                                "subtask_status": "SUCCEEDED",
                                "transcription_url": f"https://{settings.mobile_result_host}/result",
                            }
                        ],
                    }
                },
            )
        if path == "/result":
            return httpx.Response(
                200,
                json={
                    "transcripts": [
                        {
                            "channel_id": 0,
                            "sentences": [
                                {"begin_time": 100, "end_time": 500, "text": "示例"}
                            ],
                        }
                    ]
                },
            )
        assert path.endswith("/chat/completions")
        snap = budget.snapshot(service.repo.db)
        observed["llm_at_send"] = snap
        messages = json.loads(request.content)["messages"]
        observed["llm_prompt"] = (messages[0]["content"], messages[1]["content"])
        if timeout_llm:
            raise httpx.ReadTimeout("timeout")
        offered = json.loads(messages[1]["content"])
        ref = offered[0]["id"]
        data = {
            "overview": "概述",
            "chapters": [{"title": "介绍", "description": "示例", "evidence": [ref]}],
        }
        response = {
            "choices": [
                {"finish_reason": "stop", "message": {"content": json.dumps(data)}}
            ]
        }
        if summary_usage is not None:
            response["usage"] = summary_usage
        return httpx.Response(200, json=response)

    from pocket48_summarizer.mobile.analysis import MobileAnalysis

    service.store.sign_read = lambda key: "https://media.example.invalid/test"
    adapter = MobileAnalysis(settings, service.store)
    adapter.transport = httpx.MockTransport(remote)
    service.adapter = service.worker.adapter = adapter


async def test_mock_http_asr_then_llm_reserves_before_send_and_settles(mobile_budget):
    client, service, settings = mobile_budget
    calls, observed = [], {}
    _mock_provider(
        settings,
        service,
        calls,
        observed,
        summary_usage={"prompt_tokens": 120, "completion_tokens": 30, "total_tokens": 150},
    )
    path = await _create_job(client, service)
    for _ in range(4):
        if not await service.worker.run_one():
            break
    assert (await client.get(path)).json()["status"] == "completed"
    # Reservation existed in the ledger before the provider requests were sent.
    asr_snap = observed["asr_at_send"]
    asr_calls = [c for c in asr_snap["calls"] if c["stage"] == "asr"]
    assert len(asr_calls) == 1 and asr_calls[0]["state"] == "calling"
    assert asr_calls[0]["reserved_micros"] == budget.asr_quote_micros(settings)
    llm_snap = observed["llm_at_send"]
    llm_calls = [c for c in llm_snap["calls"] if c["stage"] == "summary"]
    assert len(llm_calls) == 1 and llm_calls[0]["state"] == "calling"
    summary_settings = settings.model_copy(
        update={"llm_max_output_tokens": 8192, "llm_token_limit_field": "max_completion_tokens"}
    )
    assert llm_calls[0]["reserved_micros"] == budget.llm_quote_micros(
        summary_settings, *observed["llm_prompt"]
    )
    snap = _snapshot(service.repo.db)
    by_stage = {c["stage"]: c for c in snap["calls"]}
    assert set(by_stage) == {"asr", "summary"}
    assert all(c["state"] == "settled" for c in by_stage.values())
    assert by_stage["asr"]["actual_micros"] == budget.asr_actual_micros(settings, 901_000)
    assert by_stage["summary"]["actual_micros"] == 120 * 2 + 30 * 8
    assert snap["ledger"]["spent_micros"] == (
        by_stage["asr"]["actual_micros"] + by_stage["summary"]["actual_micros"]
    )
    assert snap["ledger"]["reserved_micros"] == 0
    assert snap["ledger"]["guard_state"] == "ok"


async def test_mock_http_unknown_asr_freezes_reservation_without_resubmit(mobile_budget):
    client, service, settings = mobile_budget
    calls = []

    async def _unused():  # pragma: no cover
        pass

    def remote(request):
        calls.append(request.url.path)
        if request.url.path.endswith("/transcription"):
            raise httpx.ReadTimeout("timeout")
        raise AssertionError("no other request expected")

    from pocket48_summarizer.mobile.analysis import MobileAnalysis

    service.store.sign_read = lambda key: "https://media.example.invalid/test"
    adapter = MobileAnalysis(settings, service.store)
    adapter.transport = httpx.MockTransport(remote)
    service.adapter = service.worker.adapter = adapter
    path = await _create_job(client, service)
    assert await service.worker.run_one()
    assert (await client.get(path)).json()["error"]["code"] == "remote_outcome_unknown"
    snap = _snapshot(service.repo.db)
    (call,) = snap["calls"]
    assert call["stage"] == "asr" and call["state"] == "unknown"
    assert snap["ledger"]["unknown_micros"] == budget.asr_quote_micros(settings)
    assert snap["ledger"]["reserved_micros"] == 0
    assert sum(p.endswith("/transcription") for p in calls) == 1
    # Subsequent worker iterations never resubmit automatically.
    for _ in range(2):
        await service.worker.run_one()
    assert sum(p.endswith("/transcription") for p in calls) == 1


async def test_mock_http_budget_exceeded_blocks_asr_before_send(mobile_budget):
    client, service, settings = mobile_budget
    calls = []

    def remote(request):
        calls.append(request.url.path)
        raise AssertionError("no ASR request may be sent when reservation is rejected")

    from pocket48_summarizer.mobile.analysis import MobileAnalysis

    service.store.sign_read = lambda key: "https://media.example.invalid/test"
    adapter = MobileAnalysis(settings, service.store)
    adapter.transport = httpx.MockTransport(remote)
    service.adapter = service.worker.adapter = adapter
    path = await _create_job(client, service)
    # Leave less than one conservative ASR reservation (1,440,000 micros).
    _reserve(
        service.repo.db,
        settings,
        "highlight:dummy",
        3_600_000,
        stage="highlight",
        job=path.split("/")[-1],
    )
    assert await service.worker.run_one()
    status = (await client.get(path)).json()
    assert status["error"]["code"] == "budget_exceeded"
    assert calls == []
    snap = _snapshot(service.repo.db)
    assert not any(c["stage"] == "asr" for c in snap["calls"])
    assert snap["ledger"]["spent_micros"] == 0


async def test_mock_http_budget_exceeded_blocks_llm_before_send(mobile_budget):
    client, service, settings = mobile_budget
    calls, observed = [], {}
    _mock_provider(settings, service, calls, observed, summary_usage=None)
    path = await _create_job(client, service)
    # Run ASR + normalizing (two stages), then consume nearly all remaining budget.
    assert await service.worker.run_one()
    assert await service.worker.run_one()
    snap = budget.snapshot(service.repo.db, job_id=path.split("/")[-1])
    remaining = snap["available_micros"]
    summary_settings = settings.model_copy(
        update={"llm_max_output_tokens": 8192, "llm_token_limit_field": "max_completion_tokens"}
    )
    quote = budget.llm_quote_micros(summary_settings, "x", "y")
    # Reserve a dummy call leaving less than one LLM quote but keeping guard healthy.
    dummy_cost = remaining - quote + 1
    _reserve(service.repo.db, settings, "highlight:dummy", dummy_cost, stage="highlight", job=path.split("/")[-1])
    assert await service.worker.run_one()
    status = (await client.get(path)).json()
    assert status["error"]["code"] == "budget_exceeded"
    assert not any(p.endswith("/chat/completions") for p in calls)
    snap = _snapshot(service.repo.db)
    assert not any(c["stage"] == "summary" for c in snap["calls"])
    # Worker stage finish leaves the failed summary call uncharged (no HTTP sent).
    assert snap["ledger"]["spent_micros"] == budget.asr_actual_micros(settings, 901_000)


async def test_mock_http_guard_failure_blocks_llm_before_send(mobile_budget):
    client, service, settings = mobile_budget
    calls, observed = [], {}
    _mock_provider(settings, service, calls, observed, summary_usage=None)
    path = await _create_job(client, service)
    assert await service.worker.run_one()
    assert await service.worker.run_one()
    with closing(service.repo.db.connect()) as c, c:
        c.execute(
            "UPDATE mobile_budget SET guard_state='fail_closed', updated_ms=2 WHERE id=1"
        )
    assert await service.worker.run_one()
    status = (await client.get(path)).json()
    assert status["error"]["code"] == "budget_guard_unavailable"
    assert not any(p.endswith("/chat/completions") for p in calls)


async def test_mock_http_missing_usage_freezes_llm_reservation(mobile_budget):
    client, service, settings = mobile_budget
    calls, observed = [], {}
    _mock_provider(settings, service, calls, observed, summary_usage=None)
    path = await _create_job(client, service)
    for _ in range(4):
        if not await service.worker.run_one():
            break
    # A successful response without usage cannot be priced, so the reservation stays frozen.
    assert (await client.get(path)).json()["status"] == "completed"
    snap = _snapshot(service.repo.db)
    summary = [c for c in snap["calls"] if c["stage"] == "summary"]
    assert len(summary) == 1 and summary[0]["state"] == "unknown"
    assert snap["ledger"]["unknown_micros"] == summary[0]["reserved_micros"]
    assert snap["ledger"]["reserved_micros"] == 0
    assert sum(p.endswith("/chat/completions") for p in calls) == 1


async def test_mock_http_timeout_freezes_llm_reservation(mobile_budget):
    client, service, settings = mobile_budget
    calls, observed = [], {}
    _mock_provider(settings, service, calls, observed, summary_usage=None, timeout_llm=True)
    path = await _create_job(client, service)
    for _ in range(4):
        if not await service.worker.run_one():
            break
    status = (await client.get(path)).json()
    assert status["error"]["code"] == "summary_outcome_unknown"
    snap = _snapshot(service.repo.db)
    summary = [c for c in snap["calls"] if c["stage"] == "summary"]
    assert len(summary) == 1 and summary[0]["state"] == "unknown"
    assert snap["ledger"]["unknown_micros"] == summary[0]["reserved_micros"]
    assert snap["ledger"]["reserved_micros"] == 0
    assert sum(p.endswith("/chat/completions") for p in calls) == 1


async def test_jobs_without_grants_have_independent_five_yuan_caps(mobile_budget):
    client, service, settings = mobile_budget
    db = service.repo.db
    for i in range(11):
        headers = {"Idempotency-Key": f"independent-{i}"}
        path = await _create_job(client, service, headers=headers)
        job = path.split("/")[-1]
        _reserve(db, settings, f"asr-{i}", 3_000_000, job=job, stage="asr")
        _settle(db, f"asr-{i}", 3_000_000)
        _reserve(db, settings, f"summary-{i}", 2_000_000, job=job)
        with pytest.raises(StageFailure) as exc:
            _reserve(db, settings, f"extra-{i}", 1, job=job)
        assert exc.value.code == "budget_exceeded"
        _settle(db, f"summary-{i}", 2_000_000)
    ledger = _snapshot(db)["ledger"]
    assert ledger["spent_micros"] == 55_000_000
    assert ledger["guard_state"] == "ok"
