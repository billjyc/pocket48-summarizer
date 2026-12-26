"""Mobile-only ASR. Never fetch the audio or persist provider URLs."""

import asyncio
import json
import logging
import re
import tempfile
from contextlib import contextmanager

import httpx
import ijson

from ..clients.dashscope import DashScopeClient
from ..clients.member_catalog import MemberCatalogClient
from ..errors import AppError
from ..glossary import MemberCatalogService
from ..repository import JobRepository
from ..vocabulary import VocabularyManager
from . import budget
from .asr_refusals import definite_rejection
from .repository import HOUR, digest, encode
from .schemas import Provenance
from .summary import summarize
from .worker import StageFailure


class Run:
    def __init__(self, worker, claim, inputs):
        self.worker = worker
        self.repo = worker.repo
        self.jid, self.stage, self.epoch, self.attempt, self.op = claim
        self.inputs = inputs

    @contextmanager
    def write(self):
        with self.repo.transaction() as c:
            row = self.worker.owned(c, self.jid, self.epoch, self.repo.clock())
            if not row or row["state"] != self.stage:
                raise StageFailure(False, code="lease_lost")
            yield c

    async def db(self, fn, *args):
        def execute():
            with self.write() as c:
                return fn(c, *args)

        return await asyncio.to_thread(execute)

    def stage_update(self, c, state, remote=None):
        c.execute(
            """UPDATE mobile_stages SET submit_state=?,remote_id=coalesce(?,remote_id)
            WHERE job_id=? AND stage=? AND attempt=?""",
            (state, remote, self.jid, self.stage, self.attempt),
        )

    def warning(self, c, message):
        row = c.execute(
            "SELECT warnings_json FROM mobile_jobs WHERE id=?", (self.jid,)
        ).fetchone()
        warnings = json.loads(row[0])
        if message not in warnings:
            c.execute(
                "UPDATE mobile_jobs SET warnings_json=?,revision=revision+1 WHERE id=?",
                (encode([*warnings, message]), self.jid),
            )


