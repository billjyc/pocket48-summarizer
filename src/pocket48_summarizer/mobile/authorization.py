"""Audited multi-batch G4-B authorization grants (policy g4b-multi-grant-v2).

Each grant is one immutable batch: issuing allocates the next monotonic
generation, a grant can be consumed at most once in the same transaction that
creates the job, and consumed/revoked/expired rows are protected by SQLite
triggers. The legacy ``mobile_g4b_authorization`` singleton (migration 044) is
never modified or reset.
"""

from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3
import time
from contextlib import closing
from dataclasses import dataclass

from ..config import MAX_MOBILE_BUDGET_CNY
from ..db import Database
from . import budget
from .safety_gate import restore_gate_active

LEGACY_POLICY = "g4b-one-job-v1"
GRANT_POLICY = "g4b-multi-grant-v2"
GRANT_MIGRATION = "046_mobile_authorization_grants.sql"
MAX_GRANT_BUDGET_MICROS = int(MAX_MOBILE_BUDGET_CNY * 1_000_000)
MAX_GRANT_TTL_MS = 366 * 24 * 3_600_000
SCOPE_KEYS = ("analysis", "highlight_reanalysis", "highlights")
GRANT_COLUMNS = {
    "grant_id",
    "policy",
    "generation",
    "state",
    "authorization_reference",
    "authorized_scope_json",
    "max_budget_micros",
    "job_id",
    "owner_id",
    "created_ms",
    "claimed_ms",
    "consumed_ms",
    "expires_ms",
    "created_by",
    "revoked_ms",
    "revoked_by",
    "revoke_reason",
    "issue_key",
    "request_digest",
}


class GrantRefused(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


def _gate_unavailable(message: str = "授权记录缺失或状态不一致") -> GrantRefused:
    return GrantRefused(503, "authorization_gate_unavailable", message)


def now_ms() -> int:
    return time.time_ns() // 1_000_000


def _digest(data) -> str:
    encoded = json.dumps(
        data, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    )
    return hashlib.sha256(encoded.encode()).hexdigest()


def _text(value, limit: int, label: str) -> str:
    if not isinstance(value, str):
        raise GrantRefused(422, "invalid_request", f"{label}格式错误")
    cleaned = value.strip()
    if (
        not 1 <= len(cleaned) <= limit
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned)
    ):
        raise GrantRefused(422, "invalid_request", f"{label}格式错误")
    return cleaned


def _issue_key(value) -> str:
    if (
        not isinstance(value, str)
        or not 1 <= len(value) <= 128
        or any(not 33 <= ord(ch) <= 126 for ch in value)
    ):
        raise GrantRefused(422, "invalid_request", "幂等键格式错误")
    return value


@dataclass(frozen=True, slots=True)
class GrantScope:
    analysis: bool = True
    highlights: bool = False
    highlight_reanalysis: bool = False

    def validate(self) -> None:
        if self.analysis is not True:
            raise GrantRefused(422, "invalid_scope", "授权范围必须包含 AI 分析")
        if self.highlight_reanalysis and not self.highlights:
            raise GrantRefused(
                422, "invalid_scope", "高光重新分析授权必须先包含高光生成"
            )

    def as_dict(self) -> dict[str, bool]:
        return {
            "analysis": self.analysis,
            "highlight_reanalysis": self.highlight_reanalysis,
            "highlights": self.highlights,
        }

    def encode(self) -> str:
        return json.dumps(self.as_dict(), sort_keys=True, separators=(",", ":"))

    def covers(self, requested: GrantScope) -> bool:
        if requested.analysis and not self.analysis:
            return False
        if requested.highlights and not self.highlights:
            return False
        return not (requested.highlight_reanalysis and not self.highlight_reanalysis)

    @classmethod
    def parse(cls, raw: str) -> GrantScope:
        try:
            data = json.loads(raw)
        except (TypeError, ValueError) as exc:
            raise _gate_unavailable("授权范围记录损坏") from exc
        if (
            not isinstance(data, dict)
            or set(data) != set(SCOPE_KEYS)
            or any(type(value) is not bool for value in data.values())
        ):
            raise _gate_unavailable("授权范围记录损坏")
        scope = cls(**data)
        if scope.analysis is not True or (
            scope.highlight_reanalysis and not scope.highlights
        ):
            raise _gate_unavailable("授权范围记录损坏")
        return scope

    @classmethod
    def from_features(cls, features: list[str] | tuple[str, ...]) -> GrantScope:
        allowed = {"analysis", "highlights", "highlight_reanalysis"}
        chosen = {item.strip() for item in features if item.strip()}
        unknown = chosen - allowed
        if unknown or "analysis" not in chosen:
            raise GrantRefused(422, "invalid_scope", "授权范围不合法")
        scope = cls(
            analysis=True,
            highlights="highlights" in chosen,
            highlight_reanalysis="highlight_reanalysis" in chosen,
        )
        scope.validate()
        return scope


