"""AI-04 Review Fix 01 (D1): cloud persistence of per-highlight human reviews.

All provider calls use a local fake adapter. No paid ASR/LLM calls occur.
"""

from __future__ import annotations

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
from pocket48_summarizer.repository import JobRepository
from pocket48_summarizer.services import ApplicationServices

DOCS = Path(__file__).parents[1] / "docs/phase-11.1"
MIGRATIONS = Path(__file__).parents[1] / "src/pocket48_summarizer/migrations"
SAMPLE = json.loads((DOCS / "examples.json").read_text())
BASE = "https://testserver/api/mobile/v1/"
PASSWORD = "test-password-only"
LIVE = "1297967327104274432"


class Store:
    def __init__(self):
        self.headers = {}
        self.objects = {}

    def sign(self, key, headers, seconds):
        assert 0 < seconds <= 900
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


def _next_ms(service):
    return service.repo.clock()


def _snapshot(
    jid,
    version,
    *,
    source_id,
    start=11000,
    end=15000,
    duration_ms=901000,
    highlights=None,
):
    doc = json.loads(json.dumps(SAMPLE["Result"]))
    doc.update(
        job_id=jid,
        result_version=version,
        source_id=source_id,
        source_fingerprint="fp-" + jid,
        duration_ms=duration_ms,
        modules={
            "transcript": "completed",
            "summary": "completed",
            "highlights": "completed",
        },
        warnings=[],
        highlights=highlights
        if highlights is not None
        else [
            {
                "id": "h1",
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


def _seed_job(
    service,
    owner,
    *,
    jid,
    state="completed",
    result_version=2,
    live_id=LIVE,
    created_ms=None,
    highlights=None,
):
    now = _next_ms(service) if created_ms is None else created_ms
    uid = f"up_{jid}"
    source = {
        "source_id": jid,
        "source_fingerprint": "fp-" + jid,
        "duration_ms": 901000,
    }
    with service.repo.transaction() as c:
        c.execute(
            """INSERT INTO mobile_uploads(id,owner_id,object_key,declaration_json,
            size_bytes,actual_bytes,state,created_ms,grant_until_ms,reserve_until_ms,verified_ms)
            VALUES(?,?,?,?,1,1,'bound',?,?,?,?)""",
            (
                uid,
                owner,
                f"mobile/v1/audio/seed/{uid}",
                "{}",
                now,
                now + 900000,
                now + 7200000,
                now,
            ),
        )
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
                json.dumps(
                    {
                        "transcript": "completed",
                        "summary": "completed",
                        "highlights": "completed",
                    }
                ),
                now,
                now,
                now,
                result_version,
                live_id,
            ),
        )
        for version in range(1, result_version + 1):
            c.execute(
                "INSERT INTO mobile_results VALUES(?,?,?,?)",
                (
                    jid,
                    version,
                    json.dumps(
                        _snapshot(
                            jid,
                            version,
                            source_id=jid,
                            highlights=highlights,
                        )
                    ),
                    now,
                ),
            )


async def _put(client, job_id, highlight_id, key, body):
    return await client.put(
        f"analysis-jobs/{job_id}/highlight-reviews/{highlight_id}",
        headers={"Idempotency-Key": key},
        json=body,
    )


async def _put_batch(client, job_id, key, body):
    return await client.put(
        f"analysis-jobs/{job_id}/highlight-reviews",
        headers={"Idempotency-Key": key},
        json=body,
    )


def _two_highlights():
    return [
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
        },
        {
            "id": "h2",
            "start_ms": 20000,
            "end_ms": 24000,
            "title": "分享",
            "category": "emotion",
            "score": 70,
            "reason": "日常分享",
            "evidence_segment_ids": ["s1"],
            "evidence_danmaku_ids": [],
            "needs_review": True,
        },
    ]


def _body(**overrides):
    body = {
        "expected_review_version": 0,
        "base_result_version": 2,
        "status": "adopted",
        "edited_start_ms": 12000,
        "edited_end_ms": 14000,
    }
    body.update(overrides)
    return body


