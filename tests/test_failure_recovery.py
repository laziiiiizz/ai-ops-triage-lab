"""Workflow-level failure paths: racing reviewers, a failure inside the commit, provider errors,
racing executors and executor crashes. Every path ends in one recorded state or a refusal."""

import json
import sqlite3
import threading
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from triage.approval import Verdict
from triage.audit import AuditEvent, AuditLog, first_broken_event
from triage.bankstub.store import load_store
from triage.casestore import Case, CaseStore, Decision
from triage.catalog import openable_ticket
from triage.execution import LEASE, ExecState, ExecutionLedger
from triage.identity import SyntheticIdentityProvider, load_directory
from triage.prompting import build_prompt
from triage.provider import FakeProvider, ProviderError
from triage.runbooks import DATA_DIR, categories, load_runbooks
from triage.workflow import WRITE_ATTEMPTS, Outcome, Runtime, decide, execute, open_case

KEY = b"f" * 32
IDP = SyntheticIdentityProvider(KEY, load_directory())
REASON = "Checked the payment record and runbook steps."
EXEC = "service:executor"
TICKET = openable_ticket("T-901")


def _now() -> datetime:
    return datetime.now(UTC)


class RaisingProvider:
    def __init__(self, exc: Exception) -> None:
        self.exc = exc

    def complete(self, prompt: str) -> str:
        raise self.exc


def _runtime(
    store: CaseStore, provider: object | None = None, clock: Callable[[], datetime] = _now
) -> Runtime:
    runbooks = load_runbooks()
    if provider is None:
        replies = json.loads((DATA_DIR / "demo_recordings.json").read_text(encoding="utf-8"))
        provider = FakeProvider({build_prompt(TICKET, categories(runbooks)): replies["T-901"]})
    return Runtime(provider, {"provider": "fake"}, runbooks, load_store(), store, clock)  # type: ignore[arg-type]


def _chain_ok(store: CaseStore, rid: str) -> bool:
    return first_broken_event([e.as_dict() for e in store.events(rid)]) is None


def _token(store: CaseStore, rid: str, who: str) -> str:
    case = store.case(rid)
    assert case is not None
    return IDP.issue(who, rid, "approve", case.case_digest, at=_now(), reason=REASON)


def _approve(store: CaseStore, rid: str, who: str = "human:dana.reviewer") -> Outcome:
    return decide(
        rid, approver=who, verdict=Verdict.APPROVE, reason=REASON,
        token=_token(store, rid, who), rt=_runtime(store), idp=IDP,
    )  # fmt: skip


# --- reviewers ----------------------------------------------------------------------------


def test_two_valid_reviewers_racing_on_threads_record_one_decision(tmp_path: Path) -> None:
    db = tmp_path / "cases.db"
    store = CaseStore(db)
    rid = open_case(TICKET, _runtime(store)).request_id
    reviewers = ["human:dana.reviewer", "human:sam.lead"]
    tokens = {who: _token(store, rid, who) for who in reviewers}
    gate = threading.Barrier(len(reviewers))
    results: dict[str, Outcome | BaseException] = {}

    def review(who: str) -> None:
        own = CaseStore(db)
        try:
            gate.wait()
            results[who] = decide(
                rid, approver=who, verdict=Verdict.APPROVE, reason=REASON, token=tokens[who],
                rt=_runtime(own), idp=IDP,
            )  # fmt: skip
        except BaseException as exc:  # counted below; none are allowed
            results[who] = exc
        finally:
            own.close()

    threads = [threading.Thread(target=review, args=(who,)) for who in reviewers]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    outcomes = sorted(
        ((r.outcome, r.why) for r in results.values() if isinstance(r, Outcome)),
        key=lambda o: o[0] != "refused",
    )
    assert len(outcomes) == 2, results
    assert outcomes[0][0] == "refused"
    assert outcomes[0][1] in {"already_decided", "store_busy"}
    assert outcomes[1] == ("authorization_recorded", None)
    # The loser waits for the lock and then sees the decision; it is never told "busy"
    assert outcomes[0] == ("refused", "already_decided")
    assert [e.kind for e in store.events(rid)].count("review") == 1
    assert store.decision(rid) is not None
    assert _chain_ok(store, rid)
    store.close()


