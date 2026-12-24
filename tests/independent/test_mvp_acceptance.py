"""MVP acceptance, black-box against the public functions. Each scenario checks the
case status, the execution-ledger state and an unbroken audit chain. One test is
xfail(strict=True) by design: approval must never create an execution by itself
(ADR 0004). Synthetic data only."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path

import pytest
from mvp import EXECUTOR, Mvp

from triage.execution import AUTHORIZATION_WINDOW, LEASE, ExecState, ExecutionLedger, LedgerError
from triage.workflow import expire_overdue, status

S = ExecState
SEPARATED = "approval never executes; execution is its own authorized step (ADR 0004)"
SEC = timedelta(seconds=1)


@pytest.fixture
def mvp(tmp_path: Path) -> Iterator[Mvp]:
    m = Mvp(tmp_path / "cases.db")
    yield m
    m.close()


@pytest.fixture
def ledger(mvp: Mvp) -> Iterator[ExecutionLedger]:
    led = ExecutionLedger(mvp.db, busy_timeout_s=0.3)
    yield led
    led.close()


def _refused(code: str, fn, *args, **kw) -> None:  # type: ignore[no-untyped-def]
    with pytest.raises(LedgerError) as err:
        fn(*args, **kw)
    assert err.value.code == code


def _awaiting(mvp: Mvp) -> tuple[str, str]:
    opened = mvp.open()
    assert opened.outcome == "awaiting_review", opened
    case = mvp.store.case(opened.request_id)
    assert case is not None and case.tier == 1 and not case.flagged
    return opened.request_id, case.case_digest


def _consume(ledger: ExecutionLedger, mvp: Mvp, rid: str, digest: str) -> None:
    """Consume the approval unless something already did."""
    if ledger.state(rid) is None:
        ledger.consume(rid, params_sha256=digest, executor=EXECUTOR, at=mvp.clock())


def _execute(ledger: ExecutionLedger, mvp: Mvp, rid: str, digest: str) -> ExecState | None:
    """What the executor does after an approval: consume, start, apply, finish."""
    _consume(ledger, mvp, rid, digest)
    key = ledger.start(rid, executor=EXECUTOR, at=mvp.clock() + SEC)
    ledger.apply_effect(key, ledger.action(rid), mvp.clock() + 2 * SEC)
    ledger.finish(rid, S.SUCCEEDED, actor=EXECUTOR, at=mvp.clock() + 3 * SEC)
    return ledger.state(rid)


# --- 1. success --------------------------------------------------------------------------


def test_success_approved_case_executes_once(mvp: Mvp, ledger: ExecutionLedger) -> None:
    rid, digest = _awaiting(mvp)
    mvp.clock.advance(timedelta(minutes=2))
    out = mvp.decide(rid)
    assert (out.outcome, out.why) == ("authorization_recorded", None)
    assert status(mvp.rt, rid) == "authorization_recorded"
    assert _execute(ledger, mvp, rid, digest) is S.SUCCEEDED
    assert ledger.history(rid) == [S.PENDING, S.IN_PROGRESS, S.SUCCEEDED]
    assert len(ledger.effects()) == 1
    kinds = mvp.chain(rid)
    assert kinds[0] == "intake" and "review" in kinds and kinds[-1] == "outcome"


# The suite's original expectation, kept on purpose: it assumed approval would start the execution.
# ADR 0004 keeps approval and execution separate, so this must keep failing; if
# approval ever writes to the ledger, the strict mark turns that into a failed run.
@pytest.mark.xfail(strict=True, reason=SEPARATED)
def test_success_approval_itself_creates_the_execution(mvp: Mvp, ledger: ExecutionLedger) -> None:
    rid, _ = _awaiting(mvp)
    assert mvp.decide(rid).outcome == "authorization_recorded"
    assert ledger.state(rid) is not None, "approval recorded, but no execution in the ledger"


# --- replay --------------------------------------------------------------------------------


def test_replayed_token_and_replayed_approval_are_refused(
    mvp: Mvp, ledger: ExecutionLedger
) -> None:
    rid, digest = _awaiting(mvp)
    token = mvp.token(rid, "approve")
    assert mvp.decide(rid, token=token).outcome == "authorization_recorded"
    assert mvp.decide(rid, token=token).why == "already_decided"
    assert _execute(ledger, mvp, rid, digest) is S.SUCCEEDED
    _refused("already_consumed", ledger.consume, rid, params_sha256=digest, executor=EXECUTOR,
             at=mvp.clock())  # fmt: skip
    assert len(ledger.effects()) == 1
    assert mvp.chain(rid)[-1] == "review_refused"


# --- 2. rejected ---------------------------------------------------------------------------


def test_rejected_case_never_reaches_the_ledger(mvp: Mvp, ledger: ExecutionLedger) -> None:
    rid, digest = _awaiting(mvp)
    out = mvp.decide(rid, "reject")
    assert (out.outcome, out.why) == ("rejected", None)
    assert status(mvp.rt, rid) == "rejected"
    _refused("not_approved", ledger.consume, rid, params_sha256=digest, executor=EXECUTOR,
             at=mvp.clock())  # fmt: skip
    assert ledger.state(rid) is None and ledger.effects() == []
    assert "authorization_recorded" not in mvp.chain(rid)


# --- 3. expired review window ---------------------------------------------------------------


def test_expired_review_window_closes_the_case_and_nothing_executes(
    mvp: Mvp, ledger: ExecutionLedger
) -> None:
    rid, digest = _awaiting(mvp)
    mvp.clock.advance(mvp.rt.review_window + SEC)
    assert expire_overdue(mvp.rt) == [rid]
    assert status(mvp.rt, rid) == "expired"
    out = mvp.decide(rid)
    assert (out.outcome, out.why) == ("refused", "expired")
    _refused("not_approved", ledger.consume, rid, params_sha256=digest, executor=EXECUTOR,
             at=mvp.clock())  # fmt: skip
    assert ledger.state(rid) is None
    kinds = mvp.chain(rid)
    assert "expired" in kinds and kinds[-1] == "review_refused"


def test_approval_one_second_before_the_review_window_ends_is_accepted(mvp: Mvp) -> None:
    rid, _ = _awaiting(mvp)
    mvp.clock.advance(mvp.rt.review_window - SEC)
    assert mvp.decide(rid).outcome == "authorization_recorded"


# --- 4. expired execution window -------------------------------------------------------------


def test_execution_window_is_15_minutes_from_approval(mvp: Mvp, ledger: ExecutionLedger) -> None:
    rid, digest = _awaiting(mvp)
    assert mvp.decide(rid).outcome == "authorization_recorded"
    decided = mvp.clock()
    mvp.clock.advance(AUTHORIZATION_WINDOW + SEC)
    if ledger.state(rid) is None:  # not wired: the executor consumes, and too late is refused
        _refused("authorization_expired", ledger.consume, rid, params_sha256=digest,
                 executor=EXECUTOR, at=mvp.clock())  # fmt: skip
        assert ledger.state(rid) is None
        ledger.consume(rid, params_sha256=digest, executor=EXECUTOR, at=decided + SEC)
    # Consumed in time but started late: the run ends FAILED without an effect
    assert ledger.start(rid, executor=EXECUTOR, at=mvp.clock()) == ""
    assert ledger.history(rid) == [S.PENDING, S.FAILED] and ledger.effects() == []
    mvp.chain(rid)


# --- 5. interrupted execution recovered by reconcile (X1) -----------------------------------


@pytest.mark.parametrize(
    ("effect_before_crash", "settled"), [(False, S.FAILED), (True, S.SUCCEEDED)]
)
def test_interrupted_execution_is_settled_by_reading_the_target(
    mvp: Mvp, ledger: ExecutionLedger, effect_before_crash: bool, settled: ExecState
) -> None:
    rid, digest = _awaiting(mvp)
    assert mvp.decide(rid).outcome == "authorization_recorded"
    _consume(ledger, mvp, rid, digest)
    key = ledger.start(rid, executor=EXECUTOR, at=mvp.clock() + SEC)
    if effect_before_crash:
        ledger.apply_effect(key, ledger.action(rid), mvp.clock() + 2 * SEC)
    # executor dies here; recovery runs after the lease
    later = mvp.clock() + LEASE + timedelta(minutes=1)
    assert ledger.recover_stale(later) == [rid]
    assert ledger.state(rid) is S.UNKNOWN
    assert ledger.reconcile(rid, at=later) is settled
    # The executor was only slow: its late effect must not land after the run was settled (X1)
    _refused("not_in_progress", ledger.apply_effect, key, ledger.action(rid), later + SEC)
    assert len(ledger.effects()) == (1 if effect_before_crash else 0)
    assert ledger.history(rid) == [S.PENDING, S.IN_PROGRESS, S.UNKNOWN, settled]
    mvp.chain(rid)


# --- 6. database failure ------------------------------------------------------------------


def test_held_write_lock_refuses_cleanly_then_recovers(mvp: Mvp, ledger: ExecutionLedger) -> None:
    rid, digest = _awaiting(mvp)
    before = mvp.chain(rid)
    blocker = sqlite3.connect(mvp.db, isolation_level=None)
    blocker.execute("BEGIN IMMEDIATE")
    try:
        out = mvp.decide(rid)
        assert (out.outcome, out.why) == ("refused", "store_busy")
        assert mvp.store.decision(rid) is None
    finally:
        blocker.execute("ROLLBACK")
        blocker.close()
    assert mvp.chain(rid) == before, "a refused write must leave the trail unchanged"
    assert mvp.decide(rid).outcome == "authorization_recorded"
    state = ledger.state(rid)
    blocker = sqlite3.connect(mvp.db, isolation_level=None)
    blocker.execute("BEGIN IMMEDIATE")
    try:
        if state is None:
            _refused("store_busy", ledger.consume, rid, params_sha256=digest, executor=EXECUTOR,
                     at=mvp.clock())  # fmt: skip
        else:  # wired: the next ledger step is start
            _refused("store_busy", ledger.start, rid, executor=EXECUTOR, at=mvp.clock())
    finally:
        blocker.execute("ROLLBACK")
        blocker.close()
    assert ledger.state(rid) is state, "a refused ledger write must change nothing"
    assert _execute(ledger, mvp, rid, digest) is S.SUCCEEDED