async def test_review_roundtrip_is_idempotent_and_keeps_ai_result_intact(mobile):
    client, service = mobile
    owner = service.repo.authenticate(client.headers["Authorization"].split()[1])
    _seed_job(service, owner, jid="job_review_roundtrip")
    before_result = (await client.get("analysis-jobs/job_review_roundtrip/result")).json()

    empty = await client.get("analysis-jobs/job_review_roundtrip/highlight-reviews")
    assert empty.status_code == 200, empty.text
    assert empty.json() == {
        "schema_version": 1,
        "job_id": "job_review_roundtrip",
        "result_version": 2,
        "reviews": [],
    }

    first = await _put(client, "job_review_roundtrip", "h1", "review-1", _body())
    assert first.status_code == 200, first.text
    record = first.json()
    assert record == {
        "highlight_id": "h1",
        "status": "adopted",
        "edited_start_ms": 12000,
        "edited_end_ms": 14000,
        "base_result_version": 2,
        "result_version": 2,
        "review_version": 1,
        "updated_at_ms": record["updated_at_ms"],
    }
    loaded = (await client.get("analysis-jobs/job_review_roundtrip/highlight-reviews")).json()
    assert loaded["reviews"] == [record]

    # Same idempotency key and payload returns the same record without bumping version.
    replay = await _put(client, "job_review_roundtrip", "h1", "review-1", _body())
    assert replay.status_code == 200, replay.text
    assert replay.json() == record
    # Same key with different content is an idempotency conflict.
    conflict = await _put(
        client,
        "job_review_roundtrip",
        "h1",
        "review-1",
        _body(edited_start_ms=12500),
    )
    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["error"]["code"] == "idempotency_conflict"

    unchanged = (await client.get("analysis-jobs/job_review_roundtrip/result")).json()
    assert unchanged == before_result
    with closing(service.repo.db.connect()) as c:
        rows = c.execute(
            "SELECT payload_json FROM mobile_results WHERE job_id=? ORDER BY result_version",
            ("job_review_roundtrip",),
        ).fetchall()
    assert [json.loads(row[0]) for row in rows] == [
        _snapshot("job_review_roundtrip", 1, source_id="job_review_roundtrip"),
        before_result,
    ]

    # A later review bumps review_version and allows clearing the edited range.
    second = await _put(
        client,
        "job_review_roundtrip",
        "h1",
        "review-2",
        {
            "expected_review_version": 1,
            "base_result_version": 2,
            "status": "rejected",
            "edited_start_ms": None,
            "edited_end_ms": None,
        },
    )
    assert second.status_code == 200, second.text
    body = second.json()
    assert body["status"] == "rejected"
    assert body["review_version"] == 2
    assert "edited_start_ms" not in body and "edited_end_ms" not in body


async def test_optimistic_concurrency_rejects_stale_device_overwrite(mobile):
    client, service = mobile
    owner = service.repo.authenticate(client.headers["Authorization"].split()[1])
    _seed_job(service, owner, jid="job_review_conflict")

    device_a = await _put(client, "job_review_conflict", "h1", "device-a-1", _body())
    assert device_a.status_code == 200
    assert device_a.json()["review_version"] == 1

    # Device B still believes the review does not exist yet.
    stale = await _put(
        client,
        "job_review_conflict",
        "h1",
        "device-b-1",
        _body(
            expected_review_version=0,
            edited_start_ms=12500,
            edited_end_ms=14500,
        ),
    )
    assert stale.status_code == 409, stale.text
    assert stale.json()["error"]["code"] == "review_conflict"
    current = (await client.get("analysis-jobs/job_review_conflict/highlight-reviews")).json()
    assert current["reviews"][0]["edited_start_ms"] == 12000
    assert current["reviews"][0]["review_version"] == 1

    # After refreshing, device B updates with the expected version.
    refreshed = await _put(
        client,
        "job_review_conflict",
        "h1",
        "device-b-2",
        _body(
            expected_review_version=1,
            edited_start_ms=12500,
            edited_end_ms=14500,
        ),
    )
    assert refreshed.status_code == 200, refreshed.text
    assert refreshed.json()["review_version"] == 2
    assert refreshed.json()["edited_start_ms"] == 12500

    # Device A's late write cannot overwrite device B's newer review.
    late = await _put(
        client,
        "job_review_conflict",
        "h1",
        "device-a-2",
        _body(
            expected_review_version=1,
            edited_start_ms=11500,
            edited_end_ms=13500,
        ),
    )
    assert late.status_code == 409, late.text
    assert late.json()["error"]["code"] == "review_conflict"
    final = (await client.get("analysis-jobs/job_review_conflict/highlight-reviews")).json()
    assert final["reviews"][0]["edited_start_ms"] == 12500
    assert final["reviews"][0]["review_version"] == 2


