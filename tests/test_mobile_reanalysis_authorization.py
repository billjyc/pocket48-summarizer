"""AI-04 Review Fix 01 (D2): reanalysis authorization pre-checks and worker refusal.

Every provider is a local fake adapter. No real paid ASR/LLM calls occur.
"""

from __future__ import annotations

import json
import secrets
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
from pocket48_summarizer.mobile.authorization import GrantScope, issue_grant
from pocket48_summarizer.mobile.schemas import Provenance
from pocket48_summarizer.mobile.worker import AuthorizationHold, MobileWorker
from pocket48_summarizer.mobile.safety_gate import gate_path_for_data_dir
from pocket48_summarizer.repository import JobRepository
from pocket48_summarizer.services import ApplicationServices

ROOT = Path(__file__).parents[1]
DOCS = ROOT / "docs/phase-11.1"
SAMPLE = json.loads((DOCS / "examples.json").read_text())
BASE = "https://testserver/api/mobile/v1/"
PASSWORD = "test-password-only"
HOUR = 3_600_000
LIVE = "1297967327104274432"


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

    def __init__(self):
        self.calls = []

    async def execute(self, stage, operation_id, inputs):
        self.calls.append(stage)
        if stage == "transcribing":
            return {"private": "raw transcript"}
        if stage == "normalizing":
            return {"segment_ids": ["s1"]}
        if stage == "summarizing":
            return SAMPLE["Result"]["summary"]
        return {
            "highlights": [
                {
                    "id": "h1",
                    "start_ms": 11000,
                    "end_ms": 15000,
                    "title": "开场",
                    "category": "interaction",
                    "score": 80,
                    "reason": "回应留言",
                    "evidence_segment_ids": ["s1"],
                    "evidence_danmaku_ids": [],
                    "needs_review": True,
                }
            ]
        }


def settings_for(tmp_path, *, policy):
    return Settings(
        _env_file=None,
        data_dir=tmp_path,
        ffmpeg_path=sys.executable,
        enable_worker=False,
        auth_required=True,
        session_cookie_secure=False,
        mobile_api_enabled=True,
        mobile_highlights_enabled=True,
        mobile_highlight_reanalysis_enabled=True,
        mobile_single_job_gate_enabled=True,
        mobile_authorization_policy=policy,
        mobile_budget_cny=5.0,
        dashscope_api_key="test-dashscope",
        llm_base_url="https://llm.example/v1",
        llm_api_key="test-llm",
        llm_model="test-model",
        external_retry_attempts=1,
    )


async def _login(client, name="alice"):
    response = await client.post(
        "auth/login", json={"username": name, "password": PASSWORD}
    )
    assert response.status_code == 200, response.text
    client.headers["Authorization"] = "Bearer " + response.json()["access_token"]


@asynccontextmanager
async def mobile_app(tmp_path, *, policy):
    settings = settings_for(tmp_path, policy=policy)
    settings.prepare_directories()
    database = Database(settings.database_path)
    database.initialize()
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


async def verified_payload(client, service, grant_key="grant-1", *, live_id=LIVE):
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
    source = {
        **SAMPLE["Create"]["source"],
        "source_id": "local-asset",
        "source_fingerprint": "local-fp",
    }
    if live_id is not None:
        source["live_id"] = live_id
    return {
        **SAMPLE["Create"],
        "upload_id": grant["upload_id"],
        "source": source,
        "danmaku": {"mode": "none"},
        "options": {"language": "zh", "highlights": True},
    }


async def create_job(client, service, *, key="create-1", grant_key="grant-1"):
    payload = await verified_payload(client, service, grant_key)
    response = await client.post(
        "analysis-jobs", headers={"Idempotency-Key": key}, json=payload
    )
    return response, payload


async def drain(service):
    while await service.worker.run_one():
        pass


def reanalysis_body(base_version, *, prefer=None):
    return {
        "base_result_version": base_version,
        "preferences": {"prefer": prefer or [], "avoid": []},
        "danmaku": {"mode": "reuse"},
        "allow_paid_scan": True,
    }


