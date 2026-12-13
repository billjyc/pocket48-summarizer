import re
import unicodedata
from collections import Counter, defaultdict
from statistics import median


def normalize(text):
    return re.sub(
        r"(.)\1{3,}",
        r"\1\1\1",
        "".join(unicodedata.normalize("NFKC", text).casefold().split()),
    )


def vote(text):
    negative = any(x in text for x in ("不好听", "没意思", "不精彩"))
    rest = text.replace("不好听", "").replace("不精彩", "")
    positive = any(x in rest for x in ("好听", "精彩", "笑死"))
    return int(positive) - int(negative)


def volume(rows):
    return 0.6 * len(rows) + 0.4 * len({user for _, user, _, _ in rows if user})


def clip(x):
    return min(1, max(0, x))


class Signals:
    def __init__(self, comments, duration, width, lag):
        self.width = width
        self.count = (duration + width - 1) // width
        self.windows = defaultdict(list)
        last = {}
        users, texts = Counter(), Counter()
        for row in comments:
            t = max(0, row["video_ms"] - lag)
            w = t // width
            user = normalize(row["nickname"])
            text = normalize(row["text"])
            if (
                not text
                or t - last.get((user, text), -10000) < 10000
                or users[w, user] >= 2
                or texts[w, text] >= 3
            ):
                continue
            last[user, text] = t
            users[w, user] += 1
            texts[w, text] += 1
            self.windows[w].append((t, user, vote(text), row["item_id"]))
        self.values = {k: volume(v) for k, v in self.windows.items()}

    def best(self, start, end):
        best = (0, [])
        for w in range(start // self.width, (end - 1) // self.width + 1):
            rows = [r for r in self.windows.get(w, ()) if start <= r[0] < end]
            if not rows:
                continue
            baseline = median(
                [
                    self.values.get(i, 0)
                    for i in range(max(0, w - 6), min(self.count, w + 7))
                    if i != w
                ]
                or [0]
            )
            x = volume(rows)
            prev = self.values.get(w - 1, 0)
            growth = clip((x - prev) / max(3, prev)) if w else 0
            activity = (
                0.75 * clip((x - baseline) / max(3, 2 * baseline)) + 0.25 * growth
            )
            votes = {}
            unique = {}
            for _, user, v, item in rows:
                if user:
                    unique.setdefault(user, item)
                    if v:
                        votes.setdefault(user, v)
            if len(rows) < 3 or len(unique) < 2:
                activity = min(activity, 0.25)
            points = 25 * activity + 15 * clip(sum(votes.values()) / max(3, len(votes)))
            ids = list(dict.fromkeys([*unique.values(), *(r[3] for r in rows)]))[:20]
            if not best[1] or points > best[0]:
                best = (points, ids)
        return best
