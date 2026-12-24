"""Turn raw model output into a validated triage result, or a request for human review."""

import json
from dataclasses import dataclass
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, ValidationError

MAX_RAW_CHARS = 20_000

_FENCE = "```"


class Priority(StrEnum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"


class TriageResult(BaseModel):
    """What the model must return for every ticket."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    category: str = Field(min_length=1, max_length=64)
    priority: Priority
    confidence: float = Field(ge=0.0, le=1.0)
    missing_info: list[str] = Field(default_factory=list, max_length=10)
    summary: str = Field(min_length=1, max_length=500)


@dataclass(frozen=True, slots=True)
class NeedsReview:
    """The output could not be trusted, so a person handles the ticket."""

    reason: str


class _DuplicateKeyError(ValueError):
    pass


def _no_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    """json.loads keeps the last duplicate, so a reader and the parser could disagree."""
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise _DuplicateKeyError(key)
        result[key] = value
    return result


def _unfence(raw: str) -> str:
    """Drop one markdown code fence; plain string checks keep this linear on hostile padding."""
    text = raw.strip()
    if not text.startswith(_FENCE):
        return text
    body = text[len(_FENCE) :]
    if body[:4].lower() == "json":
        body = body[4:]
    if len(body) < len(_FENCE) or not body.endswith(_FENCE):
        return text
    return body[: -len(_FENCE)].strip()


def parse_triage(raw: str, allowed_categories: frozenset[str]) -> TriageResult | NeedsReview:
    """Validate model output; anything unexpected fails closed to NeedsReview."""
    if not allowed_categories:
        raise ValueError("allowed_categories must not be empty")
    if len(raw) > MAX_RAW_CHARS:
        return NeedsReview(reason="too_large")

    text = _unfence(raw)
    try:
        data = json.loads(text, object_pairs_hook=_no_duplicate_keys)
    except _DuplicateKeyError:
        return NeedsReview(reason="duplicate_keys")
    except json.JSONDecodeError:
        return NeedsReview(reason="invalid_json")
    if not isinstance(data, dict):
        return NeedsReview(reason="schema")

    try:
        result = TriageResult.model_validate(data)
    except ValidationError:
        return NeedsReview(reason="schema")
    if result.category not in allowed_categories:
        return NeedsReview(reason="unknown_category")
    return result
