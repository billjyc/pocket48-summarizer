from typing import Literal

from pydantic import Field, model_validator

from ..schemas import Id, Inline, Model, NoDanmaku

Category = Literal[
    "humor", "singing", "interaction", "opinion", "announcement", "emotion"
]


class Preferences(Model):
    review_budget: Literal["compact", "standard", "extended"] = "standard"
    prefer: list[Category] = Field(default_factory=list, max_length=6)
    avoid: list[Category] = Field(default_factory=list, max_length=6)

    @model_validator(mode="after")
    def unique(self):
        items = self.prefer + self.avoid
        if len(set(items)) != len(items):
            raise ValueError("duplicate category")
        return self


class Reuse(Model):
    mode: Literal["reuse"]


class Reanalysis(Model):
    base_result_version: int = Field(gt=0, le=2**63 - 1)
    preferences: Preferences
    danmaku: Reuse | Inline | NoDanmaku = Field(discriminator="mode")
    allow_paid_scan: bool = False

    @model_validator(mode="after")
    def unique(self):
        if isinstance(self.danmaku, Inline):
            items = self.danmaku.items
            if len({x.id for x in items}) != len(items):
                raise ValueError("duplicate comment")
        return self


class EventDetails(Model):
    category: Category
    title: str = Field(min_length=1, max_length=64)
    reason: str = Field(min_length=1, max_length=160)
    interest: int = Field(ge=1, le=4)
    has_setup: bool
    has_outcome: bool


class Event(EventDetails):
    anchor: Id
    refs: list[Id] = Field(min_length=1, max_length=20)


class IndexedEvent(EventDetails):
    refs: list[int] = Field(min_length=1, max_length=20)


class IndexedScan(Model):
    events: list[IndexedEvent] = Field(max_length=4)


class Scan(Model):
    events: list[Event] = Field(max_length=4)
