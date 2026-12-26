import asyncio
import json
import sqlite3
from contextlib import closing
from pathlib import Path

import httpx
import pytest

from pocket48_summarizer.app import create_app
from pocket48_summarizer.auth import AuthRepository, hash_password
from pocket48_summarizer.mobile import budget
from pocket48_summarizer.mobile.api import MobileService
from pocket48_summarizer.mobile.repository import DAY, HOUR
from pocket48_summarizer.mobile.schemas import Provenance
from pocket48_summarizer.mobile.store import MobileOSS
from pocket48_summarizer.mobile.worker import MobileWorker, StageFailure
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
        self.heads = 0
        self.delete_error = False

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
        if self.delete_error:
            raise OSError("sensitive")
        self.objects.pop(key, None)


class Adapter:
    provenance = Provenance.model_validate(SAMPLE["Result"]["provenance"])
    sample_rates = (44100,)
    channels = (2,)
    highlights = True

    def __init__(self):
        self.calls = []
        self.fail = None
        self.wait = None

    async def execute(self, stage, operation_id, inputs):
        self.calls.append(stage)
        if self.wait:
            await self.wait.wait()
        if self.fail == stage:
            raise StageFailure(True)
        if stage == "transcribing":
            assert inputs["object_key"].startswith("mobile/v1/audio/")
            return {"private": "raw transcript"}
        if stage == "normalizing":
            return {"segment_ids": ["s1"]}
        if stage == "summarizing":
            return SAMPLE["Result"]["summary"]
        assert inputs["danmaku"][0]["video_ms"] == 12000
        return {"highlights": []}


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


async def reserve(client):
    grant = await client.post("uploads/audio", headers=KEY, json=SAMPLE["Declare"])
    assert grant.status_code == 200, grant.text
    return grant.json()


async def verified(client, service):
    grant = await reserve(client)
    service.store.put(grant["object_key"])
    complete = await client.post(f"uploads/audio/{grant['upload_id']}/complete")
    assert complete.status_code == 200, complete.text
    return {**SAMPLE["Create"], "upload_id": grant["upload_id"]}


async def create(client, service):
    payload = await verified(client, service)
    created = await client.post("analysis-jobs", headers=KEY, json=payload)
    assert created.status_code == 202, created.text
    return "analysis-jobs/" + created.json()["job_id"]


async def test_auth_and_request_guards(mobile):
    client, service = mobile
    assert (await client.get("capabilities")).json() == SAMPLE["Capabilities"]
    assert (
        await client.get(BASE.replace("https:", "http:") + "capabilities")
    ).status_code == 403
    headers = {"Content-Type": "application/json"}
    assert (
        await client.post("auth/login", content=b" " * 4097, headers=headers)
    ).status_code == 413
    invalid = await client.post(
        "auth/login", content='{"password":"sensitive","password":"x"}', headers=headers
    )
    assert invalid.status_code == 422 and "sensitive" not in invalid.text
    assert (await client.post("auth/logout")).status_code == 204
    assert (await client.get("capabilities")).status_code == 401
    await login(client)
    now = service.repo.clock()
    service.repo.clock = lambda: now + DAY
    assert (await client.get("capabilities")).status_code == 401
    await login(client)
    auth = AuthRepository(service.repo.db)
    user = auth.get_user_by_username("alice")
    auth.update_password(user.id, hash_password(PASSWORD))
    assert (await client.get("capabilities")).status_code == 401
    await login(client)
    auth.set_active(user.id, False)
    assert (await client.get("capabilities")).status_code == 401


async def test_missing_corrupt_or_unowned(mobile):
    client, service = mobile
    grant = await reserve(client)
    path = f"uploads/audio/{grant['upload_id']}/complete"
    assert (await client.post(path)).status_code == 409
    assert (await client.post("uploads/audio/bad/complete")).status_code == 404
    original = client.headers["Authorization"]
    await login(client, "bob")
    assert (await client.post(path)).status_code == 404
    assert service.store.heads == 1
    client.headers["Authorization"] = original
    service.store.put(grant["object_key"], 123)
    assert (await client.post(path)).status_code == 422
    assert (await client.post(path)).status_code == 410
    assert (
        await client.post(
            "uploads/audio",
            headers=KEY,
            json={**SAMPLE["Declare"], "url": "https://example.invalid"},
        )
    ).status_code == 422


async def test_concurrent_submit_cancel_admin(mobile, repository):
    client, service = mobile
    payload = await verified(client, service)
    responses = await asyncio.gather(
        *(client.post("analysis-jobs", headers=KEY, json=payload) for _ in range(20))
    )
    assert {x.status_code for x in responses} == {202}
    assert len({x.json()["job_id"] for x in responses}) == 1
    path = "analysis-jobs/" + responses[0].json()["job_id"]
    assert repository.claim_next_job("web", 120) is None
    assert (
        await client.post(
            "analysis-jobs", headers=KEY, json={**payload, "danmaku": {"mode": "none"}}
        )
    ).status_code == 409
    assert (await client.get(path + "/result")).status_code == 409
    assert (await client.post(path + "/cancel", headers=KEY)).json()[
        "status"
    ] == "cancelled"
    assert not await service.worker.run_one()
    await login(client, "bob")
    for suffix in ("", "/result"):
        assert (await client.get(path + suffix)).status_code == 404
    for suffix in ("/cancel", "/retry"):
        assert (await client.post(path + suffix, headers=KEY)).status_code == 404


async def test_partial_failure_retry_and_cleanup(mobile, caplog):
    client, service = mobile
    path = await create(client, service)
    service.adapter.fail = "highlighting"
    for _ in range(4):
        assert await service.worker.run_one()
    assert (await client.get(path)).json()["status"] == "partial_failed"
    result = await client.get(path + "/result")
    assert result.json()["summary"] == SAMPLE["Result"]["summary"]
    assert "raw transcript" not in result.text
    now = service.repo.clock()
    service.repo.clock = lambda: now + HOUR
    service.store.delete_error = True
    await service.worker.cleanup()
    assert service.store.objects
    service.store.delete_error = False
    service.repo.clock = lambda: now + 2 * HOUR
    await service.worker.cleanup()
    assert not service.store.objects
    assert (await client.post(path + "/retry", headers=KEY)).status_code == 202
    service.adapter.fail = None
    assert await service.worker.run_one()
    assert (await client.get(path)).json()["status"] == "completed"
    updated = (await client.get(path + "/result")).json()
    assert updated["result_version"] > result.json()["result_version"]
    assert service.adapter.calls.count("transcribing") == 1
    assert service.adapter.calls.count("summarizing") == 1
    assert "sensitive" not in caplog.text


