from __future__ import annotations

import base64
from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    field_validator,
    model_validator,
)

MAX_MS = 18_000_000
MAX_BYTES = 256 * 1024 * 1024
MAX_BODY = 256 * 1024
MAX_ITEMS = 2000
Id = Annotated[str, Field(min_length=1, max_length=128)]
LiveId = Annotated[
    str, Field(min_length=1, max_length=128, pattern=r"^[0-9A-Za-z_-]+$")
]
Duration = Annotated[int, Field(gt=0, le=MAX_MS)]
Offset = Annotated[int, Field(ge=-MAX_MS, le=MAX_MS)]
Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Login(Model):
    username: Id
    password: SecretStr = Field(min_length=1, max_length=512)


class Declare(Model):
    format: Literal["m4a"]
    mime: Literal["audio/mp4"]
    codec: Literal["aac"]
    sample_rate_hz: int = Field(gt=0)
    channels: int = Field(gt=0)
    size_bytes: int = Field(gt=0, le=MAX_BYTES)
    duration_ms: Duration
    audio_sha256: Digest
    content_md5: str = Field(pattern=r"^[A-Za-z0-9+/]{22}==$")

    @field_validator("content_md5")
    @classmethod
    def canonical_md5(cls, value: str) -> str:
        if base64.b64encode(base64.b64decode(value)).decode() != value:
            raise ValueError("Invalid checksum")
        return value


class Source(Model):
    source_id: Id
    source_fingerprint: Id
    duration_ms: Duration


class CreateSource(Source):
    live_id: LiveId | None = None


class Audio(Model):
    audio_sha256: Digest
    duration_ms: Duration
    audio_offset_ms: Offset
    format: Literal["m4a"]


class Item(Model):
    id: Id
    time_ms: int = Field(ge=0, le=2**63 - 1 - MAX_MS)
    nickname: str = Field(max_length=64)
    text: str = Field(min_length=1, max_length=512)


class Inline(Model):
    mode: Literal["inline"]
    offset_ms: Offset
    items: list[Item] = Field(max_length=MAX_ITEMS)


class NoDanmaku(Model):
    mode: Literal["none"]


class Options(Model):
    language: Literal["zh"]
    highlights: bool


class Create(Model):
    schema_version: Literal[1]
    upload_id: Id
    source: CreateSource
    audio: Audio
    danmaku: Inline | NoDanmaku = Field(discriminator="mode")
    options: Options

    @field_validator("schema_version", mode="before")
    @classmethod
    def integer_version(cls, value):
        if type(value) is not int:
            raise ValueError("Version must be an integer")
        return value

    @model_validator(mode="after")
    def validate_mapping(self):
        start = self.audio.audio_offset_ms
        if start >= self.source.duration_ms or start + self.audio.duration_ms <= 0:
            raise ValueError("No overlap")
        if isinstance(self.danmaku, Inline):
            items = self.danmaku.items
            if len({item.id for item in items}) != len(items):
                raise ValueError("Duplicate item")
        return self


class Interval(Model):
    start_ms: int = Field(ge=0)
    end_ms: Duration
    title: Id


class Chapter(Interval):
    description: str = Field(min_length=1, max_length=1024)


class Summary(Model):
    overview: str = Field(min_length=1, max_length=4096)
    chapters: list[Chapter] = Field(max_length=100)


class Highlight(Interval):
    id: Id
    category: Id
    score: int = Field(ge=0, le=100)
    reason: str = Field(min_length=1, max_length=512)
    evidence_segment_ids: list[Id] = Field(max_length=20)
    evidence_danmaku_ids: list[Id] = Field(max_length=20)
    evidence_excerpt: str | None = Field(default=None, min_length=1, max_length=256)
    needs_review: bool


class Provenance(Model):
    asr_model: Id
    llm_model: Id
    prompt_version: Id


class Token(Model):
    access_token: str
    token_type: Literal["Bearer"]
    expires_at_ms: int


class Profile(Model):
    format: Literal["m4a"]
    mime: Literal["audio/mp4"]
    codec: Literal["aac"]
    sample_rates_hz: list[int]
    channels: list[int]
    max_bytes: int
    max_duration_ms: Duration

    def accepts(self, audio: Declare) -> bool:
        return (
            audio.format == self.format
            and audio.mime == self.mime
            and audio.codec == self.codec
            and audio.sample_rate_hz in self.sample_rates_hz
            and audio.channels in self.channels
            and audio.size_bytes <= self.max_bytes
            and audio.duration_ms <= self.max_duration_ms
        )


class Capabilities(Model):
    schema_version: Literal[1]
    upload_enabled: bool
    analysis_enabled: bool
    highlights_enabled: bool
    profiles: list[Profile]
    features: list[str] = Field(
        description=(
            "当前服务与授权策略实际开放的能力；highlight_reanalysis 仅在多批次 "
            "Grant 策略且服务开启重分析时返回，Legacy v1 不返回该能力"
        )
    )
    max_json_bytes: int
    max_inline_items: int


class Grant(Model):
    upload_id: Id
    object_key: str
    method: Literal["PUT"]
    url: str = Field(pattern=r"^https://")
    headers: dict[str, str]
    size_bytes: int
    expires_at_ms: int


