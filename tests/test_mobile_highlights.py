import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from pocket48_summarizer.mobile.highlights.fusion import rank
from pocket48_summarizer.mobile.highlights.models import Reanalysis
from pocket48_summarizer.mobile.highlights.planner import windows
from pocket48_summarizer.mobile.highlights.scan import parse
from pocket48_summarizer.mobile.highlights.signals import Signals, vote
from pocket48_summarizer.mobile.highlights.storage import mapped
from pocket48_summarizer.mobile.worker import StageFailure


def rows(n, step=5000):
    return [
        {
            "index": i,
            "start_ms": i * step,
            "end_ms": i * step + 5000,
            "text": "回放",
            "id": f"s{i}",
        }
        for i in range(n)
    ]


def event(*refs):
    return {
        "anchor": refs[0],
        "refs": list(refs),
        "has_setup": True,
        "has_outcome": True,
        "category": "interaction",
        "interest": 3,
        "title": "互动",
        "reason": "回答提问",
    }


def picks(segments, events, comments=None):
    return rank(
        "job",
        1,
        segments,
        events,
        comments or [],
        {"prefer": [], "avoid": []},
        segments[-1]["end_ms"],
        {"lag": 3000, "width": 10000},
    )


def messages(n, unique=True):
    return [
        {
            "item_id": str(i),
            "video_ms": 13000 + i,
            "nickname": str(i) if unique else "same",
            "text": "好听",
        }
        for i in range(n)
    ]


def test_five_hour_scan_owns_every_sentence_once():
    parts = windows(rows(3600))
    assert len(parts) == 50
    offered = [json.loads(p[0]) for p in parts]
    assert [x["id"] for block in offered for x in block if x["main"]] == [
        f"r{i}" for i in range(3600)
    ]
    assert sum(not x["main"] for x in offered[1]) == 4
    assert all(len(p[0].encode()) <= 7000 for p in parts)


def test_unicode_pieces_keep_original_id_and_text():
    segments = rows(1)
    segments[0]["text"] = "你好 🎤" * 1800
    parts = windows(segments)
    assert all(set(aliases.values()) == {"s0"} for _, aliases, _ in parts)
    assert (
        "".join(x["text"] for p, _, _ in parts for x in json.loads(p) if x["main"])
        == segments[0]["text"]
    )


def test_excessive_payload_stops_during_planning():
    segments = rows(65)
    for row in segments:
        row["text"] = "好" * 1800
    with pytest.raises(StageFailure) as exc:
        windows(segments)
    assert exc.value.code == "highlight_budget_exceeded"


def test_spam_and_sentiment():
    spike = Signals(messages(100), 30000, 10000, 3000)
    spam = Signals(messages(100, False), 30000, 10000, 3000)
    assert spike.best(10000, 20000) == (40, ["0", "1", "2"])
    assert spam.best(10000, 20000)[1] == ["0"]
    assert spike.best(0, 10000) == (0, [])
    assert vote("不好听") == -1
    assert vote("不好听但精彩") == 0


def test_mapping_and_stable_order():
    comments = {
        "mode": "inline",
        "offset_ms": -100,
        "items": [
            {"id": str(i), "time_ms": t, "nickname": "小", "text": "好"}
            for i, t in enumerate([100, 99, 100, 1100])
        ],
    }
    assert [m["item_id"] for m in mapped(comments, [], 1000)] == ["0", "2"]


def test_overlap_merge_and_pure_semantic_score():
    segments = rows(4)
    events = [event("s1", "s2"), event("s1", "s2")]
    (pick,) = picks(segments, events)
    assert pick["score"] == 81
    assert pick["evidence_segment_ids"] == ["s1", "s2"]
    (boosted,) = picks(segments, events, messages(3))
    assert boosted["id"] == pick["id"]
    assert boosted["score"] == 89
    assert boosted["evidence_danmaku_ids"] == ["0", "1", "2"]


