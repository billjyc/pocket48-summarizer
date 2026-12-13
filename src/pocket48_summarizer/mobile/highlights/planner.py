from ..repository import encode
from ..worker import StageFailure


def segments(c, jid, version, count):
    rows = []
    total = 0
    for r in c.execute(
        """SELECT segment_id,start_ms,end_ms,text FROM mobile_segments
        WHERE job_id=? AND version=? ORDER BY start_ms,channel_id,ordinal""",
        (jid, version),
    ):
        total += len(r["text"].encode())
        if total > 64 * 6400 or len(rows) >= 64 * 200:
            raise StageFailure(False, code="highlight_budget_exceeded")
        rows.append(
            {
                "id": r[0],
                "start_ms": r[1],
                "end_ms": r[2],
                "text": r[3],
                "index": len(rows),
            }
        )
    if not rows or len(rows) != count:
        raise StageFailure(False, code="evidence_expired")
    return rows


def windows(rows):
    pieces = []
    for row in rows:
        text = row["text"]
        while text:
            size = min(len(text), 6000)
            while len(encode(text[:size]).encode()) > 6000:
                size //= 2
            pieces.append((row, text[:size]))
            text = text[size:]

    def item(i, main):
        return {"id": f"r{i}", "main": main, "text": pieces[i][1]}

    blocks = []
    first = 0
    while first < len(pieces):
        stop = first
        size = 2
        while stop < min(first + 200, len(pieces)):
            extra = len(encode(item(stop, True)).encode()) + 1
            if stop > first and (
                size + extra > 6400
                or pieces[stop][0]["end_ms"] - pieces[first][0]["start_ms"] > 360000
            ):
                break
            size += extra
            stop += 1
        indices = list(range(first, stop))
        for i in (first - 1, stop, first - 2, stop + 1):
            if 0 <= i < len(pieces):
                extra = len(encode(item(i, False)).encode()) + 1
                if size + extra <= 7000:
                    indices.append(i)
                    size += extra
        indices.sort()
        offered = [item(i, first <= i < stop) for i in indices]
        blocks.append(
            (
                encode(offered),
                {f"r{i}": pieces[i][0]["id"] for i in indices},
                {f"r{i}" for i in range(first, stop)},
            )
        )
        first = stop
        if len(blocks) > 64:
            raise StageFailure(False, code="highlight_budget_exceeded")
    return blocks
