"""Disposable design checks. No network, production migrations or AI clients."""

import json
from contextlib import closing
from pathlib import Path

import pytest

from pocket48_summarizer.db import Database
from pocket48_summarizer.mobile.schemas import Create, Result, Status

ROOT = Path(__file__).parent
DDL = (ROOT / "039_mobile_asr_summary.sql").read_text()
DATA = json.loads((ROOT / "examples.json").read_text())


@pytest.fixture
def connection(tmp_path):
    db = Database(tmp_path / "design.sqlite")
    db.initialize()
    with closing(db.connect()) as c:
        c.executescript(DDL)
        c.executescript(DDL)
        c.executescript("""
            INSERT INTO users(id,username,username_normalized,password_hash,created_at)
                VALUES('a','alice','alice','test',datetime('now'));
            INSERT INTO mobile_uploads(id,owner_id,object_key,declaration_json,size_bytes,
                actual_bytes,verified_ms,state,created_ms,grant_until_ms,reserve_until_ms)
                VALUES('u','a','mobile/v1/audio/example','{}',8,8,1,'bound',0,10,20);
            INSERT INTO mobile_jobs(id,owner_id,upload_id,source_json,audio_json,options_json,
                state,modules_json,created_ms,updated_ms,next_run_ms)
                VALUES('j','a','u','{}','{}','{}','transcribing','{}',0,0,0);
            INSERT INTO mobile_analysis_plans(job_id,config_json,asr_digest,mapping_digest,
                summary_digest,deadline_ms) VALUES('j','{}','audio','map','prompt',14400000);
        """)
        yield c
        assert not c.execute("PRAGMA foreign_key_check").fetchall()
        assert c.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def test_examples_match_actual_rc3_models():
    request = Create.model_validate(DATA["Create"])
    assert not request.options.highlights
    partial = Status.model_validate(DATA["partial"])
    assert partial.result_version == 0 and partial.error.retryable
    status = Status.model_validate(DATA["completed"])
    result = Result.model_validate(DATA["Result"])
    assert result.modules == status.modules
    assert result.result_version == status.result_version
    assert result.source_fingerprint == request.source.source_fingerprint
    assert result.summary.chapters[0].start_ms == 12000 + request.audio.audio_offset_ms
    silent = Result.model_validate(DATA["silent"])
    assert not silent.summary.chapters and silent.modules.summary == "skipped"


def mapped(start, end, offset, duration, audio_duration=499076):
    if type(start) is not int or type(end) is not int or not 0 <= start < end:
        return None
    left, right = (
        max(0, start + offset),
        min(duration, min(end, audio_duration) + offset),
    )
    return (left, right) if left < right else None


@pytest.mark.parametrize(
    ("start", "end", "offset", "expected"),
    [
        (12000, 16200, 25, (12025, 16225)),
        (0, 60, -25, (0, 35)),
        (0, 25, -25, None),
        (499000, 499076, 25, (499025, 499070)),
        (499045, 499046, 25, None),
        (499070, 499200, -100, (498970, 498976)),
        (40, 40, 0, None),
        (40, None, 0, None),
        (True, 60, 0, None),
    ],
)
def test_half_open_mapping(start, end, offset, expected):
    assert mapped(start, end, offset, 499070) == expected


def recovery(submit_state, remote_id, raw_version, transcript_version, segment_count):
    if transcript_version is not None:
        return "summarize" if segment_count else "publish_empty"
    if raw_version is not None:
        return "normalize"
    if remote_id:
        return "poll"
    if submit_state == "pending":
        return "submit"
    return "reconcile"


def test_recovery_after_crash(connection):
    c = connection
    c.execute("""INSERT INTO mobile_stages(job_id,stage,attempt,input_digest,
        adapter_version,submit_state,started_ms) VALUES('j','transcribing',1,'d','v1','pending',0)""")
    statement = """SELECT submit_state,remote_id,raw_version,transcript_version,segment_count
        FROM mobile_stages JOIN mobile_analysis_plans USING(job_id) WHERE job_id='j'"""
    assert recovery("completed", "t1", 1, 1, 2) == "summarize"
    for update, expected in [
        ("UPDATE mobile_stages SET submit_state='pending'", "submit"),
        ("UPDATE mobile_stages SET submit_state='submitting'", "reconcile"),
        ("UPDATE mobile_stages SET submit_state='submitted',remote_id='t1'", "poll"),
        ("UPDATE mobile_analysis_plans SET raw_version=1", "normalize"),
        (
            "UPDATE mobile_analysis_plans SET transcript_version=1,segment_count=0",
            "publish_empty",
        ),
    ]:
        c.execute(update)
        c.commit()
        assert recovery(*c.execute(statement).fetchone()) == expected


def test_five_hour_cursor_and_publication(connection):
    c = connection
    # One synthetic segment per second; two equal starts every two seconds.
    total = 18000
    for first in range(0, total, 200):
        with c:
            c.executemany(
                """INSERT INTO mobile_segments(job_id,version,segment_id,channel_id,
                ordinal,audio_start_ms,audio_end_ms,start_ms,end_ms,text)
                VALUES('j',1,?,0,?,?,?,?,?,?)""",
                (
                    (f"s{i}", i, t, t + 600, t, t + 600, "合成语句")
                    for i in range(first, first + 200)
                    for t in [i // 2 * 2000]
                ),
            )
    query = """SELECT s.start_ms,s.channel_id,s.ordinal FROM mobile_segments s
        JOIN mobile_analysis_plans p ON p.job_id=s.job_id AND p.transcript_version=s.version
        JOIN mobile_jobs j ON s.job_id=j.id WHERE j.owner_id=? AND j.id='j'
        AND (s.start_ms,s.channel_id,s.ordinal)>(?,?,?)
        ORDER BY s.start_ms,s.channel_id,s.ordinal LIMIT 199"""
    assert not c.execute(query, ("a", -1, 0, 0)).fetchall()
    c.execute(
        """UPDATE mobile_analysis_plans SET raw_version=1,transcript_version=1,
        segment_count=? WHERE job_id='j'""",
        (total,),
    )
    assert not c.execute(query, ("b", -1, 0, 0)).fetchall()
    cursor = (-1, 0, 0)
    count = 0
    while rows := c.execute(query, ("a", *cursor)).fetchall():
        for row in rows:
            assert row["ordinal"] == count
            count += 1
        cursor = tuple(rows[-1])
    assert count == total
    c.execute("DELETE FROM mobile_jobs WHERE id='j'")
    assert c.execute("SELECT count(*) FROM mobile_segments").fetchone()[0] == 0
