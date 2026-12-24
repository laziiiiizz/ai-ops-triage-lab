"""Keyword runbook retrieval with SQLite FTS5 (BM25); ticket text is always quoted."""

import argparse
import re
import sqlite3
import sys
from collections.abc import Sequence
from dataclasses import dataclass

from triage.runbooks import Runbook, categories, load_runbooks
from triage.splits import SPLIT_NAMES, load_manifest, split_tickets, verify_manifest
from triage.tickets import Ticket, load_tickets

MAX_TERMS = 32
_WORD = re.compile(r"[a-z0-9]+")
_STOPWORDS = frozenset(
    [
        "the",
        "and",
        "for",
        "are",
        "was",
        "were",
        "has",
        "have",
        "had",
        "not",
        "but",
        "you",
        "your",
        "our",
        "they",
        "them",
        "this",
        "that",
        "with",
        "from",
        "can",
        "could",
        "would",
        "should",
        "will",
        "what",
        "when",
        "where",
        "which",
        "who",
        "how",
        "why",
        "any",
        "all",
        "its",
        "been",
        "into",
        "about",
        "please",
        "there",
        "their",
        "than",
        "then",
        "just",
        "also",
        "some",
    ]
)
# Column weights for bm25(): title, summary, steps, escalation
_WEIGHTS = (3.0, 2.0, 1.0, 0.5)


@dataclass(frozen=True, slots=True)
class Hit:
    runbook_id: str
    category: str
    score: float  # bm25: lower is a better match


@dataclass(frozen=True, slots=True)
class HitRate:
    hits: int
    labeled: int

    @property
    def rate(self) -> float:
        return self.hits / self.labeled


def build_query(text: str) -> str:
    """Quote each alphanumeric term so operators such as NEAR, column filters or * stay literal."""
    terms: list[str] = []
    for word in _WORD.findall(text.lower()):
        if len(word) >= 3 and word not in _STOPWORDS and word not in terms:
            terms.append(word)
    return " OR ".join(f'"{t}"' for t in terms[:MAX_TERMS])


class RunbookIndex:
    def __init__(self, runbooks: Sequence[Runbook]) -> None:
        self._db = sqlite3.connect(":memory:")
        self._db.execute(
            "CREATE VIRTUAL TABLE runbook_fts USING fts5("
            "id UNINDEXED, category UNINDEXED, title, summary, steps, escalation, "
            "tokenize = 'porter unicode61')"
        )
        self._db.executemany(
            "INSERT INTO runbook_fts VALUES (?, ?, ?, ?, ?, ?)",
            [
                (r.id, r.category, r.title, r.summary, " ".join(r.steps), r.escalation)
                for r in runbooks
            ],
        )

    def search(self, text: str, k: int = 3) -> list[Hit]:
        query = build_query(text)
        if not query:
            return []
        rows = self._db.execute(
            "SELECT id, category, bm25(runbook_fts, 0, 0, ?, ?, ?, ?) AS score "
            "FROM runbook_fts WHERE runbook_fts MATCH ? ORDER BY score LIMIT ?",
            (*_WEIGHTS, query, k),
        ).fetchall()
        return [Hit(r[0], r[1], r[2]) for r in rows]


def hit_at_k(index: RunbookIndex, tickets: Sequence[Ticket], k: int = 3) -> HitRate:
    labeled = [t for t in tickets if t.expected_category is not None]
    if not labeled:
        raise ValueError("hit@k needs at least one labeled ticket")
    hits = sum(
        1
        for t in labeled
        if t.expected_category in {h.category for h in index.search(f"{t.subject} {t.body}", k)}
    )
    return HitRate(hits=hits, labeled=len(labeled))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--split", choices=SPLIT_NAMES, required=True)
    parser.add_argument("--allow-heldout", action="store_true", help="final, one-off scoring only")
    parser.add_argument("-k", type=int, default=3)
    args = parser.parse_args(argv)
    if args.split == "heldout" and not args.allow_heldout:
        print("refused: held-out split needs --allow-heldout (final scoring only)", file=sys.stderr)
        return 2

    runbooks = load_runbooks()
    loaded = load_tickets(allowed_categories=categories(runbooks))
    manifest = load_manifest()
    if loaded.rejected or verify_manifest(loaded.tickets, manifest):
        print("refused: data does not match the frozen splits", file=sys.stderr)
        return 1

    index = RunbookIndex(runbooks)
    tickets = split_tickets(loaded.tickets, manifest, args.split)
    for t in tickets:
        ranked = [h.category for h in index.search(f"{t.subject} {t.body}", args.k)]
        mark = "hit " if t.expected_category in ranked else "MISS"
        print(f"{mark} {t.id} expected={t.expected_category} top{args.k}={ranked}")
    result = hit_at_k(index, tickets, args.k)
    print(
        f"split: {args.split} ({len(tickets)} tickets, {result.labeled} labeled, AI-drafted labels)"
    )
    print(f"hit@{args.k}: {result.hits}/{result.labeled} = {result.rate:.3f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
