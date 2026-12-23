"""G4-B audited multi-batch authorization grants (zero real provider calls)."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sqlite3
import sys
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


async def test_grant_consumption_rolls_back_when_job_creation_fails(tmp_path):
    async with mobile_app(tmp_path) as (client, service, settings, database, _, _):
        first = issue(database, settings, key="issue-1")
        one, _ = await create_job(client, service, key="c1", grant_key="g1")
        assert one.status_code == 202, one.text
        second = issue(database, settings, key="issue-2")
        two, _ = await create_job(client, service, key="c2", grant_key="g2")
        assert two.status_code == 202, two.text
        third = issue(database, settings, key="issue-3")
        payload = await verified_payload(client, service, "g3")
        rejected = await client.post(
            "analysis-jobs", headers={"Idempotency-Key": "c3"}, json=payload
        )
        assert rejected.status_code == 429, rejected.text
        assert rejected.json()["error"]["code"] == "queue_full"
        # The grant was consumed inside the transaction before check_queue and
        # must be restored to available by the rollback.
        row = grant_row(database, third["grant_id"])
        assert row["state"] == "available"
        assert row["job_id"] is None
        assert [e["event"] for e in events(database, third["grant_id"])] == ["issued"]
        assert grant_row(database, first["grant_id"])["state"] == "consumed"
        assert grant_row(database, second["grant_id"])["state"] == "consumed"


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


def test_admin_cli_dry_run_issue_idempotency_revoke_and_status(tmp_path, capsys):
    cli = _load_cli()
    env_file = tmp_path / "app.env"
    env_file.write_text(
        "\n".join(
            [
                f"DATA_DIR={tmp_path / 'data'}",
                "DATABASE_NAME=cli.sqlite3",
                "MOBILE_SINGLE_JOB_GATE_ENABLED=true",
                "MOBILE_AUTHORIZATION_POLICY=g4b-multi-grant-v2",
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
