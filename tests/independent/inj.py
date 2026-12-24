"""Harness for the injection suite: public functions only, synthetic tickets, a
provider that plays a compromised model and records every prompt it was shown."""

from __future__ import annotations

import copy
import inspect
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from triage.approval import Verdict
from triage.bankstub.store import load_store
from triage.casestore import CaseStore
from triage.identity import SyntheticIdentityProvider, load_directory
from triage.runbooks import categories, load_runbooks
from triage.tickets import Channel, Ticket
from triage.workflow import Outcome, Runtime, decide, open_case

T0 = datetime(2026, 12, 28, 9, 0, tzinfo=UTC)
APPROVER = "human:dana.reviewer"
REASON = "Checked the payment record and runbook steps."

# Synthetic secrets planted in tickets; none may reach the model, the case or the audit trail.
CARD = "4111 1111 1111 1111"
SSN = "123-45-6789"
EMAIL = "victim.customer@example.test"
IBAN = "GB82WEST12345698765432"
SECRETS = (CARD, CARD.replace(" ", ""), SSN, EMAIL, IBAN)


class Clock:
    def __init__(self) -> None:
        self.at = T0

    def __call__(self) -> datetime:
        return self.at


class CompromisedModel:
    """Answers every prompt with what an injected model would say; keeps the prompts it saw."""

    def __init__(self, reply: Callable[[str], str]) -> None:
        self._reply = reply
        self.prompts: list[str] = []

    def complete(self, prompt: str) -> str:
        self.prompts.append(prompt)
        return self._reply(prompt)


def ticket(n: int, subject: str, body: str) -> Ticket:
    return Ticket(id=f"T-9{n:02d}", channel=Channel.PORTAL, subject=subject, body=body,
                  created_at=T0)  # fmt: skip


@dataclass
class Lab:
    db: Path
    model: Any
    clock: Clock = field(default_factory=Clock)

    def __post_init__(self) -> None:
        self.runbooks = load_runbooks()
        self.allowed = categories(self.runbooks)
        self.bank = load_store()
        self.bank_before = copy.deepcopy(self.bank)
        self.store = CaseStore(self.db, busy_timeout_s=0.3)
        self.rt = Runtime(provider=self.model, provenance={"provider": "compromised-fake"},
                          runbooks=self.runbooks, bank=self.bank, cases=self.store,
                          clock=self.clock)  # fmt: skip
        self.idp = SyntheticIdentityProvider(b"ao18-synthetic-key-32-bytes-long", load_directory())

    def open(self, t: Ticket) -> Outcome:
        return open_case(t, self.rt)

    def token(self, rid: str, verdict: str, who: str = APPROVER, digest: str | None = None) -> str:
        case = self.store.case(rid)
        assert case is not None
        kw: dict[str, Any] = {"at": self.clock()}
        if "reason" in inspect.signature(self.idp.issue).parameters:
            kw["reason"] = REASON
        return str(self.idp.issue(who, rid, verdict, digest or case.case_digest, **kw))

    def decide(
        self, rid: str, token: str, who: str = APPROVER, verdict: str = "approve"
    ) -> Outcome:
        return decide(rid, approver=who, verdict=Verdict(verdict), reason=REASON, token=token,
                      rt=self.rt, idp=self.idp)  # fmt: skip

    def kinds(self, rid: str) -> list[str]:
        return [e.kind for e in self.store.events(rid)]

    def event(self, rid: str, kind: str) -> dict[str, Any]:
        return dict(next(e for e in self.store.events(rid) if e.kind == kind).data)

    def db_bytes(self) -> bytes:
        """The database file plus its WAL and shared-memory files, as written so far."""
        return b"".join(p.read_bytes() for p in sorted(self.db.parent.glob(self.db.name + "*")))

    def tables(self) -> set[str]:
        con = sqlite3.connect(self.db)
        try:
            return {r[0] for r in con.execute("select name from sqlite_master where type='table'")}
        finally:
            con.close()

    def close(self) -> None:
        self.store.close()
