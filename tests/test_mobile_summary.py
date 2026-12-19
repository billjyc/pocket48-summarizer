import asyncio
from types import SimpleNamespace

import pytest

from pocket48_summarizer.config import Settings
from pocket48_summarizer.mobile import summary
from pocket48_summarizer.mobile.worker import StageFailure


@pytest.mark.parametrize("limit,topics,expected", [(1, 1, 41), (3, 1, 41), (3, 3, 6)])
async def test_long_summary_keeps_complete_layer(monkeypatch, limit, topics, expected):
    rows = [
        {
            "segment_id": f"s{i}",
            "start_ms": i * 360000,
            "end_ms": (i + 1) * 360000,
            "ordinal": i,
            "text": "直播",
        }
        for i in range(41)
    ]

    async def db(fn, cursor):
        return rows[cursor[1] + 1 : cursor[1] + 33]

    active = peak = 0
    calls = []

    async def fake_node(run, client, version, level, index, items):
        nonlocal active, peak
        active += 1
        peak = max(active, peak)
        await asyncio.sleep(0.001 if index % 3 == 0 else 0)
        active -= 1
        calls.append((level, index))
        return {
            "overview": f"level{level}",
            "chapters": [
                {
                    "title": str(i),
                    "description": "内容",
                    "start_ms": items[0]["start_ms"],
                    "end_ms": items[-1]["end_ms"],
                    "evidence": [x["id"] for x in items],
                }
                for i in range(topics if level == 0 else 1)
            ],
        }

    monkeypatch.setattr(summary, "node", fake_node)
    monkeypatch.setattr(summary, "OpenAICompatibleClient", lambda *_: None)
    adapter = SimpleNamespace(
        settings=Settings(_env_file=None, mobile_summary_concurrency=limit),
        transport=None,
    )
    result = await summary.summarize(
        adapter, SimpleNamespace(db=db), {"transcript_version": 1}
    )
    assert peak == limit and len(set(calls)) == len(calls) == 48
    assert result["overview"] == "level2"
    chapters = result["chapters"]
    assert len(chapters) == expected
    assert [x["start_ms"] for x in chapters] == [
        i * 360000 * (8 if expected == 6 else 1) for i in range(expected)
    ]
    assert chapters[-1]["end_ms"] == 41 * 360000
    assert all("evidence" not in x for x in chapters)


async def test_wave_drains_peers_on_failure(monkeypatch):
    finished = []

    async def fake_node(run, client, version, level, index, items):
        if index == 0:
            raise StageFailure(True, code="summary_invalid")
        await asyncio.sleep(0)
        finished.append(index)

    monkeypatch.setattr(summary, "node", fake_node)
    with pytest.raises(StageFailure) as error:
        await summary.run_wave(None, None, 1, 0, [], [[], []])
    assert error.value.code == "summary_invalid"
    assert finished == [1]


async def test_wave_cancellation_stops_all_requests(monkeypatch):
    started = asyncio.Event()
    active = set()

    async def fake_node(run, client, version, level, index, items):
        active.add(index)
        if len(active) == 3:
            started.set()
        try:
            await asyncio.Event().wait()
        finally:
            active.remove(index)

    monkeypatch.setattr(summary, "node", fake_node)
    task = asyncio.create_task(summary.run_wave(None, None, 1, 0, [], [[], [], []]))
    await asyncio.wait_for(started.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not active


async def test_summary_uses_raised_output_token_limit(monkeypatch):
    rows = [
        {
            "segment_id": "s0",
            "start_ms": 0,
            "end_ms": 1000,
            "ordinal": 0,
            "text": "直播",
        }
    ]

    async def db(fn, cursor):
        return rows[cursor[1] + 1 : cursor[1] + 33]

    captured = {}

    def fake_client(settings, http):
        captured["settings"] = settings
        return object()

    async def fake_node(run, client, version, level, index, items):
        return {
            "overview": "概述",
            "chapters": [
                {
                    "title": "章节",
                    "description": "内容",
                    "start_ms": 0,
                    "end_ms": 1000,
                    "evidence": ["s0"],
                }
            ],
        }

    monkeypatch.setattr(summary, "OpenAICompatibleClient", fake_client)
    monkeypatch.setattr(summary, "node", fake_node)
    adapter = SimpleNamespace(
        settings=Settings(_env_file=None, mobile_summary_concurrency=1),
        transport=None,
    )
    result = await summary.summarize(
        adapter, SimpleNamespace(db=db), {"transcript_version": 1}
    )
    settings = captured["settings"]
    assert settings.llm_max_output_tokens == 8192
    assert settings.llm_token_limit_field == "max_completion_tokens"
    assert settings.external_retry_attempts == 1
    assert result["overview"] == "概述"
