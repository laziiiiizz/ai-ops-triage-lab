"""SQLite store for cases, reviewer decisions and their audit trails.

Rows are append-only (triggers refuse UPDATE and DELETE). The database repeats the review
rules as a second line behind approval.py: one decision per case, no self-approval, tier 2
only rejected, tier 0 never reviewed. Anyone with file access can still replace the file;
the hash chain makes that visible, it does not prevent it.
"""

import json
import sqlite3
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from triage.audit import AuditEvent, load_events
from triage.policy import ACTION_TIER, Action, Tier

_ACTIONS = ", ".join(f"'{a.value}'" for a in Action)
# Lookups stay tier 0; every other action is stored at or above its policy tier
_TIER_RULE = " ".join(
    f"WHEN '{a.value}' THEN NEW.tier " + ("= 0" if t is Tier.AUTO_READ_ONLY else f">= {int(t)}")
    for a, t in ACTION_TIER.items()
)

# Opener for cases started by a program (batch, alert intake) rather than a signed-in person
SERVICE_OPENER = "service:intake"
# Created after the column migration so stores from before openers were recorded get it too
_OPENER_RULE = """
CREATE TRIGGER IF NOT EXISTS approvals_not_opener BEFORE INSERT ON approvals
BEGIN
    SELECT RAISE(ABORT, 'self-approval')
    WHERE NEW.approver = (SELECT opened_by FROM cases WHERE request_id = NEW.request_id);
END
"""

SCHEMA_TEMPLATE = """
PRAGMA foreign_keys = ON;
CREATE TABLE IF NOT EXISTS cases (
    request_id     TEXT PRIMARY KEY CHECK (length(request_id) = 32),
    ticket_id      TEXT NOT NULL CHECK (ticket_id GLOB 'T-[0-9][0-9][0-9]'),
    action         TEXT CHECK (action IS NULL OR action IN (__ACTIONS__)),
    tier           INTEGER CHECK (tier IS NULL OR tier IN (0, 1, 2)),
    requested_by   TEXT NOT NULL,
    opened_by      TEXT NOT NULL,
    policy_version TEXT NOT NULL CHECK (length(policy_version) = 64),
    case_digest    TEXT NOT NULL CHECK (length(case_digest) = 64),
    flagged        INTEGER NOT NULL CHECK (flagged IN (0, 1)),
    created_at     TEXT NOT NULL,
    expires_at     TEXT,
    CHECK ((action IS NULL) = (tier IS NULL))
) STRICT;
CREATE TABLE IF NOT EXISTS approvals (
    request_id   TEXT PRIMARY KEY REFERENCES cases (request_id),
    approver     TEXT NOT NULL,
    verdict      TEXT NOT NULL CHECK (verdict IN ('approve', 'reject')),
    reason       TEXT NOT NULL CHECK (length(reason) BETWEEN 10 AND 300),
    token_sha256 TEXT NOT NULL UNIQUE CHECK (length(token_sha256) = 64),
    decided_at   TEXT NOT NULL
) STRICT;
CREATE TABLE IF NOT EXISTS audit_log (
    request_id TEXT NOT NULL REFERENCES cases (request_id),
    seq        INTEGER NOT NULL CHECK (seq >= 0),
    at         TEXT NOT NULL,
    kind       TEXT NOT NULL,
    data_json  TEXT NOT NULL CHECK (json_valid(data_json)),
    prev       TEXT NOT NULL,
    digest     TEXT NOT NULL,
    PRIMARY KEY (request_id, seq)
) STRICT;
CREATE TRIGGER IF NOT EXISTS cases_action_tier BEFORE INSERT ON cases
WHEN NEW.action IS NOT NULL
BEGIN
    SELECT RAISE(ABORT, 'action stored below its policy tier')
    WHERE NOT (CASE NEW.action __TIER_RULE__ ELSE 0 END);
END;
CREATE TRIGGER IF NOT EXISTS approvals_rules BEFORE INSERT ON approvals
BEGIN
    SELECT RAISE(ABORT, 'case not reviewable')
    WHERE (SELECT tier FROM cases WHERE request_id = NEW.request_id) IS NOT 1
      AND (SELECT tier FROM cases WHERE request_id = NEW.request_id) IS NOT 2;
    SELECT RAISE(ABORT, 'tier 2 can only be rejected')
    WHERE NEW.verdict = 'approve'
      AND (SELECT tier FROM cases WHERE request_id = NEW.request_id) = 2;
    SELECT RAISE(ABORT, 'self-approval')
    WHERE NEW.approver = (SELECT requested_by FROM cases WHERE request_id = NEW.request_id);
    SELECT RAISE(ABORT, 'review window closed')
    WHERE coalesce(
        NEW.decided_at > (SELECT expires_at FROM cases WHERE request_id = NEW.request_id), 1
    );
END;
-- The one mutable table: an index of cases still waiting for a reviewer, one per ticket
CREATE TABLE IF NOT EXISTS active_cases (
    ticket_id  TEXT PRIMARY KEY,
    request_id TEXT NOT NULL UNIQUE REFERENCES cases (request_id)
) STRICT;
CREATE TRIGGER IF NOT EXISTS active_cases_close_on_decision AFTER INSERT ON approvals
BEGIN
    DELETE FROM active_cases WHERE request_id = NEW.request_id;
END;
CREATE TRIGGER IF NOT EXISTS active_cases_close_on_expiry AFTER INSERT ON audit_log
WHEN NEW.kind = 'expired'
BEGIN
    DELETE FROM active_cases WHERE request_id = NEW.request_id;
END;
"""
# Stores made before active_cases existed: index their undecided, unexpired cases once
_BACKFILL_ACTIVE = """
INSERT OR IGNORE INTO active_cases (ticket_id, request_id)
SELECT c.ticket_id, c.request_id FROM cases c
WHERE c.expires_at IS NOT NULL
  AND NOT EXISTS (SELECT 1 FROM approvals a WHERE a.request_id = c.request_id)
  AND NOT EXISTS (
      SELECT 1 FROM audit_log l WHERE l.request_id = c.request_id AND l.kind = 'expired'
  )
ORDER BY c.created_at
"""
# Filled from the Action enum and ACTION_TIER only, never from input
SCHEMA = SCHEMA_TEMPLATE.replace("__ACTIONS__", _ACTIONS).replace("__TIER_RULE__", _TIER_RULE)
_APPEND_ONLY = ("cases", "approvals", "audit_log")


