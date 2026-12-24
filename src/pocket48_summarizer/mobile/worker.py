"""Leased, single-slot execution for mobile analysis. No replay media dependencies."""

from __future__ import annotations

import asyncio
import fcntl
import json
import logging
import secrets
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Protocol

from pydantic import TypeAdapter, ValidationError

from ..config import Settings
from ..errors import AppError
from ..runtime_lock import shared_runtime_lock
from . import authorization, budget
from .highlights.storage import latest
from .repository import DAY, HOUR, MobileRepository, cancel_job, digest, encode
from .safety_gate import restore_gate_active
from .schemas import MAX_BODY, Highlight, Provenance, Summary
from .store import ObjectStore

log = logging.getLogger(__name__)
LEASE = 90_000
MODULE = {
    "transcribing": "transcript",
    "normalizing": "transcript",
    "summarizing": "summary",
    "highlighting": "highlights",
}


class StageFailure(Exception):
    """Adapter has confirmed the operation ended. Never include provider payloads."""

    def __init__(
        self, retryable: bool, *, safe_to_repeat: bool = False, code: str = ""
    ):
        self.code = code
        self.retryable = retryable
        self.safe_to_repeat = safe_to_repeat


class AuthorizationHold(Exception):
    """A transient authorization/safety hold: keep the job queued for retry."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


class AnalysisAdapter(Protocol):
    # execute must resume the same operation after lease loss, never blindly resubmit.
    provenance: Provenance
    sample_rates: tuple[int, ...]
    channels: tuple[int, ...]
    highlights: bool

    async def execute(self, stage: str, operation_id: str, inputs: dict) -> dict: ...


def next_stage(c, row):
    if row["state"] in MODULE:
        return row["state"]
    if json.loads(row["modules_json"])["highlights"] == "pending" and latest(
        c, row["id"]
    ):
        return "highlighting"
    done = {
        r[0]
        for r in c.execute(
            "SELECT kind FROM mobile_artifacts WHERE job_id=?", (row["id"],)
        )
    }
    return next(name for name in MODULE if name not in done)


def validate_output(stage, value, inputs):
    if stage in ("transcribing", "normalizing"):
        if not isinstance(value, dict) or len(encode(value).encode()) > MAX_BODY:
            raise ValueError("Invalid checkpoint")
        return value
    if stage == "summarizing":
        model = Summary.model_validate(value)
        intervals = model.chapters
        output = model.model_dump()
    else:
        intervals = TypeAdapter(list[Highlight]).validate_python(value["highlights"])
        if len(intervals) > 100 or len({x.id for x in intervals}) != len(intervals):
            raise ValueError("Invalid highlights")
        bounds = inputs.get("segment_bounds")
        segments = set(
            bounds
            if bounds is not None
            else inputs["normalizing"].get("segment_ids", [])
        )
        comments = {item["item_id"] for item in inputs["danmaku"]}
        for x in intervals:
            if not segments.issuperset(
                x.evidence_segment_ids
            ) or not comments.issuperset(x.evidence_danmaku_ids):
                raise ValueError("Unknown evidence")
            if bounds is not None and (
                not x.needs_review
                or not x.evidence_segment_ids
                or any(
                    not x.start_ms <= bounds[i][0] < bounds[i][1] <= x.end_ms
                    for i in x.evidence_segment_ids
                )
            ):
                raise ValueError("Invalid highlight span")
        output = {"highlights": [x.model_dump(exclude_none=True) for x in intervals]}
    if any(
        not x.start_ms < x.end_ms <= inputs["source"]["duration_ms"] for x in intervals
    ):
        raise ValueError("Invalid interval")
    if stage != "highlighting" and len(encode(output).encode()) > MAX_BODY - 8192:
        raise ValueError("Oversized module")
    return output


def fit_snapshot(snapshot):
    """Reduce optional content without turning a valid result into an empty one."""
    picks = snapshot["highlights"]
    if len(encode(snapshot).encode()) <= MAX_BODY:
        return
    for pick in picks:
        pick.pop("evidence_excerpt", None)
    if len(encode(snapshot).encode()) <= MAX_BODY:
        return
    snapshot["warnings"].append("highlights_truncated")
    while len(picks) > 1 and len(encode(snapshot).encode()) > MAX_BODY:
        picks.pop()
    if len(encode(snapshot).encode()) > MAX_BODY:
        raise StageFailure(False, code="result_too_large")


def verify_evidence(c, jid, inputs, output):
    record = inputs["highlight_run"]
    current = latest(c, jid)
    if not current or current["run_no"] != record["run_no"]:
        return False
    cfg = json.loads(record["config_json"])
    version = cfg["scan"]["version"]
    ids = sorted({i for x in output["highlights"] for i in x["evidence_segment_ids"]})
    for start in range(0, len(ids), 200):
        batch = ids[start : start + 200]
        placeholders = ",".join("?" for _ in batch)
        rows = c.execute(
            f"""SELECT segment_id,start_ms,end_ms FROM mobile_segments
              WHERE job_id=? AND version=? AND segment_id IN ({placeholders})""",
            (jid, version, *batch),
        ).fetchall()
        if len(rows) != len(batch) or any(
            inputs["segment_bounds"][i] != (a, b) for i, a, b in rows
        ):
            return False
    times = {
        r["item_id"]: max(0, r["video_ms"] - cfg["lag"]) for r in inputs["danmaku"]
    }
    return all(
        x["start_ms"] <= times[i] < x["end_ms"]
        for x in output["highlights"]
        for i in x["evidence_danmaku_ids"]
    )


class MobileWorker:
    def __init__(
        self,
        settings: Settings,
        repo: MobileRepository,
        store: ObjectStore,
        adapter: AnalysisAdapter | None,
        *,
        safety_gate: bool = False,
    ):
        self.settings = settings
        self.repo = repo
        self.store = store
        self.adapter = adapter
        self.safety_gate = safety_gate
        self.owner = secrets.token_hex(16)
        self.tasks = []
        self._lock_handle = None
        budget.ensure(self.repo.db, settings, self.repo.clock())

    def _acquire_instance_lock(self):
        path: Path = self.settings.mobile_worker_lock_path
        path.parent.mkdir(parents=True, exist_ok=True)
        handle = path.open("a+", encoding="utf-8")
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            handle.close()
            raise RuntimeError(
                "Another MobileWorker instance is already running"
            ) from exc
        return handle

    def _release_instance_lock(self):
        handle = self._lock_handle
        if handle is None:
            return
        self._lock_handle = None
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally:
            handle.close()

    async def start(self):
        if self.tasks:
            return
        lock = self._acquire_instance_lock()
        try:
            await asyncio.to_thread(
                budget.recover_after_restart, self.repo.db, self.repo.clock()
            )
            if self.safety_gate or restore_gate_active(self.settings):
                self.safety_gate = True
                tasks = [
                    asyncio.create_task(
                        self._hold_for_safety_gate(),
                        name="pocket48-mobile-restore-gate",
                    )
                ]
            else:
                tasks = [
                    asyncio.create_task(
                        self._loop(self.cleanup, 600),
                        name="pocket48-mobile-cleanup",
                    )
                ]
                if self.adapter:
                    tasks.append(
                        asyncio.create_task(
                            self._loop(self.run_one, 2),
                            name="pocket48-mobile-worker",
                        )
                    )
        except BaseException:
            try:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
            finally:
                lock.close()
            raise
        self._lock_handle = lock
        self.tasks = tasks

    async def stop(self):
        tasks = list(self.tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.tasks.clear()
        self._release_instance_lock()

    async def wait(self):
        if not self.tasks:
            raise RuntimeError("Mobile worker has not been started")
        done, _ = await asyncio.wait(
            self.tasks, return_when=asyncio.FIRST_COMPLETED
        )
        for task in done:
            if task.cancelled():
                raise RuntimeError(
                    "Mobile worker task was cancelled unexpectedly"
                )
            exception = task.exception()
            if exception is not None:
                raise RuntimeError(
                    "Mobile worker task exited unexpectedly"
                ) from exception
        raise RuntimeError("Mobile worker task exited unexpectedly")

    async def _hold_for_safety_gate(self):
        while True:
            await asyncio.sleep(3600)

    async def _loop(self, operation, idle):
        while True:
            try:
                if restore_gate_active(self.settings):
                    self.safety_gate = True
                elif (
                    not self.settings.worker_maintenance_path.exists()
                    and await operation()
                ):
                    continue
            except (OSError, sqlite3.Error, AppError, RuntimeError, ValueError) as exc:
                log.error(
                    "Mobile %s failed: %s", operation.__name__, type(exc).__name__
                )
            await asyncio.sleep(idle)

    def claim(self):
        if self.safety_gate or restore_gate_active(self.settings):
            self.safety_gate = True
            return None
        with (
            shared_runtime_lock(self.settings.worker_operation_lock_path),
            self.repo.transaction() as c,
        ):
            if self.settings.worker_maintenance_path.exists():
                return None
            now = self.repo.clock()
            slot = c.execute("SELECT * FROM mobile_slots WHERE id=1").fetchone()
            if slot["job_id"]:
                if slot["lease_until_ms"] > now:
                    return None
                row = c.execute(
                    "SELECT * FROM mobile_jobs WHERE id=?", (slot["job_id"],)
                ).fetchone()
                if row["state"] == "cancelling":
                    # A lost runner may have submitted remotely before shutdown.
                    c.execute(
                        """UPDATE mobile_stages SET submit_state='unknown'
                        WHERE job_id=? AND submit_state='submitting'""",
                        (row["id"],),
                    )
                    cancel_job(c, row, now)
                    self.release(c)
                    return None
            else:
                blocked = c.execute("""SELECT job_id FROM mobile_stages
                    WHERE stage='transcribing' AND submit_state IN ('unknown','submitted','submitting')
                    LIMIT 1""").fetchone()
                restricted = blocked[0] if blocked else None
                row = c.execute(
                    """SELECT * FROM mobile_jobs WHERE state='queued' AND next_run_ms<=?
                    AND (? IS NULL OR id=?) ORDER BY next_run_ms,created_ms,id LIMIT 1""",
                    (now, restricted, restricted),
                ).fetchone()
                if not row:
                    return None
            jid = row["id"]
            stage = next_stage(c, row)
            try:
                authorization.verify_job_authorization(
                    c, self.settings, jid, stage=stage
                )
            except authorization.GrantRefused as exc:
                if authorization.is_permanent_refusal(exc.code):
                    self.refuse(c, row, stage, exc, now)
                    return None
                if exc.code == "restore_safety_gate":
                    self.safety_gate = True
                    return None
                # Transient gate/storage refusal: roll back this claim and leave
                # the queued job for a later retry instead of failing it.
                raise StageFailure(True, code=exc.code) from exc
            epoch = slot["epoch"] + 1
            modules = json.loads(row["modules_json"])
            modules[MODULE[stage]] = "running"
            c.execute(
                "UPDATE mobile_slots SET job_id=?,epoch=?,lease_until_ms=? WHERE id=1",
                (jid, epoch, now + LEASE),
            )
            c.execute(
                """UPDATE mobile_jobs SET state=?,modules_json=?,lease_owner=?,lease_until_ms=?,
                epoch=?,revision=revision+1,updated_ms=? WHERE id=?""",
                (stage, encode(modules), self.owner, now + LEASE, epoch, now, jid),
            )
            last = c.execute(
                """SELECT attempt,submit_state FROM mobile_stages
                WHERE job_id=? AND stage=? ORDER BY attempt DESC LIMIT 1""",
                (jid, stage),
            ).fetchone()
            attempt = last["attempt"] if last else 1
            fresh = last and (
                last["submit_state"] == "failed"
                or (
                    stage == "highlighting"
                    and last["submit_state"] in ("completed", "cancelled")
                )
            )
            if fresh:
                attempt += 1
            op = f"{jid}/{stage}/{attempt}"
            if not last or fresh:
                identity = [row["audio_json"], row["options_json"], row["source_json"]]
                if stage == "highlighting":
                    current = latest(c, jid)
                    if current:
                        identity.extend([current["run_no"], current["rank_digest"]])
                c.execute(
                    """INSERT INTO mobile_stages(job_id,stage,attempt,input_digest,adapter_version,
                    submit_state,started_ms) VALUES(?,?,?,?,?,'pending',?)""",
                    (
                        jid,
                        stage,
                        attempt,
                        digest(identity),
                        self.adapter.provenance.model_dump_json(),
                        now,
                    ),
                )
            return jid, stage, epoch, attempt, op

    def refuse(self, c, row, stage, exc, now):
        """Persist an explicit terminal state when the worker refuses authorization.

        A queued reanalysis that the grant scope cannot execute must never stay
        queued forever: keep any published result_version intact and mark the
        job failed/partial_failed so by-live queries fall back to visible history.
        """
        jid = row["id"]
        modules = json.loads(row["modules_json"])
        if stage in MODULE:
            modules[MODULE[stage]] = "failed"
        state = (
            "partial_failed"
            if row["result_version"] > 0 or stage == "summarizing"
            else "failed"
        )
        error = {
            "code": exc.code or "authorization_refused",
            "message": exc.message or "当前授权范围不包含请求能力",
            "retryable": False,
            "request_id": secrets.token_hex(16),
        }
        c.execute(
            """UPDATE mobile_jobs SET state=?,modules_json=?,error_json=?,failed_stage=?,
            revision=revision+1,updated_ms=?,next_run_ms=?,lease_owner=NULL,
            lease_until_ms=NULL WHERE id=?""",
            (
                state,
                encode(modules),
                encode(error),
                stage,
                now,
                now,
                jid,
            ),
        )
        c.execute(
            """UPDATE mobile_stages SET submit_state='failed',ended_ms=?
            WHERE job_id=? AND stage=? AND submit_state='pending'""",
            (now, jid, stage),
        )
        slot = c.execute("SELECT job_id FROM mobile_slots WHERE id=1").fetchone()
        if slot is not None and slot["job_id"] == jid:
            self.release(c)
        log.warning(
            "Mobile claim refused: job=%s stage=%s code=%s",
            jid,
            stage,
            error["code"],
        )

    def inputs(self, jid, stage):
        with closing(self.repo.db.connect()) as c:
            job = c.execute("SELECT * FROM mobile_jobs WHERE id=?", (jid,)).fetchone()
            data = {
                k: json.loads(job[k + "_json"]) for k in ("source", "audio", "options")
            }
            if stage == "transcribing":
                data["object_key"] = self.repo.upload(
                    c, job["owner_id"], job["upload_id"]
                )["object_key"]
            for row in c.execute(
                "SELECT kind,payload_json FROM mobile_artifacts WHERE job_id=? AND kind IN ('transcribing','normalizing','summarizing')",
                (jid,),
            ):
                data[row["kind"]] = json.loads(row["payload_json"])
            if stage == "highlighting":
                data["danmaku"] = [
                    dict(x)
                    for x in c.execute(
                        """SELECT item_id,nickname,text,
                    time_ms+? AS video_ms FROM mobile_danmaku WHERE job_id=?
                    AND time_ms+? >=0 AND time_ms+? <? ORDER BY time_ms,seq""",
                        (
                            job["danmaku_offset_ms"],
                            jid,
                            job["danmaku_offset_ms"],
                            job["danmaku_offset_ms"],
                            data["source"]["duration_ms"],
                        ),
                    )
                ]
            return data

    @staticmethod
    def release(c):
        c.execute("UPDATE mobile_slots SET job_id=NULL,lease_until_ms=NULL WHERE id=1")

    def owned(self, c, jid, epoch, now):
        return c.execute(
            """SELECT j.* FROM mobile_jobs j JOIN mobile_slots s
            ON j.id=s.job_id AND j.epoch=s.epoch WHERE j.id=? AND j.lease_owner=? AND j.epoch=?
            AND j.lease_until_ms>? AND s.lease_until_ms>?""",
            (jid, self.owner, epoch, now, now),
        ).fetchone()

    def renew(self, jid, epoch):
        with self.repo.transaction() as c:
            now = self.repo.clock()
            row = self.owned(c, jid, epoch, now)
            if not row:
                return False
            c.execute(
                "UPDATE mobile_slots SET lease_until_ms=? WHERE id=1", (now + LEASE,)
            )
            c.execute(
                "UPDATE mobile_jobs SET lease_until_ms=? WHERE id=?", (now + LEASE, jid)
            )
            return row["state"] != "cancelling"

    def finish(self, claim, inputs, output, failure):
        jid, stage, epoch, attempt, _ = claim
        with self.repo.transaction() as c:
            now = self.repo.clock()
            row = self.owned(c, jid, epoch, now)
            if not row:
                return
            cancelled = row["state"] == "cancelling"
            outcome = "cancelled" if cancelled else "failed" if failure else "completed"
            if (
                stage == "highlighting"
                and not failure
                and not cancelled
                and inputs.get("highlight_run")
            ) and not verify_evidence(c, jid, inputs, output):
                failure = StageFailure(False, code="invalid_highlight_evidence")
                outcome = "failed"
            if stage == "transcribing":
                previous = c.execute(
                    "SELECT submit_state FROM mobile_stages WHERE job_id=? AND stage=? AND attempt=?",
                    (jid, stage, attempt),
                ).fetchone()[0]
                if (cancelled and previous in ("submitting", "submitted")) or (
                    failure
                    and failure.code
                    in (
                        "remote_outcome_unknown",
                        "asr_poll_timeout",
                        "result_fetch_failed",
                    )
                ):
                    outcome = "unknown"
                if outcome != "unknown":
                    c.execute(
                        """UPDATE mobile_stages SET submit_state='failed',ended_ms=?
                        WHERE job_id=? AND stage=? AND attempt<? AND submit_state IN ('submitted','unknown')""",
                        (now, jid, stage, attempt),
                    )
            c.execute(
                """UPDATE mobile_stages SET submit_state=?,ended_ms=?
                WHERE job_id=? AND stage=? AND attempt=?""",
                (
                    outcome,
                    now,
                    jid,
                    stage,
                    attempt,
                ),
            )
            self.release(c)
            if cancelled:
                cancel_job(c, row, now)
                return
            if row["state"] != stage:
                raise RuntimeError("Unexpected stage")
            modules = json.loads(row["modules_json"])
            warnings = json.loads(row["warnings_json"])
            error = None
            current = latest(c, jid) if stage == "highlighting" else None
            rerun = current and current["base_version"] > 0
            if stage == "summarizing" and inputs["normalizing"].get("count") == 0:
                modules["highlights"] = "skipped"
            if current and not failure:
                warnings = [
                    w
                    for w in warnings
                    if w
                    not in (
                        "no_candidates",
                        "below_threshold",
                        "review_budget_too_small",
                        "no_semantic_events",
                        "highlights_truncated",
                    )
                ]
                if "outside" in inputs:
                    warnings = [
                        w for w in warnings if not w.startswith("danmaku_outside:")
                    ]
                    if inputs["outside"]:
                        warnings.append(f"danmaku_outside:{inputs['outside']}")
            if failure:
                modules[MODULE[stage]] = "failed"
                state = (
                    "partial_failed"
                    if row["result_version"] or stage == "summarizing"
                    else "failed"
                )
                error = {
                    "code": failure.code or stage + "_failed",
                    "message": "分析阶段失败",
                    "retryable": failure.retryable,
                    "request_id": secrets.token_hex(16),
                }
            else:
                c.execute(
                    "INSERT INTO mobile_artifacts VALUES(?,?,?,0,?,?)",
                    (
                        jid,
                        stage,
                        current["run_no"] if current else 1,
                        encode(output),
                        digest(output),
                    ),
                )
                modules[MODULE[stage]] = (
                    "running" if stage == "transcribing" else "completed"
                )
                state = (
                    "completed"
                    if stage == "highlighting"
                    or (stage == "summarizing" and modules["highlights"] == "skipped")
                    else "queued"
                )
            # 音频对象只在 transcribing 阶段使用；normalizing 结束后（无论成功或可重试失败）
            # 后续阶段都只依赖已落库的 ASR 产物，可以立即清理，避免可重试失败留下无期限残留。
            cleanup_at = None
            if stage == "normalizing":
                cleanup_at = now
            elif stage == "transcribing" and failure and failure.code not in (
                "remote_outcome_unknown",
                "asr_poll_timeout",
                "result_fetch_failed",
            ):
                cleanup_at = now + DAY if failure.retryable else now
            if cleanup_at is not None:
                c.execute(
                    "UPDATE mobile_uploads SET cleanup_after_ms=? WHERE id=?",
                    (cleanup_at, row["upload_id"]),
                )
            version = row["result_version"]
            if modules["summary"] == "completed" and not (
                failure and (rerun or failure.code == "result_too_large")
            ):
                silent = inputs.get("normalizing", {}).get("count") == 0
                if silent:
                    modules["summary"] = "skipped"
                version += 1
                highlights = (
                    output["highlights"]
                    if stage == "highlighting" and not failure
                    else []
                )
                if stage == "highlighting" and not failure and not highlights:
                    warnings.append("no_candidates")
                    if inputs.get("empty_reason"):
                        warnings.append(inputs["empty_reason"])
                snapshot = dict(
                    schema_version=1,
                    job_id=jid,
                    result_version=version,
                    **inputs["source"],
                    time_base="source_video_ms",
                    summary=output if stage == "summarizing" else inputs["summarizing"],
                    highlights=highlights,
                    modules=modules,
                    provenance={
                        **self.adapter.provenance.model_dump(),
                        **(
                            {"llm_model": "not_run", "prompt_version": "not_run"}
                            if silent
                            else {}
                        ),
                    },
                    warnings=warnings,
                )
                if current:
                    previous = json.loads(
                        c.execute(
                            "SELECT payload_json FROM mobile_results WHERE job_id=? AND result_version=?",
                            (jid, row["result_version"]),
                        ).fetchone()[0]
                    )
                    snapshot["provenance"] = previous["provenance"]
                    if not failure:
                        c.execute(
                            "UPDATE mobile_highlight_runs SET published_version=? WHERE job_id=? AND run_no=?",
                            (version, jid, current["run_no"]),
                        )
                fit_snapshot(snapshot)
                c.execute(
                    "INSERT INTO mobile_results VALUES(?,?,?,?)",
                    (jid, version, encode(snapshot), now),
                )
            c.execute(
                """UPDATE mobile_jobs SET state=?,modules_json=?,error_json=?,failed_stage=?,
                revision=revision+1,updated_ms=?,next_run_ms=?,result_version=?,warnings_json=?,
                lease_owner=NULL,lease_until_ms=NULL WHERE id=?""",
                (
                    state,
                    encode(modules),
                    encode(error) if error else None,
                    stage if failure else None,
                    now,
                    now,
                    version,
                    encode(warnings),
                    jid,
                ),
            )
            ledger_stage = {
                "transcribing": "asr",
                "summarizing": "summary",
                "highlighting": "highlight",
            }.get(stage)
            if ledger_stage:
                budget.freeze_stage(c, jid, ledger_stage, now)

    def verify_paid_execution(self, jid: str, stage: str) -> None:
        if self.safety_gate or restore_gate_active(self.settings):
            self.safety_gate = True
            raise AuthorizationHold("restore_safety_gate", "恢复安全门禁生效：付费分析已暂停")
        with closing(self.repo.db.connect()) as c:
            try:
                authorization.verify_job_authorization(
                    c, self.settings, jid, stage=stage
                )
            except authorization.GrantRefused as exc:
                if authorization.is_permanent_refusal(exc.code):
                    raise StageFailure(False, code=exc.code) from exc
                if exc.code == "restore_safety_gate":
                    self.safety_gate = True
                raise AuthorizationHold(exc.code, exc.message) from exc

    def defer(self, claim, hold: AuthorizationHold):
        """Roll a claimed stage back to queued without executing or failing it."""
        jid, stage, epoch, _, _ = claim
        with self.repo.transaction() as c:
            now = self.repo.clock()
            row = self.owned(c, jid, epoch, now)
            if not row:
                return
            modules = json.loads(row["modules_json"])
            if stage in MODULE and modules.get(MODULE[stage]) == "running":
                modules[MODULE[stage]] = "pending"
            c.execute(
                """UPDATE mobile_jobs SET state='queued',modules_json=?,
                revision=revision+1,updated_ms=?,next_run_ms=?,
                lease_owner=NULL,lease_until_ms=NULL WHERE id=?""",
                (encode(modules), now, now, jid),
            )
            self.release(c)
            log.warning(
                "Mobile stage deferred for authorization: job=%s stage=%s code=%s",
                jid,
                stage,
                hold.code,
            )

    async def run_one(self):
        if not self.adapter:
            return False
        reconcile = getattr(self.adapter, "reconcile", None)
        if reconcile and await reconcile(self.repo):
            return False
        try:
            claim = await asyncio.to_thread(self.claim)
        except StageFailure as exc:
            log.warning("Mobile claim refused: code=%s", exc.code)
            return False
        if not claim:
            return False
        jid, stage, epoch, _, op = claim
        inputs = await asyncio.to_thread(self.inputs, jid, stage)
        output = failure = None
        if await asyncio.to_thread(self.renew, jid, epoch):
            try:
                await asyncio.to_thread(self.verify_paid_execution, jid, stage)
            except AuthorizationHold as hold:
                await asyncio.to_thread(self.defer, claim, hold)
                return False
            except StageFailure as exc:
                failure = exc
            if failure is None:
                execute_claim = getattr(self.adapter, "execute_claim", None)
                task = asyncio.create_task(
                    execute_claim(self, claim, inputs)
                    if execute_claim
                    else self.adapter.execute(stage, op, inputs)
                )
                try:
                    deadline = (
                        asyncio.get_running_loop().time()
                        + self.settings.dashscope_timeout_seconds
                    )
                    while not task.done():
                        remaining = deadline - asyncio.get_running_loop().time()
                        if remaining <= 0:
                            task.cancel()
                            # Unknown outcome. Reclaim with the same operation id.
                            log.warning("Mobile stage timed out: %s", stage)
                            return False
                        done, _ = await asyncio.wait(
                            [task], timeout=min(5, remaining)
                        )
                        if not done and not await asyncio.to_thread(
                            self.renew, jid, epoch
                        ):
                            task.cancel()
                            break
                    if task.done() and not task.cancelled():
                        value = task.result()
                        output = await asyncio.to_thread(
                            validate_output, stage, value, inputs
                        )
                    else:
                        failure = StageFailure(True)
                except StageFailure as exc:
                    failure = exc
                except (
                    ValidationError,
                    ValueError,
                    TypeError,
                    KeyError,
                    RuntimeError,
                    OSError,
                ) as exc:
                    log.error(
                        "Mobile adapter %s failed: %s", stage, type(exc).__name__
                    )
                    failure = StageFailure(False)
                finally:
                    if not task.done():
                        task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
        if failure:
            log.warning(
                "Mobile stage failed: stage=%s code=%s retryable=%s",
                stage,
                failure.code or f"{stage}_failed",
                failure.retryable,
            )
        try:
            await asyncio.to_thread(self.finish, claim, inputs, output, failure)
        except StageFailure as exc:
            # The publication transaction rolled back. Retain the previous snapshot.
            await asyncio.to_thread(self.finish, claim, inputs, None, exc)
        return True

    def due(self):
        with self.repo.transaction() as c:
            now = self.repo.clock()
            rows = c.execute(
                """SELECT id,object_key,delete_attempts,cleanup_recheck FROM mobile_uploads
                WHERE cleanup_after_ms<=? AND grant_until_ms+300000<=?
                AND coalesce(retain_until_ms,0)<=?
                AND NOT EXISTS(SELECT 1 FROM mobile_jobs j JOIN mobile_stages s ON j.id=s.job_id
                  WHERE j.upload_id=mobile_uploads.id AND s.stage='transcribing'
                  AND s.submit_state IN ('unknown','submitting','submitted'))
                ORDER BY cleanup_after_ms LIMIT 20""",
                (now, now, now),
            ).fetchall()
            c.executemany(
                """UPDATE mobile_uploads SET state='deleting',cleanup_after_ms=?,
                revision=revision+1 WHERE id=?""",
                ((now + 600000, r["id"]) for r in rows),
            )
            return rows

    def deleted(self, row, success):
        with self.repo.transaction() as c:
            now = self.repo.clock()
            delay = min(HOUR, 60000 * 2 ** min(row["delete_attempts"], 6))
            # 清理阶段持久化在 cleanup_recheck：首次成功删除后置 1 并安排一次 +1 天
            # 迟到 PUT 复查；复查成功后清 0 并停止调度。进程重启时只看持久化状态，
            # 不依赖仅在内存中保留的领取前 state。
            was_recheck = bool(row["cleanup_recheck"])
            if success:
                next_state = "deleted"
                next_recheck = 0 if was_recheck else 1
                next_cleanup = None if was_recheck else now + DAY
            else:
                next_state = "deleting"
                next_recheck = 1 if was_recheck else 0
                next_cleanup = now + delay
            c.execute(
                """UPDATE mobile_uploads SET state=?,cleanup_recheck=?,
                delete_attempts=delete_attempts+1,cleanup_after_ms=?
                WHERE id=? AND state='deleting'""",
                (next_state, next_recheck, next_cleanup, row["id"]),
            )

    def expire_data(self):
        with self.repo.transaction() as c:
            now = self.repo.clock()
            c.execute(
                "DELETE FROM mobile_highlight_actions WHERE expires_ms<=?", (now,)
            )
            c.execute("DELETE FROM mobile_tokens WHERE expires_ms<=?", (now,))
            c.execute("DELETE FROM mobile_limits WHERE at_ms<=?", (now - DAY,))
            # Never remove idempotency records while a live resource still exists.
            c.execute(
                """DELETE FROM mobile_actions WHERE expires_ms<=?
                AND NOT EXISTS (SELECT 1 FROM mobile_jobs WHERE id=resource_id)
                AND NOT EXISTS (SELECT 1 FROM mobile_uploads WHERE id=resource_id)""",
                (now,),
            )
            old = c.execute(
                """SELECT id,updated_ms FROM mobile_jobs j
                WHERE state IN ('completed','cancelled','failed','partial_failed')
                AND coalesce((SELECT min(created_ms) FROM mobile_results WHERE job_id=j.id),updated_ms)<=? AND NOT EXISTS (SELECT 1 FROM mobile_stages s
                    WHERE s.job_id=j.id AND s.submit_state IN ('unknown','submitting','submitted'))
                AND (updated_ms<=? OR EXISTS (SELECT 1 FROM mobile_artifacts WHERE job_id=j.id)
                    OR EXISTS (SELECT 1 FROM mobile_danmaku WHERE job_id=j.id))
                ORDER BY updated_ms LIMIT 20""",
                (now - 30 * DAY, now - 90 * DAY),
            ).fetchall()
            for row in old:
                if row["updated_ms"] <= now - 90 * DAY:
                    c.execute("DELETE FROM mobile_jobs WHERE id=?", (row["id"],))
                else:
                    c.execute(
                        "DELETE FROM mobile_segments WHERE job_id=?", (row["id"],)
                    )
                    c.execute(
                        "DELETE FROM mobile_summary_nodes WHERE job_id=?", (row["id"],)
                    )
                    c.execute(
                        "DELETE FROM mobile_artifacts WHERE job_id=?", (row["id"],)
                    )
                    c.execute(
                        "DELETE FROM mobile_highlight_blocks WHERE job_id=?",
                        (row["id"],),
                    )
                    c.execute(
                        "DELETE FROM mobile_highlight_runs WHERE job_id=?", (row["id"],)
                    )
                    c.execute("DELETE FROM mobile_danmaku WHERE job_id=?", (row["id"],))
            c.execute(
                """DELETE FROM mobile_uploads WHERE state='deleted'
                AND cleanup_recheck=0 AND cleanup_after_ms IS NULL
                AND created_ms<=?
                AND NOT EXISTS (SELECT 1 FROM mobile_jobs WHERE upload_id=mobile_uploads.id)""",
                (now - 90 * DAY,),
            )
            return c.execute("""SELECT state,count(*),sum(coalesce(actual_bytes, size_bytes))
                FROM mobile_uploads GROUP BY state""").fetchall()

    async def cleanup(self):
        for state, count, size in await asyncio.to_thread(self.expire_data):
            log.info("Mobile objects state=%s count=%d bytes=%d", state, count, size)
        for row in await asyncio.to_thread(self.due):
            try:
                await self.store.delete(row["object_key"])
            except (OSError, AppError) as exc:
                log.warning("Mobile cleanup failed: %s", type(exc).__name__)
                await asyncio.to_thread(self.deleted, row, False)
            else:
                await asyncio.to_thread(self.deleted, row, True)
