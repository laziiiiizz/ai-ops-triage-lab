"""A held write lock: refusals, expiry and resubmission report store_busy and write nothing."""

import json
import sqlite3
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from triage.approval import Verdict
from triage.bankstub.store import load_store
from triage.casestore import CaseStore, StoreConflict
from triage.identity import SyntheticIdentityProvider, load_directory
from triage.prompting import build_prompt
from triage.provider import FakeProvider
from triage.runbooks import categories, load_runbooks
from triage.splits import load_manifest, split_tickets
from triage.tickets import Ticket, load_tickets
from triage.workflow import Runtime, decide, expire_overdue, open_case, status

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


def _ticket() -> Ticket:
    tickets = load_tickets(allowed_categories=ALLOWED).tickets
    return next(t for t in split_tickets(tickets, load_manifest(), "dev") if t.id == "T-005")


@pytest.fixture
def db(tmp_path: Path) -> Path:
    return tmp_path / "cases.db"


@pytest.fixture
def store(db: Path) -> Iterator[CaseStore]:
    s = CaseStore(db, busy_timeout_s=0.2)
    yield s
    s.close()


def _rt(store: CaseStore, window: timedelta = timedelta(hours=24)) -> Runtime:
    ticket = _ticket()
    return Runtime(
        provider=FakeProvider({build_prompt(ticket, ALLOWED): RECORDINGS["T-005"]}),
        provenance={"provider": "fake"},
        runbooks=RUNBOOKS,
        bank=load_store(),
        cases=store,
        clock=_clock(),
        review_window=window,
    )


def _approve(rt: Runtime, rid: str) -> tuple[str, str | None]:
    case = rt.cases.case(rid)
    assert case is not None
    token = IDP.issue(DANA, rid, "approve", case.case_digest, reason=REASON, at=rt.clock())
    out = decide(
        rid, approver=DANA, verdict=Verdict.APPROVE, reason=REASON, token=token, rt=rt, idp=IDP
    )
    return out.outcome, out.why


@pytest.fixture
def held(db: Path) -> Iterator[sqlite3.Connection]:
    """Another writer that owns the write lock until the test releases it."""
    holder = sqlite3.connect(db, isolation_level=None)
    yield holder
    if holder.in_transaction:
        holder.execute("ROLLBACK")
    holder.close()


def _kinds(store: CaseStore, rid: str) -> list[str]:
    return [e.kind for e in store.events(rid)]


def test_refusal_under_a_held_lock_is_store_busy_and_unrecorded_then_recovers(
    store: CaseStore, held: sqlite3.Connection
) -> None:
    rt = _rt(store)
    rid = open_case(_ticket(), rt).request_id
    assert _approve(rt, rid) == ("authorization_recorded", None)
    before = _kinds(store, rid)
    held.execute("BEGIN IMMEDIATE")
    assert _approve(rt, rid) == ("refused", "store_busy")
    assert _kinds(store, rid) == before
    held.execute("ROLLBACK")
    assert _approve(rt, rid) == ("refused", "already_decided")
    assert _kinds(store, rid) == [*before, "review_refused"]


def test_expiry_sweep_under_a_held_lock_closes_nothing_then_retries(
    store: CaseStore, held: sqlite3.Connection
) -> None:
    rt = _rt(store, timedelta(seconds=3))
    rid = open_case(_ticket(), rt).request_id
    for _ in range(5):
        rt.clock()
    held.execute("BEGIN IMMEDIATE")
    assert expire_overdue(rt) == []
    assert status(rt, rid) == "awaiting_review"
    assert store.active_case("T-005") == rid
    held.execute("ROLLBACK")
    assert expire_overdue(rt) == [rid]
    assert store.active_case("T-005") is None


def test_resubmission_of_an_overdue_case_under_a_held_lock_is_store_busy(
    store: CaseStore, held: sqlite3.Connection
) -> None:
    rt = _rt(store, timedelta(seconds=3))
    rid = open_case(_ticket(), rt).request_id
    for _ in range(5):
        rt.clock()
    held.execute("BEGIN IMMEDIATE")
    out = open_case(_ticket(), rt)
    assert (out.request_id, out.outcome, out.why) == (rid, "refused", "store_busy")
    assert store.request_ids() == [rid]
    held.execute("ROLLBACK")
    reopened = open_case(_ticket(), rt)
    assert reopened.request_id != rid and status(rt, rid) == "expired"


def test_new_case_under_a_held_lock_raises_typed_conflict_and_leaves_nothing(
    store: CaseStore, held: sqlite3.Connection
) -> None:
    rt = _rt(store)
    held.execute("BEGIN IMMEDIATE")
    with pytest.raises(StoreConflict, match="store_busy"):
        open_case(_ticket(), rt)
    held.execute("ROLLBACK")
    assert store.request_ids() == [] and store.active_case("T-005") is None
