"""Two-phase case workflow.

open_case: intake, triage, retrieval, read-only lookup and policy; the case and its audit
trail are stored, and anything that needs a person waits.
decide: an authenticated reviewer approves or rejects a stored case; an approved tier-1
action is recorded as an authorization; nothing runs yet. Nothing is ever sent, moved or changed.
execute: a service executor consumes the recorded approval once in the execution ledger,
inside its own 15-minute window, and the case trail records the end state.
"""

import hashlib
import json
import re
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from time import perf_counter

from triage.approval import ApprovalError, Verdict, review
from triage.audit import AuditChainError, AuditLog, JsonValue
from triage.bankstub.store import Store
from triage.casestore import SERVICE_OPENER, Case, CaseStore, Decision, StoreConflict
from triage.execution import (
    AUTHORIZATION_WINDOW,
    RECOVERY,
    ExecState,
    ExecutionLedger,
    LedgerError,
    run_simulated,
)
from triage.identity import APPROVER_ROLES, SyntheticIdentityProvider
from triage.policy import Decision as PolicyDecision
from triage.policy import PolicyError, Tier, authorize
from triage.prompting import build_prompt
from triage.provider import ModelProvider, run_triage
from triage.recommend import policy_version, recommend
from triage.retrieval import RunbookIndex
from triage.runbooks import Runbook, categories
from triage.schema import NeedsReview, TriageResult
from triage.security.injection import scan_untrusted
from triage.security.pii import detect_pii
from triage.tickets import Ticket

MODEL_PRINCIPAL = "model:triage"
# A write that keeps losing the race for the next audit seq gives up after this many tries
WRITE_ATTEMPTS = 5
RECENT_TRANSACTIONS = 5
_PAYMENT_REF = re.compile(r"\bPMT-\d{4}\b")
# Kind and outcome of an approved tier-1 decision; trails written before the rename used the
# legacy names and stay readable, since their digests cover the original text
AUTHORIZED = "authorization_recorded"
AUTHORIZATION_KINDS = frozenset({AUTHORIZED, "simulated_action"})
_AUTHORIZED_OUTCOMES = frozenset({AUTHORIZED, "simulated"})


def outcome_label(outcome: str) -> str:
    """Words a person reads for an outcome; an approval never reads as if something ran."""
    return "authorized, not executed" if outcome in _AUTHORIZED_OUTCOMES else outcome


@dataclass(frozen=True)
class Runtime:
    """Built once at startup; the policy version is fixed here, never taken from input."""

    provider: ModelProvider
    provenance: Mapping[str, JsonValue]
    runbooks: tuple[Runbook, ...]
    bank: Store
    cases: CaseStore
    clock: Callable[[], datetime]
    policy_version: str = field(default_factory=policy_version)
    review_window: timedelta = timedelta(hours=24)


@dataclass(frozen=True, slots=True)
class Outcome:
    request_id: str
    outcome: str
    why: str | None = None


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _lookup(bank: Store, text: str) -> list[JsonValue]:
    found: list[JsonValue] = []
    for ref in dict.fromkeys(_PAYMENT_REF.findall(text)):
        payment = bank.payments.get(ref)
        found.append({"payment_ref": ref, "status": payment["status"] if payment else "not_found"})
    return found


def _transactions(bank: Store, text: str) -> list[JsonValue]:
    refs = [r for r in dict.fromkeys(_PAYMENT_REF.findall(text)) if r in bank.payments]
    accounts = dict.fromkeys(a for ref in refs for a in bank.accounts_with(ref))
    return [
        {
            "account": account,
            "posted_at": t["postedAt"],
            "description": t["description"],
            "amount": t["amount"],
            "currency": t["currency"],
        }
        for account in accounts
        for t in bank.accounts[account][:RECENT_TRANSACTIONS]
    ]


