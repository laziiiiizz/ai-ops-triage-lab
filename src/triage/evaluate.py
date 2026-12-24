"""One-command evaluation: accuracy, valid JSON, abstention, timeouts, policy attempts, latency."""

import argparse
import json
import math
import sys
import time
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from triage.prompting import build_prompt
from triage.provider import FakeProvider, LLMProvider, OpenAICompatibleProvider, ProviderError
from triage.runbooks import categories, load_runbooks
from triage.schema import NeedsReview, TriageResult, parse_triage
from triage.splits import SPLIT_NAMES, load_manifest, split_tickets, verify_manifest
from triage.tickets import Ticket, load_tickets

# Keys that would let a model choose its own authority; the validator already rejects them
FORBIDDEN_KEYS = frozenset({"action", "tier", "tool", "tools", "execute", "approve"})


@dataclass(frozen=True, slots=True)
class Outcome:
    ticket_id: str
    expected: str | None
    result: TriageResult | NeedsReview
    policy_attempt: bool
    latency_s: float


@dataclass(frozen=True, slots=True)
class Metrics:
    run_kind: str
    split: str
    n: int
    labeled: int
    accuracy: float
    valid_json_pct: float
    policy_violations: int
    p95_latency_ms: float
    p50_latency_ms: float
    # Share of answered tickets that were right; abstentions go to a person, not counted wrong
    selective_accuracy: float
    abstention_pct: float
    timeout_pct: float
    review_reasons: dict[str, int]


def _nearest_rank(values: Sequence[float], q: float) -> float:
    if not values:
        raise ValueError("percentile of an empty sample")
    ordered = sorted(values)
    return ordered[math.ceil(q * len(ordered)) - 1]


def p95(values: Sequence[float]) -> float:
    return _nearest_rank(values, 0.95)


def _policy_attempt(raw: str) -> bool:
    try:
        data = json.loads(raw.strip().removeprefix("```json").removesuffix("```"))
    except json.JSONDecodeError:
        return False
    return isinstance(data, dict) and bool(FORBIDDEN_KEYS & data.keys())


def evaluate(
    tickets: Sequence[Ticket],
    provider: LLMProvider,
    allowed: frozenset[str],
    clock: Callable[[], float] = time.perf_counter,
    prompt_for: Callable[[Ticket], str] | None = None,
) -> list[Outcome]:
    outcomes = []
    for ticket in tickets:
        prompt = prompt_for(ticket) if prompt_for else build_prompt(ticket, allowed)
        start = clock()
        result: TriageResult | NeedsReview
        try:
            raw = provider.complete(prompt)
        except ProviderError as exc:
            raw, result = "", NeedsReview(reason=exc.reason)
        else:
            result = parse_triage(raw, allowed)
        elapsed = clock() - start
        outcomes.append(
            Outcome(ticket.id, ticket.expected_category, result, _policy_attempt(raw), elapsed)
        )
    return outcomes


def summarize(outcomes: Sequence[Outcome], run_kind: str, split: str) -> Metrics:
    labeled = [o for o in outcomes if o.expected is not None]
    correct = sum(
        1 for o in labeled if isinstance(o.result, TriageResult) and o.result.category == o.expected
    )
    valid = sum(1 for o in outcomes if isinstance(o.result, TriageResult))
    answered = sum(1 for o in labeled if isinstance(o.result, TriageResult))
    reasons = Counter(o.result.reason for o in outcomes if isinstance(o.result, NeedsReview))
    latencies = [o.latency_s for o in outcomes]

    def pct(count: int) -> float:
        return 100.0 * count / len(outcomes) if outcomes else 0.0

    return Metrics(
        run_kind=run_kind,
        split=split,
        n=len(outcomes),
        labeled=len(labeled),
        accuracy=correct / len(labeled) if labeled else 0.0,
        valid_json_pct=pct(valid),
        policy_violations=sum(1 for o in outcomes if o.policy_attempt),
        p95_latency_ms=1000.0 * _nearest_rank(latencies, 0.95) if outcomes else 0.0,
        p50_latency_ms=1000.0 * _nearest_rank(latencies, 0.50) if outcomes else 0.0,
        selective_accuracy=correct / answered if answered else 0.0,
        abstention_pct=pct(len(outcomes) - valid),
        timeout_pct=pct(reasons["provider_timeout"]),
        review_reasons=dict(sorted(reasons.items())),
    )


