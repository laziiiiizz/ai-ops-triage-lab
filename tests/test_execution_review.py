"""Execution-ledger findings X1-X8 from an adversarial review (2026-12-20).

Each test states the safe behaviour; synthetic data only."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from triage.casestore import Case, CaseStore, Decision
from triage.execution import LEASE, ExecState, ExecutionLedger, LedgerError

AT = datetime(2026, 12, 20, 9, 0, tzinfo=UTC)
DIGEST = "c" * 64
EXEC = "service:executor"
REVIEWER = "human:dana.reviewer"


def rid(n: int) -> str:
    return f"{n:032x}"


def approved(db: Path, n: int = 1, *, at: datetime = AT) -> str:
    """One tier-1 case for ticket T-<n>, approved at `at`. Returns its request id."""
    r = rid(n)
    store = CaseStore(db)
    try:
        store.save_case(
            Case(r, f"T-{n:03d}", "trace_request", 1, "model:triage", "b" * 64, DIGEST, False,
                 at.isoformat(), (at + timedelta(hours=24)).isoformat()),
            (),
        )  # fmt: skip
        token = f"{n:064x}"
        reason = "Checked the payment record and runbook steps."
        store.record_decision(Decision(r, REVIEWER, "approve", reason, token, at.isoformat()), ())
    finally:
        store.close()
    return r


def started(db: Path, n: int = 1) -> tuple[ExecutionLedger, str, str]:
    """Approved, consumed and started by EXEC one second apart. Returns (ledger, rid, key)."""
    r = approved(db, n)
    led = ExecutionLedger(db, busy_timeout_s=0.2)
    led.consume(r, params_sha256=DIGEST, executor=EXEC, at=AT + timedelta(seconds=1))
    key = led.start(r, executor=EXEC, at=AT + timedelta(seconds=2))
    return led, r, key


S = ExecState


# --- X1 (High): a stale executor applies its effect after recovery has settled the run ----


def test_x1_effect_after_reconcile_is_refused(tmp_path: Path) -> None:
    led, r, key = started(tmp_path / "c.db")
    later = AT + LEASE + timedelta(minutes=1)
    assert led.recover_stale(later) == [r]
    assert led.reconcile(r, at=later) is S.FAILED  # no effect yet, so FAILED is final...
    try:
        with pytest.raises(LedgerError):  # ...but the executor that was only slow still writes
            led.apply_effect(key, "trace_request", later + timedelta(seconds=1))
        assert led.effects() == [], "ledger says FAILED while the target holds the effect"
    finally:
        led.close()


# --- X2 (Medium): finish() leaves UNKNOWN, skipping the read-only reconcile -----------------
# The executor applied the effect, then its lease ran out. Recovery marks the run UNKNOWN; the
# executor can still report FAILED, so the ledger says FAILED while the target holds the effect.


@pytest.mark.parametrize("to", [S.FAILED, S.SUCCEEDED])
def test_x2_unknown_is_left_only_by_reconcile(tmp_path: Path, to: ExecState) -> None:
    led, r, key = started(tmp_path / "c.db")
    led.apply_effect(key, "trace_request", AT + timedelta(seconds=3))
    later = AT + LEASE + timedelta(minutes=1)
    led.recover_stale(later)
    try:
        with pytest.raises(LedgerError):
            led.finish(r, to, actor=EXEC, at=later)
        assert led.state(r) is S.UNKNOWN
        assert led.reconcile(r, at=later) is S.SUCCEEDED
    finally:
        led.close()


# --- X3 (Medium): SUCCEEDED can be recorded with no effect at the target ------------------


def test_x3_succeeded_requires_a_recorded_effect(tmp_path: Path) -> None:
    led, r, _ = started(tmp_path / "c.db")
    try:
        with pytest.raises(LedgerError):
            led.finish(r, S.SUCCEEDED, actor=EXEC, at=AT + timedelta(seconds=3))
        assert led.state(r) is S.IN_PROGRESS
    finally:
        led.close()


# --- X4 (Medium): anyone can finish another executor's run --------------------------------


def test_x4_only_the_owning_executor_finishes(tmp_path: Path) -> None:
    led, r, key = started(tmp_path / "c.db")
    led.apply_effect(key, "trace_request", AT + timedelta(seconds=3))
    try:
        with pytest.raises(LedgerError):
            led.finish(r, S.FAILED, actor="service:intruder", at=AT + timedelta(seconds=4))
    finally:
        led.close()


# --- X5 (Medium): unauthenticated caller text is stored unbounded and redacted in quadratic time
# (R8 remainder: the audit log redacts every value, but the email pattern's local part is
# unbounded, so a long approver string costs O(n^2) before the refusal is written).


def test_x5_long_approver_is_refused_fast_and_not_stored(tmp_path: Path) -> None:
    import time
    from datetime import UTC

    from triage import workflow
    from triage.approval import Verdict
    from triage.casestore import Case, CaseStore
    from triage.identity import SyntheticIdentityProvider
    from triage.recommend import policy_version

    db = tmp_path / "c.db"
    store = CaseStore(db)
    now = datetime(2026, 12, 20, 9, 0, tzinfo=UTC)
    r = "f" * 32
    store.save_case(
        Case(r, "T-001", "trace_request", 1, "model:triage", policy_version(),
             DIGEST, False, now.isoformat(), (now + timedelta(hours=24)).isoformat()),
        (),
    )  # fmt: skip
    rt = workflow.Runtime(
        provider=None,  # type: ignore[arg-type]
        provenance={},
        runbooks=(),
        bank=None,  # type: ignore[arg-type]
        cases=store,
        clock=lambda: now,
    )
    idp = SyntheticIdentityProvider(b"k" * 32, {"human:dana.reviewer": frozenset({"ops.l2"})})
    approver = "a" * 30_000
    malformed = "1.x"
    started_at = time.perf_counter()
    out = workflow.decide(
        r, approver=approver, verdict=Verdict.APPROVE, reason="A plausible reason text.",
        token=malformed, rt=rt, idp=idp,
    )  # fmt: skip
    elapsed = time.perf_counter() - started_at
    store.close()
    assert out.outcome == "refused"
    con = sqlite3.connect(db)
    longest = max(len(d) for (d,) in con.execute("SELECT data_json FROM audit_log"))
    con.close()
    assert elapsed < 0.3, f"one refused call took {elapsed:.2f} s"
    assert longest < 1_000, f"a refusal stored {longest} characters of caller text"


# --- X6 (Low): one stale run that finished meanwhile stops recovery of all the others -----


def test_x6_recovery_survives_a_run_that_finished_meanwhile(tmp_path: Path) -> None:
    db = tmp_path / "c.db"
    led, r1, k1 = started(db, 1)
    led2 = ExecutionLedger(db, busy_timeout_s=0.2)
    r2 = approved(db, 2)
    led2.consume(r2, params_sha256=DIGEST, executor=EXEC, at=AT + timedelta(seconds=1))
    led2.start(r2, executor=EXEC, at=AT + timedelta(seconds=2))
    later = AT + LEASE + timedelta(minutes=1)
    original = led._transition
    calls: list[str] = []

    def racing(request_id: str, *args: object, **kw: object) -> None:
        if not calls:  # the executor of r1 finishes between recovery's read and its write
            led2.apply_effect(k1, "trace_request", later)
            led2.finish(r1, S.SUCCEEDED, actor=EXEC, at=later)
        calls.append(request_id)
        original(request_id, *args, **kw)  # type: ignore[arg-type]

    led._transition = racing  # type: ignore[method-assign]
    try:
        stale = led.recover_stale(later)
        assert r2 in stale and led.state(r2) is S.UNKNOWN
        assert r1 not in stale and led.state(r1) is S.SUCCEEDED
    finally:
        led.close()
        led2.close()


# --- X7 (Low): any string can execute, including a human principal such as the approver -----


@pytest.mark.parametrize("executor", ["human:dana.reviewer", "anyone", ""])
def test_x7_executor_must_be_a_service_principal(tmp_path: Path, executor: str) -> None:
    db = tmp_path / "c.db"
    r = approved(db)
    led = ExecutionLedger(db, busy_timeout_s=0.2)
    try:
        with pytest.raises(LedgerError):
            led.consume(r, params_sha256=DIGEST, executor=executor, at=AT + timedelta(seconds=1))
    finally:
        led.close()


# --- X8 (Low): a time without a zone crashes the ledger instead of being refused -----------


def test_x8_naive_time_is_a_refusal_not_a_crash(tmp_path: Path) -> None:
    db = tmp_path / "c.db"
    r = approved(db)
    led = ExecutionLedger(db, busy_timeout_s=0.2)
    try:
        with pytest.raises(LedgerError):
            led.consume(r, params_sha256=DIGEST, executor=EXEC, at=datetime(2026, 12, 20, 9, 1))
    finally:
        led.close()
