"""What a reviewer sees on the queue and case pages."""

import json
import re
import secrets
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from triage.casestore import CaseStore
from triage.catalog import openable_ticket, openable_tickets
from triage.execution import ExecState
from triage.identity import SyntheticIdentityProvider, load_directory
from triage.prompting import build_prompt
from triage.provider import FakeProvider
from triage.runbooks import DATA_DIR, categories, load_runbooks
from triage.web import view
from triage.web.app import create_app

IDP = SyntheticIdentityProvider(secrets.token_bytes(32), load_directory())
LEE, DANA, SAM = "human:lee.analyst", "human:dana.reviewer", "human:sam.lead"
REASON = "Checked the payment record against the runbook steps."
CSRF = re.compile(r'name="csrf" value="([^"]+)"')
RUN = "Run simulated execution"


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 12, 26, 19, 5, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now


class Site:
    """One app and database, with a signed-in client per person."""

    def __init__(self, db: Path, replies: dict[str, str]) -> None:
        self.db, self.clock = db, Clock()
        allowed = categories(load_runbooks())
        provider = FakeProvider(
            {build_prompt(openable_ticket(t), allowed): r for t, r in replies.items()}
        )
        self.app = create_app(db, provider, {"provider": "fake"}, IDP, clock=self.clock)

    def sign_in(self, who: str) -> TestClient:
        client = TestClient(self.app, base_url="http://127.0.0.1")
        token = IDP.issue_login(who, at=self.clock())
        form = {"csrf": csrf(client, "/login"), "principal": who, "token": token}
        assert client.post("/login", data=form, follow_redirects=False).status_code == 303
        return client

    def decide(self, client: TestClient, who: str, rid: str, verdict: str) -> None:
        store = CaseStore(self.db)
        case = store.case(rid)
        store.close()
        assert case is not None
        token = IDP.issue(who, rid, verdict, case.case_digest, at=self.clock(), reason=REASON)
        form = {"csrf": csrf(client), "verdict": verdict, "reason": REASON, "token": token}
        assert "refused" not in client.post(f"/cases/{rid}/decision", data=form).text


def csrf(client: TestClient, path: str = "/") -> str:
    found = CSRF.search(client.get(path).text)
    assert found is not None
    return found.group(1)


def open_ticket(client: TestClient, ticket: str) -> str:
    form = {"csrf": csrf(client), "ticket_id": ticket}
    resp = client.post("/cases", data=form, follow_redirects=False)
    return str(resp.headers["location"]).rsplit("/", 1)[-1]


@pytest.fixture
def site(tmp_path: Path) -> Site:
    replies = json.loads((DATA_DIR / "demo_recordings.json").read_text(encoding="utf-8"))
    return Site(tmp_path / "web.db", {t: r for t, r in replies.items() if t.startswith("T-9")})


def test_the_case_page_shows_what_is_being_approved(site: Site) -> None:
    lee = site.sign_in(LEE)
    page = lee.get(f"/cases/{open_ticket(lee, 'T-901')}").text
    assert openable_ticket("T-901").subject in page
    assert "Payment not received" in page
    assert "Trace request" in page
    assert "RB-05" in page and "never arrived" in page
    assert "PMT-7450: SENT" in page


def test_personal_data_in_the_ticket_is_masked(site: Site) -> None:
    lee = site.sign_in(LEE)
    page = lee.get(f"/cases/{open_ticket(lee, 'T-901')}").text
    assert "[REDACTED:ACCOUNT]" in page and "[REDACTED:PHONE]" in page
    raw = openable_ticket("T-901").body
    assert not [n for n in re.findall(r"\d[\d -]{5,}\d", raw) if n in page and "PMT" not in n]


@pytest.mark.parametrize(
    ("ticket", "why"),
    [
        ("T-901", "Someone other than the person who opened it has to approve it."),
        ("T-903", "This kind of request is always handled by a person."),
        ("T-904", "The category and the best-matching runbook do not agree."),
        ("T-001", "The model gave no usable answer"),
    ],
)
def test_the_page_says_why_a_person_is_needed(site: Site, ticket: str, why: str) -> None:
    lee = site.sign_in(LEE)
    assert why in lee.get(f"/cases/{open_ticket(lee, ticket)}").text


