"""Approval -> execution ledger: one approval, one simulated effect, recorded on the case trail."""

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from triage.audit import first_broken_event
from triage.casestore import Case, CaseStore, Decision
from triage.execution import AUTHORIZATION_WINDOW, ExecState, ExecutionLedger
from triage.workflow import Runtime, execute

AT = datetime(2026, 12, 21, 9, 0, tzinfo=UTC)
RID = "e" * 32
DIGEST = "d" * 64
EXEC = "service:executor"


class Clock:
    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


def _store(db: Path, *, verdict: str | None = "approve", flagged: bool = False) -> CaseStore:
    store = CaseStore(db)
    store.save_case(
        Case(RID, "T-005", "trace_request", 1, "model:triage", "b" * 64, DIGEST, flagged,
             AT.isoformat(), (AT + timedelta(hours=24)).isoformat()),
        (),
    )  # fmt: skip
    if verdict is not None:
        reason = "Checked the payment record and runbook steps."
        token_sha = (RID + verdict).ljust(64, "0")[:64]
        store.record_decision(Decision(RID, "human:dana.reviewer", verdict, reason, token_sha,
                                       AT.isoformat()), ())  # fmt: skip
    return store


@pytest.fixture
def db(tmp_path: Path) -> Path:
    return tmp_path / "cases.db"


@pytest.fixture
def clock() -> Clock:
    return Clock(AT + timedelta(minutes=1))


def _runtime(store: CaseStore, clock: Clock) -> Runtime:
    return Runtime(
        provider=None,  # type: ignore[arg-type]
        provenance={},
        runbooks=(),
        bank=None,  # type: ignore[arg-type]
        cases=store,
        clock=clock,
    )


@pytest.fixture
def ledger(db: Path) -> Iterator[ExecutionLedger]:
    led = ExecutionLedger(db, busy_timeout_s=0.2)
    yield led
    led.close()


def _kinds(store: CaseStore) -> list[str]:
    return [e.kind for e in store.events(RID)]


def _chain_ok(store: CaseStore) -> bool:
    return first_broken_event([e.as_dict() for e in store.events(RID)]) is None


def test_approved_case_runs_once_and_is_recorded(
    db: Path, clock: Clock, ledger: ExecutionLedger
) -> None:
    store = _store(db)
    out = execute(RID, rt=_runtime(store, clock), ledger=ledger, executor=EXEC)
    assert (out.outcome, out.why) == ("succeeded", None)
    assert ledger.state(RID) is ExecState.SUCCEEDED
    assert len(ledger.effects()) == 1
    assert _kinds(store)[-1] == "execution"
    assert store.events(RID)[-1].data["state"] == "SUCCEEDED"
    assert _chain_ok(store)
    store.close()


def test_replayed_approval_never_runs_twice(
    db: Path, clock: Clock, ledger: ExecutionLedger
) -> None:
    store = _store(db)
    rt = _runtime(store, clock)
    execute(RID, rt=rt, ledger=ledger, executor=EXEC)
    again = execute(RID, rt=rt, ledger=ledger, executor=EXEC)
    assert (again.outcome, again.why) == ("refused", "already_consumed")
    assert len(ledger.effects()) == 1
    assert _kinds(store).count("execution") == 1
    assert _kinds(store)[-1] == "execution_refused"
    assert _chain_ok(store)
    store.close()


def test_execution_window_is_shorter_than_the_review_window(
    db: Path, ledger: ExecutionLedger
) -> None:
    store = _store(db)
    late = Clock(AT + AUTHORIZATION_WINDOW + timedelta(seconds=1))  # still inside 24 h review
    out = execute(RID, rt=_runtime(store, late), ledger=ledger, executor=EXEC)
    assert (out.outcome, out.why) == ("refused", "authorization_expired")
    assert ledger.state(RID) is None
    assert ledger.effects() == []
    store.close()


