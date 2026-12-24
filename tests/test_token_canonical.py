"""Independent regressions for canonical signed-token encoding (synthetic only)."""

import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path

from triage.identity import SyntheticIdentityProvider
from triage.web.session import SessionStore

NOW = datetime(2026, 12, 23, 12, tzinfo=UTC)
WHO = "human:synthetic.reviewer"


class CanonicalTokenTests(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.idp = SyntheticIdentityProvider(b"x" * 32, {WHO: frozenset({"ops.l2"})})
        self.store = SessionStore(Path(self.directory.name) / "test.db")
        self.addCleanup(self.store.close)

    def sign_in(self, token: str) -> bool:
        # The same short-circuit validation and spend sequence as web/app.py.
        return self.idp.verify_login(token, WHO, at=NOW) and self.store.spend_login_token(
            token, NOW
        )

    def test_exact_token_cannot_be_spent_twice(self) -> None:
        token = self.idp.issue_login(WHO, at=NOW)
        self.assertTrue(self.sign_in(token))
        self.assertFalse(self.sign_in(token))

    def test_equivalent_expiry_encoding_cannot_replay_spent_login(self) -> None:
        token = self.idp.issue_login(WHO, at=NOW)
        self.assertTrue(self.sign_in(token))
        for padding in ("0", "00"):
            with self.subTest(padding=padding):
                self.assertFalse(self.sign_in(padding + token))

    def test_alternate_encoding_rejected_even_before_first_spend(self) -> None:
        token = self.idp.issue_login(WHO, at=NOW)
        self.assertFalse(self.sign_in("0" + token))
        self.assertTrue(self.sign_in(token))

    def test_review_tokens_use_same_canonical_expiry(self) -> None:
        args = (WHO, "synthetic-case", "approve", "a" * 64)
        token = self.idp.issue(*args, reason="Synthetic approval", at=NOW)
        self.assertTrue(self.idp.verify(token, *args, reason="Synthetic approval", at=NOW))
        self.assertFalse(self.idp.verify("0" + token, *args, reason="Synthetic approval", at=NOW))

    def test_separately_issued_tokens_still_work_once(self) -> None:
        for _ in range(2):
            token = self.idp.issue_login(WHO, at=NOW)
            self.assertTrue(self.sign_in(token))
            self.assertFalse(self.sign_in(token))
