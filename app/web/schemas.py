"""Request bodies for the JSON API, with the input limits enforced at the edge."""

from __future__ import annotations

from pydantic import BaseModel, Field

MAX_UPLOAD_BYTES = 2_000_000
MAX_MESSAGES = 5000
ENGINE_PATTERN = "^(baseline|llm|ensemble)$"


class AnalyzeMessage(BaseModel):
    sender: str = Field(min_length=1, max_length=100)
    text: str = Field(max_length=4000)
    timestamp: str | None = None


class AnalyzeRequest(BaseModel):
    messages: list[AnalyzeMessage] = Field(min_length=1, max_length=MAX_MESSAGES)
    child: str
    platform: str | None = None
    engine: str | None = Field(default=None, pattern=ENGINE_PATTERN)


class ClaimRequest(BaseModel):
    code: str = Field(min_length=4, max_length=16)
    name: str = Field(default="Android phone", max_length=64)
    platform: str = Field(default="android", max_length=32)


class SettingsUpdate(BaseModel):
    engine: str | None = Field(default=None, pattern=ENGINE_PATTERN)
    thresholds: dict[str, float] | None = None
    retention_days: int | None = Field(default=None, ge=1, le=3650)
    redaction_enabled: bool | None = None
    alert_cooldown_seconds: int | None = Field(default=None, ge=0, le=86400)
