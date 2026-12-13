"""Select independent work without replaying a possibly billed request."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Pending:
    fresh: list[int]
    retry: list[int]
    unknown: list[int]
    exhausted: list[int]


def classify(c, key, missing):
    attempts = {}
    frozen = set()
    for i, state in c.execute(
        """SELECT block_no,state FROM mobile_highlight_calls
              WHERE job_id=? AND scan_digest=?""",
        key,
    ):
        attempts[i] = attempts.get(i, 0) + 1
        if state in ("calling", "unknown"):
            frozen.add(i)
        elif state == "done":
            # A lost successful payload cannot safely be regenerated.
            attempts[i] = 2
    pending = Pending([], [], [], [])
    for i in missing:
        if i in frozen:
            pending.unknown.append(i)
        elif i not in attempts:
            pending.fresh.append(i)
        elif attempts[i] == 1:
            pending.retry.append(i)
        else:
            pending.exhausted.append(i)
    return pending


def can_resume(c, jid):
    row = c.execute(
        """SELECT scan_digest,paid FROM mobile_highlight_runs
        WHERE job_id=? ORDER BY run_no DESC LIMIT 1""",
        (jid,),
    ).fetchone()
    if not row or not row["paid"]:
        return False
    key = (jid, row["scan_digest"])
    missing = [
        r[0]
        for r in c.execute(
            """SELECT block_no FROM mobile_highlight_blocks
        WHERE job_id=? AND scan_digest=? AND payload_json IS NULL""",
            key,
        )
    ]
    pending = classify(c, key, missing)
    return bool(pending.fresh or pending.retry)