def _schema_ready(c: sqlite3.Connection) -> None:
    try:
        tables = {
            row[0]
            for row in c.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name IN "
                "('mobile_authorization_grants','mobile_authorization_events')"
            )
        }
        if tables != {"mobile_authorization_grants", "mobile_authorization_events"}:
            raise _gate_unavailable("授权迁移未完成")
        columns = {
            row[1] for row in c.execute("PRAGMA table_info(mobile_authorization_grants)")
        }
        if not GRANT_COLUMNS.issubset(columns):
            raise _gate_unavailable("授权表结构不完整")
        applied = c.execute(
            "SELECT COUNT(*) FROM schema_migrations WHERE version=?",
            (GRANT_MIGRATION,),
        ).fetchone()[0]
        if applied != 1:
            raise _gate_unavailable("授权迁移未完成")
    except sqlite3.Error as exc:
        raise _gate_unavailable() from exc


def _check_row(row: sqlite3.Row) -> GrantScope:
    try:
        state = row["state"]
        if row["policy"] not in (LEGACY_POLICY, GRANT_POLICY):
            raise _gate_unavailable()
        if type(row["generation"]) is not int or row["generation"] <= 0:
            raise _gate_unavailable()
        if type(row["created_ms"]) is not int or type(row["expires_ms"]) is not int:
            raise _gate_unavailable()
        if row["expires_ms"] <= row["created_ms"]:
            raise _gate_unavailable()
        if (
            type(row["max_budget_micros"]) is not int
            or not 0 < row["max_budget_micros"] <= MAX_GRANT_BUDGET_MICROS
        ):
            raise _gate_unavailable()
        scope = GrantScope.parse(row["authorized_scope_json"])
        terminal_clean = (
            row["job_id"] is None
            and row["owner_id"] is None
            and row["claimed_ms"] is None
            and row["consumed_ms"] is None
        )
        if state == "available":
            if not terminal_clean or row["revoked_ms"] is not None:
                raise _gate_unavailable()
        elif state == "consumed":
            if (
                row["job_id"] is None
                or row["owner_id"] is None
                or row["claimed_ms"] is None
                or row["consumed_ms"] is None
                or row["revoked_ms"] is not None
                or row["job_id"] != row["job_id"].strip()
                or not row["job_id"]
            ):
                raise _gate_unavailable()
        elif state == "revoked":
            if (
                not terminal_clean
                or row["revoked_ms"] is None
                or not row["revoked_by"]
                or not row["revoke_reason"]
            ):
                raise _gate_unavailable()
        elif state == "expired":
            if not terminal_clean or row["revoked_ms"] is not None:
                raise _gate_unavailable()
        else:
            raise _gate_unavailable()
        if state == "available" and row["policy"] != GRANT_POLICY:
            raise _gate_unavailable("授权策略不匹配")
        return scope
    except (KeyError, TypeError, AttributeError) as exc:
        raise _gate_unavailable() from exc


