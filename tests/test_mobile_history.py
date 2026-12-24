"""AI-04: cloud analysis history lookup by owner and live ID.

All provider calls use a local fake adapter. No paid ASR/LLM calls occur.
"""

from __future__ import annotations

import asyncio
import json
import secrets
import sqlite3
from contextlib import closing
from pathlib import Path

import httpx
import pytest

from pocket48_summarizer.app import create_app
from pocket48_summarizer.auth import AuthRepository, hash_password
from pocket48_summarizer.db import Database
from pocket48_summarizer.mobile.api import MobileService
from pocket48_summarizer.mobile.schemas import Provenance
from pocket48_summarizer.mobile.worker import MobileWorker
from pocket48_summarizer.repository import JobRepository
from pocket48_summarizer.services import ApplicationServices

DOCS = Path(__file__).parents[1] / "docs/phase-11.1"
MIGRATIONS = Path(__file__).parents[1] / "src/pocket48_summarizer/migrations"
SAMPLE = json.loads((DOCS / "examples.json").read_text())
BASE = "https://testserver/api/mobile/v1/"
KEY = {"Idempotency-Key": "same"}
PASSWORD = "test-password-only"
LIVE = "1297967327104274432"


class Store:
    def __init__(self):
        self.headers = {}
        self.objects = {}
        self.heads = 0

    def sign(self, key, headers, seconds):
        assert 0 < seconds <= 900
        self.headers[key] = {k.lower(): v for k, v in headers.items()}
        return "https://example.invalid/" + key + "?signature=sensitive"

    def put(self, key, size=12000000):
        self.objects[key] = {**self.headers[key], "content-length": str(size)}

    async def head(self, key):
        self.heads += 1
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


async def login(client, name="alice"):
    response = await client.post(
        "auth/login", json={"username": name, "password": PASSWORD}
    )
    assert response.status_code == 200, response.text
    client.headers["Authorization"] = "Bearer " + response.json()["access_token"]


@pytest.fixture
async def mobile(settings, repository):
    settings.mobile_api_enabled = True
    settings.auth_required = True
    settings.mobile_oss_verified = False
    auth = AuthRepository(repository.database)
    for name in ("alice", "bob"):
        auth.create_user(name, name, hash_password(PASSWORD), is_admin=name == "bob")
    service = MobileService(settings, repository.database, Store(), Adapter())
    app = create_app(
        settings, ApplicationServices(repository=repository, mobile=service)
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=BASE
    ) as client:
        await login(client)
        yield client, service


async def verified(client, service, *, live_id=LIVE, source_id="local_demo"):
    upload_key = {"Idempotency-Key": "upload-" + secrets.token_hex(8)}
    grant = await client.post("uploads/audio", headers=upload_key, json=SAMPLE["Declare"])
    assert grant.status_code == 200, grant.text
    grant = grant.json()
    service.store.put(grant["object_key"])
    complete = await client.post(f"uploads/audio/{grant['upload_id']}/complete")
    assert complete.status_code == 200, complete.text
    payload = {**SAMPLE["Create"], "upload_id": grant["upload_id"]}
    payload["source"] = {
        **SAMPLE["Create"]["source"],
        "source_id": source_id,
        "source_fingerprint": f"fp-{source_id}",
    }
    if live_id is not None:
        payload["source"]["live_id"] = live_id
    return payload


async def drain(service):
    while await service.worker.run_one():
        pass


async def create_completed(client, service, *, live_id=LIVE, source_id="local_demo"):
    payload = await verified(
        client, service, live_id=live_id, source_id=source_id
    )
    response = await client.post("analysis-jobs", headers=KEY, json=payload)
    assert response.status_code == 202, response.text
    job_id = response.json()["job_id"]
    await drain(service)
    status = (await client.get("analysis-jobs/" + job_id)).json()
    assert status["status"] == "completed", status
    return job_id


def job_rows(service):
    with closing(service.repo.db.connect()) as c:
        return [
            dict(row)
            for row in c.execute(
                "SELECT id,owner_id,live_id,state,result_version,source_json "
                "FROM mobile_jobs ORDER BY created_ms,id"
            )
        ]


