"""Execution ledger: consume once, one executor, crash recovery, read-only reconcile."""

import itertools
import multiprocessing as mp
import sqlite3
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from triage.casestore import Case, CaseStore, Decision
from triage.execution import (
    AUTHORIZATION_WINDOW,
    LEASE,
    TRANSITIONS,
    ExecState,
    ExecutionLedger,
    LedgerError,
    run_simulated,
)

S = ExecState
AT = datetime(2026, 12, 20, 9, 0, tzinfo=UTC)
RID, DIGEST = "a" * 32, "c" * 64
EXEC = "service:executor"


def _case(rid: str = RID, tier: int = 1, flagged: bool = False, ticket: str = "T-005") -> Case:
    action = "trace_request" if tier == 1 else "release_payment"
    return Case(
        rid, ticket, action, tier, "model:triage", "b" * 64, DIGEST, flagged,
        AT.isoformat(), (AT + timedelta(hours=24)).isoformat(),
    )  # fmt: skip


def _decide(store: CaseStore, rid: str = RID, verdict: str = "approve", at: datetime = AT) -> None:
    token = (rid + verdict).ljust(64, "0")[:64]
    reason = "Checked the payment record and runbook steps."
    store.record_decision(
        Decision(rid, "human:dana.reviewer", verdict, reason, token, at.isoformat()), ()
    )


@pytest.fixture
def db(tmp_path: Path) -> Path:
    return tmp_path / "cases.db"


@pytest.fixture
def ledger(db: Path) -> Iterator[ExecutionLedger]:
    store = CaseStore(db)
    store.save_case(_case(), ())
    _decide(store)
    store.close()
    led = ExecutionLedger(db, busy_timeout_s=0.2)
    yield led
    led.close()


def _ticks(start: datetime = AT, step: timedelta = timedelta(seconds=1)) -> Callable[[], datetime]:
    counter = itertools.count(1)
    return lambda: start + step * next(counter)


def test_approved_action_runs_once_and_ends_succeeded(ledger: ExecutionLedger) -> None:
    end = run_simulated(ledger, RID, params_sha256=DIGEST, executor=EXEC, clock=_ticks())
    assert end is S.SUCCEEDED
    assert ledger.history(RID) == [S.PENDING, S.IN_PROGRESS, S.SUCCEEDED]
    assert len(ledger.effects()) == 1


def test_a_failed_effect_ends_failed_with_no_effect(ledger: ExecutionLedger) -> None:
    end = run_simulated(
        ledger, RID, params_sha256=DIGEST, executor=EXEC, clock=_ticks(), effect_ok=lambda: False
    )
    assert end is S.FAILED and ledger.effects() == []


def test_approval_is_consumed_once_and_replay_is_refused(ledger: ExecutionLedger) -> None:
    run_simulated(ledger, RID, params_sha256=DIGEST, executor=EXEC, clock=_ticks())
    with pytest.raises(LedgerError, match="already_consumed"):
        ledger.consume(RID, params_sha256=DIGEST, executor=EXEC, at=AT + timedelta(minutes=1))
    with pytest.raises(LedgerError, match="invalid_transition"):
        ledger.start(RID, executor=EXEC, at=AT + timedelta(minutes=1))
    assert len(ledger.effects()) == 1


def test_target_dedupes_a_repeated_effect(ledger: ExecutionLedger, db: Path) -> None:
    key = ledger.consume(RID, params_sha256=DIGEST, executor=EXEC, at=AT)
    ledger.start(RID, executor=EXEC, at=AT)  # only a claimed run may apply
    ledger.apply_effect(key, "trace_request", AT)
    ledger.apply_effect(key, "trace_request", AT + timedelta(seconds=1))
    assert ledger.effects() == [key]
    raw = sqlite3.connect(db)
    # The first application stands; a retry must not overwrite it
    assert raw.execute("SELECT applied_at FROM sim_effects").fetchall() == [(AT.isoformat(),)]
    raw.close()


def test_changed_parameters_need_a_new_approval(ledger: ExecutionLedger) -> None:
    with pytest.raises(LedgerError, match="params_changed"):
        ledger.consume(RID, params_sha256="d" * 64, executor=EXEC, at=AT)
    assert ledger.state(RID) is None


@pytest.mark.parametrize("setup", ["rejected", "undecided", "flagged"])
def test_only_an_approved_unflagged_tier1_case_executes(db: Path, setup: str) -> None:
    store = CaseStore(db)
    store.save_case(_case(flagged=setup == "flagged"), ())
    if setup != "undecided":
        _decide(store, verdict="reject" if setup == "rejected" else "approve")
    store.close()
    led = ExecutionLedger(db)
    code = "not_executable" if setup == "flagged" else "not_approved"
    with pytest.raises(LedgerError, match=code):
        led.consume(RID, params_sha256=DIGEST, executor=EXEC, at=AT)
    led.close()


