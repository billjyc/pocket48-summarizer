"""Select intact clips under a source-time budget, independent of model calls."""

from collections import Counter

PERCENT = {"compact": 10, "standard": 20, "extended": 30}
MAX_PICKS = 30


def union_ms(intervals):
    total = end = 0
    for a, b in sorted(intervals):
        total += max(0, b - max(a, end))
        end = max(b, end)
    return total


def select(picks, prefs, duration):
    """Apply category pressure only during selection. Keep original display scores."""
    budget = duration * PERCENT[prefs["review_budget"]] // 100
    chosen = set()
    spans = []
    counts = Counter()
    remaining = list(picks)
    # Reserve up to three places for strong events with little audience activity.
    protected_ids = {clip["id"] for _, clip, _ in [p for p in picks if p[2]][:3]}

    def priority(item):
        key, clip, _ = item
        category = clip["category"]
        penalty = counts[category] * (2 if category in prefs["prefer"] else 4)
        return (clip["id"] not in protected_ids, key[0] + penalty, key)

    while remaining and len(chosen) < MAX_PICKS:
        candidate = min(remaining, key=priority)
        remaining.remove(candidate)
        _, clip, _ = candidate
        interval = (clip["start_ms"], clip["end_ms"])
        if union_ms([*spans, interval]) > budget:
            continue
        chosen.add(clip["id"])
        spans.append(interval)
        counts[clip["category"]] += 1
    return [clip for _, clip, _ in picks if clip["id"] in chosen]
