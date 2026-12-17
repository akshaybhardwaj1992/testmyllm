"""Schemas for voice agent testing (decision D33)."""
from __future__ import annotations

import re
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.schemas import CostLine, MetricSelection

KEY = r"^[a-z0-9][a-z0-9-]*$"


def slug(text: str, fallback: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:90]
    return s if s and s[0].isalnum() else fallback


class ORM(BaseModel):
    model_config = ConfigDict(from_attributes=True)


# ---- the manifest inside an upload (manifest.json in a ZIP, or the `manifest` form field)
class VoiceTurnIn(BaseModel):
    role: Literal["user", "assistant"]
    text: str = Field(default="", max_length=20000)  # transcript of this turn (optional, used by text metrics)
    audio: str | None = Field(default=None, max_length=255)  # file name in the upload; null = no audio for this turn
    start_time: float | None = Field(default=None, ge=0, le=86400)  # seconds from the start of the call


class VoiceCallIn(BaseModel):
    key: str | None = Field(default=None, max_length=100, pattern=KEY)
    name: str = Field(min_length=1, max_length=200)
    criteria: str | None = Field(default=None, max_length=2000)  # what a good call achieves (custom criteria)
    reference: str | None = Field(default=None, max_length=5000)  # expected outcome (answer correctness)
    tags: list[str] = Field(default_factory=list, max_length=20)
    turns: list[VoiceTurnIn] = Field(min_length=1, max_length=80)

    @model_validator(mode="after")
    def _shape(self) -> VoiceCallIn:
        if not any(t.audio for t in self.turns):
            raise ValueError(f"Call '{self.name}': at least one turn needs audio")
        times = [t.start_time for t in self.turns if t.audio and t.start_time is not None]
        if times != sorted(times):
            raise ValueError(f"Call '{self.name}': start_time must increase from turn to turn")
        return self


class VoiceManifest(BaseModel):
    key: str | None = Field(default=None, max_length=100, pattern=KEY)  # same key = new version of the set
    name: str = Field(min_length=1, max_length=200)
    description: str = Field(default="", max_length=2000)
    calls: list[VoiceCallIn] = Field(min_length=1, max_length=300)

    @model_validator(mode="after")
    def _keys(self) -> VoiceManifest:
        seen: set[str] = set()
        for i, c in enumerate(self.calls):
            k = c.key or slug(c.name, f"call-{i + 1}")
            while k in seen:
                k = f"{k}-{i + 1}"
            c.key = k
            seen.add(k)
        self.key = self.key or slug(self.name, "voice-calls")
        return self


class VoiceSetOut(ORM):
    id: int
    project_id: int
    key: str
    name: str
    version: int
    description: str
    calls: list[dict]
    total_bytes: int
    created_at: datetime


class VoiceRunIn(BaseModel):
    project_id: int
    call_set_id: int
    metrics: list[MetricSelection] = Field(min_length=1, max_length=30)
    judge_config_id: int
    repeats: int = Field(default=1, ge=1, le=5)
    use_cache: bool = True
    budget_usd: float | None = Field(default=None, gt=0)
    run_name: str | None = Field(default=None, max_length=300)
    output_label: str = Field(default="Voice agent", min_length=1, max_length=100)


class VoiceEstimateOut(BaseModel):
    calls: int
    audio_seconds: float
    judge: CostLine
    total_usd: float | None
    judge_calls: int
    free_checks: int
    not_applicable: list[str]
    warnings: list[str]