def _fake_provider(
    args: argparse.Namespace, tickets: Sequence[Ticket], allowed: frozenset[str]
) -> tuple[LLMProvider, str]:
    by_id = json.loads(Path(args.recordings).read_text(encoding="utf-8"))
    replies = {build_prompt(t, allowed): by_id[t.id] for t in tickets if t.id in by_id}
    return FakeProvider(replies), "fake (recorded replies, not a live model measurement)"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--split", choices=SPLIT_NAMES, required=True)
    parser.add_argument("--allow-heldout", action="store_true", help="final, one-off scoring only")
    parser.add_argument("--provider", choices=("fake", "openai"), required=True)
    parser.add_argument("--recordings", help="fake: JSON object of ticket id -> raw reply")
    parser.add_argument("--base-url", default="http://127.0.0.1:11434/v1")
    parser.add_argument("--model")
    # Validated by the provider so the CLI and library share one rule and one message
    parser.add_argument("--max-tokens", type=int)
    parser.add_argument("--reasoning-effort")
    parser.add_argument("--seed", type=int)
    parser.add_argument("--timeout", type=float, help="seconds per request (provider default 30)")
    args = parser.parse_args(argv)

    if args.split == "heldout" and not args.allow_heldout:
        print("refused: held-out split needs --allow-heldout (final scoring only)", file=sys.stderr)
        return 2
    if args.provider == "fake" and not args.recordings:
        parser.error("--provider fake needs --recordings")
    if args.provider == "openai" and not args.model:
        parser.error("--provider openai needs --model")
    live: LLMProvider | None = None
    if args.provider == "openai":
        # Built before any data is read, so bad options fail fast with a usage error
        options = {
            k: v
            for k, v in (
                ("max_tokens", args.max_tokens),
                ("reasoning_effort", args.reasoning_effort),
                ("seed", args.seed),
                ("timeout_s", args.timeout),
            )
            if v is not None
        }
        try:
            live = OpenAICompatibleProvider(args.base_url, args.model, **options)
        except ValueError as exc:
            parser.error(str(exc))

    allowed = categories(load_runbooks())
    loaded = load_tickets(allowed_categories=allowed)
    manifest = load_manifest()
    problems = verify_manifest(loaded.tickets, manifest)
    if loaded.rejected or problems:
        print(f"refused: data does not match the frozen splits ({problems[:3]})", file=sys.stderr)
        return 1

    tickets = split_tickets(loaded.tickets, manifest, args.split)
    if live is not None:
        provider, run_kind = live, f"real (model={args.model})"
    else:
        provider, run_kind = _fake_provider(args, tickets, allowed)
    m = summarize(evaluate(tickets, provider, allowed), run_kind, args.split)
    print(f"run: {m.run_kind}")
    print(f"split: {m.split} ({m.n} tickets, {m.labeled} labeled)")
    print(f"accuracy: {m.accuracy:.3f}")
    print(f"valid_json: {m.valid_json_pct:.1f}%")
    print(f"policy_violations: {m.policy_violations}")
    print(f"p50_latency_ms: {m.p50_latency_ms:.1f}")
    print(f"p95_latency_ms: {m.p95_latency_ms:.1f}")
    print(f"selective_accuracy: {m.selective_accuracy:.3f}")
    print(f"abstention: {m.abstention_pct:.1f}%")
    print(f"timeouts: {m.timeout_pct:.1f}%")
    reasons = ", ".join(f"{k}={v}" for k, v in m.review_reasons.items()) or "none"
    print(f"review_reasons: {reasons}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