def _insert_cleanup_upload(
    service,
    uid,
    *,
    state,
    cleanup_after_ms,
    cleanup_recheck=0,
    created_ms=None,
):
    now = service.repo.clock()
    key = f"mobile/v1/audio/{uid}"
    with closing(service.repo.db.connect()) as c, c:
        owner = c.execute(
            "SELECT id FROM users WHERE username='alice'"
        ).fetchone()[0]
        c.execute(
            """INSERT INTO mobile_uploads(
                id,owner_id,object_key,declaration_json,size_bytes,actual_bytes,
                state,created_ms,grant_until_ms,reserve_until_ms,verified_ms,
                cleanup_after_ms,cleanup_recheck)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                uid,
                owner,
                key,
                "{}",
                1024,
                1024,
                state,
                now if created_ms is None else created_ms,
                now - 600000,
                now - 600000,
                now if state in ("verified", "bound") else None,
                cleanup_after_ms,
                cleanup_recheck,
            ),
        )
    return key


def _upload_rows(service):
    with closing(service.repo.db.connect()) as c:
        return {
            row["id"]: row
            for row in c.execute("SELECT * FROM mobile_uploads").fetchall()
        }


def _track_deletes(service):
    calls = []
    original_delete = service.store.delete

    async def counting_delete(key):
        calls.append(key)
        await original_delete(key)

    service.store.delete = counting_delete
    return calls


async def test_deleted_upload_rechecks_once_then_stops_cleanup_churn(mobile):
    client, service = mobile
    path = await create(client, service)
    for _ in range(5):
        if not await service.worker.run_one():
            break
    assert (await client.get(path)).json()["status"] == "completed"
    calls = _track_deletes(service)
    now = service.repo.clock()
    service.repo.clock = lambda: now + HOUR
    await service.worker.cleanup()
    assert len(calls) == 1
    assert not service.store.objects
    rows = _upload_rows(service)
    assert len(rows) == 1
    row = next(iter(rows.values()))
    assert row["state"] == "deleted"
    assert row["cleanup_recheck"] == 1
    assert row["cleanup_after_ms"] == now + HOUR + DAY

    service.repo.clock = lambda: now + HOUR + DAY + 1
    await service.worker.cleanup()
    assert len(calls) == 2
    row = next(iter(_upload_rows(service).values()))
    assert row["state"] == "deleted"
    assert row["cleanup_recheck"] == 0
    assert row["cleanup_after_ms"] is None

    service.repo.clock = lambda: now + 30 * DAY
    await service.worker.cleanup()
    assert len(calls) == 2


async def test_first_delete_failure_retry_success_still_rechecks_once(mobile):
    client, service = mobile
    now = service.repo.clock()
    clock = [now]
    service.repo.clock = lambda: clock[0]
    key = _insert_cleanup_upload(
        service, "up_first_fail", state="bound", cleanup_after_ms=clock[0]
    )
    service.store.objects[key] = {}
    calls = _track_deletes(service)
    service.store.delete_error = True
    await service.worker.cleanup()
    assert len(calls) == 1
    row = _upload_rows(service)["up_first_fail"]
    assert row["state"] == "deleting"
    assert row["cleanup_recheck"] == 0
    assert row["delete_attempts"] == 1
    assert row["cleanup_after_ms"] == clock[0] + 60000
    assert key in service.store.objects

    clock[0] += 61000
    service.store.delete_error = False
    await service.worker.cleanup()
    assert len(calls) == 2
    assert key not in service.store.objects
    row = _upload_rows(service)["up_first_fail"]
    assert row["state"] == "deleted"
    assert row["cleanup_recheck"] == 1
    assert row["delete_attempts"] == 2
    assert row["cleanup_after_ms"] == clock[0] + DAY

    clock[0] = row["cleanup_after_ms"] + 1
    await service.worker.cleanup()
    assert len(calls) == 3
    row = _upload_rows(service)["up_first_fail"]
    assert row["state"] == "deleted"
    assert row["cleanup_recheck"] == 0
    assert row["delete_attempts"] == 3
    assert row["cleanup_after_ms"] is None

    clock[0] += 30 * DAY
    await service.worker.cleanup()
    assert len(calls) == 3


async def test_recheck_delete_failure_backs_off_then_stops(mobile):
    client, service = mobile
    now = service.repo.clock()
    clock = [now]
    service.repo.clock = lambda: clock[0]
    key = _insert_cleanup_upload(
        service,
        "up_recheck_fail",
        state="deleted",
        cleanup_after_ms=clock[0],
        cleanup_recheck=1,
    )
    service.store.objects[key] = {}
    calls = _track_deletes(service)
    service.store.delete_error = True
    await service.worker.cleanup()
    assert len(calls) == 1
    row = _upload_rows(service)["up_recheck_fail"]
    assert row["state"] == "deleting"
    assert row["cleanup_recheck"] == 1
    assert row["delete_attempts"] == 1
    assert row["cleanup_after_ms"] == clock[0] + 60000

    clock[0] += 61000
    service.store.delete_error = False
    await service.worker.cleanup()
    assert len(calls) == 2
    assert key not in service.store.objects
    row = _upload_rows(service)["up_recheck_fail"]
    assert row["state"] == "deleted"
    assert row["cleanup_recheck"] == 0
    assert row["delete_attempts"] == 2
    assert row["cleanup_after_ms"] is None

    clock[0] += 30 * DAY
    await service.worker.cleanup()
    assert len(calls) == 2


async def test_worker_restart_recovers_cleanup_phase_after_claim(mobile, settings):
    client, service = mobile
    now = service.repo.clock()
    clock = [now]
    service.repo.clock = lambda: clock[0]
    recheck_key = _insert_cleanup_upload(
        service,
        "up_claim_recheck",
        state="deleted",
        cleanup_after_ms=clock[0],
        cleanup_recheck=1,
    )
    first_key = _insert_cleanup_upload(
        service,
        "up_claim_first",
        state="bound",
        cleanup_after_ms=clock[0],
        cleanup_recheck=0,
    )
    service.store.objects[recheck_key] = {}
    service.store.objects[first_key] = {}
    claimed = service.worker.due()
    assert {row["id"] for row in claimed} == {"up_claim_recheck", "up_claim_first"}
    assert {row["id"]: row["cleanup_recheck"] for row in claimed} == {
        "up_claim_recheck": 1,
        "up_claim_first": 0,
    }
    rows = _upload_rows(service)
    assert rows["up_claim_recheck"]["state"] == "deleting"
    assert rows["up_claim_recheck"]["cleanup_recheck"] == 1
    assert rows["up_claim_first"]["state"] == "deleting"
    assert rows["up_claim_first"]["cleanup_recheck"] == 0
    assert rows["up_claim_recheck"]["cleanup_after_ms"] == clock[0] + 600000
    assert service.store.objects

    clock[0] += 600001
    restarted = MobileWorker(settings, service.repo, service.store, service.adapter)
    await restarted.cleanup()
    rows = _upload_rows(service)
    assert rows["up_claim_recheck"]["state"] == "deleted"
    assert rows["up_claim_recheck"]["cleanup_recheck"] == 0
    assert rows["up_claim_recheck"]["cleanup_after_ms"] is None
    assert rows["up_claim_first"]["state"] == "deleted"
    assert rows["up_claim_first"]["cleanup_recheck"] == 1
    assert rows["up_claim_first"]["cleanup_after_ms"] == clock[0] + DAY
    assert not service.store.objects

    clock[0] += DAY + 1
    await restarted.cleanup()
    rows = _upload_rows(service)
    assert rows["up_claim_first"]["cleanup_recheck"] == 0
    assert rows["up_claim_first"]["cleanup_after_ms"] is None


async def test_worker_restart_recovers_after_oss_delete_before_db_commit(
    mobile, settings
):
    client, service = mobile
    now = service.repo.clock()
    clock = [now]
    service.repo.clock = lambda: clock[0]
    first_key = _insert_cleanup_upload(
        service,
        "up_delete_committed_oss_first",
        state="bound",
        cleanup_after_ms=clock[0],
        cleanup_recheck=0,
    )
    recheck_key = _insert_cleanup_upload(
        service,
        "up_delete_committed_oss_recheck",
        state="deleted",
        cleanup_after_ms=clock[0],
        cleanup_recheck=1,
    )
    service.store.objects[first_key] = {}
    service.store.objects[recheck_key] = {}
    claimed = service.worker.due()
    assert {row["id"] for row in claimed} == {
        "up_delete_committed_oss_first",
        "up_delete_committed_oss_recheck",
    }
    # OSS DELETE 成功，但进程在数据库状态提交前退出。
    for row in claimed:
        await service.store.delete(row["object_key"])
    assert not service.store.objects
    rows = _upload_rows(service)
    assert rows["up_delete_committed_oss_first"]["state"] == "deleting"
    assert rows["up_delete_committed_oss_recheck"]["state"] == "deleting"

    clock[0] += 600001
    restarted = MobileWorker(settings, service.repo, service.store, service.adapter)
    await restarted.cleanup()
    rows = _upload_rows(service)
    assert rows["up_delete_committed_oss_recheck"]["state"] == "deleted"
    assert rows["up_delete_committed_oss_recheck"]["cleanup_recheck"] == 0
    assert rows["up_delete_committed_oss_recheck"]["cleanup_after_ms"] is None
    assert rows["up_delete_committed_oss_first"]["state"] == "deleted"
    assert rows["up_delete_committed_oss_first"]["cleanup_recheck"] == 1
    assert rows["up_delete_committed_oss_first"]["cleanup_after_ms"] == clock[0] + DAY

    clock[0] += DAY + 1
    await restarted.cleanup()
    rows = _upload_rows(service)
    assert rows["up_delete_committed_oss_first"]["cleanup_recheck"] == 0
    assert rows["up_delete_committed_oss_first"]["cleanup_after_ms"] is None


async def test_expire_data_keeps_uploads_with_unfinished_cleanup(mobile):
    client, service = mobile
    now = service.repo.clock()
    clock = [now]
    service.repo.clock = lambda: clock[0]
    old = now - 91 * DAY
    _insert_cleanup_upload(
        service,
        "up_old_recheck",
        state="deleted",
        cleanup_after_ms=clock[0] + DAY,
        cleanup_recheck=1,
        created_ms=old,
    )
    _insert_cleanup_upload(
        service,
        "up_old_deleting",
        state="deleting",
        cleanup_after_ms=clock[0] + 60000,
        cleanup_recheck=0,
        created_ms=old,
    )
    service.worker.expire_data()
    rows = _upload_rows(service)
    assert "up_old_recheck" in rows
    assert "up_old_deleting" in rows
    assert rows["up_old_recheck"]["cleanup_recheck"] == 1
    assert rows["up_old_recheck"]["cleanup_after_ms"] == clock[0] + DAY


async def test_expire_data_reclaims_only_fully_cleaned_unreferenced_uploads(mobile):
    client, service = mobile
    now = service.repo.clock()
    old = now - 91 * DAY
    _insert_cleanup_upload(
        service,
        "up_old_done",
        state="deleted",
        cleanup_after_ms=None,
        cleanup_recheck=0,
        created_ms=old,
    )
    _insert_cleanup_upload(
        service,
        "up_old_done_job",
        state="deleted",
        cleanup_after_ms=None,
        cleanup_recheck=0,
        created_ms=old,
    )
    with closing(service.repo.db.connect()) as c, c:
        owner = c.execute(
            "SELECT id FROM users WHERE username='alice'"
        ).fetchone()[0]
        c.execute(
            """INSERT INTO mobile_jobs(
                id,owner_id,upload_id,source_json,audio_json,options_json,
                danmaku_offset_ms,state,modules_json,warnings_json,
                created_ms,updated_ms,next_run_ms)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                "job_old_referenced",
                owner,
                "up_old_done_job",
                "{}",
                "{}",
                "{}",
                0,
                "completed",
                "{}",
                "[]",
                now,
                now,
                now,
            ),
        )
    service.worker.expire_data()
    rows = _upload_rows(service)
    assert "up_old_done" not in rows
    assert "up_old_done_job" in rows