class MobileAnalysis:
    sample_rates = (44100, 48000)
    channels = (1, 2)
    highlights = False
    transport = None

    def __init__(self, settings, store, *, glossary: JobRepository | None = None):
        self.glossary = glossary
        self._vocabulary_lock = asyncio.Lock()
        if not (
            store
            and settings.dashscope_api_key
            and settings.llm_api_key
            and settings.llm_model
            and settings.dashscope_asr_model == "paraformer-v2"
            and settings.dashscope_base_url.startswith("https://")
            and (settings.llm_base_url or "").startswith("https://")
            and settings.mobile_result_host.endswith(".aliyuncs.com")
        ):
            raise ValueError("Mobile analysis configuration incomplete")
        self.highlights = settings.mobile_highlights_enabled
        self.settings = settings
        self.store = store
        self.provenance = Provenance(
            asr_model=settings.dashscope_asr_model,
            llm_model=settings.llm_model,
            prompt_version="mobile-summary-v1",
        )

    async def _vocabulary_id(self, client: DashScopeClient) -> str | None:
        if not self.settings.dashscope_vocabulary_enabled or self.glossary is None:
            return None
        async with self._vocabulary_lock:
            # A mobile-only worker has no legacy catalogue refresh loop.
            log = logging.getLogger(__name__)
            try:
                catalog = MemberCatalogClient(self.settings, client.client)
                await MemberCatalogService(
                    self.settings, self.glossary, catalog
                ).sync_if_due()
            except AppError as exc:
                log.warning("Member refresh unavailable (%s), using saved terms", exc.code)
            try:
                active = await VocabularyManager(
                    self.settings, self.glossary, client
                ).ensure_current()
                return active.vocabulary_id if active else None
            except AppError as exc:
                log.warning("Mobile glossary unavailable (%s), using last active ID", exc.code)
                return self.glossary.get_glossary_sync_state().active_vocabulary_id

    def prepare(self, run, c):
        config = {
            **self.provenance.model_dump(),
            "region": self.settings.mobile_oss_region,
            "endpoint": digest(self.settings.dashscope_base_url),
            "language": "zh",
            "channel": 0,
            "normalization": 1,
            "llm_endpoint": digest(self.settings.llm_base_url),
        }
        audio = run.inputs["audio"]
        key = digest([run.jid, audio["audio_sha256"], config])
        mapping = digest([key, run.inputs["source"], audio])
        c.execute(
            """INSERT OR IGNORE INTO mobile_analysis_plans
            (job_id,config_json,asr_digest,mapping_digest,summary_digest,deadline_ms)
            VALUES(?,?,?,?,?,0)""",
            (run.jid, encode(config), key, mapping, digest([mapping, config])),
        )
        plan = c.execute(
            "SELECT * FROM mobile_analysis_plans WHERE job_id=?", (run.jid,)
        ).fetchone()
        if plan["mapping_digest"] != mapping:
            raise StageFailure(False, code="plan_unavailable")
        return plan

    async def execute_claim(self, worker, claim, inputs):
        run = Run(worker, claim, inputs)
        if run.stage == "highlighting":
            from .highlights.scan import highlight

            plan = await run.db(
                lambda c: c.execute(
                    "SELECT * FROM mobile_analysis_plans WHERE job_id=?", (run.jid,)
                ).fetchone()
            )
            if not plan or not plan["segment_count"]:
                raise StageFailure(False, code="evidence_expired")
            return await highlight(self, run, plan)
        plan = await run.db(lambda c: self.prepare(run, c))
        if run.stage == "transcribing":
            if plan["raw_version"] is None:
                await self.transcribe(run, plan)
            return {"raw": True}
        if run.stage == "normalizing":
            if plan["transcript_version"] is not None:
                return {"count": plan["segment_count"]}
            return await asyncio.to_thread(normalize, run, plan["raw_version"])
        if run.stage == "summarizing":
            if plan["segment_count"] == 0:
                return {"overview": "所选音轨未检测到可识别的语音。", "chapters": []}
            return await summarize(self, run, plan)
        raise StageFailure(False)

    async def reconcile(self, repo):
        def unresolved():
            with repo.transaction() as c:
                return c.execute("""SELECT s.job_id,s.remote_id,j.state,j.upload_id FROM mobile_stages s
                    JOIN mobile_jobs j ON s.job_id=j.id WHERE s.stage='transcribing'
                    AND s.submit_state IN ('unknown','submitted') AND j.state IN ('cancelled','failed')
                    ORDER BY s.attempt DESC LIMIT 1""").fetchone()

        row = await asyncio.to_thread(unresolved)
        if not row:
            return False
        remote = row["remote_id"]
        if not remote:
            return True
        endpoint = (
            self.settings.dashscope_base_url.rstrip("/") + "/api/v1/tasks/" + remote
        )
        async with httpx.AsyncClient(
            transport=self.transport, trust_env=False, timeout=30
        ) as http:
            client = DashScopeClient(self.settings, http)
            result = (await client._get_task(endpoint)).get("output", {})
            if result.get("task_id") != remote:
                return True
            status = result.get("task_status")
            if status == "PENDING" and row["state"] == "cancelled":
                await client._post(
                    endpoint + "/cancel", headers=client.authorization_headers
                )
            if status not in ("SUCCEEDED", "FAILED", "CANCELED"):
                return True

        def release():
            with repo.transaction() as c:
                current = c.execute(
                    "SELECT state FROM mobile_jobs WHERE id=?", (row["job_id"],)
                ).fetchone()
                if not current or current[0] != row["state"]:
                    return
                c.execute(
                    """UPDATE mobile_stages SET submit_state=?,ended_ms=? WHERE job_id=?
                    AND stage='transcribing' AND submit_state IN ('unknown','submitted')""",
                    (row["state"], repo.clock(), row["job_id"]),
                )
                c.execute(
                    "UPDATE mobile_uploads SET cleanup_after_ms=? WHERE id=?",
                    (
                        repo.clock() + (24 * HOUR if row["state"] == "failed" else 0),
                        row["upload_id"],
                    ),
                )

        await asyncio.to_thread(release)
        return False

    async def transcribe(self, run, plan):
        def lookup(c):
            stage = c.execute(
                """SELECT * FROM mobile_stages WHERE job_id=? AND stage='transcribing'
                ORDER BY attempt DESC LIMIT 1""",
                (run.jid,),
            ).fetchone()
            known = c.execute(
                """SELECT remote_id FROM mobile_stages WHERE job_id=? AND stage='transcribing'
                AND remote_id IS NOT NULL ORDER BY attempt DESC LIMIT 1""",
                (run.jid,),
            ).fetchone()
            return (
                stage,
                known,
                c.execute(
                    """SELECT u.* FROM mobile_uploads u JOIN mobile_jobs j
                ON u.id=j.upload_id WHERE j.id=?""",
                    (run.jid,),
                ).fetchone(),
            )

        stage, known, upload = await run.db(lookup)
        settings = self.settings.model_copy(
            update={"dashscope_diarization_enabled": False}
        )
        call_key = f"asr:{run.jid}:transcribing:{run.attempt}"
        ledger_closed = False

        async def settle_ledger(actual_micros):
            nonlocal ledger_closed
            if ledger_closed:
                return
            await run.db(
                budget.settle_key,
                call_key,
                actual_micros,
                run.repo.clock(),
                settings,
            )
            ledger_closed = True

        async def freeze_ledger():
            nonlocal ledger_closed
            if ledger_closed:
                return
            await run.db(budget.freeze_key, call_key, run.repo.clock())
            ledger_closed = True

        async with httpx.AsyncClient(
            transport=self.transport,
            timeout=settings.request_timeout_seconds,
            trust_env=False,
        ) as http:
            client = DashScopeClient(settings, http)
            if known:
                remote = known[0]
                await run.db(run.stage_update, "submitted", remote)
                deadline = plan["deadline_ms"]
            else:
                if stage["submit_state"] != "pending":
                    raise StageFailure(False, code="remote_outcome_unknown")
                key = upload["object_key"]
                try:
                    head = await self.store.head(key)
                    url = self.store.sign_read(key)
                except (AppError, OSError) as exc:
                    raise StageFailure(True, code="oss_unavailable") from exc
                if (
                    not head
                    or upload["state"] != "bound"
                    or head.get("content-length") != str(upload["size_bytes"])
                    or head.get("x-oss-meta-upload-id") != upload["id"]
                    or head.get("x-oss-meta-sha256")
                    != run.inputs["audio"]["audio_sha256"]
                    or head.get("content-type") != "audio/mp4"
                    or any(
                        upload[k] and upload[k] != head.get(h)
                        for k, h in (
                            ("etag", "etag"),
                            ("crc64", "x-oss-hash-crc64ecma"),
                        )
                    )
                ):
                    raise StageFailure(False, code="object_changed")
                vocabulary_id = await self._vocabulary_id(client)
                deadline = run.repo.clock() + settings.dashscope_timeout_seconds * 1000

                def intent(c):
                    run.stage_update(c, "submitting")
                    c.execute(
                        "UPDATE mobile_analysis_plans SET deadline_ms=? WHERE job_id=?",
                        (deadline, run.jid),
                    )
                    c.execute(
                        "UPDATE mobile_stages SET remote_read_until_ms=? WHERE job_id=? AND stage=? AND attempt=?",
                        (run.repo.clock() + 6 * HOUR, run.jid, run.stage, run.attempt),
                    )
                    budget.reserve(
                        c,
                        settings,
                        job_id=run.jid,
                        stage="asr",
                        call_key=call_key,
                        cost_micros=budget.asr_quote_micros(settings),
                        now=run.repo.clock(),
                    )

                await run.db(intent)
                try:
                    remote, _ = await client.submit(url, vocabulary_id=vocabulary_id)
                    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", remote):
                        raise ValueError("invalid task id")
                except (AppError, ValueError, AttributeError, TypeError) as exc:
                    audit = definite_rejection(exc)
                    if audit is None:
                        await freeze_ledger()
                        raise StageFailure(False, code="remote_outcome_unknown") from exc

                    def rejected(c):
                        # Evidence for this exact attempt; the worker then records it as failed.
                        c.execute(
                            """UPDATE mobile_stages SET error_code=?
                            WHERE job_id=? AND stage=? AND attempt=? AND remote_id IS NULL
                            AND submit_state='submitting'""",
                            (audit, run.jid, run.stage, run.attempt),
                        )
                        budget.settle_key(c, call_key, 0, run.repo.clock(), settings)

                    await run.db(rejected)
                    raise StageFailure(False, code="asr_submit_rejected") from exc

                def acknowledge():
                    # A late receipt may record the ID, but must never revive a cancelled job.
                    with run.repo.transaction() as c:
                        c.execute(
                            """UPDATE mobile_stages SET remote_id=?,submit_state='submitted'
                            WHERE job_id=? AND stage='transcribing' AND attempt=?
                            AND remote_id IS NULL AND submit_state IN ('submitting','unknown')""",
                            (remote, run.jid, run.attempt),
                        )

                await asyncio.to_thread(acknowledge)
                await run.db(lambda c: None)
            endpoint = (
                settings.dashscope_base_url.rstrip("/") + "/api/v1/tasks/" + remote
            )
            try:
                while True:
                    payload = await client._get_task(endpoint)
                    out = payload.get("output", {})
                    if out.get("task_id") != remote:
                        await freeze_ledger()
                        raise StageFailure(False, code="remote_outcome_unknown")
                    status = out.get("task_status")
                    if status == "SUCCEEDED":
                        results = out.get("results", [])
                        if (
                            len(results) != 1
                            or results[0].get("subtask_status") != "SUCCEEDED"
                        ):
                            await freeze_ledger()
                            raise StageFailure(False, code="asr_subtask_failed")
                        duration_ms = max(
                            int(run.inputs.get("audio", {}).get("duration_ms", 0)),
                            int(run.inputs.get("source", {}).get("duration_ms", 0)),
                        )
                        await settle_ledger(
                            budget.asr_actual_micros(settings, duration_ms)
                        )
                        await self.download(
                            run, results[0].get("transcription_url", "")
                        )
                        return
                    if status in ("FAILED", "CANCELED"):
                        await freeze_ledger()
                        raise StageFailure(False, code="asr_failed")
                    if run.repo.clock() >= deadline:
                        await freeze_ledger()
                        raise StageFailure(True, code="asr_poll_timeout")
                    await asyncio.sleep(settings.dashscope_poll_seconds)
            except (AppError, httpx.HTTPError, AttributeError, TypeError) as exc:
                await freeze_ledger()
                raise StageFailure(True, code="result_fetch_failed") from exc

    async def download(self, run, url):
        target = httpx.URL(url)
        if (
            target.scheme != "https"
            or target.host != self.settings.mobile_result_host
            or target.port not in (None, 443)
            or target.userinfo
            or target.fragment
        ):
            raise StageFailure(False, code="invalid_result_url")
        async with (
            httpx.AsyncClient(
                transport=self.transport, trust_env=False, timeout=30
            ) as client,
            client.stream(
                "GET", target, headers={"Accept-Encoding": "identity"}
            ) as resp,
        ):
            if resp.status_code != 200:
                raise StageFailure(True, code="result_fetch_failed")
            if resp.headers.get(
                "content-encoding", "identity"
            ) != "identity" or resp.headers.get("content-type", "").startswith(
                ("audio/", "video/")
            ):
                raise StageFailure(False, code="invalid_asr_result")
            with tempfile.TemporaryFile() as f:
                async for block in resp.aiter_bytes(65536):
                    if f.tell() + len(block) > 64 * 1024**2:
                        raise StageFailure(False, code="asr_result_too_large")
                    await asyncio.to_thread(f.write, block)
                await asyncio.to_thread(save_raw, run, f)


