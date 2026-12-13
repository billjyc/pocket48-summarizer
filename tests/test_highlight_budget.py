import pytest
from pydantic import ValidationError

from pocket48_summarizer.mobile.highlights.models import Preferences
from pocket48_summarizer.mobile.highlights.selection import select, union_ms


def pick(i, start, end, category="singing", protected=False):
    clip = {
        "id": str(i),
        "start_ms": start,
        "end_ms": end,
        "score": 100 - i,
        "category": category,
    }
    return ((i - 100, i), clip, protected)


def choose(picks, duration, mode="standard", prefer=()):
    prefs = Preferences(review_budget=mode, prefer=list(prefer)).model_dump()
    return select(picks, prefs, duration)


@pytest.mark.parametrize(
    ("mode", "size"), [("compact", 1), ("standard", 2), ("extended", 3)]
)
def test_budget_exact_ms_fraction_rounds_down(mode, size):
    picks = [pick(i, i * 1000, (i + 1) * 1000) for i in range(4)]
    assert len(choose(picks, 10009, mode)) == size
    assert not choose([pick(0, 0, size * 1000 + 3)], 10009, mode)


def test_overlap_counted_once_and_rejections_do_not_clip_or_stop():
    picks = [
        pick(0, 1000, 6000),
        pick(1, 0, 4000),
        pick(2, 6000, 7001),
        pick(3, 6000, 7000),
    ]
    result = choose(picks, 35000)
    assert result == [picks[i][1] for i in (0, 1, 3)]
    assert union_ms([(x["start_ms"], x["end_ms"]) for x in result]) == 7000


def test_category_pressure_keeps_original_scores_and_respects_preference():
    picks = [pick(0, 0, 1000), pick(1, 1000, 2000), pick(3, 2000, 3000, "humor")]
    assert choose(picks, 10000) == [picks[0][1], picks[2][1]]
    assert choose(picks, 10000, prefer=["singing"]) == [picks[0][1], picks[1][1]]
    assert choose(picks, 15000) == [x[1] for x in picks]


def test_low_activity_slots_obey_budget_and_total_count():
    picks = [pick(i, i * 1000, (i + 1) * 1000, protected=i >= 31) for i in range(35)]
    result = choose(picks, 500000)
    assert len(result) == 30
    assert [x["id"] for x in result[-3:]] == ["31", "32", "33"]
    assert len(choose(picks, 5000)) == 1


def test_invalid_mode_is_rejected():
    with pytest.raises(ValidationError):
        Preferences(review_budget="all")


def test_budget_exhaustion_is_distinct_from_no_events_and_preserves_old_runs():
    from pocket48_summarizer.mobile.highlights.fusion import rank

    segment = {
        "id": "s1",
        "text": "活动安排",
        "index": 0,
        "start_ms": 0,
        "end_ms": 6001,
    }
    event = {
        "anchor": "s1",
        "refs": ["s1"],
        "category": "announcement",
        "interest": 4,
        "has_setup": True,
        "has_outcome": True,
        "title": "行程",
        "reason": "分享行程",
    }
    config = {"width": 10000, "lag": 3000, "fusion": "v2"}
    args = ("job", 1, [segment], [event], [])
    diagnostics = {}
    assert (
        rank(*args, Preferences().model_dump(), 30000, config, diagnostics=diagnostics)
        == []
    )
    assert diagnostics == {"empty_reason": "review_budget_too_small"}
    extended = rank(
        *args, Preferences(review_budget="extended").model_dump(), 30000, config
    )
    assert len(extended) == 1 and extended[0]["end_ms"] == 6001
    previous = rank(
        *args, {"prefer": [], "avoid": []}, 30000, {**config, "fusion": "v1"}
    )
    assert previous == extended
