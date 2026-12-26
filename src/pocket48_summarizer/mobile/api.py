from __future__ import annotations

import asyncio
import json
import logging
import secrets
import sqlite3
from typing import Annotated

from fastapi import Depends, FastAPI, Header, Path, Request, Response
from fastapi.exceptions import RequestValidationError, ResponseValidationError
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from ..auth import AuthService
from ..config import MOBILE_GRANT_POLICY, Settings
from ..db import Database
from .highlights.models import Reanalysis
from .highlights.storage import queue
from .repository import MobileRepository, Problem
from .safety_gate import restore_gate_active
from .schemas import (
    MAX_BODY,
    MAX_BYTES,
    MAX_ITEMS,
    MAX_MS,
    Capabilities,
    CaptionPage,
    Create,
    Declare,
    Failure,
    Grant,
    HighlightReview,
    HighlightReviewBatch,
    HighlightReviews,
    HighlightReviewUpdate,
    LiveLookup,
    Login,
    Profile,
    Result,
    Status,
    Token,
    Verified,
)
from .store import MobileOSS, ObjectStore
from .worker import AnalysisAdapter, MobileWorker

logger = logging.getLogger(__name__)
Key = Annotated[
    str,
    Header(alias="Idempotency-Key", min_length=1, max_length=128, pattern=r"^[!-~]+$"),
]
bearer = HTTPBearer(auto_error=False)
bearer_dependency = Depends(bearer)


def unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate key")
    return result


def error_response(exc: Problem):
    headers = {"Cache-Control": "no-store"}
    if exc.status == 429:
        headers["Retry-After"] = "60"
    if exc.status == 401:
        headers["WWW-Authenticate"] = "Bearer"
    return JSONResponse(
        {
            "error": {
                "code": exc.code,
                "message": exc.message,
                "retryable": exc.retryable,
                "request_id": secrets.token_hex(16),
            }
        },
        status_code=exc.status,
        headers=headers,
    )


async def check_body(request):
    if request.scope["scheme"] != "https":
        raise Problem(403, "https_required", "请使用 HTTPS")
    if any(
        len(request.headers.getlist(name)) > 1
        for name in (
            "authorization",
            "idempotency-key",
            "content-type",
            "content-encoding",
        )
    ):
        raise Problem(422, "invalid_request", "请求头重复")
    path = request.url.path
    review_update = (
        request.method == "PUT"
        and "/analysis-jobs/" in path
        and "/highlight-reviews" in path
    )
    expects_json = review_update or (
        request.method == "POST"
        and path.endswith(
            ("/auth/login", "/uploads/audio", "/analysis-jobs", "/highlight-runs")
        )
    )
    limit = (4096 if path.endswith("/auth/login") else MAX_BODY) if expects_json else 0
    if request.headers.get("content-encoding", "identity") != "identity" or (
        expects_json
        and request.headers.get("content-type", "").split(";")[0].strip().lower()
        != "application/json"
    ):
        raise Problem(415, "json_required", "仅接收未压缩 JSON")
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > limit:
            raise Problem(413, "body_too_large", "请求体超过限制")
        body.extend(chunk)
    if expects_json:
        try:
            obj = json.loads(body.decode(), object_pairs_hook=unique_object)
            if not isinstance(obj, dict):
                raise TypeError("object required")
            json.dumps(obj, ensure_ascii=False, allow_nan=False).encode()
        except (ValueError, TypeError, RecursionError) as exc:
            raise Problem(422, "invalid_request", "请求格式错误") from exc
    return bytes(body)


class BodyGuard:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        try:
            body = await check_body(Request(scope, receive))
        except Problem as exc:
            return await error_response(exc)(scope, receive, send)
        sent = False

        async def replay():
            nonlocal sent
            if sent:
                return await receive()
            sent = True
            return {"type": "http.request", "body": body}

        async def no_cache(message):
            if message["type"] == "http.response.start":
                message.setdefault("headers", []).append(
                    (b"cache-control", b"no-store")
                )
            await send(message)

        try:
            await self.app(scope, replay, no_cache)
        except (
            sqlite3.Error,
            OSError,
            ResponseValidationError,
            RuntimeError,
            ValueError,
        ) as exc:
            logger.error("Mobile request failed: %s", type(exc).__name__)
            await error_response(Problem(500, "internal_error", "服务暂不可用", True))(
                scope, receive, send
            )