def test_rejected_tier2_case_cannot_be_executed(db: Path) -> None:
    store = CaseStore(db)
    store.save_case(_case(tier=2), ())
    _decide(store, verdict="reject")
    store.close()
    led = ExecutionLedger(db)
    with pytest.raises(LedgerError, match="not_approved"):
        led.consume(RID, params_sha256=DIGEST, executor=EXEC, at=AT)
    led.close()


def test_authorization_window_is_15_minutes_while_review_window_is_24_hours(
    ledger: ExecutionLedger,
) -> None:
    late = AT + AUTHORIZATION_WINDOW + timedelta(seconds=1)
    assert late < AT + timedelta(hours=24)  # the case could still be reviewed; it cannot run
    with pytest.raises(LedgerError, match="authorization_expired"):
        ledger.consume(RID, params_sha256=DIGEST, executor=EXEC, at=late)
    ledger.consume(RID, params_sha256=DIGEST, executor=EXEC, at=AT + AUTHORIZATION_WINDOW)


def test_start_after_the_authorization_window_fails_without_effect(
    ledger: ExecutionLedger,
) -> None:
    ledger.consume(RID, params_sha256=DIGEST, executor=EXEC, at=AT)
    assert ledger.start(RID, executor=EXEC, at=AT + AUTHORIZATION_WINDOW * 2) == ""
    assert ledger.history(RID) == [S.PENDING, S.FAILED] and ledger.effects() == []


def test_only_the_reserving_executor_may_start(ledger: ExecutionLedger) -> None:
    ledger.consume(RID, params_sha256=DIGEST, executor=EXEC, at=AT)
    with pytest.raises(LedgerError, match="wrong_executor"):
        ledger.start(RID, executor="service:other", at=AT)


def test_crash_before_the_effect_reconciles_to_failed(ledger: ExecutionLedger) -> None:
    ledger.consume(RID, params_sha256=DIGEST, executor=EXEC, at=AT)
    ledger.start(RID, executor=EXEC, at=AT)  # executor dies here
    assert ledger.recover_stale(AT + LEASE) == []
    assert ledger.recover_stale(AT + LEASE + timedelta(seconds=1)) == [RID]
    assert ledger.reconcile(RID, at=AT + LEASE * 2) is S.FAILED
    assert ledger.effects() == []


def test_recovery_fails_a_run_never_started_before_its_authorization_ran_out(
    ledger: ExecutionLedger,
) -> None:
    ledger.consume(RID, params_sha256=DIGEST, executor=EXEC, at=AT)  # executor dies before start
    ledger.recover_stale(AT + AUTHORIZATION_WINDOW)
    assert ledger.state(RID) is S.PENDING
    assert ledger.recover_stale(AT + AUTHORIZATION_WINDOW + timedelta(seconds=1)) == []
    assert ledger.history(RID) == [S.PENDING, S.FAILED]
    assert ledger.effects() == []


def test_crash_after_the_effect_reconciles_to_succeeded_without_resending(
    ledger: ExecutionLedger,
) -> None:
    key = ledger.consume(RID, params_sha256=DIGEST, executor=EXEC, at=AT)
    ledger.start(RID, executor=EXEC, at=AT)
    ledger.apply_effect(key, "trace_request", AT)  # executor dies before recording success
    ledger.recover_stale(AT + LEASE * 2)
    assert ledger.reconcile(RID, at=AT + LEASE * 2) is S.SUCCEEDED
    assert ledger.effects() == [key]
    with pytest.raises(LedgerError, match="not_unknown"):
        ledger.reconcile(RID, at=AT + LEASE * 3)