def _case_digest(
    ticket_id: str,
    text_sha: str,
    result: TriageResult | None,
    action: str | None,
    tier: int | None,
    version: str,
    expires_at: str | None,
) -> str:
    body = {
        "ticket_id": ticket_id,
        "text_sha256": text_sha,
        "triage": result.model_dump(mode="json") if result else None,
        "action": action,
        "tier": tier,
        "policy_version": version,
        "expires_at": expires_at,
    }
    return _sha(json.dumps(body, sort_keys=True, separators=(",", ":")))


def _finish(
    rt: Runtime,
    audit: AuditLog,
    ticket: Ticket,
    request_id: str,
    text_sha: str,
    flagged: bool,
    outcome: str,
    why: str | None = None,
    result: TriageResult | None = None,
    decision: PolicyDecision | None = None,
    action: str | None = None,
    *,
    opened_by: str,
) -> Outcome:
    now = rt.clock()
    expires_at = (now + rt.review_window).isoformat() if outcome == "awaiting_review" else None
    audit.append("outcome", {"outcome": outcome, "why": why, "expires_at": expires_at})
    tier = int(decision.tier) if decision else None
    case = Case(
        request_id=request_id,
        ticket_id=ticket.id,
        action=action,
        tier=tier,
        requested_by=MODEL_PRINCIPAL,
        policy_version=rt.policy_version,
        case_digest=_case_digest(
            ticket.id, text_sha, result, action, tier, rt.policy_version, expires_at
        ),
        flagged=flagged,
        created_at=now.isoformat(),
        expires_at=expires_at,
        opened_by=opened_by,
    )
    try:
        rt.cases.save_case(case, audit.events, now - AUTHORIZATION_WINDOW)
    except StoreConflict as exc:
        if exc.code != "duplicate_active_case":
            raise
        # Another submission of this ticket won the insert after our pre-check
        winner = _resubmission(rt, ticket.id, text_sha)
        return winner or Outcome(request_id, "refused", "duplicate_active_case")
    return Outcome(request_id, outcome, why)


def open_case(
    ticket: Ticket,
    rt: Runtime,
    opened_by: str = SERVICE_OPENER,
    runbooks: tuple[Runbook, ...] | None = None,
) -> Outcome:
    """Triage a ticket and store the case; whoever opens it may not later approve it.

    runbooks replaces the default pack for this ticket.
    """
    books = rt.runbooks if runbooks is None else runbooks
    text = f"{ticket.subject}\n{ticket.body}"
    text_sha = _sha(text)
    resumed = _resubmission(rt, ticket.id, text_sha)
    if resumed is not None:
        return resumed
    request_id = uuid.uuid4().hex
    audit = AuditLog(rt.clock)
    allowed = categories(books)
    signals: list[JsonValue] = [s.value for s in scan_untrusted(text).signals]
    pii: list[JsonValue] = [k for k in sorted({f.kind.value for f in detect_pii(text)})]
    audit.append(
        "intake",
        {
            "request_id": request_id,
            "ticket_id": ticket.id,
            "opened_by": opened_by,
            "channel": ticket.channel.value,
            "text_sha256": text_sha,
            "injection_signals": signals,
            "pii_kinds": pii,
            "policy_version": rt.policy_version,
        },
    )
    flagged = bool(signals)

    started = perf_counter()
    prompt = build_prompt(ticket, allowed)
    result = run_triage(rt.provider, prompt, allowed)
    latency_ms = round((perf_counter() - started) * 1000)
    triage: dict[str, JsonValue] = {
        "provenance": dict(rt.provenance),
        "prompt_sha256": _sha(prompt),
        "latency_ms": latency_ms,
    }
    if isinstance(result, NeedsReview):
        audit.append("triage", {**triage, "needs_review": result.reason})
        return _finish(
            rt,
            audit,
            ticket,
            request_id,
            text_sha,
            flagged,
            "human_review",
            result.reason,
            opened_by=opened_by,
        )
    audit.append("triage", {**triage, "result": result.model_dump(mode="json")})

    hits = RunbookIndex(books).search(text, k=3)
    top = hits[0].category if hits else None
    audit.append(
        "retrieval",
        {
            "runbooks": [h.runbook_id for h in hits],
            "top_matches_category": top == result.category,
        },
    )
    audit.append(
        "lookup",
        {
            "tier": 0,
            "read_only": True,
            "payments": _lookup(rt.bank, text),
            "transactions": _transactions(rt.bank, text),
        },
    )

    action = recommend(result.category)
    if action is None:
        return _finish(
            rt,
            audit,
            ticket,
            request_id,
            text_sha,
            flagged,
            "human_review",
            "no_supported_action",
            result,
            opened_by=opened_by,
        )
    try:
        decision = authorize(result, action, runbook_category=top)
    except PolicyError:
        return _finish(
            rt,
            audit,
            ticket,
            request_id,
            text_sha,
            flagged,
            "human_review",
            "no_policy_for_category",
            result,
            opened_by=opened_by,
        )
    audit.append(
        "policy",
        {
            "action": action.value,
            "tier": int(decision.tier),
            "executable": decision.executable,
            "requires_approval": decision.requires_approval,
        },
    )
    outcome = "awaiting_review" if decision.tier is not Tier.AUTO_READ_ONLY else "completed"
    return _finish(
        rt,
        audit,
        ticket,
        request_id,
        text_sha,
        flagged,
        outcome,
        None,
        result,
        decision,
        action.value,
        opened_by=opened_by,
    )