def test_the_status_follows_the_run(site: Site) -> None:
    lee, dana, sam = site.sign_in(LEE), site.sign_in(DANA), site.sign_in(SAM)
    rid = open_ticket(lee, "T-901")
    assert "Waiting for approval" in lee.get("/").text
    site.decide(dana, DANA, rid, "approve")
    for path in ("/", f"/cases/{rid}"):
        assert "Approved, not run yet" in lee.get(path).text
    sam.post(f"/cases/{rid}/execute", data={"csrf": csrf(sam)})
    for path in ("/", f"/cases/{rid}"):
        page = lee.get(path).text
        assert "Done (simulated)" in page and "not run yet" not in page


@pytest.mark.parametrize("state", [s for s in ExecState if s is not ExecState.SUCCEEDED])
def test_only_a_finished_run_reads_as_done(state: ExecState) -> None:
    assert "Done" not in view.status_text("authorization_recorded", 1, False, state, False)


def test_whoever_opened_the_case_is_told_someone_else_decides(site: Site) -> None:
    sam, dana = site.sign_in(SAM), site.sign_in(DANA)
    rid = open_ticket(sam, "T-901")
    page = sam.get(f"/cases/{rid}").text
    assert "You opened this case" in page and 'name="verdict"' not in page
    assert 'name="verdict"' in dana.get(f"/cases/{rid}").text


def test_an_overdue_case_offers_no_decision(site: Site) -> None:
    rid = open_ticket(site.sign_in(LEE), "T-901")
    site.clock.now += timedelta(hours=25)
    page = site.sign_in(DANA).get(f"/cases/{rid}").text
    assert "Overdue" in page and 'name="verdict"' not in page


def test_only_an_approved_case_offers_a_run_and_not_to_its_approver(site: Site) -> None:
    lee, dana, sam = site.sign_in(LEE), site.sign_in(DANA), site.sign_in(SAM)
    rejected = open_ticket(lee, "T-901")
    site.decide(dana, DANA, rejected, "reject")
    assert RUN not in sam.get(f"/cases/{rejected}").text
    approved = open_ticket(lee, "T-901")
    site.decide(dana, DANA, approved, "approve")
    assert RUN in sam.get(f"/cases/{approved}").text
    page = dana.get(f"/cases/{approved}").text
    assert RUN not in page and "You approved this case" in page


def test_a_decided_case_no_longer_asks_for_a_decision(site: Site) -> None:
    lee, dana = site.sign_in(LEE), site.sign_in(DANA)
    rid = open_ticket(lee, "T-901")
    assert "27 Dec 2026" in lee.get("/").text
    site.decide(dana, DANA, rid, "approve")
    page = lee.get(f"/cases/{rid}").text
    assert "has to approve it" not in page and "decide before" not in page
    assert "27 Dec 2026" not in lee.get("/").text


