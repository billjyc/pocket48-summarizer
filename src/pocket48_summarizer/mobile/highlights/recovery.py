"""Select independent work without replaying a possibly billed request.

Every logical block may produce at most one provider request. Any block that
already has a call row (done without payload, failed, calling or unknown) is
terminal for dispatch purposes and is never sent again.
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class Pending:
    fresh: list[int]
    retry: list[int]
    unknown: list[int]
    exhausted: list[int]


def classify(c, key, missing):
    states = {}
    for i, state in c.execute(
        """SELECT block_no,state FROM mobile_highlight_calls
              WHERE job_id=? AND scan_digest=?""",
        key,
    ):
        if state in ("calling", "unknown"):
            states[i] = "unknown"
        elif i not in states:
            states[i] = state
    pending = Pending([], [], [], [])
    for i in missing:
        state = states.get(i)
        if state is None:
            pending.fresh.append(i)
        elif state == "unknown":
            pending.unknown.append(i)
        else:
            # failed, or done without a cached payload: terminal, never replay.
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
    return bool(pending.fresh) and not pending.unknown and not pending.exhausted
