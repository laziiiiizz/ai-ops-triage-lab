"""Reproducible end-to-end run: the five dev tickets from intake to a final state.

Tier-1 cases are approved by one synthetic reviewer, tier-2 cases rejected by another.
Exits non-zero unless every case reaches a final state, every audit chain verifies and no
action was authorized without a recorded approval.

  uv run python tools/demo_run.py --db out/demo.db                      # recorded replies
  uv run python tools/demo_run.py --db out/demo.db --model qwen3.5:latest  # local model
"""

import argparse
import json
import secrets
import sys
from datetime import UTC, datetime
from pathlib import Path

from triage.approval import Verdict
from triage.bankstub.store import load_store
from triage.casestore import CaseStore
from triage.identity import SyntheticIdentityProvider, load_directory
from triage.prompting import build_prompt
from triage.provider import FakeProvider, LLMProvider, OpenAICompatibleProvider
from triage.runbooks import DATA_DIR, categories, load_runbooks
from triage.scenarios import run_scenarios
from triage.splits import load_manifest, split_tickets
from triage.tickets import Ticket, load_tickets
from triage.workflow import AUTHORIZATION_KINDS, AUTHORIZED, Runtime, decide, open_case

FINAL = {AUTHORIZED, "rejected", "human_review", "completed"}
APPROVER, REJECTER = "human:dana.reviewer", "human:sam.lead"
REASON = "Checked the payment record against the runbook steps."


def _provider(model: str | None, tickets: tuple[Ticket, ...]) -> tuple[LLMProvider, dict[str, str]]:
    if model:
        provider = OpenAICompatibleProvider(
            "http://127.0.0.1:11434/v1",
            model,
            timeout_s=60,
            max_tokens=256,
            reasoning_effort="none",
        )
        return provider, {"provider": "openai-compatible", "model": model}
    allowed = categories(load_runbooks())
    replies = json.loads((DATA_DIR / "demo_recordings.json").read_text(encoding="utf-8"))
    recordings = {build_prompt(t, allowed): replies.get(t.id, "") for t in tickets}
    return FakeProvider(recordings), {"provider": "fake", "model": "recorded-replies"}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--model", help="local Ollama model; omit for recorded replies")
    parser.add_argument(
        "--scenarios", action="store_true", help="run the 13 scripted demo scenarios"
    )
    args = parser.parse_args(argv)
    if args.db.exists():
        parser.error(f"{args.db} exists; use a new path so earlier evidence is kept")
    if args.scenarios:
        results = run_scenarios(args.db)
        for r in results:
            print(f"{'PASS' if r.passed else 'FAIL'} {r.ticket_id} {r.name}: {r.actual}")
        failed = sum(not r.passed for r in results)
        print(f"scenarios={len(results)} failed={failed} db={args.db}")
        return 1 if failed else 0

    runbooks = load_runbooks()
    loaded = load_tickets(allowed_categories=categories(runbooks))
    tickets = split_tickets(loaded.tickets, load_manifest(), "dev")
    provider, info = _provider(args.model, tickets)
    cases = CaseStore(args.db)
    rt = Runtime(provider, info, runbooks, load_store(), cases, lambda: datetime.now(UTC))
    idp = SyntheticIdentityProvider(secrets.token_bytes(32), load_directory())

    failures = 0
    for ticket in tickets:
        opened = open_case(ticket, rt)
        final = opened
        case = cases.case(opened.request_id)
        if opened.outcome == "awaiting_review" and case is not None:
            approve = case.tier == 1
            who, verdict = (APPROVER, Verdict.APPROVE) if approve else (REJECTER, Verdict.REJECT)
            token = idp.issue(
                who, case.request_id, verdict.value, case.case_digest, reason=REASON, at=rt.clock()
            )
            final = decide(
                case.request_id,
                approver=who,
                verdict=verdict,
                reason=REASON,
                token=token,
                rt=rt,
                idp=idp,
            )
        kinds = [e.kind for e in cases.events(opened.request_id)]
        decision = cases.decision(opened.request_id)
        unapproved = bool(AUTHORIZATION_KINDS & set(kinds)) and (
            decision is None or decision.verdict != "approve"
        )
        ok = final.outcome in FINAL and not unapproved
        failures += not ok
        tier = case.tier if case else None
        print(
            f"{ticket.id} tier={tier} action={case.action if case else None} "
            f"opened={opened.outcome} final={final.outcome}"
            f"{' (' + final.why + ')' if final.why else ''} events={len(kinds)} "
            f"{'OK' if ok else 'FAIL'}"
        )
    cases.close()
    print(f"cases={len(tickets)} final_state_failures={failures} db={args.db}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
