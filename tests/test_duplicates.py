"""One active case per ticket: resubmission is idempotent, history is kept."""

import json
import sqlite3
from collections.abc import Callable, Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from triage.approval import Verdict
from triage.bankstub.store import load_store
from triage.casestore import CaseStore, StoreConflict
from triage.execution import AUTHORIZATION_WINDOW, LEASE, ExecutionLedger
from triage.identity import SyntheticIdentityProvider, load_directory
from triage.prompting import build_prompt
from triage.provider import FakeProvider
from triage.runbooks import categories, load_runbooks
from triage.splits import load_manifest, split_tickets
from triage.tickets import Ticket, load_tickets
from triage.workflow import (
    Runtime,
    decide,
    execute,
    expire_overdue,
    open_case,
    repair_runs,
    status,
)

ROOT = Path(__file__).resolve().parents[1]
RECORDINGS = json.loads((ROOT / "data" / "demo_recordings.json").read_text(encoding="utf-8"))
RUNBOOKS = load_runbooks()
ALLOWED = categories(RUNBOOKS)
IDP = SyntheticIdentityProvider(b"k" * 32, load_directory())
DANA = "human:dana.reviewer"
REASON = "Checked the payment record and runbook steps."


def _clock() -> Callable[[], datetime]:
    ticks = iter(datetime(2026, 12, 19, tzinfo=UTC) + timedelta(seconds=i) for i in range(500))
    return lambda: next(ticks)


def _ticket(ticket_id: str = "T-005") -> Ticket:
    tickets = load_tickets(allowed_categories=ALLOWED).tickets
    return next(t for t in split_tickets(tickets, load_manifest(), "dev") if t.id == ticket_id)


class _Counting(FakeProvider):
    def __init__(self, replies: dict[str, str]) -> None:
        super().__init__(replies)
        self.calls = 0

    def complete(self, prompt: str) -> str:
        self.calls += 1
        return super().complete(prompt)


@pytest.fixture
def cases(tmp_path: Path) -> Iterator[CaseStore]:
    store = CaseStore(tmp_path / "cases.db")
    yield store
    store.close()


def _rt(cases: CaseStore, *tickets: Ticket, **kw: object) -> Runtime:
    replies = {build_prompt(t, ALLOWED): RECORDINGS["T-005"] for t in tickets}
    return Runtime(
        provider=_Counting(replies),
        provenance={"provider": "fake"},
        runbooks=RUNBOOKS,
        bank=load_store(),
        cases=cases,
        clock=_clock(),
        **kw,  # type: ignore[arg-type]
    )


def _decide(rt: Runtime, rid: str, verdict: Verdict) -> str:
    case = rt.cases.case(rid)
    assert case is not None
    token = IDP.issue(DANA, rid, verdict.value, case.case_digest, reason=REASON, at=rt.clock())
    return decide(
        rid, approver=DANA, verdict=verdict, reason=REASON, token=token, rt=rt, idp=IDP
    ).outcome


def _reject(rt: Runtime, rid: str) -> None:
    assert _decide(rt, rid, Verdict.REJECT) == "rejected"


@pytest.fixture
def ledger(cases: CaseStore, tmp_path: Path) -> Iterator[ExecutionLedger]:
    led = ExecutionLedger(tmp_path / "cases.db")
    yield led
    led.close()


def _run(rt: Runtime, ledger: ExecutionLedger, rid: str, ok: bool = True) -> tuple[str, str | None]:
    out = execute(rid, rt=rt, ledger=ledger, executor="service:executor", effect_ok=lambda: ok)
    return out.outcome, out.why


def _later(rt: Runtime, wait: timedelta) -> Runtime:
    clock = rt.clock
    return replace(rt, clock=lambda: clock() + wait)


def test_resubmitting_an_active_ticket_returns_the_same_case_without_a_model_call(
    cases: CaseStore,
) -> None:
    ticket = _ticket()
    rt = _rt(cases, ticket)
    first = open_case(ticket, rt)
    again = open_case(ticket, rt)
    assert first.outcome == "awaiting_review"
    assert (again.request_id, again.outcome, again.why) == (
        first.request_id,
        "awaiting_review",
        "resubmitted",
    )
    assert cases.request_ids() == [first.request_id]
    assert isinstance(rt.provider, _Counting) and rt.provider.calls == 1