async def test_completed_lookup_restores_result_without_side_effects(mobile):
    client, service = mobile
    job_id = await create_completed(client, service)
    calls = list(service.adapter.calls)
    jobs = job_rows(service)
    with closing(service.repo.db.connect()) as c:
        budget_calls = c.execute("SELECT COUNT(*) FROM mobile_budget_calls").fetchone()[
            0
        ]
        uploads = c.execute("SELECT COUNT(*) FROM mobile_uploads").fetchone()[0]

    response = await client.get(f"analysis-jobs/by-live/{LIVE}")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "completed"
    assert body["live_id"] == LIVE
    assert body["job_id"] == job_id
    assert body["job_status"] == "completed"
    assert body["result_version"] == 2
    assert body["result"]["job_id"] == job_id
    assert body["result"]["result_version"] == 2
    assert body["result"]["summary"] == SAMPLE["Result"]["summary"]
    assert body["result"]["highlights"][0]["start_ms"] == 11000
    assert body["result"]["highlights"][0]["end_ms"] == 15000
    assert "live_id" not in body["result"]
    assert set(body["result"]) == {
        "schema_version",
        "job_id",
        "result_version",
        "source_id",
        "source_fingerprint",
        "duration_ms",
        "time_base",
        "summary",
        "highlights",
        "modules",
        "warnings",
        "provenance",
    }

    # Query is read-only: no new job, no provider call, no budget/upload mutation.
    assert job_rows(service) == jobs
    assert job_rows(service)[0]["live_id"] == LIVE
    assert service.adapter.calls == calls
    assert "signature" not in response.text
    assert "mobile/v1/audio" not in response.text
    with closing(service.repo.db.connect()) as c:
        assert c.execute("SELECT COUNT(*) FROM mobile_budget_calls").fetchone()[0] == budget_calls
        assert c.execute("SELECT COUNT(*) FROM mobile_uploads").fetchone()[0] == uploads


async def test_other_account_cannot_read_same_live_id(mobile):
    client, service = mobile
    job_id = await create_completed(client, service)
    await login(client, "bob")
    response = await client.get(f"analysis-jobs/by-live/{LIVE}")
    assert response.status_code == 200
    assert response.json() == {
        "schema_version": 1,
        "live_id": LIVE,
        "status": "not_found",
    }
    assert job_id not in response.text
    assert (await client.get("analysis-jobs/" + job_id)).status_code == 404


async def test_pending_job_is_rediscovered_for_polling(mobile):
    client, service = mobile
    payload = await verified(client, service)
    created = await client.post("analysis-jobs", headers=KEY, json=payload)
    assert created.status_code == 202
    job_id = created.json()["job_id"]
    assert await service.worker.run_one()
    response = await client.get(f"analysis-jobs/by-live/{LIVE}")
    body = response.json()
    assert body["status"] == "pending"
    assert body["job_id"] == job_id
    assert body["job_status"] in (
        "queued",
        "transcribing",
        "normalizing",
        "summarizing",
        "highlighting",
    )
    assert body["modules"]["transcript"] in ("pending", "running", "completed")
    assert "result" not in body


async def test_worker_and_api_restart_still_restore_completed_result(
    mobile, settings, repository
):
    client, service = mobile
    payload = await verified(client, service)
    created = await client.post("analysis-jobs", headers=KEY, json=payload)
    job_id = created.json()["job_id"]
    assert await service.worker.run_one()
    # Simulate a worker process restart with a fresh MobileWorker instance.
    restarted = MobileWorker(
        settings, service.repo, service.store, service.adapter
    )
    while await restarted.run_one():
        pass
    assert (await client.get("analysis-jobs/" + job_id)).json()["status"] == "completed"

    # Simulate an API process restart on the same database.
    new_service = MobileService(settings, repository.database, service.store, service.adapter)
    new_app = create_app(
        settings, ApplicationServices(repository=repository, mobile=new_service)
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=new_app), base_url=BASE
    ) as fresh:
        await login(fresh)
        body = (await fresh.get(f"analysis-jobs/by-live/{LIVE}")).json()
    assert body["status"] == "completed"
    assert body["job_id"] == job_id
    assert body["result_version"] == 2