async def test_account_isolation_and_authentication(mobile):
    client, service = mobile
    owner = service.repo.authenticate(client.headers["Authorization"].split()[1])
    _seed_job(service, owner, jid="job_review_owner")
    assert (
        await _put(client, "job_review_owner", "h1", "review-owner", _body())
    ).status_code == 200

    header = client.headers.pop("Authorization")
    assert (
        await client.get("analysis-jobs/job_review_owner/highlight-reviews")
    ).status_code == 401
    assert (
        await _put(client, "job_review_owner", "h1", "review-anon", _body())
    ).status_code == 401
    client.headers["Authorization"] = header

    await login(client, "bob")
    hidden_get = await client.get("analysis-jobs/job_review_owner/highlight-reviews")
    assert hidden_get.status_code == 404
    hidden_put = await _put(
        client,
        "job_review_owner",
        "h1",
        "review-bob",
        _body(
            expected_review_version=1,
            edited_start_ms=11000,
            edited_end_ms=13000,
        ),
    )
    assert hidden_put.status_code == 404
    assert "job_review_owner" not in hidden_get.text
    assert "edited_start_ms" not in hidden_put.text
    assert (
        await client.get("analysis-jobs/by-live/" + LIVE)
    ).json()["status"] == "not_found"

    await login(client, "alice")
    visible = (await client.get("analysis-jobs/job_review_owner/highlight-reviews")).json()
    assert visible["reviews"][0]["edited_start_ms"] == 12000
    assert visible["reviews"][0]["review_version"] == 1


async def test_review_validation_and_result_not_ready(mobile):
    client, service = mobile
    owner = service.repo.authenticate(client.headers["Authorization"].split()[1])
    _seed_job(service, owner, jid="job_review_validation")

    not_ready = await client.get("analysis-jobs/job_missing/highlight-reviews")
    assert not_ready.status_code == 404
    _seed_job(service, owner, jid="job_empty_result", result_version=0)
    assert (
        await client.get("analysis-jobs/job_empty_result/highlight-reviews")
    ).status_code == 409
    assert (
        (await _put(client, "job_empty_result", "h1", "empty-1", _body())).json()["error"]["code"]
        == "result_not_ready"
    )

    missing = await _put(client, "job_review_validation", "unknown", "missing-1", _body())
    assert missing.status_code == 409
    assert missing.json()["error"]["code"] == "highlight_not_found"

    stale_base = await _put(
        client,
        "job_review_validation",
        "h1",
        "base-1",
        _body(base_result_version=1),
    )
    assert stale_base.status_code == 409
    assert stale_base.json()["error"]["code"] == "result_version_conflict"

    stale_expected = await _put(
        client,
        "job_review_validation",
        "h1",
        "expected-1",
        _body(expected_review_version=3),
    )
    assert stale_expected.status_code == 409
    assert stale_expected.json()["error"]["code"] == "review_conflict"

    bad_range = await _put(
        client,
        "job_review_validation",
        "h1",
        "range-1",
        _body(edited_start_ms=14000, edited_end_ms=14000),
    )
    assert bad_range.status_code == 422
    outside = await _put(
        client,
        "job_review_validation",
        "h1",
        "range-2",
        _body(edited_start_ms=1, edited_end_ms=999999),
    )
    assert outside.status_code == 422
    assert outside.json()["error"]["code"] == "invalid_range"
    partial_range = await _put(
        client,
        "job_review_validation",
        "h1",
        "range-3",
        _body(edited_start_ms=None),
    )
    assert partial_range.status_code == 422
    extra = await _put(
        client,
        "job_review_validation",
        "h1",
        "extra-1",
        {**_body(), "owner_id": "bob"},
    )
    assert extra.status_code == 422


