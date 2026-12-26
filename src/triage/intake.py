"""Authenticated alert intake: HMAC-signed webhook, freshness window, single-use nonce, idempotency.

The sender signs ``f"{timestamp}.{nonce}.".encode() + body`` with HMAC-SHA256 and sends
``X-Timestamp``, ``X-Nonce`` and ``X-Signature: sha256=<hex>``. A sender that cannot sign
bodies itself needs a small signing adapter beside it; that adapter is the trust boundary.
"""

import hashlib
import hmac
import json
import re
import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple

MAX_BODY = 64 * 1024
WINDOW_S = 300
MIN_KEY_BYTES = 32
MAX_NAME = 200
_NONCE = re.compile(r"[A-Za-z0-9_-]{16,64}")
_TIMESTAMP = re.compile(r"[0-9]{1,12}")
_SIGNATURE = re.compile(r"sha256=([0-9a-f]{64})")
_SCHEMA = """
CREATE TABLE IF NOT EXISTS intake_nonces (nonce TEXT PRIMARY KEY, ts INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS intake_alerts (
    alert_key TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, starts_at TEXT NOT NULL,
    received_at INTEGER NOT NULL, name TEXT NOT NULL DEFAULT ''
);
"""


@dataclass(frozen=True)
class IntakeResult:
    code: str
    status: int
    new: tuple[str, ...] = ()
    duplicate: tuple[str, ...] = ()
    resolved: tuple[str, ...] = ()


class StoredAlert(NamedTuple):
    name: str
    starts_at: str
    received_at: int


class _Alert(NamedTuple):
    fingerprint: str
    starts_at: str
    status: str
    name: str


def _refused(code: str, status: int) -> IntakeResult:
    return IntakeResult(code, status)


def _connect(path: Path | str, busy_timeout_s: float = 5.0) -> sqlite3.Connection:
    db = sqlite3.connect(str(path), timeout=busy_timeout_s, isolation_level=None)
    db.executescript(_SCHEMA)
    if not _has_name(db):
        db.execute("BEGIN IMMEDIATE")
        # Another process may have added it during the wait
        if not _has_name(db):
            db.execute("ALTER TABLE intake_alerts ADD COLUMN name TEXT NOT NULL DEFAULT ''")
        db.execute("COMMIT")
    return db


def _has_name(db: sqlite3.Connection) -> bool:
    return any(row[1] == "name" for row in db.execute("PRAGMA table_info(intake_alerts)"))


def recent_alerts(path: Path | str, limit: int = 50) -> list[StoredAlert]:
    """The newest stored alerts first."""
    db = _connect(path)
    try:
        rows = db.execute(
            "SELECT name, starts_at, received_at FROM intake_alerts "
            "ORDER BY received_at DESC, rowid DESC LIMIT ?",
            (limit,),
        ).fetchall()
    finally:
        db.close()
    return [StoredAlert(*row) for row in rows]


class AlertIntake:
    """One SQLite connection; nonce and alert keys are primary keys, so races resolve in the DB."""

    def __init__(self, path: Path | str, key: bytes, busy_timeout_s: float = 5.0) -> None:
        if len(key) < MIN_KEY_BYTES:
            raise ValueError(f"intake key must be at least {MIN_KEY_BYTES} bytes")
        self._key = key
        self._db = _connect(path, busy_timeout_s)

    def close(self) -> None:
        self._db.close()

    def receive(self, headers: Mapping[str, str], body: bytes, *, now: int) -> IntakeResult:
        if len(body) > MAX_BODY:
            return _refused("too_large", 413)
        ts_raw, nonce = headers.get("x-timestamp", ""), headers.get("x-nonce", "")
        if not _TIMESTAMP.fullmatch(ts_raw) or not _NONCE.fullmatch(nonce):
            return _refused("bad_headers", 400)
        ts = int(ts_raw)
        if abs(now - ts) > WINDOW_S:
            return _refused("stale", 401)
        if not self._signed(headers.get("x-signature", ""), ts_raw, nonce, body):
            return _refused("bad_signature", 401)
        alerts = _alerts(body)
        if alerts is None:
            return _refused("bad_payload", 400)
        return self._store(nonce, ts, now, alerts)

    def _signed(self, header: str, ts_raw: str, nonce: str, body: bytes) -> bool:
        match = _SIGNATURE.fullmatch(header)
        if match is None:
            return False
        expected = hmac.new(self._key, f"{ts_raw}.{nonce}.".encode() + body, hashlib.sha256)
        return hmac.compare_digest(expected.hexdigest(), match.group(1))

    def _store(self, nonce: str, ts: int, now: int, alerts: list[_Alert]) -> IntakeResult:
        new: list[str] = []
        duplicate: list[str] = []
        resolved: list[str] = []
        self._db.execute("BEGIN IMMEDIATE")
        try:
            # Nonces older than the window can never be accepted again, so they need not be kept
            self._db.execute("DELETE FROM intake_nonces WHERE ts < ?", (now - 2 * WINDOW_S,))
            fresh = self._db.execute(
                "INSERT OR IGNORE INTO intake_nonces (nonce, ts) VALUES (?, ?)", (nonce, ts)
            ).rowcount
            if fresh == 0:
                self._db.execute("ROLLBACK")
                return _refused("replayed", 409)
            for fingerprint, starts_at, status, name in alerts:
                # Not stored: a resolve that arrives first must not hide the alert itself
                if status == "resolved":
                    resolved.append(fingerprint)
                    continue
                key = hashlib.sha256(f"{fingerprint}\n{starts_at}".encode()).hexdigest()
                added = self._db.execute(
                    "INSERT OR IGNORE INTO intake_alerts VALUES (?, ?, ?, ?, ?)",
                    (key, fingerprint, starts_at, now, name),
                ).rowcount
                (new if added else duplicate).append(fingerprint)
            self._db.execute("COMMIT")
        except BaseException:
            if self._db.in_transaction:
                self._db.execute("ROLLBACK")
            raise
        return IntakeResult("accepted", 202, tuple(new), tuple(duplicate), tuple(resolved))


def _name(alert: dict[str, object]) -> str:
    labels = alert.get("labels")
    name = labels.get("alertname") if isinstance(labels, dict) else None
    if not isinstance(name, str):
        return ""
    return name[:MAX_NAME].encode("utf-8", "replace").decode()


def _is_text(value: str) -> bool:
    # JSON can carry half of a surrogate pair, which SQLite cannot store
    try:
        value.encode()
    except UnicodeEncodeError:
        return False
    return True


def _alerts(body: bytes) -> list[_Alert] | None:
    """The alerts of an Alertmanager v4 payload; None if any part is malformed."""
    try:
        payload = json.loads(body)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict) or not isinstance(payload.get("alerts"), list):
        return None
    out: list[_Alert] = []
    for alert in payload["alerts"]:
        if not isinstance(alert, dict):
            return None
        fingerprint, starts_at = alert.get("fingerprint"), alert.get("startsAt")
        status = alert.get("status")
        if not (isinstance(fingerprint, str) and fingerprint and isinstance(starts_at, str)):
            return None
        if not (_is_text(fingerprint) and _is_text(starts_at)):
            return None
        if status not in ("firing", "resolved"):
            return None
        out.append(_Alert(fingerprint, starts_at, status, _name(alert)))
    return out
