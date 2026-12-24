"""Approval and execution are separate steps (ADR 0004): approving records an
authorization and nothing else; only an authorized execute request spends it, once."""

import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from triage.approval import Verdict
from triage.bankstub.store import load_store
from triage.casestore import CaseStore
from triage.catalog import openable_ticket
from triage.execution import AUTHORIZATION_WINDOW, ExecutionLedger
from triage.identity import SyntheticIdentityProvider, load_directory
from triage.prompting import build_prompt
from triage.provider import FakeProvider
from triage.runbooks import DATA_DIR, categories, load_runbooks
from triage.workflow import Runtime, decide, execute, open_case

IDP = SyntheticIdentityProvider(b"f" * 32, load_directory())
REASON = "Checked the payment record and runbook steps."
REVIEWER = "human:dana.reviewer"
EXEC = "service:executor"
TICKET = openable_ticket("T-901")


class Clock:
    def __init__(self) -> None:
        self.now = datetime.now(UTC)

    def __call__(self) -> datetime:
        return self.now


def _runtime(store: CaseStore, clock: Clock) -> Runtime:
    runbooks = load_runbooks()
    replies = json.loads((DATA_DIR / "demo_recordings.json").read_text(encoding="utf-8"))
    provider = FakeProvider({build_prompt(TICKET, categories(runbooks)): replies["T-901"]})
    return Runtime(provider, {"provider": "fake"}, runbooks, load_store(), store, clock)


def _approved(db: Path, clock: Clock) -> tuple[CaseStore, str]:
    store = CaseStore(db)
    rid = open_case(TICKET, _runtime(store, clock)).request_id
    case = store.case(rid)
    assert case is not None
    token = IDP.issue(REVIEWER, rid, "approve", case.case_digest, at=clock(), reason=REASON)
    out = decide(rid, approver=REVIEWER, verdict=Verdict.APPROVE, reason=REASON, token=token,
                 rt=_runtime(store, clock), idp=IDP)  # fmt: skip
    assert out.outcome == "authorization_recorded"
    return store, rid


def _ledger_rows(db: Path) -> int:
    with sqlite3.connect(db) as con:
        tables = [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")]
        return sum(
            con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]  # noqa: S608 - names come from sqlite_master
            for t in tables
            if t.startswith("execution")
        )


def test_approval_alone_never_executes(tmp_path: Path) -> None:
    db, clock = tmp_path / "cases.db", Clock()
    store, rid = _approved(db, clock)
    ledger = ExecutionLedger(db)
    try:
        assert ledger.state(rid) is None
        assert _ledger_rows(db) == 0
        assert not any(e.kind.startswith("execution") for e in store.events(rid))
        clock.now += timedelta(minutes=1)
        first = execute(rid, rt=_runtime(store, clock), ledger=ledger, executor=EXEC)
        assert first.outcome == "succeeded"
        assert _ledger_rows(db) > 0
    finally:
        ledger.close()
        store.close()


@pytest.mark.parametrize(
    ("executor", "advance", "replay", "why"),
    [
        ("human:dana.reviewer", timedelta(minutes=1), False, None),
        (EXEC, AUTHORIZATION_WINDOW + timedelta(minutes=1), False, "authorization_expired"),
        (EXEC, timedelta(minutes=1), True, "already_consumed"),
    ],
    ids=["not-a-service", "expired", "replayed"],
)
def test_bad_execute_requests_fail_closed(
    tmp_path: Path, executor: str, advance: timedelta, replay: bool, why: str | None
) -> None:
    db, clock = tmp_path / "cases.db", Clock()
    store, rid = _approved(db, clock)
    ledger = ExecutionLedger(db)
    effects: list[str] = []

    def effect() -> bool:
        effects.append(rid)
        return True

    try:
        clock.now += advance
        if replay:
            assert execute(rid, rt=_runtime(store, clock), ledger=ledger, executor=EXEC,
                           effect_ok=effect).outcome == "succeeded"  # fmt: skip
        out = execute(rid, rt=_runtime(store, clock), ledger=ledger, executor=executor,
                      effect_ok=effect)  # fmt: skip
        assert out.outcome == "refused"
        if why is not None:
            assert out.why == why
        assert len(effects) == (1 if replay else 0)
        assert any(e.kind == "execution_refused" for e in store.events(rid))
    finally:
        ledger.close()
        store.close()
