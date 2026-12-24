import dataclasses
import sqlite3
import threading
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from triage.audit import AuditChainError, AuditLog
from triage.casestore import Case, CaseStore, Decision, StoreConflict

AT = datetime(2026, 12, 19, tzinfo=UTC)


@pytest.fixture
def path(tmp_path: Path) -> Path:
    return tmp_path / "cases.db"


@pytest.fixture
def store(path: Path) -> Iterator[CaseStore]:
    s = CaseStore(path)
    yield s
    s.close()


def _case(rid: str = "a" * 32, tier: int | None = 1, action: str | None = "trace_request") -> Case:
    deadline = (AT + timedelta(hours=1)).isoformat()
    return Case(
        rid,
        "T-005",
        action,
        tier,
        "model:triage",
        "b" * 64,
        "c" * 64,
        False,
        AT.isoformat(),
        deadline,
    )


def _events() -> AuditLog:
    log = AuditLog(lambda: AT)
    log.append("intake", {"ticket_id": "T-005"})
    return log


def _decision(
    rid: str = "a" * 32, verdict: str = "approve", who: str = "human:dana", token: str = "d" * 64
) -> Decision:
    return Decision(rid, who, verdict, "Checked the record.", token, AT.isoformat())


def test_case_and_trail_round_trip(store: CaseStore) -> None:
    store.save_case(_case(), _events().events)
    assert store.case("a" * 32) == _case()
    assert [e.kind for e in store.events("a" * 32)] == ["intake"]


@pytest.mark.parametrize("table", ["cases", "approvals", "audit_log"])
@pytest.mark.parametrize("sql", ["UPDATE {t} SET request_id = request_id", "DELETE FROM {t}"])
def test_rows_are_append_only(store: CaseStore, path: Path, table: str, sql: str) -> None:
    store.save_case(_case(), _events().events)
    store.record_decision(_decision(), ())
    raw = sqlite3.connect(path)
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        raw.execute(sql.format(t=table))
    raw.close()


@pytest.mark.parametrize(
    ("case", "decision", "code"),
    [
        (_case(tier=2, action="release_payment"), _decision(), "decision_refused"),
        (_case(tier=0, action="lookup"), _decision(), "decision_refused"),
        (_case(tier=None, action=None), _decision(), "decision_refused"),
        (_case(), _decision(who="model:triage"), "decision_refused"),
        (dataclasses.replace(_case(), opened_by="human:dana"), _decision(), "decision_refused"),
    ],
)
def test_database_repeats_review_rules(
    store: CaseStore, case: Case, decision: Decision, code: str
) -> None:
    store.save_case(case, ())
    with pytest.raises(StoreConflict) as exc:
        store.record_decision(decision, ())
    assert exc.value.code == code
    assert store.decision(case.request_id) is None


def test_tier2_rejection_is_stored(store: CaseStore) -> None:
    store.save_case(_case(tier=2, action="release_payment"), ())
    store.record_decision(_decision(verdict="reject"), ())
    assert store.decision("a" * 32).verdict == "reject"  # type: ignore[union-attr]


def test_one_decision_per_case_and_tokens_are_single_use(store: CaseStore) -> None:
    store.save_case(_case(), ())
    # A second waiting case needs its own ticket: one active case per ticket
    store.save_case(dataclasses.replace(_case("e" * 32), ticket_id="T-006"), ())
    store.record_decision(_decision(), ())
    with pytest.raises(StoreConflict, match="already_decided"):
        store.record_decision(_decision(token="f" * 64), ())
    with pytest.raises(StoreConflict, match="token_reused"):
        store.record_decision(_decision("e" * 32), ())


def test_failed_decision_writes_no_audit_events(store: CaseStore) -> None:
    store.save_case(_case(tier=2, action="release_payment"), _events().events)
    log = AuditLog(lambda: AT, store.events("a" * 32))
    log.append("review", {"verdict": "approve"})
    with pytest.raises(StoreConflict):
        store.record_decision(_decision(), log.events[1:])
    assert len(store.events("a" * 32)) == 1


def test_tampered_stored_event_is_refused_on_read(store: CaseStore, path: Path) -> None:
    store.save_case(_case(), _events().events)
    raw = sqlite3.connect(path)
    raw.execute("DROP TRIGGER audit_log_no_update")
    raw.execute('UPDATE audit_log SET data_json = \'{"ticket_id": "T-999"}\'')
    raw.commit()
    raw.close()
    with pytest.raises(AuditChainError):
        store.events("a" * 32)