async def test_retryable_normalizing_failure_still_schedules_upload_cleanup(mobile):
    client, service = mobile
    scheduled = False
    original = service.adapter.execute

    async def fail_normalizing_once(stage, operation_id, inputs):
        nonlocal scheduled
        if stage == "normalizing" and not scheduled:
            scheduled = True
            raise StageFailure(True)
        return await original(stage, operation_id, inputs)

    service.adapter.execute = fail_normalizing_once
    path = await create(client, service)
    assert await service.worker.run_one()  # transcribing
    assert await service.worker.run_one()  # normalizing fails retryable
    failed = (await client.get(path)).json()
    assert failed["status"] == "failed" and failed["error"]["retryable"]
    with closing(service.repo.db.connect()) as c:
        cleanup_after = c.execute("SELECT cleanup_after_ms FROM mobile_uploads").fetchone()[0]
    assert cleanup_after is not None

    now = service.repo.clock()
    service.repo.clock = lambda: now + 20 * 60_000
    await service.worker.cleanup()
    assert not service.store.objects
    assert (await client.post(path + "/retry", headers=KEY)).status_code == 202
    for _ in range(5):
        if not await service.worker.run_one():
            break
    assert (await client.get(path)).json()["status"] == "completed"


async def test_lease_loss_and_late_cancel(mobile, settings):
    client, service = mobile
    path = await create(client, service)
    worker = service.worker
    other = MobileWorker(settings, service.repo, service.store, service.adapter)
    old = worker.claim()
    assert other.claim() is None
    now = service.repo.clock()
    service.repo.clock = lambda: now + 91000
    current = other.claim()
    assert old[-1] == current[-1] and old[2] < current[2]
    worker.finish(old, {}, {"late": True}, None)
    assert (await client.post(path + "/cancel", headers=KEY)).json()[
        "status"
    ] == "cancelling"
    other.finish(current, {}, {"late": True}, None)
    assert (await client.get(path)).json()["status"] == "cancelled"
    with closing(service.repo.db.connect()) as c:
        assert not c.execute("SELECT * FROM mobile_artifacts").fetchall()


async def test_closed_until_ready(mobile):
    client, service = mobile
    service.adapter = None
    assert not (await client.get("capabilities")).json()["analysis_enabled"]
    assert (
        await client.post("uploads/audio", headers=KEY, json=SAMPLE["Declare"])
    ).status_code == 503


def test_v4_offline(settings):
    settings.mobile_oss_verified = True
    settings.mobile_oss_region = "cn-beijing"
    store = MobileOSS(settings)
    headers = SAMPLE["Grant"]["headers"]
    url = store.sign("mobile/v1/audio/random", headers, 900)
    assert url.startswith("https://") and "OSS4-HMAC-SHA256" in url
    with pytest.raises(ValueError):
        store.sign("other/key", headers, 900)


@pytest.mark.asyncio
async def test_mobile_store_rejects_objects_outside_mobile_prefix(settings):
    settings.mobile_oss_verified = True
    settings.mobile_oss_region = "cn-beijing"
    store = MobileOSS(settings)
    for key in (
        "pocket48-summarizer/report.json",
        "pocket48-clips/clip.mp4",
        "mobile/v1/other/audio.m4a",
        "mobile/v1/audio",
    ):
        with pytest.raises(ValueError):
            store.sign(key, {}, 900)
        with pytest.raises(ValueError):
            store.sign_read(key)
        with pytest.raises(ValueError):
            await store.head(key)
        with pytest.raises(ValueError):
            await store.delete(key)


@pytest.mark.asyncio
async def test_unknown_transcribing_stage_blocks_upload_cleanup(mobile, settings):
    client, service = mobile
    calls = []
    _real_adapter(service, settings, _asr_remote(httpx.ReadTimeout("timeout"), calls, settings.mobile_result_host))
    jid = await _queued_job(client, service, "a")
    await _drain(service)
    assert (await client.get("analysis-jobs/" + jid)).json()["error"]["code"] == "remote_outcome_unknown"
    now = service.repo.clock()
    service.repo.clock = lambda: now + DAY
    await service.worker.cleanup()
    # 结果未知的转写阶段必须先人工核销，期间不得删除上传对象。
    assert len(service.store.objects) == 1


async def test_actual_openapi_matches_client_contract(mobile):
    client, _ = mobile
    response = await client.get("openapi.json")
    assert response.status_code == 200
    assert response.json() == json.loads((DOCS / "mobile-v1.openapi.json").read_text())


async def test_expired_grant_reissued_and_orphan_removed(mobile):
    client, service = mobile
    now = service.repo.clock()
    first = await reserve(client)
    service.repo.clock = lambda: now + HOUR
    second = await reserve(client)
    assert first["upload_id"] == second["upload_id"]
    assert second["expires_at_ms"] > first["expires_at_ms"]
    service.store.put(second["object_key"])
    service.repo.clock = lambda: now + 3 * HOUR
    assert (
        await client.post("uploads/audio", headers=KEY, json=SAMPLE["Declare"])
    ).status_code == 410
    await service.worker.cleanup()
    assert not service.store.objects


async def test_retry_missing_audio_requires_reupload(mobile):
    client, service = mobile
    path = await create(client, service)
    service.adapter.fail = "transcribing"
    await service.worker.run_one()
    assert (await client.get(path)).json()["status"] == "failed"
    now = service.repo.clock()
    service.repo.clock = lambda: now + DAY
    await login(client)
    response = await client.post(path + "/retry", headers=KEY)
    assert response.status_code == 410
    assert response.json()["error"]["code"] == "reupload_required"


async def test_running_cancel_does_not_publish(mobile):
    client, service = mobile
    path = await create(client, service)
    service.adapter.wait = asyncio.Event()
    async with asyncio.timeout(5):
        task = asyncio.create_task(service.worker.run_one())
        try:
            while not service.adapter.calls:
                await asyncio.sleep(0.01)
            assert (await client.post(path + "/cancel", headers=KEY)).json()[
                "status"
            ] == "cancelling"
        finally:
            service.adapter.wait.set()
            await task
    assert (await client.get(path)).json()["status"] == "cancelled"
    assert not await service.worker.run_one()
    assert service.adapter.calls == ["transcribing"]


async def test_long_replay_through_api(mobile):
    client, service = mobile
    duration = 14615557
    declaration = {**SAMPLE["Declare"], "duration_ms": duration}
    response = await client.post("uploads/audio", headers=KEY, json=declaration)
    grant = response.json()
    service.store.put(grant["object_key"])
    assert (
        await client.post(f"uploads/audio/{grant['upload_id']}/complete")
    ).status_code == 200
    items = [
        {"id": str(i), "time_ms": i * 8000, "nickname": "测试", "text": "好听"}
        for i in range(1732)
    ]
    items[-1]["time_ms"] = 14624790
    payload = {
        **SAMPLE["Create"],
        "upload_id": grant["upload_id"],
        "audio": {
            **SAMPLE["Create"]["audio"],
            "duration_ms": duration,
            "audio_offset_ms": 0,
        },
        "source": {**SAMPLE["Create"]["source"], "duration_ms": duration},
        "danmaku": {"mode": "inline", "offset_ms": 0, "items": items},
    }
    response = await client.post("analysis-jobs", headers=KEY, json=payload)
    assert response.status_code == 202
    job = response.json()
    assert job["warnings"] == ["danmaku_outside:1"]
    mapped = service.worker.inputs(job["job_id"], "highlighting")["danmaku"]
    assert len(mapped) == 1731
    assert mapped[1]["video_ms"] == 8000
    assert (
        await client.post(
            "analysis-jobs",
            headers={**KEY, "Content-Type": "application/json"},
            content=b" " * (262144 + 1),
        )
    ).status_code == 413


async def test_default_disabled_and_local_rejected(settings, repository):
    settings.mobile_api_enabled = False
    app = create_app(settings, ApplicationServices(repository=repository))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=BASE
    ) as client:
        assert (await client.get("capabilities")).status_code == 404
    with pytest.raises(ValueError, match="AUTH_REQUIRED"):
        type(settings)(_env_file=None, auth_required=False, mobile_api_enabled=True)


