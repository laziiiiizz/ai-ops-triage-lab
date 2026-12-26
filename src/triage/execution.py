"""Simulated execution of approved tier-1 actions, recorded in a durable SQLite ledger.

The CaseStore approval row is the only approval record; an execution references it
and consumes it once. Two windows stay separate: the case review window (24 h, a reviewer
may decide) and the execution authorization window (15 min after approval, the action may
start). Nothing leaves this process: the target is a table that records simulated effects,
keyed by idempotency key the way a payment API dedupes retries.
"""

import hashlib
import re
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from enum import StrEnum
from pathlib import Path

AUTHORIZATION_WINDOW = timedelta(minutes=15)
LEASE = timedelta(minutes=5)
RECOVERY = "service:recovery"
_EXECUTOR = re.compile(r"^service:[a-z0-9][a-z0-9._-]{0,63}$")


class ExecState(StrEnum):
    PENDING = "PENDING"
    IN_PROGRESS = "IN_PROGRESS"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    UNKNOWN = "UNKNOWN"
    COMPENSATED = "COMPENSATED"


S = ExecState
# UNKNOWN is left only by reconcile
TRANSITIONS: dict[ExecState | None, frozenset[ExecState]] = {
    None: frozenset({S.PENDING}),
    S.PENDING: frozenset({S.IN_PROGRESS, S.FAILED}),
    S.IN_PROGRESS: frozenset({S.SUCCEEDED, S.FAILED, S.UNKNOWN}),
    S.UNKNOWN: frozenset({S.SUCCEEDED, S.FAILED}),
    S.FAILED: frozenset({S.COMPENSATED}),
    S.SUCCEEDED: frozenset(),
    S.COMPENSATED: frozenset(),
}

_STATES = ", ".join(f"'{s.value}'" for s in ExecState)
# Built from TRANSITIONS only, never from input
_ALLOWED_PAIRS = " OR ".join(
    f"(prev IS {'NULL' if a is None else repr(a.value)} AND NEW.state = '{b.value}')"
    for a, targets in TRANSITIONS.items()
    for b in sorted(targets)
)
_SCHEMA_TEMPLATE = """
CREATE TABLE IF NOT EXISTS executions (
    request_id       TEXT PRIMARY KEY REFERENCES approvals (request_id),
    idempotency_key  TEXT NOT NULL UNIQUE CHECK (length(idempotency_key) = 64),
    action           TEXT NOT NULL,
    params_sha256    TEXT NOT NULL CHECK (length(params_sha256) = 64),
    executor         TEXT NOT NULL,
    authorized_until TEXT NOT NULL,
    created_at       TEXT NOT NULL
) STRICT;
CREATE TABLE IF NOT EXISTS execution_events (
    request_id TEXT NOT NULL REFERENCES executions (request_id),
    seq        INTEGER NOT NULL CHECK (seq >= 0),
    state      TEXT NOT NULL CHECK (state IN (__STATES__)),
    at         TEXT NOT NULL,
    actor      TEXT NOT NULL,
    detail     TEXT NOT NULL,
    PRIMARY KEY (request_id, seq)
) STRICT;
CREATE TABLE IF NOT EXISTS sim_effects (
    idempotency_key TEXT PRIMARY KEY,
    action          TEXT NOT NULL,
    applied_at      TEXT NOT NULL
) STRICT;
CREATE TRIGGER IF NOT EXISTS execution_state_machine BEFORE INSERT ON execution_events
BEGIN
    SELECT RAISE(ABORT, 'invalid transition') WHERE NOT EXISTS (
        SELECT 1 FROM (
            SELECT (SELECT state FROM execution_events WHERE request_id = NEW.request_id
                    ORDER BY seq DESC LIMIT 1) AS prev
        ) WHERE __ALLOWED_PAIRS__
    );
    SELECT RAISE(ABORT, 'sequence gap') WHERE NEW.seq != (
        SELECT coalesce(max(seq) + 1, 0) FROM execution_events WHERE request_id = NEW.request_id
    );
END;
"""
_SCHEMA = _SCHEMA_TEMPLATE.replace("__STATES__", _STATES).replace(
    "__ALLOWED_PAIRS__", _ALLOWED_PAIRS
)
_APPEND_ONLY = ("executions", "execution_events", "sim_effects")