def _event(
    c: sqlite3.Connection,
    grant_id: str,
    event: str,
    actor: str,
    detail: str,
    at_ms: int,
) -> None:
    c.execute(
        """INSERT INTO mobile_authorization_events
        (grant_id,event,actor,detail,created_ms) VALUES(?,?,?,?,?)""",
        (grant_id, event, actor[:64], detail[:1000], at_ms),
    )


def _grant_dict(row: sqlite3.Row, at_ms: int) -> dict:
    scope_error = None
    try:
        scope = GrantScope.parse(row["authorized_scope_json"]).as_dict()
    except GrantRefused:
        scope = None
        scope_error = "invalid_scope"
    effective = row["state"]
    if effective == "available" and row["expires_ms"] <= at_ms:
        effective = "expired"
    return {
        "grant_id": row["grant_id"],
        "policy": row["policy"],
        "generation": row["generation"],
        "state": row["state"],
        "effective_state": effective,
        "authorization_reference": row["authorization_reference"],
        "authorized_scope": scope,
        "max_budget_micros": row["max_budget_micros"],
        "job_id": row["job_id"],
        "owner_id": row["owner_id"],
        "created_ms": row["created_ms"],
        "claimed_ms": row["claimed_ms"],
        "consumed_ms": row["consumed_ms"],
        "expires_ms": row["expires_ms"],
        "created_by": row["created_by"],
        "revoked_ms": row["revoked_ms"],
        "revoked_by": row["revoked_by"],
        "revoke_reason": row["revoke_reason"],
        "issue_key": row["issue_key"],
        "error": scope_error,
    }