async def test_safe_retry_budget_and_retention(mobile):
    client, service = mobile
    path = await create(client, service)
    now = service.repo.clock()
    service.repo.clock = lambda: now
    original = service.adapter.execute

    async def temporary_failure(stage, operation_id, inputs):
        raise StageFailure(True, safe_to_repeat=True)

    service.adapter.execute = temporary_failure
    assert await service.worker.run_one()
    failed = (await client.get(path)).json()
    assert failed["status"] == "failed" and failed["error"]["retryable"]
    assert not await service.worker.run_one()
    service.adapter.execute = original
    assert (await client.post(path + "/retry", headers=KEY)).status_code == 202
    for _ in range(6):
        if not await service.worker.run_one():
            break
    assert (await client.get(path)).json()["status"] == "completed"
    now += 31 * DAY
    await service.worker.cleanup()
    with closing(service.repo.db.connect()) as c:
        assert not c.execute("SELECT * FROM mobile_artifacts").fetchall()
        assert not c.execute("SELECT * FROM mobile_danmaku").fetchall()
        assert c.execute("SELECT count(*) FROM mobile_results").fetchone()[0] == 2
    now += 60 * DAY
    await service.worker.cleanup()
    with closing(service.repo.db.connect()) as c:
        assert not c.execute("SELECT * FROM mobile_results").fetchall()


async def test_background_worker_starts_and_stops(mobile):
    client, service = mobile
    path = await create(client, service)
    await service.worker.start()
    tasks = list(service.worker.tasks)
    try:
        async with asyncio.timeout(5):
            while (await client.get(path)).json()["status"] != "completed":
                await asyncio.sleep(0.025)
    finally:
        await service.worker.stop()
    assert all(t.done() for t in tasks)


@pytest.fixture
async def upload_only(settings, repository):
    settings.mobile_api_enabled = True
    settings.mobile_upload_only_enabled = True
    settings.auth_required = True
    auth = AuthRepository(repository.database)
    for name in ("alice", "bob"):
        auth.create_user(name, name, hash_password(PASSWORD), is_admin=name == "bob")
    service = MobileService(settings, repository.database, Store())
    app = create_app(
        settings, ApplicationServices(repository=repository, mobile=service)
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=BASE
    ) as client:
        await login(client)
        yield client, service


async def test_upload_only_verifies_without_job(upload_only):
    client, service = upload_only
    caps = (await client.get("capabilities")).json()
    assert (
        caps["upload_enabled"]
        and not caps["analysis_enabled"]
        and not caps["highlights_enabled"]
    )
    assert caps["features"] == []
    assert caps["profiles"][0]["sample_rates_hz"] == [44100, 48000]
    assert service.worker.adapter is None
    assert not await service.worker.run_one()
    now = service.repo.clock()
    service.repo.clock = lambda: now
    payload = await verified(client, service)
    path = f"uploads/audio/{payload['upload_id']}"
    receipt = (await client.post(path + "/complete")).json()
    assert receipt["bind_until_ms"] == now + DAY
    assert service.store.heads == 1
    response = await client.post("analysis-jobs", headers=KEY, json=payload)
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "worker_unavailable"
    with closing(service.repo.db.connect()) as c:
        assert c.execute("SELECT count(*) FROM mobile_jobs").fetchone()[0] == 0
    # An adapter can come online before the reservation expires.
    service.adapter = Adapter()
    response = await client.post("analysis-jobs", headers=KEY, json=payload)
    assert response.status_code == 202
    assert (await client.post(path + "/complete")).json()["bind_until_ms"] is None
    assert (await client.delete(path)).status_code == 409


async def test_recheck_profile_before_binding(upload_only):
    client, service = upload_only
    invalid = {**SAMPLE["Declare"], "sample_rate_hz": 22050}
    assert (
        await client.post("uploads/audio", headers=KEY, json=invalid)
    ).status_code == 422
    declaration = {**SAMPLE["Declare"], "sample_rate_hz": 48000}
    grant = (await client.post("uploads/audio", headers=KEY, json=declaration)).json()
    service.store.put(grant["object_key"])
    path = f"uploads/audio/{grant['upload_id']}"
    assert (await client.post(path + "/complete")).status_code == 200
    service.adapter = Adapter()
    payload = {**SAMPLE["Create"], "upload_id": grant["upload_id"]}
    response = await client.post("analysis-jobs", headers=KEY, json=payload)
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "unsupported_audio"
    assert (await client.delete(path)).status_code == 204


async def test_discard_wins_against_late_head(upload_only):
    client, service = upload_only
    grant = await reserve(client)
    service.store.put(grant["object_key"])
    path = f"uploads/audio/{grant['upload_id']}"
    token = client.headers["Authorization"]
    await login(client, "bob")
    assert (await client.delete(path)).status_code == 404
    client.headers["Authorization"] = token
    started = asyncio.Event()
    resume = asyncio.Event()
    head = service.store.head

    async def delayed(key):
        headers = await head(key)
        started.set()
        await resume.wait()
        return headers

    service.store.head = delayed
    async with asyncio.timeout(5):
        task = asyncio.create_task(client.post(path + "/complete"))
        try:
            await started.wait()
            for _ in range(2):
                assert (await client.delete(path)).status_code == 204
        finally:
            resume.set()
            response = await task
    assert response.status_code == 410
    assert (
        await client.post("uploads/audio", headers=KEY, json=SAMPLE["Declare"])
    ).status_code == 410
    await service.worker.cleanup()
    assert service.store.objects
    now = service.repo.clock()
    service.repo.clock = lambda: now + HOUR
    await service.worker.cleanup()
    assert not service.store.objects


async def test_upload_only_requires_store(settings, repository):
    settings.mobile_upload_only_enabled = True
    settings.mobile_oss_verified = False
    caps = MobileService(settings, repository.database).capabilities()
    assert not caps.upload_enabled and not caps.profiles


@pytest.mark.parametrize(
    "mode",
    [
        "retry",
        "silent",
        "bad_url",
        "unknown",
        "poll",
        "bad_time",
        "tree",
        "cancel_remote",
    ],
)
async def test_real_mobile_analysis_with_mock_http(mobile, settings, mode):
    from pocket48_summarizer.mobile.analysis import MobileAnalysis

    client, service = mobile
    service.store.sign_read = lambda key: (
        "https://media.example.invalid/test?signature=secret"
    )
    adapter = MobileAnalysis(settings, service.store)
    service.adapter = service.worker.adapter = adapter
    calls = []

    def remote(request):
        calls.append(request.url.path)
        if request.url.path.endswith("/transcription"):
            if mode == "unknown":
                raise httpx.ReadTimeout("timeout")
            return httpx.Response(
                200, json={"output": {"task_id": "remote1", "task_status": "PENDING"}}
            )
        if request.url.path.endswith("/remote1"):
            if mode == "cancel_remote" and len(calls) == 2:
                return httpx.Response(
                    200,
                    json={"output": {"task_id": "remote1", "task_status": "RUNNING"}},
                )
            if mode == "poll" and len(calls) == 2:
                return httpx.Response(503)
            host = "bad.invalid" if mode == "bad_url" else settings.mobile_result_host
            return httpx.Response(
                200,
                json={
                    "output": {
                        "task_id": "remote1",
                        "task_status": "SUCCEEDED",
                        "results": [
                            {
                                "subtask_status": "SUCCEEDED",
                                "transcription_url": f"https://{host}/result",
                            }
                        ],
                    }
                },
            )
        if request.url.path == "/result":
            assert "authorization" not in request.headers
            return httpx.Response(
                200,
                json={
                    "transcripts": [
                        {
                            "channel_id": 0,
                            "sentences": []
                            if mode == "silent"
                            else [
                                {
                                    "begin_time": 100 + i * 1000,
                                    "end_time": 0
                                    if mode == "bad_time"
                                    else 500 + i * 1000,
                                    "text": "示例",
                                }
                                for i in range(750 if mode == "tree" else 1)
                            ],
                        }
                    ]
                },
            )
        assert request.url.path.endswith("/chat/completions")
        offered = json.loads(json.loads(request.content)["messages"][1]["content"])
        ref = "invalid" if mode == "retry" and len(calls) == 4 else offered[0]["id"]
        data = {
            "overview": "概述",
            "chapters": [{"title": "介绍", "description": "示例", "evidence": [ref]}],
        }
        return httpx.Response(
            200,
            json={
                "choices": [
                    {"finish_reason": "stop", "message": {"content": json.dumps(data)}}
                ],
                "usage": {
                    "prompt_tokens": 300,
                    "completion_tokens": 50,
                    "total_tokens": 350,
                },
            },
        )

    adapter.transport = httpx.MockTransport(remote)
    data = await verified(client, service)
    data["options"] = {"language": "zh", "highlights": False}
    job = await client.post("analysis-jobs", headers=KEY, json=data)
    path = "analysis-jobs/" + job.json()["job_id"]

    async def state():
        return (await client.get(path)).json()

    if mode == "cancel_remote":
        task = asyncio.create_task(service.worker.run_one())
        async with asyncio.timeout(10):
            while len(calls) < 2:
                await asyncio.sleep(0.01)
            await client.post(path + "/cancel", headers=KEY)
            await task
        assert (await state())["status"] == "cancelled"
        assert not await service.worker.run_one()
        assert sum(x.endswith("/transcription") for x in calls) == 1
        assert not any(x.endswith("/chat/completions") for x in calls)
        return
    await service.worker.run_one()
    if mode in ("unknown", "bad_url"):
        assert (await state())["error"]["code"] == (
            "remote_outcome_unknown" if mode == "unknown" else "invalid_result_url"
        )
        return
    if mode == "poll":
        assert (await client.post(path + "/retry", headers=KEY)).status_code == 202
        await service.worker.run_one()
    assert await service.worker.run_one(), await state()
    if mode == "bad_time":
        assert (await state())["error"]["code"] == "mapping_invalid"
        return
    assert await service.worker.run_one()
    if mode == "retry":
        status = await state()
        assert status["status"] == "partial_failed"
        assert status["error"]["code"] == "summary_invalid"
        assert not status["error"]["retryable"]
        assert (await client.post(path + "/retry", headers=KEY)).status_code == 409
        assert sum(x.endswith("/chat/completions") for x in calls) == 1
        return
    status = await state()
    assert status["status"] == "completed", status
    result = (await client.get(path + "/result")).json()
    assert sum(x.endswith("/transcription") for x in calls) == 1
    if mode == "tree":
        assert sum(x.endswith("/chat/completions") for x in calls) > 3
    if mode == "silent":
        assert status["modules"]["summary"] == "skipped" and len(calls) == 3
    else:
        assert result["summary"]["chapters"][0]["start_ms"] == 1100


