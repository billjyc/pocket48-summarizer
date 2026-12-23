"""G4-B durable one-shot job authorization gate (zero real provider calls)."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
from contextlib import asynccontextmanager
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
from pocket48_summarizer.mobile.repository import ONE_JOB_GATE_POLICY
from pocket48_summarizer.mobile.schemas import Provenance
from pocket48_summarizer.mobile.worker import MobileWorker, StageFailure
from pocket48_summarizer.repository import JobRepository
from pocket48_summarizer.services import ApplicationServices

DOCS = Path(__file__).parents[1] / "docs/phase-11.1"
SAMPLE = json.loads((DOCS / "examples.json").read_text())
BASE = "https://testserver/api/mobile/v1/"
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
    highlights = False

    def __init__(self, failure: StageFailure | None = None):
        self.failure = failure
        self.calls = []

    async def execute(self, stage, operation_id, inputs):
        self.calls.append(stage)
        if self.failure is not None:
            raise self.failure
        if stage == "transcribing":
            return {"private": "raw transcript"}
        if stage == "normalizing":
            return {"segment_ids": ["s1"]}
        if stage == "summarizing":
            return SAMPLE["Result"]["summary"]
        return {"highlights": []}


def _settings(tmp_path, *, gate=True):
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
        mobile_single_job_gate_enabled=gate,
    )


async def _login(client):
    response = await client.post(
        "auth/login", json={"username": "alice", "password": PASSWORD}
    )
    assert response.status_code == 200, response.text
    client.headers["Authorization"] = "Bearer " + response.json()["access_token"]


@asynccontextmanager
async def mobile_app(tmp_path, *, gate=True, adapter=None):
    settings = _settings(tmp_path, gate=gate)
    settings.prepare_directories()
    database = Database(settings.database_path)
    database.initialize()
    repository = JobRepository(database)
    auth = AuthRepository(database)
    auth.create_user("alice", "alice", hash_password(PASSWORD), is_admin=False)
    auth.create_user("bob", "bob", hash_password(PASSWORD), is_admin=True)
    store = Store()
    adapter = adapter or Adapter()
    service = MobileService(settings, database, store, adapter)
    app = create_app(
        settings, ApplicationServices(repository=repository, mobile=service)
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=BASE
    ) as client:
        await _login(client)
        yield client, service, settings, store, adapter


async def verified_payload(client, service, grant_key="grant-1"):
    response = await client.post(
        "uploads/audio",
        headers={"Idempotency-Key": grant_key},
        json=SAMPLE["Declare"],
    )
    assert response.status_code == 200, response.text
    grant = response.json()
    service.store.put(grant["object_key"])
    complete = await client.post(f"uploads/audio/{grant['upload_id']}/complete")
    assert complete.status_code == 200, complete.text
    return {
        **SAMPLE["Create"],
        "upload_id": grant["upload_id"],
        "danmaku": {"mode": "none"},
        "options": {"language": "zh", "highlights": False},
    }


async def create_job(client, service, key="create-1", grant_key="grant-1"):
    payload = await verified_payload(client, service, grant_key)
    response = await client.post(
        "analysis-jobs",
        headers={"Idempotency-Key": key},
        json=payload,
    )
    return response, payload


def gate_row(settings) -> dict | None:
    with sqlite3.connect(settings.database_path) as c:
        c.row_factory = sqlite3.Row
        row = c.execute("SELECT * FROM mobile_g4b_authorization WHERE id=1").fetchone()
        return dict(row) if row else None


def job_count(settings) -> int:
    with sqlite3.connect(settings.database_path) as c:
        return c.execute("SELECT COUNT(*) FROM mobile_jobs").fetchone()[0]


async def drain(service, limit=6):
    for _ in range(limit):
        if not await service.worker.run_one():
            break


async def test_first_job_allowed_and_same_key_replay_returns_original(tmp_path):
    async with mobile_app(tmp_path) as (client, service, settings, _store, _adapter):
        response, payload = await create_job(client, service)
        assert response.status_code == 202, response.text
        job_id = response.json()["job_id"]
        row = gate_row(settings)
        assert row is not None
        assert row["state"] == "consumed"
        assert row["job_id"] == job_id
        assert row["policy"] == ONE_JOB_GATE_POLICY
        assert row["claimed_ms"] is not None
        assert row["owner_id"]

        replay = await client.post(
            "analysis-jobs",
            headers={"Idempotency-Key": "create-1"},
            json=payload,
        )
        assert replay.status_code == 202, replay.text
        assert replay.json()["job_id"] == job_id
        assert job_count(settings) == 1
        assert gate_row(settings) == row
        # Budget ledger is unchanged by the gate.
        snap = budget.snapshot(service.repo.db)
        assert snap["ledger"]["currency"] == "CNY"
        assert snap["ledger"]["limit_micros"] == 5_000_000
        assert snap["ledger"]["spent_micros"] == 0
        assert snap["ledger"]["reserved_micros"] == 0
        assert snap["ledger"]["unknown_micros"] == 0
        assert snap["ledger"]["guard_state"] == "ok"
        assert snap["ledger"]["pricing_version"] == "cn-2026-12"
        assert snap["calls"] == []


async def test_different_key_and_new_upload_cannot_create_second_job(tmp_path):
    async with mobile_app(tmp_path) as (client, service, settings, _store, _adapter):
        first, _ = await create_job(client, service)
        assert first.status_code == 202, first.text
        first_id = first.json()["job_id"]
        second_payload = await verified_payload(client, service, grant_key="grant-2")
        second = await client.post(
            "analysis-jobs",
            headers={"Idempotency-Key": "create-2"},
            json=second_payload,
        )
        assert second.status_code == 409, second.text
        assert second.json()["error"]["code"] == "one_job_limit_reached"
        assert job_count(settings) == 1
        row = gate_row(settings)
        assert row["state"] == "consumed" and row["job_id"] == first_id
        with sqlite3.connect(settings.database_path) as c:
            upload_state = c.execute(
                "SELECT state FROM mobile_uploads WHERE id=?",
                (second_payload["upload_id"],),
            ).fetchone()[0]
            action_count = c.execute(
                "SELECT COUNT(*) FROM mobile_actions WHERE operation='create'"
            ).fetchone()[0]
        # The rejected request rolled back its idempotency row and upload binding.
        assert upload_state == "verified"
        assert action_count == 1


@pytest.mark.parametrize("outcome", ["completed", "failed", "unknown", "cancelled"])
async def test_terminal_job_states_do_not_restore_grant(tmp_path, outcome):
    failure = (
        StageFailure(False, code="remote_outcome_unknown")
        if outcome == "unknown"
        else StageFailure(False, code="analysis_invalid")
        if outcome == "failed"
        else None
    )
    adapter = Adapter(failure=failure)
    async with mobile_app(tmp_path, adapter=adapter) as (
        client,
        service,
        settings,
        _store,
        _,
    ):
        first, _ = await create_job(client, service)
        assert first.status_code == 202, first.text
        job_id = first.json()["job_id"]
        path = "analysis-jobs/" + job_id
        if outcome == "completed":
            await drain(service)
            status = (await client.get(path)).json()
            assert status["status"] == "completed"
        elif outcome == "cancelled":
            cancelled = await client.post(
                path + "/cancel",
                headers={"Idempotency-Key": "cancel-first"},
            )
            assert cancelled.status_code == 202, cancelled.text
            assert cancelled.json()["status"] == "cancelled"
        else:
            assert await service.worker.run_one()
            status = (await client.get(path)).json()
            assert status["status"] in ("failed", "partial_failed")
            assert status["error"]["code"] == (
                "remote_outcome_unknown" if outcome == "unknown" else "analysis_invalid"
            )
        gate = gate_row(settings)
        assert gate["state"] == "consumed" and gate["job_id"] == job_id
        payload = await verified_payload(client, service, grant_key="after")
        rejected = await client.post(
            "analysis-jobs",
            headers={"Idempotency-Key": "after-key"},
            json=payload,
        )
        assert rejected.status_code == 409, rejected.text
        assert rejected.json()["error"]["code"] == "one_job_limit_reached"
        assert job_count(settings) == 1
        assert gate_row(settings) == gate


async def test_concurrent_create_only_one_succeeds(tmp_path):
    async with mobile_app(tmp_path) as (client, service, settings, _store, _adapter):
        first_payload = await verified_payload(client, service, "grant-a")
        second_payload = await verified_payload(client, service, "grant-b")
        responses = await asyncio.gather(
            *(
                client.post(
                    "analysis-jobs",
                    headers={"Idempotency-Key": key},
                    json=payload,
                )
                for key, payload in (
                    ("concurrent-a", first_payload),
                    ("concurrent-b", second_payload),
                )
            )
        )
        codes = sorted(r.status_code for r in responses)
        assert codes == [202, 409], [r.text for r in responses]
        winner = next(r for r in responses if r.status_code == 202)
        rejected = next(r for r in responses if r.status_code == 409)
        assert rejected.json()["error"]["code"] == "one_job_limit_reached"
        assert job_count(settings) == 1
        gate = gate_row(settings)
        assert gate["state"] == "consumed"
        assert gate["job_id"] == winner.json()["job_id"]


async def test_api_restart_keeps_grant_consumed(tmp_path):
    async with mobile_app(tmp_path) as (client, service, settings, store, adapter):
        first, _ = await create_job(client, service)
        assert first.status_code == 202, first.text
        first_id = first.json()["job_id"]
        # New app, repository and service over the same persistent database.
        database = Database(settings.database_path)
        restarted_service = MobileService(settings, database, store, adapter)
        restarted_app = create_app(
            settings,
            ApplicationServices(
                repository=JobRepository(database), mobile=restarted_service
            ),
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=restarted_app), base_url=BASE
        ) as restarted:
            await _login(restarted)
            payload = await verified_payload(restarted, restarted_service, "after")
            rejected = await restarted.post(
                "analysis-jobs",
                headers={"Idempotency-Key": "after-restart"},
                json=payload,
            )
            assert rejected.status_code == 409, rejected.text
            assert rejected.json()["error"]["code"] == "one_job_limit_reached"
        assert job_count(settings) == 1
        assert gate_row(settings)["job_id"] == first_id


async def test_worker_restart_keeps_grant_consumed(tmp_path):
    async with mobile_app(tmp_path) as (client, service, settings, store, _adapter):
        first, _ = await create_job(client, service)
        assert first.status_code == 202, first.text
        restarted_worker = MobileWorker(settings, service.repo, store, None)
        await restarted_worker.start()
        await restarted_worker.stop()
        payload = await verified_payload(client, service, "after-worker")
        rejected = await client.post(
            "analysis-jobs",
            headers={"Idempotency-Key": "after-worker-restart"},
            json=payload,
        )
        assert rejected.status_code == 409, rejected.text
        assert rejected.json()["error"]["code"] == "one_job_limit_reached"
        assert job_count(settings) == 1
        assert gate_row(settings)["state"] == "consumed"


async def test_missing_authorization_row_or_table_fails_closed(tmp_path):
    async with mobile_app(tmp_path) as (client, service, settings, _store, _adapter):
        with sqlite3.connect(settings.database_path) as c:
            c.execute("DELETE FROM mobile_g4b_authorization")
            c.commit()
        payload = await verified_payload(client, service, "missing-row")
        rejected = await client.post(
            "analysis-jobs",
            headers={"Idempotency-Key": "missing-row-key"},
            json=payload,
        )
        assert rejected.status_code == 503, rejected.text
        assert rejected.json()["error"]["code"] == "authorization_gate_unavailable"
        assert job_count(settings) == 0
        assert gate_row(settings) is None

        with sqlite3.connect(settings.database_path) as c:
            c.execute("DROP TABLE mobile_g4b_authorization")
            c.commit()
        payload2 = await verified_payload(client, service, "missing-table")
        rejected2 = await client.post(
            "analysis-jobs",
            headers={"Idempotency-Key": "missing-table-key"},
            json=payload2,
        )
        assert rejected2.status_code == 503, rejected2.text
        assert rejected2.json()["error"]["code"] == "authorization_gate_unavailable"
        assert job_count(settings) == 0


async def test_malformed_authorization_table_fails_closed(tmp_path):
    async with mobile_app(tmp_path) as (client, service, settings, _store, _adapter):
        with sqlite3.connect(settings.database_path) as c:
            c.execute("DROP TABLE mobile_g4b_authorization")
            c.execute("CREATE TABLE mobile_g4b_authorization(id INTEGER)")
            c.commit()
        payload = await verified_payload(client, service, "malformed-table")
        rejected = await client.post(
            "analysis-jobs",
            headers={"Idempotency-Key": "malformed-table-key"},
            json=payload,
        )
        assert rejected.status_code == 503, rejected.text
        assert rejected.json()["error"]["code"] == "authorization_gate_unavailable"
        assert job_count(settings) == 0


async def test_replay_fails_closed_when_authorization_missing(tmp_path):
    async with mobile_app(tmp_path) as (client, service, settings, _store, _adapter):
        first, payload = await create_job(client, service)
        assert first.status_code == 202, first.text
        with sqlite3.connect(settings.database_path) as c:
            c.execute("DELETE FROM mobile_g4b_authorization")
            c.commit()
        replay = await client.post(
            "analysis-jobs",
            headers={"Idempotency-Key": "create-1"},
            json=payload,
        )
        assert replay.status_code == 503, replay.text
        assert replay.json()["error"]["code"] == "authorization_gate_unavailable"
        assert job_count(settings) == 1


async def test_inconsistent_authorization_state_fails_closed(tmp_path):
    # A consumed grant referencing a deleted/modified job -> fail closed.
    async with mobile_app(tmp_path / "dangling") as (
        client,
        service,
        settings,
        _store,
        _adapter,
    ):
        first, _ = await create_job(client, service)
        assert first.status_code == 202, first.text
        with sqlite3.connect(settings.database_path) as c:
            c.execute("DELETE FROM mobile_actions")
            c.execute("DELETE FROM mobile_jobs")
            c.commit()
        payload = await verified_payload(client, service, "dangling")
        rejected = await client.post(
            "analysis-jobs",
            headers={"Idempotency-Key": "dangling-key"},
            json=payload,
        )
        assert rejected.status_code == 503, rejected.text
        assert rejected.json()["error"]["code"] == "authorization_gate_unavailable"
        assert job_count(settings) == 0
        row = gate_row(settings)
        assert row["state"] == "consumed"
        assert row["job_id"] == first.json()["job_id"]

    # Available grant while jobs already exist -> inconsistent, fail closed.
    async with mobile_app(tmp_path / "available") as (
        client,
        service,
        settings,
        _store,
        _adapter,
    ):
        service.settings.mobile_single_job_gate_enabled = False
        first, _ = await create_job(client, service)
        assert first.status_code == 202, first.text
        service.settings.mobile_single_job_gate_enabled = True
        payload = await verified_payload(client, service, "available")
        rejected = await client.post(
            "analysis-jobs",
            headers={"Idempotency-Key": "available-key"},
            json=payload,
        )
        assert rejected.status_code == 503, rejected.text
        assert rejected.json()["error"]["code"] == "authorization_gate_unavailable"
        assert job_count(settings) == 1
        assert gate_row(settings)["state"] == "available"


async def test_changing_job_id_or_resetting_keys_cannot_restore_grant(tmp_path):
    async with mobile_app(tmp_path) as (client, service, settings, _store, _adapter):
        first, _ = await create_job(client, service)
        assert first.status_code == 202, first.text
        first_id = first.json()["job_id"]
        with sqlite3.connect(settings.database_path) as c:
            c.execute("DELETE FROM mobile_actions")
            c.execute(
                "UPDATE mobile_jobs SET id='job_modified' WHERE id=?",
                (first_id,),
            )
            c.commit()
        payload = await verified_payload(client, service, "modified")
        for key in ("modified-key", "create-1"):
            rejected = await client.post(
                "analysis-jobs",
                headers={"Idempotency-Key": key},
                json=payload,
            )
            assert rejected.status_code == 503, rejected.text
            assert rejected.json()["error"]["code"] == "authorization_gate_unavailable"
        with sqlite3.connect(settings.database_path) as c:
            ids = [row[0] for row in c.execute("SELECT id FROM mobile_jobs").fetchall()]
        assert ids == ["job_modified"]
        assert gate_row(settings)["job_id"] == first_id
        assert gate_row(settings)["state"] == "consumed"


async def test_gate_disabled_preserves_existing_behavior_and_budget(tmp_path):
    async with mobile_app(tmp_path, gate=False) as (
        client,
        service,
        settings,
        _store,
        _adapter,
    ):
        first, _ = await create_job(client, service, "create-1", "grant-1")
        assert first.status_code == 202, first.text
        second_payload = await verified_payload(client, service, "grant-2")
        second = await client.post(
            "analysis-jobs",
            headers={"Idempotency-Key": "create-2"},
            json=second_payload,
        )
        assert second.status_code == 202, second.text
        assert job_count(settings) == 2
        gate = gate_row(settings)
        assert gate["state"] == "available"
        assert gate["job_id"] is None
        snap = budget.snapshot(service.repo.db)
        assert snap["ledger"]["limit_micros"] == 5_000_000
        assert snap["calls"] == []
        with pytest.raises(ValidationError):
            Settings(
                _env_file=None,
                data_dir=tmp_path,
                mobile_budget_cny=20.01,
            )