async def test_result_version_change_migrates_review_without_losing_edit(mobile):
    client, service = mobile
    owner = service.repo.authenticate(client.headers["Authorization"].split()[1])
    _seed_job(service, owner, jid="job_review_migrate", result_version=2)
    created = await _put(client, "job_review_migrate", "h1", "migrate-1", _body())
    assert created.status_code == 200
    assert created.json()["review_version"] == 1

    # A newer published result v3 still contains h1: the review migrates and keeps the edit.
    with service.repo.transaction() as c:
        c.execute(
            "INSERT INTO mobile_results VALUES(?,?,?,?)",
            (
                "job_review_migrate",
                3,
                json.dumps(_snapshot("job_review_migrate", 3, source_id="job_review_migrate")),
                _next_ms(service),
            ),
        )
        c.execute(
            "UPDATE mobile_jobs SET result_version=3 WHERE id='job_review_migrate'"
        )

    migrated = (
        await client.get("analysis-jobs/job_review_migrate/highlight-reviews")
    ).json()
    assert migrated["result_version"] == 3
    review = migrated["reviews"][0]
    assert review["highlight_id"] == "h1"
    assert (review["edited_start_ms"], review["edited_end_ms"]) == (12000, 14000)
    assert review["base_result_version"] == 2
    assert review["result_version"] == 3
    assert review["review_version"] == 2
    assert "conflict" not in review

    # v4 removes h1: the review is preserved as an orphan with explicit conflict info.
    h2 = {
        "id": "h2",
        "start_ms": 20000,
        "end_ms": 24000,
        "title": "新片段",
        "category": "interaction",
        "score": 70,
        "reason": "新事件",
        "evidence_segment_ids": ["s1"],
        "evidence_danmaku_ids": [],
        "needs_review": True,
    }
    with service.repo.transaction() as c:
        c.execute(
            "INSERT INTO mobile_results VALUES(?,?,?,?)",
            (
                "job_review_migrate",
                4,
                json.dumps(
                    _snapshot(
                        "job_review_migrate",
                        4,
                        source_id="job_review_migrate",
                        highlights=[h2],
                    )
                ),
                _next_ms(service),
            ),
        )
        c.execute(
            "UPDATE mobile_jobs SET result_version=4 WHERE id='job_review_migrate'"
        )

    orphaned = (
        await client.get("analysis-jobs/job_review_migrate/highlight-reviews")
    ).json()
    assert orphaned["result_version"] == 4
    orphan = orphaned["reviews"][0]
    assert orphan["highlight_id"] == "h1"
    assert orphan["conflict"] == "highlight_missing"
    assert orphan["result_version"] == 3
    assert orphan["review_version"] == 2
    assert (orphan["edited_start_ms"], orphan["edited_end_ms"]) == (12000, 14000)

    # A stale edit against v3 is rejected; editing the new v4 highlight works.
    stale = await _put(
        client,
        "job_review_migrate",
        "h2",
        "migrate-stale",
        {
            "expected_review_version": 0,
            "base_result_version": 3,
            "status": "adopted",
            "edited_start_ms": 21000,
            "edited_end_ms": 23000,
        },
    )
    assert stale.status_code == 409
    assert stale.json()["error"]["code"] == "result_version_conflict"
    fresh = await _put(
        client,
        "job_review_migrate",
        "h2",
        "migrate-new",
        {
            "expected_review_version": 0,
            "base_result_version": 4,
            "status": "adopted",
            "edited_start_ms": 21000,
            "edited_end_ms": 23000,
        },
    )
    assert fresh.status_code == 200, fresh.text
    assert fresh.json()["review_version"] == 1
    after = (
        await client.get("analysis-jobs/job_review_migrate/highlight-reviews")
    ).json()
    by_id = {item["highlight_id"]: item for item in after["reviews"]}
    assert set(by_id) == {"h1", "h2"}
    assert by_id["h1"]["edited_start_ms"] == 12000
    assert by_id["h2"]["edited_start_ms"] == 21000