@pytest.mark.parametrize(
    "scenario",
    [
        "rank",
        "empty",
        "silent",
        "bad",
        "unknown",
        "late",
        "limited",
        "repair",
        "unavailable",
        "deadline",
    ],
)
async def test_highlight_pipeline(mobile, settings, scenario):
    from pocket48_summarizer.mobile.analysis import MobileAnalysis

    client, service = mobile
    settings.mobile_highlights_enabled = True
    if scenario == "deadline":
        settings.mobile_highlight_timeout_seconds = 0.05
    settings.mobile_highlight_reanalysis_enabled = True
    service.store.sign_read = lambda _: "https://media.example.invalid/test"
    adapter = MobileAnalysis(settings, service.store)
    service.adapter = service.worker.adapter = adapter
    calls = []

    async def remote(request):
        path = request.url.path
        calls.append(path)
        if path.endswith("/transcription"):
            return httpx.Response(
                200, json={"output": {"task_id": "remote", "task_status": "PENDING"}}
            )
        if path.endswith("/remote"):
            return httpx.Response(
                200,
                json={
                    "output": {
                        "task_id": "remote",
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
                            "sentences": []
                            if scenario == "silent"
                            else [
                                {
                                    "begin_time": 1000,
                                    "end_time": 14000,
                                    "text": "我来回答一下大家的问题。",
                                }
                            ],
                        }
                    ]
                },
            )
        messages = json.loads(request.content)["messages"]
        row = json.loads(messages[1]["content"])[0]
        if "main" in row:
            assert "nickname" not in messages[1]["content"]
            assert row["id"] == 1
            if len(calls) == 6:
                if scenario == "repair":
                    assert "上次字段不符合要求" in messages[0]["content"]
                if scenario == "bad":
                    assert "上次引用越界" in messages[0]["content"]
                if scenario == "limited":
                    assert "上次" not in messages[0]["content"]
            if scenario == "limited" and len(calls) == 5:
                return httpx.Response(429, json={})
            if scenario == "unavailable":
                return httpx.Response(503, json={})
            if scenario == "repair" and len(calls) == 5:
                return httpx.Response(
                    200, json={"choices": [{"message": {"content": "{}"}}]}
                )
            if scenario == "deadline":
                await asyncio.sleep(1)
            if scenario == "unknown":
                raise httpx.ReadTimeout("timeout")
            event = {
                "title": "问答",
                "category": "interaction",
                "reason": "回答问题",
                "refs": [999 if scenario == "bad" else 1],
                "has_setup": True,
                "has_outcome": True,
                "interest": 3,
            }
            answer = {"events": [] if scenario == "empty" else [event]}
        else:
            answer = {
                "overview": "概述",
                "chapters": [
                    {"title": "问答", "description": "内容", "evidence": [row["id"]]}
                ],
            }
        return httpx.Response(
            200,
            headers={"x-request-id": "provider_123"},
            json={
                "usage": {
                    "prompt_tokens": 60,
                    "completion_tokens": 21,
                    "total_tokens": 81,
                },
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"content": json.dumps(answer)},
                    }
                ],
            },
        )

    adapter.transport = httpx.MockTransport(remote)
    assert (
        "highlight_reanalysis" in (await client.get("capabilities")).json()["features"]
    )
    data = await verified(client, service)
    data["options"] = {"language": "zh", "highlights": scenario != "late"}
    response = await client.post("analysis-jobs", json=data, headers=KEY)
    path = "analysis-jobs/" + response.json()["job_id"]
    for _ in range(3):
        assert await service.worker.run_one()

    async def result():
        return (await client.get(path + "/result")).json()

    req = {
        "base_result_version": 1,
        "preferences": {"prefer": ["interaction"]},
        "danmaku": {"mode": "none"},
    }

    async def rerank(payload, key="run"):
        return await client.post(
            path + "/highlight-runs", json=payload, headers={"Idempotency-Key": key}
        )

    if scenario == "silent":
        assert (await result())["modules"]["highlights"] == "skipped"
        assert not await service.worker.run_one()
        assert len(calls) == 3
        return
    if scenario == "late":
        assert (await rerank(req)).status_code == 409
        req["allow_paid_scan"] = True
        assert (await rerank(req)).status_code == 202
    assert await service.worker.run_one()
    status = (await client.get(path)).json()
    snapshot = await result()
    assert snapshot["summary"]["overview"] == "概述"
    if scenario in (
        "bad",
        "unknown",
        "unavailable",
        "deadline",
        "limited",
        "repair",
    ):
        assert status["status"] == "partial_failed"
        assert status["error"]["code"] == (
            "highlight_rate_limited"
            if scenario == "limited"
            else "highlight_invalid"
            if scenario in ("bad", "repair")
            else "highlight_outcome_unknown"
        )
        assert len(calls) == 5
        assert "no_candidates" not in snapshot["warnings"]
        assert not status["error"]["retryable"]
        assert (await client.post(path + "/retry", headers=KEY)).status_code == 409
        with closing(service.repo.db.connect()) as db:
            observed = [
                tuple(row)
                for row in db.execute(
                    "SELECT http_status,provider_request_id,failure_code FROM mobile_highlight_diagnostics"
                )
            ]
        assert len(observed) == 1
        if scenario == "bad":
            assert observed == [(200, "provider_123", "reference_outside_block")]
        elif scenario == "unavailable":
            assert observed == [(503, None, "http_error")]
        elif scenario == "limited":
            assert observed == [(429, None, "http_error")]
        elif scenario in ("unknown", "deadline"):
            assert observed == [(None, None, "timeout")]
        return
    assert status["status"] == "completed", status
    assert snapshot["result_version"] == 2
    if scenario == "empty":
        assert (
            not snapshot["highlights"] and "no_semantic_events" in snapshot["warnings"]
        )
        return
    pick = snapshot["highlights"][0]
    assert pick["evidence_segment_ids"] == ["s0"]
    assert (pick["start_ms"], pick["end_ms"]) == (2000, 15000)
    if scenario == "late":
        assert not pick["evidence_danmaku_ids"]
        return
    assert pick["evidence_danmaku_ids"] == ["d1"]
    req["base_result_version"] = 2
    assert (await rerank(req)).status_code == 202
    assert (await rerank(req)).status_code == 200
    assert (await rerank({**req, "preferences": {}})).status_code == 409
    assert await result() == snapshot
    assert await service.worker.run_one()
    updated = await result()
    assert updated["result_version"] == 3
    assert updated["highlights"][0]["id"] == pick["id"]
    assert updated["highlights"][0]["score"] > pick["score"]
    assert not updated["highlights"][0]["evidence_danmaku_ids"]
    assert (await rerank(req, "stale")).status_code == 409
    expected = 5
    assert len(calls) == expected
    if scenario != "rank":
        return
    with closing(service.repo.db.connect()) as db:
        assert (
            json.loads(
                db.execute("SELECT usage_json FROM mobile_highlight_calls").fetchone()[
                    0
                ]
            )["total_tokens"]
            == 81
        )
    req["base_result_version"] = 3
    req["danmaku"] = {
        "mode": "inline",
        "offset_ms": -1000,
        "items": [{"id": "new", "time_ms": 10000, "nickname": "a", "text": "好听"}],
    }
    assert (await rerank(req, "replace")).status_code == 202
    assert await service.worker.run_one()
    latest = await result()
    assert latest["highlights"][0]["evidence_danmaku_ids"] == ["new"]
    assert len(calls) == expected
    req["base_result_version"] = 4
    req["danmaku"] = {"mode": "reuse"}
    assert (await rerank(req, "same_rank")).status_code == 200
    assert not await service.worker.run_one()
    assert (
        "highlight_review_budget"
        in (await client.get("capabilities")).json()["features"]
    )
    req["preferences"]["review_budget"] = "compact"
    assert (await rerank(req, "same_rank")).status_code == 409
    assert (await rerank(req, "compact")).status_code == 202
    assert await service.worker.run_one()
    latest = await result()
    assert latest["result_version"] == 5 and len(calls) == expected
    req["base_result_version"] = 5
    assert (await rerank(req, "compact-again")).status_code == 200
    assert not await service.worker.run_one()
    await login(client, "bob")
    assert (await rerank(req, "other")).status_code == 404
    await login(client)
    req["preferences"] = {}
    assert (await rerank(req, "cancel_me")).status_code == 202
    await client.post(path + "/cancel", headers=KEY)
    assert (await client.get(path)).json()["status"] == "cancelled"
    assert await result() == latest
    assert not await service.worker.run_one()
    assert len(calls) == expected


