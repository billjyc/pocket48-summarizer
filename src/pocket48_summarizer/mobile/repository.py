from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3
import time
from contextlib import closing, contextmanager
from datetime import UTC, datetime

from pydantic import ValidationError

from ..auth import token_digest
from ..db import Database
from ..errors import AppError
from ..models import TranscriptSegment
from ..parsing.captions import CaptionSegmenter
from ..repository import JobRepository
from . import authorization
from .highlights.recovery import can_resume
from .schemas import (
    Create,
    Declare,
    HighlightReviewBatch,
    HighlightReviewUpdate,
    Inline,
    Profile,
    Result,
)
from .store import PREFIX

HOUR = 3_600_000
DAY = 24 * HOUR
GRANT = 900_000
ACTIVE = (
    "queued",
    "transcribing",
    "normalizing",
    "summarizing",
    "highlighting",
    "cancelling",
)


class Problem(AppError):
    def __init__(self, status: int, code: str, message: str, retryable=False):
        super().__init__(code, message, retryable)
        self.status = status


def now_ms():
    return time.time_ns() // 1_000_000


def encode(data):
    return json.dumps(
        data, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    )


def digest(data):
    return hashlib.sha256(encode(data).encode()).hexdigest()


def required(row):
    if row is None:
        raise Problem(404, "not_found", "资源不存在")
    return row


LIVE_RANK = {
    "queued": 0,
    "transcribing": 0,
    "normalizing": 0,
    "summarizing": 0,
    "highlighting": 0,
    "cancelling": 0,
    "completed": 1,
    "partial_failed": 2,
    "failed": 3,
    "cancelled": 4,
}


def live_state(value):
    if value in ACTIVE:
        return "pending"
    return value


def live_jobs(c, owner, live_id):
    """Jobs for one owner and live ID, newest first (legacy source_id fallback)."""
    return c.execute(
        """SELECT * FROM mobile_jobs WHERE owner_id=?
        AND (live_id=? OR (live_id IS NULL
            AND json_extract(source_json,'$.source_id') IN (?,?)))
        ORDER BY created_ms DESC,id DESC""",
        (owner, live_id, live_id, "replay:" + live_id),
    ).fetchall()


def select_live_job(rows):
    if not rows:
        return None
    # rows are already newest-first; stable sort keeps that order within a rank.
    return sorted(rows, key=lambda row: LIVE_RANK.get(row["state"], 99))[0]


def status(row):
    return {
        "schema_version": 1,
        "job_id": row["id"],
        "status": row["state"],
        "revision": row["revision"],
        "result_version": row["result_version"],
        "progress": None,
        "modules": json.loads(row["modules_json"]),
        "warnings": json.loads(row["warnings_json"]),
        "error": json.loads(row["error_json"]) if row["error_json"] else None,
    }


def retry_status(c, row, now):
    result = status(row)
    error = result["error"]
    if (
        row["failed_stage"] == "highlighting"
        and error
        and error["code"] == "highlight_outcome_unknown"
    ):
        first = c.execute(
            "SELECT min(created_ms) FROM mobile_results WHERE job_id=?", (row["id"],)
        ).fetchone()[0]
        error["retryable"] = bool(
            first is not None and now - first < 30 * DAY and can_resume(c, row["id"])
        )
        error["message"] = (
            "只补扫其他可处理分块，结果未知的请求不会重发"
            if error["retryable"]
            else "部分高光请求结果未知，已停止重发，仍可查看总结"
        )
    return result


def action(c, owner, op, key, payload, resource_id, now):
    fingerprint = digest(payload)
    old = c.execute(
        """SELECT request_digest,resource_id FROM mobile_actions
        WHERE owner_id=? AND operation=? AND key=?""",
        (owner, op, key),
    ).fetchone()
    if old:
        if fingerprint != old["request_digest"]:
            raise Problem(409, "idempotency_conflict", "请求内容已改变")
        return old["resource_id"]
    c.execute(
        "INSERT INTO mobile_actions VALUES (?,?,?,?,?,?,?)",
        (owner, op, key, fingerprint, resource_id, now, now + 91 * DAY),
    )
    return None


def limit(c, scope, now, window, count):
    n = c.execute(
        "SELECT count(*) FROM mobile_limits WHERE scope=? AND at_ms>?",
        (scope, now - window),
    ).fetchone()[0]
    if n >= count:
        raise Problem(429, "rate_limited", "请求过于频繁", True)
    c.execute("INSERT INTO mobile_limits VALUES (?,?)", (scope, now))


def check_queue(c, owner):
    total, own = c.execute(
        """SELECT count(*),sum(owner_id=?) FROM mobile_jobs
        WHERE state IN (?,?,?,?,?,?)""",
        (owner, *ACTIVE),
    ).fetchone()
    if total >= 10 or (own or 0) >= 2:
        raise Problem(429, "queue_full", "任务队列已满", True)