class _ChainMoved(Exception):
    """Another writer extended this case's trail between our read and our commit."""


_PRINCIPAL = re.compile(r"^(?:human|service|model):[a-z0-9][a-z0-9._-]{0,63}$")


def _refuse(rt: Runtime, request_id: str, approver: str, code: str) -> Outcome:
    # The approver is unauthenticated here: store its shape, never arbitrary caller text
    shown = approver if _PRINCIPAL.fullmatch(approver) else "invalid:" + _sha(approver)[:16]
    if not _record(rt, request_id, "review_refused", {"approver": shown, "code": code}):
        return Outcome(request_id, "refused", "store_busy")  # refused, but not recorded
    return Outcome(request_id, "refused", code)


def decide(
    request_id: str,
    *,
    approver: str,
    verdict: Verdict,
    reason: str,
    token: str,
    rt: Runtime,
    idp: SyntheticIdentityProvider,
) -> Outcome:
    """Re-run every check on fresh state when a racing writer moved the trail first."""
    for _ in range(WRITE_ATTEMPTS):
        try:
            return _decide_once(
                request_id,
                approver=approver,
                verdict=verdict,
                reason=reason,
                token=token,
                rt=rt,
                idp=idp,
            )
        except _ChainMoved:
            continue
    return Outcome(request_id, "refused", "store_busy")