def issue_grant(
    database: Database,
    settings,
    *,
    scope: GrantScope,
    authorization_reference: str,
    max_budget_micros: int,
    created_by: str,
    expires_ms: int,
    issue_key: str,
    at_ms: int | None = None,
    restore_gate: bool | None = None,
) -> dict:
    now = now_ms() if at_ms is None else at_ms
    scope.validate()
    reference = _text(authorization_reference, 200, "授权依据")
    actor = _text(created_by, 64, "操作人")
    key = _issue_key(issue_key)
    if type(max_budget_micros) is not int or not (
        0 < max_budget_micros <= MAX_GRANT_BUDGET_MICROS
    ):
        raise GrantRefused(
            422,
            "grant_budget_invalid",
            "单次授权预算上限必须在 0 与全局 ¥5 硬上限之间",
        )
    if (
        type(expires_ms) is not int
        or expires_ms <= now
        or expires_ms - now > MAX_GRANT_TTL_MS
    ):
        raise GrantRefused(422, "grant_expiry_invalid", "授权有效期不合法")
    gate_active = (
        restore_gate_active(settings) if restore_gate is None else bool(restore_gate)
    )
    if gate_active:
        raise GrantRefused(
            503,
            "restore_safety_gate",
            "恢复安全门禁生效：禁止发放新授权，等待人工对账",
        )
    payload = {
        "scope": scope.as_dict(),
        "authorization_reference": reference,
        "max_budget_micros": max_budget_micros,
        "created_by": actor,
    }
    request_digest = _digest(payload)
    try:
        with closing(database.connect()) as c, c:
            c.execute("BEGIN IMMEDIATE")
            _schema_ready(c)
            failure = budget.submission_gate(c, settings)
            if failure == "budget_unknown_present":
                raise GrantRefused(
                    409,
                    "budget_unknown_present",
                    "存在未核对的未知费用，禁止发放新授权",
                )
            if failure is not None:
                raise GrantRefused(
                    503, "budget_guard_unavailable", "预算账本状态异常，禁止发放授权"
                )
            ledger = c.execute("SELECT * FROM mobile_budget WHERE id=1").fetchone()
            if ledger is None or max_budget_micros > ledger["limit_micros"]:
                raise GrantRefused(
                    422,
                    "grant_budget_exceeds_ledger",
                    "单次授权预算上限超过权威预算账本限额",
                )
            existing = c.execute(
                "SELECT * FROM mobile_authorization_grants WHERE issue_key=?", (key,)
            ).fetchone()
            if existing is not None:
                if existing["request_digest"] != request_digest:
                    raise GrantRefused(
                        409, "issue_key_conflict", "幂等键已用于不同的授权内容"
                    )
                _check_row(existing)
                result = _grant_dict(existing, now)
                result["created"] = False
                return result
            stale = c.execute(
                "SELECT grant_id FROM mobile_authorization_grants "
                "WHERE state='available' AND expires_ms<=?",
                (now,),
            ).fetchall()
            for stale_row in stale:
                c.execute(
                    """UPDATE mobile_authorization_grants SET state='expired'
                    WHERE grant_id=? AND state='available' AND expires_ms<=?""",
                    (stale_row["grant_id"], now),
                )
                _event(
                    c,
                    stale_row["grant_id"],
                    "expired",
                    "system:expiry",
                    "expired before replacement grant issuance",
                    now,
                )
            available = c.execute(
                "SELECT grant_id FROM mobile_authorization_grants "
                "WHERE state='available' AND expires_ms>?",
                (now,),
            ).fetchone()
            if available is not None:
                raise GrantRefused(
                    409, "authorization_already_available", "已有未消费的可用授权"
                )
            generation = c.execute(
                "SELECT COALESCE(MAX(generation),0)+1 FROM mobile_authorization_grants"
            ).fetchone()[0]
            grant_id = "grant_" + secrets.token_hex(16)
            c.execute(
                """INSERT INTO mobile_authorization_grants(
                grant_id,policy,generation,state,authorization_reference,
                authorized_scope_json,max_budget_micros,created_ms,expires_ms,
                created_by,issue_key,request_digest)
                VALUES(?,?,?,'available',?,?,?,?,?,?,?,?)""",
                (
                    grant_id,
                    GRANT_POLICY,
                    generation,
                    reference,
                    scope.encode(),
                    max_budget_micros,
                    now,
                    expires_ms,
                    actor,
                    key,
                    request_digest,
                ),
            )
            _event(
                c,
                grant_id,
                "issued",
                actor,
                f"policy={GRANT_POLICY} scope={scope.encode()} "
                f"max_budget_micros={max_budget_micros} expires_ms={expires_ms} "
                f"reference={reference}",
                now,
            )
            row = c.execute(
                "SELECT * FROM mobile_authorization_grants WHERE grant_id=?",
                (grant_id,),
            ).fetchone()
            result = _grant_dict(row, now)
            result["created"] = True
            return result
    except sqlite3.Error as exc:
        raise _gate_unavailable("授权存储不可用") from exc


def revoke_grant(
    database: Database,
    *,
    grant_id: str,
    revoked_by: str,
    reason: str,
    at_ms: int | None = None,
) -> dict:
    now = now_ms() if at_ms is None else at_ms
    gid = _text(grant_id, 128, "授权批次")
    actor = _text(revoked_by, 64, "操作人")
    why = _text(reason, 500, "撤销原因")
    try:
        with closing(database.connect()) as c, c:
            c.execute("BEGIN IMMEDIATE")
            _schema_ready(c)
            row = c.execute(
                "SELECT * FROM mobile_authorization_grants WHERE grant_id=?", (gid,)
            ).fetchone()
            if row is None:
                raise GrantRefused(404, "grant_not_found", "授权批次不存在")
            _check_row(row)
            if row["state"] == "revoked":
                if row["revoked_by"] == actor and row["revoke_reason"] == why:
                    return _grant_dict(row, now)
                raise GrantRefused(409, "grant_not_revocable", "授权批次已撤销")
            if row["state"] != "available":
                raise GrantRefused(
                    409, "grant_not_revocable", "已消费或已过期的授权批次不可撤销"
                )
            if row["expires_ms"] <= now:
                raise GrantRefused(409, "authorization_expired", "授权批次已过期")
            updated = c.execute(
                """UPDATE mobile_authorization_grants SET state='revoked',
                revoked_ms=?,revoked_by=?,revoke_reason=?
                WHERE grant_id=? AND state='available'""",
                (now, actor, why, gid),
            ).rowcount
            if updated != 1:
                raise _gate_unavailable()
            _event(c, gid, "revoked", actor, why, now)
            row = c.execute(
                "SELECT * FROM mobile_authorization_grants WHERE grant_id=?", (gid,)
            ).fetchone()
            return _grant_dict(row, now)
    except sqlite3.Error as exc:
        raise _gate_unavailable("授权存储不可用") from exc