ONE_JOB_GATE_POLICY = authorization.LEGACY_POLICY


def _gate_unavailable() -> Problem:
    return Problem(
        503,
        "authorization_gate_unavailable",
        "一次性任务授权记录缺失或状态不一致",
        False,
    )


def _load_one_job_gate(c) -> sqlite3.Row:
    try:
        present = c.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='table' "
            "AND name='mobile_g4b_authorization'"
        ).fetchone()[0]
        if not present:
            raise _gate_unavailable()
        rows = c.execute("SELECT * FROM mobile_g4b_authorization").fetchall()
        if len(rows) != 1:
            raise _gate_unavailable()
        row = rows[0]
        if row["id"] != 1 or row["policy"] != ONE_JOB_GATE_POLICY:
            raise _gate_unavailable()
        state = row["state"]
        if state == "available":
            if (
                row["job_id"] is not None
                or row["owner_id"] is not None
                or row["claimed_ms"] is not None
            ):
                raise _gate_unavailable()
        elif state == "consumed":
            if (
                row["job_id"] is None
                or row["owner_id"] is None
                or row["claimed_ms"] is None
            ):
                raise _gate_unavailable()
        else:
            raise _gate_unavailable()
        return row
    except (sqlite3.Error, IndexError, KeyError) as exc:
        raise _gate_unavailable() from exc


def _verify_one_job_gate_replay(c, owner: str, jid: str) -> None:
    row = _load_one_job_gate(c)
    if (
        row["state"] != "consumed"
        or row["job_id"] != jid
        or row["owner_id"] != owner
    ):
        raise _gate_unavailable()
    try:
        job = c.execute(
            "SELECT owner_id FROM mobile_jobs WHERE id=?", (jid,)
        ).fetchone()
    except sqlite3.Error as exc:
        raise _gate_unavailable() from exc
    if job is None or job["owner_id"] != owner:
        raise _gate_unavailable()


def _claim_one_job_gate(c, owner: str, jid: str, now: int) -> None:
    row = _load_one_job_gate(c)
    if row["state"] == "consumed":
        try:
            job = c.execute(
                "SELECT owner_id FROM mobile_jobs WHERE id=?", (row["job_id"],)
            ).fetchone()
        except sqlite3.Error as exc:
            raise _gate_unavailable() from exc
        if job is None or job["owner_id"] != row["owner_id"]:
            raise _gate_unavailable()
        raise Problem(
            409,
            "one_job_limit_reached",
            "本次授权仅允许一个分析任务",
            False,
        )
    try:
        if c.execute("SELECT 1 FROM mobile_jobs LIMIT 1").fetchone():
            # An available grant with pre-existing jobs is inconsistent: fail closed.
            raise _gate_unavailable()
        updated = c.execute(
            """UPDATE mobile_g4b_authorization
            SET state='consumed', job_id=?, owner_id=?, claimed_ms=?, updated_ms=?
            WHERE id=1 AND policy=? AND state='available'
              AND job_id IS NULL AND owner_id IS NULL AND claimed_ms IS NULL""",
            (jid, owner, now, now, ONE_JOB_GATE_POLICY),
        )
        if updated.rowcount == 1:
            authorization.record_legacy_consumption(
                c, job_id=jid, owner=owner, at_ms=now
            )
    except sqlite3.Error as exc:
        raise _gate_unavailable() from exc
    except authorization.GrantRefused as exc:
        raise Problem(exc.status, exc.code, exc.message, False) from exc
    if updated.rowcount != 1:
        raise _gate_unavailable()


