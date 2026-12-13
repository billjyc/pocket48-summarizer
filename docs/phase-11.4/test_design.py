"""Synthetic design vectors. No network calls or production data."""

import json
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

import pytest
from pydantic import ValidationError

from pocket48_summarizer.mobile.schemas import MAX_BODY, Result

SAMPLES = json.loads(Path(__file__).with_name("examples.json").read_text())


@pytest.mark.parametrize("name", ["result", "empty"])
def test_existing_result_model(name):
    result = Result.model_validate(SAMPLES[name])
    assert len(result.model_dump_json().encode()) <= MAX_BODY
    assert result.modules.highlights == "completed"
    assert ("no_candidates" in result.warnings) == (not result.highlights)
    for h in result.highlights:
        assert 0 <= h.start_ms < h.end_ms <= result.duration_ms
        assert h.needs_review and h.evidence_segment_ids
        assert set(h.evidence_segment_ids) <= {"s1", "s2"}
        assert not h.evidence_danmaku_ids


@pytest.mark.parametrize(
    "bad", [{"score": 101}, {"score": "81"}, {"probability": 0.81}]
)
def test_reject_invalid_score_or_unknown_field(bad):
    result = SAMPLES["result"]
    with pytest.raises(ValidationError):
        Result.model_validate(
            {**result, "highlights": [{**result["highlights"][0], **bad}]}
        )


def test_semantic_only_vector():
    # Interest 3, complete story, two distinct segments.
    raw = (35 * Decimal("0.75") + 15 + 10 * Decimal("0.75")) * 100 / 60
    assert (
        raw.quantize(Decimal(1), rounding=ROUND_HALF_UP)
        == SAMPLES["result"]["highlights"][0]["score"]
    )


@pytest.mark.parametrize(
    ("raw_ms", "inside"), [(14999, False), (15000, True), (26999, True), (27000, False)]
)
def test_delay_half_open_vector(raw_ms, inside):
    h = SAMPLES["result"]["highlights"][0]
    video_ms = raw_ms - 1000
    attributed = max(0, video_ms - 3000)
    assert (h["start_ms"] <= attributed < h["end_ms"]) is inside
