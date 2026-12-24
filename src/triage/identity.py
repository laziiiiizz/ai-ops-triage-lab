"""Synthetic reviewer identities for MVP testing only.

A reviewer proves who they are with a token bound to one case, one verdict, the case
digest and the reason they gave, so a token holder cannot attach a different reason.
Tokens are HMAC-signed with a synthetic key: anyone holding the key can mint them,
so this is not a production identity system and never authorizes real recovery.
"""

import base64
import hashlib
import hmac
import json
import re
import secrets
from collections.abc import Mapping
from datetime import datetime, timedelta
from pathlib import Path
from types import MappingProxyType

from triage.runbooks import DATA_DIR

REVIEWERS_PATH = DATA_DIR / "synthetic_reviewers.json"
APPROVER_ROLES = frozenset({"ops.l2", "ops.lead"})
MIN_KEY_BYTES = 32
TOKEN_TTL = timedelta(minutes=15)
LOGIN_TTL = timedelta(minutes=10)
NONCE_BYTES = 12
_NONCE = re.compile(r"[A-Za-z0-9_-]{16}")


class IdentityError(ValueError):
    """The identity setup itself is invalid."""


def reason_sha256(reason: str) -> str:
    """The reason as the reviewer gave it, trimmed; redaction happens later, before storage."""
    return hashlib.sha256(reason.strip().encode("utf-8")).hexdigest()


def load_directory(path: Path = REVIEWERS_PATH) -> Mapping[str, frozenset[str]]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not data.get("provenance"):
        raise IdentityError("reviewer directory must state its provenance")
    reviewers = data.get("reviewers")
    if not isinstance(reviewers, dict):
        raise IdentityError("reviewers must map principal to roles")
    return MappingProxyType({p: frozenset(r) for p, r in reviewers.items()})


class SyntheticIdentityProvider:
    def __init__(self, key: bytes, directory: Mapping[str, frozenset[str]]) -> None:
        if len(key) < MIN_KEY_BYTES:
            raise IdentityError(f"key must be at least {MIN_KEY_BYTES} bytes")
        self._key = key
        self._directory = directory

    def roles(self, principal: str) -> frozenset[str] | None:
        return self._directory.get(principal)

    def _mac(
        self, principal: str, request_id: str, verdict: str, case_digest: str, reason: str, exp: int
    ) -> str:
        payload = json.dumps(
            {
                "p": principal,
                "r": request_id,
                "v": verdict,
                "d": case_digest,
                "rs": reason_sha256(reason),
                "e": exp,
                "t": "review.v3",
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        mac = hmac.new(self._key, payload, hashlib.sha256).digest()
        return base64.urlsafe_b64encode(mac).decode("ascii").rstrip("=")

    def issue(
        self,
        principal: str,
        request_id: str,
        verdict: str,
        case_digest: str,
        *,
        reason: str,
        at: datetime,
        ttl: timedelta = TOKEN_TTL,
    ) -> str:
        """Token is '<expiry unix seconds>.<mac>'; the expiry is inside the signed payload."""
        if principal not in self._directory:
            raise IdentityError("unknown principal")
        if not timedelta(0) < ttl <= TOKEN_TTL:
            raise IdentityError("token lifetime must be positive and at most 15 minutes")
        exp = int((at + ttl).timestamp())
        return f"{exp}.{self._mac(principal, request_id, verdict, case_digest, reason, exp)}"

    def verify(
        self,
        token: str,
        principal: str,
        request_id: str,
        verdict: str,
        case_digest: str,
        *,
        reason: str,
        at: datetime,
    ) -> bool:
        if principal not in self._directory:
            return False
        exp = _expiry(token, at, TOKEN_TTL)
        if exp is None:
            return False
        expected = self._mac(principal, request_id, verdict, case_digest, reason, exp)
        return _same(expected, token.partition(".")[2])

    def _login_mac(self, principal: str, exp: int, nonce: str) -> str:
        # Its own payload type, so a login token never passes as a review token or back
        payload = json.dumps(
            {"p": principal, "e": exp, "n": nonce, "t": "login.v2"},
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        mac = hmac.new(self._key, payload, hashlib.sha256).digest()
        return base64.urlsafe_b64encode(mac).decode("ascii").rstrip("=")

    def issue_login(self, principal: str, *, at: datetime, ttl: timedelta = LOGIN_TTL) -> str:
        """Out-of-band sign-in token for the web queue, '<expiry>.<nonce>.<mac>'; usable once."""
        if principal not in self._directory:
            raise IdentityError("unknown principal")
        if not timedelta(0) < ttl <= LOGIN_TTL:
            raise IdentityError("login token lifetime must be positive and at most 10 minutes")
        exp = int((at + ttl).timestamp())
        # Random nonce: two tokens minted in the same second must not be the same single-use token
        nonce = secrets.token_urlsafe(NONCE_BYTES)
        return f"{exp}.{nonce}.{self._login_mac(principal, exp, nonce)}"

    def verify_login(self, token: str, principal: str, *, at: datetime) -> bool:
        if principal not in self._directory:
            return False
        parts = token.split(".")
        if len(parts) != 3 or not _NONCE.fullmatch(parts[1]):
            return False
        exp = _expiry(token, at, LOGIN_TTL)
        return exp is not None and _same(self._login_mac(principal, exp, parts[1]), parts[2])


def _expiry(token: str, at: datetime, ttl: timedelta) -> int | None:
    """The signed expiry, if it is well formed, not passed and not beyond the allowed lifetime."""
    exp_text = token.partition(".")[0]
    if not exp_text.isascii() or not exp_text.isdigit() or len(exp_text) > 12:
        return None
    exp = int(exp_text)
    # The MAC signs the number but spending hashes the wire text, so "0" + token is a new token.
    if exp_text != str(exp):
        return None
    if at.timestamp() > exp or exp - at.timestamp() > ttl.total_seconds():
        return None
    return exp


def _same(expected: str, mac: str) -> bool:
    return hmac.compare_digest(expected.encode("ascii"), mac.encode("ascii", "replace"))
