"""Load intake tickets from JSON Lines; bad rows get a reason code and are never echoed."""

import json
import re
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from triage.runbooks import DATA_DIR

TICKETS_PATH = DATA_DIR / "tickets.jsonl"
HELPDESK_TICKETS_PATH = DATA_DIR / "helpdesk_tickets.jsonl"
MAX_LINE_BYTES = 8_192
MAX_ROWS = 5_000

_HTML_TAG = re.compile(r"<\s*/?\s*[a-zA-Z][^>]*>")
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


class TicketFileError(ValueError):
    """The file as a whole cannot be accepted."""


class Channel(StrEnum):
    EMAIL = "email"
    PHONE = "phone"
    PORTAL = "portal"


class Ticket(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(pattern=r"^T-\d{3}$")
    channel: Channel
    subject: str = Field(min_length=1, max_length=200)
    body: str = Field(min_length=1, max_length=4_000)
    created_at: datetime
    expected_category: str | None = None
    label_source: Literal["draft", "owner"] | None = None

    @model_validator(mode="after")
    def _label_has_source(self) -> Self:
        if (self.expected_category is None) != (self.label_source is None):
            raise ValueError("expected_category and label_source go together")
        return self


@dataclass(frozen=True, slots=True)
class Rejection:
    line: int
    reason: str


@dataclass(frozen=True, slots=True)
class LoadResult:
    tickets: tuple[Ticket, ...]
    rejected: tuple[Rejection, ...]


def _check_row(raw: str, allowed_categories: frozenset[str]) -> Ticket | str:
    if len(raw.encode("utf-8")) > MAX_LINE_BYTES:
        return "too_large"
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return "invalid_json"
    if not isinstance(data, dict):
        return "schema"
    try:
        ticket = Ticket.model_validate(data)
    except ValidationError:
        return "schema"
    text = ticket.subject + "\n" + ticket.body
    if _HTML_TAG.search(text):
        return "html"
    # Escape sequences can rewrite an operator's terminal or log view
    if _CONTROL.search(text.replace("\n", " ").replace("\t", " ")):
        return "control_chars"
    if ticket.expected_category is not None and ticket.expected_category not in allowed_categories:
        return "unknown_category"
    return ticket


def load_tickets(
    path: Path = TICKETS_PATH, allowed_categories: frozenset[str] = frozenset()
) -> LoadResult:
    lines = path.read_text(encoding="utf-8").splitlines()
    if sum(1 for line in lines if line.strip()) > MAX_ROWS:
        raise TicketFileError(f"more than {MAX_ROWS} rows")

    tickets: list[Ticket] = []
    rejected: list[Rejection] = []
    seen: set[str] = set()
    for number, raw in enumerate(lines, start=1):
        if not raw.strip():
            continue
        outcome = _check_row(raw, allowed_categories)
        if isinstance(outcome, str):
            rejected.append(Rejection(number, outcome))
        elif outcome.id in seen:
            rejected.append(Rejection(number, "duplicate_id"))
        else:
            seen.add(outcome.id)
            tickets.append(outcome)
    return LoadResult(tuple(tickets), tuple(rejected))