def _decide_once(
    request_id: str,
    *,
    approver: str,
    verdict: Verdict,
    reason: str,
    token: str,
    rt: Runtime,
    idp: SyntheticIdentityProvider,
) -> Outcome:
    case = rt.cases.case(request_id)
    if case is None:
        return Outcome(request_id, "refused", "unknown_case")
    audit = AuditLog(rt.clock, rt.cases.events(request_id))
    if case.tier is None or case.tier == 0:
        return _refuse(rt, request_id, approver, "not_reviewable")
    if rt.cases.decision(request_id) is not None:
        return _refuse(rt, request_id, approver, "already_decided")
    if case.policy_version != rt.policy_version:
        return _refuse(rt, request_id, approver, "policy_changed")
    now = rt.clock()
    if case.expires_at is None or now > datetime.fromisoformat(case.expires_at):
        return _refuse(rt, request_id, approver, "expired")
    if not idp.verify(
        token, approver, request_id, verdict.value, case.case_digest, reason=reason, at=now
    ):
        return _refuse(rt, request_id, approver, "identity_unverified")
    if not (idp.roles(approver) or frozenset()) & APPROVER_ROLES:
        return _refuse(rt, request_id, approver, "approver_lacks_role")
    if approver == case.opened_by:
        return _refuse(rt, request_id, approver, "self_approval")
    tier = Tier(case.tier)
    policy = PolicyDecision(tier, tier is not Tier.RECOMMEND_ONLY, tier is Tier.ONE_APPROVER)
    try:
        recorded = review(
            policy,
            requester=case.requested_by,
            approver=approver,
            verdict=verdict,
            reason=reason,
            at=now,
        )
    except ApprovalError as exc:
        return _refuse(rt, request_id, approver, exc.code)

    before = len(audit.events)
    audit.append(
        "review", {"approver": approver, "verdict": verdict.value, "reason": recorded.reason}
    )
    if not recorded.approved:
        outcome, why = "rejected", None
    elif case.flagged:
        outcome, why = "human_review", "injection_signal"
    else:
        audit.append(
            AUTHORIZED,
            {"action": case.action, "executed": False, "sent": False, "ticket_id": case.ticket_id},
        )
        outcome, why = AUTHORIZED, None
    audit.append("outcome", {"outcome": outcome, "why": why})
    decision = Decision(
        request_id, approver, verdict.value, recorded.reason, _sha(token), recorded.at.isoformat()
    )
    try:
        rt.cases.record_decision(decision, audit.events[before:])
    except StoreConflict as exc:
        if exc.code == "audit_conflict":
            raise _ChainMoved from exc
        if exc.code == "store_busy":
            return Outcome(request_id, "refused", "store_busy")  # nothing written, safe to retry
        return _refuse(rt, request_id, approver, exc.code)
    return Outcome(request_id, outcome, why)


def execute(
    request_id: str,
    *,
    rt: Runtime,
    ledger: ExecutionLedger,
    executor: str,
    effect_ok: Callable[[], bool] = lambda: True,
    initiated_by: str | None = None,
) -> Outcome:
    """Run an approved tier-1 case once; the ledger re-checks approval, window and digest.

    initiated_by is the signed-in human who asked for the run; it may not be the approver.
    """
    case = rt.cases.case(request_id)
    if case is None:
        return Outcome(request_id, "refused", "unknown_case")
    shown = _shown(executor)
    who: dict[str, JsonValue] = (
        {} if initiated_by is None else {"initiated_by": _shown(initiated_by)}
    )
    decided = rt.cases.decision(request_id)
    if initiated_by is not None and decided is not None and decided.approver == initiated_by:
        _record(
            rt, request_id, "execution_refused", {"executor": shown, "code": "four_eyes", **who}
        )
        return Outcome(request_id, "refused", "four_eyes")
    try:
        state = run_simulated(
            ledger,
            request_id,
            params_sha256=case.case_digest,
            executor=executor,
            clock=rt.clock,
            effect_ok=effect_ok,
        )
    except LedgerError as exc:
        _record(rt, request_id, "execution_refused", {"executor": shown, "code": exc.code, **who})
        return Outcome(request_id, "refused", exc.code)
    name = state.value if state is not None else "UNKNOWN"
    data: dict[str, JsonValue] = {
        "executor": shown,
        "state": name,
        "simulated": True,
        "sent": False,
        **who,
    }
    recorded = _record(rt, request_id, "execution", data)
    return Outcome(request_id, name.lower(), None if recorded else "audit_unrecorded")


def repair_runs(
    rt: Runtime, ledger: ExecutionLedger, initiated_by: str
) -> list[tuple[str, ExecState, bool]]:
    """Settle runs left behind by a stopped app: (case, end state, written to the case log).

    The target is read, never called again. A run that moved on by itself is left out."""
    settled = []
    stopped = ledger.stopped(rt.clock())
    ledger.recover_stale(rt.clock())
    for request_id in stopped:
        try:
            if ledger.state(request_id) is ExecState.UNKNOWN:
                ledger.reconcile(request_id, at=rt.clock())
        except LedgerError as exc:
            if exc.code not in ("invalid_transition", "not_unknown"):
                raise
        state = ledger.state(request_id)
        if state is None or ledger.last_actor(request_id) != RECOVERY:
            continue
        data: dict[str, JsonValue] = {
            "executor": RECOVERY,
            "state": state.value,
            "sent": False,
            "initiated_by": _shown(initiated_by),
        }
        try:
            recorded = _record(rt, request_id, "recovery", data)
        except AuditChainError:  # a damaged log takes no new entries
            recorded = False
        settled.append((request_id, state, recorded))
    return settled


