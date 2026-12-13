import itertools
from decimal import ROUND_HALF_UP, Decimal

from ..repository import digest
from .selection import select
from .signals import Signals


def score(event, count, points, prefs):
    complete = (event["has_setup"] + event["has_outcome"]) / 2
    quality = 0.5 + 0.25 * min(2, count - 1)
    raw = 35 * event["interest"] / 4 + 15 * complete + 10 * quality
    raw = raw * 100 / 60 if points is None else raw + points
    category = event["category"]
    raw += 5 * ((category in prefs["prefer"]) - (category in prefs["avoid"]))
    return max(
        0, min(100, int(Decimal(str(raw)).quantize(Decimal(1), rounding=ROUND_HALF_UP)))
    )


def valid_span(rows, category):
    length = max(r["end_ms"] for r in rows) - rows[0]["start_ms"]
    low, high = (10000, 360000) if category == "singing" else (3000, 120000)
    return (
        low <= length <= high
        and len(rows) <= 20
        and all(
            b["start_ms"] - a["end_ms"] <= 30000 for a, b in itertools.pairwise(rows)
        )
    )


def merge(events, lookup):
    kept = []
    for ev in sorted(
        events,
        key=lambda e: (-e["interest"], -int(e["has_setup"]) - int(e["has_outcome"])),
    ):
        refs = set(ev["refs"])
        rows = sorted((lookup[i] for i in refs), key=lambda r: r["index"])
        if not valid_span(rows, ev["category"]):
            continue
        for current, original, combined in kept:
            a, b = original[0]["start_ms"], max(r["end_ms"] for r in original)
            x, y = rows[0]["start_ms"], max(r["end_ms"] for r in rows)
            iou = (min(b, y) - max(a, x)) / (max(b, y) - min(a, x))
            ids = set(current["refs"])
            if current["category"] != ev["category"]:
                if ids == refs and iou >= 0.9:
                    break
                continue
            if iou < 0.5 or (
                current["anchor"] != ev["anchor"]
                and len(ids & refs) * 2 < len(ids | refs)
            ):
                continue
            union = sorted(
                {r["id"]: r for r in combined + rows}.values(), key=lambda r: r["index"]
            )
            if valid_span(union, ev["category"]):
                combined[:] = union
            break
        else:
            kept.append((ev, rows, rows.copy()))
    return kept


def rank(
    jid,
    version,
    segments,
    events,
    comments,
    prefs,
    duration,
    config,
    *,
    diagnostics=None,
):
    signals = Signals(comments, duration, config["width"], config["lag"])
    lookup = {r["id"]: r for r in segments}
    picks = []
    for ev, _, rows in merge(events, lookup):
        core = [r["id"] for r in rows]
        for left, flag in [(True, "has_setup"), (False, "has_outcome")]:
            if ev[flag]:
                continue
            index = rows[0]["index"] - 1 if left else rows[-1]["index"] + 1
            if not 0 <= index < len(segments):
                continue
            neighbor = segments[index]
            gap = (
                rows[0]["start_ms"] - neighbor["end_ms"]
                if left
                else neighbor["start_ms"] - max(r["end_ms"] for r in rows)
            )
            extended = [neighbor, *rows] if left else [*rows, neighbor]
            if (
                0 <= gap
                and gap <= 2000
                and gap + neighbor["end_ms"] - neighbor["start_ms"] <= 8000
                and valid_span(extended, ev["category"])
            ):
                rows = extended
        start, end = rows[0]["start_ms"], max(r["end_ms"] for r in rows)
        points, ids = signals.best(start, end)
        value = score(ev, len(core), points if signals.windows else None, prefs)
        strong = ev["interest"] >= 3 and (ev["has_setup"] or ev["has_outcome"])
        if ev["interest"] < 2 or (value < 40 and not strong):
            continue
        suffix = f"（关联弹幕 {len(ids)} 条）" if ids else ""
        h = {
            "id": "h_" + digest([jid, version, ev["category"], core])[:32],
            "title": ev["title"].strip(),
            "category": ev["category"],
            "score": value,
            "reason": ev["reason"].strip()[: 160 - len(suffix)] + suffix,
            "start_ms": start,
            "end_ms": end,
            "needs_review": True,
            "evidence_segment_ids": [r["id"] for r in rows],
            "evidence_danmaku_ids": ids,
            "evidence_excerpt": lookup[ev["anchor"]]["text"][:120],
        }
        picks.append(
            ((-value, -ev["interest"], start, h["id"]), h, strong and points < 7)
        )
    picks.sort(key=lambda item: item[0])
    if config.get("fusion") == "v2":
        result = select(picks, prefs, duration)
        if picks and not result and diagnostics is not None:
            diagnostics["empty_reason"] = "review_budget_too_small"
        return result
    protected = {h["id"] for _, h, _ in [p for p in picks if p[2]][:3]}
    selected = protected.copy()
    for _, h, _ in picks:
        if len(selected) < 30:
            selected.add(h["id"])
    return [h for _, h, _ in picks if h["id"] in selected]
