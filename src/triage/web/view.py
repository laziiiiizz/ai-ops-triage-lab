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


# Shown with the code, so the page and the case log can be matched
REFUSALS: Mapping[str, str] = {
    "already_consumed": "This approval was already used. One approval runs once.",
    "already_decided": "Someone already decided this case. A decision is final.",
    "approver_lacks_role": "Your role may not decide cases.",
    "approver_not_human": "Only a person may decide a case.",
    "audit_conflict": "Someone else changed this case at the same moment. Open it and try again.",
    "authorization_expired": "The approval ran out after 15 minutes. Open the ticket again.",
    "body_too_large": "The form is too long. Shorten the reason and send it again.",
    "case_log_damaged": "This ticket already has a case, and its log is damaged. Nothing more can "
    "be written to it.",
    "case_rejected": "The case could not be stored.",
    "csrf": "The page is out of date. Go back to the queue and try again.",
    "decision_refused": "The database refused this decision.",
    "duplicate_active_case": "This ticket already has a case.",
    "effect_missing": "The run reported success but left no result, so it was not accepted.",
    "executor_not_service": "Only the app's own service account may run an action.",
    "expired": "The review time ran out. Open the ticket again.",
    "forbidden": "Your role may not do this.",
    "four_eyes": "You approved this case, so someone else has to run it.",
    "identity_unverified": "The token does not match you, this case, the verdict and the exact "
    "reason, or it ran out. Get a new token and use the same words.",
    "invalid_transition": "The run already moved on. Open the case to see where it is.",
    "naive_time": "The app's clock gave a time without a time zone.",
    "no_review_for_tier0": "This case needs no decision.",
    "not_approved": "This case is not approved, so nothing can run.",
    "not_consumed": "This case has no run.",
    "not_executable": "The app never runs this kind of action. A person does it outside the app.",
    "not_found": "There is no page at this address.",
    "not_in_progress": "The run is no longer in progress.",
    "not_reviewable": "This case is not waiting for a decision.",
    "not_unknown": "The result of this run is already known.",
    "params_changed": "The case is not the one that was approved. Open the ticket again.",
    "policy_changed": "The rules changed after this case was opened. Open the ticket again.",
    "reason_length": "The reason is too short or too long. Write at least 10 characters.",
    "self_approval": "You opened this case, so someone else has to decide it.",
    "sign_in_failed": "The token is wrong, already used, or older than 10 minutes. Get a new one.",
    "sign_in_required": "Your session ended. Sign in again.",
    "store_busy": "The database is busy. Nothing was changed. Try again in a moment.",
    "ticket_already_run": "Another case for this ticket already ran, so this one will not.",
    "ticket_changed_while_active": "This ticket's text changed after its case was opened. "
    "Finish that case first.",
    "tier2_reject_only": "This case can only be rejected. The app never does this kind of action.",
    "token_reused": "This token was already used. Get a new one.",
    "unknown_case": "There is no case with this number.",
    "unknown_ticket": "There is no ticket with this number.",
    "unknown_verdict": "Choose approve or reject.",
    "wrong_executor": "Another service account owns this run.",
}
REVIEW_REASONS: Mapping[str, str] = {
    "budget_exceeded": "the daily spend cap is used up",
    "duplicate_keys": "the reply named the same field twice",
    "invalid_json": "the reply was not in the required format",
    "prompt_too_large": "the ticket is too long for the model",
    "provider_bad_response": "the model server sent something unreadable",
    "provider_http_error": "the model server reported an error",
    "provider_incomplete": "the reply was not finished",
    "provider_no_recording": "there is no recorded reply for this ticket",
    "provider_oversize": "the reply was too long",
    "provider_timeout": "the model took too long",
    "provider_truncated": "the reply was cut off",
    "provider_unreachable": "the model server is not running",
    "schema": "the reply had missing, extra or wrong fields",
    "too_large": "the reply was too long",
    "unknown_category": "the reply named a category that does not exist",
}
_OUTCOMES = {
    AUTHORIZED: "Approved. Nothing has run yet",
    "succeeded": "Done. The simulated action ran once",
    "rejected": "Rejected. Nothing will run",
    "failed": "The run failed. Nothing was done",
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
    transactions: tuple[Mapping[str, Any], ...]
    runbooks: tuple[Runbook, ...]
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


def refusal(code: str) -> str:
    return REFUSALS.get(code, "The app refused this.")


def outcome_text(outcome: str) -> str:
    return _OUTCOMES.get(outcome, words(outcome))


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


def repeat_notice(
    case: Case, decision: Decision | None, execution: ExecState | None, principal: str
) -> str:
    """Told to someone who opened a ticket that already has a case."""
    who = "You" if case.opened_by == principal else case.opened_by
    text = f"No new case was made. {who} already opened this ticket on {when(case.created_at)}."
    if decision is None:
        return f"{text} It is waiting for a decision."
    by = "You" if decision.approver == principal else decision.approver
    if decision.verdict != "approve":
        return f"{text} {by} rejected it, so the ticket can be opened again."
    text += f" {by} approved it."
    if execution is ExecState.SUCCEEDED:
        return f"{text} It is done, so there is nothing left to run."
    return f"{text} It has not finished running." if execution else f"{text} It has not run yet."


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
    by_id = {r.id: r for r in runbooks}
    same = ticket is not None and _digest(ticket) == data.get("intake", {}).get("text_sha256")
    category = result.get("category")
    lookup = data.get("lookup", {})
    return CaseView(
        subject=redact_pii(ticket.subject).text if ticket and same else None,
        body=redact_pii(ticket.body).text if ticket and same else None,
        category=words(category) if category else None,
        priority=result.get("priority"),
        confidence=result.get("confidence"),
        summary=result.get("summary"),
        missing=tuple(result.get("missing_info", ())),
        payments=tuple(f"{p['payment_ref']}: {p['status']}" for p in lookup.get("payments", ())),
        transactions=tuple(lookup.get("transactions", ())),
        runbooks=tuple(by_id[i] for i in found.get("runbooks", ()) if i in by_id),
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
        return f"The model gave no usable answer: {REVIEW_REASONS.get(reason, reason)}."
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
