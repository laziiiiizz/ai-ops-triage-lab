"""Runs left unfinished by a stopped app: shown on the queue, repaired once by the lead."""

import secrets
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from triage.casestore import CaseStore
from triage.execution import AUTHORIZATION_WINDOW, LEASE, ExecState, ExecutionLedger
from triage.identity import SyntheticIdentityProvider, load_directory
from triage.web.__main__ import build_provider
from triage.web.app import EXECUTOR, create_app

IDP = SyntheticIdentityProvider(secrets.token_bytes(32), load_directory())
LEE, DANA, SAM, RITA = (
    "human:lee.analyst",
    "human:dana.reviewer",
    "human:sam.lead",
    "human:rita.recovery",
)
REASON = "Checked the payment record against the runbook steps."
PAST_LEASE = LEASE + timedelta(seconds=1)


class Site:
    def __init__(self, db: Path) -> None:
        self.db, self.now = db, datetime(2026, 12, 26, 19, 5, tzinfo=UTC)
        self.app = create_app(db, build_provider(None)[0], {}, IDP, clock=lambda: self.now)
        lee, dana = self.client(LEE), self.client(DANA)
        made = lee.post("/cases", data={"csrf": lee.cookies["csrf"], "ticket_id": "T-901"})
        self.rid = str(made.url).rsplit("/", 1)[-1]
        store = CaseStore(db)
        case = store.case(self.rid)
        store.close()
        assert case is not None
        self.digest = case.case_digest
        token = IDP.issue(DANA, self.rid, "approve", self.digest, at=self.now, reason=REASON)
        form = {"csrf": dana.cookies["csrf"], "verdict": "approve", "reason": REASON}
        dana.post(f"/cases/{self.rid}/decision", data=form | {"token": token})

    def client(self, who: str) -> TestClient:
        client = TestClient(self.app, base_url="http://127.0.0.1")
        client.get("/login")
        token = IDP.issue_login(who, at=self.now)
        form = {"csrf": client.cookies["csrf"], "principal": who, "token": token}
        assert client.post("/login", data=form).status_code == 200
        return client

    def stop_mid_run(self, stage: str) -> None:
        """Leave the ledger as a process killed at this stage would."""
        ledger = ExecutionLedger(self.db)
        try:
            ledger.consume(self.rid, params_sha256=self.digest, executor=EXECUTOR, at=self.now)
            if stage == "pending":
                return
            key = ledger.start(self.rid, executor=EXECUTOR, at=self.now)
            if stage == "after effect":
                ledger.apply_effect(key, ledger.action(self.rid), self.now)
            if stage == "unknown":
                ledger.recover_stale(self.now + PAST_LEASE)
        finally:
            ledger.close()

    def repair(self, who: str = SAM) -> str:
        client = self.client(who)
        return str(client.post("/repair", data={"csrf": client.cookies["csrf"]}).text)

    def state(self) -> ExecState | None:
        ledger = ExecutionLedger(self.db)
        try:
            return ledger.state(self.rid)
        finally:
            ledger.close()

    def effects(self) -> int:
        db = sqlite3.connect(self.db)
        try:
            return int(db.execute("SELECT count(*) FROM sim_effects").fetchone()[0])
        finally:
            db.close()


@pytest.fixture
def site(tmp_path: Path) -> Site:
    return Site(tmp_path / "web.db")


@pytest.mark.parametrize(
    ("stage", "wait", "end", "effects"),
    [
        ("before effect", PAST_LEASE, ExecState.FAILED, 0),
        ("after effect", PAST_LEASE, ExecState.SUCCEEDED, 1),
        ("unknown", PAST_LEASE, ExecState.FAILED, 0),
        ("pending", AUTHORIZATION_WINDOW + timedelta(seconds=1), ExecState.FAILED, 0),
    ],
)
def test_the_lead_repairs_a_stopped_run(
    site: Site, stage: str, wait: timedelta, end: ExecState, effects: int
) -> None:
    site.stop_mid_run(stage)
    site.now += wait
    assert "Run stopped, needs repair" in site.client(LEE).get("/").text
    assert "Checked 1 stopped run" in site.repair()
    assert (site.state(), site.effects()) == (end, effects)
    page = site.client(LEE).get(f"/cases/{site.rid}").text
    assert "recovery" in page and SAM in page and "chain verified" in page
    assert "needs repair" not in page
    assert "Nothing needed repair" in site.repair()
    assert site.effects() == effects


def test_a_run_still_in_its_lease_is_left_alone(site: Site) -> None:
    site.stop_mid_run("before effect")
    site.now += LEASE
    assert "needs repair" not in site.client(SAM).get("/").text
    page = site.repair()
    assert "Nothing needed repair" in page and "after 5 minutes" in page
    assert site.state() is ExecState.IN_PROGRESS


@pytest.mark.parametrize("who", [LEE, DANA, RITA])
def test_only_the_lead_may_repair(site: Site, who: str) -> None:
    site.stop_mid_run("before effect")
    site.now += PAST_LEASE
    client = site.client(who)
    assert "Repair stopped runs" not in client.get("/").text
    assert client.post("/repair", data={"csrf": client.cookies["csrf"]}).status_code == 403
    assert site.state() is ExecState.IN_PROGRESS


def test_a_damaged_log_does_not_block_the_repair(site: Site) -> None:
    site.stop_mid_run("after effect")
    db = sqlite3.connect(site.db)
    db.execute("DROP TRIGGER audit_log_no_update")
    db.execute("UPDATE audit_log SET data_json = '{}' WHERE seq = 0")
    db.commit()
    db.close()
    site.now += PAST_LEASE
    assert "could not be written to the case log" in site.repair()
    assert site.state() is ExecState.SUCCEEDED