def consume_grant(
    c: sqlite3.Connection,
    settings,
    *,
    owner: str,
    job_id: str,
    requested: GrantScope,
    at_ms: int,
) -> dict:
    """Consume the single available grant inside the caller's write transaction."""
    _schema_ready(c)
    if restore_gate_active(settings):
        raise GrantRefused(
            503,
            "restore_safety_gate",
            "恢复安全门禁生效：付费分析已关闭，等待人工对账",
        )
    failure = budget.submission_gate(c, settings)
    if failure == "budget_unknown_present":
        raise GrantRefused(
            503,
            "budget_unknown_present",
            "存在未核对的未知费用，暂停接受新任务",
        )
    if failure is not None:
        raise GrantRefused(503, "budget_guard_unavailable", "预算账本状态异常")
    try:
        rows = c.execute(
            "SELECT * FROM mobile_authorization_grants ORDER BY generation"
        ).fetchall()
    except sqlite3.Error as exc:
        raise _gate_unavailable() from exc
    if not rows:
        raise _gate_unavailable("授权记录缺失")
    available = [row for row in rows if row["state"] == "available"]
    if len(available) > 1:
        raise _gate_unavailable("存在多个可用授权批次")
    if available:
        row = available[0]
        if row["generation"] != rows[-1]["generation"]:
            raise _gate_unavailable("可用授权批次不是最新代次")
        granted = _check_row(row)
        if row["expires_ms"] <= at_ms:
            raise GrantRefused(409, "authorization_expired", "当前授权批次已过期")
        if not granted.covers(requested):
            raise GrantRefused(
                403, "authorization_scope_mismatch", "当前授权范围不包含请求能力"
            )
        try:
            updated = c.execute(
                """UPDATE mobile_authorization_grants
                SET state='consumed',job_id=?,owner_id=?,claimed_ms=?,consumed_ms=?
                WHERE grant_id=? AND policy=? AND state='available'
                  AND job_id IS NULL AND owner_id IS NULL
                  AND claimed_ms IS NULL AND consumed_ms IS NULL
                  AND expires_ms>?""",
                (
                    job_id,
                    owner,
                    at_ms,
                    at_ms,
                    row["grant_id"],
                    GRANT_POLICY,
                    at_ms,
                ),
            ).rowcount
        except sqlite3.Error as exc:
            raise _gate_unavailable() from exc
        if updated != 1:
            raise _gate_unavailable()
        try:
            _event(
                c,
                row["grant_id"],
                "consumed",
                owner,
                f"job={job_id} scope={requested.encode()}",
                at_ms,
            )
        except sqlite3.Error as exc:
            raise _gate_unavailable() from exc
        result = _grant_dict(row, at_ms)
        result["state"] = "consumed"
        result["effective_state"] = "consumed"
        result["job_id"] = job_id
        result["owner_id"] = owner
        result["claimed_ms"] = at_ms
        result["consumed_ms"] = at_ms
        return result
    latest = rows[-1]
    _check_row(latest)
    state = latest["state"]
    if state == "revoked":
        raise GrantRefused(409, "authorization_revoked", "当前授权批次已撤销")
    if state == "expired":
        raise GrantRefused(409, "authorization_expired", "当前授权批次已过期")
    if state == "consumed":
        try:
            job = c.execute(
                "SELECT owner_id FROM mobile_jobs WHERE id=?", (latest["job_id"],)
            ).fetchone()
        except sqlite3.Error as exc:
            raise _gate_unavailable() from exc
        if job is None or job["owner_id"] != latest["owner_id"]:
            raise _gate_unavailable("授权引用的任务不存在或归属不一致")
        raise GrantRefused(
            409, "one_job_limit_reached", "本次授权仅允许一个分析任务"
        )
    raise _gate_unavailable()


