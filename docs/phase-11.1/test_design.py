"""Executable review of the candidate DDL and transaction boundaries, not API tests."""
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from pathlib import Path
from threading import Barrier

import pytest

from pocket48_summarizer.db import Database
from pocket48_summarizer.repository import JobRepository

ROOT = Path(__file__).parent
DDL = (ROOT.parents[1] / "src/pocket48_summarizer/migrations/038_mobile_analysis.sql").read_text()
EXAMPLES = json.loads((ROOT / "examples.json").read_text())


@contextmanager
def transaction(db):
    with closing(db.connect()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        yield conn


@pytest.fixture
def db(tmp_path):
    database = Database(tmp_path / "review.sqlite")
    migrations = ROOT.parents[1] / "src/pocket48_summarizer/migrations"
    with closing(database.connect()) as conn:
        conn.execute("CREATE TABLE schema_migrations(version TEXT PRIMARY KEY, applied_at TEXT NOT NULL)")
        for migration in sorted(migrations.glob("*.sql")):
            if migration.name >= "038":
                break
            conn.executescript(migration.read_text())
            conn.execute("INSERT INTO schema_migrations VALUES (?,datetime('now'))",(migration.name,))
            conn.commit()
    return database


def migrate(db):
    with closing(db.connect()) as conn:
        conn.executescript(DDL)


@pytest.fixture
def mobile(db):
    migrate(db)
    with transaction(db) as c:
        for name in ("alice", "bob"):
            c.execute("""INSERT INTO users
                (id, username, username_normalized, password_hash, created_at)
                VALUES (?, ?, ?, 'test', datetime('now'))""", (name, name, name))
        grant = EXAMPLES["Grant"]
        c.execute("""INSERT INTO mobile_uploads
            (id,owner_id,object_key,declaration_json,size_bytes,actual_bytes,state,
             created_ms,grant_until_ms,reserve_until_ms,verified_ms)
            VALUES ('up_demo','alice',?,?,?,?,'verified',0,900000,7200000,100)""",
            (grant["object_key"], json.dumps(EXAMPLES["Declare"]),
             grant["size_bytes"], grant["size_bytes"]))
    return db


def submit(db, job_id, digest="same"):
    with transaction(db) as c:
        action = c.execute("""SELECT resource_id,request_digest FROM mobile_actions
            WHERE owner_id='alice' AND operation='create' AND key='key1'""").fetchone()
        if action:
            if action["request_digest"] != digest:
                raise ValueError("idempotency_conflict")
            return action["resource_id"]
        assert c.execute("""UPDATE mobile_uploads SET state='bound',revision=revision+1
            WHERE id='up_demo' AND owner_id='alice' AND state='verified'""").rowcount == 1
        c.execute("""INSERT INTO mobile_jobs
            (id,owner_id,upload_id,source_json,audio_json,options_json,modules_json,
             state,created_ms,updated_ms,next_run_ms)
            VALUES (?,'alice','up_demo',?,?,?,'{}','queued',100,100,100)""",
            (job_id, *(json.dumps(EXAMPLES["Create"][k]) for k in ("source","audio","options"))))
        c.execute("""INSERT INTO mobile_actions VALUES
            ('alice','create','key1',?,?,100,86400100)""", (digest, job_id))
        return job_id


def test_legacy_replay_and_repeated_migration(db):
    repo = JobRepository(db)
    job, _ = repo.create_or_get_job("https://example.com/123456", "123456")
    assert repo.claim_next_job("old", 120).id == job.id
    migrate(db)
    migrate(db)
    db.initialize()
    assert repo.get_job(job.id).worker_id == "old"
    repo.mark_failed(job.id, "temporary", "暂时失败", True)
    assert repo.retry_job(job.id).retry_count == 1
    assert repo.claim_next_job("new", 120).id == job.id
    with transaction(db) as c:
        assert c.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert not c.execute("PRAGMA foreign_key_check").fetchall()
        assert c.execute("SELECT count(*) FROM mobile_slots").fetchone()[0] == 1


def test_owner_and_upload_integrity(mobile):
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
        with transaction(mobile) as c:
            c.execute("""INSERT INTO mobile_jobs
                (id,owner_id,upload_id,source_json,audio_json,options_json,modules_json,
                 state,created_ms,updated_ms,next_run_ms)
                VALUES ('bad','bob','up_demo','{}','{}','{}','{}','queued',0,0,0)""")
    for bad in (None, 0, 268435457):
        with pytest.raises(sqlite3.IntegrityError):
            with transaction(mobile) as c:
                c.execute("UPDATE mobile_uploads SET actual_bytes=?", (bad,))


def race(count, operation):
    ready = Barrier(count, timeout=10)

    def run(i):
        ready.wait()
        return operation(i)

    with ThreadPoolExecutor(max_workers=count) as pool:
        return list(pool.map(run, range(count)))


def test_concurrent_submit(mobile):
    ids = race(20, lambda i: submit(mobile, f"job{i}"))
    assert len(set(ids)) == 1
    with pytest.raises(ValueError, match="idempotency_conflict"):
        submit(mobile, "other", "changed")
    assert JobRepository(mobile).claim_next_job("legacy", 120) is None
    with transaction(mobile) as c:
        assert c.execute("SELECT count(*) FROM mobile_jobs").fetchone()[0] == 1


def claim(db, worker, now):
    # Only test local attempts. Unknown remote submissions must first be reconciled.
    with transaction(db) as c:
        row = c.execute("""UPDATE mobile_slots SET job_id='j',epoch=epoch+1,lease_until_ms=?
            WHERE id=1 AND (job_id IS NULL OR (job_id='j' AND lease_until_ms<=?))
            RETURNING epoch""", (now+90000, now)).fetchone()
        if not row:
            return None
        epoch = row[0]
        assert c.execute("""UPDATE mobile_jobs SET lease_owner=?,epoch=?,lease_until_ms=?,
            state='transcribing',revision=revision+1 WHERE id='j' AND
            (state='queued' OR (state='transcribing' AND lease_until_ms<=?))""",
            (worker, epoch, now+90000, now)).rowcount == 1
        return epoch


def finish(db, worker, epoch, now):
    with transaction(db) as c:
        if not c.execute("""UPDATE mobile_jobs SET state='completed',result_version=1,
            revision=revision+1,lease_owner=NULL,lease_until_ms=NULL
            WHERE id='j' AND state='transcribing' AND lease_owner=? AND epoch=?
            AND lease_until_ms>?""", (worker, epoch, now)).rowcount:
            return False
        c.execute("INSERT INTO mobile_results VALUES ('j',1,'{}',?)", (now,))
        assert c.execute("""UPDATE mobile_slots SET job_id=NULL,lease_until_ms=NULL
            WHERE job_id='j' AND epoch=?""", (epoch,)).rowcount == 1
        return True


def test_lease_recovery(mobile):
    submit(mobile, "j")
    epochs = race(2, lambda i: claim(mobile, str(i), 100))
    assert epochs.count(1) == epochs.count(None) == 1
    worker = str(epochs.index(1))
    migrate(mobile)
    assert claim(mobile, "new", 90099) is None
    assert claim(mobile, worker, 90100) == 2
    assert not finish(mobile, worker, 1, 90101)
    assert finish(mobile, worker, 2, 90101)


@pytest.mark.parametrize("cancel_first", [True, False])
def test_cancel_completion_order(mobile, cancel_first):
    submit(mobile, "j")
    epoch = claim(mobile, "w", 100)

    def cancel():
        with transaction(mobile) as c:
            return c.execute("""UPDATE mobile_jobs SET state='cancelling',revision=revision+1
                WHERE id='j' AND owner_id='alice' AND state='transcribing'""").rowcount

    if cancel_first:
        assert cancel() == 1
        assert not finish(mobile, "w", epoch, 200)
    else:
        assert finish(mobile, "w", epoch, 200)
        assert cancel() == 0
    with transaction(mobile) as c:
        assert c.execute("SELECT count(*) FROM mobile_results").fetchone()[0] == int(not cancel_first)
        assert c.execute("SELECT state FROM mobile_jobs").fetchone()[0] == (
            "cancelling" if cancel_first else "completed"
        )


def test_long_replay_storage(mobile):
    submit(mobile, "j")
    with transaction(mobile) as c:
        c.executemany("INSERT INTO mobile_danmaku VALUES ('j',?,?,?,?,?)",
                      ((i, f"d{i}", i*8000, "测试", "同意发送") for i in range(1731)))
        c.execute("INSERT INTO mobile_danmaku VALUES ('j',1731,'tail',14624790,'','末条')")
        assert c.execute("SELECT count(*) FROM mobile_danmaku").fetchone()[0] == 1732
        for offset, count in ((0, 1731), (-9233, 1729), (-9234, 1730)):
            assert c.execute("""SELECT count(*) FROM mobile_danmaku
                WHERE time_ms+? >= 0 AND time_ms+? < 14615557""",
                (offset, offset)).fetchone()[0] == count
            tail = c.execute("""SELECT item_id FROM mobile_danmaku
                WHERE item_id='tail' AND time_ms+? >= 0 AND time_ms+? < 14615557""",
                (offset, offset)).fetchone()
            assert (tail is not None) == (offset == -9234)


def test_cancel_races_with_publish(mobile):
    submit(mobile, "j")
    epoch = claim(mobile, "w", 100)

    def compete(i):
        if i == 0:
            return finish(mobile, "w", epoch, 200)
        with transaction(mobile) as c:
            return bool(c.execute("""UPDATE mobile_jobs SET state='cancelling',revision=revision+1
                WHERE id='j' AND owner_id='alice' AND state='transcribing'""").rowcount)

    completed, cancelled = race(2, compete)
    assert completed != cancelled
    with transaction(mobile) as c:
        job = c.execute("SELECT state,result_version FROM mobile_jobs").fetchone()
        assert tuple(job) == (("completed", 1) if completed else ("cancelling", 0))
        assert c.execute("SELECT count(*) FROM mobile_results").fetchone()[0] == int(completed)
