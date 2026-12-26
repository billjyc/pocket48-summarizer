import json
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from pocket48_summarizer.app import create_app
from pocket48_summarizer.media.boundaries import ClipBoundaryService
from pocket48_summarizer.media.ffmpeg import FFmpegRunner
from pocket48_summarizer.models import TranscriptSegment
from pocket48_summarizer.parsing.captions import CaptionSegmenter
from pocket48_summarizer.services import ApplicationServices


def sample():
    words = [
        {
            "text": "这个书包在你眼里是书包",
            "punctuation": "，",
            "begin_time": 200,
            "end_time": 3100,
        },
        {
            "text": "在她眼里是一个装饰品",
            "punctuation": "，",
            "begin_time": 3100,
            "end_time": 6000,
        },
        {
            "text": "它是一个配饰",
            "punctuation": "。",
            "begin_time": 6500,
            "end_time": 8200,
        },
    ]
    text = "".join(w["text"] + w["punctuation"] for w in words)
    return TranscriptSegment(sequence=1, start_ms=200, end_ms=8200, text=text), words


def test_source_evidence_and_mapped_mobile_clock():
    source, words = sample()
    for word in words:
        word.update(start_ms=word["begin_time"], end_ms=word["end_time"])
        word["begin_time"] += 73
        word["end_time"] += 73
    cues = CaptionSegmenter().split(source, words)
    assert [(c.start_ms, c.end_ms) for c in cues] == [
        (200, 3100),
        (3100, 6000),
        (6500, 8200),
    ]
    assert "".join(c.text for c in cues) == source.text
    assert all(c.sequence == 1 for c in cues)
    assert source.end_ms == 8200


@pytest.mark.parametrize(
    "invalid", [None, [], [None, None], ["a", "b"], {}, [{"text": "hello"}, {}]]
)
def test_caption_missing_timing_keeps_original(invalid):
    source, _ = sample()
    assert CaptionSegmenter().split(source, invalid) == [source]


def test_reject_inconsistent_words():
    source, words = sample()
    for patch in [
        {"begin_time": 3080},
        {"text": "人为纠正"},
        {"end_time": 3100},
        {"text": None},
    ]:
        changed = [words[0], dict(words[1], **patch), words[2]]
        assert CaptionSegmenter().split(source, changed) == [source]


def test_alias_protected_at_pause_and_no_flash():
    s = TranscriptSegment(
        sequence=1, start_ms=0, end_ms=8500, text="今天我们见到了小太阳本人"
    )
    words = [
        {"begin_time": 0, "end_time": 4200, "text": "今天我们见到了小"},
        {"begin_time": 4800, "end_time": 8500, "text": "太阳本人"},
    ]
    assert len(CaptionSegmenter().split(s, words)) == 2
    assert CaptionSegmenter(["小太阳"]).split(s, words) == [s]
    words[0]["end_time"] = 500
    assert CaptionSegmenter().split(s, words) == [s]


@pytest.fixture
def caption_job(repository):
    job, _ = repository.create_or_get_job(
        "https://h5.48.cn/2019appshare/memberLiveShare/index.html?id=991100", "991100"
    )
    source, words = sample()
    raw = {
        "output": {
            "transcripts": [
                {
                    "sentences": [
                        {
                            "begin_time": 200,
                            "end_time": 8200,
                            "text": source.text,
                            "words": words,
                        }
                    ]
                }
            ]
        }
    }
    repository.save_asr_raw(job.id, json.dumps(raw))
    repository.replace_transcript(job.id, [source])
    repository.mark_completed(job.id)
    return job, source


async def test_boundary_snap_matches_selected_subtitle_mode(
    repository, settings, caption_job
):
    job, source = caption_job
    ffmpeg = AsyncMock(spec=FFmpegRunner)
    ffmpeg.detect_silence.return_value = []
    service = ClipBoundaryService(settings, repository, ffmpeg)
    request = {
        "job_id": job.id,
        "manifest_url": "https://idol-vod.48.cn/replay.m3u8",
        "duration_ms": 10000,
        "boundary": "start",
        "target_ms": 6550,
    }
    zh = await service.suggest(**request, use_captions=True)
    assert zh.sentence_ms == zh.suggested_ms == 6500
    assert zh.sentence_sequence == source.sequence
    original = await service.suggest(**request)
    assert original.sentence_ms is None and original.suggested_ms == 6550
    ffmpeg.detect_silence.assert_awaited_once()


def test_web_track_and_srt_agree_without_replacing_original(
    repository, settings, caption_job
):
    job, source = caption_job
    with TestClient(
        create_app(settings, ApplicationServices(repository=repository))
    ) as c:
        track = c.get(f"/api/jobs/{job.id}/playback-track").json()
        assert track["subtitles"][0]["zh"] == source.text
        cues = track["captions"]
        assert len(cues) == 3
        srt = c.get(f"/jobs/{job.id}/transcript.srt").text
        assert [block.splitlines()[-1] for block in srt.strip().split("\n\n")] == [
            item["zh"] for item in cues
        ]
        assert source.text in c.get(f"/jobs/{job.id}/transcript.srt?original=true").text
    assert repository.get_all_transcript(job.id) == [source]


def test_truncated_last_word_preserves_sentence():
    source, words = sample()
    partial = source.model_copy(update={"end_ms": 6200})
    assert CaptionSegmenter().split(partial, words[:2]) == [partial]


@pytest.mark.parametrize("layout", ["portrait", "landscape"])
def test_clip_cut_uses_cue_start_and_skips_deleted_words(layout):
    from pocket48_summarizer.media.overlays import build_clip_overlay

    source, words = sample()
    track = CaptionSegmenter().split(source, words)
    document = build_clip_overlay(
        width=1920 if layout == "landscape" else 1080,
        height=1080 if layout == "landscape" else 1920,
        output_layout=layout,
        clip_start_ms=3500,
        clip_end_ms=6400,
        subtitle_mode="zh",
        include_danmaku=False,
        font_name="Noto Sans CJK SC",
        transcript=track,
        translations={},
        danmaku=[],
    )
    assert "书包" not in document.content and "配饰" not in document.content
    assert "装饰" in document.content
    assert "0:00:00.00,0:00:02.50" in document.content
