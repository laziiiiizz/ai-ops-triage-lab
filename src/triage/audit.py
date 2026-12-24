"""Append-only, hash-chained audit trail: each event commits to the one before it."""

import hashlib
import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from triage.security.pii import redact_pii

GENESIS = "0" * 64

type JsonValue = str | int | float | bool | list[JsonValue] | dict[str, JsonValue] | None


@dataclass(frozen=True, slots=True)
class AuditEvent:
    seq: int
    at: str
    kind: str
    data: dict[str, JsonValue]
    prev: str
    digest: str

    def as_dict(self) -> dict[str, JsonValue]:
        return {
            "seq": self.seq,
            "at": self.at,
            "kind": self.kind,
            "data": self.data,
            "prev": self.prev,
            "digest": self.digest,
        }


def _redacted(value: JsonValue) -> JsonValue:
    if isinstance(value, str):
        return redact_pii(value).text
    if isinstance(value, list):
        return [_redacted(v) for v in value]
    if isinstance(value, dict):
        return {k: _redacted(v) for k, v in value.items()}
    return value


def _digest(seq: int, at: str, kind: str, data: Mapping[str, JsonValue], prev: str) -> str:
    body = json.dumps(
        {"seq": seq, "at": at, "kind": kind, "data": data, "prev": prev},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )
    return hashlib.sha256(body.encode("ascii")).hexdigest()


class AuditLog:
    """In-memory trail; PII is redacted before an event is hashed, so it never enters the log."""

    def __init__(self, clock: Callable[[], datetime], prior: Sequence[AuditEvent] = ()) -> None:
        self._clock = clock
        self._events: list[AuditEvent] = list(prior)

    @property
    def events(self) -> tuple[AuditEvent, ...]:
        return tuple(self._events)

    def append(self, kind: str, data: Mapping[str, JsonValue]) -> AuditEvent:
        clean = {k: _redacted(v) for k, v in data.items()}
        prev = self._events[-1].digest if self._events else GENESIS
        seq = len(self._events)
        at = self._clock().isoformat()
        event = AuditEvent(seq, at, kind, clean, prev, _digest(seq, at, kind, clean, prev))
        self._events.append(event)
        return event

    def write_jsonl(self, path: Path) -> None:
        lines = (json.dumps(e.as_dict(), sort_keys=True, ensure_ascii=True) for e in self._events)
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def first_broken_event(events: Sequence[Mapping[str, object]]) -> int | None:
    """Index of the first event whose link or digest is wrong, or None if the chain holds."""
    prev = GENESIS
    for i, e in enumerate(events):
        try:
            expected = _digest(i, e["at"], e["kind"], e["data"], prev)  # type: ignore[arg-type]
        except (KeyError, TypeError):
            return i
        if e.get("seq") != i or e.get("prev") != prev or e.get("digest") != expected:
            return i
        prev = expected
    return None


class AuditChainError(ValueError):
    """A stored trail does not verify, so nothing may be appended to it."""


def load_events(rows: Sequence[Mapping[str, object]]) -> tuple[AuditEvent, ...]:
    """Rebuild a stored trail after checking every link."""
    broken = first_broken_event(rows)
    if broken is not None:
        raise AuditChainError(f"audit chain broken at event {broken}")
    return tuple(
        AuditEvent(
            int(r["seq"]),  # type: ignore[call-overload]
            str(r["at"]),
            str(r["kind"]),
            dict(r["data"]),  # type: ignore[call-overload]
            str(r["prev"]),
            str(r["digest"]),
        )
        for r in rows
    )


def read_jsonl(path: Path) -> list[dict[str, object]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]