async def test_invalid_edited_range_after_new_version_reports_conflict(mobile):
    client, service = mobile
    owner = service.repo.authenticate(client.headers["Authorization"].split()[1])
    _seed_job(service, owner, jid="job_review_short", result_version=1)
    created = await _put(
        client,
        "job_review_short",
        "h1",
        "short-1",
        _body(
            base_result_version=1,
            edited_start_ms=800000,
            edited_end_ms=900000,
        ),
    )
    assert created.status_code == 200, created.text

    with service.repo.transaction() as c:
        c.execute(
            "INSERT INTO mobile_results VALUES(?,?,?,?)",
            (
                "job_review_short",
                2,
                json.dumps(
                    _snapshot(
                        "job_review_short",
                        2,
                        source_id="job_review_short",
                        duration_ms=850000,
                    )
                ),
                _next_ms(service),
            ),
        )
        c.execute(
            "UPDATE mobile_jobs SET result_version=2 WHERE id='job_review_short'"
        )

    loaded = (
        await client.get("analysis-jobs/job_review_short/highlight-reviews")
    ).json()
    review = loaded["reviews"][0]
    assert review["conflict"] == "range_invalid"
    assert review["result_version"] == 1
    assert review["review_version"] == 1
    assert (review["edited_start_ms"], review["edited_end_ms"]) == (800000, 900000)

    # The user can explicitly replace the invalid range on the new result version.
    fixed = await _put(
        client,
        "job_review_short",
        "h1",
        "short-2",
        _body(
            base_result_version=2,
            expected_review_version=1,
            edited_start_ms=800000,
            edited_end_ms=840000,
        ),
    )
    assert fixed.status_code == 200, fixed.text
    assert fixed.json()["result_version"] == 2
    assert fixed.json()["review_version"] == 2
    assert "conflict" not in fixed.json()


async def test_review_rows_cascade_with_job_lifecycle(mobile):
    client, service = mobile
    owner = service.repo.authenticate(client.headers["Authorization"].split()[1])
    _seed_job(service, owner, jid="job_review_lifecycle")
    assert (
        await _put(client, "job_review_lifecycle", "h1", "life-1", _body())
    ).status_code == 200
    with closing(service.repo.db.connect()) as c:
        assert c.execute(
            "SELECT COUNT(*) FROM mobile_highlight_reviews WHERE job_id=?",
            ("job_review_lifecycle",),
        ).fetchone()[0] == 1
    with service.repo.transaction() as c:
        c.execute("DELETE FROM mobile_jobs WHERE id='job_review_lifecycle'")
    with closing(service.repo.db.connect()) as c:
        assert c.execute(
            "SELECT COUNT(*) FROM mobile_highlight_reviews WHERE job_id=?",
            ("job_review_lifecycle",),
        ).fetchone()[0] == 0
        assert c.execute(
            "SELECT COUNT(*) FROM mobile_results WHERE job_id=?",
            ("job_review_lifecycle",),
        ).fetchone()[0] == 0