def test_write_under_a_held_lock_is_a_typed_conflict_and_store_recovers(path: Path) -> None:
    s = CaseStore(path, busy_timeout_s=0.2)
    s.save_case(_case(), ())
    holder = sqlite3.connect(str(path), isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    try:
        start = time.monotonic()
        with pytest.raises(StoreConflict) as exc:
            s.record_decision(_decision(), ())
        assert exc.value.code == "store_busy"
        # Configured 0.2 s vs the 5 s default: a 25x margin, so OS jitter cannot flip it
        assert time.monotonic() - start < 3.0
    finally:
        holder.execute("ROLLBACK")
        holder.close()
    assert s.decision(_case().request_id) is None
    s.record_decision(_decision(), ())
    assert s.decision(_case().request_id) is not None
    s.close()


@pytest.mark.parametrize("value", [0, -1.0, 61, float("nan"), True])
def test_busy_timeout_must_be_sane(path: Path, value: float) -> None:
    with pytest.raises(ValueError):
        CaseStore(path, busy_timeout_s=value)


def test_concurrent_reviewers_produce_exactly_one_decision(path: Path) -> None:
    setup = CaseStore(path)
    setup.save_case(_case(), ())
    setup.close()
    results: list[str] = []
    barrier = threading.Barrier(8)

    def worker(i: int) -> None:
        s = CaseStore(path)
        barrier.wait()
        try:
            s.record_decision(_decision(token=f"{i:064d}"), ())
            results.append("ok")
        except (StoreConflict, sqlite3.OperationalError) as exc:
            results.append(type(exc).__name__)
        finally:
            s.close()

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results.count("ok") == 1


def test_database_refuses_decisions_after_the_window(store: CaseStore) -> None:
    store.save_case(_case(), ())
    late = Decision(
        "a" * 32,
        "human:dana",
        "approve",
        "Checked the record.",
        "d" * 64,
        (AT + timedelta(hours=2)).isoformat(),
    )
    with pytest.raises(StoreConflict, match="decision_refused"):
        store.record_decision(late, ())


def test_case_without_a_window_is_never_decidable(store: CaseStore) -> None:
    store.save_case(
        Case(
            "e" * 32,
            "T-005",
            "trace_request",
            1,
            "model:triage",
            "b" * 64,
            "c" * 64,
            False,
            AT.isoformat(),
        ),
        (),
    )
    with pytest.raises(StoreConflict):
        store.record_decision(_decision("e" * 32), ())


def test_store_created_before_windows_is_migrated(path: Path) -> None:
    raw = sqlite3.connect(path)
    raw.execute(
        "CREATE TABLE cases (request_id TEXT PRIMARY KEY, ticket_id TEXT, action TEXT,"
        " tier INTEGER, requested_by TEXT, policy_version TEXT, case_digest TEXT,"
        " flagged INTEGER, created_at TEXT)"
    )
    raw.commit()
    raw.close()
    s = CaseStore(path)
    s.close()
    cols = {r[1] for r in sqlite3.connect(path).execute("PRAGMA table_info(cases)")}
    assert "expires_at" in cols


def test_a_store_from_before_openers_refuses_the_opener_after_migration(path: Path) -> None:
    store = CaseStore(path)
    store.close()
    raw = sqlite3.connect(path)
    raw.execute("DROP TRIGGER approvals_not_opener")
    raw.execute("ALTER TABLE cases DROP COLUMN opened_by")
    raw.commit()
    raw.close()
    store = CaseStore(path)
    store.save_case(dataclasses.replace(_case(), opened_by="human:dana"), ())
    with pytest.raises(StoreConflict):
        store.record_decision(_decision(), ())
    assert store.decision("a" * 32) is None
    store.close()


@pytest.mark.parametrize(
    ("action", "tier"),
    [("release_hold", 1), ("release_payment", 0), ("trace_request", 0), ("lookup", 1)],
)
def test_action_cannot_be_stored_below_its_policy_tier(
    store: CaseStore, action: str, tier: int
) -> None:
    with pytest.raises(StoreConflict, match="case_rejected"):
        store.save_case(_case(action=action, tier=tier), ())


def test_stricter_tier_than_the_action_needs_is_allowed(store: CaseStore) -> None:
    store.save_case(_case(action="trace_request", tier=2), ())
    assert store.case("a" * 32).tier == 2  # type: ignore[union-attr]