def sentence_parts(record):
    """Split oversized ASR sentences only at verifiable word boundaries."""
    start, end = record.get("begin_time"), record.get("end_time")
    timed = type(start) is int and type(end) is int and 0 <= start < end
    if (
        len(encode(record).encode()) <= 65533
        and len(encode(record.get("text")).encode()) <= 6000
        and (not timed or end - start <= 360000)
    ):
        yield record
        return

    words = record.get("words")
    if not timed or not words:
        raise ValueError("missing word timing for long sentence")
    previous = start
    tokens = []
    for word in words:
        a, b = word.get("begin_time"), word.get("end_time")
        if type(a) is not int or type(b) is not int or not previous <= a < b <= end:
            raise ValueError("invalid word timing")
        previous = b
        tokens.append(word.get("text") + word.get("punctuation", ""))
    if "".join(tokens) != record.get("text"):
        raise ValueError("word text mismatch")

    first = 0
    while first < len(words):
        stop = first + 1
        while (
            stop < min(first + 200, len(words))
            and words[stop]["end_time"] - words[first]["begin_time"] <= 60000
        ):
            stop += 1
        part = {
            **record,
            "begin_time": words[first]["begin_time"],
            "end_time": words[stop - 1]["end_time"],
            "words": words[first:stop],
            "text": "".join(tokens[first:stop]),
        }
        if not part["text"].strip() or len(encode(part["text"]).encode()) > 6000:
            raise ValueError("invalid long sentence part")
        yield part
        first = stop