@dataclass(frozen=True, slots=True)
class Case:
    request_id: str
    ticket_id: str
    action: str | None
    tier: int | None
    requested_by: str
    policy_version: str
    case_digest: str
    flagged: bool
    created_at: str
    expires_at: str | None = None
    opened_by: str = SERVICE_OPENER


@dataclass(frozen=True, slots=True)
class Decision:
    request_id: str
    approver: str
    verdict: str
    reason: str
    token_sha256: str
    decided_at: str


class StoreConflict(Exception):
    """The database refused the write; code is stable for audit and tests."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class CaseStore:
    def __init__(self, path: Path | str, busy_timeout_s: float = 5.0) -> None:
        if type(busy_timeout_s) not in (int, float) or not 0 < busy_timeout_s <= 60:
            raise ValueError("busy_timeout_s must be a number in (0, 60]")
        self._db = sqlite3.connect(str(path), timeout=busy_timeout_s, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._db.executescript(SCHEMA)
        columns = {r[1] for r in self._db.execute("PRAGMA table_info(cases)")}
        if "expires_at" not in columns:  # stores created before review windows existed
            self._db.execute("ALTER TABLE cases ADD COLUMN expires_at TEXT")
        if "opened_by" not in columns:  # stores created before openers were recorded
            self._db.execute(
                f"ALTER TABLE cases ADD COLUMN opened_by TEXT NOT NULL DEFAULT '{SERVICE_OPENER}'"
            )
        self._db.execute(_OPENER_RULE)
        self._db.execute(_BACKFILL_ACTIVE)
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
        # IMMEDIATE takes the write lock first, so two reviewers cannot both see "undecided"
        try:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                yield self._db
                self._db.execute("COMMIT")  # inside the guard: a failed commit is rolled back too
            except BaseException:
                if self._db.in_transaction:
                    self._db.execute("ROLLBACK")
                raise
        except sqlite3.OperationalError as exc:
            # Lock wait ran out: a typed refusal callers can report, never a half write
            if "locked" in str(exc) or "busy" in str(exc):
                raise StoreConflict("store_busy") from exc
            raise

    def _insert_events(
        self, db: sqlite3.Connection, request_id: str, events: Sequence[AuditEvent]
    ) -> None:
        if not events:
            return
        row = db.execute(
            "SELECT coalesce(max(seq) + 1, 0) FROM audit_log WHERE request_id = ?", (request_id,)
        ).fetchone()
        # Checked under the write lock: events built on a trail another writer extended are stale
        if events[0].seq != row[0]:
            raise StoreConflict("audit_conflict")
        db.executemany(
            "INSERT INTO audit_log VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    request_id,
                    e.seq,
                    e.at,
                    e.kind,
                    json.dumps(e.data, sort_keys=True),
                    e.prev,
                    e.digest,
                )
                for e in events
            ],
        )

    def save_case(
        self, case: Case, events: Sequence[AuditEvent], approved_since: datetime | None = None
    ) -> None:
        """With approved_since, a ticket that approved_case finds is refused."""
        try:
            with self._tx() as db:
                if approved_since and self.approved_case(case.ticket_id, approved_since):
                    raise StoreConflict("duplicate_active_case")
                db.execute(
                    "INSERT INTO cases (request_id, ticket_id, action, tier, requested_by, "
                    "policy_version, case_digest, flagged, created_at, expires_at, opened_by) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        case.request_id,
                        case.ticket_id,
                        case.action,
                        case.tier,
                        case.requested_by,
                        case.policy_version,
                        case.case_digest,
                        int(case.flagged),
                        case.created_at,
                        case.expires_at,
                        case.opened_by,
                    ),
                )
                if case.expires_at is not None:  # waits for a reviewer: claim the ticket
                    db.execute(
                        "INSERT INTO active_cases (ticket_id, request_id) VALUES (?, ?)",
                        (case.ticket_id, case.request_id),
                    )
                self._insert_events(db, case.request_id, events)
        except sqlite3.IntegrityError as exc:
            if "active_cases.ticket_id" in str(exc):
                raise StoreConflict("duplicate_active_case") from exc
            raise StoreConflict("case_rejected") from exc

    def active_case(self, ticket_id: str) -> str | None:
        """The request id of the ticket's case still waiting for a reviewer, if any."""
        row = self._db.execute(
            "SELECT request_id FROM active_cases WHERE ticket_id = ?", (ticket_id,)
        ).fetchone()
        return None if row is None else str(row[0])

    def _last_run_state(self, request_id: str) -> str | None:
        row = self._db.execute(
            "SELECT state FROM execution_events WHERE request_id = ? ORDER BY seq DESC LIMIT 1",
            (request_id,),
        ).fetchone()
        return None if row is None else str(row[0])

    def approved_case(self, ticket_id: str, since: datetime) -> str | None:
        """The ticket's approved case, unless its run failed or its approval ran out."""
        # A store with no runs yet has no run tables
        has_runs = self._db.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'execution_events'"
        ).fetchone()
        rows = self._db.execute(
            "SELECT c.request_id, a.decided_at FROM cases c JOIN approvals a USING (request_id) "
            "WHERE c.ticket_id = ? AND a.verdict = 'approve' AND c.flagged = 0 "
            "ORDER BY a.decided_at DESC",
            (ticket_id,),
        ).fetchall()
        for request_id, decided_at in rows:
            run = has_runs and self._last_run_state(request_id)
            if run in ("FAILED", "COMPENSATED"):
                continue
            if run or datetime.fromisoformat(decided_at) >= since:
                return str(request_id)
        return None

    def append_events(self, request_id: str, events: Sequence[AuditEvent]) -> None:
        try:
            with self._tx() as db:
                self._insert_events(db, request_id, events)
        except sqlite3.IntegrityError as exc:
            raise StoreConflict("audit_conflict") from exc

    def append_built(
        self,
        request_id: str,
        build: Callable[[tuple[AuditEvent, ...]], Sequence[AuditEvent]],
    ) -> None:
        """Read the trail and append to it under one write lock, so no writer slips between."""
        try:
            with self._tx() as db:
                self._insert_events(db, request_id, build(self._trail(request_id)))
        except sqlite3.IntegrityError as exc:
            raise StoreConflict("audit_conflict") from exc

    def record_decision(self, decision: Decision, events: Sequence[AuditEvent]) -> None:
        """Decision and its audit events commit together or not at all."""
        try:
            with self._tx() as db:
                db.execute(
                    "INSERT INTO approvals VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        decision.request_id,
                        decision.approver,
                        decision.verdict,
                        decision.reason,
                        decision.token_sha256,
                        decision.decided_at,
                    ),
                )
                self._insert_events(db, decision.request_id, events)
        except sqlite3.IntegrityError as exc:
            message = str(exc)
            if "audit_log" in message:
                raise StoreConflict("audit_conflict") from exc
            if "UNIQUE" in message and "token_sha256" in message:
                raise StoreConflict("token_reused") from exc
            if "UNIQUE" in message or "PRIMARY KEY" in message:
                raise StoreConflict("already_decided") from exc
            raise StoreConflict("decision_refused") from exc

    def case(self, request_id: str) -> Case | None:
        row = self._db.execute("SELECT * FROM cases WHERE request_id = ?", (request_id,)).fetchone()
        if row is None:
            return None
        return Case(**{**dict(row), "flagged": bool(row["flagged"])})

    def decision(self, request_id: str) -> Decision | None:
        row = self._db.execute(
            "SELECT * FROM approvals WHERE request_id = ?", (request_id,)
        ).fetchone()
        return None if row is None else Decision(**dict(row))

    def events(self, request_id: str) -> tuple[AuditEvent, ...]:
        """The verified trail; raises AuditChainError if any stored link is wrong."""
        return self._trail(request_id)

    def _trail(self, request_id: str) -> tuple[AuditEvent, ...]:
        rows = self._db.execute(
            "SELECT seq, at, kind, data_json, prev, digest FROM audit_log "
            "WHERE request_id = ? ORDER BY seq",
            (request_id,),
        ).fetchall()
        return load_events(
            [
                {
                    "seq": r["seq"],
                    "at": r["at"],
                    "kind": r["kind"],
                    "data": json.loads(r["data_json"]),
                    "prev": r["prev"],
                    "digest": r["digest"],
                }
                for r in rows
            ]
        )

    def request_ids(self) -> list[str]:
        return [r[0] for r in self._db.execute("SELECT request_id FROM cases ORDER BY created_at")]
