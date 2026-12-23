import asyncio
import json
import re
from contextvars import ContextVar

import httpx
from pydantic import ValidationError

from ...clients.llm import OpenAICompatibleClient
from ...errors import AppError
from .. import budget
from ..repository import Problem, digest, encode
from ..worker import StageFailure
from .evidence import EvidenceError, request_for
from .fusion import rank
from .models import IndexedScan, Scan
from .planner import segments, windows
from .recovery import classify
from .storage import SYSTEM, config, initial, mapped

_http_status = ContextVar("highlight_status", default=None)
_request_id = ContextVar("highlight_request_id", default=None)
_usage = ContextVar("highlight_usage", default=None)
# Reasoning tokens count toward max_completion_tokens; 1536 truncated both R2 blocks.
HIGHLIGHT_MAX_OUTPUT_TOKENS = 8192
# Keep the 64-block job cap reachable with the raised per-block output reservation.
HIGHLIGHT_MAX_RESERVED_TOKENS = 1_200_000


async def usage(response):
    _http_status.set(response.status_code)
    request_id = response.headers.get("x-request-id") or response.headers.get(
        "x-dashscope-request-id"
    )
    if request_id and re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", request_id):
        _request_id.set(request_id)
    await response.aread()
    try:
        data = response.json().get("usage", {})
        _usage.set(
            {
                k: v
                for k, v in data.items()
                if k in ("prompt_tokens", "completion_tokens", "total_tokens")
                and type(v) is int
            }
        )
    except (ValueError, AttributeError):
        _usage.set(None)


def parse(response, aliases, main):
    events = []
    order = {name: i for i, name in enumerate(aliases)}
    for event in Scan.model_validate(response).events:
        if not event.title.strip() or not event.reason.strip():
            raise EvidenceError("empty_description")
        if event.anchor not in main:
            raise EvidenceError("anchor_outside_main")
        if any(ref not in order for ref in event.refs):
            raise EvidenceError("reference_outside_block")
        if event.anchor not in event.refs:
            raise EvidenceError("anchor_missing")
        if len(set(event.refs)) != len(event.refs):
            raise EvidenceError("duplicate_reference")
        if event.refs != sorted(event.refs, key=order.__getitem__):
            raise EvidenceError("reference_order")
        events.append(
            {
                **event.model_dump(),
                "anchor": aliases[event.anchor],
                "refs": list(dict.fromkeys(aliases[r] for r in event.refs)),
            }
        )
    return events


def prepare(c, key, blocks, costs):
    cached = {}
    missing = []
    for i, (payload, _, _) in enumerate(blocks):
        args = (*key, i)
        c.execute(
            "INSERT OR IGNORE INTO mobile_highlight_blocks VALUES(?,?,?,?,NULL)",
            (*args, digest(payload)),
        )
        row = c.execute(
            "SELECT * FROM mobile_highlight_blocks WHERE job_id=? AND scan_digest=? AND block_no=?",
            args,
        ).fetchone()
        if row["input_digest"] != digest(payload):
            raise StageFailure(False, code="plan_unavailable")
        if row["payload_json"] is not None:
            cached[i] = json.loads(row["payload_json"])
        else:
            missing.append(i)
    if c.execute(
        "SELECT 1 FROM mobile_highlight_calls WHERE job_id=? AND scan_digest<>? AND state IN ('calling','unknown')",
        key,
    ).fetchone():
        raise StageFailure(False, code="highlight_outcome_unknown")
    pending = classify(c, key, missing)
    if pending.unknown:
        raise StageFailure(False, code="highlight_outcome_unknown")
    if pending.exhausted:
        raise StageFailure(False, code="highlight_invalid")
    missing = pending.fresh
    count, total = c.execute(
        "SELECT count(*),coalesce(sum(reserved),0) FROM mobile_highlight_calls WHERE job_id=?",
        (key[0],),
    ).fetchone()
    if (
        count + len(missing) > 64
        or total + sum(costs[i] for i in missing) > HIGHLIGHT_MAX_RESERVED_TOKENS
    ):
        raise StageFailure(False, code="highlight_budget_exceeded")
    return cached, missing


