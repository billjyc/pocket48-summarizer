import json

import pytest
from pydantic import ValidationError

from pocket48_summarizer.mobile.highlights.evidence import (
    HINTS,
    EvidenceError,
    request_for,
)
from pocket48_summarizer.mobile.highlights.storage import config
from pocket48_summarizer.mobile.repository import encode


@pytest.fixture
def block():
    offered = [
        {"id": f"r{i}", "main": 10 < i < 15, "text": str(i)} for i in range(10, 16)
    ]
    return (
        encode(offered),
        {x["id"]: f"s{i + 10}" for i, x in enumerate(offered)},
        {x["id"] for x in offered if x["main"]},
    )


def answer(refs):
    return {
        "events": [
            {
                "refs": refs,
                "category": "humor",
                "interest": 3,
                "title": "玩笑",
                "reason": "现场问答",
                "has_setup": True,
                "has_outcome": True,
            }
        ]
    }


def test_sparse_indices_keep_anchor_and_skip_unrelated_sentences(block):
    request = request_for(block)
    assert [r["id"] for r in json.loads(request.payload)] == list(range(1, 7))
    (event,) = request.parse(answer([4, 6, 1]))
    assert event["anchor"] == "s13"
    assert event["refs"] == ["s10", "s13", "s15"]
    assert request.parse({"events": []}) == []


@pytest.mark.parametrize(
    ("refs", "code"),
    [
        ([1], "anchor_outside_main"),
        ([3, 7], "reference_outside_block"),
        ([0], "reference_outside_block"),
        ([2, 2], "duplicate_reference"),
    ],
)
def test_invalid_indices_are_not_silently_repaired(block, refs, code):
    with pytest.raises(EvidenceError, match=code):
        request_for(block).parse(answer(refs))


@pytest.mark.parametrize("refs", [[], ["2"], [True], [2.0], list(range(21))])
def test_reject_schema_errors(block, refs):
    with pytest.raises(ValidationError):
        request_for(block).parse(answer(refs))


@pytest.mark.parametrize("failure", list(HINTS))
def test_corrective_request_preserves_entire_main_block(block, failure):
    request = request_for(block, failure)
    assert HINTS[failure] in request.system
    assert [row["text"] for row in json.loads(request.payload)] == [
        "11",
        "12",
        "13",
        "14",
    ]
    assert request.ids == ("s11", "s12", "s13", "s14")
    (event,) = request.parse(answer([1, 4]))
    assert event["refs"] == ["s11", "s14"]


def test_rate_limit_preserves_context_and_unknown_error_is_not_injected(block):
    assert request_for(block, "http_error") == request_for(block)
    assert "untrusted" not in request_for(block, "untrusted").system


def test_scan_protocol_is_versioned_without_changing_asr_identity(settings):
    plan = {"mapping_digest": "mapped", "transcript_version": 1}
    old = config(settings, plan, legacy=True)["scan"]
    new = config(settings, plan)["scan"]
    assert new["evidence"] == "indexed-v2" and "evidence" not in old
    assert old["prompt"] != new["prompt"]
    assert old["mapping"] == new["mapping"] == "mapped"