def test_migration_048_applies_forward_and_preserves_existing_data(tmp_path):
    database_path = tmp_path / "pre-048.sqlite3"
    connection = sqlite3.connect(database_path)
    connection.execute(
        "CREATE TABLE schema_migrations(version TEXT PRIMARY KEY, applied_at TEXT NOT NULL)"
    )
    for migration in sorted(MIGRATIONS.glob("*.sql")):
        if migration.name >= "048":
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
        VALUES('up_1','alice','mobile/v1/audio/s/1','{}',1,1,'bound',1,900000,7200000,1)"""
    )
    source = json.dumps(
        {"source_id": LIVE, "source_fingerprint": "fp", "duration_ms": 901000}
    )
    connection.execute(
        """INSERT INTO mobile_jobs(id,owner_id,upload_id,source_json,audio_json,
        options_json,state,modules_json,warnings_json,created_ms,updated_ms,
        next_run_ms,result_version,live_id)
        VALUES('legacy_job','alice','up_1',?,?,?,'completed',?, '[]',10,10,10,1,?)""",
        (
            source,
            json.dumps(SAMPLE["Create"]["audio"]),
            json.dumps(SAMPLE["Create"]["options"]),
            json.dumps(
                {
                    "transcript": "completed",
                    "summary": "completed",
                    "highlights": "completed",
                }
            ),
            LIVE,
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
        versions = {row[0] for row in c.execute("SELECT version FROM schema_migrations")}
        assert "048_mobile_highlight_reviews.sql" in versions
        assert "049_mobile_highlight_reviews_created_ms.sql" in versions
        columns = {
            row[1] for row in c.execute("PRAGMA table_info(mobile_highlight_reviews)")
        }
        assert {
            "job_id",
            "highlight_id",
            "owner_id",
            "status",
            "edited_start_ms",
            "edited_end_ms",
            "base_result_version",
            "result_version",
            "review_version",
            "created_ms",
            "updated_at_ms",
            "last_request_id",
            "last_request_digest",
        } <= columns
        assert tuple(
            c.execute(
                "SELECT state,result_version,live_id FROM mobile_jobs WHERE id='legacy_job'"
            ).fetchone()
        ) == ("completed", 1, LIVE)
        assert c.execute(
            "SELECT COUNT(*) FROM mobile_results WHERE job_id='legacy_job'"
        ).fetchone()[0] == 1
        assert c.execute("PRAGMA foreign_key_check").fetchall() == []


def test_migration_049_backfills_created_ms_preserving_existing_reviews(tmp_path):
    database_path = tmp_path / "pre-049.sqlite3"
    connection = sqlite3.connect(database_path)
    connection.execute(
        "CREATE TABLE schema_migrations(version TEXT PRIMARY KEY, applied_at TEXT NOT NULL)"
    )
    for migration in sorted(MIGRATIONS.glob("*.sql")):
        if migration.name >= "049":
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
        VALUES('up_1','alice','mobile/v1/audio/s/1','{}',1,1,'bound',1,900000,7200000,1)"""
    )
    connection.execute(
        """INSERT INTO mobile_jobs(id,owner_id,upload_id,source_json,audio_json,
        options_json,state,modules_json,warnings_json,created_ms,updated_ms,
        next_run_ms,result_version,live_id)
        VALUES('legacy_job','alice','up_1','{}','{}','{}','completed','{}','[]',10,10,10,2,?)""",
        (LIVE,),
    )
    connection.execute(
        """INSERT INTO mobile_highlight_reviews(job_id,highlight_id,owner_id,status,
        edited_start_ms,edited_end_ms,base_result_version,result_version,review_version,
        updated_at_ms,last_request_id,last_request_digest)
        VALUES('legacy_job','h1','alice','adopted',12000,14000,2,2,3,555,'key','digest')"""
    )
    connection.commit()
    connection.close()

    database = Database(database_path)
    database.initialize()
    with closing(database.connect()) as c:
        row = c.execute(
            """SELECT created_ms,updated_at_ms,review_version,edited_start_ms,edited_end_ms
            FROM mobile_highlight_reviews WHERE job_id='legacy_job' AND highlight_id='h1'"""
        ).fetchone()
        assert dict(row) == {
            "created_ms": 555,
            "updated_at_ms": 555,
            "review_version": 3,
            "edited_start_ms": 12000,
            "edited_end_ms": 14000,
        }