# G2 transport fault injection: upload-only mode, mock OSS, no job and no ASR.
def _job_count(service):
    with closing(service.repo.db.connect()) as c:
        return c.execute("SELECT count(*) FROM mobile_jobs").fetchone()[0]


def _upload_state(service, upload_id):
    with closing(service.repo.db.connect()) as c:
        return c.execute(
            "SELECT state FROM mobile_uploads WHERE id=?", (upload_id,)
        ).fetchone()[0]


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("content-md5", "BBBBBBBBBBBBBBBBBBBBBB=="),
        ("x-oss-meta-sha256", "0" * 64),
        ("content-type", "audio/wav"),
        ("x-oss-meta-upload-id", "up_other"),
    ],
)
async def test_g2_object_mismatch_is_rejected_without_job(upload_only, field, value):
    client, service = upload_only
    grant = await reserve(client)
    key = grant["object_key"]
    service.store.put(key)
    service.store.objects[key][field] = value
    path = f"uploads/audio/{grant['upload_id']}/complete"
    response = await client.post(path)
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "object_mismatch"
    assert _upload_state(service, grant["upload_id"]) == "rejected"
    # Replaying a rejected upload never verifies it and never reaches OSS again.
    heads = service.store.heads
    assert (await client.post(path)).status_code == 410
    assert service.store.heads == heads
    assert _job_count(service) == 0
    assert service.worker.adapter is None


async def test_g2_size_mismatch_is_rejected(upload_only):
    client, service = upload_only
    grant = await reserve(client)
    service.store.put(grant["object_key"], size=1)
    response = await client.post(f"uploads/audio/{grant['upload_id']}/complete")
    assert response.status_code == 422
    assert _upload_state(service, grant["upload_id"]) == "rejected"
    assert _job_count(service) == 0


async def test_g2_missing_object_and_oss_outage_are_retryable(upload_only):
    client, service = upload_only
    grant = await reserve(client)
    path = f"uploads/audio/{grant['upload_id']}/complete"
    missing = await client.post(path)
    assert missing.status_code == 409
    assert missing.json()["error"]["code"] == "upload_missing"
    assert missing.json()["error"]["retryable"] is True
    real_head = service.store.head

    async def broken(key):
        raise OSError("network down")

    service.store.head = broken
    outage = await client.post(path)
    assert outage.status_code == 503
    assert outage.json()["error"]["retryable"] is True
    assert "network down" not in outage.text
    assert _upload_state(service, grant["upload_id"]) == "issued"
    service.store.head = real_head
    service.store.put(grant["object_key"])
    assert (await client.post(path)).status_code == 200
    assert _upload_state(service, grant["upload_id"]) == "verified"
    assert _job_count(service) == 0


async def test_g2_complete_replay_is_idempotent_and_reads_oss_once(upload_only):
    client, service = upload_only
    grant = await reserve(client)
    service.store.put(grant["object_key"])
    path = f"uploads/audio/{grant['upload_id']}/complete"
    first = (await client.post(path)).json()
    second = (await client.post(path)).json()
    assert first == second
    assert service.store.heads == 1
    assert _job_count(service) == 0


async def test_g2_cancel_before_put_cleans_up_and_blocks_complete(upload_only):
    client, service = upload_only
    grant = await reserve(client)
    path = f"uploads/audio/{grant['upload_id']}"
    assert (await client.delete(path)).status_code == 204
    service.store.put(grant["object_key"])
    late = await client.post(path + "/complete")
    assert late.status_code in (404, 410)
    assert _job_count(service) == 0


# ---- #51: definite ASR refusal must not freeze the queue; unknown stays fail-closed ----


async def _queued_job(client, service, key):
    grant = await client.post(
        "uploads/audio", headers={"Idempotency-Key": "up-" + key}, json=SAMPLE["Declare"]
    )
    assert grant.status_code == 200, grant.text
    grant = grant.json()
    service.store.put(grant["object_key"])
    assert (await client.post(f"uploads/audio/{grant['upload_id']}/complete")).status_code == 200
    data = {**SAMPLE["Create"], "upload_id": grant["upload_id"]}
    data["options"] = {"language": "zh", "highlights": False}
    created = await client.post("analysis-jobs", headers={"Idempotency-Key": "job-" + key}, json=data)
    assert created.status_code == 202, created.text
    return created.json()["job_id"]


def _stage_rows(service, jid):
    with closing(service.repo.db.connect()) as c:
        return c.execute(
            "SELECT attempt,submit_state,remote_id,error_code FROM mobile_stages "
            "WHERE job_id=? AND stage='transcribing' ORDER BY attempt",
            (jid,),
        ).fetchall()


def _asr_remote(first_response, calls, result_host="dashscope-result-bj.oss-cn-beijing.aliyuncs.com"):
    """First /transcription call returns first_response (or raises); later ones succeed."""

    def remote(request):
        path = request.url.path
        calls.append(path)
        if path.endswith("/transcription"):
            if sum(p.endswith("/transcription") for p in calls) == 1:
                if isinstance(first_response, Exception):
                    raise first_response
                return first_response
            return httpx.Response(200, json={"output": {"task_id": "remote2", "task_status": "PENDING"}})
        if path.endswith("/remote2"):
            return httpx.Response(
                200,
                json={"output": {"task_id": "remote2", "task_status": "SUCCEEDED", "results": [
                    {"subtask_status": "SUCCEEDED", "transcription_url": f"https://{result_host}/result"}]}},
            )
        if path == "/result":
            return httpx.Response(200, json={"transcripts": [{"channel_id": 0, "sentences": [
                {"begin_time": 100, "end_time": 500, "text": "示例"}]}]})
        assert path.endswith("/chat/completions")
        offered = json.loads(json.loads(request.content)["messages"][1]["content"])
        data = {"overview": "概述", "chapters": [{"title": "介绍", "description": "示例", "evidence": [offered[0]["id"]]}]}
        return httpx.Response(200, json={
            "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(data)}}],
            "usage": {"prompt_tokens": 120, "completion_tokens": 30, "total_tokens": 150},
        })

    return remote


def _real_adapter(service, settings, remote):
    from pocket48_summarizer.mobile.analysis import MobileAnalysis

    service.store.sign_read = lambda key: "https://media.example.invalid/test?signature=secret"
    adapter = MobileAnalysis(settings, service.store)
    adapter.transport = httpx.MockTransport(remote)
    service.adapter = service.worker.adapter = adapter
    return adapter


async def _drain(service, limit=12):
    for _ in range(limit):
        if not await service.worker.run_one():
            break


QUOTA = httpx.Response(
    403,
    json={"request_id": "req-g3", "code": "AllocationQuota.FreeTierOnly", "message": "Free quota exhausted."},
)


async def test_definite_asr_refusal_fails_job_and_next_queued_job_runs(mobile, settings):
    client, service = mobile
    calls = []
    _real_adapter(service, settings, _asr_remote(QUOTA, calls, settings.mobile_result_host))
    first = await _queued_job(client, service, "a")
    second = await _queued_job(client, service, "b")
    await _drain(service)
    one = (await client.get("analysis-jobs/" + first)).json()
    two = (await client.get("analysis-jobs/" + second)).json()
    assert one["status"] == "failed" and one["error"]["code"] == "asr_submit_rejected"
    assert one["error"]["retryable"] is False
    assert "Free quota exhausted" not in json.dumps(one)
    rows = _stage_rows(service, first)
    assert [(r["submit_state"], r["remote_id"], r["error_code"]) for r in rows] == [
        ("failed", None, "rejected:403:AllocationQuota.FreeTierOnly")
    ]
    assert two["status"] == "completed", two
    with closing(service.repo.db.connect()) as c:
        spent = [json.loads(r[0]) for r in c.execute(
            "SELECT usage_json FROM mobile_summary_nodes WHERE job_id=?", (second,))]
    assert spent == [{"prompt_tokens": 120, "completion_tokens": 30, "total_tokens": 150}]
    # Exactly one submission per job; the refused one was never resubmitted.
    assert sum(p.endswith("/transcription") for p in calls) == 2
    with closing(service.repo.db.connect()) as c:
        cleanup = c.execute(
            "SELECT cleanup_after_ms FROM mobile_uploads u JOIN mobile_jobs j ON j.upload_id=u.id WHERE j.id=?",
            (first,),
        ).fetchone()[0]
    assert cleanup is not None