def verify_replay(c: sqlite3.Connection, owner: str, job_id: str) -> None:
    _schema_ready(c)
    try:
        row = c.execute(
            "SELECT * FROM mobile_authorization_grants WHERE job_id=?", (job_id,)
        ).fetchone()
        if row is None:
            raise _gate_unavailable("授权批次与任务不匹配")
        _check_row(row)
        if row["state"] != "consumed" or row["owner_id"] != owner:
            raise _gate_unavailable()
        job = c.execute(
            "SELECT owner_id FROM mobile_jobs WHERE id=?", (job_id,)
        ).fetchone()
    except sqlite3.Error as exc:
        raise _gate_unavailable() from exc
    if job is None or job["owner_id"] != owner:
        raise _gate_unavailable()


def require_job_feature(
    c: sqlite3.Connection, owner: str, job_id: str, feature: str
) -> None:
    if feature == "analysis":
        return
    if feature not in SCOPE_KEYS:
        raise GrantRefused(422, "invalid_scope", "未知授权范围能力")
    _schema_ready(c)
    try:
        row = c.execute(
            "SELECT * FROM mobile_authorization_grants WHERE job_id=?", (job_id,)
        ).fetchone()
    except sqlite3.Error as exc:
        raise _gate_unavailable() from exc
    if row is None:
        raise _gate_unavailable("任务未关联授权批次")
    _check_row(row)
    if row["state"] != "consumed" or row["owner_id"] != owner:
        raise _gate_unavailable("授权批次与任务不匹配")
    scope = GrantScope.parse(row["authorized_scope_json"])
    if getattr(scope, feature) is not True:
        raise GrantRefused(
            403, "authorization_scope_mismatch", "当前授权范围不包含请求能力"
        )
    try:
        job = c.execute(
            "SELECT owner_id FROM mobile_jobs WHERE id=?", (job_id,)
        ).fetchone()
    except sqlite3.Error as exc:
        raise _gate_unavailable() from exc
    if job is None or job["owner_id"] != owner:
        raise _gate_unavailable()


def grant_status(database: Database, at_ms: int | None = None) -> dict:
    now = now_ms() if at_ms is None else at_ms
    try:
        with closing(database.connect()) as c:
            def has_table(name: str) -> bool:
                return bool(
                    c.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                        (name,),
                    ).fetchone()
                )

            migration_applied = False
            if has_table("schema_migrations"):
                migration_applied = bool(
                    c.execute(
                        "SELECT 1 FROM schema_migrations WHERE version=?",
                        (GRANT_MIGRATION,),
                    ).fetchone()
                )
            legacy = None
            if has_table("mobile_g4b_authorization"):
                row = c.execute(
                    "SELECT * FROM mobile_g4b_authorization WHERE id=1"
                ).fetchone()
                if row is not None:
                    legacy = dict(row)
            grants = []
            if has_table("mobile_authorization_grants"):
                for row in c.execute(
                    "SELECT * FROM mobile_authorization_grants ORDER BY generation"
                ):
                    grants.append(_grant_dict(row, now))
            events = []
            if has_table("mobile_authorization_events"):
                events = [
                    dict(row)
                    for row in c.execute(
                        "SELECT grant_id,event,actor,detail,created_ms "
                        "FROM mobile_authorization_events ORDER BY id"
                    )
                ]
            return {
                "schema_version": 1,
                "policy": GRANT_POLICY,
                "migration": GRANT_MIGRATION,
                "migration_applied": migration_applied,
                "legacy_authorization": legacy,
                "grants": grants,
                "events": events,
            }
    except sqlite3.Error as exc:
        raise _gate_unavailable("授权存储不可用") from exc