async def test_batch_review_updates_are_atomic_idempotent_and_validated(mobile):
    client, service = mobile
    owner = service.repo.authenticate(client.headers["Authorization"].split()[1])
    _seed_job(
        service,
        owner,
        jid="job_batch",
        highlights=_two_highlights(),
    )
    body = {
        "base_result_version": 2,
        "reviews": [
            {
                "highlight_id": "h1",
                "expected_review_version": 0,
                "status": "adopted",
                "edited_start_ms": 12000,
                "edited_end_ms": 14000,
            },
            {
                "highlight_id": "h2",
                "expected_review_version": 0,
                "status": "rejected",
            },
        ],
    }
    created = await _put_batch(client, "job_batch", "batch-1", body)
    assert created.status_code == 200, created.text
    snapshot = created.json()
    assert snapshot["result_version"] == 2
    by_id = {item["highlight_id"]: item for item in snapshot["reviews"]}
    assert set(by_id) == {"h1", "h2"}
    assert by_id["h1"]["status"] == "adopted"
    assert by_id["h1"]["edited_start_ms"] == 12000
    assert by_id["h1"]["edited_end_ms"] == 14000
    assert by_id["h1"]["review_version"] == 1
    assert by_id["h2"]["status"] == "rejected"
    assert "edited_start_ms" not in by_id["h2"]
    assert by_id["h2"]["review_version"] == 1
    with closing(service.repo.db.connect()) as c:
        first_created = c.execute(
            """SELECT created_ms,updated_at_ms FROM mobile_highlight_reviews
            WHERE job_id='job_batch' AND highlight_id='h1'"""
        ).fetchone()
    assert first_created["created_ms"] > 0

    # Timeout retry: same key + same body is idempotent and does not bump versions.
    replay = await _put_batch(client, "job_batch", "batch-1", body)
    assert replay.status_code == 200, replay.text
    assert {
        item["highlight_id"]: item["review_version"]
        for item in replay.json()["reviews"]
    } == {"h1": 1, "h2": 1}

    conflict_key = await _put_batch(
        client,
        "job_batch",
        "batch-1",
        {
            **body,
            "reviews": [
                {**body["reviews"][0], "status": "pending"},
                body["reviews"][1],
            ],
        },
    )
    assert conflict_key.status_code == 409
    assert conflict_key.json()["error"]["code"] == "idempotency_conflict"

    # Single item incremental update keeps the other review and created_ms intact.
    updated = await _put_batch(
        client,
        "job_batch",
        "batch-2",
        {
            "base_result_version": 2,
            "reviews": [
                {
                    "highlight_id": "h1",
                    "expected_review_version": 1,
                    "status": "adopted",
                    "edited_start_ms": 12500,
                    "edited_end_ms": 14500,
                }
            ],
        },
    )
    assert updated.status_code == 200, updated.text
    by_id = {item["highlight_id"]: item for item in updated.json()["reviews"]}
    assert by_id["h1"]["review_version"] == 2
    assert by_id["h1"]["edited_start_ms"] == 12500
    assert by_id["h2"]["review_version"] == 1
    assert by_id["h2"]["status"] == "rejected"
    with closing(service.repo.db.connect()) as c:
        row = c.execute(
            """SELECT created_ms,updated_at_ms FROM mobile_highlight_reviews
            WHERE job_id='job_batch' AND highlight_id='h1'"""
        ).fetchone()
        assert row["created_ms"] == first_created["created_ms"]
        assert row["updated_at_ms"] >= first_created["updated_at_ms"]

    # Atomic partial failure: second item invalid => first item is not written.
    atomic_fail = await _put_batch(
        client,
        "job_batch",
        "batch-3",
        {
            "base_result_version": 2,
            "reviews": [
                {
                    "highlight_id": "h1",
                    "expected_review_version": 2,
                    "status": "rejected",
                },
                {
                    "highlight_id": "h2",
                    "expected_review_version": 1,
                    "status": "adopted",
                    "edited_start_ms": 5000,
                    "edited_end_ms": 4000,
                },
            ],
        },
    )
    assert atomic_fail.status_code == 422
    after_fail = await client.get("analysis-jobs/job_batch/highlight-reviews")
    by_id = {item["highlight_id"]: item for item in after_fail.json()["reviews"]}
    assert by_id["h1"]["review_version"] == 2
    assert by_id["h1"]["status"] == "adopted"
    assert by_id["h2"]["review_version"] == 1

    # Stale expected version conflicts without partial writes.
    stale = await _put_batch(
        client,
        "job_batch",
        "batch-4",
        {
            "base_result_version": 2,
            "reviews": [
                {
                    "highlight_id": "h1",
                    "expected_review_version": 1,
                    "status": "pending",
                },
                {
                    "highlight_id": "h2",
                    "expected_review_version": 1,
                    "status": "adopted",
                },
            ],
        },
    )
    assert stale.status_code == 409
    assert stale.json()["error"]["code"] == "review_conflict"
    after_stale = await client.get("analysis-jobs/job_batch/highlight-reviews")
    by_id = {item["highlight_id"]: item for item in after_stale.json()["reviews"]}
    assert by_id["h1"]["review_version"] == 2
    assert by_id["h2"]["review_version"] == 1
    assert by_id["h2"]["status"] == "rejected"

    # Result version mismatch, unknown highlight, duplicate highlight and bad range.
    wrong_version = await _put_batch(
        client,
        "job_batch",
        "batch-5",
        {**body, "base_result_version": 1},
    )
    assert wrong_version.status_code == 409
    assert wrong_version.json()["error"]["code"] == "result_version_conflict"
    missing = await _put_batch(
        client,
        "job_batch",
        "batch-6",
        {
            "base_result_version": 2,
            "reviews": [
                {
                    "highlight_id": "missing",
                    "expected_review_version": 0,
                    "status": "adopted",
                }
            ],
        },
    )
    assert missing.status_code == 409
    assert missing.json()["error"]["code"] == "highlight_not_found"
    duplicate = await _put_batch(
        client,
        "job_batch",
        "batch-7",
        {
            "base_result_version": 2,
            "reviews": [
                {
                    "highlight_id": "h1",
                    "expected_review_version": 2,
                    "status": "pending",
                },
                {
                    "highlight_id": "h1",
                    "expected_review_version": 2,
                    "status": "rejected",
                },
            ],
        },
    )
    assert duplicate.status_code == 422
    bad_range = await _put_batch(
        client,
        "job_batch",
        "batch-8",
        {
            "base_result_version": 2,
            "reviews": [
                {
                    "highlight_id": "h1",
                    "expected_review_version": 2,
                    "status": "adopted",
                    "edited_start_ms": 899000,
                    "edited_end_ms": 950000,
                }
            ],
        },
    )
    assert bad_range.status_code == 422
    assert bad_range.json()["error"]["code"] == "invalid_range"

    # Cross-account access is rejected without leaking job existence.
    await login(client, "bob")
    bob_get = await client.get("analysis-jobs/job_batch/highlight-reviews")
    assert bob_get.status_code == 404
    bob_put = await _put_batch(client, "job_batch", "batch-bob", body)
    assert bob_put.status_code == 404


