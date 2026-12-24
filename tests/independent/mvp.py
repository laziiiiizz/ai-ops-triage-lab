"""Builds an MVP runtime from public modules only: recorded model replies, synthetic
reviewers, a controllable clock. Tolerates the R6 token change (issue takes reason= or not)."""

from __future__ import annotations

import inspect
import json
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from triage.approval import Verdict
from triage.bankstub.store import load_store
from triage.casestore import CaseStore
from triage.identity import SyntheticIdentityProvider, load_directory
from triage.prompting import build_prompt
from triage.provider import FakeProvider
from triage.runbooks import DATA_DIR, categories, load_runbooks
from triage.splits import load_manifest, split_tickets
from triage.tickets import load_tickets
from triage.workflow import Outcome, Runtime, decide, open_case

T0 = datetime(2026, 12, 28, 9, 0, tzinfo=UTC)
APPROVER, OTHER = "human:dana.reviewer", "human:sam.lead"
EXECUTOR = "service:executor"
REASON = "Checked the payment record and runbook steps."
TIER1_TICKET = "T-005"  # dev split only; never the held-out split


class Clock:
    def __init__(self, at: datetime = T0) -> None:
        self.at = at

    def __call__(self) -> datetime:
        return self.at

    def advance(self, delta: timedelta) -> None:
        self.at += delta


@dataclass
class Mvp:
    db: Path
    clock: Clock = field(default_factory=Clock)

    def __post_init__(self) -> None:
        runbooks = load_runbooks()
        allowed = categories(runbooks)
        tickets = load_tickets(allowed_categories=allowed).tickets
        self.ticket = next(
            t for t in split_tickets(tickets, load_manifest(), "dev") if t.id == TIER1_TICKET
        )
        recordings = json.loads((DATA_DIR / "demo_recordings.json").read_text(encoding="utf-8"))
        self.store = CaseStore(self.db, busy_timeout_s=0.3)
        self.rt = Runtime(
            provider=FakeProvider({build_prompt(self.ticket, allowed): recordings[TIER1_TICKET]}),
            provenance={"provider": "fake"},
            runbooks=runbooks,
            bank=load_store(),
            cases=self.store,
            clock=self.clock,
        )
        self.idp = SyntheticIdentityProvider(b"acceptance-synthetic-key-32bytes", load_directory())

    def open(self) -> Outcome:
        return open_case(self.ticket, self.rt)

    def token(self, rid: str, verdict: str, who: str = APPROVER, reason: str = REASON) -> str:
        case = self.store.case(rid)
        assert case is not None
        kw: dict[str, Any] = {"at": self.clock()}
        if "reason" in inspect.signature(self.idp.issue).parameters:
            kw["reason"] = reason
        return str(self.idp.issue(who, rid, verdict, case.case_digest, **kw))

    def decide(
        self, rid: str, verdict: str = "approve", token: str | None = None, who: str = APPROVER
    ) -> Outcome:
        tok = token if token is not None else self.token(rid, verdict, who)
        return decide(rid, approver=who, verdict=Verdict(verdict), reason=REASON, token=tok,
                      rt=self.rt, idp=self.idp)  # fmt: skip

    def chain(self, rid: str) -> list[str]:
        """Verified audit trail kinds; raises AuditChainError if any link is broken."""
        return [e.kind for e in self.store.events(rid)]

    def close(self) -> None:
        self.store.close()