def test_no_cross_silence_or_false_song_completion():
    assert not picks(rows(2, 50000), [event("s0", "s1")])
    assert not picks(rows(1), [{**event("s0"), "category": "singing"}])
    (pick,) = picks(
        rows(3), [{**event("s1"), "has_setup": False, "has_outcome": False}]
    )
    assert pick["start_ms"] == 0 and pick["end_ms"] == 15000 and pick["needs_review"]


@pytest.mark.parametrize(
    "bad",
    [
        {"start_ms": 0},
        {"refs": ["s0", "s0"]},
        {"anchor": "s1"},
        {"refs": ["s0", "fake"]},
        {"refs": ["s1", "s0"]},
    ],
)
def test_strict_evidence(bad):
    with pytest.raises((ValueError, KeyError)):
        parse({"events": [{**event("s0"), **bad}]}, {"s0": "a", "s1": "b"}, {"s0"})


def test_reanalysis_contract():
    example = json.loads(
        (Path(__file__).parents[1] / "docs/phase-11.4/examples.json").read_text()
    )["reanalysis"]
    assert not Reanalysis.model_validate(example).allow_paid_scan
    with pytest.raises(ValidationError):
        Reanalysis.model_validate(
            {**example, "preferences": {"prefer": ["humor"], "avoid": ["humor"]}}
        )


def test_preserve_best_candidate_when_truncating():
    from pocket48_summarizer.mobile.schemas import MAX_BODY
    from pocket48_summarizer.mobile.worker import fit_snapshot

    snapshot = {
        "warnings": [],
        "highlights": [
            {"id": i, "reason": "好" * 200, "evidence_excerpt": "摘录"}
            for i in range(4)
        ],
        "summary": "X" * (MAX_BODY - 1100),
    }
    fit_snapshot(snapshot)
    assert snapshot["warnings"] == ["highlights_truncated"]
    assert snapshot["highlights"] == [{"id": 0, "reason": "好" * 200}]
    snapshot["summary"] = "X" * MAX_BODY
    with pytest.raises(StageFailure) as exc:
        fit_snapshot(snapshot)
    assert exc.value.code == "result_too_large"


def test_enabled_openapi_keeps_existing_routes():
    from types import SimpleNamespace

    from pocket48_summarizer.mobile.api import mobile_app

    docs = Path(__file__).parents[1] / "docs"
    service = SimpleNamespace(
        repo=None,
        settings=SimpleNamespace(mobile_highlight_reanalysis_enabled=True),
        adapter=SimpleNamespace(highlights=True),
    )
    spec = mobile_app(service, None).openapi()
    spec["servers"] = [{"url": "/api/mobile/v1"}]
    assert spec == json.loads((docs / "phase-11.4/mobile-v1.openapi.json").read_text())
    original = json.loads((docs / "phase-11.1/mobile-v1.openapi.json").read_text())
    for path, definition in original["paths"].items():
        assert spec["paths"][path] == definition


def test_budget_includes_prior_calls_and_unknown_blocks():
    import sqlite3
    from contextlib import closing

    from pocket48_summarizer.mobile.highlights.scan import prepare

    sql = (
        Path(__file__).parents[1]
        / "src/pocket48_summarizer/migrations/040_mobile_highlights.sql"
    )
    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        db.executescript(sql.read_text())
        blocks = windows(rows(1))
        db.execute(
            "INSERT INTO mobile_highlight_calls VALUES('job','previous',0,1,1,1,'done',1199999,0,0,NULL)"
        )
        with pytest.raises(StageFailure) as exc:
            prepare(db, ("job", "next"), blocks, [2])
        assert exc.value.code == "highlight_budget_exceeded"
        assert prepare(db, ("job", "next"), blocks, [1]) == ({}, [0])
        db.execute("UPDATE mobile_highlight_calls SET state='calling'")
        with pytest.raises(StageFailure) as exc:
            prepare(db, ("job", "next"), blocks, [1])
        assert exc.value.code == "highlight_outcome_unknown"