def _next_ms(service):
    return service.repo.clock()


def _seed_job(
    service,
    owner,
    *,
    live_id,
    state,
    created_ms,
    jid,
    source_id=None,
    result_version=0,
    upload_id=None,
):
    uid = upload_id or f"up_{jid}"
    with service.repo.transaction() as c:
        exists = c.execute(
            "SELECT 1 FROM mobile_uploads WHERE id=?", (uid,)
        ).fetchone()
        if not exists:
            c.execute(
                """INSERT INTO mobile_uploads(id,owner_id,object_key,declaration_json,
                size_bytes,actual_bytes,state,created_ms,grant_until_ms,reserve_until_ms,verified_ms)
                VALUES(?,?,?,?,1,1,'bound',?,?,?,?)""",
                (
                    uid,
                    owner,
                    f"mobile/v1/audio/seed/{uid}",
                    "{}",
                    created_ms,
                    created_ms + 900000,
                    created_ms + 7200000,
                    created_ms,
                ),
            )
        source = {
            "source_id": source_id if source_id is not None else jid,
            "source_fingerprint": "fp-" + jid,
            "duration_ms": 901000,
        }
        modules = {
            "transcript": "completed",
            "summary": "completed",
            "highlights": "skipped",
        }
        c.execute(
            """INSERT INTO mobile_jobs(id,owner_id,upload_id,source_json,audio_json,
            options_json,danmaku_offset_ms,state,modules_json,warnings_json,
            created_ms,updated_ms,next_run_ms,result_version,live_id)
            VALUES(?,?,?,?,?,?,0,?,?, '[]',?,?,?,?,?)""",
            (
                jid,
                owner,
                uid,
                json.dumps(source),
                json.dumps(SAMPLE["Create"]["audio"]),
                json.dumps(SAMPLE["Create"]["options"]),
                state,
                json.dumps(modules),
                created_ms,
                created_ms,
                created_ms,
                result_version,
                live_id,
            ),
        )
        if result_version:
            snapshot = _snapshot(jid, result_version, source_id=source["source_id"])
            c.execute(
                "INSERT INTO mobile_results VALUES(?,?,?,?)",
                (jid, result_version, json.dumps(snapshot), created_ms),
            )


def _snapshot(jid, version, *, source_id, start=11000, end=15000, highlight_id="h1"):
    doc = json.loads(json.dumps(SAMPLE["Result"]))
    doc.update(
        job_id=jid,
        result_version=version,
        source_id=source_id,
        source_fingerprint="fp-" + jid,
        duration_ms=901000,
        modules={
            "transcript": "completed",
            "summary": "completed",
            "highlights": "completed",
        },
        warnings=[],
        highlights=[
            {
                "id": highlight_id,
                "start_ms": start,
                "end_ms": end,
                "title": "开场",
                "category": "interaction",
                "score": 80,
                "reason": "回应留言",
                "evidence_segment_ids": ["s1"],
                "evidence_danmaku_ids": [],
                "needs_review": True,
            }
        ],
    )
    return doc


async def test_latest_published_reviewed_highlight_range_is_restored(mobile):
    client, service = mobile
    owner = service.repo.authenticate(client.headers["Authorization"].split()[1])
    now = _next_ms(service)
    _seed_job(
        service,
        owner,
        live_id=LIVE,
        state="completed",
        created_ms=now,
        jid="job_reviewed",
        result_version=2,
    )
    # The first AI snapshot exists at v1 with the original range; the reviewed
    # range is the newer published snapshot v2 and must win.
    with service.repo.transaction() as c:
        old = _snapshot("job_reviewed", 1, source_id="job_reviewed", start=11000, end=15000)
        reviewed = _snapshot("job_reviewed", 2, source_id="job_reviewed", start=11000, end=13000)
        c.execute(
            "INSERT INTO mobile_results VALUES(?,?,?,?)",
            ("job_reviewed", 1, json.dumps(old), now),
        )
        c.execute(
            "UPDATE mobile_results SET payload_json=? WHERE job_id=? AND result_version=2",
            (json.dumps(reviewed), "job_reviewed"),
        )
    body = (await client.get(f"analysis-jobs/by-live/{LIVE}")).json()
    assert body["status"] == "completed"
    assert body["result_version"] == 2
    assert body["result"]["result_version"] == 2
    assert body["result"]["highlights"][0]["start_ms"] == 11000
    assert body["result"]["highlights"][0]["end_ms"] == 13000