class MobileRepository:
    def __init__(self, db: Database, clock=now_ms, settings=None):
        self.db = db
        self.clock = clock
        self.settings = settings

    def _gate_policy(self):
        if self.settings is None:
            return authorization.LEGACY_POLICY
        return self.settings.mobile_authorization_policy

    def _grant_scope(self, data: Create) -> authorization.GrantScope:
        return authorization.GrantScope(
            analysis=True,
            highlights=bool(data.options.highlights),
            highlight_reanalysis=False,
        )

    def _consume_grant(self, c, owner: str, jid: str, data: Create, now: int) -> None:
        if self.settings is None:
            raise Problem(
                503, "authorization_gate_unavailable", "授权门禁配置不可用"
            )
        try:
            authorization.consume_grant(
                c,
                self.settings,
                owner=owner,
                job_id=jid,
                requested=self._grant_scope(data),
                at_ms=now,
            )
        except authorization.GrantRefused as exc:
            raise Problem(exc.status, exc.code, exc.message, False) from exc

    def _verify_grant_replay(self, c, owner: str, jid: str) -> None:
        try:
            authorization.verify_replay(c, owner, jid)
        except authorization.GrantRefused as exc:
            raise Problem(exc.status, exc.code, exc.message, False) from exc

    def check_grant_feature(
        self, c: sqlite3.Connection, owner: str, jid: str, feature: str
    ) -> None:
        if self.settings is None or not self.settings.mobile_single_job_gate_enabled:
            return
        try:
            if self._gate_policy() == authorization.GRANT_POLICY:
                authorization.require_job_feature(c, owner, jid, feature)
            else:
                authorization.require_legacy_feature(c, owner, jid, feature)
        except authorization.GrantRefused as exc:
            raise Problem(exc.status, exc.code, exc.message, False) from exc

    def require_grant_feature(self, owner: str, jid: str, feature: str) -> None:
        if self.settings is None or not self.settings.mobile_single_job_gate_enabled:
            return
        with closing(self.db.connect()) as c:
            self.check_grant_feature(c, owner, jid, feature)

    @contextmanager
    def transaction(self):
        with closing(self.db.connect()) as c, c:
            c.execute("BEGIN IMMEDIATE")
            yield c

    def login(self, auth, username, password, address):
        with self.transaction() as c:
            now = self.clock()
            c.execute("DELETE FROM mobile_limits WHERE at_ms<=?", (now - DAY,))
            for kind, name in (
                ("ip", address),
                ("account", username.strip().casefold()),
            ):
                limit(c, kind + digest(name), now, 60_000, 5)
        try:
            user = auth.verify_credentials(username, password)
        except AppError as exc:
            if exc.code == "login_locked":
                raise Problem(429, "login_locked", "请稍后登录", True) from exc
            raise Problem(401, "invalid_credentials", "用户名或密码错误") from exc
        token = secrets.token_urlsafe(32)
        with self.transaction() as c:
            now = self.clock()
            c.execute("DELETE FROM mobile_tokens WHERE expires_ms<=?", (now,))
            issued = c.execute(
                """INSERT INTO mobile_tokens(token_digest,owner_id,created_ms,expires_ms)
                SELECT ?,id,?,? FROM users WHERE id=? AND id!='local' AND is_active=1 AND password_hash=?""",
                (token_digest(token), now, now + DAY, user.id, user.password_hash),
            )
            if not issued.rowcount:
                raise Problem(401, "invalid_credentials", "用户名或密码错误")
        return {
            "access_token": token,
            "token_type": "Bearer",
            "expires_at_ms": now + DAY,
        }

    def authenticate(self, token):
        with closing(self.db.connect()) as c:
            row = c.execute(
                """SELECT owner_id FROM mobile_tokens JOIN users ON users.id=owner_id
                WHERE token_digest=? AND revoked_ms IS NULL AND expires_ms>? AND users.is_active=1""",
                (token_digest(token), self.clock()),
            ).fetchone()
            if not row:
                raise Problem(401, "authentication_required", "请重新登录")
            return row[0]

    def logout(self, token):
        with self.transaction() as c:
            c.execute(
                "DELETE FROM mobile_tokens WHERE token_digest=?", (token_digest(token),)
            )

    @staticmethod
    def upload(c, owner, uid):
        return required(
            c.execute(
                "SELECT * FROM mobile_uploads WHERE owner_id=? AND id=?", (owner, uid)
            ).fetchone()
        )

    def reserve(self, owner, key, data: Declare):
        uid = "up_" + secrets.token_hex(16)
        with self.transaction() as c:
            now = self.clock()
            old = action(c, owner, "grant", key, data.model_dump(), uid, now)
            if old:
                row = self.upload(c, owner, old)
                if row["state"] in ("verified", "bound"):
                    raise Problem(409, "already_verified", "音频已核验")
                if row["state"] != "issued" or row["reserve_until_ms"] - now < 1000:
                    raise Problem(410, "upload_expired", "请重新申请上传")
                c.execute(
                    """UPDATE mobile_uploads SET grant_until_ms=min(?,reserve_until_ms),
                    grant_count=grant_count+1,revision=revision+1 WHERE id=?""",
                    (now + GRANT, old),
                )
                return self.upload(c, owner, old)
            date = datetime.fromtimestamp(now / 1000, UTC).strftime("%Y%m%d")
            object_key = f"{PREFIX}{date}/{secrets.token_hex(16)}"
            c.execute(
                """INSERT INTO mobile_uploads(id,owner_id,object_key,declaration_json,size_bytes,
                state,created_ms,grant_until_ms,reserve_until_ms,cleanup_after_ms)
                VALUES(?,?,?,?,?,'issued',?,?,?,?)""",
                (
                    uid,
                    owner,
                    object_key,
                    encode(data.model_dump()),
                    data.size_bytes,
                    now,
                    now + GRANT,
                    now + 2 * HOUR,
                    now + 2 * HOUR,
                ),
            )
            return self.upload(c, owner, uid)

    def discard(self, owner: str, uid: str) -> None:
        # Serialize against binding and late HEAD. The cleaner waits out any live PUT.
        with self.transaction() as c:
            row = self.upload(c, owner, uid)
            if c.execute(
                "SELECT 1 FROM mobile_jobs WHERE upload_id=?", (uid,)
            ).fetchone():
                raise Problem(409, "upload_bound", "音频已绑定，请在分析任务中取消")
            if row["state"] in ("issued", "verified"):
                c.execute(
                    """UPDATE mobile_uploads SET state='deleting',
                    cleanup_after_ms=?,revision=revision+1 WHERE id=?""",
                    (self.clock(), uid),
                )

    def receipt(self, owner, uid, headers=None):
        with self.transaction() as c:
            row = self.upload(c, owner, uid)
            now = self.clock()
            if row["state"] == "bound" or (
                row["state"] == "verified" and row["cleanup_after_ms"] > now
            ):
                return row
            if row["state"] != "issued" or now >= row["reserve_until_ms"]:
                raise Problem(410, "upload_expired", "请重新申请上传")
            if headers is None:
                return row
            data = json.loads(row["declaration_json"])
            size = headers.get("content-length", "")
            valid = (
                size == str(row["size_bytes"])
                and headers.get("content-type") == data["mime"]
                and headers.get("x-oss-meta-upload-id") == uid
                and headers.get("x-oss-meta-sha256") == data["audio_sha256"]
                and headers.get("content-md5", data["content_md5"])
                == data["content_md5"]
            )
            c.execute(
                """UPDATE mobile_uploads SET state=?,revision=revision+1,actual_bytes=?,etag=?,
                crc64=?,verified_ms=?,cleanup_after_ms=? WHERE id=?""",
                (
                    "verified" if valid else "rejected",
                    int(size) if size.isdigit() and len(size) < 19 else None,
                    headers.get("etag"),
                    headers.get("x-oss-hash-crc64ecma"),
                    now if valid else None,
                    now + DAY if valid else now,
                    uid,
                ),
            )
            if valid:
                return self.upload(c, owner, uid)
        raise Problem(422, "object_mismatch", "对象与声明不一致")

    @staticmethod
    def job(c, owner, jid):
        return required(
            c.execute(
                "SELECT * FROM mobile_jobs WHERE owner_id=? AND id=?", (owner, jid)
            ).fetchone()
        )

    def create(
        self,
        owner,
        key,
        data: Create,
        profile: Profile,
        *,
        one_job_gate_enabled: bool = False,
    ):
        jid = "job_" + secrets.token_hex(16)
        items = data.danmaku.items if isinstance(data.danmaku, Inline) else []
        offset = getattr(data.danmaku, "offset_ms", 0)
        outside = sum(
            not 0 <= x.time_ms + offset < data.source.duration_ms for x in items
        )
        payload = data.model_dump()
        source = dict(payload["source"])
        live_id = source.pop("live_id", None)
        payload["source"] = source
        if live_id is not None:
            # Keep legacy payload digests stable when live_id is absent, while
            # still distinguishing retries that change only the live ID.
            payload["live_id"] = live_id
        with self.transaction() as c:
            now = self.clock()
            grant_policy = self._gate_policy()
            old = c.execute(
                """SELECT request_digest,resource_id FROM mobile_actions
                WHERE owner_id=? AND operation='create' AND key=?""",
                (owner, key),
            ).fetchone()
            if old:
                if digest(payload) != old["request_digest"]:
                    raise Problem(409, "idempotency_conflict", "请求内容已改变")
                if one_job_gate_enabled:
                    if grant_policy == authorization.GRANT_POLICY:
                        self._verify_grant_replay(c, owner, old["resource_id"])
                    else:
                        _verify_one_job_gate_replay(c, owner, old["resource_id"])
                return status(self.job(c, owner, old["resource_id"]))
            if live_id is not None:
                existing = select_live_job(live_jobs(c, owner, live_id))
                if existing and (
                    existing["state"] in ACTIVE
                    or existing["state"] in ("completed", "partial_failed")
                ):
                    # Reuse the existing owner-scoped job without consuming a
                    # new grant, binding the new upload, or calling providers.
                    c.execute(
                        "INSERT INTO mobile_actions VALUES (?,?,?,?,?,?,?)",
                        (
                            owner,
                            "create",
                            key,
                            digest(payload),
                            existing["id"],
                            now,
                            now + 91 * DAY,
                        ),
                    )
                    return status(existing)
            action(c, owner, "create", key, payload, jid, now)
            row = self.upload(c, owner, data.upload_id)
            if row["state"] == "bound":
                raise Problem(409, "upload_bound", "音频已绑定")
            if row["state"] != "verified" or row["cleanup_after_ms"] <= now:
                raise Problem(409, "upload_not_ready", "请先核验音频")
            # An upload-only grant may predate a narrower ASR profile.
            declared = json.loads(row["declaration_json"])
            if not profile.accepts(Declare.model_validate(declared)):
                raise Problem(422, "unsupported_audio", "当前模型不支持此音频参数")
            if any(
                declared[k] != payload["audio"][k]
                for k in ("format", "duration_ms", "audio_sha256")
            ):
                raise Problem(422, "audio_mismatch", "音频声明不一致")
            if one_job_gate_enabled:
                if grant_policy == authorization.GRANT_POLICY:
                    self._consume_grant(c, owner, jid, data, now)
                else:
                    _claim_one_job_gate(c, owner, jid, now)
                check_queue(c, owner)
            modules = {
                "transcript": "pending",
                "summary": "pending",
                "highlights": "pending" if data.options.highlights else "skipped",
            }
            c.execute(
                """UPDATE mobile_uploads SET state='bound',cleanup_after_ms=NULL,
                revision=revision+1 WHERE id=?""",
                (data.upload_id,),
            )
            c.execute(
                """INSERT INTO mobile_jobs(id,owner_id,upload_id,source_json,audio_json,
                options_json,danmaku_offset_ms,state,modules_json,warnings_json,created_ms,updated_ms,next_run_ms,live_id)
                VALUES(?,?,?,?,?,?,?,'queued',?,?,?,?,?,?)""",
                (
                    jid,
                    owner,
                    data.upload_id,
                    encode(payload["source"]),
                    encode(payload["audio"]),
                    encode(payload["options"]),
                    offset,
                    encode(modules),
                    encode([f"danmaku_outside:{outside}"] if outside else []),
                    now,
                    now,
                    now,
                    live_id,
                ),
            )
            c.executemany(
                "INSERT INTO mobile_danmaku VALUES(?,?,?,?,?,?)",
                (
                    (jid, i, x.id, x.time_ms, x.nickname, x.text)
                    for i, x in enumerate(items)
                ),
            )
            return status(self.job(c, owner, jid))

    def captions(self, owner: str, jid: str, after: int) -> dict:
        # Page by the source ordinal, never split a source sentence across pages.
        with closing(self.db.connect()) as c:
            c.execute("BEGIN")
            job = self.job(c, owner, jid)
            plan = c.execute(
                "SELECT transcript_version FROM mobile_analysis_plans WHERE job_id=?",
                (jid,),
            ).fetchone()
            if (
                job["state"] not in ("completed", "partial_failed")
                or not plan
                or plan[0] is None
            ):
                raise Problem(409, "result_not_ready", "字幕尚未发布", True)
            rows = c.execute(
                """SELECT ordinal,start_ms,end_ms,text,words_json FROM mobile_segments
                WHERE job_id=? AND version=? AND channel_id=0 AND ordinal>?
                ORDER BY ordinal LIMIT 129""",
                (jid, plan[0], after),
            ).fetchall()
        if not rows:
            raise Problem(404, "captions_unavailable", "暂无可用字幕或字幕已清理")
        segmenter = CaptionSegmenter(
            JobRepository(self.db).list_active_vocabulary_texts()
        )
        cues = []
        for row in rows[:128]:
            source = TranscriptSegment(
                sequence=row["ordinal"],
                start_ms=row["start_ms"],
                end_ms=row["end_ms"],
                text=row["text"],
            )
            for cue in segmenter.split(source, json.loads(row["words_json"] or "[]")):
                cues.append(
                    {"start_ms": cue.start_ms, "end_ms": cue.end_ms, "text": cue.text}
                )
        return {
            "job_id": jid,
            "version": plan[0],
            "cues": cues,
            "next_after": rows[127]["ordinal"] if len(rows) > 128 else -1,
        }

    def get(self, owner, jid, result=False):
        with closing(self.db.connect()) as c:
            row = self.job(c, owner, jid)
            if not result:
                return retry_status(c, row, self.clock())
            snapshot = c.execute(
                """SELECT payload_json FROM mobile_results
                WHERE job_id=? AND result_version=?""",
                (jid, row["result_version"]),
            ).fetchone()
            if not snapshot:
                raise Problem(409, "result_not_ready", "结果尚未发布", True)
            return json.loads(snapshot[0])

    def live_lookup(self, owner, live_id):
        with closing(self.db.connect()) as c:
            row = select_live_job(live_jobs(c, owner, live_id))
            if row is None:
                return {
                    "schema_version": 1,
                    "live_id": live_id,
                    "status": "not_found",
                }
            state = live_state(row["state"])
            current = retry_status(c, row, self.clock())
            result = {
                "schema_version": 1,
                "live_id": live_id,
                "status": state,
                "job_id": row["id"],
                "job_status": row["state"],
                "revision": row["revision"],
                "result_version": row["result_version"],
                "modules": current["modules"],
                "warnings": current["warnings"],
                "error": current["error"],
            }
            if state == "completed" or (
                state != "pending" and row["result_version"] > 0
            ):
                result["result"] = self._result_snapshot(c, row)
            return result

    @staticmethod
    def _review_conflict(row, highlights, duration_ms):
        if row["highlight_id"] not in highlights:
            return "highlight_missing"
        if row["edited_start_ms"] is not None and not (
            0 <= row["edited_start_ms"] < row["edited_end_ms"] <= duration_ms
        ):
            return "range_invalid"
        return None

    @classmethod
    def _review_dict(cls, row, payload):
        highlights = {item["id"]: item for item in payload["highlights"]}
        return {
            "highlight_id": row["highlight_id"],
            "status": row["status"],
            "edited_start_ms": row["edited_start_ms"],
            "edited_end_ms": row["edited_end_ms"],
            "base_result_version": row["base_result_version"],
            "result_version": row["result_version"],
            "review_version": row["review_version"],
            "updated_at_ms": row["updated_at_ms"],
            "conflict": cls._review_conflict(
                row, highlights, payload["duration_ms"]
            ),
        }

    @staticmethod
    def _migrate_reviews(c, jid, version, payload):
        """Carry reviews forward when analysis publishes a newer result version.

        A review migrates only when its highlight still exists and the edited
        range remains valid for the new source duration; otherwise it stays
        untouched and is reported with a conflict for explicit resolution.
        """
        highlights = {item["id"]: item for item in payload["highlights"]}
        duration_ms = payload["duration_ms"]
        rows = c.execute(
            """SELECT highlight_id,edited_start_ms,edited_end_ms,review_version
            FROM mobile_highlight_reviews WHERE job_id=? AND result_version<?""",
            (jid, version),
        ).fetchall()
        for row in rows:
            if row["highlight_id"] not in highlights:
                continue
            if row["edited_start_ms"] is not None and not (
                0 <= row["edited_start_ms"] < row["edited_end_ms"] <= duration_ms
            ):
                continue
            c.execute(
                """UPDATE mobile_highlight_reviews
                SET result_version=?,review_version=review_version+1
                WHERE job_id=? AND highlight_id=? AND review_version=?""",
                (version, jid, row["highlight_id"], row["review_version"]),
            )

    @staticmethod
    def _current_review(c, owner, jid, highlight_id):
        row = c.execute(
            """SELECT * FROM mobile_highlight_reviews
            WHERE job_id=? AND highlight_id=?""",
            (jid, highlight_id),
        ).fetchone()
        if row is not None and row["owner_id"] != owner:
            raise Problem(503, "review_unavailable", "审核记录不可用", False)
        return row

    def _review_payload(self, c, job):
        version = job["result_version"]
        if version <= 0:
            raise Problem(409, "result_not_ready", "结果尚未发布", True)
        payload = self._result_snapshot(c, job)
        self._migrate_reviews(c, job["id"], version, payload)
        return version, payload

    def _reviews_snapshot(self, c, owner, jid, version, payload):
        rows = c.execute(
            """SELECT * FROM mobile_highlight_reviews
            WHERE job_id=? AND owner_id=? ORDER BY highlight_id""",
            (jid, owner),
        ).fetchall()
        return {
            "schema_version": 1,
            "job_id": jid,
            "result_version": version,
            "reviews": [self._review_dict(row, payload) for row in rows],
        }

    def highlight_reviews(self, owner, jid):
        with self.transaction() as c:
            job = self.job(c, owner, jid)
            version, payload = self._review_payload(c, job)
            return self._reviews_snapshot(c, owner, jid, version, payload)

    def update_highlight_review(
        self,
        owner: str,
        jid: str,
        highlight_id: str,
        key: str,
        data: HighlightReviewUpdate,
    ):
        with self.transaction() as c:
            now = self.clock()
            job = self.job(c, owner, jid)
            version, payload = self._review_payload(c, job)
            existing = self._current_review(c, owner, jid, highlight_id)
            request_digest = digest(
                {
                    "job_id": jid,
                    "highlight_id": highlight_id,
                    "body": data.model_dump(),
                }
            )
            if existing is not None and existing["last_request_id"] == key:
                if existing["last_request_digest"] != request_digest:
                    raise Problem(409, "idempotency_conflict", "请求内容已改变")
                return self._review_dict(existing, payload)
            if data.base_result_version != version:
                raise Problem(
                    409,
                    "result_version_conflict",
                    "分析结果已更新，请刷新后再审核",
                    False,
                )
            expected = existing["review_version"] if existing is not None else 0
            if data.expected_review_version != expected:
                raise Problem(
                    409,
                    "review_conflict",
                    "审核记录已在其他设备更新，请刷新后重试",
                    False,
                )
            highlights = {item["id"]: item for item in payload["highlights"]}
            if highlight_id not in highlights:
                raise Problem(
                    409, "highlight_not_found", "当前结果中不存在该高光", False
                )
            if data.edited_start_ms is not None and not (
                0 <= data.edited_start_ms < data.edited_end_ms <= payload["duration_ms"]
            ):
                raise Problem(422, "invalid_range", "时间范围无效")
            review_version = expected + 1
            if existing is None:
                c.execute(
                    """INSERT INTO mobile_highlight_reviews(job_id,highlight_id,owner_id,
                    status,edited_start_ms,edited_end_ms,base_result_version,result_version,
                    review_version,created_ms,updated_at_ms,last_request_id,last_request_digest)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        jid,
                        highlight_id,
                        owner,
                        data.status,
                        data.edited_start_ms,
                        data.edited_end_ms,
                        data.base_result_version,
                        version,
                        review_version,
                        now,
                        now,
                        key,
                        request_digest,
                    ),
                )
            else:
                updated = c.execute(
                    """UPDATE mobile_highlight_reviews SET status=?,edited_start_ms=?,
                    edited_end_ms=?,base_result_version=?,result_version=?,
                    review_version=?,updated_at_ms=?,last_request_id=?,last_request_digest=?
                    WHERE job_id=? AND highlight_id=? AND review_version=?""",
                    (
                        data.status,
                        data.edited_start_ms,
                        data.edited_end_ms,
                        data.base_result_version,
                        version,
                        review_version,
                        now,
                        key,
                        request_digest,
                        jid,
                        highlight_id,
                        expected,
                    ),
                )
                if updated.rowcount != 1:
                    raise Problem(
                        409,
                        "review_conflict",
                        "审核记录已在其他设备更新，请刷新后重试",
                        False,
                    )
            row = self._current_review(c, owner, jid, highlight_id)
            return self._review_dict(row, payload)

    def update_highlight_reviews(
        self,
        owner: str,
        jid: str,
        key: str,
        data: HighlightReviewBatch,
    ):
        """Atomic incremental batch update with per-item optimistic versions.

        Either every review is written (or replayed idempotently) or the whole
        transaction rolls back; no partial writes can be observed by clients.
        """
        with self.transaction() as c:
            now = self.clock()
            job = self.job(c, owner, jid)
            version, payload = self._review_payload(c, job)
            if data.base_result_version != version:
                raise Problem(
                    409,
                    "result_version_conflict",
                    "分析结果已更新，请刷新后再审核",
                    False,
                )
            highlights = {item["id"]: item for item in payload["highlights"]}
            prepared = []
            replayed = 0
            for item in data.reviews:
                existing = self._current_review(c, owner, jid, item.highlight_id)
                item_key = "batch:" + digest(
                    {
                        "key": key,
                        "job_id": jid,
                        "highlight_id": item.highlight_id,
                    }
                )
                request_digest = digest(
                    {
                        "op": "batch",
                        "job_id": jid,
                        "highlight_id": item.highlight_id,
                        "body": item.model_dump(),
                    }
                )
                if existing is not None and existing["last_request_id"] == item_key:
                    if existing["last_request_digest"] != request_digest:
                        raise Problem(409, "idempotency_conflict", "请求内容已改变")
                    replayed += 1
                    prepared.append(
                        (item, existing, item_key, request_digest, True)
                    )
                    continue
                if item.highlight_id not in highlights:
                    raise Problem(
                        409, "highlight_not_found", "当前结果中不存在该高光", False
                    )
                if item.edited_start_ms is not None and not (
                    0
                    <= item.edited_start_ms
                    < item.edited_end_ms
                    <= payload["duration_ms"]
                ):
                    raise Problem(422, "invalid_range", "时间范围无效")
                expected = existing["review_version"] if existing is not None else 0
                if item.expected_review_version != expected:
                    raise Problem(
                        409,
                        "review_conflict",
                        "审核记录已在其他设备更新，请刷新后重试",
                        False,
                    )
                prepared.append(
                    (item, existing, item_key, request_digest, False)
                )
            if replayed and replayed != len(prepared):
                raise Problem(409, "idempotency_conflict", "请求内容已改变")
            if replayed == len(prepared):
                return self._reviews_snapshot(c, owner, jid, version, payload)
            for item, existing, item_key, request_digest, _ in prepared:
                expected = existing["review_version"] if existing is not None else 0
                review_version = expected + 1
                if existing is None:
                    c.execute(
                        """INSERT INTO mobile_highlight_reviews(job_id,highlight_id,owner_id,
                        status,edited_start_ms,edited_end_ms,base_result_version,result_version,
                        review_version,created_ms,updated_at_ms,last_request_id,last_request_digest)
                        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (
                            jid,
                            item.highlight_id,
                            owner,
                            item.status,
                            item.edited_start_ms,
                            item.edited_end_ms,
                            data.base_result_version,
                            version,
                            review_version,
                            now,
                            now,
                            item_key,
                            request_digest,
                        ),
                    )
                else:
                    updated = c.execute(
                        """UPDATE mobile_highlight_reviews SET status=?,edited_start_ms=?,
                        edited_end_ms=?,base_result_version=?,result_version=?,
                        review_version=?,updated_at_ms=?,last_request_id=?,last_request_digest=?
                        WHERE job_id=? AND highlight_id=? AND review_version=?""",
                        (
                            item.status,
                            item.edited_start_ms,
                            item.edited_end_ms,
                            data.base_result_version,
                            version,
                            review_version,
                            now,
                            item_key,
                            request_digest,
                            jid,
                            item.highlight_id,
                            expected,
                        ),
                    )
                    if updated.rowcount != 1:
                        raise Problem(
                            409,
                            "review_conflict",
                            "审核记录已在其他设备更新，请刷新后重试",
                            False,
                        )
            return self._reviews_snapshot(c, owner, jid, version, payload)

    def _result_snapshot(self, c, row):
        if row["result_version"] <= 0:
            raise Problem(503, "result_unavailable", "分析结果不可用", False)
        try:
            snapshot = c.execute(
                """SELECT payload_json FROM mobile_results
                WHERE job_id=? AND result_version=?""",
                (row["id"], row["result_version"]),
            ).fetchone()
            if not snapshot:
                raise ValueError("missing result")
            payload = json.loads(snapshot[0])
            validated = Result.model_validate(payload)
        except (ValueError, TypeError, ValidationError) as exc:
            raise Problem(
                503, "result_unavailable", "分析结果不可用", False
            ) from exc
        if (
            validated.job_id != row["id"]
            or validated.result_version != row["result_version"]
        ):
            raise Problem(503, "result_unavailable", "分析结果不可用", False)
        return payload

    def change(self, owner, jid, key, op):
        with self.transaction() as c:
            row = self.job(c, owner, jid)
            now = self.clock()
            state = row["state"]
            if action(c, owner, op, key, jid, jid, now):
                return status(row)
            if op == "cancel":
                if state in ("cancelled", "cancelling"):
                    return status(row)
                if state not in ACTIVE:
                    raise Problem(409, "terminal_state", "任务已结束")
                if state == "queued":
                    cancel_job(c, row, now)
                else:
                    warnings = json.loads(row["warnings_json"]) + ["remote_may_bill"]
                    c.execute(
                        """UPDATE mobile_jobs SET state='cancelling',warnings_json=?,
                        revision=revision+1,updated_ms=? WHERE id=?""",
                        (encode(warnings), now, jid),
                    )
            else:
                error = retry_status(c, row, now)["error"]
                if (
                    state not in ("failed", "partial_failed")
                    or not error
                    or not error["retryable"]
                ):
                    raise Problem(409, "not_retryable", "任务不可重试")
                if row["failed_stage"] == "highlighting":
                    first = c.execute(
                        "SELECT min(created_ms) FROM mobile_results WHERE job_id=?",
                        (jid,),
                    ).fetchone()[0]
                    if first is None or now - first >= 30 * DAY:
                        raise Problem(410, "evidence_expired", "转录已过期")
                if now - row["updated_ms"] >= 30 * DAY:
                    raise Problem(410, "reupload_required", "分析数据已过期")
                if (
                    row["failed_stage"] == "transcribing"
                    and not c.execute(
                        "SELECT 1 FROM mobile_stages WHERE job_id=? AND remote_id IS NOT NULL",
                        (jid,),
                    ).fetchone()
                ):
                    upload = self.upload(c, owner, row["upload_id"])
                    if (
                        upload["state"] != "bound"
                        or (upload["cleanup_after_ms"] or 0) <= now
                    ):
                        raise Problem(410, "reupload_required", "请重新上传")
                    c.execute(
                        "UPDATE mobile_uploads SET cleanup_after_ms=NULL WHERE id=?",
                        (upload["id"],),
                    )
                modules = json.loads(row["modules_json"])
                c.execute(
                    """UPDATE mobile_jobs SET state='queued',error_json=NULL,revision=revision+1,
                    updated_ms=?,next_run_ms=?,modules_json=? WHERE id=?""",
                    (
                        now,
                        now,
                        encode(
                            {
                                k: "pending" if v == "failed" else v
                                for k, v in modules.items()
                            }
                        ),
                        jid,
                    ),
                )
            return status(self.job(c, owner, jid))


def cancel_job(c, row, now):
    modules = json.loads(row["modules_json"])
    for k, v in modules.items():
        if v in ("pending", "running"):
            modules[k] = "cancelled"
    c.execute(
        """UPDATE mobile_jobs SET state='cancelled',revision=revision+1,updated_ms=?,
        lease_owner=NULL,lease_until_ms=NULL,modules_json=? WHERE id=?""",
        (now, encode(modules), row["id"]),
    )
    c.execute(
        "UPDATE mobile_uploads SET cleanup_after_ms=? WHERE id=?",
        (now, row["upload_id"]),
    )