async def dispatch(indices, one):
    """Run each block at most once with three slots, drain active peers on failure."""
    todo = iter(indices)
    active = set()
    failure = None
    try:
        while True:
            while failure is None and len(active) < 3:
                index = next(todo, None)
                if index is None:
                    break
                active.add(asyncio.create_task(one(index)))
            if not active:
                break
            done, _ = await asyncio.wait(active, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                active.remove(task)
                try:
                    task.result()
                except asyncio.CancelledError:
                    raise
                except BaseException as exc:
                    if failure is None:
                        failure = exc
        if failure is not None:
            raise failure
    except asyncio.CancelledError:
        for task in active:
            task.cancel()
        raise
    finally:
        if active:
            await asyncio.gather(*active, return_exceptions=True)


def diagnostic(exc, status):
    if isinstance(exc, (TimeoutError, httpx.TimeoutException)) or isinstance(
        exc.__cause__, httpx.TimeoutException
    ):
        return "timeout"
    if isinstance(exc.__cause__, httpx.RequestError) or isinstance(
        exc, httpx.RequestError
    ):
        return "transport"
    if status and status != 200:
        return "http_error"
    if isinstance(exc, EvidenceError):
        return str(exc)
    if isinstance(exc, ValidationError):
        return "schema_invalid"
    if isinstance(exc, AppError):
        return exc.code
    return "evidence_invalid"


async def scan(adapter, run, record, blocks):
    key = (run.jid, record["scan_digest"])
    settings = adapter.settings.model_copy(
        update={
            "external_retry_attempts": 1,
            "llm_max_output_tokens": HIGHLIGHT_MAX_OUTPUT_TOKENS,
            "llm_token_limit_field": "max_completion_tokens",
        }
    )
    timeout = min(
        settings.mobile_highlight_timeout_seconds, settings.llm_timeout_seconds
    )
    use_indices = (
        json.loads(record["config_json"])["scan"].get("evidence") == "indexed-v2"
    )
    model = IndexedScan if use_indices else Scan
    overhead = HIGHLIGHT_MAX_OUTPUT_TOKENS + 256
    if settings.llm_response_format == "json_schema":
        overhead += len(encode(model.model_json_schema()).encode())

    def previous_failures(c):
        return dict(
            c.execute(
                """SELECT block_no,failure_code FROM mobile_highlight_diagnostics
            WHERE job_id=? AND scan_digest=? AND attempt=1 AND failure_code IS NOT NULL""",
                key,
            )
        )

    def reserve(c, i, cost_micros):
        args = (*key, i)
        states = [
            r[0]
            for r in c.execute(
                "SELECT state FROM mobile_highlight_calls WHERE job_id=? AND scan_digest=? AND block_no=?",
                args,
            )
        ]
        if states:
            if any(state in ("calling", "unknown") for state in states):
                raise StageFailure(False, code="highlight_outcome_unknown")
            raise StageFailure(False, code="highlight_invalid")
        attempt = 1
        call_key = (
            f"highlight:{run.jid}:{key[1]}:b{i}:a{attempt}:r{record['run_no']}"
        )
        budget.reserve(
            c,
            settings,
            job_id=run.jid,
            stage="highlight",
            call_key=call_key,
            cost_micros=cost_micros,
            now=run.repo.clock(),
        )
        c.execute(
            "INSERT INTO mobile_highlight_calls VALUES(?,?,?,?,?,?,'calling',?,?,NULL,NULL)",
            (*args, attempt, record["run_no"], run.epoch, costs[i], run.repo.clock()),
        )
        return attempt, call_key

    def finish(
        c,
        i,
        attempt,
        call_key,
        state,
        result,
        metadata,
        status,
        request_id,
        reason,
    ):
        args = (*key, i)
        c.execute(
            """UPDATE mobile_highlight_calls SET state=?,ended_ms=?,usage_json=?
                  WHERE job_id=? AND scan_digest=? AND block_no=? AND attempt=?""",
            (
                state,
                run.repo.clock(),
                encode(metadata) if metadata else None,
                *args,
                attempt,
            ),
        )
        c.execute(
            "INSERT INTO mobile_highlight_diagnostics VALUES(?,?,?,?,?,?,?)",
            (*args, attempt, status, request_id, reason),
        )
        if state == "done":
            c.execute(
                "UPDATE mobile_highlight_blocks SET payload_json=? WHERE job_id=? AND scan_digest=? AND block_no=?",
                (encode(result), *args),
            )
        actual = budget.usage_actual_micros(settings, metadata)
        if actual is None:
            budget.freeze_key(c, call_key, run.repo.clock())
        else:
            budget.settle_key(c, call_key, actual, run.repo.clock(), settings)

    async with httpx.AsyncClient(
        transport=adapter.transport, trust_env=False, event_hooks={"response": [usage]}
    ) as http:
        client = OpenAICompatibleClient(settings, http)

        async def one(i):
            payload, aliases, main = blocks[i]
            request = requests[i]
            system_prompt = request.system if request else SYSTEM
            if request:
                payload = request.payload
            cost_micros = budget.llm_quote_micros(settings, system_prompt, payload)
            attempt, call_key = await run.db(reserve, i, cost_micros)
            _usage.set(None)
            _http_status.set(None)
            _request_id.set(None)
            try:
                async with asyncio.timeout(timeout):
                    answer = await client.chat_json(
                        system_prompt=system_prompt,
                        user_prompt=payload,
                        response_model=model,
                    )
                result = (
                    request.parse(answer) if request else parse(answer, aliases, main)
                )
            except (
                AppError,
                KeyError,
                ValueError,
                TypeError,
                TimeoutError,
                httpx.RequestError,
            ) as exc:
                http_status = _http_status.get()
                reason = diagnostic(exc, http_status)
                unknown = reason in ("timeout", "transport") or (
                    http_status is not None and http_status >= 500
                )
                await run.db(
                    finish,
                    i,
                    attempt,
                    call_key,
                    "unknown" if unknown else "failed",
                    None,
                    _usage.get(),
                    http_status,
                    _request_id.get(),
                    reason,
                )
                if unknown:
                    raise StageFailure(False, code="highlight_outcome_unknown") from exc
                if http_status == 429:
                    raise StageFailure(False, code="highlight_rate_limited") from exc
                if http_status != 200:
                    raise StageFailure(False, code="highlight_request_failed") from exc
                raise StageFailure(False, code="highlight_invalid") from exc
            await run.db(
                finish,
                i,
                attempt,
                call_key,
                "done",
                result,
                _usage.get(),
                _http_status.get(),
                _request_id.get(),
                None,
            )

        failures = await run.db(previous_failures) if use_indices else {}
        requests = [
            request_for(block, failures.get(i)) if use_indices else None
            for i, block in enumerate(blocks)
        ]
        costs = [
            overhead + len(req.system.encode()) + len(req.payload.encode())
            if req
            else overhead + len(SYSTEM.encode()) + len(blocks[i][0].encode())
            for i, req in enumerate(requests)
        ]
        cached, missing = await run.db(prepare, key, blocks, costs)
        if not missing:
            return [event for i in range(len(blocks)) for event in cached[i]]
        if not record["paid"]:
            raise StageFailure(False, code="plan_unavailable")
        await dispatch(missing, one)
        cached, missing = await run.db(prepare, key, blocks, costs)
        if missing:
            raise StageFailure(False, code="highlight_invalid")
        return [event for i in range(len(blocks)) for event in cached[i]]


async def highlight(adapter, run, plan):
    cfg = config(adapter.settings, plan)
    try:
        record = await run.db(initial, run, cfg)
    except Problem as exc:
        raise StageFailure(False, code=exc.code) from exc
    frozen = json.loads(record["config_json"])
    if "evidence" not in frozen["scan"]:
        cfg = config(adapter.settings, plan, legacy=True)
    if frozen.get("fusion") == "v1":
        cfg["fusion"] = "v1"
    if frozen != cfg:
        raise StageFailure(False, code="plan_unavailable")
    version = plan["transcript_version"]
    rows = await run.db(segments, run.jid, version, plan["segment_count"])
    blocks = await asyncio.to_thread(windows, rows)
    events = await scan(adapter, run, record, blocks)
    duration = run.inputs["source"]["duration_ms"]
    comments = mapped(
        json.loads(record["comments_json"]), run.inputs["danmaku"], duration
    )
    run.inputs["danmaku"] = comments
    run.inputs["highlight_run"] = record
    selected = json.loads(record["comments_json"])
    if selected["mode"] != "original":
        run.inputs["outside"] = len(selected.get("items", [])) - len(comments)
    run.inputs["empty_reason"] = "below_threshold" if events else "no_semantic_events"
    diagnostics = {}
    picks = await asyncio.to_thread(
        rank,
        run.jid,
        version,
        rows,
        events,
        comments,
        json.loads(record["preferences_json"]),
        duration,
        cfg,
        diagnostics=diagnostics,
    )
    run.inputs.update(diagnostics)
    run.inputs["segment_bounds"] = {r["id"]: (r["start_ms"], r["end_ms"]) for r in rows}
    return {"highlights": picks}