def rows(database, sql, params=()):
    with closing(database.connect()) as c:
        return [dict(row) for row in c.execute(sql, params).fetchall()]


def count(database, table, where="", params=()):
    sql = f"SELECT COUNT(*) FROM {table}"
    if where:
        sql += " WHERE " + where
    with closing(database.connect()) as c:
        return c.execute(sql, params).fetchone()[0]


def seed_plan_and_segment(database, job_id):
    now = authorization.now_ms()
    with closing(database.connect()) as c, c:
        c.execute("BEGIN IMMEDIATE")
        c.execute(
            """INSERT INTO mobile_analysis_plans(job_id,config_json,asr_digest,
            mapping_digest,summary_digest,deadline_ms,raw_version,
            transcript_version,segment_count)
            VALUES(?,?,?,?,?,?,1,1,1)""",
            (job_id, "{}", "asr", "mapping", "summary", now + HOUR),
        )
        c.execute(
            """INSERT INTO mobile_segments(job_id,version,segment_id,channel_id,
            ordinal,audio_start_ms,audio_end_ms,start_ms,end_ms,text)
            VALUES(?,1,'s1',0,0,0,15000,0,15000,'回放')""",
            (job_id,),
        )
        # Initial published highlight run (run_no=1) so reanalysis allocates run_no=2.
        c.execute(
            """INSERT INTO mobile_highlight_runs(job_id,run_no,base_version,
            published_version,scan_digest,rank_digest,config_json,
            preferences_json,comments_json,paid,created_ms)
            VALUES(?,1,0,2,'initial-scan','initial-rank',?,?,?,1,?)""",
            (
                job_id,
                json.dumps({"scan": {}}),
                json.dumps({"prefer": [], "avoid": [], "review_budget": "standard"}),
                json.dumps({"mode": "original"}),
                now,
            ),
        )


def snapshot_job_state(database, job_id):
    with closing(database.connect()) as c:
        row = c.execute(
            """SELECT state,result_version,modules_json,warnings_json
            FROM mobile_jobs WHERE id=?""",
            (job_id,),
        ).fetchone()
        results = [
            (item["result_version"], item["payload_json"])
            for item in c.execute(
                """SELECT result_version,payload_json FROM mobile_results
                WHERE job_id=? ORDER BY result_version""",
                (job_id,),
            ).fetchall()
        ]
        return dict(row), results