class Verified(Model):
    upload_id: Id
    status: Literal["verified"]
    size_bytes: int
    checksum_scope: Literal["oss_content_md5"]
    bind_until_ms: int | None


class Error(Model):
    code: Id
    message: str
    retryable: bool
    request_id: Id


class Failure(Model):
    error: Error


Phase = Literal["pending", "running", "completed", "failed", "skipped", "cancelled"]


class Modules(Model):
    transcript: Phase
    summary: Phase
    highlights: Phase


class Caption(Model):
    start_ms: int = Field(ge=0)
    end_ms: int = Field(gt=0)
    text: str


class CaptionPage(Model):
    job_id: Id
    version: int
    next_after: int
    cues: list[Caption]


class Status(Model):
    schema_version: Literal[1]
    job_id: Id
    status: Literal[
        "queued",
        "transcribing",
        "normalizing",
        "summarizing",
        "highlighting",
        "completed",
        "failed",
        "partial_failed",
        "cancelling",
        "cancelled",
    ]
    revision: int
    result_version: int
    progress: int | None
    modules: Modules
    warnings: list[str]
    error: Error | None


class Result(Source):
    schema_version: Literal[1]
    job_id: Id
    result_version: int
    time_base: Literal["source_video_ms"]
    summary: Summary
    highlights: list[Highlight]
    modules: Modules
    warnings: list[str]
    provenance: Provenance


LookupState = Literal[
    "not_found",
    "pending",
    "completed",
    "partial_failed",
    "failed",
    "cancelled",
]
JobState = Literal[
    "queued",
    "transcribing",
    "normalizing",
    "summarizing",
    "highlighting",
    "completed",
    "failed",
    "partial_failed",
    "cancelling",
    "cancelled",
]


ReviewStatus = Literal["pending", "adopted", "rejected"]
ReviewConflict = Literal["highlight_missing", "range_invalid"]


class HighlightReview(Model):
    highlight_id: Id
    status: ReviewStatus
    edited_start_ms: int | None = Field(default=None, ge=0, le=MAX_MS)
    edited_end_ms: int | None = Field(default=None, gt=0, le=MAX_MS)
    base_result_version: int = Field(gt=0, le=2**63 - 1)
    result_version: int = Field(gt=0, le=2**63 - 1)
    review_version: int = Field(gt=0, le=2**63 - 1)
    updated_at_ms: int = Field(ge=0, le=2**63 - 1)
    conflict: ReviewConflict | None = None

    @model_validator(mode="after")
    def validate_edited_range(self):
        if (self.edited_start_ms is None) != (self.edited_end_ms is None):
            raise ValueError("edited range incomplete")
        if (
            self.edited_start_ms is not None
            and self.edited_end_ms <= self.edited_start_ms
        ):
            raise ValueError("invalid edited range")
        return self


class HighlightReviews(Model):
    schema_version: Literal[1]
    job_id: Id
    result_version: int = Field(ge=0, le=2**63 - 1)
    reviews: list[HighlightReview] = Field(max_length=100)


class HighlightReviewUpdate(Model):
    expected_review_version: int = Field(ge=0, le=2**63 - 1)
    base_result_version: int = Field(gt=0, le=2**63 - 1)
    status: ReviewStatus
    edited_start_ms: int | None = Field(default=None, ge=0, le=MAX_MS)
    edited_end_ms: int | None = Field(default=None, gt=0, le=MAX_MS)

    @model_validator(mode="after")
    def validate_edited_range(self):
        if (self.edited_start_ms is None) != (self.edited_end_ms is None):
            raise ValueError("edited range incomplete")
        if (
            self.edited_start_ms is not None
            and self.edited_end_ms <= self.edited_start_ms
        ):
            raise ValueError("invalid edited range")
        return self


class HighlightReviewBatchItem(Model):
    highlight_id: Id
    expected_review_version: int = Field(ge=0, le=2**63 - 1)
    status: ReviewStatus
    edited_start_ms: int | None = Field(default=None, ge=0, le=MAX_MS)
    edited_end_ms: int | None = Field(default=None, gt=0, le=MAX_MS)

    @model_validator(mode="after")
    def validate_edited_range(self):
        if (self.edited_start_ms is None) != (self.edited_end_ms is None):
            raise ValueError("edited range incomplete")
        if (
            self.edited_start_ms is not None
            and self.edited_end_ms <= self.edited_start_ms
        ):
            raise ValueError("invalid edited range")
        return self


class HighlightReviewBatch(Model):
    base_result_version: int = Field(gt=0, le=2**63 - 1)
    reviews: list[HighlightReviewBatchItem] = Field(min_length=1, max_length=100)

    @model_validator(mode="after")
    def unique_highlights(self):
        ids = [item.highlight_id for item in self.reviews]
        if len(set(ids)) != len(ids):
            raise ValueError("duplicate highlight_id")
        return self


class LiveLookup(Model):
    schema_version: Literal[1]
    live_id: LiveId
    status: LookupState
    job_id: Id | None = None
    job_status: JobState | None = None
    revision: int | None = None
    result_version: int | None = None
    modules: Modules | None = None
    warnings: list[str] | None = None
    error: Error | None = None
    result: Result | None = None