async def test_multiple_history_selection_rule_is_deterministic(mobile):
    client, service = mobile
    owner = service.repo.authenticate(client.headers["Authorization"].split()[1])
    now = _next_ms(service)
    _seed_job(service, owner, live_id=LIVE, state="completed", created_ms=now - 400, jid="j_completed", result_version=1)
    _seed_job(service, owner, live_id=LIVE, state="failed", created_ms=now - 300, jid="j_failed")
    _seed_job(service, owner, live_id=LIVE, state="cancelled", created_ms=now - 200, jid="j_cancelled")

    body = (await client.get(f"analysis-jobs/by-live/{LIVE}")).json()
    assert body["job_id"] == "j_completed"
    assert body["status"] == "completed"

    # An active job wins over historical completed/partial/failed tasks.
    _seed_job(service, owner, live_id=LIVE, state="summarizing", created_ms=now - 100, jid="j_active")
    body = (await client.get(f"analysis-jobs/by-live/{LIVE}")).json()
    assert body["job_id"] == "j_active"
    assert body["status"] == "pending"
    assert body["job_status"] == "summarizing"

    # Partial failures rank after completed tasks, then failed, then cancelled.
    _seed_job(service, owner, live_id=LIVE, state="partial_failed", created_ms=now - 50, jid="j_partial")
    with service.repo.transaction() as c:
        c.execute("DELETE FROM mobile_jobs WHERE id='j_active'")
    body = (await client.get(f"analysis-jobs/by-live/{LIVE}")).json()
    assert body["job_id"] == "j_completed"

    with service.repo.transaction() as c:
        c.execute("DELETE FROM mobile_jobs WHERE id='j_completed'")
    body = (await client.get(f"analysis-jobs/by-live/{LIVE}")).json()
    assert body["job_id"] == "j_partial"
    assert body["status"] == "partial_failed"

    with service.repo.transaction() as c:
        c.execute("DELETE FROM mobile_jobs WHERE id='j_partial'")
    body = (await client.get(f"analysis-jobs/by-live/{LIVE}")).json()
    assert body["job_id"] == "j_failed"
    assert body["status"] == "failed"

    with service.repo.transaction() as c:
        c.execute("DELETE FROM mobile_jobs WHERE id='j_failed'")
    body = (await client.get(f"analysis-jobs/by-live/{LIVE}")).json()
    assert body["job_id"] == "j_cancelled"
    assert body["status"] == "cancelled"


@pytest.mark.parametrize("damage", ["missing", "corrupt", "mismatch"])
async def test_missing_or_corrupt_result_fails_safely(mobile, damage):
    client, service = mobile
    owner = service.repo.authenticate(client.headers["Authorization"].split()[1])
    now = _next_ms(service)
    _seed_job(
        service,
        owner,
        live_id=LIVE,
        state="completed",
        created_ms=now,
        jid="job_bad",
        result_version=1,
    )
    with service.repo.transaction() as c:
        if damage == "missing":
            c.execute("DELETE FROM mobile_results WHERE job_id='job_bad'")
        elif damage == "corrupt":
            c.execute(
                "UPDATE mobile_results SET payload_json=? WHERE job_id='job_bad'",
                (json.dumps({"schema_version": 1}),),
            )
        else:
            c.execute(
                "UPDATE mobile_results SET payload_json=? WHERE job_id='job_bad'",
                (
                    json.dumps(
                        _snapshot("other_job", 1, source_id="job_bad")
                    ),
                ),
            )
    response = await client.get(f"analysis-jobs/by-live/{LIVE}")
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "result_unavailable"
    assert "sensitive" not in response.text
    assert job_rows(service)[0]["id"] == "job_bad"