def test_backup_restore_covers_highlight_reviews(tmp_path):
    import shutil
    import sys

    sys.path.insert(0, str(Path(__file__).parents[1] / "scripts"))
    import ops_restore

    database_path = tmp_path / "reviews.sqlite3"
    Database(database_path).initialize()
    with closing(sqlite3.connect(database_path)) as c:
        c.execute(
            """INSERT INTO users(id,username,username_normalized,password_hash,created_at)
            VALUES('alice','alice','alice','test',datetime('now')),
                  ('bob','bob','bob','test',datetime('now'))"""
        )
        c.execute(
            """INSERT INTO mobile_uploads(id,owner_id,object_key,declaration_json,size_bytes,
            actual_bytes,state,created_ms,grant_until_ms,reserve_until_ms,verified_ms)
            VALUES('up_1','alice','mobile/v1/audio/s/1','{}',1,1,'bound',1,900000,7200000,1)"""
        )
        c.execute(
            """INSERT INTO mobile_jobs(id,owner_id,upload_id,source_json,audio_json,
            options_json,state,modules_json,warnings_json,created_ms,updated_ms,
            next_run_ms,result_version,live_id)
            VALUES('job1','alice','up_1','{}','{}','{}','completed','{}','[]',10,10,10,2,?)""",
            (LIVE,),
        )
        c.execute(
            """INSERT INTO mobile_highlight_reviews(job_id,highlight_id,owner_id,status,
            edited_start_ms,edited_end_ms,base_result_version,result_version,review_version,
            created_ms,updated_at_ms)
            VALUES('job1','h1','alice','adopted',12000,14000,2,2,1,100,200)"""
        )
        c.commit()
    summary = ops_restore.verify_backup(database_path, MIGRATIONS)
    assert summary["highlight_reviews"] == {"count": 1}
    backup_dir = tmp_path / "preserve"
    backup_dir.mkdir()
    backup = backup_dir / "restored.sqlite3"
    shutil.copy2(database_path, backup)
    ops_restore.verify_backup(backup, MIGRATIONS)
    with closing(sqlite3.connect(backup)) as c:
        c.execute(
            "UPDATE mobile_highlight_reviews SET owner_id='bob' WHERE job_id='job1'"
        )
        c.commit()
    with pytest.raises(ops_restore.VerifyError):
        ops_restore.verify_backup(backup, MIGRATIONS)
