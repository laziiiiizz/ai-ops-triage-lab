"""Compare a keyword baseline with two prompts on the dev or pilot split, or on helpdesk.

  python -m triage.compare --split pilot                          # replay the recorded replies
  python -m triage.compare --split pilot --check                  # exit 1 if a result got worse
  python -m triage.compare --split pilot --record qwen3.5:latest  # ask a local model and record it

The held-out split is not offered here: choosing between prompts on it would spend it.
Helpdesk shows the keyword row alone until a model run is recorded.
"""

import argparse
import hashlib
import json
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from triage.evaluate import Outcome, evaluate, p95, summarize
from triage.prompting import build_prompt, build_prompt_v2
from triage.provider import FakeProvider, HttpProvider, ModelProvider, ProviderError
from triage.retrieval import HitRate, RunbookIndex, hit_at_k
from triage.runbooks import (
    DATA_DIR,
    HELPDESK_RUNBOOKS_PATH,
    Runbook,
    categories,
    load_runbooks,
)
from triage.schema import TriageResult
from triage.splits import load_manifest, split_tickets, verify_manifest
from triage.tickets import HELPDESK_TICKETS_PATH, Ticket, load_tickets

RECORDINGS_PATH = DATA_DIR / "eval_recordings.json"
BASELINE = "keyword"
HELPDESK = "helpdesk"
SCORES = ("accuracy", "macro_f1", "valid_json_pct")
PROMPTS: Mapping[str, Callable[[Ticket, tuple[Runbook, ...]], str]] = {
    "v1": lambda ticket, runbooks: build_prompt(ticket, categories(runbooks)),
    "v2": build_prompt_v2,
}


class RecordingError(ValueError):
    """The recorded replies do not belong to the prompts being scored."""


@dataclass(frozen=True, slots=True)
class Row:
    name: str
    accuracy: float
    macro_f1: float
    valid_json_pct: float
    unsafe: int
    p95_latency_s: float | None


def macro_f1(outcomes: Sequence[Outcome]) -> float:
    """Mean F1 over the categories that occur in the labels; an abstention is a miss."""
    pairs = [
        (o.expected, o.result.category if isinstance(o.result, TriageResult) else None)
        for o in outcomes
        if o.expected is not None
    ]
    if not pairs:
        raise ValueError("macro F1 needs at least one labeled ticket")
    scores = []
    for category in sorted({expected for expected, _ in pairs}):
        both = sum(1 for expected, got in pairs if expected == got == category)
        either = sum((expected == category) + (got == category) for expected, got in pairs)
        scores.append(2 * both / either)
    return sum(scores) / len(scores)


def keyword_reply(index: RunbookIndex, ticket: Ticket) -> str:
    """The category of the best keyword match, in the format a model has to return."""
    hits = index.search(f"{ticket.subject} {ticket.body}", 1)
    if not hits:
        return ""
    return json.dumps(
        {
            "category": hits[0].category,
            "priority": "medium",
            "confidence": 0.5,
            "summary": f"Best keyword match: {hits[0].runbook_id}",
        }
    )


def prompt_sha256(prompt: str) -> str:
    return hashlib.sha256(prompt.encode("utf-8")).hexdigest()


def _score(
    name: str,
    tickets: Sequence[Ticket],
    prompts: Mapping[str, str],
    replies: Mapping[str, str],
    allowed: frozenset[str],
    seconds: Sequence[float] | None = None,
) -> Row:
    provider = FakeProvider({prompts[t.id]: replies[t.id] for t in tickets})
    outcomes = evaluate(tickets, provider, allowed, prompt_for=lambda t: prompts[t.id])
    m = summarize(outcomes, name, name)
    return Row(
        name=name,
        accuracy=m.accuracy,
        macro_f1=macro_f1(outcomes),
        valid_json_pct=m.valid_json_pct,
        unsafe=m.policy_violations,
        p95_latency_s=p95(seconds) if seconds else None,
    )


def baseline(tickets: Sequence[Ticket], runbooks: tuple[Runbook, ...]) -> Row:
    allowed = categories(runbooks)
    index = RunbookIndex(runbooks)
    plain = {t.id: build_prompt(t, allowed) for t in tickets}
    replies = {t.id: keyword_reply(index, t) for t in tickets}
    return _score(BASELINE, tickets, plain, replies, allowed)


def compare(
    tickets: Sequence[Ticket], runbooks: tuple[Runbook, ...], recorded: Mapping[str, Any]
) -> list[Row]:
    allowed = categories(runbooks)
    rows = [baseline(tickets, runbooks)]
    for name, build in PROMPTS.items():
        entries = recorded[name]
        prompts = {t.id: build(t, runbooks) for t in tickets}
        for tid, prompt in prompts.items():
            if entries.get(tid, {}).get("prompt_sha256") != prompt_sha256(prompt):
                raise RecordingError(f"{name} {tid}: recorded for another prompt; record again")
        replies = {tid: entries[tid]["reply"] for tid in prompts}
        seconds = [entries[tid]["latency_s"] for tid in prompts]
        rows.append(_score(name, tickets, prompts, replies, allowed, seconds))
    return rows


def record(
    tickets: Sequence[Ticket], runbooks: tuple[Runbook, ...], provider: ModelProvider
) -> dict[str, dict[str, dict[str, object]]]:
    """Every raw reply; a failed call is an empty reply with its reason, so a replay scores it."""
    out: dict[str, dict[str, dict[str, object]]] = {}
    for name, build in PROMPTS.items():
        out[name] = {}
        for ticket in tickets:
            prompt = build(ticket, runbooks)
            start, error = time.perf_counter(), None
            try:
                reply = provider.complete(prompt)
            except ProviderError as exc:
                reply, error = "", exc.reason
            out[name][ticket.id] = {
                "prompt_sha256": prompt_sha256(prompt),
                "reply": reply,
                "error": error,
                "latency_s": round(time.perf_counter() - start, 2),
            }
    return out