async def test_lookup_requires_login_and_valid_live_id(mobile):
    client, service = mobile
    await create_completed(client, service)
    auth_header = client.headers.pop("Authorization")
    response = await client.get(f"analysis-jobs/by-live/{LIVE}")
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "authentication_required"
    client.headers["Authorization"] = auth_header
    invalid = await client.get("analysis-jobs/by-live/bad.live")
    assert invalid.status_code == 422
    assert invalid.json()["error"]["code"] == "invalid_request"
    assert (await client.get("analysis-jobs/by-live/nope")).json()["status"] == "not_found"


async def test_duplicate_create_for_same_live_id_returns_existing_job(mobile):
    client, service = mobile
    job_id = await create_completed(client, service)
    calls = list(service.adapter.calls)
    jobs = job_rows(service)
    payload = await verified(client, service)
    response = await client.post(
        "analysis-jobs", headers={"Idempotency-Key": "second"}, json=payload
    )
    assert response.status_code == 202
    assert response.json()["job_id"] == job_id
    assert response.json()["status"] == "completed"
    assert job_rows(service) == jobs
    assert service.adapter.calls == calls
    # Repeating the duplicate request with the same key stays idempotent.
    replay = await client.post(
        "analysis-jobs", headers={"Idempotency-Key": "second"}, json=payload
    )
    assert replay.status_code == 202
    assert replay.json()["job_id"] == job_id


async def test_concurrent_duplicate_create_creates_only_one_job(mobile):
    client, service = mobile
    payload = await verified(client, service)
    responses = await asyncio.gather(
        *(
            client.post(
                "analysis-jobs",
                headers={"Idempotency-Key": f"race-{i}"},
                json=payload,
            )
            for i in range(8)
        )
    )
    assert {response.status_code for response in responses} == {202}
    assert len({response.json()["job_id"] for response in responses}) == 1
    assert len(job_rows(service)) == 1
    assert service.adapter.calls == []


async def test_lookup_does_not_depend_on_uploaded_audio_retention(mobile):
    client, service = mobile
    job_id = await create_completed(client, service)
    with service.repo.transaction() as c:
        c.execute(
            "UPDATE mobile_uploads SET state='deleted',cleanup_after_ms=NULL,cleanup_recheck=0"
        )
    service.store.objects.clear()
    body = (await client.get(f"analysis-jobs/by-live/{LIVE}")).json()
    assert body["status"] == "completed"
    assert body["job_id"] == job_id
    assert body["result"]["summary"] == SAMPLE["Result"]["summary"]


async def test_legacy_source_id_live_convention_still_resolves(mobile):
    client, service = mobile
    owner = service.repo.authenticate(client.headers["Authorization"].split()[1])
    now = _next_ms(service)
    _seed_job(
        service,
        owner,
        live_id=None,
        source_id=LIVE,
        state="completed",
        created_ms=now,
        jid="legacy_numeric",
        result_version=1,
    )
    _seed_job(
        service,
        owner,
        live_id=None,
        source_id="replay:" + LIVE,
        state="completed",
        created_ms=now + 1,
        jid="legacy_replay_prefix",
        result_version=1,
    )
    body = (await client.get(f"analysis-jobs/by-live/{LIVE}")).json()
    # Same rank chooses the newest job when multiple legacy rows match.
    assert body["job_id"] == "legacy_replay_prefix"
    assert body["status"] == "completed"

    # A pre-AI-04 Android UUID source_id cannot be guessed as a live ID.
    _seed_job(
        service,
        owner,
        live_id=None,
        source_id="83f0d2b8-5a42-4c1a-b4d0-1f9b43e52b11",
        state="completed",
        created_ms=now + 2,
        jid="legacy_uuid",
        result_version=1,
    )
    assert (await client.get(f"analysis-jobs/by-live/{LIVE}")).json()["job_id"] == "legacy_replay_prefix"