def test_racing_refusals_on_threads_are_all_recorded(tmp_path: Path) -> None:
    db = tmp_path / "cases.db"
    store = CaseStore(db)
    rid = open_case(TICKET, _runtime(store)).request_id
    before = len(store.events(rid))
    workers = 8
    gate = threading.Barrier(workers)
    results: list[tuple[str, str | None] | BaseException] = []
    lock = threading.Lock()

    def forge(i: int) -> None:
        own = CaseStore(db)
        out: tuple[str, str | None] | BaseException
        try:
            gate.wait()
            got = decide(
                rid, approver="human:dana.reviewer", verdict=Verdict.APPROVE, reason=REASON,
                token=f"{i}.forged", rt=_runtime(own), idp=IDP,
            )  # fmt: skip
            out = (got.outcome, got.why)
        except BaseException as exc:  # counted below; none are allowed
            out = exc
        finally:
            own.close()
        with lock:
            results.append(out)

    threads = [threading.Thread(target=forge, args=(i,)) for i in range(workers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert results == [("refused", "identity_unverified")] * workers
    assert [e.kind for e in store.events(rid)][before:] == ["review_refused"] * workers
    assert _chain_ok(store, rid)
    store.close()


class _OvertakenStore(CaseStore):
    """Another writer extends the trail right after every read, as on a busy queue."""

    def __init__(self, path: Path, rival: CaseStore, laps: int) -> None:
        super().__init__(path)
        self.rival, self.laps = rival, laps

    def events(self, request_id: str) -> tuple[AuditEvent, ...]:
        seen = super().events(request_id)
        if self.laps > 0:
            self.laps -= 1
            trail = AuditLog(_now, self.rival.events(request_id))
            trail.append("note", {"by": "rival"})
            self.rival.append_events(request_id, trail.events[-1:])
        return seen


def test_a_refusal_overtaken_after_every_read_is_still_recorded(tmp_path: Path) -> None:
    db = tmp_path / "cases.db"
    store = CaseStore(db)
    rid = open_case(TICKET, _runtime(store)).request_id
    rival = CaseStore(db)
    busy = _OvertakenStore(db, rival, laps=WRITE_ATTEMPTS + 2)
    got = decide(
        rid, approver="human:dana.reviewer", verdict=Verdict.APPROVE, reason=REASON,
        token="0.forged", rt=_runtime(busy), idp=IDP,  # noqa: S106
    )  # fmt: skip
    assert (got.outcome, got.why) == ("refused", "identity_unverified")
    assert [e.kind for e in store.events(rid)][-1] == "review_refused"
    assert _chain_ok(store, rid)
    for s in (busy, rival, store):
        s.close()


def test_a_failure_inside_the_decision_commit_leaves_nothing_behind(tmp_path: Path) -> None:
    db = tmp_path / "cases.db"
    store = CaseStore(db)
    rid = open_case(TICKET, _runtime(store)).request_id
    before = len(store.events(rid))
    side = sqlite3.connect(db)
    # The last event of a decision fails to insert, after the approval row was written
    side.execute(
        "CREATE TRIGGER fail_outcome BEFORE INSERT ON audit_log WHEN NEW.kind = 'outcome' "
        "BEGIN SELECT RAISE(ABORT, 'injected failure'); END"
    )
    side.commit()
    out = _approve(store, rid)
    assert (out.outcome, out.why) == ("refused", "decision_refused")
    assert store.decision(rid) is None
    # The whole decision rolled back; only the refusal itself is on the trail
    added = [e.kind for e in store.events(rid)][before:]
    assert added == ["review_refused"]
    side.execute("DROP TRIGGER fail_outcome")
    side.commit()
    side.close()
    retry = _approve(store, rid)
    assert (retry.outcome, retry.why) == ("authorization_recorded", None)
    assert _chain_ok(store, rid)
    store.close()


# --- provider -----------------------------------------------------------------------------


@pytest.mark.parametrize("reason", ["timeout", "connection_error", "http_error"])
def test_provider_error_fails_closed_to_human_review(tmp_path: Path, reason: str) -> None:
    store = CaseStore(tmp_path / "cases.db")
    out = open_case(TICKET, _runtime(store, RaisingProvider(ProviderError(reason))))
    assert out.outcome == "human_review"
    case = store.case(out.request_id)
    assert case is not None
    assert case.action is None
    assert "authorization_recorded" not in [e.kind for e in store.events(out.request_id)]
    assert _chain_ok(store, out.request_id)
    store.close()


def test_unexpected_provider_crash_stores_no_case(tmp_path: Path) -> None:
    store = CaseStore(tmp_path / "cases.db")
    with pytest.raises(RuntimeError):
        open_case(TICKET, _runtime(store, RaisingProvider(RuntimeError("provider bug"))))
    assert store.active_case(TICKET.id) is None
    store.close()


# --- executors ----------------------------------------------------------------------------

AT = datetime(2026, 12, 21, 9, 0, tzinfo=UTC)
RID = "c" * 32
DIGEST = "d" * 64


def _approved(db: Path) -> CaseStore:
    store = CaseStore(db)
    store.save_case(
        Case(RID, "T-005", "trace_request", 1, "model:triage", "b" * 64, DIGEST, False,
             AT.isoformat(), (AT + timedelta(hours=24)).isoformat()),
        (),
    )  # fmt: skip
    store.record_decision(
        Decision(RID, "human:dana.reviewer", "approve", REASON, "a" * 64, AT.isoformat()), ()
    )
    return store


def _fixed(at: datetime) -> Callable[[], datetime]:
    return lambda: at


def test_racing_executors_on_threads_apply_the_effect_once(tmp_path: Path) -> None:
    db = tmp_path / "cases.db"
    _approved(db).close()
    workers = 4
    gate = threading.Barrier(workers)
    results: list[Outcome | BaseException] = []
    lock = threading.Lock()

    def run() -> None:
        store, led = CaseStore(db), ExecutionLedger(db)
        out: Outcome | BaseException
        try:
            gate.wait()
            rt = _runtime(store, clock=_fixed(AT + timedelta(minutes=1)))
            out = execute(RID, rt=rt, ledger=led, executor=EXEC)
        except BaseException as exc:  # counted below; none are allowed
            out = exc
        finally:
            led.close()
            store.close()
        with lock:
            results.append(out)

    threads = [threading.Thread(target=run) for _ in range(workers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert [r for r in results if not isinstance(r, Outcome)] == []
    got = [(r.outcome, r.why) for r in results if isinstance(r, Outcome)]
    assert got.count(("succeeded", None)) == 1
    assert sorted(set(got) - {("succeeded", None)}) == [("refused", "already_consumed")]
    check = ExecutionLedger(db)
    assert len(check.effects()) == 1
    check.close()


def test_a_failure_inside_consume_rolls_back_so_the_approval_stays_usable(tmp_path: Path) -> None:
    db = tmp_path / "cases.db"
    store = _approved(db)
    led = ExecutionLedger(db)
    rt = _runtime(store, clock=_fixed(AT + timedelta(minutes=1)))
    side = sqlite3.connect(db)
    # The PENDING event fails after the execution row was inserted in the same transaction
    side.execute(
        "CREATE TRIGGER fail_pending BEFORE INSERT ON execution_events WHEN NEW.state = 'PENDING' "
        "BEGIN SELECT RAISE(ABORT, 'injected failure'); END"
    )
    side.commit()
    out = execute(RID, rt=rt, ledger=led, executor=EXEC)
    assert (out.outcome, out.why) == ("refused", "invalid_transition")
    assert led.state(RID) is None
    side.execute("DROP TRIGGER fail_pending")
    side.commit()
    side.close()
    retry = execute(RID, rt=rt, ledger=led, executor=EXEC)
    assert (retry.outcome, retry.why) == ("succeeded", None)
    assert len(led.effects()) == 1
    led.close()
    store.close()


def test_executor_crash_before_the_effect_reconciles_to_failed_and_never_reruns(
    tmp_path: Path,
) -> None:
    db = tmp_path / "cases.db"
    store = _approved(db)
    led = ExecutionLedger(db)
    rt = _runtime(store, clock=_fixed(AT + timedelta(minutes=1)))

    def crash() -> bool:
        raise SystemError("executor process died")

    with pytest.raises(SystemError):
        execute(RID, rt=rt, ledger=led, executor=EXEC, effect_ok=crash)
    assert led.state(RID) is ExecState.IN_PROGRESS
    later = AT + timedelta(minutes=1) + LEASE + timedelta(seconds=1)
    assert led.recover_stale(later) == [RID]
    assert led.reconcile(RID, at=later) is ExecState.FAILED
    again = execute(RID, rt=rt, ledger=led, executor=EXEC)
    assert (again.outcome, again.why) == ("refused", "already_consumed")
    assert led.effects() == []
    led.close()
    store.close()


def test_executor_crash_after_the_effect_reconciles_to_succeeded(tmp_path: Path) -> None:
    db = tmp_path / "cases.db"
    store = _approved(db)
    led = ExecutionLedger(db)
    start = AT + timedelta(minutes=1)
    led.consume(RID, params_sha256=DIGEST, executor=EXEC, at=start)
    key = led.start(RID, executor=EXEC, at=start)
    assert key
    led.apply_effect(key, led.action(RID), start)  # the process dies before finish()
    later = start + LEASE + timedelta(seconds=1)
    assert led.recover_stale(later) == [RID]
    assert led.reconcile(RID, at=later) is ExecState.SUCCEEDED
    assert len(led.effects()) == 1
    led.close()
    store.close()