def save_raw(run, f):
    try:
        f.seek(0)
        prefixes = ["transcripts.item", "output.transcripts.item"]
        arrays = set()
        for path, event, _ in ijson.parse(f):
            if event == "start_array" and path.endswith(".sentences"):
                arrays.add(path)
        matched = [p for p in prefixes if p + ".sentences" in arrays]
        if len(matched) != 1:
            raise ValueError("missing sentences")
        prefix = matched[0]
        f.seek(0)
        channels = list(ijson.items(f, prefix + ".channel_id"))
        if channels not in ([], [0]):
            raise ValueError("unexpected channel")
        f.seek(0)
        page = []
        size = seq = count = 0

        def flush():
            with run.write() as c:
                c.execute(
                    "INSERT OR REPLACE INTO mobile_artifacts VALUES(?,'asr_raw',?,?,?,?)",
                    (run.jid, run.attempt, seq, encode(page), digest(page)),
                )

        for item in ijson.items(f, prefix + ".sentences.item", use_float=True):
            if not isinstance(item, dict):
                raise TypeError("invalid sentence")
            record = {
                k: item[k]
                for k in ("begin_time", "end_time", "speaker_id", "text")
                if k in item
            }
            if isinstance(item.get("words"), list):
                record["words"] = [
                    {
                        k: w[k]
                        for k in ("begin_time", "end_time", "text", "punctuation")
                        if k in w
                    }
                    for w in item["words"]
                    if isinstance(w, dict)
                ]
            for part in sentence_parts(record):
                length = len(encode(part).encode()) + 1
                if length > 65534 or count >= 100000:
                    raise ValueError("capacity")
                if size + length > 65534 or len(page) >= 200:
                    flush()
                    page = []
                    seq += 1
                    size = 0
                page.append(part)
                count += 1
                size += length
        if page:
            flush()
        if not count:
            f.seek(0)
            if any(str(x).strip() for x in ijson.items(f, prefix + ".text")):
                raise ValueError("missing timing")
        with run.write() as c:
            c.execute(
                "DELETE FROM mobile_artifacts WHERE job_id=? AND kind='asr_raw' AND version=? AND seq>=?",
                (run.jid, run.attempt, seq + bool(page)),
            )
            c.execute(
                "UPDATE mobile_analysis_plans SET raw_version=? WHERE job_id=?",
                (run.attempt, run.jid),
            )
    except (ijson.JSONError, ValueError, TypeError, OverflowError) as exc:
        raise StageFailure(False, code="invalid_asr_result") from exc