async def test_legacy_v1_normal_analysis_allowed_but_reanalysis_rejected(tmp_path):
    async with mobile_app(tmp_path, policy="g4b-one-job-v1") as (
        client,
        service,
        settings,
        database,
        _,
        adapter,
    ):
        created, _ = await create_job(client, service)
        assert created.status_code == 202, created.text
        job_id = created.json()["job_id"]
        await drain(service)
        status = (await client.get("analysis-jobs/" + job_id)).json()
        assert status["status"] == "completed", status
        assert status["result_version"] == 2
        legacy_features = (await client.get("capabilities")).json()["features"]
        assert "highlights" in legacy_features
        assert "highlight_reanalysis" not in legacy_features
        assert "highlight_review_budget" not in legacy_features

        owner = rows(
            database, "SELECT owner_id FROM mobile_jobs WHERE id=?", (job_id,)
        )[0]["owner_id"]
        # Legacy v1 normal analysis and highlights stay authorized.
        service.repo.require_grant_feature(owner, job_id, "analysis")
        service.repo.require_grant_feature(owner, job_id, "highlights")

        state_before, results_before = snapshot_job_state(database, job_id)
        runs_before = count(database, "mobile_highlight_runs", "job_id=?", (job_id,))
        calls_before = list(adapter.calls)
        response = await client.post(
            f"analysis-jobs/{job_id}/highlight-runs",
            headers={"Idempotency-Key": "legacy-reanalysis"},
            json=reanalysis_body(2),
        )
        assert response.status_code == 403, response.text
        assert response.json()["error"]["code"] == "authorization_scope_mismatch"
        # Rejected synchronously: no queued task, action, run or result mutation.
        assert snapshot_job_state(database, job_id) == (state_before, results_before)
        assert snapshot_job_state(database, job_id)[0]["state"] == "completed"
        assert count(database, "mobile_highlight_actions") == 0
        assert count(database, "mobile_highlight_runs", "job_id=?", (job_id,)) == runs_before
        assert adapter.calls == calls_before
        assert (
            await client.get(f"analysis-jobs/by-live/{LIVE}")
        ).json()["status"] == "completed"

        # Even if a residual grant row is mutated to widen scope, legacy policy
        # still refuses reanalysis and never queues it.
        with closing(database.connect()) as c, c:
            c.execute("DROP TRIGGER mobile_authorization_grants_terminal_immutable")
            c.execute(
                "UPDATE mobile_authorization_grants SET authorized_scope_json=? "
                "WHERE job_id=?",
                ('{"analysis":true,"highlight_reanalysis":true,"highlights":true}', job_id),
            )
        widened = await client.post(
            f"analysis-jobs/{job_id}/highlight-runs",
            headers={"Idempotency-Key": "legacy-widened"},
            json=reanalysis_body(2),
        )
        assert widened.status_code == 403, widened.text
        assert widened.json()["error"]["code"] == "authorization_scope_mismatch"
        assert snapshot_job_state(database, job_id) == (state_before, results_before)
        assert count(database, "mobile_highlight_actions") == 0
        assert count(database, "mobile_highlight_runs", "job_id=?", (job_id,)) == runs_before
        assert adapter.calls == calls_before

        # API/Worker restart keeps the completed result intact.
        new_service = MobileService(settings, database, service.store, service.adapter)
        new_app = create_app(
            settings, ApplicationServices(repository=JobRepository(database), mobile=new_service)
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=new_app), base_url=BASE
        ) as fresh:
            await _login(fresh)
            lookup = (await fresh.get(f"analysis-jobs/by-live/{LIVE}")).json()
        assert lookup["status"] == "completed"
        assert lookup["job_id"] == job_id
        assert lookup["result_version"] == 2
        assert lookup["result"]["highlights"][0]["id"] == "h1"


async def test_legacy_v1_stuck_reanalysis_is_finalized_by_worker(tmp_path):
    async with mobile_app(tmp_path, policy="g4b-one-job-v1") as (
        client,
        service,
        settings,
        database,
        _,
        adapter,
    ):
        created, _ = await create_job(client, service)
        assert created.status_code == 202, created.text
        job_id = created.json()["job_id"]
        await drain(service)
        assert (await client.get("analysis-jobs/" + job_id)).json()["status"] == "completed"
        _, results_before = snapshot_job_state(database, job_id)
        now = service.repo.clock()
        # Simulate a historical bug: legacy job queued for reanalysis despite scope.
        with closing(database.connect()) as c, c:
            c.execute("BEGIN IMMEDIATE")
            c.execute(
                """INSERT INTO mobile_highlight_runs(job_id,run_no,base_version,
                published_version,scan_digest,rank_digest,config_json,
                preferences_json,comments_json,paid,created_ms)
                VALUES(?,?,?,?,?,?,?,?,?,1,?)""",
                (
                    job_id,
                    1,
                    2,
                    2,
                    "scan",
                    "rank",
                    json.dumps({"scan": {}}),
                    json.dumps({"prefer": [], "avoid": []}),
                    json.dumps({"mode": "original"}),
                    now,
                ),
            )
            c.execute(
                """UPDATE mobile_jobs SET state='queued',modules_json=?,
                result_version=2,updated_ms=?,next_run_ms=? WHERE id=?""",
                (
                    json.dumps(
                        {
                            "transcript": "completed",
                            "summary": "completed",
                            "highlights": "pending",
                        }
                    ),
                    now,
                    now,
                    job_id,
                ),
            )
        calls_before = list(adapter.calls)
        assert await service.worker.run_one() is False
        assert adapter.calls == calls_before
        status = (await client.get("analysis-jobs/" + job_id)).json()
        assert status["status"] == "partial_failed"
        assert status["error"]["code"] == "authorization_scope_mismatch"
        assert status["error"]["retryable"] is False
        assert status["result_version"] == 2
        assert status["modules"]["highlights"] == "failed"
        # Original published result versions remain intact.
        _, results_after = snapshot_job_state(database, job_id)
        assert results_after == results_before
        # by-live returns a terminal state with the original result, never stuck pending.
        lookup = (await client.get(f"analysis-jobs/by-live/{LIVE}")).json()
        assert lookup["status"] == "partial_failed"
        assert lookup["job_status"] == "partial_failed"
        assert lookup["result_version"] == 2
        assert lookup["result"]["highlights"][0]["id"] == "h1"
        # Lease/slot is released and the refused job is terminal: a restarted
        # worker does not pick it up again or call any provider.
        with closing(database.connect()) as c:
            slot = c.execute(
                "SELECT job_id,lease_until_ms FROM mobile_slots WHERE id=1"
            ).fetchone()
            lease = c.execute(
                "SELECT lease_owner,lease_until_ms FROM mobile_jobs WHERE id=?",
                (job_id,),
            ).fetchone()
        assert slot["job_id"] is None and slot["lease_until_ms"] is None
        assert lease["lease_owner"] is None and lease["lease_until_ms"] is None
        assert not await MobileWorker(
            settings, service.repo, service.store, service.adapter
        ).run_one()