def test_migration_047_applies_forward_and_preserves_legacy_jobs(tmp_path):
    database_path = tmp_path / "pre-047.sqlite3"
    connection = sqlite3.connect(database_path)
    connection.execute(
        "CREATE TABLE schema_migrations(version TEXT PRIMARY KEY, applied_at TEXT NOT NULL)"
    )
    for migration in sorted(MIGRATIONS.glob("*.sql")):
        if migration.name >= "047":
            break
        connection.executescript(migration.read_text(encoding="utf-8"))
        connection.execute(
            "INSERT INTO schema_migrations VALUES(?,datetime('now'))",
            (migration.name,),
        )
        connection.commit()
    connection.execute(
        """INSERT INTO users(id,username,username_normalized,password_hash,created_at)
        VALUES('alice','alice','alice','test',datetime('now'))"""
    )
    connection.execute(
        """INSERT INTO mobile_uploads(id,owner_id,object_key,declaration_json,size_bytes,
        actual_bytes,state,created_ms,grant_until_ms,reserve_until_ms,verified_ms)
        VALUES('up_legacy','alice','mobile/v1/audio/legacy/1','{}',10,10,'bound',1,900000,7200000,1)"""
    )
    legacy_source = json.dumps(
        {
            "source_id": LIVE,
            "source_fingerprint": "legacy-fp",
            "duration_ms": 901000,
        }
    )
    connection.execute(
        """INSERT INTO mobile_jobs(id,owner_id,upload_id,source_json,audio_json,
        options_json,state,modules_json,warnings_json,created_ms,updated_ms,
        next_run_ms,result_version)
        VALUES('legacy_job','alice','up_legacy',?,?,?,'completed',?, '[]',10,10,10,1)""",
        (
            legacy_source,
            json.dumps(SAMPLE["Create"]["audio"]),
            json.dumps(SAMPLE["Create"]["options"]),
            json.dumps({"transcript": "completed", "summary": "completed", "highlights": "skipped"}),
        ),
    )
    connection.execute(
        "INSERT INTO mobile_results VALUES('legacy_job',1,?,10)",
        (json.dumps(_snapshot("legacy_job", 1, source_id=LIVE)),),
    )
    connection.commit()
    connection.close()

    database = Database(database_path)
    database.initialize()
    database.initialize()
    with closing(database.connect()) as c:
        versions = {
            row[0]
            for row in c.execute("SELECT version FROM schema_migrations")
        }
        assert "047_mobile_jobs_live_id.sql" in versions
        columns = {row[1] for row in c.execute("PRAGMA table_info(mobile_jobs)")}
        assert "live_id" in columns
        indexes = {row[1] for row in c.execute("PRAGMA index_list(mobile_jobs)")}
        assert {"mobile_jobs_owner_live", "mobile_jobs_owner_source_id"} <= indexes
        row = c.execute(
            "SELECT live_id,state,result_version FROM mobile_jobs WHERE id='legacy_job'"
        ).fetchone()
        assert tuple(row) == (None, "completed", 1)
        assert c.execute("PRAGMA foreign_key_check").fetchall() == []

    # The migrated database resolves the legacy live ID via source_id fallback.
    from pocket48_summarizer.mobile.repository import MobileRepository

    repo = MobileRepository(database)
    result = repo.live_lookup("alice", LIVE)
    assert result["status"] == "completed"
    assert result["job_id"] == "legacy_job"
    assert result["result"]["result_version"] == 1


async def test_failed_and_cancelled_jobs_are_safe_and_do_not_auto_retry(mobile):
    client, service = mobile
    payload = await verified(client, service)
    created = await client.post("analysis-jobs", headers=KEY, json=payload)
    job_id = created.json()["job_id"]
    service.adapter.fail = None
    # Cancel queued job directly; lookup must return cancelled without restarting it.
    assert (
        await client.post(
            "analysis-jobs/" + job_id + "/cancel", headers={"Idempotency-Key": "c1"}
        )
    ).status_code == 202
    calls = list(service.adapter.calls)
    body = (await client.get(f"analysis-jobs/by-live/{LIVE}")).json()
    assert body["status"] == "cancelled"
    assert body["job_id"] == job_id
    assert body["job_status"] == "cancelled"
    assert "result" not in body
    assert service.adapter.calls == calls
    assert not await service.worker.run_one()
