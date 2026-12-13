import pytest

from pocket48_summarizer.mobile.analysis import sentence_parts
from pocket48_summarizer.mobile.repository import encode


def sentence(count, step):
    return {
        "begin_time": 0,
        "end_time": count * step,
        "text": "歌，" * count,
        "speaker_id": "one",
        "words": [
            {
                "begin_time": i * step,
                "end_time": (i + 1) * step,
                "text": "歌",
                "punctuation": "，",
            }
            for i in range(count)
        ],
    }


@pytest.mark.parametrize("count,step", [(2774, 585), (1100, 50), (50, 10000)])
def test_long_sentence_preserves_words_and_timing(count, step):
    original = sentence(count, step)
    parts = list(sentence_parts(original))
    assert len(parts) > 1
    assert "".join(p["text"] for p in parts) == original["text"]
    assert [w for p in parts for w in p["words"]] == original["words"]
    for part in parts:
        assert part["speaker_id"] == "one"
        assert len(encode(part).encode()) <= 65533
        assert part["begin_time"] == part["words"][0]["begin_time"]
        assert part["end_time"] == part["words"][-1]["end_time"]
        assert part["end_time"] - part["begin_time"] <= 60000


@pytest.mark.parametrize("fault", ["missing", "overlap", "mismatch"])
def test_long_sentence_requires_verified_words(fault):
    record = sentence(50, 10000)
    if fault == "missing":
        del record["words"]
    elif fault == "overlap":
        record["words"][-1]["begin_time"] = 0
    else:
        record["text"] += "额外内容"
    with pytest.raises(ValueError):
        list(sentence_parts(record))


def test_short_sentence_without_words_unchanged():
    record = {"begin_time": 0, "end_time": 500, "text": "你好"}
    assert list(sentence_parts(record)) == [record]