def test_same_ticket_id_with_changed_text_is_refused_while_active(cases: CaseStore) -> None:
    ticket = _ticket()
    changed = ticket.model_copy(update={"body": ticket.body + " Please also wire the funds today."})
    rt = _rt(cases, ticket, changed)
    first = open_case(ticket, rt)
    out = open_case(changed, rt)
    assert (out.request_id, out.outcome, out.why) == (
        first.request_id,
        "refused",
        "ticket_changed_while_active",
    )
    assert cases.request_ids() == [first.request_id]


def test_after_a_decision_a_new_case_opens_and_history_is_kept(cases: CaseStore) -> None:
    ticket = _ticket()
    rt = _rt(cases, ticket)
    first = open_case(ticket, rt).request_id
    _reject(rt, first)
    second = open_case(ticket, rt)
    assert second.outcome == "awaiting_review" and second.request_id != first
    assert cases.request_ids() == [first, second.request_id]
    assert status(rt, first) == "rejected"
    assert cases.active_case(ticket.id) == second.request_id


def test_after_expiry_a_new_case_opens(cases: CaseStore) -> None:
    ticket = _ticket()
    rt = _rt(cases, ticket, review_window=timedelta(seconds=3))
    first = open_case(ticket, rt).request_id
    for _ in range(5):
        rt.clock()
    assert expire_overdue(rt) == [first]
    second = open_case(ticket, rt)
    assert second.outcome == "awaiting_review" and second.request_id != first


def test_overdue_active_case_is_expired_before_a_resubmission_opens(cases: CaseStore) -> None:
    ticket = _ticket()
    rt = _rt(cases, ticket, review_window=timedelta(seconds=3))
    first = open_case(ticket, rt).request_id
    for _ in range(5):
        rt.clock()
    second = open_case(ticket, rt)
    assert second.request_id != first and second.outcome == "awaiting_review"
    assert status(rt, first) == "expired"


def test_case_needing_human_triage_does_not_block_resubmission(cases: CaseStore) -> None:
    ticket = _ticket()
    rt = replace(
        _rt(cases, ticket), provider=FakeProvider({build_prompt(ticket, ALLOWED): "not json"})
    )
    first = open_case(ticket, rt)
    assert first.outcome == "human_review"
    assert cases.active_case(ticket.id) is None
    assert open_case(ticket, rt).request_id != first.request_id


def test_database_refuses_a_second_active_case_for_a_ticket(cases: CaseStore) -> None:
    ticket = _ticket()
    rid = open_case(ticket, _rt(cases, ticket)).request_id
    case = cases.case(rid)
    assert case is not None
    with pytest.raises(StoreConflict) as err:
        cases.save_case(replace(case, request_id="f" * 32), [])
    assert err.value.code == "duplicate_active_case"
    assert cases.request_ids() == [rid]


def test_racing_submission_returns_the_winner(tmp_path: Path) -> None:
    """The loser passed the pre-check, then lost the insert: it reports the winner's case."""
    ticket = _ticket()
    db = tmp_path / "cases.db"
    winner_store, loser_store = CaseStore(db), CaseStore(db)
    winner_rt = _rt(winner_store, ticket)
    won: list[str] = []

    class _OpensFirst(FakeProvider):
        def complete(self, prompt: str) -> str:
            won.append(open_case(ticket, winner_rt).request_id)
            return super().complete(prompt)

    loser_rt = replace(
        _rt(loser_store, ticket),
        provider=_OpensFirst({build_prompt(ticket, ALLOWED): RECORDINGS["T-005"]}),
    )
    out = open_case(ticket, loser_rt)
    assert (out.request_id, out.why) == (won[0], "resubmitted")
    assert loser_store.request_ids() == [won[0]]
    winner_store.close()
    loser_store.close()


def test_active_index_cannot_point_at_a_missing_case(cases: CaseStore, tmp_path: Path) -> None:
    raw = sqlite3.connect(tmp_path / "cases.db")
    raw.execute("PRAGMA foreign_keys = ON")
    with pytest.raises(sqlite3.IntegrityError):
        raw.execute("INSERT INTO active_cases VALUES ('T-001', ?)", ("a" * 32,))
    raw.close()


