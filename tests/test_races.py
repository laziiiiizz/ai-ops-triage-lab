"""Concurrent writers on one case: no valid decision lost, no refusal raises, trails verify."""

import multiprocessing as mp
import secrets
from collections.abc import Callable, Iterator, Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from triage.approval import Verdict
from triage.audit import AuditEvent, AuditLog
from triage.bankstub.store import load_store
from triage.casestore import CaseStore, Decision, StoreConflict
from triage.catalog import openable_ticket
from triage.identity import SyntheticIdentityProvider, load_directory
from triage.prompting import build_prompt
from triage.provider import FakeProvider
from triage.runbooks import DATA_DIR, categories, load_runbooks
from triage.workflow import Runtime, decide, expire_overdue, open_case, status

KEY = b"r" * 32
DANA = "human:dana.reviewer"
REASON = "Checked the payment record and runbook steps."
FORGED = "1.not-a-signature"


def _clock() -> datetime:
    return datetime.now(UTC)


class _Interleaving(CaseStore):
    """Lets another writer extend the trail right before this writer commits, once."""

    def __init__(self, path: Path) -> None:
        super().__init__(path)
        self.path = path
        self.fired = False

    def _race(self, request_id: str) -> None:
        if self.fired:
            return
        self.fired = True
        other = CaseStore(self.path)
        log = AuditLog(_clock, other.events(request_id))
        log.append("review_refused", {"approver": "human:mallory", "code": "identity_unverified"})
        other.append_events(request_id, log.events[-1:])
        other.close()

    def record_decision(self, decision: Decision, events: Sequence[AuditEvent]) -> None:
        self._race(decision.request_id)
        super().record_decision(decision, events)

    def append_events(self, request_id: str, events: Sequence[AuditEvent]) -> None:
        self._race(request_id)
        super().append_events(request_id, events)

    def append_built(
        self,
        request_id: str,
        build: Callable[[tuple[AuditEvent, ...]], Sequence[AuditEvent]],
    ) -> None:
        self._race(request_id)
        super().append_built(request_id, build)


def _runtime(cases: CaseStore) -> Runtime:
    runbooks = load_runbooks()
    ticket = openable_ticket("T-901")
    import json

    replies = json.loads((DATA_DIR / "demo_recordings.json").read_text(encoding="utf-8"))
    provider = FakeProvider({build_prompt(ticket, categories(runbooks)): replies["T-901"]})
    return Runtime(provider, {"provider": "fake"}, runbooks, load_store(), cases, _clock)


@pytest.fixture
def db(tmp_path: Path) -> Path:
    return tmp_path / "cases.db"


@pytest.fixture
def racing(db: Path) -> Iterator[_Interleaving]:
    store = _Interleaving(db)
    yield store
    store.close()


def _token(idp: SyntheticIdentityProvider, store: CaseStore, rid: str, verdict: str) -> str:
    case = store.case(rid)
    assert case is not None
    return idp.issue(DANA, rid, verdict, case.case_digest, reason=REASON, at=_clock())


def test_valid_approval_survives_a_racing_refusal(racing: _Interleaving) -> None:
    rt = _runtime(racing)
    rid = open_case(openable_ticket("T-901"), rt).request_id
    racing.fired = False
    idp = SyntheticIdentityProvider(KEY, load_directory())
    out = decide(
        rid,
        approver=DANA,
        verdict=Verdict.APPROVE,
        reason=REASON,
        token=_token(idp, racing, rid, "approve"),
        rt=rt,
        idp=idp,
    )
    assert out.outcome == "authorization_recorded"
    kinds = [e.kind for e in racing.events(rid)]
    assert kinds.count("review_refused") == 1 and kinds.count("authorization_recorded") == 1


def test_racing_refusals_never_raise_and_both_are_kept(racing: _Interleaving) -> None:
    rt = _runtime(racing)
    rid = open_case(openable_ticket("T-901"), rt).request_id
    racing.fired = False
    idp = SyntheticIdentityProvider(KEY, load_directory())
    out = decide(
        rid, approver=DANA, verdict=Verdict.APPROVE, reason=REASON, token=FORGED, rt=rt, idp=idp
    )
    assert (out.outcome, out.why) == ("refused", "identity_unverified")
    assert [e.kind for e in racing.events(rid)].count("review_refused") == 2


def test_stale_events_are_refused_by_the_store(db: Path) -> None:
    store = CaseStore(db)
    rt = _runtime(store)
    rid = open_case(openable_ticket("T-901"), rt).request_id
    stale = AuditLog(_clock, store.events(rid))
    fresh = AuditLog(_clock, store.events(rid))
    fresh.append("note", {"n": 1})
    store.append_events(rid, fresh.events[-1:])
    stale.append("note", {"n": 2})
    with pytest.raises(StoreConflict) as exc:
        store.append_events(rid, stale.events[-1:])
    assert exc.value.code == "audit_conflict"
    store.close()


def test_expiry_sweep_skips_a_case_that_moved(racing: _Interleaving) -> None:
    rt = _runtime(racing)
    ticket = openable_ticket("T-901")
    from dataclasses import replace

    rid = open_case(ticket, replace(rt, review_window=timedelta(seconds=-1))).request_id
    racing.fired = False
    assert expire_overdue(rt) == []  # lost the race: left for the next sweep, no exception
    assert expire_overdue(rt) == [rid]
    assert status(rt, rid) == "expired"


def test_failed_commit_leaves_the_store_usable(db: Path) -> None:
    store = CaseStore(db)
    rt = _runtime(store)
    rid = open_case(openable_ticket("T-901"), rt).request_id
    with pytest.raises(StoreConflict):
        store.record_decision(
            Decision(rid, "model:triage", "approve", REASON, "f" * 64, _clock().isoformat()), ()
        )
    assert not store._db.in_transaction
    assert store.case(rid) is not None
    store.close()


def _worker(args: tuple[str, str, bytes, bool, int]) -> tuple[str, str]:
    db, rid, key, valid, seed = args
    store = CaseStore(db)
    try:
        rt = _runtime(store)
        idp = SyntheticIdentityProvider(key, load_directory())
        token = _token(idp, store, rid, "approve") if valid else f"{seed}.forged"
        out = decide(
            rid, approver=DANA, verdict=Verdict.APPROVE, reason=REASON, token=token, rt=rt, idp=idp
        )
        return out.outcome, out.why or ""
    except Exception as exc:  # the test counts these; none are allowed
        return "exception", type(exc).__name__
    finally:
        store.close()


def test_real_processes_lose_no_valid_decision(db: Path) -> None:
    store = CaseStore(db)
    rt = _runtime(store)
    base = openable_ticket("T-901")
    # Four tickets, not four copies of one: a ticket has at most one waiting case
    tickets = [base.model_copy(update={"id": f"T-95{i}"}) for i in range(4)]
    allowed = categories(rt.runbooks)
    reply = rt.provider.complete(build_prompt(base, allowed))
    rt = replace(rt, provider=FakeProvider({build_prompt(t, allowed): reply for t in tickets}))
    rids = [open_case(t, rt).request_id for t in tickets]
    assert len(set(rids)) == 4
    store.close()
    key = secrets.token_bytes(32)
    jobs = [(str(db), rid, key, i == 0, i) for rid in rids for i in range(6)]
    with mp.get_context("spawn").Pool(6) as pool:
        results = pool.map(_worker, jobs)
    assert [r for r in results if r[0] == "exception"] == []
    check = CaseStore(db)
    for rid in rids:
        assert check.decision(rid) is not None, rid
        check.events(rid)
    check.close()