async def test_multi_grant_v2_valid_reanalysis_idempotent_and_restart_safe(tmp_path):
    async with mobile_app(tmp_path / "v2ok", policy="g4b-multi-grant-v2") as (
        client,
        service,
        settings,
        database,
        _,
        adapter,
    ):
        issued = issue(
            database,
            settings,
            key="issue-1",
            scope=GrantScope(True, True, True),
        )
        created, _ = await create_job(client, service)
        assert created.status_code == 202, created.text
        job_id = created.json()["job_id"]
        await drain(service)
        status = (await client.get("analysis-jobs/" + job_id)).json()
        assert status["status"] == "completed"
        assert status["result_version"] == 2
        grant_features = (await client.get("capabilities")).json()["features"]
        assert "highlight_reanalysis" in grant_features
        assert "highlight_review_budget" in grant_features
        seed_plan_and_segment(database, job_id)
        _, results_before = snapshot_job_state(database, job_id)
        runs_before = count(database, "mobile_highlight_runs", "job_id=?", (job_id,))
        budget_before = budget.snapshot(database)
        events_before = rows(
            database,
            "SELECT event,actor FROM mobile_authorization_events ORDER BY id",
        )
        reanalysis = reanalysis_body(2, prefer=["humor"])
        accepted = await client.post(
            f"analysis-jobs/{job_id}/highlight-runs",
            headers={"Idempotency-Key": "re-1"},
            json=reanalysis,
        )
        assert accepted.status_code == 202, accepted.text
        assert accepted.json()["status"] == "queued"
        assert count(database, "mobile_highlight_actions") == 1
        assert (
            count(database, "mobile_highlight_runs", "job_id=?", (job_id,))
            == runs_before + 1
        )

        # Duplicate request with same key/payload is idempotent.
        duplicate = await client.post(
            f"analysis-jobs/{job_id}/highlight-runs",
            headers={"Idempotency-Key": "re-1"},
            json=reanalysis,
        )
        assert duplicate.status_code == 200, duplicate.text
        assert count(database, "mobile_highlight_actions") == 1
        assert (
            count(database, "mobile_highlight_runs", "job_id=?", (job_id,))
            == runs_before + 1
        )
        changed = await client.post(
            f"analysis-jobs/{job_id}/highlight-runs",
            headers={"Idempotency-Key": "re-1"},
            json=reanalysis_body(2, prefer=["singing"]),
        )
        assert changed.status_code == 409
        assert changed.json()["error"]["code"] == "idempotency_conflict"

        # Worker restart processes the same queued reanalysis to a new result version.
        restarted = MobileWorker(settings, service.repo, service.store, service.adapter)
        while await restarted.run_one():
            pass
        completed = (await client.get("analysis-jobs/" + job_id)).json()
        assert completed["status"] == "completed", completed
        assert completed["result_version"] == 3
        assert completed["error"] is None

        # API restart still returns the newest result and preserves all old versions.
        new_service = MobileService(settings, database, service.store, service.adapter)
        new_app = create_app(
            settings, ApplicationServices(repository=JobRepository(database), mobile=new_service)
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=new_app), base_url=BASE
        ) as fresh:
            await _login(fresh)
            lookup = (await fresh.get(f"analysis-jobs/by-live/{LIVE}")).json()
        assert lookup["status"] == "completed"
        assert lookup["job_id"] == job_id
        assert lookup["result_version"] == 3
        _, results_after = snapshot_job_state(database, job_id)
        assert [version for version, _ in results_after] == [1, 2, 3]
        assert results_after[:2] == results_before
        # Grant scope/audit and budget ledger semantics are unchanged.
        assert budget.snapshot(database) == budget_before
        assert rows(
            database,
            "SELECT event,actor FROM mobile_authorization_events ORDER BY id",
        ) == events_before
        grant = rows(
            database,
            "SELECT state,policy FROM mobile_authorization_grants WHERE grant_id=?",
            (issued["grant_id"],),
        )[0]
        assert grant == {"state": "consumed", "policy": "g4b-multi-grant-v2"}
        assert adapter.calls.count("highlighting") == 2