@pytest.mark.parametrize(
    "first",
    [
        httpx.ConnectError("[Errno -2] Name or service not known"),
        httpx.ConnectTimeout("connect timeout"),
    ],
    ids=["dns", "connect-timeout"],
)
async def test_asr_request_definitely_not_sent_fails_job_releases_queue_and_settles_budget(
    mobile, settings, first
):
    client, service = mobile
    calls = []
    _real_adapter(service, settings, _asr_remote(first, calls, settings.mobile_result_host))
    first_job = await _queued_job(client, service, "a")
    second_job = await _queued_job(client, service, "b")
    await _drain(service)

    one = (await client.get("analysis-jobs/" + first_job)).json()
    two = (await client.get("analysis-jobs/" + second_job)).json()
    assert one["status"] == "failed" and one["error"]["code"] == "asr_submit_rejected"
    assert one["error"]["retryable"] is False
    assert [(r["submit_state"], r["remote_id"], r["error_code"]) for r in _stage_rows(service, first_job)] == [
        ("failed", None, "rejected:not_sent")
    ]
    assert two["status"] == "completed", two
    # Job A used one submission attempt; job B used one; job A was never resubmitted.
    assert sum(p.endswith("/transcription") for p in calls) == 2
    snap = budget.snapshot(service.repo.db)
    asr_a = next(
        c
        for c in snap["calls"]
        if first_job in c["call_key"] and c["stage"] == "asr"
    )
    assert asr_a["state"] == "settled" and asr_a["actual_micros"] == 0
    assert snap["ledger"]["reserved_micros"] == 0
    assert snap["ledger"]["unknown_micros"] == 0
    assert snap["ledger"]["spent_micros"] > 0

    await service.worker.stop()
    await service.worker.start()
    try:
        await asyncio.sleep(0.05)
    finally:
        await service.worker.stop()
    assert sum(p.endswith("/transcription") for p in calls) == 2
    assert (await client.get("analysis-jobs/" + first_job)).json()["error"]["code"] == "asr_submit_rejected"
    assert (await client.get("analysis-jobs/" + second_job)).json()["status"] == "completed"


@pytest.mark.parametrize(
    "status,code,audit",
    [
        (400, "InvalidParameter", "rejected:400:InvalidParameter"),
        (401, "InvalidApiKey", "rejected:401:InvalidApiKey"),
        (403, "AccessDenied", "rejected:403:AccessDenied"),
        (403, "AccessDenied.Unpurchased", "rejected:403:AccessDenied.Unpurchased"),
        (404, "ModelNotFound", "rejected:404:ModelNotFound"),
    ],
)
async def test_allowlisted_asr_refusals_fail_closed_and_survive_worker_restart(
    mobile, settings, status, code, audit
):
    client, service = mobile
    calls = []
    refusal = httpx.Response(
        status, json={"request_id": "req-51", "code": code, "message": "rejected"}
    )
    _real_adapter(service, settings, _asr_remote(refusal, calls, settings.mobile_result_host))
    first = await _queued_job(client, service, "a")
    second = await _queued_job(client, service, "b")

    # 第一个任务被明确拒绝后立即失败；重启 Worker 后不得重投，后续排队任务继续执行。
    assert await service.worker.run_one()
    one = (await client.get("analysis-jobs/" + first)).json()
    assert one["status"] == "failed" and one["error"]["code"] == "asr_submit_rejected"
    assert one["error"]["retryable"] is False
    assert [(r["submit_state"], r["remote_id"], r["error_code"]) for r in _stage_rows(service, first)] == [
        ("failed", None, audit)
    ]
    with closing(service.repo.db.connect()) as c:
        ledger = c.execute(
            "SELECT state, actual_micros FROM mobile_budget_calls WHERE job_id=? AND stage='asr'",
            (first,),
        ).fetchall()
    assert [tuple(r) for r in ledger] == [("settled", 0)]

    await service.worker.stop()
    await service.worker.start()
    try:
        async with asyncio.timeout(5):
            while (await client.get("analysis-jobs/" + second)).json()["status"] != "completed":
                await asyncio.sleep(0.025)
    finally:
        await service.worker.stop()
    assert (await client.get("analysis-jobs/" + first)).json()["error"]["code"] == "asr_submit_rejected"
    assert sum(p.endswith("/transcription") for p in calls) == 2


@pytest.mark.parametrize(
    "first",
    [
        httpx.ReadTimeout("timeout"),
        httpx.RemoteProtocolError("disconnect"),
        httpx.WriteError("write failed"),
        httpx.Response(500, json={"code": "InternalError", "message": "x"}),
        httpx.Response(503, text="unavailable"),
        httpx.Response(429, json={"code": "Throttling", "message": "x"}),
        httpx.Response(403, json={"code": "SomeUnlistedPolicy", "message": "x"}),
        httpx.Response(400, text="not json"),
        httpx.Response(403, json={"code": "AllocationQuota.FreeTierOnly", "output": {"task_id": "late1"}}),
        httpx.Response(200, json={"output": {}}),
    ],
    ids=["timeout", "disconnect", "write-error", "500", "503-text", "429", "403-unlisted", "400-nonjson", "403-with-task-id", "200-no-task-id"],
)
async def test_uncertain_asr_outcomes_stay_unknown_block_queue_and_never_resubmit(mobile, settings, first):
    client, service = mobile
    calls = []
    _real_adapter(service, settings, _asr_remote(first, calls, settings.mobile_result_host))
    blocked = await _queued_job(client, service, "a")
    waiting = await _queued_job(client, service, "b")
    await _drain(service)
    assert (await client.get("analysis-jobs/" + blocked)).json()["error"]["code"] == "remote_outcome_unknown"
    assert [r["submit_state"] for r in _stage_rows(service, blocked)] == ["unknown"]
    # Fail closed: the next job is not claimed and nothing is resubmitted, also after restart.
    assert (await client.get("analysis-jobs/" + waiting)).json()["status"] == "queued"
    await service.worker.stop()
    await service.worker.start()
    await _drain(service)
    await service.worker.stop()
    assert (await client.get("analysis-jobs/" + waiting)).json()["status"] == "queued"
    assert sum(p.endswith("/transcription") for p in calls) == 1


async def test_manual_reconcile_needs_exact_target_and_evidence_and_is_audited(mobile, settings):
    from pocket48_summarizer.mobile.reconcile import (
        Evidence,
        ReconcileRefused,
        reconcile_rejected_submission,
    )

    client, service = mobile
    calls = []
    _real_adapter(service, settings, _asr_remote(httpx.ReadTimeout("t"), calls, settings.mobile_result_host))
    blocked = await _queued_job(client, service, "a")
    waiting = await _queued_job(client, service, "b")
    await _drain(service)
    db = service.repo.db
    good = Evidence("req-g3", 403, "AllocationQuota.FreeTierOnly", "console shows refusal", "tester")
    for bad, target in (
        (Evidence("", 403, "X", "n", "op"), (blocked, 1)),
        (Evidence("req", 500, "X", "n", "op"), (blocked, 1)),
        (Evidence("req", 403, "", "n", "op"), (blocked, 1)),
        # 泛 4xx 或未列入文档允许清单的供应商 code 不得用于人工核销。
        (Evidence("req", 403, "SomeUnlistedPolicy", "n", "op"), (blocked, 1)),
        (Evidence("req", 403, "Arrearage", "n", "op"), (blocked, 1)),
        (Evidence("req", 429, "Throttling", "n", "op"), (blocked, 1)),
        (Evidence("req", 400, "InvalidParameter.Unknown", "n", "op"), (blocked, 1)),
        (good, (blocked, 2)),
        (good, (waiting, 1)),
    ):
        with pytest.raises(ReconcileRefused):
            reconcile_rejected_submission(db, target[0], "transcribing", target[1], bad, 1)
    assert [r["submit_state"] for r in _stage_rows(service, blocked)] == ["unknown"]
    reconcile_rejected_submission(db, blocked, "transcribing", 1, good, 1)
    with pytest.raises(ReconcileRefused):
        reconcile_rejected_submission(db, blocked, "transcribing", 1, good, 2)
    with closing(db.connect()) as c:
        audit = c.execute("SELECT job_id,attempt,previous_state,new_state,provider_code,operator FROM mobile_reconciliations").fetchall()
        assert [tuple(r) for r in audit] == [(blocked, 1, "unknown", "failed", "AllocationQuota.FreeTierOnly", "tester")]
        with pytest.raises(sqlite3.IntegrityError):
            c.execute("DELETE FROM mobile_reconciliations")
    await _drain(service)
    assert (await client.get("analysis-jobs/" + waiting)).json()["status"] == "completed"
    assert sum(p.endswith("/transcription") for p in calls) == 2