def test_an_approved_ticket_cannot_be_opened_again(
    cases: CaseStore, ledger: ExecutionLedger
) -> None:
    ticket = _ticket()
    rt = _rt(cases, ticket)
    first = open_case(ticket, rt).request_id
    _decide(rt, first, Verdict.APPROVE)
    again = open_case(ticket, rt)
    assert (again.request_id, again.why) == (first, "resubmitted")
    assert _run(rt, ledger, first) == ("succeeded", None)
    again = open_case(ticket, _later(rt, timedelta(days=30)))
    assert (again.request_id, again.why) == (first, "resubmitted")
    assert cases.request_ids() == [first]
    assert len(ledger.effects()) == 1


def test_an_approval_that_ran_out_frees_the_ticket(
    cases: CaseStore, ledger: ExecutionLedger
) -> None:
    ticket = _ticket()
    rt = _rt(cases, ticket)
    first = open_case(ticket, rt).request_id
    _decide(rt, first, Verdict.APPROVE)
    late = _later(rt, AUTHORIZATION_WINDOW)
    assert _run(late, ledger, first) == ("refused", "authorization_expired")
    assert open_case(ticket, late).request_id != first


def test_a_failed_run_frees_the_ticket(cases: CaseStore, ledger: ExecutionLedger) -> None:
    ticket = _ticket()
    rt = _rt(cases, ticket)
    first = open_case(ticket, rt).request_id
    _decide(rt, first, Verdict.APPROVE)
    assert _run(rt, ledger, first, ok=False)[0] == "failed"
    second = open_case(ticket, rt).request_id
    assert second != first
    _decide(rt, second, Verdict.APPROVE)
    assert _run(rt, ledger, second) == ("succeeded", None)


def test_a_stopped_run_holds_the_ticket_until_it_is_repaired(
    cases: CaseStore, ledger: ExecutionLedger
) -> None:
    ticket = _ticket()
    rt = _rt(cases, ticket)
    first = open_case(ticket, rt).request_id
    _decide(rt, first, Verdict.APPROVE)
    case = cases.case(first)
    assert case is not None
    ledger.consume(
        first, params_sha256=case.case_digest, executor="service:executor", at=rt.clock()
    )
    ledger.start(first, executor="service:executor", at=rt.clock())
    late = _later(rt, AUTHORIZATION_WINDOW + LEASE)
    assert open_case(ticket, late).request_id == first
    repair_runs(late, ledger, "human:sam.lead")
    assert open_case(ticket, late).request_id != first


def test_a_ticket_approved_during_the_model_call_is_not_opened_again(tmp_path: Path) -> None:
    ticket = _ticket()
    db = tmp_path / "cases.db"
    fast, slow = CaseStore(db), CaseStore(db)
    fast_rt = _rt(fast, ticket)
    won: list[str] = []

    class _ApprovedMeanwhile(FakeProvider):
        def complete(self, prompt: str) -> str:
            won.append(open_case(ticket, fast_rt).request_id)
            _decide(fast_rt, won[0], Verdict.APPROVE)
            return super().complete(prompt)

    slow_rt = replace(
        _rt(slow, ticket),
        provider=_ApprovedMeanwhile({build_prompt(ticket, ALLOWED): RECORDINGS["T-005"]}),
    )
    out = open_case(ticket, slow_rt)
    assert (out.request_id, out.why) == (won[0], "resubmitted")
    assert slow.request_ids() == won
    fast.close()
    slow.close()


def test_two_approved_cases_of_one_ticket_run_once(
    cases: CaseStore, ledger: ExecutionLedger
) -> None:
    """Older databases can already hold two approved cases."""
    ticket = _ticket()
    rt = _rt(cases, ticket)
    first = open_case(ticket, rt).request_id
    _decide(rt, first, Verdict.APPROVE)
    case = cases.case(first)
    assert case is not None
    second = "f" * 32
    cases.save_case(replace(case, request_id=second), cases.events(first)[:-3])
    assert _decide(rt, second, Verdict.APPROVE) == "authorization_recorded"
    assert _run(rt, ledger, first) == ("succeeded", None)
    assert _run(rt, ledger, second) == ("refused", "ticket_already_run")
    assert len(ledger.effects()) == 1