class MobileService:
    def __init__(
        self,
        settings: Settings,
        db: Database,
        store: ObjectStore | None = None,
        adapter: AnalysisAdapter | None = None,
    ):
        self.settings = settings
        self.repo = MobileRepository(db, settings=settings)
        self.safety_gate_active = restore_gate_active(settings)
        self.store = store or (
            MobileOSS(settings) if settings.mobile_oss_verified else None
        )
        self.allow_upload_only = (
            settings.mobile_upload_only_enabled
            and not self.safety_gate_active
        )
        if (
            settings.mobile_analysis_enabled
            and adapter is None
            and not self.safety_gate_active
        ):
            from ..repository import JobRepository
            from .analysis import MobileAnalysis

            adapter = MobileAnalysis(settings, self.store, glossary=JobRepository(db))
        if self.safety_gate_active:
            adapter = None
        self.adapter = adapter
        self.worker = (
            MobileWorker(
                settings,
                self.repo,
                self.store,
                adapter,
                safety_gate=self.safety_gate_active,
            )
            if self.store
            else None
        )
        self.login_lock = asyncio.Lock()

    def upload_profile(self) -> Profile | None:
        if self.store is None:
            return None
        if self.adapter is not None:
            rates, channels = self.adapter.sample_rates, self.adapter.channels
        elif self.allow_upload_only:
            # Transport acceptance only. Never advertise these as model support.
            rates, channels = (44100, 48000), (1, 2)
        else:
            return None
        if not rates or not channels:
            return None
        return Profile(
            format="m4a",
            mime="audio/mp4",
            codec="aac",
            sample_rates_hz=list(rates),
            channels=list(channels),
            max_bytes=MAX_BYTES,
            max_duration_ms=MAX_MS,
        )

    def capabilities(self) -> Capabilities:
        profile = self.upload_profile()
        analysis = profile is not None and self.adapter is not None
        highlights = bool(analysis and self.adapter.highlights)
        features = ["inline_danmaku"] if analysis else []
        if highlights:
            features.append("highlights")
            legacy_policy_blocks_reanalysis = (
                self.settings.mobile_single_job_gate_enabled
                and self.settings.mobile_authorization_policy != MOBILE_GRANT_POLICY
            )
            if (
                self.settings.mobile_highlight_reanalysis_enabled
                and not legacy_policy_blocks_reanalysis
            ):
                features.extend(["highlight_reanalysis", "highlight_review_budget"])
        return Capabilities(
            schema_version=1,
            upload_enabled=profile is not None,
            analysis_enabled=analysis,
            highlights_enabled=highlights,
            profiles=[profile] if profile else [],
            features=features,
            max_json_bytes=MAX_BODY,
            max_inline_items=MAX_ITEMS,
        )

    def require_analysis(self) -> Profile:
        if self.safety_gate_active or restore_gate_active(self.settings):
            raise Problem(
                503,
                "restore_safety_gate",
                "恢复安全门禁生效：付费分析已关闭，等待人工对账",
                False,
            )
        profile = self.upload_profile()
        if profile is None or self.adapter is None:
            raise Problem(503, "worker_unavailable", "分析服务尚未启用", True)
        return profile

    def grant(self, owner, key, data):
        profile = self.upload_profile()
        if profile is None:
            raise Problem(503, "upload_unavailable", "上传服务尚未启用", True)
        if not profile.accepts(data):
            raise Problem(422, "unsupported_audio", "音频参数不受支持")
        row = self.repo.reserve(owner, key, data)
        headers = {
            "Content-Type": data.mime,
            "Content-MD5": data.content_md5,
            "x-oss-forbid-overwrite": "true",
            "x-oss-meta-upload-id": row["id"],
            "x-oss-meta-sha256": data.audio_sha256,
        }
        ttl = (row["grant_until_ms"] - self.repo.clock()) // 1000
        if ttl < 1:
            raise Problem(410, "upload_expired", "请重新申请上传")
        try:
            url = self.store.sign(row["object_key"], headers, ttl)
        except Exception as exc:
            raise Problem(503, "oss_unavailable", "暂时无法授权", True) from exc
        return {
            "upload_id": row["id"],
            "object_key": row["object_key"],
            "method": "PUT",
            "url": url,
            "headers": headers,
            "size_bytes": data.size_bytes,
            "expires_at_ms": row["grant_until_ms"],
        }

    async def complete(self, owner, uid):
        row = await asyncio.to_thread(self.repo.receipt, owner, uid)
        if row["state"] == "issued":
            if not self.store:
                raise Problem(503, "oss_unavailable", "暂时无法核验", True)
            try:
                headers = await self.store.head(row["object_key"])
            except Exception as exc:
                raise Problem(503, "oss_unavailable", "暂时无法核验", True) from exc
            if headers is None:
                raise Problem(409, "upload_missing", "未找到上传对象", True)
            row = await asyncio.to_thread(self.repo.receipt, owner, uid, headers)
        return {
            "upload_id": uid,
            "status": "verified",
            "size_bytes": row["size_bytes"],
            "checksum_scope": "oss_content_md5",
            "bind_until_ms": row["cleanup_after_ms"]
            if row["state"] == "verified"
            else None,
        }