class LedgerError(Exception):
    """A refused execution step; code is stable for audit and tests."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _aware(at: datetime) -> datetime:
    if at.tzinfo is None:
        raise LedgerError("naive_time")
    return at


def idempotency_key(request_id: str, params_sha256: str) -> str:
    return hashlib.sha256(f"{request_id}:{params_sha256}".encode()).hexdigest()


class ExecutionLedger:
    """Opens the CaseStore database; the case tables must already exist."""

    def __init__(self, path: Path | str, busy_timeout_s: float = 5.0) -> None:
        self._db = sqlite3.connect(str(path), timeout=busy_timeout_s, isolation_level=None)
        self._db.execute("PRAGMA foreign_keys = ON")
        self._db.executescript(_SCHEMA)
        for table in _APPEND_ONLY:
            for op in ("UPDATE", "DELETE"):
                self._db.execute(
                    f"CREATE TRIGGER IF NOT EXISTS {table}_no_{op.lower()} BEFORE {op} ON {table} "
                    f"BEGIN SELECT RAISE(ABORT, '{table} is append-only'); END"
                )

    def close(self) -> None:
        self._db.close()

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        try:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                yield self._db
                self._db.execute("COMMIT")
            except BaseException:
                if self._db.in_transaction:
                    self._db.execute("ROLLBACK")
                raise
        except sqlite3.OperationalError as exc:
            if "locked" in str(exc) or "busy" in str(exc):
                raise LedgerError("store_busy") from exc
            raise

    def state(self, request_id: str) -> ExecState | None:
        row = self._db.execute(
            "SELECT state FROM execution_events WHERE request_id = ? ORDER BY seq DESC LIMIT 1",
            (request_id,),
        ).fetchone()
        return None if row is None else ExecState(row[0])

    def history(self, request_id: str) -> list[ExecState]:
        rows = self._db.execute(
            "SELECT state FROM execution_events WHERE request_id = ? ORDER BY seq", (request_id,)
        )
        return [ExecState(r[0]) for r in rows]

    def effects(self) -> list[str]:
        return [r[0] for r in self._db.execute("SELECT idempotency_key FROM sim_effects")]

    def _append(
        self,
        db: sqlite3.Connection,
        request_id: str,
        to: ExecState,
        at: datetime,
        actor: str,
        detail: str,
    ) -> None:
        seq = db.execute(
            "SELECT coalesce(max(seq) + 1, 0) FROM execution_events WHERE request_id = ?",
            (request_id,),
        ).fetchone()[0]
        try:
            db.execute(
                "INSERT INTO execution_events VALUES (?, ?, ?, ?, ?, ?)",
                (request_id, seq, to.value, at.isoformat(), actor, detail),
            )
        except sqlite3.IntegrityError as exc:
            raise LedgerError("invalid_transition") from exc

    def consume(self, request_id: str, *, params_sha256: str, executor: str, at: datetime) -> str:
        """Turn one approval into one PENDING execution; returns its idempotency key."""
        _aware(at)
        if not _EXECUTOR.fullmatch(executor):
            raise LedgerError("executor_not_service")
        with self._tx() as db:
            row = db.execute(
                "SELECT a.verdict, a.decided_at, c.tier, c.flagged, c.case_digest, c.action "
                "FROM approvals a JOIN cases c USING (request_id) WHERE a.request_id = ?",
                (request_id,),
            ).fetchone()
            if row is None or row[0] != "approve":
                raise LedgerError("not_approved")
            _, decided_at, tier, flagged, digest, action = row
            if tier != 1 or flagged:
                raise LedgerError("not_executable")
            # The approved content is frozen: other parameters need a new approval
            if params_sha256 != digest:
                raise LedgerError("params_changed")
            until = datetime.fromisoformat(decided_at) + AUTHORIZATION_WINDOW
            if at > until:
                raise LedgerError("authorization_expired")
            if self._ran_before(db, request_id):
                raise LedgerError("ticket_already_run")
            key = idempotency_key(request_id, digest)
            try:
                db.execute(
                    "INSERT INTO executions VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (request_id, key, action, digest, executor, until.isoformat(), at.isoformat()),
                )
            except sqlite3.IntegrityError as exc:
                raise LedgerError("already_consumed") from exc
            self._append(db, request_id, S.PENDING, at, executor, "approval consumed")
            return key

    @staticmethod
    def _ran_before(db: sqlite3.Connection, request_id: str) -> bool:
        """Another case of the same ticket has a run that did not fail."""
        row = db.execute(
            "SELECT 1 FROM executions x JOIN cases c USING (request_id) "
            "JOIN execution_events e USING (request_id) "
            "WHERE c.ticket_id = (SELECT ticket_id FROM cases WHERE request_id = ?) "
            "AND x.request_id <> ? AND e.state NOT IN ('FAILED', 'COMPENSATED') AND e.seq = ("
            "SELECT max(seq) FROM execution_events WHERE request_id = x.request_id)",
            (request_id, request_id),
        ).fetchone()
        return row is not None

    def _transition(
        self, request_id: str, to: ExecState, at: datetime, actor: str, detail: str = ""
    ) -> None:
        with self._tx() as db:
            self._append(db, request_id, to, at, actor, detail)

    def start(self, request_id: str, *, executor: str, at: datetime) -> str:
        """Claim the run; of racing executors exactly one gets past PENDING."""
        _aware(at)
        with self._tx() as db:
            row = db.execute(
                "SELECT idempotency_key, executor, authorized_until FROM executions "
                "WHERE request_id = ?",
                (request_id,),
            ).fetchone()
            if row is None:
                raise LedgerError("not_consumed")
            key, owner, until = row
            if executor != owner:
                raise LedgerError("wrong_executor")
            if at > datetime.fromisoformat(until):
                self._append(db, request_id, S.FAILED, at, executor, "authorization_expired")
                return ""
            self._append(db, request_id, S.IN_PROGRESS, at, executor, "started")
            return str(key)

    def action(self, request_id: str) -> str:
        row = self._db.execute(
            "SELECT action FROM executions WHERE request_id = ?", (request_id,)
        ).fetchone()
        if row is None:
            raise LedgerError("not_consumed")
        return str(row[0])

    def apply_effect(self, key: str, action: str, at: datetime) -> None:
        """The simulated target: applying the same key twice changes nothing. Only a run still
        IN_PROGRESS may apply, so a slow executor cannot write after recovery settled the run."""
        with self._tx() as db:
            row = db.execute(
                "SELECT e.state FROM executions x JOIN execution_events e USING (request_id) "
                "WHERE x.idempotency_key = ? ORDER BY e.seq DESC LIMIT 1",
                (key,),
            ).fetchone()
            if row is None or row[0] != S.IN_PROGRESS.value:
                raise LedgerError("not_in_progress")
            db.execute(
                "INSERT OR IGNORE INTO sim_effects VALUES (?, ?, ?)", (key, action, at.isoformat())
            )

    def finish(self, request_id: str, to: ExecState, *, actor: str, at: datetime) -> None:
        if to not in (S.SUCCEEDED, S.FAILED, S.UNKNOWN):
            raise LedgerError("invalid_transition")
        with self._tx() as db:
            row = db.execute(
                "SELECT executor, idempotency_key FROM executions WHERE request_id = ?",
                (request_id,),
            ).fetchone()
            if row is None:
                raise LedgerError("not_consumed")
            # UNKNOWN is left only by reconcile; only the owner reports its own run
            if self.state(request_id) is not S.IN_PROGRESS:
                raise LedgerError("not_in_progress")
            if actor != row[0]:
                raise LedgerError("wrong_executor")
            if (
                to is S.SUCCEEDED
                and db.execute(
                    "SELECT 1 FROM sim_effects WHERE idempotency_key = ?", (row[1],)
                ).fetchone()
                is None
            ):
                raise LedgerError("effect_missing")
            self._append(db, request_id, to, at, actor, "")

    def stopped(self, at: datetime) -> list[str]:
        """Runs that recovery would settle now: past the lease or authorization, or UNKNOWN."""
        _aware(at)
        rows = self._db.execute(
            "SELECT x.request_id, x.authorized_until, e.state, e.at FROM executions x "
            "JOIN execution_events e USING (request_id) WHERE e.seq = ("
            "SELECT max(seq) FROM execution_events WHERE request_id = x.request_id) "
            "ORDER BY x.request_id"
        ).fetchall()
        return [
            rid
            for rid, until, state, since in rows
            if state == S.UNKNOWN.value
            or (state == S.PENDING.value and at > datetime.fromisoformat(until))
            or (state == S.IN_PROGRESS.value and at > datetime.fromisoformat(since) + LEASE)
        ]

    def last_actor(self, request_id: str) -> str | None:
        row = self._db.execute(
            "SELECT actor FROM execution_events WHERE request_id = ? ORDER BY seq DESC LIMIT 1",
            (request_id,),
        ).fetchone()
        return None if row is None else str(row[0])

    def recover_stale(self, at: datetime, actor: str = RECOVERY) -> list[str]:
        """Runs left IN_PROGRESS past their lease become UNKNOWN and are returned for reconcile.
        Runs still PENDING past their authorization become FAILED: they never started, so no
        effect can exist."""
        _aware(at)
        self._fail_expired_pending(at, actor)
        rows = self._db.execute(
            "SELECT e.request_id, e.at FROM execution_events e WHERE e.seq = ("
            "SELECT max(seq) FROM execution_events WHERE request_id = e.request_id) "
            "AND e.state = 'IN_PROGRESS'"
        ).fetchall()
        _aware(at)
        stale = [rid for rid, started in rows if at > datetime.fromisoformat(started) + LEASE]
        recovered = []
        for rid in stale:
            try:
                self._transition(rid, S.UNKNOWN, at, actor, "lease_expired")
            except LedgerError as exc:  # the run moved on after our read; leave it
                if exc.code != "invalid_transition":
                    raise
                continue
            recovered.append(rid)
        return recovered

    def _fail_expired_pending(self, at: datetime, actor: str) -> None:
        # Read and write under one lock: IN_PROGRESS -> FAILED is also legal, so a run an
        # executor started meanwhile must not be failed by mistake
        with self._tx() as db:
            rows = db.execute(
                "SELECT x.request_id, x.authorized_until FROM executions x "
                "JOIN execution_events e USING (request_id) WHERE e.seq = ("
                "SELECT max(seq) FROM execution_events WHERE request_id = x.request_id) "
                "AND e.state = 'PENDING'"
            ).fetchall()
            for rid, until in rows:
                if at > datetime.fromisoformat(until):
                    self._append(db, rid, S.FAILED, at, actor, "authorization_expired")

    def reconcile(self, request_id: str, *, at: datetime, actor: str = RECOVERY) -> ExecState:
        """Resolve UNKNOWN by reading the target, never by sending the action again."""
        if self.state(request_id) is not S.UNKNOWN:
            raise LedgerError("not_unknown")
        key = self._db.execute(
            "SELECT idempotency_key FROM executions WHERE request_id = ?", (request_id,)
        ).fetchone()[0]
        applied = self._db.execute(
            "SELECT 1 FROM sim_effects WHERE idempotency_key = ?", (key,)
        ).fetchone()
        outcome = S.SUCCEEDED if applied else S.FAILED
        self._transition(request_id, outcome, at, actor, "reconciled_by_read")
        return outcome


def run_simulated(
    ledger: ExecutionLedger,
    request_id: str,
    *,
    params_sha256: str,
    executor: str,
    clock: Callable[[], datetime],
    effect_ok: Callable[[], bool] = lambda: True,
) -> ExecState | None:
    """Consume, start, apply, finish. Raises LedgerError for refusals; returns the end state."""
    ledger.consume(request_id, params_sha256=params_sha256, executor=executor, at=clock())
    key = ledger.start(request_id, executor=executor, at=clock())
    if not key:
        return ledger.state(request_id)
    if effect_ok():
        ledger.apply_effect(key, ledger.action(request_id), clock())
        ledger.finish(request_id, S.SUCCEEDED, actor=executor, at=clock())
    else:
        ledger.finish(request_id, S.FAILED, actor=executor, at=clock())
    return ledger.state(request_id)