def test_a_ticket_that_changed_after_triage_is_not_shown(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    lee = site.sign_in(LEE)
    rid = open_ticket(lee, "T-901")
    source, ticket = openable_tickets()["T-901"]
    edited = ticket.model_copy(update={"body": "Edited after triage"})
    monkeypatch.setattr("triage.web.app.openable_tickets", lambda: {"T-901": (source, edited)})
    page = lee.get(f"/cases/{rid}").text
    assert "Edited after triage" not in page
    assert "The ticket has changed since this case was opened" in page


def test_a_damaged_log_is_reported_and_the_queue_still_opens(site: Site) -> None:
    lee, dana = site.sign_in(LEE), site.sign_in(DANA)
    rid, other = open_ticket(lee, "T-901"), open_ticket(lee, "T-903")
    with sqlite3.connect(site.db) as conn:
        names = conn.execute("SELECT name FROM sqlite_master WHERE type = 'trigger'").fetchall()
        for (name,) in names:
            conn.execute(f'DROP TRIGGER "{name}"')
        changed = conn.execute(
            "UPDATE audit_log SET data_json = replace(data_json, 'trace_request', 'recall_request')"
            " WHERE request_id = ?",
            (rid,),
        )
        assert changed.rowcount
    page = dana.get(f"/cases/{rid}").text
    assert "CHAIN BROKEN" in page
    assert 'name="verdict"' not in page and "Trace request" not in page
    queue = dana.get("/")
    assert queue.status_code == 200
    assert "Log damaged" in queue.text and other in queue.text
    assert "A case log is damaged" in dana.get("/status").text
    assert dana.get("/health").json()["chains_ok"] is False


def test_model_text_cannot_add_html(tmp_path: Path) -> None:
    reply = {"category": "missed_cutoff", "priority": "low", "confidence": 0.9,
             "summary": "<script>alert(1)</script>"}  # fmt: skip
    lee = Site(tmp_path / "web.db", {"T-902": json.dumps(reply)}).sign_in(LEE)
    page = lee.get(f"/cases/{open_ticket(lee, 'T-902')}").text
    assert "<script>" not in page and "&lt;script&gt;alert(1)" in page


def test_the_queue_shows_the_subject_and_a_readable_time(site: Site) -> None:
    lee = site.sign_in(LEE)
    open_ticket(lee, "T-901")
    rows = lee.get("/").text.split("<table", 1)[1]
    assert openable_ticket("T-901").subject in rows
    assert "27 Dec 2026, 19:05 UTC" in rows


def test_the_stylesheet_is_public_and_no_page_needs_inline_styles(site: Site) -> None:
    anonymous = TestClient(site.app, base_url="http://127.0.0.1")
    css = anonymous.get("/style.css", follow_redirects=False)
    assert css.status_code == 200 and css.headers["content-type"].startswith("text/css")
    lee = site.sign_in(LEE)
    pages = [anonymous.get("/login"), lee.get("/"), lee.get(f"/cases/{open_ticket(lee, 'T-901')}")]
    for page in pages:
        assert 'href="/style.css"' in page.text
        assert " style=" not in page.text and "<style" not in page.text


@pytest.mark.parametrize(
    ("name", "shown"),
    [
        ("ach_return", "ACH return"),
        ("vpn_connection", "VPN connection"),
        ("mfa_device_change", "MFA device change"),
    ],
)
def test_names_read_like_words(name: str, shown: str) -> None:
    assert view.words(name) == shown


def test_opening_a_ticket_twice_says_who_has_it(site: Site) -> None:
    lee, dana, sam = site.sign_in(LEE), site.sign_in(DANA), site.sign_in(SAM)

    def repeat(client: TestClient) -> str:
        form = {"csrf": csrf(client), "ticket_id": "T-901"}
        return str(client.post("/cases", data=form).text)

    first = repeat(lee)
    assert "No new case was made" not in first
    rid = open_ticket(lee, "T-901").split("?")[0]
    assert f"{LEE} already opened this ticket" in repeat(dana)
    assert "You already opened this ticket" in repeat(lee)
    site.decide(dana, DANA, rid, "approve")
    page = repeat(sam)
    assert f"{LEE} already opened this ticket" in page and f"{DANA} approved it" in page
    sam.post(f"/cases/{rid}/execute", data={"csrf": csrf(sam)})
    assert "It is done, so there is nothing left to run" in repeat(dana)
    assert dana.get("/").text.count("T-901</a>") == 1
    assert "No new case was made" not in dana.get(f"/cases/{rid}").text


def test_a_refused_open_is_explained(site: Site, monkeypatch: pytest.MonkeyPatch) -> None:
    lee = site.sign_in(LEE)
    open_ticket(lee, "T-901")
    ticket = openable_ticket("T-901")
    changed = ticket.model_copy(update={"body": ticket.body + " Please hurry."})
    monkeypatch.setattr("triage.web.app.openable_ticket", lambda _: changed)
    resp = lee.post("/cases", data={"csrf": csrf(lee), "ticket_id": "T-901"})
    assert "text changed after its case was opened" in resp.text


def test_the_notice_follows_a_rejection(site: Site) -> None:
    lee, dana = site.sign_in(LEE), site.sign_in(DANA)
    rid = open_ticket(lee, "T-901")
    assert open_ticket(lee, "T-901") == f"{rid}?repeat=1"
    site.decide(dana, DANA, rid, "reject")
    page = lee.get(f"/cases/{rid}?repeat=1").text
    assert f"{DANA} rejected it" in page and "approved it" not in page
    assert open_ticket(lee, "T-901") != rid


def test_a_ticket_with_a_damaged_log_is_refused(site: Site) -> None:
    lee = site.sign_in(LEE)
    open_ticket(lee, "T-901")
    db = sqlite3.connect(site.db)
    db.execute("DROP TRIGGER audit_log_no_update")
    db.execute("UPDATE audit_log SET data_json = '{}' WHERE seq = 0")
    db.commit()
    db.close()
    resp = lee.post("/cases", data={"csrf": csrf(lee), "ticket_id": "T-901"})
    assert resp.status_code == 200 and "its log is damaged" in resp.text
