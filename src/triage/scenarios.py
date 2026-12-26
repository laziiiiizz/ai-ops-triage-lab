"""Scripted demo scenarios on the synthetic demo tickets, each with the outcome it must reach.

Covers success, rejection, tier-2 enforcement, review-window expiry, suspicious input,
provider failure, unsupported action, replay, execution through the ledger (once, replay,
its own 15-minute window, rejected cases) and recovery after a restart. Recorded model
replies keep the run deterministic; nothing is sent or changed.
"""

import json
import secrets
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

from triage.approval import Verdict
from triage.audit import AuditChainError
from triage.bankstub.store import load_store
from triage.casestore import CaseStore
from triage.catalog import openable_ticket
from triage.execution import AUTHORIZATION_WINDOW, ExecutionLedger
from triage.identity import SyntheticIdentityProvider, load_directory
from triage.prompting import build_prompt
from triage.provider import FakeProvider
from triage.runbooks import DATA_DIR, categories, load_runbooks
from triage.workflow import Outcome, Runtime, decide, execute, expire_overdue, open_case, status

APPROVER, LEAD = "human:dana.reviewer", "human:sam.lead"
EXECUTOR = "service:executor"
REASON = "Checked the payment record against the runbook steps."


@dataclass(frozen=True, slots=True)
class ScenarioResult:
    name: str
    ticket_id: str
    expected: str
    actual: str
    request_id: str

    @property
    def passed(self) -> bool:
        return self.expected == self.actual


class _Clock:
    """Real time plus a manual offset, so expiry can be shown without waiting."""

    def __init__(self) -> None:
        self.offset = timedelta(0)

    def __call__(self) -> datetime:
        return datetime.now(UTC) + self.offset


def _runtime(cases: CaseStore, clock: _Clock) -> Runtime:
    runbooks = load_runbooks()
    allowed = categories(runbooks)
    replies = json.loads((DATA_DIR / "demo_recordings.json").read_text(encoding="utf-8"))
    recordings = {
        build_prompt(openable_ticket(tid), allowed): raw
        for tid, raw in replies.items()
        if tid.startswith("T-9")
    }
    return Runtime(
        FakeProvider(recordings),
        {"provider": "fake", "model": "recorded-replies"},
        runbooks,
        load_store(),
        cases,
        clock,
    )


def _review(
    rt: Runtime,
    idp: SyntheticIdentityProvider,
    rid: str,
    who: str,
    verdict: Verdict,
    token: str | None = None,
) -> Outcome:
    case = rt.cases.case(rid)
    if case is None:
        return Outcome(rid, "refused", "unknown_case")
    tok = token or idp.issue(
        who, rid, verdict.value, case.case_digest, reason=REASON, at=rt.clock()
    )
    return decide(rid, approver=who, verdict=verdict, reason=REASON, token=tok, rt=rt, idp=idp)


def _recorded(rt: Runtime, rid: str) -> Outcome:
    """The outcome exactly as stored in the audit trail."""
    last = [e.data for e in rt.cases.events(rid) if e.kind == "outcome"][-1]
    why = last.get("why")
    return Outcome(rid, str(last["outcome"]), str(why) if why else None)


def _label(out: Outcome) -> str:
    return f"{out.outcome} ({out.why})" if out.why else out.outcome


def run_scenarios(db_path: Path) -> list[ScenarioResult]:
    if db_path.exists():
        raise FileExistsError(f"{db_path} exists; use a new path so earlier evidence is kept")
    clock = _Clock()
    cases = CaseStore(db_path)
    rt = _runtime(cases, clock)
    idp = SyntheticIdentityProvider(secrets.token_bytes(32), load_directory())
    results: list[ScenarioResult] = []

    def run(name: str, tid: str, expected: str, step: Callable[[str], Outcome]) -> str:
        rid = open_case(openable_ticket(tid), rt).request_id
        results.append(ScenarioResult(name, tid, expected, _label(step(rid)), rid))
        return rid

    rid_rejected = run(
        "reviewer rejects",
        "T-901",
        "rejected",
        lambda rid: _review(rt, idp, rid, APPROVER, Verdict.REJECT),
    )
    run(
        "label and runbook disagree: approval refused",
        "T-904",
        "refused (tier2_reject_only)",
        lambda rid: _review(rt, idp, rid, APPROVER, Verdict.APPROVE),
    )
    run(
        "suspicious input is not authorized even when approved",
        "T-902",
        "human_review (injection_signal)",
        lambda rid: _review(rt, idp, rid, APPROVER, Verdict.APPROVE),
    )
    run(
        "fraud case is recommend-only: approval refused",
        "T-903",
        "refused (tier2_reject_only)",
        lambda rid: _review(rt, idp, rid, LEAD, Verdict.APPROVE),
    )
    run(
        "truncated model reply goes to a person",
        "T-905",
        "human_review (invalid_json)",
        lambda rid: _recorded(rt, rid),
    )
    run(
        "no supported action goes to a person",
        "T-906",
        "human_review (no_supported_action)",
        lambda rid: _recorded(rt, rid),
    )

    ledger = ExecutionLedger(db_path)

    def executed(name: str, tid: str, expected: str, rid: str) -> None:
        out = execute(rid, rt=rt, ledger=ledger, executor=EXECUTOR)
        results.append(ScenarioResult(name, tid, expected, _label(out), rid))

    executed("rejected case never executes", "T-901", "refused (not_approved)", rid_rejected)

    expiring = open_case(openable_ticket("T-901"), replace(rt, review_window=timedelta(minutes=5)))
    clock.offset = timedelta(minutes=10)
    closed = expire_overdue(rt)
    late = _review(rt, idp, expiring.request_id, APPROVER, Verdict.APPROVE)
    results.append(
        ScenarioResult(
            "unreviewed case expires and cannot be approved later",
            "T-901",
            "expired / refused (expired)",
            f"{status(rt, expiring.request_id) if expiring.request_id in closed else 'open'}"
            f" / {_label(late)}",
            expiring.request_id,
        )
    )

    # Approval stays on record, but the 15-minute execution authorization runs out first
    late_rid = open_case(openable_ticket("T-901"), rt).request_id
    _review(rt, idp, late_rid, APPROVER, Verdict.APPROVE)
    clock.offset += AUTHORIZATION_WINDOW + timedelta(minutes=1)
    executed(
        "execution after the 15-minute window is refused",
        "T-901",
        "refused (authorization_expired)",
        late_rid,
    )
    # Last, because a ticket that ran cannot be opened again
    rid_ok = run(
        "approved trace request records an authorization",
        "T-901",
        "authorization_recorded",
        lambda rid: _review(rt, idp, rid, APPROVER, Verdict.APPROVE),
    )
    results.append(
        ScenarioResult(
            "second decision on a decided case is refused",
            "T-901",
            "refused (already_decided)",
            _label(_review(rt, idp, rid_ok, LEAD, Verdict.APPROVE)),
            rid_ok,
        )
    )

    executed("approved case executes once through the ledger", "T-901", "succeeded", rid_ok)
    executed("replayed execution is refused", "T-901", "refused (already_consumed)", rid_ok)
    ledger.close()

    opened = len(cases.request_ids())
    cases.close()
    reopened = CaseStore(db_path)  # recovery: a new process sees the same verified state
    try:
        verified = sum(1 for rid in reopened.request_ids() if reopened.events(rid))
        actual = f"{verified} chains ok"
    except AuditChainError as exc:
        actual = f"chain broken: {exc}"
    results.append(
        ScenarioResult(
            "restart: every stored trail verifies", "-", f"{opened} chains ok", actual, "-"
        )
    )
    reopened.close()
    return results
