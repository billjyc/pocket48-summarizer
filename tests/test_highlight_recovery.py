import asyncio
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from pocket48_summarizer.mobile.highlights.recovery import can_resume
from pocket48_summarizer.mobile.highlights.scan import dispatch, prepare
from pocket48_summarizer.mobile.repository import digest
from pocket48_summarizer.mobile.worker import StageFailure


@pytest.fixture
def checkpoint():
    migrations = Path(__file__).parents[1] / "src/pocket48_summarizer/migrations"
    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        db.executescript((migrations / "040_mobile_highlights.sql").read_text())
        db.execute(
            "INSERT INTO mobile_highlight_runs VALUES('j',1,0,NULL,'scan','rank','{}','{}','{}',1,0)"
        )
        blocks = [(str(i), {}, set()) for i in range(43)]
        for i in range(43):
            state = (
                "unknown"
                if i == 22
                else "failed"
                if i in (9, 11)
                else "done"
                if i < 24
                else None
            )
            db.execute(
                "INSERT INTO mobile_highlight_blocks VALUES('j','scan',?,?,?)",
                (i, digest(str(i)), "[]" if state == "done" else None),
            )
            if state:
                db.execute(
                    "INSERT INTO mobile_highlight_calls VALUES('j','scan',?,1,1,1,?,6000,0,1,NULL)",
                    (i, state),
                )
        db.executescript(
            (migrations / "041_mobile_highlight_diagnostics.sql").read_text()
        )
        yield db, blocks


@pytest.mark.parametrize("frozen", ["unknown", "calling"])
def test_recovery_only_schedules_independent_blocks(checkpoint, frozen):
    db, blocks = checkpoint
    db.execute("UPDATE mobile_highlight_calls SET state=? WHERE block_no=22", (frozen,))
    cached, todo = prepare(db, ("j", "scan"), blocks, [6000] * 43)
    assert len(cached) == 21 and todo == [*range(24, 43), 9, 11]
    assert can_resume(db, "j")
    db.execute(
        "UPDATE mobile_highlight_blocks SET payload_json='[]' WHERE block_no!=22"
    )
    assert not can_resume(db, "j")
    with pytest.raises(StageFailure) as failure:
        prepare(db, ("j", "scan"), blocks, [6000] * 43)
    assert failure.value.code == "highlight_outcome_unknown"


def test_existing_budget_and_input_digests_are_enforced(checkpoint):
    db, blocks = checkpoint
    with pytest.raises(StageFailure) as error:
        prepare(db, ("j", "scan"), blocks, [25000] * 43)
    assert error.value.code == "highlight_budget_exceeded"
    blocks[0] = ("changed", {}, set())
    with pytest.raises(StageFailure) as error:
        prepare(db, ("j", "scan"), blocks, [1] * 43)
    assert error.value.code == "plan_unavailable"


async def test_slow_block_does_not_hold_other_slots():
    release = asyncio.Event()
    seen = []
    active = peak = 0

    async def one(i):
        nonlocal active, peak
        seen.append(i)
        active += 1
        peak = max(active, peak)
        try:
            if i == 0:
                await asyncio.wait_for(release.wait(), 2)
                raise StageFailure(False, code="highlight_outcome_unknown")
            await asyncio.sleep(0)
            if i == 2:
                raise StageFailure(False, code="highlight_invalid")
            if i == 8:
                release.set()
        finally:
            active -= 1

    await dispatch(range(9), one)
    assert sorted(seen) == list(range(9)) and peak == 3 and active == 0


async def test_repeated_unknown_outcomes_pause_dispatch():
    seen = []

    async def one(i):
        seen.append(i)
        raise StageFailure(False, code="highlight_outcome_unknown")

    with pytest.raises(StageFailure) as error:
        await dispatch(range(30), one)
    assert error.value.code == "highlight_outcome_unknown" and len(seen) == 3


async def test_cancel_drains_inflight_requests():
    ready = asyncio.Event()
    seen = []
    stopped = []

    async def one(i):
        seen.append(i)
        if len(seen) == 3:
            ready.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.append(i)

    task = asyncio.create_task(dispatch(range(10), one))
    await asyncio.wait_for(ready.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert sorted(stopped) == seen == [0, 1, 2]


@pytest.mark.parametrize(
    ("fields", "code"),
    [
        ({"reason": " "}, "empty_description"),
        ({"anchor": "before"}, "anchor_outside_main"),
        ({"refs": ["s", "private"]}, "reference_outside_block"),
        ({"refs": ["before"]}, "anchor_missing"),
        ({"refs": ["s", "s"]}, "duplicate_reference"),
        ({"refs": ["s", "before"]}, "reference_order"),
    ],
)
def test_record_safe_failure_class_without_model_text(fields, code):
    from pocket48_summarizer.mobile.highlights.scan import (
        EvidenceError,
        diagnostic,
        parse,
    )

    event = {
        "category": "interaction",
        "title": "互动",
        "reason": "提问",
        "anchor": "s",
        "refs": ["s"],
        "interest": 3,
        "has_setup": True,
        "has_outcome": True,
        **fields,
    }
    with pytest.raises(EvidenceError) as exc:
        parse({"events": [event]}, {"before": "s0", "s": "s1"}, {"s"})
    assert diagnostic(exc.value, 200) == code