async def test_multi_grant_v2_without_reanalysis_scope_or_grant_is_rejected(tmp_path):
    async with mobile_app(tmp_path / "noscope", policy="g4b-multi-grant-v2") as (
        client,
        service,
        settings,
        database,
        _,
        adapter,
    ):
        issue(database, settings, key="issue-1")
        created, _ = await create_job(client, service)
        assert created.status_code == 202, created.text
        job_id = created.json()["job_id"]
        await drain(service)
        state_before, results_before = snapshot_job_state(database, job_id)
        calls_before = list(adapter.calls)
        response = await client.post(
            f"analysis-jobs/{job_id}/highlight-runs",
            headers={"Idempotency-Key": "no-scope"},
            json=reanalysis_body(2),
        )
        assert response.status_code == 403, response.text
        assert response.json()["error"]["code"] == "authorization_scope_mismatch"
        assert snapshot_job_state(database, job_id) == (state_before, results_before)
        assert count(database, "mobile_highlight_actions") == 0
        assert count(database, "mobile_highlight_runs", "job_id=?", (job_id,)) == 0
        assert adapter.calls == calls_before

    async with mobile_app(tmp_path / "nogrant", policy="g4b-multi-grant-v2") as (
        client,
        service,
        settings,
        database,
        _,
        adapter,
    ):
        issue(database, settings, key="issue-1", scope=GrantScope(True, True, True))
        created, _ = await create_job(client, service)
        assert created.status_code == 202, created.text
        job_id = created.json()["job_id"]
        await drain(service)
        seed_plan_and_segment(database, job_id)
        runs_before = count(database, "mobile_highlight_runs", "job_id=?", (job_id,))
        with sqlite3.connect(settings.database_path) as c:
            c.execute("DROP TRIGGER mobile_authorization_grants_no_delete")
            c.execute(
                "DELETE FROM mobile_authorization_grants WHERE job_id=?", (job_id,)
            )
            c.commit()
        state_before, results_before = snapshot_job_state(database, job_id)
        response = await client.post(
            f"analysis-jobs/{job_id}/highlight-runs",
            headers={"Idempotency-Key": "no-grant"},
            json=reanalysis_body(2),
        )
        assert response.status_code == 503, response.text
        assert response.json()["error"]["code"] == "authorization_gate_unavailable"
        assert snapshot_job_state(database, job_id) == (state_before, results_before)
        assert count(database, "mobile_highlight_actions") == 0
        assert (
            count(database, "mobile_highlight_runs", "job_id=?", (job_id,))
            == runs_before
        )


