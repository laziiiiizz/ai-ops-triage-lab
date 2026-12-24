"""Server-side sessions for the web queue (ADR 0005).

The cookie holds a random 256-bit id; the database keeps only its SHA-256, so a copy of the
database holds no usable session. Sessions end after 15 idle minutes or 8 hours in total.
"""

import hashlib
import secrets
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

IDLE_TIMEOUT = timedelta(minutes=15)
ABSOLUTE_TIMEOUT = timedelta(hours=8)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS web_sessions (
    id_sha256 TEXT PRIMARY KEY,
    principal TEXT NOT NULL,
    created_at TEXT NOT NULL,
    last_seen TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS web_login_tokens_used (
    token_sha256 TEXT PRIMARY KEY,
    used_at TEXT NOT NULL
);
"""


def _sha256(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


class SessionStore:
    def __init__(self, path: Path) -> None:
        self._db = sqlite3.connect(path, isolation_level=None, timeout=5)
        self._db.executescript(_SCHEMA)

    def close(self) -> None:
        self._db.close()

    def spend_login_token(self, token: str, at: datetime) -> bool:
        """True the first time a token is spent; the primary key makes a second use fail."""
        try:
            self._db.execute(
                "INSERT INTO web_login_tokens_used VALUES (?, ?)", (_sha256(token), at.isoformat())
            )
        except sqlite3.IntegrityError:
            return False
        return True

    def create(self, principal: str, at: datetime) -> str:
        raw = secrets.token_urlsafe(32)
        self._db.execute(
            "INSERT INTO web_sessions VALUES (?, ?, ?, ?)",
            (_sha256(raw), principal, at.isoformat(), at.isoformat()),
        )
        return raw

    def principal(self, raw: str, at: datetime) -> str | None:
        """The signed-in principal, refreshing the idle timer; None if unknown or expired."""
        key = _sha256(raw)
        row = self._db.execute(
            "SELECT principal, created_at, last_seen FROM web_sessions WHERE id_sha256 = ?", (key,)
        ).fetchone()
        if row is None:
            return None
        created, seen = datetime.fromisoformat(row[1]), datetime.fromisoformat(row[2])
        if at - seen > IDLE_TIMEOUT or at - created > ABSOLUTE_TIMEOUT:
            self._db.execute("DELETE FROM web_sessions WHERE id_sha256 = ?", (key,))
            return None
        self._db.execute(
            "UPDATE web_sessions SET last_seen = ? WHERE id_sha256 = ?", (at.isoformat(), key)
        )
        return str(row[0])

    def revoke(self, raw: str) -> None:
        self._db.execute("DELETE FROM web_sessions WHERE id_sha256 = ?", (_sha256(raw),))