def create_mobile_service(settings: Settings, db: Database) -> MobileService:
    """Single construction path shared by the API and the mobile worker entry."""
    return MobileService(settings, db)


def mobile_app(service: MobileService, auth: AuthService):
    app = FastAPI(
        title="Pocket48 Mobile AI",
        version="1.0.0-rc.3",
        docs_url=None,
        redoc_url=None,
        redirect_slashes=False,
        responses={"default": {"model": Failure, "description": "移动 API 错误"}},
    )
    app.add_middleware(BodyGuard)
    repo = service.repo

    @app.exception_handler(Problem)
    async def problem(request: Request, exc: Problem):
        return error_response(exc)

    @app.exception_handler(RequestValidationError)
    async def invalid(request: Request, exc: RequestValidationError):
        return error_response(Problem(422, "invalid_request", "请检查请求参数"))

    def owner(credentials: HTTPAuthorizationCredentials | None = bearer_dependency):
        if not credentials or len(credentials.credentials) > 256:
            raise Problem(401, "authentication_required", "请重新登录")
        return repo.authenticate(credentials.credentials)

    @app.post("/auth/login", response_model=Token)
    async def login(data: Login, request: Request):
        async with service.login_lock:
            return await asyncio.to_thread(
                repo.login,
                auth,
                data.username,
                data.password.get_secret_value(),
                request.client.host if request.client else "unknown",
            )

    @app.post("/auth/logout", status_code=204)
    def logout(
        user: str = Depends(owner),
        credentials: HTTPAuthorizationCredentials = bearer_dependency,
    ):
        repo.logout(credentials.credentials)
        return Response(status_code=204)

    @app.get("/capabilities", response_model=Capabilities)
    def capabilities(user: str = Depends(owner)):
        return service.capabilities()

    @app.post("/uploads/audio", response_model=Grant)
    def grant(data: Declare, key: Key, user: str = Depends(owner)):
        return service.grant(user, key, data)

    @app.post("/uploads/audio/{id}/complete", response_model=Verified)
    async def complete(id: str, user: str = Depends(owner)):
        return await service.complete(user, id)

    @app.delete("/uploads/audio/{id}", status_code=204)
    def discard(id: str, user: str = Depends(owner)):
        repo.discard(user, id)
        return Response(status_code=204)

    @app.post("/analysis-jobs", response_model=Status, status_code=202)
    def create(data: Create, key: Key, user: str = Depends(owner)):
        profile = service.require_analysis()
        if data.options.highlights and not service.adapter.highlights:
            raise Problem(422, "unsupported_feature", "高光分析尚未启用")
        return repo.create(
            user,
            key,
            data,
            profile,
            one_job_gate_enabled=service.settings.mobile_single_job_gate_enabled,
        )

    @app.post(
        "/analysis-jobs/{id}/highlight-runs",
        response_model=Status,
        status_code=202,
        include_in_schema=service.settings.mobile_highlight_reanalysis_enabled
        and bool(service.adapter and service.adapter.highlights),
        responses={200: {"model": Status}},
    )
    def reanalyze(
        id: str,
        data: Reanalysis,
        key: Key,
        response: Response,
        user: str = Depends(owner),
    ):
        """高光重新分析：Legacy v1 或授权范围缺少 highlight_reanalysis 时在入队前返回 403 authorization_scope_mismatch；不会创建 queued 任务。"""
        service.require_analysis()
        if (
            not service.adapter.highlights
            or not service.settings.mobile_highlight_reanalysis_enabled
        ):
            raise Problem(422, "unsupported_feature", "高光重分析尚未启用")
        repo.require_grant_feature(user, id, "highlight_reanalysis")
        result, response.status_code = queue(
            repo, service.settings, user, id, key, data
        )
        return result

    @app.get(
        "/analysis-jobs/by-live/{live_id}",
        response_model=LiveLookup,
        response_model_exclude_none=True,
    )
    def by_live(
        live_id: Annotated[
            str, Path(min_length=1, max_length=128, pattern=r"^[0-9A-Za-z_-]+$")
        ],
        user: str = Depends(owner),
    ):
        return repo.live_lookup(user, live_id)

    @app.get("/analysis-jobs/{id}/captions", response_model=CaptionPage)
    def captions(id: str, after: int = -1, user: str = Depends(owner)):
        if not -1 <= after < 100000:
            raise Problem(422, "invalid_request", "字幕游标无效")
        return repo.captions(user, id, after)

    @app.get("/analysis-jobs/{id}", response_model=Status)
    def status(id: str, user: str = Depends(owner)):
        return repo.get(user, id)

    @app.get(
        "/analysis-jobs/{id}/result",
        response_model=Result,
        response_model_exclude_none=True,
    )
    def result(id: str, user: str = Depends(owner)):
        return repo.get(user, id, result=True)

    @app.get(
        "/analysis-jobs/{id}/highlight-reviews",
        response_model=HighlightReviews,
        response_model_exclude_none=True,
    )
    def highlight_reviews(id: str, user: str = Depends(owner)):
        return repo.highlight_reviews(user, id)

    @app.put(
        "/analysis-jobs/{id}/highlight-reviews",
        response_model=HighlightReviews,
        response_model_exclude_none=True,
    )
    def update_highlight_reviews(
        id: str,
        data: HighlightReviewBatch,
        key: Key,
        user: str = Depends(owner),
    ):
        """批量提交人工审核状态：原子事务、逐条乐观并发与幂等键；任一冲突/非法范围整批拒绝。"""
        return repo.update_highlight_reviews(user, id, key, data)

    @app.put(
        "/analysis-jobs/{id}/highlight-reviews/{highlight_id}",
        response_model=HighlightReview,
        response_model_exclude_none=True,
    )
    def update_highlight_review(
        id: str,
        highlight_id: Annotated[str, Path(min_length=1, max_length=128)],
        data: HighlightReviewUpdate,
        key: Key,
        user: str = Depends(owner),
    ):
        return repo.update_highlight_review(user, id, highlight_id, key, data)

    @app.post("/analysis-jobs/{id}/retry", response_model=Status, status_code=202)
    def retry(id: str, key: Key, user: str = Depends(owner)):
        service.require_analysis()
        return repo.change(user, id, key, "retry")

    @app.post("/analysis-jobs/{id}/cancel", response_model=Status, status_code=202)
    def cancel(id: str, key: Key, user: str = Depends(owner)):
        return repo.change(user, id, key, "cancel")

    return app
