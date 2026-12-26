"""Load the runbook catalog; it is repo data, so any defect stops the load."""

import json
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, ValidationError

DATA_DIR = Path(__file__).resolve().parents[2] / "data"
RUNBOOKS_PATH = DATA_DIR / "runbooks.json"
HELPDESK_RUNBOOKS_PATH = DATA_DIR / "helpdesk_runbooks.json"


class RunbookError(ValueError):
    """The runbook file is malformed or inconsistent."""


class Runbook(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(pattern=r"^RB-\d{2}$")
    category: str = Field(pattern=r"^[a-z][a-z_]{1,63}$")
    title: str = Field(min_length=1, max_length=120)
    summary: str = Field(min_length=1, max_length=300)
    steps: tuple[str, ...] = Field(min_length=3, max_length=10)
    escalation: str = Field(min_length=1, max_length=300)


def load_runbooks(path: Path = RUNBOOKS_PATH) -> tuple[Runbook, ...]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not data.get("provenance"):
        raise RunbookError("runbook file must state its provenance")

    runbooks: list[Runbook] = []
    for i, raw in enumerate(data.get("runbooks", [])):
        try:
            runbooks.append(Runbook.model_validate(raw))
        except ValidationError as exc:
            label = raw.get("id", f"#{i}") if isinstance(raw, dict) else f"#{i}"
            raise RunbookError(
                f"runbook {label} is invalid: {exc.error_count()} error(s)"
            ) from None

    for field in ("id", "category"):
        values = [getattr(r, field) for r in runbooks]
        dupes = sorted({v for v in values if values.count(v) > 1})
        if dupes:
            raise RunbookError(f"duplicate {field}: {', '.join(dupes)}")
    return tuple(runbooks)


def categories(runbooks: tuple[Runbook, ...]) -> frozenset[str]:
    return frozenset(r.category for r in runbooks)