async def test_expired_grant_is_rejected_without_creating_queued_job(tmp_path):
    async with mobile_app(tmp_path / "expired", policy="g4b-multi-grant-v2") as (
        client,
        service,
        settings,
        database,
        _,
        adapter,
    ):
        now = service.repo.clock() - 10_000
        stale = issue(
            database,
            settings,
            key="issue-expired",
            scope=GrantScope(True, True, True),
            at_ms=now,
            expires_ms=now + 1000,
        )
        payload = await verified_payload(client, service, "g1")
        response = await client.post(
            "analysis-jobs", headers={"Idempotency-Key": "c1"}, json=payload
        )
        assert response.status_code == 409, response.text
        assert response.json()["error"]["code"] == "authorization_expired"
        assert count(database, "mobile_jobs") == 0
        assert count(database, "mobile_highlight_actions") == 0
        with closing(database.connect()) as c:
            row = c.execute(
                "SELECT state FROM mobile_authorization_grants WHERE grant_id=?",
                (stale["grant_id"],),
            ).fetchone()
        assert row["state"] == "available"
        assert adapter.calls == []


async def test_worker_transient_safety_gate_defers_without_terminal_failure(tmp_path):
    async with mobile_app(tmp_path / "hold", policy="g4b-multi-grant-v2") as (
        client,
        service,
        settings,
        database,
        _,
        adapter,
    ):
        issue(database, settings, key="issue-1", scope=GrantScope(True, True, True))
        created, _ = await create_job(client, service)
        assert created.status_code == 202, created.text
        job_id = created.json()["job_id"]
        claim = service.worker.claim()
        assert claim is not None
        jid, stage, _, _, _ = claim
        assert jid == job_id and stage == "transcribing"
        gate = gate_path_for_data_dir(settings.data_dir)
        gate.write_text("{}", encoding="utf-8")
        with pytest.raises(AuthorizationHold) as exc:
            service.worker.verify_paid_execution(job_id, stage)
        assert exc.value.code == "restore_safety_gate"
        assert service.worker.safety_gate is True
        service.worker.defer(claim, exc.value)
        with closing(database.connect()) as c:
            row = c.execute(
                "SELECT state,modules_json,lease_owner,lease_until_ms FROM mobile_jobs WHERE id=?",
                (job_id,),
            ).fetchone()
            slot = c.execute(
                "SELECT job_id,lease_until_ms FROM mobile_slots WHERE id=1"
            ).fetchone()
        assert row["state"] == "queued"
        assert json.loads(row["modules_json"])["transcript"] == "pending"
        assert row["lease_owner"] is None and row["lease_until_ms"] is None
        assert slot["job_id"] is None and slot["lease_until_ms"] is None
        assert adapter.calls == []
        gate.unlink()
        restarted = MobileWorker(settings, service.repo, service.store, service.adapter)
        while await restarted.run_one():
            pass
        completed = (await client.get("analysis-jobs/" + job_id)).json()
        assert completed["status"] == "completed", completed
        assert completed["result_version"] == 2
        assert adapter.calls.count("transcribing") == 1
        assert adapter.calls.count("highlighting") == 1