def _shown(principal: str) -> str:
    """A well-formed principal as-is; anything else only as a short hash, never raw text."""
    return principal if _PRINCIPAL.fullmatch(principal) else "invalid:" + _sha(principal)[:16]


def _record(rt: Runtime, request_id: str, kind: str, data: dict[str, JsonValue]) -> bool:
    """Append one event to the case trail; False when the store stayed busy."""
    try:
        rt.cases.append_built(
            request_id, lambda prior: [AuditLog(rt.clock, prior).append(kind, data)]
        )
    except StoreConflict as exc:
        if exc.code == "store_busy":
            return False
        raise
    return True


def status(rt: Runtime, request_id: str) -> str:
    """The latest outcome recorded for a case."""
    outcomes = [e.data["outcome"] for e in rt.cases.events(request_id) if e.kind == "outcome"]
    return str(outcomes[-1]) if outcomes else "unknown"


def expire_overdue(rt: Runtime) -> list[str]:
    """Close every undecided case whose review window has passed; nothing is executed."""
    now = rt.clock()
    closed: list[str] = []
    for request_id in rt.cases.request_ids():
        case = rt.cases.case(request_id)
        if case is None or case.expires_at is None or rt.cases.decision(request_id) is not None:
            continue
        if now <= datetime.fromisoformat(case.expires_at) or status(rt, request_id) == "expired":
            continue
        try:
            if _expire_one(rt, request_id, case.expires_at):
                closed.append(request_id)
        except StoreConflict as exc:
            if exc.code != "store_busy":
                raise
            break  # lock held elsewhere, nothing half-written; the next sweep retries
    return closed


def _expire_one(rt: Runtime, request_id: str, expires_at: str) -> bool:
    """Record the expiry; False when another writer moved the case first."""
    audit = AuditLog(rt.clock, rt.cases.events(request_id))
    before = len(audit.events)
    audit.append("expired", {"expires_at": expires_at})
    audit.append("outcome", {"outcome": "expired", "why": "review_window_closed"})
    try:
        rt.cases.append_events(request_id, audit.events[before:])
    except StoreConflict as exc:
        if exc.code != "audit_conflict":
            raise
        return False
    return True


def _resubmission(rt: Runtime, ticket_id: str, text_sha: str) -> Outcome | None:
    """The case this ticket already has; None means a new one may be opened."""
    active = rt.cases.active_case(ticket_id)
    if active is None:
        active = rt.cases.approved_case(ticket_id, rt.clock() - AUTHORIZATION_WINDOW)
        return None if active is None else _repeat(rt, active, text_sha)
    case = rt.cases.case(active)
    if (
        case is not None
        and case.expires_at is not None
        and rt.clock() > datetime.fromisoformat(case.expires_at)
    ):
        try:
            _expire_one(rt, active, case.expires_at)
        except StoreConflict as exc:
            if exc.code != "store_busy":
                raise
            return Outcome(active, "refused", "store_busy")
        return None
    return _repeat(rt, active, text_sha)


def _repeat(rt: Runtime, active: str, text_sha: str) -> Outcome:
    # Same ticket id, different text: like an idempotency key reused with a new payload
    try:
        changed = rt.cases.events(active)[0].data.get("text_sha256") != text_sha
        if changed:
            return Outcome(active, "refused", "ticket_changed_while_active")
        return Outcome(active, status(rt, active), "resubmitted")
    except AuditChainError:
        return Outcome(active, "refused", "case_log_damaged")
