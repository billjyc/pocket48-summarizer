"""G4-B audited multi-batch authorization grants (zero real provider calls)."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sqlite3
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager, closing
from pathlib import Path

import httpx
import pytest

from pocket48_summarizer.app import create_app
from pocket48_summarizer.auth import AuthRepository, hash_password
from pocket48_summarizer.config import Settings
from pocket48_summarizer.db import Database
from pocket48_summarizer.mobile import authorization, budget
from pocket48_summarizer.mobile.api import MobileService
from pocket48_summarizer.mobile.authorization import (
    GrantRefused,
    GrantScope,
    grant_status,
    issue_grant,
    revoke_grant,
)
from pocket48_summarizer.mobile.safety_gate import GATE_FILENAME
from pocket48_summarizer.mobile.schemas import Provenance
from pocket48_summarizer.mobile.worker import MobileWorker, StageFailure
from pocket48_summarizer.repository import JobRepository
from pocket48_summarizer.services import ApplicationServices

ROOT = Path(__file__).parents[1]
DOCS = ROOT / "docs/phase-11.1"
SAMPLE = json.loads((DOCS / "examples.json").read_text())
MIGRATIONS = ROOT / "src/pocket48_summarizer/migrations"
BASE = "https://testserver/api/mobile/v1/"
PASSWORD = "test-password-only"
HOUR = 3_600_000


class Store:
    def __init__(self):
        self.headers = {}
        self.objects = {}

    def sign(self, key, headers, seconds):
        self.headers[key] = {k.lower(): v for k, v in headers.items()}
        return "https://example.invalid/" + key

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


def settings_for(
    tmp_path, *, policy="g4b-multi-grant-v2", budget_cny=5.0, adapter=True
):
    return Settings(
        _env_file=None,
        data_dir=tmp_path,
        ffmpeg_path=sys.executable,
        enable_worker=False,
        auth_required=True,
        session_cookie_secure=False,
        mobile_api_enabled=True,
        mobile_single_job_gate_enabled=True,
        mobile_authorization_policy=policy,
        mobile_budget_cny=budget_cny,
        dashscope_api_key="test-dashscope",
        llm_base_url="https://llm.example/v1",
        llm_api_key="test-llm",
        llm_model="test-model",
        external_retry_attempts=1,
    )


async def _login(client):
    response = await client.post(
        "auth/login", json={"username": "alice", "password": PASSWORD}
    )
    assert response.status_code == 200, response.text
    client.headers["Authorization"] = "Bearer " + response.json()["access_token"]


@asynccontextmanager
async def mobile_app(
    tmp_path, *, policy="g4b-multi-grant-v2", adapter=None, budget_cny=5.0
):
    settings = settings_for(tmp_path, policy=policy, budget_cny=budget_cny)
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
        yield client, service, settings, database, store, adapter


def issue(
    database,
    settings,
    *,
    key="issue-1",
    scope=None,
    max_budget_micros=5_000_000,
    reference="CHANGE-TEST-001",
    operator="owner",
    at_ms=None,
    expires_ms=None,
):
    now = authorization.now_ms() if at_ms is None else at_ms
    return issue_grant(
        database,
        settings,
        scope=scope or GrantScope(True, True, False),
        authorization_reference=reference,
        max_budget_micros=max_budget_micros,
        created_by=operator,
        expires_ms=now + HOUR if expires_ms is None else expires_ms,
        issue_key=key,
        at_ms=now,
    )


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
        "options": {"language": "zh", "highlights": True},
    }


async def create_job(client, service, *, key="create-1", grant_key="grant-1"):
    payload = await verified_payload(client, service, grant_key)
    response = await client.post(
        "analysis-jobs", headers={"Idempotency-Key": key}, json=payload
    )
    return response, payload


def rows(database, sql, params=()):
    with closing(database.connect()) as c:
        return [dict(row) for row in c.execute(sql, params).fetchall()]


def grant_row(database, grant_id):
    found = rows(
        database,
        "SELECT * FROM mobile_authorization_grants WHERE grant_id=?",
        (grant_id,),
    )
    return found[0] if found else None


def events(database, grant_id):
    return rows(
        database,
        "SELECT * FROM mobile_authorization_events WHERE grant_id=? ORDER BY id",
        (grant_id,),
    )


def job_count(settings):
    with sqlite3.connect(settings.database_path) as c:
        return c.execute("SELECT COUNT(*) FROM mobile_jobs").fetchone()[0]


def seed_production_budget(database, *, spent=69_455):
    with closing(database.connect()) as c, c:
        c.execute("BEGIN IMMEDIATE")
        c.execute("DELETE FROM mobile_budget_calls")
        c.execute(
            """UPDATE mobile_budget SET spent_micros=?,reserved_micros=0,
            unknown_micros=0,guard_state='ok',updated_ms=100 WHERE id=1""",
            (spent,),
        )
        if spent:
            c.execute(
                """INSERT INTO mobile_budget_calls(job_id,stage,call_key,state,
                reserved_micros,actual_micros,currency,pricing_version,created_ms,updated_ms)
                VALUES('legacy-job','summary','settled-legacy','settled',? ,?,'CNY',
                'cn-2026-12',100,100)""",
                (max(spent, 70_000), spent),
            )


def apply_migrations_until_045(path: Path) -> None:
    connection = sqlite3.connect(path)
    try:
        connection.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations "
            "(version TEXT PRIMARY KEY, applied_at TEXT NOT NULL)"
        )
        for migration in sorted(MIGRATIONS.glob("*.sql")):
            if migration.name >= "046":
                continue
            connection.executescript(migration.read_text(encoding="utf-8"))
            connection.execute(
                "INSERT INTO schema_migrations(version,applied_at) "
                "VALUES(?,datetime('now'))",
                (migration.name,),
            )
        connection.commit()
    finally:
        connection.close()


# --- migration / historical traceability ---------------------------------


def test_fresh_database_has_no_multi_grant_rows(tmp_path):
    database = Database(tmp_path / "fresh.sqlite3")
    database.initialize()
    status = grant_status(database)
    legacy = status["legacy_authorization"]
    assert legacy["state"] == "available" and legacy["policy"] == "g4b-one-job-v1"
    assert status["migration_applied"] is True
    assert status["grants"] == []


def test_migration_046_backfills_consumed_legacy_row_and_keeps_it_intact(tmp_path):
    path = tmp_path / "upgrade.sqlite3"
    apply_migrations_until_045(path)
    with sqlite3.connect(path) as c:
        c.execute(
            "UPDATE mobile_g4b_authorization SET state='consumed',job_id='job_old',"
            "owner_id='alice',claimed_ms=12345,updated_ms=12345 WHERE id=1"
        )
        c.commit()
    with sqlite3.connect(path) as c:
        c.executescript(
            (MIGRATIONS / "046_mobile_authorization_grants.sql").read_text(
                encoding="utf-8"
            )
        )
    database = Database(path)
    row = grant_row(database, "legacy-g4b-one-job-v1-1")
    assert row["generation"] == 1
    assert row["state"] == "consumed"
    assert row["job_id"] == "job_old"
    assert row["owner_id"] == "alice"
    assert row["claimed_ms"] == 12345
    assert row["authorization_reference"] == "migration:046:mobile_g4b_authorization#1"
    assert json.loads(row["authorized_scope_json"]) == {
        "analysis": True,
        "highlight_reanalysis": False,
        "highlights": True,
    }
    with sqlite3.connect(path) as c:
        legacy = c.execute("SELECT * FROM mobile_g4b_authorization WHERE id=1").fetchone()
    assert legacy[1:6] == ("g4b-one-job-v1", "consumed", "job_old", "alice", 12345)
    assert [e["event"] for e in events(database, "legacy-g4b-one-job-v1-1")] == [
        "consumed"
    ]


# --- grant lifecycle ------------------------------------------------------


async def test_issue_consume_and_reject_reuse(tmp_path):
    async with mobile_app(tmp_path) as (client, service, settings, database, _, _):
        seed_production_budget(database)
        with closing(database.connect()) as c, c:
            c.execute(
                "UPDATE mobile_g4b_authorization SET state='consumed',job_id='job_old',"
                "owner_id='alice',claimed_ms=999,updated_ms=999 WHERE id=1"
            )
        before_budget = budget.snapshot(database)
        issued = issue(database, settings, key="issue-1")
        assert issued["created"] is True
        assert issued["generation"] == 1
        assert issued["state"] == "available"
        assert issued["authorized_scope"] == {
            "analysis": True,
            "highlight_reanalysis": False,
            "highlights": True,
        }
        assert issued["max_budget_micros"] == 5_000_000
        assert [e["event"] for e in events(database, issued["grant_id"])] == ["issued"]

        response, payload = await create_job(client, service)
        assert response.status_code == 202, response.text
        job_id = response.json()["job_id"]
        row = grant_row(database, issued["grant_id"])
        assert row["state"] == "consumed"
        assert row["job_id"] == job_id
        job_row = rows(database, "SELECT owner_id FROM mobile_jobs WHERE id=?", (job_id,))[0]
        assert row["owner_id"] == job_row["owner_id"]
        assert row["consumed_ms"] == row["claimed_ms"]
        assert [e["event"] for e in events(database, issued["grant_id"])] == [
            "issued",
            "consumed",
        ]
        # Historical singleton row is preserved exactly as it was before.
        legacy = rows(database, "SELECT * FROM mobile_g4b_authorization WHERE id=1")[0]
        assert legacy["state"] == "consumed"
        assert legacy["job_id"] == "job_old"
        assert legacy["claimed_ms"] == 999
        # Budget ledger is not modified by issuing or consuming a grant.
        assert budget.snapshot(database) == before_budget

        replay = await client.post(
            "analysis-jobs", headers={"Idempotency-Key": "create-1"}, json=payload
        )
        assert replay.status_code == 202, replay.text
        assert replay.json()["job_id"] == job_id
        assert job_count(settings) == 1
        assert len(events(database, issued["grant_id"])) == 2

        second_payload = await verified_payload(client, service, "grant-2")
        second = await client.post(
            "analysis-jobs",
            headers={"Idempotency-Key": "create-2"},
            json=second_payload,
        )
        assert second.status_code == 409, second.text
        assert second.json()["error"]["code"] == "one_job_limit_reached"
        assert job_count(settings) == 1
        assert grant_row(database, issued["grant_id"])["state"] == "consumed"


async def test_multi_batch_grants_are_independent_and_generations_increase(tmp_path):
    async with mobile_app(tmp_path) as (client, service, settings, database, _, _):
        first = issue(database, settings, key="issue-1")
        one, _ = await create_job(client, service, key="c1", grant_key="g1")
        assert one.status_code == 202, one.text
        for _ in range(8):
            if not await service.worker.run_one():
                break
        assert (await client.get("analysis-jobs/" + one.json()["job_id"])).json()[
            "status"
        ] == "completed"
        second = issue(database, settings, key="issue-2", reference="CHANGE-TEST-002")
        assert second["generation"] == first["generation"] + 1
        assert second["grant_id"] != first["grant_id"]
        two, _ = await create_job(client, service, key="c2", grant_key="g2")
        assert two.status_code == 202, two.text
        assert job_count(settings) == 2
        assert grant_row(database, first["grant_id"])["job_id"] == one.json()["job_id"]
        assert grant_row(database, second["grant_id"])["job_id"] == two.json()["job_id"]
        assert grant_row(database, first["grant_id"])["state"] == "consumed"
        assert grant_row(database, second["grant_id"])["state"] == "consumed"
        third_payload = await verified_payload(client, service, "g3")
        third = await client.post(
            "analysis-jobs", headers={"Idempotency-Key": "c3"}, json=third_payload
        )
        assert third.status_code == 409
        assert third.json()["error"]["code"] == "one_job_limit_reached"


async def test_expired_grant_rejected_and_replaced_batch_expires_old(tmp_path):
    async with mobile_app(tmp_path) as (client, service, settings, database, _, _):
        now = service.repo.clock() - 10_000
        stale = issue(database, settings, key="issue-1", at_ms=now, expires_ms=now + 1000)
        payload = await verified_payload(client, service, "g1")
        rejected = await client.post(
            "analysis-jobs", headers={"Idempotency-Key": "c1"}, json=payload
        )
        assert rejected.status_code == 409, rejected.text
        assert rejected.json()["error"]["code"] == "authorization_expired"
        assert job_count(settings) == 0
        assert grant_row(database, stale["grant_id"])["state"] == "available"

        replacement = issue(database, settings, key="issue-2")
        assert grant_row(database, stale["grant_id"])["state"] == "expired"
        assert replacement["state"] == "available"
        assert [e["event"] for e in events(database, stale["grant_id"])] == [
            "issued",
            "expired",
        ]
        accepted, _ = await create_job(client, service, key="c2", grant_key="g2")
        assert accepted.status_code == 202, accepted.text


async def test_scope_mismatch_rejected_without_consuming_grant(tmp_path):
    async with mobile_app(tmp_path) as (client, service, settings, database, _, _):
        issued = issue(
            database,
            settings,
            key="issue-1",
            scope=GrantScope(True, False, False),
        )
        payload = await verified_payload(client, service, "g1")
        response = await client.post(
            "analysis-jobs", headers={"Idempotency-Key": "c1"}, json=payload
        )
        assert response.status_code == 403, response.text
        assert response.json()["error"]["code"] == "authorization_scope_mismatch"
        assert grant_row(database, issued["grant_id"])["state"] == "available"
        assert job_count(settings) == 0
        with sqlite3.connect(settings.database_path) as c:
            assert c.execute(
                "SELECT COUNT(*) FROM mobile_actions WHERE operation='create'"
            ).fetchone()[0] == 0
            assert c.execute(
                "SELECT state FROM mobile_uploads WHERE id=?",
                (payload["upload_id"],),
            ).fetchone()[0] == "verified"


async def test_highlight_reanalysis_feature_must_be_in_grant_scope(tmp_path):
    from pocket48_summarizer.mobile.repository import Problem

    async with mobile_app(tmp_path) as (client, service, status, database, _, _):
        issue(database, status, key="issue-1")
        response, _ = await create_job(client, service)
        assert response.status_code == 202, response.text
        job_id = response.json()["job_id"]
        owner_id = rows(
            database, "SELECT owner_id FROM mobile_jobs WHERE id=?", (job_id,)
        )[0]["owner_id"]
        with pytest.raises(Problem) as exc:
            service.repo.require_grant_feature(owner_id, job_id, "highlight_reanalysis")
        assert exc.value.status == 403
        assert exc.value.code == "authorization_scope_mismatch"
        # Analysis is part of every valid grant; an unknown feature is refused.
        service.repo.require_grant_feature(owner_id, job_id, "analysis")
        with pytest.raises(Problem) as exc:
            service.repo.require_grant_feature(owner_id, job_id, "unknown")
        assert exc.value.status == 422


async def test_revoked_grant_is_rejected_and_consumed_grant_cannot_be_revoked(tmp_path):
    async with mobile_app(tmp_path) as (client, service, settings, database, _, _):
        issued = issue(database, settings, key="issue-1")
        revoked = revoke_grant(
            database,
            grant_id=issued["grant_id"],
            revoked_by="owner",
            reason="operator cancelled batch",
            at_ms=service.repo.clock(),
        )
        assert revoked["state"] == "revoked"
        assert [e["event"] for e in events(database, issued["grant_id"])] == [
            "issued",
            "revoked",
        ]
        payload = await verified_payload(client, service, "g1")
        response = await client.post(
            "analysis-jobs", headers={"Idempotency-Key": "c1"}, json=payload
        )
        assert response.status_code == 409, response.text
        assert response.json()["error"]["code"] == "authorization_revoked"
        assert job_count(settings) == 0

        replacement = issue(database, settings, key="issue-2")
        accepted, _ = await create_job(client, service, key="c2", grant_key="g2")
        assert accepted.status_code == 202, accepted.text
        with pytest.raises(GrantRefused) as exc:
            revoke_grant(
                database,
                grant_id=replacement["grant_id"],
                revoked_by="owner",
                reason="too late",
                at_ms=service.repo.clock(),
            )
        assert exc.value.code == "grant_not_revocable"
        assert grant_row(database, replacement["grant_id"])["state"] == "consumed"


async def test_issue_idempotency_duplicate_available_and_budget_bounds(tmp_path):
    async with mobile_app(tmp_path) as (_, _service, settings, database, _, _):
        first = issue(database, settings, key="issue-1")
        assert first["created"] is True
        replay = issue(database, settings, key="issue-1")
        assert replay["created"] is False
        assert replay["grant_id"] == first["grant_id"]
        with pytest.raises(GrantRefused) as exc:
            issue(database, settings, key="issue-1", reference="CHANGE-OTHER")
        assert exc.value.code == "issue_key_conflict"
        with pytest.raises(GrantRefused) as exc:
            issue(database, settings, key="issue-2")
        assert exc.value.code == "authorization_already_available"
        with pytest.raises(GrantRefused) as exc:
            issue(database, settings, key="issue-3", max_budget_micros=5_000_001)
        assert exc.value.code == "grant_budget_invalid"
        with pytest.raises(GrantRefused) as exc:
            issue(
                database,
                settings,
                key="issue-4",
                scope=GrantScope(True, False, True),
            )
        assert exc.value.code == "invalid_scope"

    async with mobile_app(tmp_path / "three", budget_cny=3.0) as (
        _,
        _service,
        settings,
        database,
        _,
        _,
    ):
        with pytest.raises(GrantRefused) as exc:
            issue(database, settings, key="issue-three", max_budget_micros=5_000_000)
        assert exc.value.code == "grant_budget_exceeds_ledger"


# --- concurrency, idempotency and atomicity -------------------------------


async def test_concurrent_create_only_one_consumes_grant(tmp_path):
    async with mobile_app(tmp_path) as (client, service, settings, database, _, _):
        issued = issue(database, settings, key="issue-1")
        first = await verified_payload(client, service, "grant-a")
        second = await verified_payload(client, service, "grant-b")
        responses = await asyncio.gather(
            *(
                client.post(
                    "analysis-jobs",
                    headers={"Idempotency-Key": key},
                    json=payload,
                )
                for key, payload in (
                    ("concurrent-a", first),
                    ("concurrent-b", second),
                )
            )
        )
        assert sorted(r.status_code for r in responses) == [202, 409]
        winner = next(r for r in responses if r.status_code == 202)
        rejected = next(r for r in responses if r.status_code == 409)
        assert rejected.json()["error"]["code"] == "one_job_limit_reached"
        assert job_count(settings) == 1
        assert grant_row(database, issued["grant_id"])["job_id"] == winner.json()["job_id"]
        assert [
            e["event"] for e in events(database, issued["grant_id"])
        ].count("consumed") == 1


async def test_grant_consumption_rolls_back_when_job_creation_fails(
    tmp_path, monkeypatch
):
    from pocket48_summarizer.mobile import repository as mobile_repository
    from pocket48_summarizer.mobile.repository import Problem

    def fail_queue(c, owner):
        raise Problem(429, "queue_full", "任务队列已满", True)

    async with mobile_app(tmp_path) as (client, service, settings, database, _, _):
        issued = issue(database, settings, key="issue-1")
        monkeypatch.setattr(mobile_repository, "check_queue", fail_queue)
        payload = await verified_payload(client, service, "g1")
        rejected = await client.post(
            "analysis-jobs", headers={"Idempotency-Key": "c1"}, json=payload
        )
        assert rejected.status_code == 429, rejected.text
        assert rejected.json()["error"]["code"] == "queue_full"
        # The grant was consumed inside the transaction before check_queue and
        # must be restored to available by the rollback.
        row = grant_row(database, issued["grant_id"])
        assert row["state"] == "available"
        assert row["job_id"] is None
        assert [e["event"] for e in events(database, issued["grant_id"])] == ["issued"]
        with sqlite3.connect(settings.database_path) as c:
            assert c.execute("SELECT COUNT(*) FROM mobile_jobs").fetchone()[0] == 0
            assert c.execute(
                "SELECT COUNT(*) FROM mobile_actions WHERE operation='create'"
            ).fetchone()[0] == 0


async def test_database_failure_after_grant_update_rolls_back_atomically(tmp_path):
    async with mobile_app(tmp_path) as (client, service, settings, database, _, _):
        issued = issue(database, settings, key="issue-1")
        with sqlite3.connect(settings.database_path) as c:
            c.execute(
                """CREATE TRIGGER test_fail_job_insert BEFORE INSERT ON mobile_jobs
                BEGIN SELECT RAISE(ABORT, 'simulated interruption'); END"""
            )
            c.commit()
        payload = await verified_payload(client, service, "g1")
        response = await client.post(
            "analysis-jobs", headers={"Idempotency-Key": "c1"}, json=payload
        )
        assert response.status_code == 500, response.text
        assert response.json()["error"]["code"] == "internal_error"
        assert grant_row(database, issued["grant_id"])["state"] == "available"
        assert [e["event"] for e in events(database, issued["grant_id"])] == ["issued"]
        assert job_count(settings) == 0
        with sqlite3.connect(settings.database_path) as c:
            assert c.execute(
                "SELECT COUNT(*) FROM mobile_actions WHERE operation='create'"
            ).fetchone()[0] == 0


async def test_replay_fails_closed_when_grant_missing_or_migration_incomplete(tmp_path):
    async with mobile_app(tmp_path / "missing") as (
        client,
        service,
        settings,
        database,
        _,
        _,
    ):
        issue(database, settings, key="issue-1")
        first, payload = await create_job(client, service)
        assert first.status_code == 202, first.text
        with sqlite3.connect(settings.database_path) as c:
            c.execute("DROP TABLE mobile_authorization_grants")
            c.commit()
        replay = await client.post(
            "analysis-jobs", headers={"Idempotency-Key": "create-1"}, json=payload
        )
        assert replay.status_code == 503, replay.text
        assert replay.json()["error"]["code"] == "authorization_gate_unavailable"

    async with mobile_app(tmp_path / "migration") as (
        client,
        service,
        settings,
        database,
        _,
        _,
    ):
        issue(database, settings, key="issue-1")
        with sqlite3.connect(settings.database_path) as c:
            c.execute(
                "DELETE FROM schema_migrations WHERE version=?",
                (authorization.GRANT_MIGRATION,),
            )
            c.commit()
        payload = await verified_payload(client, service, "g1")
        rejected = await client.post(
            "analysis-jobs", headers={"Idempotency-Key": "c1"}, json=payload
        )
        assert rejected.status_code == 503, rejected.text
        assert rejected.json()["error"]["code"] == "authorization_gate_unavailable"
        assert job_count(settings) == 0


async def test_fail_closed_when_no_grant_or_authorization_corrupt(tmp_path):
    async with mobile_app(tmp_path / "none") as (client, service, settings, database, _, _):
        payload = await verified_payload(client, service, "g1")
        rejected = await client.post(
            "analysis-jobs", headers={"Idempotency-Key": "c1"}, json=payload
        )
        assert rejected.status_code == 503, rejected.text
        assert rejected.json()["error"]["code"] == "authorization_gate_unavailable"
        assert job_count(settings) == 0

    async with mobile_app(tmp_path / "corrupt") as (
        client,
        service,
        settings,
        database,
        _,
        _,
    ):
        issued = issue(database, settings, key="issue-1")
        with sqlite3.connect(settings.database_path) as c:
            c.execute(
                "UPDATE mobile_authorization_grants SET authorized_scope_json=? "
                "WHERE grant_id=?",
                ('{"analysis":true}', issued["grant_id"]),
            )
            c.commit()
        payload = await verified_payload(client, service, "g1")
        rejected = await client.post(
            "analysis-jobs", headers={"Idempotency-Key": "c1"}, json=payload
        )
        assert rejected.status_code == 503, rejected.text
        assert rejected.json()["error"]["code"] == "authorization_gate_unavailable"
        assert job_count(settings) == 0


# --- budget safety --------------------------------------------------------


async def test_budget_guard_fail_closed_cases_reject_submission(tmp_path):
    async with mobile_app(tmp_path / "unknown") as (
        client,
        service,
        settings,
        database,
        _,
        _,
    ):
        issued = issue(database, settings, key="issue-1")
        seed_production_budget(database)
        with closing(database.connect()) as c, c:
            c.execute("BEGIN IMMEDIATE")
            c.execute(
                """INSERT INTO mobile_budget_calls(job_id,stage,call_key,state,
                reserved_micros,actual_micros,currency,pricing_version,created_ms,updated_ms)
                VALUES('j','summary','unknown-1','unknown',100,NULL,'CNY','cn-2026-12',100,100)"""
            )
            c.execute(
                "UPDATE mobile_budget SET unknown_micros=100,updated_ms=100 WHERE id=1"
            )
        payload = await verified_payload(client, service, "g1")
        rejected = await client.post(
            "analysis-jobs", headers={"Idempotency-Key": "c1"}, json=payload
        )
        assert rejected.status_code == 503, rejected.text
        assert rejected.json()["error"]["code"] == "budget_unknown_present"
        assert grant_row(database, issued["grant_id"])["state"] == "available"
        with pytest.raises(GrantRefused) as exc:
            issue(database, settings, key="issue-2")
        assert exc.value.code == "budget_unknown_present"

    async with mobile_app(tmp_path / "guard") as (
        client,
        service,
        settings,
        database,
        _,
        _,
    ):
        issued = issue(database, settings, key="issue-1")
        with closing(database.connect()) as c, c:
            c.execute(
                "UPDATE mobile_budget SET guard_state='fail_closed' WHERE id=1"
            )
        payload = await verified_payload(client, service, "g1")
        rejected = await client.post(
            "analysis-jobs", headers={"Idempotency-Key": "c1"}, json=payload
        )
        assert rejected.status_code == 503, rejected.text
        assert rejected.json()["error"]["code"] == "budget_guard_unavailable"
        assert grant_row(database, issued["grant_id"])["state"] == "available"


async def test_ledger_limit_mismatch_fails_closed_and_history_preserved(tmp_path):
    async with mobile_app(tmp_path) as (client, service, settings, database, _, _):
        issued = issue(database, settings, key="issue-1")
        seed_production_budget(database)
        with closing(database.connect()) as c, c:
            c.execute("UPDATE mobile_budget SET limit_micros=4000000 WHERE id=1")
        payload = await verified_payload(client, service, "g1")
        rejected = await client.post(
            "analysis-jobs", headers={"Idempotency-Key": "c1"}, json=payload
        )
        assert rejected.status_code == 503, rejected.text
        assert rejected.json()["error"]["code"] == "budget_guard_unavailable"
        assert grant_row(database, issued["grant_id"])["state"] == "available"
        # Restoring the configured ¥5 limit preserves historical spend.
        with closing(database.connect()) as c, c:
            c.execute("UPDATE mobile_budget SET limit_micros=5000000 WHERE id=1")
        accepted, _ = await create_job(client, service, key="c2", grant_key="g2")
        assert accepted.status_code == 202, accepted.text
        snap = budget.snapshot(database)
        assert snap["ledger"]["limit_micros"] == 5_000_000
        assert snap["ledger"]["spent_micros"] == 69_455
        assert snap["ledger"]["reserved_micros"] == 0
        assert snap["ledger"]["unknown_micros"] == 0
        assert snap["ledger"]["guard_state"] == "ok"


async def test_granted_job_enforces_single_task_cap_not_cumulative_spend(tmp_path):
    async with mobile_app(tmp_path) as (client, service, settings, database, _, _):
        seed_production_budget(database, spent=4_999_000)
        issue(database, settings, key="issue-1", max_budget_micros=100_000)
        response, _ = await create_job(client, service)
        assert response.status_code == 202, response.text
        job_id = response.json()["job_id"]
        now = service.repo.clock()
        # Cumulative ledger spend is already 4,999,000 of the 5,000,000 limit,
        # but the granted job's own 100,000 single-task cap still allows 60,000.
        with closing(database.connect()) as c, c:
            c.execute("BEGIN IMMEDIATE")
            budget.reserve(
                c,
                settings,
                job_id=job_id,
                stage="summary",
                call_key="single-cap-call-1",
                cost_micros=60_000,
                now=now,
            )
        with pytest.raises(StageFailure) as exc, closing(database.connect()) as c, c:
            c.execute("BEGIN IMMEDIATE")
            budget.reserve(
                c,
                settings,
                job_id=job_id,
                stage="summary",
                call_key="single-cap-call-2",
                cost_micros=50_000,
                now=now,
            )
        assert exc.value.code == "budget_exceeded"
        with closing(database.connect()) as c, c:
            c.execute("BEGIN IMMEDIATE")
            budget.settle_key(c, "single-cap-call-1", 60_000, now + 1)
        snap = budget.snapshot(database)
        assert snap["ledger"]["spent_micros"] == 4_999_000 + 60_000
        assert snap["ledger"]["guard_state"] == "ok"


# --- worker lifecycle -----------------------------------------------------


@pytest.mark.parametrize("outcome", ["completed", "failed", "unknown", "cancelled"])
async def test_worker_outcomes_keep_grant_consumed(tmp_path, outcome):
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
        database,
        _,
        _,
    ):
        issued = issue(database, settings, key="issue-1")
        first, _ = await create_job(client, service)
        assert first.status_code == 202, first.text
        job_id = first.json()["job_id"]
        path = "analysis-jobs/" + job_id
        if outcome == "completed":
            for _ in range(8):
                if not await service.worker.run_one():
                    break
            status = (await client.get(path)).json()
            assert status["status"] == "completed"
        elif outcome == "cancelled":
            cancelled = await client.post(
                path + "/cancel", headers={"Idempotency-Key": "cancel-1"}
            )
            assert cancelled.status_code == 202, cancelled.text
            assert cancelled.json()["status"] == "cancelled"
        else:
            assert await service.worker.run_one()
            status = (await client.get(path)).json()
            assert status["status"] in ("failed", "partial_failed")
        row = grant_row(database, issued["grant_id"])
        assert row["state"] == "consumed" and row["job_id"] == job_id
        payload = await verified_payload(client, service, "after")
        rejected = await client.post(
            "analysis-jobs", headers={"Idempotency-Key": "after-key"}, json=payload
        )
        assert rejected.status_code == 409, rejected.text
        assert rejected.json()["error"]["code"] == "one_job_limit_reached"
        assert job_count(settings) == 1


async def test_api_and_worker_restart_preserve_consumed_grant(tmp_path):
    async with mobile_app(tmp_path) as (client, service, settings, database, store, adapter):
        issued = issue(database, settings, key="issue-1")
        first, _ = await create_job(client, service)
        assert first.status_code == 202, first.text
        job_id = first.json()["job_id"]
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
        restarted_worker = MobileWorker(settings, service.repo, store, None)
        await restarted_worker.start()
        await restarted_worker.stop()
        row = grant_row(database, issued["grant_id"])
        assert row["state"] == "consumed" and row["job_id"] == job_id
        assert job_count(settings) == 1


async def test_single_worker_instance_lock_and_lease_recovery(tmp_path):
    async with mobile_app(tmp_path) as (
        client,
        service,
        settings,
        database,
        store,
        adapter,
    ):
        issued = issue(database, settings, key="issue-1")
        first, _ = await create_job(client, service)
        assert first.status_code == 202, first.text
        job_id = first.json()["job_id"]
        worker = MobileWorker(settings, service.repo, store, None)
        await worker.start()
        try:
            second = MobileWorker(settings, service.repo, store, None)
            with pytest.raises(RuntimeError, match="Another MobileWorker instance"):
                await second.start()
        finally:
            await worker.stop()
        # Simulate a lost worker lease and reclaim by a new worker instance.
        first_claim = MobileWorker(settings, service.repo, store, adapter).claim()
        assert first_claim is not None and first_claim[0] == job_id
        with closing(database.connect()) as c, c:
            c.execute("BEGIN IMMEDIATE")
            c.execute("UPDATE mobile_slots SET lease_until_ms=0 WHERE id=1")
            c.execute("UPDATE mobile_jobs SET lease_until_ms=0 WHERE id=?", (job_id,))
        recovered = MobileWorker(settings, service.repo, store, adapter).claim()
        assert recovered is not None and recovered[0] == job_id
        assert recovered[2] > first_claim[2]
        assert grant_row(database, issued["grant_id"])["state"] == "consumed"


# --- safety gate / restore compatibility ----------------------------------


async def test_restore_safety_gate_blocks_issue_and_submission(tmp_path):
    async with mobile_app(tmp_path) as (client, service, settings, database, _, _):
        issued = issue(database, settings, key="issue-1")
        gate = Path(settings.data_dir) / GATE_FILENAME
        gate.write_text(json.dumps({"version": 1}), encoding="utf-8")
        payload = await verified_payload(client, service, "g1")
        rejected = await client.post(
            "analysis-jobs", headers={"Idempotency-Key": "c1"}, json=payload
        )
        assert rejected.status_code == 503, rejected.text
        assert rejected.json()["error"]["code"] == "restore_safety_gate"
        assert grant_row(database, issued["grant_id"])["state"] == "available"
        with pytest.raises(GrantRefused) as exc:
            issue(database, settings, key="issue-2")
        assert exc.value.code == "restore_safety_gate"


def test_restore_verify_and_audit_track_authorization_grants(tmp_path):
    sys.path.insert(0, str(ROOT / "scripts"))
    try:
        import ops_restore
    finally:
        sys.path.pop(0)
    database_path = tmp_path / "restore.sqlite3"
    database = Database(database_path)
    database.initialize()
    settings = settings_for(tmp_path)
    budget.ensure(database, settings, authorization.now_ms())
    issued = issue(database, settings, key="issue-1")
    summary = ops_restore.verify_backup(database_path, MIGRATIONS)
    assert summary["integrity"] == "ok"
    # Corrupting a grant's scope JSON fails backup verification.
    connection = sqlite3.connect(database_path)
    try:
        connection.execute(
            "UPDATE mobile_authorization_grants SET authorized_scope_json='{}' "
            "WHERE grant_id=?",
            (issued["grant_id"],),
        )
        connection.commit()
    finally:
        connection.close()
    with pytest.raises(ops_restore.VerifyError):
        ops_restore.verify_backup(database_path, MIGRATIONS)


# --- admin CLI ------------------------------------------------------------


def _load_cli():
    spec = importlib.util.spec_from_file_location(
        "mobile_authorize_cli", ROOT / "scripts/mobile_authorize.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_admin_cli_dry_run_issue_idempotency_revoke_and_status(
    tmp_path, capsys, monkeypatch
):
    cli = _load_cli()
    env_file, _settings, database = _cli_env(tmp_path, monkeypatch)
    base = ["--env-file", str(env_file)]

    assert cli.main(base + ["status"]) == 0
    status = json.loads(capsys.readouterr().out)
    assert status["migration_applied"] is True and status["grants"] == []

    issue_args = base + [
        "issue",
        "--scope",
        "analysis,highlights",
        "--max-budget-cny",
        "5",
        "--authorization-reference",
        "CHANGE-2026-TEST",
        "--operator",
        "owner",
        "--expires-in-hours",
        "24",
        "--idempotency-key",
        "cli-issue-1",
    ]
    assert cli.main(issue_args) == 0
    dry = json.loads(capsys.readouterr().out)
    assert dry["dry_run"] is True and dry["max_budget_micros"] == 5_000_000
    assert grant_status(database)["grants"] == []

    assert cli.main(issue_args + ["--confirm"]) == 0
    created = json.loads(capsys.readouterr().out)
    assert created["created"] is True
    grant_id = created["grant_id"]
    assert created["authorization_reference"] == "CHANGE-2026-TEST"

    assert cli.main(issue_args) == 0
    replay_dry = json.loads(capsys.readouterr().out)
    assert replay_dry["ok"] is True
    assert replay_dry["replay"] is True
    assert replay_dry["would_create"] is False
    assert replay_dry["blocking"] == []
    assert replay_dry["existing_grant_id"] == grant_id

    assert cli.main(issue_args + ["--confirm"]) == 0
    again = json.loads(capsys.readouterr().out)
    assert again["created"] is False and again["grant_id"] == grant_id

    assert cli.main(
        [
            *base,
            "revoke",
            "--grant-id",
            grant_id,
            "--operator",
            "owner",
            "--reason",
            "cancelled",
        ]
    ) == 0
    revoke_dry = json.loads(capsys.readouterr().out)
    assert revoke_dry["dry_run"] is True
    assert grant_row(database, grant_id)["state"] == "available"

    assert cli.main(
        [
            *base,
            "revoke",
            "--grant-id",
            grant_id,
            "--operator",
            "owner",
            "--reason",
            "cancelled",
            "--confirm",
        ]
    ) == 0
    revoked = json.loads(capsys.readouterr().out)
    assert revoked["state"] == "revoked"
    assert cli.main(base + ["status"]) == 0
    final = json.loads(capsys.readouterr().out)
    assert final["grants"][0]["state"] == "revoked"
    assert [event["event"] for event in final["events"]] == ["issued", "revoked"]
    assert cli.main(
        [
            *base,
            "issue",
            "--scope",
            "analysis",
            "--max-budget-cny",
            "5.01",
            "--authorization-reference",
            "X",
            "--operator",
            "owner",
            "--expires-in-hours",
            "1",
            "--idempotency-key",
            "cli-bad",
            "--confirm",
        ]
    ) == 2
    capsys.readouterr()


# --- FIX-01: strict single-job gating and issuance concurrency -------------


async def test_concurrent_grant_issuance_only_one_succeeds(tmp_path):
    async with mobile_app(tmp_path) as (_, _service, settings, database, _, _):
        barrier = threading.Barrier(2)

        def attempt(key):
            barrier.wait()
            try:
                return ("ok", issue(database, settings, key=key))
            except GrantRefused as exc:
                return ("err", exc.code)

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(attempt, ["issue-concurrent-a", "issue-concurrent-b"]))
        assert sum(1 for status, _ in results if status == "ok") == 1
        assert [
            code for status, code in results if status == "err"
        ] == ["authorization_already_available"]
        assert len(rows(database, "SELECT * FROM mobile_authorization_grants")) == 1


async def test_active_job_and_worker_lease_block_new_grant_and_second_job(tmp_path):
    async with mobile_app(tmp_path) as (
        client,
        service,
        settings,
        database,
        store,
        adapter,
    ):
        first = issue(database, settings, key="issue-1")
        response, _ = await create_job(client, service)
        assert response.status_code == 202, response.text
        job_id = response.json()["job_id"]

        with pytest.raises(GrantRefused) as exc:
            issue(database, settings, key="issue-2")
        assert exc.value.code == "active_job_in_progress"

        second_payload = await verified_payload(client, service, "g2")
        second = await client.post(
            "analysis-jobs",
            headers={"Idempotency-Key": "c2"},
            json=second_payload,
        )
        assert second.status_code == 409, second.text
        assert second.json()["error"]["code"] == "one_job_limit_reached"
        assert job_count(settings) == 1

        claimed = MobileWorker(settings, service.repo, store, adapter).claim()
        assert claimed is not None and claimed[0] == job_id
        with pytest.raises(GrantRefused) as exc:
            issue(database, settings, key="issue-3")
        assert exc.value.code == "active_job_in_progress"

        # Even if the job row is terminal, a residual Worker lease blocks issuance.
        with closing(database.connect()) as c, c:
            c.execute("BEGIN IMMEDIATE")
            c.execute(
                "UPDATE mobile_jobs SET state='completed',updated_ms=updated_ms "
                "WHERE id=?",
                (job_id,),
            )
        with pytest.raises(GrantRefused) as exc:
            issue(database, settings, key="issue-4")
        assert exc.value.code == "active_job_in_progress"
        assert grant_row(database, first["grant_id"])["state"] == "consumed"


async def test_unsettled_call_or_reservation_blocks_next_grant_until_settled(tmp_path):
    async with mobile_app(tmp_path) as (client, service, settings, database, _, _):
        first = issue(database, settings, key="issue-1")
        response, _ = await create_job(client, service)
        assert response.status_code == 202, response.text
        job_id = response.json()["job_id"]
        now = service.repo.clock()
        with closing(database.connect()) as c, c:
            c.execute("BEGIN IMMEDIATE")
            c.execute(
                "UPDATE mobile_jobs SET state='completed',updated_ms=? WHERE id=?",
                (now, job_id),
            )
            c.execute(
                """INSERT INTO mobile_budget_calls(job_id,stage,call_key,state,
                reserved_micros,actual_micros,currency,pricing_version,created_ms,updated_ms)
                VALUES(?,'summary','unsettled-call','calling',100,NULL,'CNY',
                'cn-2026-12',?,?)""",
                (job_id, now, now),
            )
            c.execute(
                "UPDATE mobile_budget SET reserved_micros=100,updated_ms=? WHERE id=1",
                (now,),
            )
        with pytest.raises(GrantRefused) as exc:
            issue(database, settings, key="issue-2")
        assert exc.value.code == "budget_calls_unsettled"
        assert grant_row(database, first["grant_id"])["state"] == "consumed"

        with closing(database.connect()) as c, c:
            c.execute("BEGIN IMMEDIATE")
            budget.settle_key(c, "unsettled-call", 60, now + 1, settings)
        second = issue(database, settings, key="issue-2")
        assert second["generation"] == 2 and second["state"] == "available"
        accepted, _ = await create_job(client, service, key="c2", grant_key="g2")
        assert accepted.status_code == 202, accepted.text


# --- FIX-02: worker authorization and single-task budget ------------------


async def test_single_task_budget_aggregates_settled_reserved_unknown_and_retries(
    tmp_path,
):
    async with mobile_app(tmp_path) as (client, service, settings, database, _, _):
        issue(database, settings, key="issue-1", max_budget_micros=5_000_000)
        response, _ = await create_job(client, service)
        assert response.status_code == 202, response.text
        job_id = response.json()["job_id"]
        now = service.repo.clock()

        def reserve(key, stage, cost):
            with closing(database.connect()) as c, c:
                c.execute("BEGIN IMMEDIATE")
                budget.reserve(
                    c,
                    settings,
                    job_id=job_id,
                    stage=stage,
                    call_key=key,
                    cost_micros=cost,
                    now=now,
                )

        reserve("task-asr", "asr", 1_440_000)
        with closing(database.connect()) as c, c:
            c.execute("BEGIN IMMEDIATE")
            budget.settle_key(c, "task-asr", 1_000_000, now + 1, settings)
            # Duplicate settlement replay must not double charge.
            budget.settle_key(c, "task-asr", 1_000_000, now + 2, settings)
        assert budget.snapshot(database)["ledger"]["spent_micros"] == 1_000_000
        reserve("task-summary-unknown", "summary", 1_500_000)
        with closing(database.connect()) as c, c:
            c.execute("BEGIN IMMEDIATE")
            budget.freeze_key(c, "task-summary-unknown", now + 3)
        reserve("task-highlight", "highlight", 1_000_000)
        reserve("task-retry", "summary", 1_500_000)
        with pytest.raises(StageFailure) as exc:
            reserve("task-over", "summary", 1)
        assert exc.value.code == "budget_exceeded"
        snap = budget.snapshot(database)
        assert snap["ledger"]["spent_micros"] == 1_000_000
        assert snap["ledger"]["unknown_micros"] == 1_500_000
        assert snap["ledger"]["reserved_micros"] == 2_500_000


async def test_concurrent_budget_reservations_respect_single_task_cap(tmp_path):
    async with mobile_app(tmp_path) as (client, service, settings, database, _, _):
        issue(database, settings, key="issue-1", max_budget_micros=100_000)
        response, _ = await create_job(client, service)
        assert response.status_code == 202, response.text
        job_id = response.json()["job_id"]
        now = service.repo.clock()
        barrier = threading.Barrier(2)

        def attempt(key):
            barrier.wait()
            try:
                with closing(database.connect()) as c, c:
                    c.execute("BEGIN IMMEDIATE")
                    budget.reserve(
                        c,
                        settings,
                        job_id=job_id,
                        stage="summary",
                        call_key=key,
                        cost_micros=60_000,
                        now=now,
                    )
                return "ok"
            except StageFailure as exc:
                return exc.code

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(attempt, ["concurrent-cost-a", "concurrent-cost-b"]))
        assert sorted(results) == ["budget_exceeded", "ok"]
        snap = budget.snapshot(database)
        assert snap["ledger"]["reserved_micros"] == 60_000


async def test_multiple_batches_cumulative_spend_exceeds_twenty_cny(tmp_path):
    async with mobile_app(tmp_path) as (client, service, settings, database, _, _):
        seen_spent = []
        for batch in range(5):
            issued = issue(
                database,
                settings,
                key=f"issue-{batch}",
                reference=f"CHANGE-CUMULATIVE-{batch}",
            )
            response, _ = await create_job(
                client, service, key=f"create-{batch}", grant_key=f"grant-{batch}"
            )
            assert response.status_code == 202, response.text
            job_id = response.json()["job_id"]
            now = service.repo.clock()
            with closing(database.connect()) as c, c:
                c.execute("BEGIN IMMEDIATE")
                budget.reserve(
                    c,
                    settings,
                    job_id=job_id,
                    stage="summary",
                    call_key=f"batch-call-{batch}",
                    cost_micros=5_000_000,
                    now=now,
                )
                budget.settle_key(c, f"batch-call-{batch}", 5_000_000, now + 1, settings)
                c.execute(
                    "UPDATE mobile_jobs SET state='completed',updated_ms=? WHERE id=?",
                    (now + 1, job_id),
                )
            snap = budget.snapshot(database)
            seen_spent.append(snap["ledger"]["spent_micros"])
            assert snap["ledger"]["guard_state"] == "ok"
            assert grant_row(database, issued["grant_id"])["state"] == "consumed"
        assert seen_spent == [
            5_000_000,
            10_000_000,
            15_000_000,
            20_000_000,
            25_000_000,
        ]
        assert budget.snapshot(database)["ledger"]["limit_micros"] == 5_000_000
        assert budget.snapshot(database)["ledger"]["guard_state"] == "ok"
        sixth = issue(database, settings, key="issue-next")
        assert sixth["generation"] == 6 and sixth["state"] == "available"
        assert len(rows(database, "SELECT * FROM mobile_budget_calls")) == 5


async def test_worker_rejects_missing_or_tampered_grant_without_paid_execution(tmp_path):
    async with mobile_app(tmp_path / "missing") as (
        client,
        service,
        settings,
        database,
        _store,
        adapter,
    ):
        issue(database, settings, key="issue-1")
        response, _ = await create_job(client, service)
        assert response.status_code == 202, response.text
        with sqlite3.connect(settings.database_path) as c:
            c.execute("DROP TRIGGER mobile_authorization_grants_no_delete")
            c.execute(
                "DELETE FROM mobile_authorization_grants WHERE job_id=?",
                (response.json()["job_id"],),
            )
            c.commit()
        assert await service.worker.run_one() is False
        assert adapter.calls == []
        assert rows(database, "SELECT * FROM mobile_budget_calls") == []

    async with mobile_app(tmp_path / "owner") as (
        client,
        service,
        settings,
        database,
        _store,
        adapter,
    ):
        issue(database, settings, key="issue-1")
        response, _ = await create_job(client, service)
        assert response.status_code == 202, response.text
        with sqlite3.connect(settings.database_path) as c:
            c.execute("DROP TRIGGER mobile_authorization_grants_terminal_immutable")
            c.execute(
                "UPDATE mobile_authorization_grants SET owner_id='other-owner' "
                "WHERE job_id=?",
                (response.json()["job_id"],),
            )
            c.commit()
        assert await service.worker.run_one() is False
        assert adapter.calls == []

    async with mobile_app(tmp_path / "budget") as (
        client,
        service,
        settings,
        database,
        _store,
        adapter,
    ):
        issue(database, settings, key="issue-1")
        response, _ = await create_job(client, service)
        assert response.status_code == 202, response.text
        with sqlite3.connect(settings.database_path) as c:
            c.execute("DROP TRIGGER mobile_authorization_grants_terminal_immutable")
            c.execute(
                "UPDATE mobile_authorization_grants SET max_budget_micros=5000001 "
                "WHERE job_id=?",
                (response.json()["job_id"],),
            )
            c.commit()
        assert await service.worker.run_one() is False
        assert adapter.calls == []

    async with mobile_app(tmp_path / "migration") as (
        client,
        service,
        settings,
        database,
        _store,
        adapter,
    ):
        issue(database, settings, key="issue-1")
        response, _ = await create_job(client, service)
        assert response.status_code == 202, response.text
        with sqlite3.connect(settings.database_path) as c:
            c.execute(
                "DELETE FROM schema_migrations WHERE version=?",
                (authorization.GRANT_MIGRATION,),
            )
            c.commit()
        assert await service.worker.run_one() is False
        assert adapter.calls == []


async def test_worker_scope_mismatch_and_expired_consumed_grant_handling(tmp_path):
    async with mobile_app(tmp_path / "scope") as (
        client,
        service,
        settings,
        database,
        _store,
        _,
    ):
        issue(database, settings, key="issue-1")
        response, _ = await create_job(client, service)
        assert response.status_code == 202, response.text
        job_id = response.json()["job_id"]
        with sqlite3.connect(settings.database_path) as c:
            c.execute("DROP TRIGGER mobile_authorization_grants_terminal_immutable")
            c.execute(
                "UPDATE mobile_authorization_grants SET authorized_scope_json=? "
                "WHERE job_id=?",
                ('{"analysis":true,"highlight_reanalysis":false,"highlights":false}', job_id),
            )
            c.commit()
        with pytest.raises(StageFailure) as exc:
            service.worker.verify_paid_execution(job_id, "highlighting")
        assert exc.value.code == "authorization_scope_mismatch"
        now = service.repo.clock()
        with pytest.raises(StageFailure) as exc, closing(database.connect()) as c, c:
            c.execute("BEGIN IMMEDIATE")
            budget.reserve(
                c,
                settings,
                job_id=job_id,
                stage="highlight",
                call_key="scope-blocked",
                cost_micros=100,
                now=now,
            )
        assert exc.value.code == "authorization_scope_mismatch"

    async with mobile_app(tmp_path / "expired") as (
        client,
        service,
        settings,
        database,
        _store,
        adapter,
    ):
        now = service.repo.clock()
        issued = issue(
            database,
            settings,
            key="issue-short",
            at_ms=now,
            expires_ms=now + 1000,
        )
        response, _ = await create_job(client, service)
        assert response.status_code == 202, response.text
        job_id = response.json()["job_id"]
        service.repo.clock = lambda: now + 10_000_000
        for _ in range(8):
            if not await service.worker.run_one():
                break
        status = (await client.get("analysis-jobs/" + job_id)).json()
        assert status["status"] == "completed"
        assert adapter.calls
        assert grant_row(database, issued["grant_id"])["state"] == "consumed"


async def test_worker_restart_does_not_reset_single_task_budget(tmp_path):
    async with mobile_app(tmp_path) as (client, service, settings, database, store, adapter):
        issue(database, settings, key="issue-1", max_budget_micros=100_000)
        response, _ = await create_job(client, service)
        assert response.status_code == 202, response.text
        job_id = response.json()["job_id"]
        now = service.repo.clock()
        with closing(database.connect()) as c, c:
            c.execute("BEGIN IMMEDIATE")
            budget.reserve(
                c,
                settings,
                job_id=job_id,
                stage="summary",
                call_key="restart-call",
                cost_micros=60_000,
                now=now,
            )
        before = budget.snapshot(database)
        budget.recover_after_restart(database, now + 1)
        after = budget.snapshot(database)
        assert after["ledger"]["spent_micros"] == before["ledger"]["spent_micros"] == 0
        assert after["ledger"]["reserved_micros"] == 0
        assert after["ledger"]["unknown_micros"] == 60_000
        MobileWorker(settings, service.repo, store, adapter)
        with pytest.raises(StageFailure) as exc, closing(database.connect()) as c, c:
            c.execute("BEGIN IMMEDIATE")
            budget.reserve(
                c,
                settings,
                job_id=job_id,
                stage="summary",
                call_key="restart-over",
                cost_micros=50_000,
                now=now + 2,
            )
        assert exc.value.code == "budget_exceeded"
        with closing(database.connect()) as c, c:
            c.execute("BEGIN IMMEDIATE")
            budget.reserve(
                c,
                settings,
                job_id=job_id,
                stage="summary",
                call_key="restart-ok",
                cost_micros=40_000,
                now=now + 3,
            )


# --- FIX-05: CLI preflight and idempotency semantics ----------------------


def _cli_env(tmp_path, monkeypatch, *, policy="g4b-multi-grant-v2"):
    data_dir = tmp_path / "data"
    monkeypatch.setenv("DATA_DIR", str(data_dir))
    monkeypatch.setenv("DATABASE_NAME", "cli.sqlite3")
    monkeypatch.setenv("MAINTENANCE_DIR", str(tmp_path / "run"))
    env_file = tmp_path / "app.env"
    env_file.write_text(
        "\n".join(
            [
                f"DATA_DIR={data_dir}",
                "DATABASE_NAME=cli.sqlite3",
                "MOBILE_SINGLE_JOB_GATE_ENABLED=true",
                f"MOBILE_AUTHORIZATION_POLICY={policy}",
                "MOBILE_BUDGET_CNY=5",
                "AUTH_REQUIRED=true",
            ]
        ),
        encoding="utf-8",
    )
    settings = Settings(_env_file=env_file)
    settings.prepare_directories()
    database = Database(settings.database_path)
    database.initialize()
    budget.ensure(database, settings, authorization.now_ms())
    return env_file, settings, database


def test_cli_dry_run_is_true_read_only_preflight(tmp_path, capsys, monkeypatch):
    cli = _load_cli()
    env_file, settings, database = _cli_env(tmp_path, monkeypatch)
    base = ["--env-file", str(env_file)]
    issue_args = base + [
        "issue",
        "--scope",
        "analysis,highlights",
        "--max-budget-cny",
        "5",
        "--authorization-reference",
        "CHANGE-PREFLIGHT",
        "--operator",
        "owner",
        "--expires-in-hours",
        "24",
        "--idempotency-key",
        "preflight-1",
    ]
    before_grants = grant_status(database)
    before_budget = budget.snapshot(database)
    assert cli.main(issue_args) == 0
    dry = json.loads(capsys.readouterr().out)
    assert dry["ok"] is True and dry["blocking"] == []
    assert dry["checks"]["migration_applied"] is True
    assert dry["checks"]["authorization_policy"] is True
    assert dry["checks"]["restore_safety_gate_inactive"] is True
    assert dry["checks"]["no_active_jobs"] is True
    assert dry["checks"]["no_available_grant"] is True
    assert dry["checks"]["no_unsettled_calls_or_reservations"] is True
    assert dry["checks"]["no_unknown_costs"] is True
    assert dry["checks"]["budget_guard_ok"] is True
    assert dry["checks"]["ledger_limit_covers_grant"] is True
    assert grant_status(database) == before_grants
    assert budget.snapshot(database) == before_budget

    gate = Path(settings.data_dir) / GATE_FILENAME
    gate.write_text('{"version":1}', encoding="utf-8")
    assert cli.main(issue_args) == 2
    refused = json.loads(capsys.readouterr().out)
    assert refused["ok"] is False
    assert "restore_safety_gate" in refused["blocking"]
    assert grant_status(database)["grants"] == []

    legacy = Settings(_env_file=env_file)
    legacy.mobile_authorization_policy = "g4b-one-job-v1"
    result = authorization.preflight_issue(
        database,
        legacy,
        scope=GrantScope(True, True, False),
        authorization_reference="CHANGE",
        max_budget_micros=5_000_000,
        created_by="owner",
        expires_ms=authorization.now_ms() + HOUR,
        issue_key="preflight-policy",
        restore_gate=False,
    )
    assert result["ok"] is False and "policy_mismatch" in result["blocking"]
    with pytest.raises(GrantRefused) as exc:
        authorization.preflight_issue(
            database,
            settings,
            scope=GrantScope(True, False, True),
            authorization_reference="CHANGE",
            max_budget_micros=5_000_000,
            created_by="owner",
            expires_ms=authorization.now_ms() + HOUR,
            issue_key="preflight-scope",
            restore_gate=False,
        )
    assert exc.value.code == "invalid_scope"


async def test_preflight_idempotent_replay_distinguishes_existing_grant(tmp_path):
    async with mobile_app(tmp_path) as (client, service, settings, database, _, _):
        now = authorization.now_ms()
        issued = issue(
            database,
            settings,
            key="replay-key",
            at_ms=now,
            expires_ms=now + HOUR,
        )
        preview = authorization.preflight_issue(
            database,
            settings,
            scope=GrantScope(True, True, False),
            authorization_reference="CHANGE-TEST-001",
            max_budget_micros=5_000_000,
            created_by="owner",
            expires_ms=now + 60_000 + HOUR,
            issue_key="replay-key",
            validity_ms=HOUR,
            at_ms=now + 60_000,
            restore_gate=False,
        )
        assert preview["ok"] is True
        assert preview["replay"] is True
        assert preview["would_create"] is False
        assert preview["blocking"] == []
        assert preview["existing_grant_id"] == issued["grant_id"]
        assert preview["existing_state"] == "available"
        assert preview["existing_expires_ms"] == issued["expires_ms"]
        assert preview["checks"]["idempotency"] == "same_request_exists"
        assert "authorization_already_available" not in preview["blocking"]
        assert len(rows(database, "SELECT * FROM mobile_authorization_grants")) == 1
        assert len(events(database, issued["grant_id"])) == 1

        replayed = issue(
            database,
            settings,
            key="replay-key",
            at_ms=now + 60_000,
            expires_ms=now + 60_000 + HOUR,
        )
        assert replayed["created"] is False
        assert replayed["grant_id"] == issued["grant_id"]
        assert replayed["expires_ms"] == issued["expires_ms"]

        response, _ = await create_job(client, service)
        assert response.status_code == 202, response.text
        active_replay = authorization.preflight_issue(
            database,
            settings,
            scope=GrantScope(True, True, False),
            authorization_reference="CHANGE-TEST-001",
            max_budget_micros=5_000_000,
            created_by="owner",
            expires_ms=now + 120_000 + HOUR,
            issue_key="replay-key",
            validity_ms=HOUR,
            at_ms=now + 120_000,
            restore_gate=False,
        )
        assert active_replay["ok"] is True
        assert active_replay["replay"] is True
        assert active_replay["blocking"] == []
        assert active_replay["existing_state"] == "consumed"
        assert active_replay["checks"]["no_active_jobs"] is False

        new_issuance = authorization.preflight_issue(
            database,
            settings,
            scope=GrantScope(True, True, False),
            authorization_reference="CHANGE-NEW",
            max_budget_micros=5_000_000,
            created_by="owner",
            expires_ms=now + 120_000 + HOUR,
            issue_key="new-key",
            validity_ms=HOUR,
            at_ms=now + 120_000,
            restore_gate=False,
        )
        assert new_issuance["ok"] is False
        assert new_issuance["would_create"] is True
        assert "active_job_in_progress" in new_issuance["blocking"]

        conflict = authorization.preflight_issue(
            database,
            settings,
            scope=GrantScope(True, False, False),
            authorization_reference="CHANGE-TEST-001",
            max_budget_micros=5_000_000,
            created_by="owner",
            expires_ms=now + 120_000 + HOUR,
            issue_key="replay-key",
            validity_ms=HOUR,
            at_ms=now + 120_000,
            restore_gate=False,
        )
        assert conflict["ok"] is False
        assert conflict["replay"] is False
        assert "issue_key_conflict" in conflict["blocking"]

        gate = Path(settings.data_dir) / GATE_FILENAME
        gate.write_text('{"version":1}', encoding="utf-8")
        gated_replay = authorization.preflight_issue(
            database,
            settings,
            scope=GrantScope(True, True, False),
            authorization_reference="CHANGE-TEST-001",
            max_budget_micros=5_000_000,
            created_by="owner",
            expires_ms=now + 120_000 + HOUR,
            issue_key="replay-key",
            validity_ms=HOUR,
            at_ms=now + 120_000,
        )
        assert gated_replay["ok"] is False
        assert gated_replay["replay"] is True
        assert "restore_safety_gate" in gated_replay["blocking"]


async def test_preflight_and_issue_idempotency_semantics(tmp_path):
    async with mobile_app(tmp_path) as (client, service, settings, database, _, _):
        now = authorization.now_ms()
        first = issue(
            database,
            settings,
            key="idem-1",
            at_ms=now,
            expires_ms=now + HOUR,
        )
        assert first["created"] is True
        replay = issue(
            database,
            settings,
            key="idem-1",
            at_ms=now + 60_000,
            expires_ms=now + 60_000 + HOUR,
        )
        assert replay["created"] is False
        assert replay["grant_id"] == first["grant_id"]
        assert replay["expires_ms"] == first["expires_ms"]
        for kwargs in (
            {"scope": GrantScope(True, False, False)},
            {"max_budget_micros": 4_000_000},
            {"reference": "CHANGE-OTHER"},
            {"expires_ms": now + 60_000 + 2 * HOUR},
        ):
            with pytest.raises(GrantRefused) as exc:
                issue(database, settings, key="idem-1", at_ms=now + 60_000, **kwargs)
            assert exc.value.code == "issue_key_conflict"

        gate_active = authorization.preflight_issue(
            database,
            settings,
            scope=GrantScope(True, True, False),
            authorization_reference="CHANGE",
            max_budget_micros=5_000_000,
            created_by="owner",
            expires_ms=authorization.now_ms() + HOUR,
            issue_key="preflight-available",
            restore_gate=False,
        )
        assert gate_active["ok"] is False
        assert "authorization_already_available" in gate_active["blocking"]
        assert gate_active["checks"]["no_available_grant"] is False

        response, _ = await create_job(client, service)
        assert response.status_code == 202, response.text
        job_id = response.json()["job_id"]
        active = authorization.preflight_issue(
            database,
            settings,
            scope=GrantScope(True, True, False),
            authorization_reference="CHANGE",
            max_budget_micros=5_000_000,
            created_by="owner",
            expires_ms=authorization.now_ms() + HOUR,
            issue_key="preflight-active",
            restore_gate=False,
        )
        assert active["ok"] is False
        assert "active_job_in_progress" in active["blocking"]
        assert active["checks"]["no_active_jobs"] is False

        now2 = authorization.now_ms()
        with closing(database.connect()) as c, c:
            c.execute("BEGIN IMMEDIATE")
            c.execute(
                "UPDATE mobile_jobs SET state='completed',updated_ms=? WHERE id=?",
                (now2, job_id),
            )
            c.execute(
                """INSERT INTO mobile_budget_calls(job_id,stage,call_key,state,
                reserved_micros,actual_micros,currency,pricing_version,created_ms,updated_ms)
                VALUES(?,'summary','preflight-calling','calling',100,NULL,'CNY',
                'cn-2026-12',?,?)""",
                (job_id, now2, now2),
            )
            c.execute(
                "UPDATE mobile_budget SET reserved_micros=100,updated_ms=? WHERE id=1",
                (now2,),
            )
        unsettled = authorization.preflight_issue(
            database,
            settings,
            scope=GrantScope(True, True, False),
            authorization_reference="CHANGE",
            max_budget_micros=5_000_000,
            created_by="owner",
            expires_ms=authorization.now_ms() + HOUR,
            issue_key="preflight-unsettled",
            restore_gate=False,
        )
        assert unsettled["ok"] is False
        assert "budget_calls_unsettled" in unsettled["blocking"]
        assert unsettled["checks"]["no_unsettled_calls_or_reservations"] is False
        with closing(database.connect()) as c, c:
            c.execute("BEGIN IMMEDIATE")
            budget.settle_key(c, "preflight-calling", 0, now2 + 1, settings)
            c.execute(
                """INSERT INTO mobile_budget_calls(job_id,stage,call_key,state,
                reserved_micros,actual_micros,currency,pricing_version,created_ms,updated_ms)
                VALUES(?,'summary','preflight-unknown','unknown',100,NULL,'CNY',
                'cn-2026-12',?,?)""",
                (job_id, now2, now2),
            )
            c.execute(
                "UPDATE mobile_budget SET unknown_micros=100,updated_ms=? WHERE id=1",
                (now2,),
            )
        unknown = authorization.preflight_issue(
            database,
            settings,
            scope=GrantScope(True, True, False),
            authorization_reference="CHANGE",
            max_budget_micros=5_000_000,
            created_by="owner",
            expires_ms=authorization.now_ms() + HOUR,
            issue_key="preflight-unknown",
            restore_gate=False,
        )
        assert unknown["ok"] is False
        assert "budget_unknown_present" in unknown["blocking"]
        assert unknown["checks"]["no_unknown_costs"] is False

        with sqlite3.connect(settings.database_path) as c:
            c.execute(
                "DELETE FROM schema_migrations WHERE version=?",
                (authorization.GRANT_MIGRATION,),
            )
            c.commit()
        migration = authorization.preflight_issue(
            database,
            settings,
            scope=GrantScope(True, True, False),
            authorization_reference="CHANGE",
            max_budget_micros=5_000_000,
            created_by="owner",
            expires_ms=authorization.now_ms() + HOUR,
            issue_key="preflight-migration",
            restore_gate=False,
        )
        assert migration["ok"] is False
        assert "migration_incomplete" in migration["blocking"]
        assert migration["checks"]["migration_applied"] is False


def test_cli_issue_confirm_rejects_v1_policy_without_side_effects(
    tmp_path, capsys, monkeypatch
):
    cli = _load_cli()
    env_file, _settings, database = _cli_env(
        tmp_path, monkeypatch, policy="g4b-one-job-v1"
    )
    before_grants = grant_status(database)
    before_budget = budget.snapshot(database)
    issue_args = [
        "--env-file",
        str(env_file),
        "issue",
        "--scope",
        "analysis,highlights",
        "--max-budget-cny",
        "5",
        "--authorization-reference",
        "CHANGE-V1-DENIED",
        "--operator",
        "owner",
        "--expires-in-hours",
        "24",
        "--idempotency-key",
        "cli-v1-denied",
    ]
    dry = cli.main(issue_args)
    dry_output = json.loads(capsys.readouterr().out)
    assert dry == 2
    assert dry_output["ok"] is False
    assert "policy_mismatch" in dry_output["blocking"]
    assert dry_output["would_create"] is True
    assert cli.main(issue_args + ["--confirm"]) == 2
    error = capsys.readouterr().err
    assert "policy_mismatch" in error
    assert grant_status(database) == before_grants
    assert budget.snapshot(database) == before_budget


async def test_issue_grant_enforces_policy_and_preserves_idempotent_replay(tmp_path):
    async with mobile_app(tmp_path / "v1", policy="g4b-one-job-v1") as (
        _,
        _service,
        settings,
        database,
        _,
        _,
    ):
        before_grants = grant_status(database)
        before_budget = budget.snapshot(database)
        now = authorization.now_ms()
        preflight = authorization.preflight_issue(
            database,
            settings,
            scope=GrantScope(True, True, False),
            authorization_reference="CHANGE-TEST-001",
            max_budget_micros=5_000_000,
            created_by="owner",
            expires_ms=now + HOUR,
            issue_key="v1-new",
            at_ms=now,
            restore_gate=False,
        )
        assert preflight["ok"] is False
        assert preflight["would_create"] is True
        assert preflight["blocking"] == ["policy_mismatch"]
        with pytest.raises(GrantRefused) as exc:
            issue(database, settings, key="v1-new", at_ms=now, expires_ms=now + HOUR)
        assert exc.value.code == "policy_mismatch"
        assert grant_status(database) == before_grants
        assert budget.snapshot(database) == before_budget

        gate = Path(settings.data_dir) / GATE_FILENAME
        gate.write_text('{"version":1}', encoding="utf-8")
        with pytest.raises(GrantRefused) as exc:
            issue(database, settings, key="v1-gated", at_ms=now, expires_ms=now + HOUR)
        assert exc.value.code == "restore_safety_gate"
        gate.unlink()
        assert grant_status(database) == before_grants
        assert budget.snapshot(database) == before_budget

    async with mobile_app(tmp_path / "v2", policy="g4b-multi-grant-v2") as (
        _,
        _service,
        settings,
        database,
        _,
        _,
    ):
        now = authorization.now_ms()
        preflight_new = authorization.preflight_issue(
            database,
            settings,
            scope=GrantScope(True, True, False),
            authorization_reference="CHANGE-TEST-001",
            max_budget_micros=5_000_000,
            created_by="owner",
            expires_ms=now + HOUR,
            issue_key="policy-replay",
            at_ms=now,
            restore_gate=False,
        )
        assert preflight_new["ok"] is True
        assert preflight_new["would_create"] is True
        created = issue(
            database, settings, key="policy-replay", at_ms=now, expires_ms=now + HOUR
        )
        assert created["created"] is True
        rows_before = rows(database, "SELECT * FROM mobile_authorization_grants")
        events_before = rows(database, "SELECT * FROM mobile_authorization_events")

        # Policy switch does not break read-only idempotent replay of an existing grant.
        settings.mobile_authorization_policy = "g4b-one-job-v1"
        replay = issue(
            database,
            settings,
            key="policy-replay",
            at_ms=now + 60_000,
            expires_ms=now + 60_000 + HOUR,
        )
        assert replay["created"] is False
        assert replay["grant_id"] == created["grant_id"]
        assert replay["expires_ms"] == created["expires_ms"]
        assert rows(database, "SELECT * FROM mobile_authorization_grants") == rows_before
        assert rows(database, "SELECT * FROM mobile_authorization_events") == events_before
        replay_preflight = authorization.preflight_issue(
            database,
            settings,
            scope=GrantScope(True, True, False),
            authorization_reference="CHANGE-TEST-001",
            max_budget_micros=5_000_000,
            created_by="owner",
            expires_ms=now + 60_000 + HOUR,
            issue_key="policy-replay",
            validity_ms=HOUR,
            at_ms=now + 60_000,
            restore_gate=False,
        )
        assert replay_preflight["ok"] is True
        assert replay_preflight["replay"] is True
        assert replay_preflight["would_create"] is False
        assert replay_preflight["blocking"] == []
        assert replay_preflight["existing_grant_id"] == created["grant_id"]

        with pytest.raises(GrantRefused) as exc:
            issue(
                database,
                settings,
                key="policy-replay",
                reference="CHANGE-DIFFERENT",
                at_ms=now + 60_000,
                expires_ms=now + 60_000 + HOUR,
            )
        assert exc.value.code == "issue_key_conflict"
        conflict_preflight = authorization.preflight_issue(
            database,
            settings,
            scope=GrantScope(True, True, False),
            authorization_reference="CHANGE-DIFFERENT",
            max_budget_micros=5_000_000,
            created_by="owner",
            expires_ms=now + 60_000 + HOUR,
            issue_key="policy-replay",
            validity_ms=HOUR,
            at_ms=now + 60_000,
            restore_gate=False,
        )
        assert conflict_preflight["ok"] is False
        assert conflict_preflight["blocking"] == ["issue_key_conflict"]

        # Restore safety gate keeps priority even for a valid idempotent replay.
        gate = Path(settings.data_dir) / GATE_FILENAME
        gate.write_text('{"version":1}', encoding="utf-8")
        with pytest.raises(GrantRefused) as exc:
            issue(
                database,
                settings,
                key="policy-replay",
                at_ms=now + 60_000,
                expires_ms=now + 60_000 + HOUR,
            )
        assert exc.value.code == "restore_safety_gate"
        gated_preflight = authorization.preflight_issue(
            database,
            settings,
            scope=GrantScope(True, True, False),
            authorization_reference="CHANGE-TEST-001",
            max_budget_micros=5_000_000,
            created_by="owner",
            expires_ms=now + 60_000 + HOUR,
            issue_key="policy-replay",
            validity_ms=HOUR,
            at_ms=now + 60_000,
        )
        assert gated_preflight["ok"] is False
        assert gated_preflight["replay"] is True
        assert "restore_safety_gate" in gated_preflight["blocking"]
        gate.unlink()


# --- FIX-06: migration compatibility --------------------------------------


def test_migration_046_is_idempotent_and_recovers_from_interrupted_attempt(tmp_path):
    path = tmp_path / "interrupted.sqlite3"
    apply_migrations_until_045(path)
    with sqlite3.connect(path) as c:
        c.execute(
            "UPDATE mobile_g4b_authorization SET state='consumed',job_id='job_old',"
            "owner_id='alice',claimed_ms=12345,updated_ms=12345 WHERE id=1"
        )
        c.commit()
    sql = (MIGRATIONS / "046_mobile_authorization_grants.sql").read_text(
        encoding="utf-8"
    )
    broken = sql.replace(
        "COMMIT;", "INSERT INTO definitely_missing_table VALUES(1);\nCOMMIT;"
    )
    connection = sqlite3.connect(path)
    try:
        with pytest.raises(sqlite3.Error):
            connection.executescript(broken)
        connection.rollback()
        assert connection.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='table' "
            "AND name='mobile_authorization_grants'"
        ).fetchone()[0] == 0
        connection.executescript(sql)
        connection.executescript(sql)
        connection.commit()
    finally:
        connection.close()
    database = Database(path)
    assert len(rows(database, "SELECT * FROM mobile_authorization_grants")) == 1
    assert len(rows(database, "SELECT * FROM mobile_authorization_events")) == 1
    assert grant_row(database, "legacy-g4b-one-job-v1-1")["state"] == "consumed"


def test_upgrade_from_045_preserves_legacy_ledger_and_applies_046(tmp_path):
    path = tmp_path / "upgrade.sqlite3"
    apply_migrations_until_045(path)
    with sqlite3.connect(path) as c:
        c.execute(
            "UPDATE mobile_g4b_authorization SET state='consumed',job_id='job_old',"
            "owner_id='alice',claimed_ms=12345,updated_ms=12345 WHERE id=1"
        )
        c.execute(
            """INSERT INTO mobile_budget(id,currency,limit_micros,spent_micros,
            reserved_micros,unknown_micros,guard_state,pricing_version,updated_ms)
            VALUES(1,'CNY',5000000,69455,0,0,'ok','cn-2026-12',100)"""
        )
        c.execute(
            """INSERT INTO mobile_budget_calls(job_id,stage,call_key,state,
            reserved_micros,actual_micros,currency,pricing_version,created_ms,updated_ms)
            VALUES('job_old','summary','settled-old','settled',70000,69455,'CNY',
            'cn-2026-12',100,100)"""
        )
        c.commit()
    Database(path).initialize()
    database = Database(path)
    versions = rows(database, "SELECT version FROM schema_migrations")
    assert any(
        row["version"] == "046_mobile_authorization_grants.sql" for row in versions
    )
    legacy = rows(database, "SELECT * FROM mobile_g4b_authorization WHERE id=1")[0]
    assert legacy["state"] == "consumed" and legacy["job_id"] == "job_old"
    ledger = rows(database, "SELECT * FROM mobile_budget WHERE id=1")[0]
    assert ledger["limit_micros"] == 5_000_000
    assert ledger["spent_micros"] == 69_455
    assert ledger["reserved_micros"] == 0 and ledger["unknown_micros"] == 0
    assert ledger["guard_state"] == "ok"
    backfilled = grant_row(database, "legacy-g4b-one-job-v1-1")
    assert backfilled["state"] == "consumed" and backfilled["job_id"] == "job_old"
    assert rows(database, "SELECT * FROM mobile_budget_calls")[0][
        "actual_micros"
    ] == 69_455


async def test_v1_available_migration_consumption_replay_and_v2_switch(tmp_path):
    settings = settings_for(tmp_path, policy="g4b-one-job-v1")
    settings.prepare_directories()
    path = settings.database_path
    apply_migrations_until_045(path)
    database = Database(path)
    database.initialize()
    status = grant_status(database)
    assert status["legacy_authorization"]["state"] == "available"
    assert status["grants"] == []
    repository = JobRepository(database)
    auth = AuthRepository(database)
    auth.create_user("alice", "alice", hash_password(PASSWORD), is_admin=False)
    auth.create_user("bob", "bob", hash_password(PASSWORD), is_admin=True)
    store = Store()
    adapter = Adapter()
    service = MobileService(settings, database, store, adapter)
    app = create_app(
        settings, ApplicationServices(repository=repository, mobile=service)
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=BASE
    ) as client:
        await _login(client)
        payload = await verified_payload(client, service, "g1")
        response = await client.post(
            "analysis-jobs", headers={"Idempotency-Key": "c1"}, json=payload
        )
        assert response.status_code == 202, response.text
        job_id = response.json()["job_id"]
        legacy = rows(database, "SELECT * FROM mobile_g4b_authorization WHERE id=1")[0]
        assert legacy["state"] == "consumed" and legacy["job_id"] == job_id
        legacy_grants = rows(
            database,
            "SELECT * FROM mobile_authorization_grants WHERE job_id=?", (job_id,)
        )
        assert len(legacy_grants) == 1
        legacy_grant = legacy_grants[0]
        assert legacy_grant["policy"] == "g4b-one-job-v1"
        assert legacy_grant["state"] == "consumed"
        with closing(database.connect()) as c:
            checked = authorization.verify_job_authorization(
                c, settings, job_id, stage="transcribing"
            )
        assert checked["mode"] == "grant" and checked["policy"] == "g4b-one-job-v1"

        replay = await client.post(
            "analysis-jobs", headers={"Idempotency-Key": "c1"}, json=payload
        )
        assert replay.status_code == 202, replay.text
        assert replay.json()["job_id"] == job_id

        cancelled = await client.post(
            "analysis-jobs/" + job_id + "/cancel",
            headers={"Idempotency-Key": "cancel-1"},
        )
        assert cancelled.status_code == 202, cancelled.text
        assert cancelled.json()["status"] == "cancelled"

        settings.mobile_authorization_policy = "g4b-multi-grant-v2"
        replay_after_switch = await client.post(
            "analysis-jobs", headers={"Idempotency-Key": "c1"}, json=payload
        )
        assert replay_after_switch.status_code == 202, replay_after_switch.text
        assert replay_after_switch.json()["job_id"] == job_id

        second = issue(database, settings, key="issue-v2")
        assert second["generation"] == 2 and second["state"] == "available"
        accepted, _ = await create_job(client, service, key="c2", grant_key="g2")
        assert accepted.status_code == 202, accepted.text
        assert grant_row(database, second["grant_id"])["job_id"] == accepted.json()[
            "job_id"
        ]


# --- FIX-02 budget fail-closed paths --------------------------------------


async def test_v2_budget_missing_or_tampered_grant_fails_closed(tmp_path):
    async with mobile_app(tmp_path / "missing-grant") as (
        client,
        service,
        settings,
        database,
        _,
        _,
    ):
        issue(database, settings, key="issue-1")
        response, _ = await create_job(client, service, key="c1", grant_key="g1")
        assert response.status_code == 202, response.text
        job_id = response.json()["job_id"]
        with sqlite3.connect(settings.database_path) as c:
            c.execute("DROP TRIGGER mobile_authorization_grants_no_delete")
            c.execute(
                "DELETE FROM mobile_authorization_grants WHERE job_id=?", (job_id,)
            )
            c.commit()
        with pytest.raises(StageFailure) as exc, closing(database.connect()) as c, c:
            c.execute("BEGIN IMMEDIATE")
            budget.reserve(
                c,
                settings,
                job_id=job_id,
                stage="summary",
                call_key="missing-grant-cost",
                cost_micros=100,
                now=service.repo.clock(),
            )
        assert exc.value.code == "authorization_gate_unavailable"


# --- FIX-03: restore audit completeness -----------------------------------


def _sqlite_backup(source: Path, destination: Path) -> None:
    with sqlite3.connect(source) as src, sqlite3.connect(destination) as dst:
        src.backup(dst)


async def test_restore_verify_detects_grant_tamper_missing_event_and_audit_diff(tmp_path):
    sys.path.insert(0, str(ROOT / "scripts"))
    try:
        import ops_restore
    finally:
        sys.path.pop(0)
    async with mobile_app(tmp_path) as (client, service, settings, database, _, _):
        issue(database, settings, key="issue-1")
        backup_available = tmp_path / "backup-available.sqlite3"
        _sqlite_backup(settings.database_path, backup_available)
        response, _ = await create_job(client, service)
        assert response.status_code == 202, response.text
        job_id = response.json()["job_id"]
        valid_backup = tmp_path / "valid-consumed.sqlite3"
        _sqlite_backup(settings.database_path, valid_backup)
        summary = ops_restore.verify_backup(valid_backup, MIGRATIONS)
        assert summary["integrity"] == "ok"

        audit = ops_restore.audit_restore_diff(
            settings.database_path, backup_available
        )
        assert audit["blocking"] is True
        auth = audit["categories"]["authorization"]
        assert auth["changed"] is True
        assert auth["grants"]["changed"] == 1
        assert auth["events"]["added_in_current"] >= 1
        assert auth["grant_restore_transitions"]

        # Tampered grant field fails backup verification.
        with sqlite3.connect(settings.database_path) as c:
            c.execute("DROP TRIGGER mobile_authorization_grants_terminal_immutable")
            c.execute(
                "UPDATE mobile_authorization_grants SET authorized_scope_json='{}' "
                "WHERE job_id=?",
                (job_id,),
            )
            c.commit()
        with pytest.raises(ops_restore.VerifyError):
            ops_restore.verify_backup(settings.database_path, MIGRATIONS)
        _sqlite_backup(valid_backup, settings.database_path)

        # Missing audit event fails backup verification.
        with sqlite3.connect(settings.database_path) as c:
            c.execute("DROP TRIGGER mobile_authorization_events_no_delete")
            c.execute(
                "DELETE FROM mobile_authorization_events WHERE event='consumed' "
                "AND grant_id IN (SELECT grant_id FROM mobile_authorization_grants "
                "WHERE job_id=?)",
                (job_id,),
            )
            c.commit()
        with pytest.raises(ops_restore.VerifyError):
            ops_restore.verify_backup(settings.database_path, MIGRATIONS)
        _sqlite_backup(valid_backup, settings.database_path)

        # Grant owner mismatch with its consumed job fails verification.
        with sqlite3.connect(settings.database_path) as c:
            c.execute("DROP TRIGGER mobile_authorization_grants_terminal_immutable")
            c.execute(
                "UPDATE mobile_authorization_grants SET owner_id='wrong-owner' "
                "WHERE job_id=?",
                (job_id,),
            )
            c.commit()
        with pytest.raises(ops_restore.VerifyError):
            ops_restore.verify_backup(settings.database_path, MIGRATIONS)
        _sqlite_backup(valid_backup, settings.database_path)

        # Audit event mutation is detected by the restore diff audit.
        with sqlite3.connect(settings.database_path) as c:
            c.execute("DROP TRIGGER mobile_authorization_events_no_update")
            c.execute(
                "UPDATE mobile_authorization_events SET detail=detail || ' tampered' "
                "WHERE event='issued'"
            )
            c.commit()
        event_audit = ops_restore.audit_restore_diff(
            settings.database_path, valid_backup
        )
        assert event_audit["blocking"] is True
        assert event_audit["categories"]["authorization"]["events"]["changed"] == 1
        _sqlite_backup(valid_backup, settings.database_path)

        # Budget ledger/call differences are also blocking in restore audit.
        with closing(database.connect()) as c, c:
            c.execute("BEGIN IMMEDIATE")
            budget.reserve(
                c,
                settings,
                job_id=job_id,
                stage="summary",
                call_key="audit-fee-call",
                cost_micros=1000,
                now=service.repo.clock(),
            )
            budget.settle_key(
                c, "audit-fee-call", 700, service.repo.clock() + 1, settings
            )
        fee_audit = ops_restore.audit_restore_diff(
            settings.database_path, valid_backup
        )
        assert fee_audit["blocking"] is True
        assert fee_audit["categories"]["budget_ledger_changed"] is True
        assert fee_audit["categories"]["budget_calls"]["added"] == 1