@pytest.mark.parametrize(
    ("verdict", "flagged", "code"),
    [
        ("reject", False, "not_approved"),
        (None, False, "not_approved"),
        ("approve", True, "not_executable"),
    ],
)
def test_only_an_approved_unflagged_case_executes(
    db: Path, clock: Clock, ledger: ExecutionLedger, verdict: str | None, flagged: bool, code: str
) -> None:
    store = _store(db, verdict=verdict, flagged=flagged)
    out = execute(RID, rt=_runtime(store, clock), ledger=ledger, executor=EXEC)
    assert (out.outcome, out.why) == ("refused", code)
    assert ledger.effects() == []
    store.close()


@pytest.mark.parametrize("executor", ["human:dana.reviewer", "model:triage", "", "x y" * 300])
def test_executor_must_be_a_service(
    db: Path, clock: Clock, ledger: ExecutionLedger, executor: str
) -> None:
    store = _store(db)
    out = execute(RID, rt=_runtime(store, clock), ledger=ledger, executor=executor)
    assert (out.outcome, out.why) == ("refused", "executor_not_service")
    assert ledger.effects() == []
    stored = store.events(RID)[-1].data["executor"]
    # Caller text that is not a principal is stored as a short digest, never verbatim
    assert stored == executor if executor.count(":") == 1 else str(stored).startswith("invalid:")
    store.close()


def test_failed_effect_is_recorded_as_failed(
    db: Path, clock: Clock, ledger: ExecutionLedger
) -> None:
    store = _store(db)
    out = execute(
        RID, rt=_runtime(store, clock), ledger=ledger, executor=EXEC, effect_ok=lambda: False
    )
    assert (out.outcome, out.why) == ("failed", None)
    assert ledger.effects() == []
    assert store.events(RID)[-1].data["state"] == "FAILED"
    store.close()


def test_unknown_case_is_refused_without_touching_the_ledger(
    db: Path, clock: Clock, ledger: ExecutionLedger
) -> None:
    store = CaseStore(db)
    out = execute("f" * 32, rt=_runtime(store, clock), ledger=ledger, executor=EXEC)
    assert (out.outcome, out.why) == ("refused", "unknown_case")
    assert ledger.effects() == []
    store.close()


def test_the_initiating_human_is_recorded_on_the_case_trail(
    db: Path, clock: Clock, ledger: ExecutionLedger
) -> None:
    store = _store(db)
    out = execute(RID, rt=_runtime(store, clock), ledger=ledger, executor=EXEC,
                  initiated_by="human:sam.lead")  # fmt: skip
    assert out.outcome == "succeeded"
    event = store.events(RID)[-1]
    assert (event.kind, event.data["initiated_by"], event.data["executor"]) == (
        "execution", "human:sam.lead", EXEC
    )  # fmt: skip


def test_the_approver_cannot_initiate_and_the_refusal_is_audited(
    db: Path, clock: Clock, ledger: ExecutionLedger
) -> None:
    store = _store(db)
    out = execute(RID, rt=_runtime(store, clock), ledger=ledger, executor=EXEC,
                  initiated_by="human:dana.reviewer")  # fmt: skip
    assert (out.outcome, out.why) == ("refused", "four_eyes")
    event = store.events(RID)[-1]
    assert event.kind == "execution_refused"
    assert event.data == {"executor": EXEC, "code": "four_eyes",
                          "initiated_by": "human:dana.reviewer"}  # fmt: skip
    assert ledger.state(RID) is None
    later = execute(RID, rt=_runtime(store, clock), ledger=ledger, executor=EXEC,
                    initiated_by="human:sam.lead")  # fmt: skip
    assert later.outcome == "succeeded"


def test_a_malformed_initiator_is_stored_only_as_a_hash(
    db: Path, clock: Clock, ledger: ExecutionLedger
) -> None:
    store = _store(db)
    execute(RID, rt=_runtime(store, clock), ledger=ledger, executor=EXEC,
            initiated_by="Robert'); DROP TABLE x;--")  # fmt: skip
    shown = store.events(RID)[-1].data["initiated_by"]
    assert isinstance(shown, str) and shown.startswith("invalid:")
    assert "DROP" not in shown


def test_without_an_initiator_the_record_is_unchanged(
    db: Path, clock: Clock, ledger: ExecutionLedger
) -> None:
    store = _store(db)
    execute(RID, rt=_runtime(store, clock), ledger=ledger, executor=EXEC)
    assert "initiated_by" not in store.events(RID)[-1].data