def normalize(run, version):
    audio = run.inputs["audio"]
    offset = audio["audio_offset_ms"]
    duration = run.inputs["source"]["duration_ms"]

    def interval(x):
        a, b = x.get("begin_time"), x.get("end_time")
        if type(a) is not int or type(b) is not int or not 0 <= a < b <= 2**63 - 1:
            return None
        start = max(0, a + offset)
        end = min(duration, min(b, audio["duration_ms"]) + offset)
        return (start, end) if start < end else None

    seq = count = ordinal = 0
    while True:
        with run.write() as c:
            page = c.execute(
                "SELECT payload_json,digest FROM mobile_artifacts WHERE job_id=? AND kind='asr_raw' AND version=? AND seq=?",
                (run.jid, version, seq),
            ).fetchone()
        if not page:
            break
        records = json.loads(page[0])
        if digest(records) != page[1]:
            raise StageFailure(False, code="invalid_asr_result")
        batch = []
        for item in records:
            i = ordinal
            ordinal += 1
            text = item.get("text")
            bounds = interval(item)
            if not bounds or not isinstance(text, str) or not text.strip():
                continue
            words = []
            for word in item.get("words", []):
                span = interval(word)
                if span and bounds[0] <= span[0] < span[1] <= bounds[1]:
                    words.append({**word, "start_ms": span[0], "end_ms": span[1]})
            batch.append(
                (
                    run.jid,
                    version,
                    f"s{i}",
                    0,
                    i,
                    item["begin_time"],
                    item["end_time"],
                    *bounds,
                    text,
                    str(item["speaker_id"]) if "speaker_id" in item else None,
                    encode(words) if words else None,
                )
            )
        with run.write() as c:
            c.executemany(
                "INSERT OR REPLACE INTO mobile_segments VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                batch,
            )
        count += len(batch)
        seq += 1
    if ordinal and not count:
        raise StageFailure(False, code="mapping_invalid")
    with run.write() as c:
        c.execute(
            "UPDATE mobile_analysis_plans SET transcript_version=?,segment_count=? WHERE job_id=?",
            (version, count, run.jid),
        )
        if count != ordinal:
            run.warning(c, f"dropped_segments:{ordinal - count}")
        run.warning(c, "asr_may_be_inaccurate" if count else "no_speech_detected")
        if (
            json.loads(
                c.execute(
                    "SELECT declaration_json FROM mobile_uploads WHERE id=(SELECT upload_id FROM mobile_jobs WHERE id=?)",
                    (run.jid,),
                ).fetchone()[0]
            )["channels"]
            == 2
        ):
            run.warning(c, "channel_0_only")
    return {"count": count}