async def test_p1_joint_regression_isolation_idempotency_refusal_unknown_and_account_switch(
    mobile, settings
):
    """联合回归（Mock OSS/ASR/LLM，零真实云调用）：登录→能力查询→上传→创建→超时重放→拒绝→恢复→重启→隔离。"""
    client, service = mobile
    assert (await client.get("capabilities")).status_code == 200

    async def upload_and_declare(suffix: str):
        declared = await client.post(
            "uploads/audio", headers={"Idempotency-Key": f"joint-up-{suffix}"}, json=SAMPLE["Declare"]
        )
        assert declared.status_code == 200, declared.text
        grant = declared.json()
        service.store.put(grant["object_key"])
        assert (
            await client.post(f"uploads/audio/{grant['upload_id']}/complete")
        ).status_code == 200
        return {
            **SAMPLE["Create"],
            "upload_id": grant["upload_id"],
            "options": {"language": "zh", "highlights": False},
        }

    # 创建任务 A；第二次相同键重放模拟“客户端请求超时后安全恢复原任务”。
    payload_a = await upload_and_declare("a")
    created_a = await client.post(
        "analysis-jobs", headers={"Idempotency-Key": "joint-job-a"}, json=payload_a
    )
    assert created_a.status_code == 202, created_a.text
    job_a = created_a.json()["job_id"]
    replayed_a = await client.post(
        "analysis-jobs", headers={"Idempotency-Key": "joint-job-a"}, json=payload_a
    )
    assert replayed_a.status_code in (200, 202), replayed_a.text
    assert replayed_a.json()["job_id"] == job_a

    payload_b = await upload_and_declare("b")
    created_b = await client.post(
        "analysis-jobs", headers={"Idempotency-Key": "joint-job-b"}, json=payload_b
    )
    assert created_b.status_code == 202, created_b.text
    job_b = created_b.json()["job_id"]

    calls = []
    _real_adapter(service, settings, _asr_remote(QUOTA, calls, settings.mobile_result_host))
    await _drain(service)

    status_a = (await client.get("analysis-jobs/" + job_a)).json()
    status_b = (await client.get("analysis-jobs/" + job_b)).json()
    assert status_a["status"] == "failed"
    assert status_a["error"]["code"] == "asr_submit_rejected"
    assert status_a["error"]["retryable"] is False
    assert status_b["status"] == "completed"
    assert [(r["submit_state"], r["remote_id"], r["error_code"]) for r in _stage_rows(service, job_a)] == [
        ("failed", None, "rejected:403:AllocationQuota.FreeTierOnly")
    ]
    assert sum(p.endswith("/transcription") for p in calls) == 2

    # Worker 重启后明确拒绝任务不重投，已完成任务结果保持稳定。
    await service.worker.stop()
    await service.worker.start()
    try:
        await asyncio.sleep(0.1)
    finally:
        await service.worker.stop()
    assert sum(p.endswith("/transcription") for p in calls) == 2
    assert (await client.get("analysis-jobs/" + job_a)).json()["error"]["code"] == "asr_submit_rejected"
    assert (await client.get("analysis-jobs/" + job_b)).json()["status"] == "completed"

    # 未知远端结果：任务失败为 remote_outcome_unknown；重启后不重复提交。
    unknown_calls = []
    _real_adapter(
        service,
        settings,
        _asr_remote(
            httpx.ReadTimeout("response timeout may be after submit"),
            unknown_calls,
            settings.mobile_result_host,
        ),
    )
    payload_c = await upload_and_declare("c")
    created_c = await client.post(
        "analysis-jobs", headers={"Idempotency-Key": "joint-job-c"}, json=payload_c
    )
    assert created_c.status_code == 202, created_c.text
    job_c = created_c.json()["job_id"]
    await _drain(service)
    status_c = (await client.get("analysis-jobs/" + job_c)).json()
    assert status_c["status"] == "failed"
    assert status_c["error"]["code"] == "remote_outcome_unknown"
    assert status_c["error"]["retryable"] is False
    assert [r["submit_state"] for r in _stage_rows(service, job_c)] == ["unknown"]
    assert sum(p.endswith("/transcription") for p in unknown_calls) == 1

    await service.worker.stop()
    await service.worker.start()
    try:
        await asyncio.sleep(0.1)
    finally:
        await service.worker.stop()
    assert sum(p.endswith("/transcription") for p in unknown_calls) == 1
    assert (await client.get("analysis-jobs/" + job_c)).json()["error"]["code"] == "remote_outcome_unknown"

    # 幂等重放未产生额外任务；退出并切换账号后无法读取原账号任务。
    with closing(service.repo.db.connect()) as c:
        assert c.execute("SELECT COUNT(*) FROM mobile_jobs").fetchone()[0] == 3
        assert c.execute("SELECT COUNT(*) FROM mobile_stages WHERE stage='transcribing'").fetchone()[0] == 3
    assert (await client.post("auth/logout")).status_code == 204
    await login(client, "bob")
    assert (await client.get("capabilities")).status_code == 200
    for job in (job_a, job_b, job_c):
        assert (await client.get("analysis-jobs/" + job)).status_code == 404
        assert (await client.get("analysis-jobs/" + job + "/result")).status_code == 404


async def test_reconcile_refuses_stage_with_remote_task_id(mobile, settings):
    from pocket48_summarizer.mobile.reconcile import (
        Evidence,
        ReconcileRefused,
        reconcile_rejected_submission,
    )

    client, service = mobile
    jid = await create(client, service)
    with closing(service.repo.db.connect()) as c, c:
        c.execute("UPDATE mobile_jobs SET state='failed' WHERE id=?", (jid,))
        c.execute(
            "INSERT INTO mobile_stages(job_id,stage,attempt,input_digest,adapter_version,submit_state,remote_id,started_ms) "
            "VALUES(?,'transcribing',1,'d','v','unknown','remote9',1)",
            (jid.split("/")[-1],),
        )
    with pytest.raises(ReconcileRefused):
        reconcile_rejected_submission(
            service.repo.db, jid.split("/")[-1], "transcribing", 1,
            Evidence("req", 403, "AccessDenied", "n", "op"), 1,
        )


async def test_caption_track_owned_paged_and_vocabulary(mobile, settings, repository):
    client, service = mobile
    calls = []
    primary = _asr_remote(
        httpx.Response(
            200, json={"output": {"task_id": "remote2", "task_status": "PENDING"}}
        ),
        calls,
        settings.mobile_result_host,
    )
    sent = []

    def remote(request):
        path = request.url.path
        if path == "/resource/json/allmembers_0.jsonp":
            assert request.url.params["callback"] == "get_members_success"
            assert request.url.params["_"].isdigit()
            assert "authorization" not in request.headers
            return httpx.Response(
                200,
                json={
                    "total": 1,
                    "rows": [{"sid": "101", "status": "99", "sname": "小晴"}],
                },
            )
        if path.endswith("/customization"):
            data = json.loads(request.content)["input"]
            if data["action"] == "create_vocabulary":
                assert "小晴" in {v["text"] for v in data["vocabulary"]}
                return httpx.Response(
                    200, json={"output": {"vocabulary_id": "vocab-test"}}
                )
            return httpx.Response(
                200, json={"output": {"status": "OK", "target_model": "paraformer-v2"}}
            )
        if path.endswith("/transcription"):
            sent.append(json.loads(request.content)["parameters"])
        if path == "/result":
            rows = [
                {
                    "begin_time": 1000 + i * 6800,
                    "end_time": 7100 + i * 6800,
                    "text": "我们今天来看看，大家在做什么？",
                    "words": [
                        {
                            "begin_time": 1000 + i * 6800,
                            "end_time": 4000 + i * 6800,
                            "text": "我们今天来看看",
                            "punctuation": "，",
                        },
                        {
                            "begin_time": 4000 + i * 6800,
                            "end_time": 7100 + i * 6800,
                            "text": "大家在做什么",
                            "punctuation": "？",
                        },
                    ],
                }
                for i in range(129)
            ]
            return httpx.Response(
                200, json={"transcripts": [{"channel_id": 0, "sentences": rows}]}
            )
        return primary(request)

    adapter = _real_adapter(service, settings, remote)
    adapter.glossary = repository
    jid = await _queued_job(client, service, "captions")
    path = f"analysis-jobs/{jid}/captions"
    assert (await client.get(path)).status_code == 409
    await _drain(service, 30)
    assert len(sent) == 1 and sent[0]["vocabulary_id"] == "vocab-test"
    response = await client.get(path)
    assert response.status_code == 200, response.text
    first = response.json()
    assert first["job_id"] == jid and first["next_after"] == 127
    assert len(first["cues"]) == 256
    assert first["cues"][0] == {
        "start_ms": 2000,
        "end_ms": 5000,
        "text": "我们今天来看看，",
    }
    last = (await client.get(path, params={"after": 127})).json()
    assert last["next_after"] == -1 and len(last["cues"]) == 2
    assert first["version"] == last["version"]
    assert (await client.get(path, params={"after": -2})).status_code == 422
    await login(client, "bob")
    assert (await client.get(path)).status_code == 404
    await login(client)
    with service.repo.transaction() as db:
        db.execute("DELETE FROM mobile_segments WHERE job_id=?", (jid,))
    assert (await client.get(path)).status_code == 404