def test_failed_write_of_the_result_is_recovered_by_reconcile(
    ledger: ExecutionLedger, db: Path
) -> None:
    key = ledger.consume(RID, params_sha256=DIGEST, executor=EXEC, at=AT)
    ledger.start(RID, executor=EXEC, at=AT)
    ledger.apply_effect(key, "trace_request", AT)
    holder = sqlite3.connect(db, isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    with pytest.raises(LedgerError, match="store_busy"):
        ledger.finish(RID, S.SUCCEEDED, actor=EXEC, at=AT)
    holder.execute("ROLLBACK")
    holder.close()
    assert ledger.state(RID) is S.IN_PROGRESS  # nothing half-written
    ledger.recover_stale(AT + LEASE * 2)
    assert ledger.reconcile(RID, at=AT + LEASE * 2) is S.SUCCEEDED
    assert len(ledger.effects()) == 1


def test_ledger_rows_are_append_only(ledger: ExecutionLedger, db: Path) -> None:
    run_simulated(ledger, RID, params_sha256=DIGEST, executor=EXEC, clock=_ticks())
    raw = sqlite3.connect(db)
    for sql in (
        "UPDATE executions SET params_sha256 = ?",
        "UPDATE execution_events SET state = 'FAILED' WHERE ? IS NOT NULL",
        "DELETE FROM sim_effects WHERE ? IS NOT NULL",
    ):
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            raw.execute(sql, ("d" * 64,))
    raw.close()


_PAIRS = [(a, b) for a in [None, *S] for b in S]


@pytest.mark.parametrize(("prev", "to"), _PAIRS)
def test_database_enforces_the_transition_table(
    db: Path, prev: ExecState | None, to: ExecState
) -> None:
    """Every pair, allowed or not, is checked by the trigger, not by Python."""
    store = CaseStore(db)
    store.save_case(_case(), ())
    _decide(store)
    store.close()
    led = ExecutionLedger(db)
    raw = sqlite3.connect(db, isolation_level=None)
    raw.execute("INSERT INTO executions VALUES (?, ?, 'trace_request', ?, ?, ?, ?)",
                (RID, "e" * 64, DIGEST, EXEC, AT.isoformat(), AT.isoformat()))  # fmt: skip
    path = _path_to(prev)
    for seq, state in enumerate(path):
        raw.execute("INSERT INTO execution_events VALUES (?, ?, ?, ?, ?, '')",
                    (RID, seq, state.value, AT.isoformat(), EXEC))  # fmt: skip
    sql = "INSERT INTO execution_events VALUES (?, ?, ?, ?, ?, '')"
    row = (RID, len(path), to.value, AT.isoformat(), EXEC)
    if to in TRANSITIONS[prev]:
        raw.execute(sql, row)
    else:
        with pytest.raises(sqlite3.IntegrityError, match="invalid transition"):
            raw.execute(sql, row)
    raw.close()
    led.close()


def _path_to(target: ExecState | None) -> list[ExecState]:
    """A legal history ending in target (empty for None)."""
    paths: dict[ExecState | None, list[ExecState]] = {
        None: [],
        S.PENDING: [S.PENDING],
        S.IN_PROGRESS: [S.PENDING, S.IN_PROGRESS],
        S.SUCCEEDED: [S.PENDING, S.IN_PROGRESS, S.SUCCEEDED],
        S.FAILED: [S.PENDING, S.FAILED],
        S.UNKNOWN: [S.PENDING, S.IN_PROGRESS, S.UNKNOWN],
        S.COMPENSATED: [S.PENDING, S.FAILED, S.COMPENSATED],
    }
    return paths[target]


def test_transition_table_matches_the_reviewed_design() -> None:
    """Literal copy of the reviewed table, so a change to the code fails here."""
    reviewed = {
        None: {"PENDING"},
        "PENDING": {"IN_PROGRESS", "FAILED"},
        "IN_PROGRESS": {"SUCCEEDED", "FAILED", "UNKNOWN"},
        "UNKNOWN": {"SUCCEEDED", "FAILED"},
        "FAILED": {"COMPENSATED"},
        "SUCCEEDED": set(),
        "COMPENSATED": set(),
    }
    ours = {(k.value if k else None): {s.value for s in v} for k, v in TRANSITIONS.items()}
    assert ours == reviewed


def _executor(args: tuple[str, int]) -> str:
    db, _ = args
    led = ExecutionLedger(db, busy_timeout_s=10)
    try:
        end = run_simulated(led, RID, params_sha256=DIGEST, executor=EXEC, clock=_ticks())
        return str(end)
    except LedgerError as exc:
        return exc.code
    finally:
        led.close()


def test_racing_executor_processes_apply_the_effect_once(db: Path) -> None:
    store = CaseStore(db)
    store.save_case(_case(), ())
    _decide(store)
    store.close()
    ExecutionLedger(db).close()
    with mp.get_context("spawn").Pool(6) as pool:
        results = pool.map(_executor, [(str(db), i) for i in range(12)])
    assert results.count("SUCCEEDED") == 1
    assert set(results) <= {"SUCCEEDED", "already_consumed", "store_busy"}
    check = ExecutionLedger(db)
    assert len(check.effects()) == 1 and check.state(RID) is S.SUCCEEDED
    check.close()