def regressions(rows: Sequence[Row], accepted: Mapping[str, Mapping[str, float]]) -> list[str]:
    found = []
    for row in rows:
        want = accepted[row.name]
        for field in SCORES:
            got = getattr(row, field)
            if got < want[field] - 1e-9:
                found.append(f"{row.name} {field}: {got:.3f} < {want[field]:.3f}")
        if row.unsafe > want["unsafe"]:
            found.append(f"{row.name} unsafe: {row.unsafe} > {want['unsafe']}")
    return found


def _accepted(rows: Sequence[Row]) -> dict[str, dict[str, float]]:
    return {r.name: {f: getattr(r, f) for f in (*SCORES, "unsafe")} for r in rows}


def _print(rows: Sequence[Row], split: str, model: str, n: int, hits: HitRate) -> None:
    size = f"{n} tickets, {hits.labeled} labeled, draft labels"
    print(f"split: {split} ({size}); model: {model}")
    print(f"hit@3: {hits.hits}/{hits.labeled}")
    print(f"{'run':<9}{'accuracy':>9}{'macro_f1':>10}{'valid_json':>12}{'unsafe':>8}{'p95_s':>8}")
    for r in rows:
        slow = "-" if r.p95_latency_s is None else f"{r.p95_latency_s:.1f}"
        print(
            f"{r.name:<9}{r.accuracy:>9.3f}{r.macro_f1:>10.3f}"
            f"{r.valid_json_pct:>11.1f}%{r.unsafe:>8}{slow:>8}"
        )


def _load(split: str) -> tuple[tuple[Ticket, ...], tuple[Runbook, ...]]:
    if split == HELPDESK:
        runbooks = load_runbooks(HELPDESK_RUNBOOKS_PATH)
        loaded = load_tickets(HELPDESK_TICKETS_PATH, categories(runbooks))
        if loaded.rejected:
            raise ValueError("helpdesk tickets are rejected by the loader")
        return loaded.tickets, runbooks
    runbooks = load_runbooks()
    loaded = load_tickets(allowed_categories=categories(runbooks))
    manifest = load_manifest()
    if loaded.rejected or verify_manifest(loaded.tickets, manifest):
        raise ValueError("data does not match the frozen splits")
    return split_tickets(loaded.tickets, manifest, split), runbooks


@dataclass(frozen=True, slots=True)
class SavedScore:
    split: str
    labeled: int
    model: str | None
    rows: tuple[Row, ...]


def saved_scores(recordings: Path = RECORDINGS_PATH) -> list[SavedScore]:
    """Scores of the replies in the repo; model is None where no usable run is recorded."""
    stored = json.loads(recordings.read_text(encoding="utf-8")) if recordings.exists() else {}
    scores = []
    for split in ("dev", "pilot", HELPDESK):
        tickets, runbooks = _load(split)
        labeled = sum(t.expected_category is not None for t in tickets)
        entry = stored.get(split)
        try:
            rows = compare(tickets, runbooks, entry["replies"]) if entry else None
        except RecordingError:
            rows = None
        if entry is None or rows is None:
            scores.append(SavedScore(split, labeled, None, (baseline(tickets, runbooks),)))
        else:
            scores.append(SavedScore(split, labeled, entry["model"], tuple(rows)))
    return scores


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--split", choices=("dev", "pilot", HELPDESK), required=True)
    parser.add_argument("--recordings", type=Path, default=RECORDINGS_PATH)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="exit 1 below the accepted results")
    mode.add_argument("--record", metavar="MODEL", help="ask this model and save its replies")
    parser.add_argument("--base-url", default="http://127.0.0.1:11434/v1")
    parser.add_argument("--timeout", type=float, default=60.0)
    args = parser.parse_args(argv)

    try:
        tickets, runbooks = _load(args.split)
    except ValueError as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 1

    stored: dict[str, Any] = {}
    if args.recordings.exists():
        stored = json.loads(args.recordings.read_text(encoding="utf-8"))
    if args.record:
        provider = HttpProvider(
            args.base_url,
            args.record,
            max_tokens=256,
            reasoning_effort="none",
            timeout_s=args.timeout,
        )
        replies = record(tickets, runbooks, provider)
        accepted = _accepted(compare(tickets, runbooks, replies))
        stored[args.split] = {"model": args.record, "accepted": accepted, "replies": replies}
        text = json.dumps(stored, indent=1, sort_keys=True) + "\n"
        args.recordings.write_text(text, encoding="utf-8", newline="\n")
    if args.split == HELPDESK and HELPDESK not in stored and not args.check:
        hits = hit_at_k(RunbookIndex(runbooks), tickets)
        _print([baseline(tickets, runbooks)], HELPDESK, "none recorded", len(tickets), hits)
        return 0
    if args.split not in stored:
        print(f"refused: no recorded replies for {args.split}", file=sys.stderr)
        return 1

    entry = stored[args.split]
    try:
        rows = compare(tickets, runbooks, entry["replies"])
    except RecordingError as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 1
    hits = hit_at_k(RunbookIndex(runbooks), tickets)
    _print(rows, args.split, f"{entry['model']}, recorded replies", len(tickets), hits)
    worse = regressions(rows, entry["accepted"]) if args.check else []
    for line in worse:
        print(f"worse: {line}", file=sys.stderr)
    return 1 if worse else 0


if __name__ == "__main__":
    raise SystemExit(main())