async def test_worker_transient_gate_unavailable_keeps_job_queued_for_retry(tmp_path):
    async with mobile_app(tmp_path / "transient", policy="g4b-multi-grant-v2") as (
        client,
        service,
        settings,
        database,
        _,
        adapter,
    ):
        issue(database, settings, key="issue-1", scope=GrantScope(True, True, True))
        created, _ = await create_job(client, service)
        assert created.status_code == 202, created.text
        job_id = created.json()["job_id"]
        with sqlite3.connect(settings.database_path) as c:
            c.execute("DROP TRIGGER mobile_authorization_grants_terminal_immutable")
            c.execute(
                "UPDATE mobile_authorization_grants SET authorized_scope_json=? WHERE job_id=?",
                ('{"analysis":true}', job_id),
            )
            c.commit()
        assert await service.worker.run_one() is False
        with closing(database.connect()) as c:
            row = c.execute(
                "SELECT state,error_json,lease_owner,lease_until_ms FROM mobile_jobs WHERE id=?",
                (job_id,),
            ).fetchone()
            slot = c.execute(
                "SELECT job_id,lease_until_ms FROM mobile_slots WHERE id=1"
            ).fetchone()
        assert row["state"] == "queued"
        assert row["error_json"] is None
        assert row["lease_owner"] is None and row["lease_until_ms"] is None
        assert slot["job_id"] is None and slot["lease_until_ms"] is None
        assert adapter.calls == []
        with sqlite3.connect(settings.database_path) as c:
            c.execute(
                "UPDATE mobile_authorization_grants SET authorized_scope_json=? WHERE job_id=?",
                ('{"analysis":true,"highlight_reanalysis":true,"highlights":true}', job_id),
            )
            c.commit()
        while await service.worker.run_one():
            pass
        completed = (await client.get("analysis-jobs/" + job_id)).json()
        assert completed["status"] == "completed", completed
        assert completed["result_version"] == 2
        assert adapter.calls.count("transcribing") == 1


async def test_grant_v2_stuck_scope_mismatch_is_finalized_without_retry(tmp_path):
    async with mobile_app(tmp_path / "grant-stuck", policy="g4b-multi-grant-v2") as (
        client,
        service,
        settings,
        database,
        _,
        adapter,
    ):
        issue(database, settings, key="issue-1", scope=GrantScope(True, True, True))
        created, _ = await create_job(client, service)
        assert created.status_code == 202, created.text
        job_id = created.json()["job_id"]
        await drain(service)
        assert (await client.get("analysis-jobs/" + job_id)).json()["status"] == "completed"
        seed_plan_and_segment(database, job_id)
        _, results_before = snapshot_job_state(database, job_id)
        now = service.repo.clock()
        with sqlite3.connect(settings.database_path) as c:
            c.execute("DROP TRIGGER mobile_authorization_grants_terminal_immutable")
            c.execute(
                "UPDATE mobile_authorization_grants SET authorized_scope_json=? WHERE job_id=?",
                ('{"analysis":true,"highlight_reanalysis":false,"highlights":true}', job_id),
            )
            # Simulate a historical reanalysis run (base_version > 0) that was
            # somehow queued despite the consumed grant lacking reanalysis scope.
            c.execute(
                "UPDATE mobile_highlight_runs SET base_version=2,published_version=2 WHERE job_id=?",
                (job_id,),
            )
            c.execute(
                """UPDATE mobile_jobs SET state='queued',modules_json=?,
                result_version=2,updated_ms=?,next_run_ms=? WHERE id=?""",
                (
                    json.dumps(
                        {
                            "transcript": "completed",
                            "summary": "completed",
                            "highlights": "pending",
                        }
                    ),
                    now,
                    now,
                    job_id,
                ),
            )
            c.commit()
        calls_before = list(adapter.calls)
        assert await service.worker.run_one() is False
        assert adapter.calls == calls_before
        status = (await client.get("analysis-jobs/" + job_id)).json()
        assert status["status"] == "partial_failed"
        assert status["error"]["code"] == "authorization_scope_mismatch"
        assert status["error"]["retryable"] is False
        assert status["result_version"] == 2
        _, results_after = snapshot_job_state(database, job_id)
        assert results_after == results_before
        lookup = (await client.get(f"analysis-jobs/by-live/{LIVE}")).json()
        assert lookup["status"] == "partial_failed"
        assert lookup["result_version"] == 2
        assert lookup["result"]["highlights"][0]["id"] == "h1"
        assert not await MobileWorker(
            settings, service.repo, service.store, service.adapter
        ).run_one()
