"""Derived Chinese display cues. Source evidence and translation IDs stay intact."""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from dataclasses import dataclass

from ..models import TranscriptSegment

_CLAUSE = re.compile(
    r"以及|然后|但是|所以|因为|如果|其实|还有|就是|还是|不过|而且|已经|"
    r"可以|发现|不知道|真的|一个人|[我你他她](们|还|要|有|就|也|又|想|只|会|这个|觉得|以为)"
)
_ENDINGS = ("的时候", "的话", "之后", "一下", "之前", "啊", "呢", "吧", "呀", "了")
_MIN_MS = 800


@dataclass(frozen=True, slots=True)
class _Word:
    start: int
    end: int
    text: str
    punctuation: str


def _verified_words(source: TranscriptSegment, words: object) -> list[_Word]:
    # Never infer timing by dividing a sentence evenly. Older records may lack
    # words, or be manually corrected, truncated or in a different time base.
    if not isinstance(words, list) or not 2 <= len(words) <= 512:
        return []
    result = []
    previous = source.start_ms
    for w in words:
        if not isinstance(w, dict):
            return []
        start = w.get("start_ms", w.get("begin_time"))
        end = w.get("end_ms", w.get("end_time"))
        text, punctuation = w.get("text"), w.get("punctuation", "")
        if (
            type(start) is not int
            or type(end) is not int
            or not previous <= start < end <= source.end_ms
            or not isinstance(text, str)
            or not text.strip()
            or not isinstance(punctuation, str)
        ):
            return []
        result.append(_Word(start, end, text + punctuation, punctuation))
        previous = end
    if (
        result[0].start != source.start_ms
        or previous != source.end_ms
        or "".join(w.text for w in result).strip() != source.text.strip()
    ):
        return []
    return result


def _break_cost(text: str, offset: int, left: _Word, right: _Word) -> float | None:
    if left.punctuation.strip():
        return 0
    if right.start - left.end >= 300:
        cost = 0.6
    elif _CLAUSE.match(text, offset):
        cost = 4.0
    elif text.endswith(_ENDINGS, 0, offset):
        cost = 5.0
    else:
        return None
    if (
        text[offset - 1] in "的在和给就把很跟到将对让从为会"
        or text[offset] in "的啊呢呀吧哦了"
    ):
        cost += 8
    return cost


def _score(width: float, seconds: float) -> float:
    # Soft limits: prefer a complete phrase to a forced cut at a fixed width.
    return (
        1.55
        + 0.022 * (width - 11) ** 2
        + 0.65 * max(0, width - 17) ** 2
        + 1.6 * max(0, seconds - 4.5) ** 2
        + 5 * max(0, 1.25 - seconds) ** 2
        + 0.55 * max(0, 4 - width) ** 2
        + 3.5 * max(0, width / seconds - 7) ** 2
    )


class CaptionSegmenter:
    def __init__(self, terms: Iterable[str] = ()):
        self.terms = frozenset(t for t in terms if len(t) > 1)

    def split(
        self, source: TranscriptSegment, words: object
    ) -> list[TranscriptSegment]:
        tokens = _verified_words(source, words)
        if not tokens:
            return [source]
        text = "".join(w.text for w in tokens)
        protected = set()
        for term in self.terms:
            pos = text.find(term)
            while pos >= 0:
                protected.update(range(pos + 1, pos + len(term)))
                pos = text.find(term, pos + 1)
        edges = {0: 0.0}
        offsets = [0]
        widths = [0.0]
        pauses = [0]
        for j, word in enumerate(tokens, 1):
            offsets.append(offsets[-1] + len(word.text))
            widths.append(
                widths[-1] + sum(0.55 if c.isascii() else 1 for c in word.text)
            )
            if j == len(tokens):
                break
            pauses.append(pauses[-1] + int(tokens[j].start - word.end >= 650))
            if offsets[j] not in protected:
                cost = _break_cost(text, offsets[j], word, tokens[j])
                if cost is not None:
                    edges[j] = cost
        edges[len(tokens)] = 0.0
        # Find the lowest-cost path through actual word boundaries. Prefix sums
        # keep the work bounded even when every token has punctuation.
        punctuation = [0]
        for k in range(len(tokens)):
            punctuation.append(punctuation[-1] + int(k > 0 and edges.get(k) == 0))
        best = {0: (0.0, 0)}
        for j, cost in edges.items():
            choice = None
            for i, (score, _) in best.items():
                ms = tokens[j - 1].end - tokens[i].start
                if ms < _MIN_MS:
                    continue
                skipped = punctuation[j - 3] - punctuation[i + 4] if j - i >= 8 else 0
                value = (
                    score
                    + cost
                    + _score(widths[j] - widths[i], ms / 1000)
                    + 1.6 * skipped
                    + 5 * (pauses[j - 1] - pauses[i])
                )
                if choice is None or value < choice[0]:
                    choice = (value, i)
            if choice:
                best[j] = choice
        j = len(tokens)
        if j not in best or best[j][1] == 0:
            return [source]
        cues = []
        while j:
            i = best[j][1]
            end = tokens[j - 1].end
            if cues and cues[-1].start_ms - end <= 160:
                end = cues[-1].start_ms
            cues.append(
                source.model_copy(
                    update={
                        "start_ms": tokens[i].start,
                        "end_ms": end,
                        "text": text[offsets[i] : offsets[j]].strip(),
                    }
                )
            )
            j = i
        return cues[::-1]

    def web_track(
        self, original: list[TranscriptSegment], raw: str | None
    ) -> list[TranscriptSegment]:
        if not raw:
            return original
        try:
            payload = json.loads(raw)
            transcripts = payload.get("output", payload)["transcripts"]
            sentences = {
                (s.get("begin_time", s.get("start_time")), s.get("end_time")): s.get(
                    "words"
                )
                for channel in transcripts
                for s in channel.get("sentences", [])
            }
        except (ValueError, KeyError, TypeError, AttributeError):
            return original
        return [
            cue
            for s in original
            for cue in self.split(s, sentences.get((s.start_ms, s.end_ms)))
        ]
