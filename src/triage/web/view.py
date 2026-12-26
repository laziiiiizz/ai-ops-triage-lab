"""Turns a stored case into the words a reviewer reads; decides nothing."""

import hashlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from triage.audit import AuditEvent
from triage.casestore import Case, Decision
from triage.execution import ExecState
from triage.policy import ACTION_TIER, TIER_BY_CATEGORY, Action, Tier
from triage.runbooks import Runbook
from triage.security.pii import redact_pii
from triage.tickets import Ticket
from triage.workflow import AUTHORIZED

_ACRONYMS = frozenset({"ach", "fx", "mfa", "vpn"})
_RUN_TEXT = {
    None: "Approved, not run yet",
    ExecState.PENDING: "Approved, run starting",
    ExecState.IN_PROGRESS: "Approved, running",
    ExecState.SUCCEEDED: "Done (simulated)",
    ExecState.FAILED: "Approved, run failed",
    ExecState.UNKNOWN: "Approved, run result unknown",
    ExecState.COMPENSATED: "Approved, run undone",
}


@dataclass(frozen=True, slots=True)
class CaseView:
    subject: str | None
    body: str | None
    category: str | None
    priority: str | None
    confidence: float | None
    summary: str | None
    missing: tuple[str, ...]
    payments: tuple[str, ...]
    runbook: Runbook | None
    action: str | None
    why: str | None


def words(name: str) -> str:
    parts = [p.upper() if p in _ACRONYMS else p for p in name.split("_")]
    return " ".join([parts[0][:1].upper() + parts[0][1:], *parts[1:]])


def when(stamp: str | None) -> str:
    """A stored time for people; text that is not a time comes back as it is."""
    if not stamp:
        return "-"
    try:
        return datetime.fromisoformat(stamp).astimezone(UTC).strftime("%d %b %Y, %H:%M UTC")
    except (ValueError, OverflowError):
        return stamp


def overdue(case: Case, now: datetime) -> bool:
    return case.expires_at is not None and now > datetime.fromisoformat(case.expires_at)


def status_text(
    outcome: str, tier: int | None, flagged: bool, execution: ExecState | None, late: bool
) -> str:
    if outcome == AUTHORIZED:
        return _RUN_TEXT[execution]
    if outcome == "awaiting_review":
        if late:
            return "Overdue"
        return "Waiting for approval" if tier == 1 and not flagged else "Needs a person"
    return "Needs a person" if outcome == "human_review" else words(outcome)


def decision_block(case: Case, principal: str, now: datetime, policy_version: str) -> str | None:
    """Why this person cannot decide the case now; the workflow checks it all again."""
    if overdue(case, now):
        return "The review time ran out, so this case can no longer be decided."
    if case.policy_version != policy_version:
        return "The rules changed after this case was opened. Open the ticket again."
    if case.opened_by == principal:
        return "You opened this case, so someone else has to decide it."
    return None


def run_block(decision: Decision, principal: str) -> str | None:
    if decision.approver == principal:
        return "You approved this case, so someone else has to run it."
    return None


def case_view(
    case: Case,
    events: Sequence[AuditEvent],
    ticket: Ticket | None,
    runbooks: tuple[Runbook, ...] = (),
) -> CaseView:
    """Built from the case's own log; the ticket is shown only if it is the text that was sorted."""
    data: dict[str, Mapping[str, Any]] = {}
    for e in events:
        data.setdefault(e.kind, e.data)
    result: Mapping[str, Any] = data.get("triage", {}).get("result") or {}
    found: Mapping[str, Any] = data.get("retrieval", {})
    top = next(iter(found.get("runbooks", ())), None)
    same = ticket is not None and _digest(ticket) == data.get("intake", {}).get("text_sha256")
    category = result.get("category")
    return CaseView(
        subject=redact_pii(ticket.subject).text if ticket and same else None,
        body=redact_pii(ticket.body).text if ticket and same else None,
        category=words(category) if category else None,
        priority=result.get("priority"),
        confidence=result.get("confidence"),
        summary=result.get("summary"),
        missing=tuple(result.get("missing_info", ())),
        payments=tuple(
            f"{p['payment_ref']}: {p['status']}" for p in data.get("lookup", {}).get("payments", ())
        ),
        runbook=next((r for r in runbooks if r.id == top), None),
        action=words(case.action) if case.action else None,
        why=_why(case, category, found, data),
    )


def _digest(ticket: Ticket) -> str:
    return hashlib.sha256(f"{ticket.subject}\n{ticket.body}".encode()).hexdigest()


def _why(
    case: Case,
    category: str | None,
    found: Mapping[str, Any],
    data: Mapping[str, Mapping[str, Any]],
) -> str | None:
    if not data:
        return None
    if case.flagged:
        return "The ticket contains text that tries to steer the model."
    if category is None:
        reason = data.get("triage", {}).get("needs_review", "unknown")
        return f"The model gave no usable answer ({reason})."
    if case.action is None:
        return "There is no standard next step for this kind of request."
    if case.tier == Tier.ONE_APPROVER:
        return "Someone other than the person who opened it has to approve it."
    if case.tier != Tier.RECOMMEND_ONLY:
        return None
    own = max(TIER_BY_CATEGORY.get(category, Tier.RECOMMEND_ONLY), ACTION_TIER[Action(case.action)])
    if own != Tier.RECOMMEND_ONLY and not found.get("top_matches_category"):
        return "The category and the best-matching runbook do not agree."
    return "This kind of request is always handled by a person."
