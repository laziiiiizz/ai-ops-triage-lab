"""Frozen dev/pilot/held-out splits; a hash manifest proves no ticket moved or changed."""

import hashlib
import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

from triage.runbooks import DATA_DIR
from triage.tickets import Ticket

SPLITS_PATH = DATA_DIR / "splits.json"
SPLIT_NAMES = ("dev", "pilot", "heldout")
SHINGLE_WORDS = 8  # long enough that shared domain phrases are not flagged as leaks

_WORD = re.compile(r"[a-z0-9]+")


@dataclass(frozen=True, slots=True)
class Manifest:
    splits: dict[str, dict[str, str]]


def ticket_hash(ticket: Ticket) -> str:
    canonical = json.dumps(ticket.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def load_manifest(path: Path = SPLITS_PATH) -> Manifest:
    data = json.loads(path.read_text(encoding="utf-8"))
    return Manifest(splits={name: dict(data["splits"][name]) for name in SPLIT_NAMES})


def verify_manifest(tickets: Iterable[Ticket], manifest: Manifest) -> list[str]:
    """Return every mismatch between the data and the frozen manifest; empty means intact."""
    problems: list[str] = []
    owner: dict[str, str] = {}
    for name, entries in manifest.splits.items():
        for ticket_id in entries:
            if ticket_id in owner:
                problems.append(f"{ticket_id}: in more than one split")
            owner[ticket_id] = name

    frozen = {tid: h for entries in manifest.splits.values() for tid, h in entries.items()}
    seen = set()
    for ticket in tickets:
        seen.add(ticket.id)
        if ticket.id not in frozen:
            problems.append(f"{ticket.id}: not in any split")
        elif ticket_hash(ticket) != frozen[ticket.id]:
            problems.append(f"{ticket.id}: content changed since freeze")
    problems += [
        f"{tid}: in manifest but missing from data" for tid in sorted(frozen) if tid not in seen
    ]
    return problems


def split_tickets(tickets: Iterable[Ticket], manifest: Manifest, name: str) -> tuple[Ticket, ...]:
    ids = manifest.splits[name]
    return tuple(t for t in tickets if t.id in ids)


def _shingles(text: str) -> set[tuple[str, ...]]:
    words = _WORD.findall(text.lower())
    return {tuple(words[i : i + SHINGLE_WORDS]) for i in range(len(words) - SHINGLE_WORDS + 1)}


def find_leaks(heldout: Iterable[Ticket], sources: Mapping[str, str]) -> list[tuple[str, str]]:
    """List (source, ticket id) pairs where a held-out ticket's id or text appears in a source."""
    leaks: list[tuple[str, str]] = []
    targets = [(t.id, _shingles(t.subject + " " + t.body)) for t in heldout]
    for source, text in sources.items():
        text_shingles = _shingles(text)
        for ticket_id, shingles in targets:
            if re.search(rf"\b{re.escape(ticket_id)}\b", text) or shingles & text_shingles:
                leaks.append((source, ticket_id))
    return leaks
