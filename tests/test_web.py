"""Local approval queue: loopback only, CSRF on every POST, safe headers, server-side checks."""

import json
import re
import secrets
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient

from triage.casestore import CaseStore
from triage.catalog import openable_ticket, runbooks_for
from triage.identity import SyntheticIdentityProvider, load_directory
from triage.prompting import build_prompt
from triage.provider import FakeProvider
from triage.runbooks import DATA_DIR, categories, load_runbooks
from triage.web.app import BODY_LIMIT, check_bind_host, create_app

IDP = SyntheticIdentityProvider(secrets.token_bytes(32), load_directory())
APPROVER = "human:dana.reviewer"
EXECUTOR = "human:sam.lead"
OPENER = "human:lee.analyst"
REASON = "Checked the payment record against the runbook steps."
CSRF = re.compile(r'name="csrf" value="([^"]+)"')


def _provider() -> FakeProvider:
    allowed = categories(load_runbooks())
    replies = json.loads((DATA_DIR / "demo_recordings.json").read_text(encoding="utf-8"))
    return FakeProvider(
        {
            build_prompt(openable_ticket(t), allowed): r
            for t, r in replies.items()
            if t.startswith("T-9")
        }
    )


@pytest.fixture
def db(tmp_path: Path) -> Path:
    return tmp_path / "web.db"


@pytest.fixture
def signed_in(db: Path) -> Callable[[str], TestClient]:
    app = create_app(db, _provider(), {"provider": "fake", "model": "recorded-replies"}, IDP)

    def make(who: str) -> TestClient:
        client = TestClient(app, base_url="http://127.0.0.1")
        token = IDP.issue_login(who, at=datetime.now(UTC))
        form = {"csrf": _csrf(client, "/login"), "principal": who, "token": token}
        assert client.post("/login", data=form, follow_redirects=False).status_code == 303
        return client

    return make


@pytest.fixture
def client(signed_in: Callable[[str], TestClient]) -> TestClient:
    return signed_in(APPROVER)


def _csrf(client: TestClient, path: str = "/") -> str:
    found = CSRF.search(client.get(path).text)
    assert found is not None
    return found.group(1)


def _open(client: TestClient, ticket: str) -> str:
    resp = client.post(
        "/cases", data={"csrf": _csrf(client), "ticket_id": ticket}, follow_redirects=False
    )
    assert resp.status_code == 303
    return str(resp.headers["location"]).rsplit("/", 1)[-1]


def _token(db: Path, rid: str, verdict: str = "approve", reason: str = REASON) -> str:
    store = CaseStore(db)
    case = store.case(rid)
    store.close()
    assert case is not None
    return IDP.issue(APPROVER, rid, verdict, case.case_digest, at=datetime.now(UTC), reason=reason)


def _decide(client: TestClient, rid: str, token: str, verdict: str = "approve") -> str:
    form = {"csrf": _csrf(client, f"/cases/{rid}"), "verdict": verdict, "reason": REASON,
            "token": token}  # fmt: skip
    return str(client.post(f"/cases/{rid}/decision", data=form).text)


def test_pages_render_with_the_synthetic_banner_and_safe_headers(client: TestClient) -> None:
    resp = client.get("/")
    assert resp.status_code == 200
    assert "synthetic data, simulated actions, synthetic identities" in resp.text
    assert resp.headers["content-security-policy"].startswith("default-src 'self'")
    assert resp.headers["x-frame-options"] == "DENY"
    assert resp.headers["x-content-type-options"] == "nosniff"
    assert resp.headers["referrer-policy"] == "no-referrer"
    cookie = resp.headers["set-cookie"].lower()
    assert "samesite=strict" in cookie
    assert "httponly" in cookie


def test_a_foreign_host_is_refused(client: TestClient) -> None:
    assert client.get("/", headers={"host": "attacker.example"}).status_code == 400


@pytest.mark.parametrize("csrf", [None, "wrong"])
def test_post_without_the_matching_csrf_token_is_refused(
    client: TestClient, csrf: str | None
) -> None:
    _csrf(client)  # sets the cookie
    data = {"ticket_id": "T-901"} | ({"csrf": csrf} if csrf else {})
    assert client.post("/cases", data=data).status_code == 403
    assert "No cases yet." in client.get("/").text


def test_oversized_body_is_refused(client: TestClient) -> None:
    data = {"csrf": _csrf(client), "ticket_id": "x" * BODY_LIMIT}
    assert client.post("/cases", data=data).status_code == 413


def test_unknown_ticket_is_refused_and_input_is_never_echoed_raw(client: TestClient) -> None:
    resp = client.post("/cases", data={"csrf": _csrf(client), "ticket_id": "<script>x</script>"})
    assert resp.status_code == 404
    assert "<script>" not in resp.text


def test_approve_then_execute_once_through_the_ui(
    client: TestClient, signed_in: Callable[[str], TestClient], db: Path
) -> None:
    rid = _open(signed_in(OPENER), "T-901")
    page = client.get(f"/cases/{rid}").text
    assert "chain verified" in page
    assert 'value="approve"' in page
    assert "authorized, not executed" in _decide(client, rid, _token(db, rid))
    lead = signed_in(EXECUTOR)
    run = {"csrf": _csrf(lead, f"/cases/{rid}")}
    assert "succeeded" in lead.post(f"/cases/{rid}/execute", data=run).text
    page = lead.get(f"/cases/{rid}").text
    assert "Run simulated execution" not in page
    # A replay sent straight to the route, not through the page, is still refused
    again = lead.post(f"/cases/{rid}/execute", data={"csrf": _csrf(lead)})
    assert "already_consumed" in again.text
    assert "SUCCEEDED" in lead.get(f"/cases/{rid}").text


def test_forged_token_is_refused_and_nothing_is_decided(client: TestClient, db: Path) -> None:
    rid = _open(client, "T-901")
    assert "identity_unverified" in _decide(client, rid, "1.forged")
    store = CaseStore(db)
    assert store.decision(rid) is None
    store.close()


def test_tier_two_case_offers_no_approve_and_the_server_refuses_one(
    client: TestClient, signed_in: Callable[[str], TestClient], db: Path
) -> None:
    rid = _open(signed_in(OPENER), "T-903")
    page = client.get(f"/cases/{rid}").text
    assert 'value="approve"' not in page
    assert 'value="reject"' in page
    assert "tier2_reject_only" in _decide(client, rid, _token(db, rid))


def test_markup_in_the_case_id_path_is_not_reflected_raw(client: TestClient) -> None:
    payload = 'x"><img src=x onerror=alert(1)>'  # no "/": it would split the path
    form = {"csrf": _csrf(client), "verdict": "approve", "reason": REASON, "token": "1.x"}
    resp = client.post(f"/cases/{quote(payload, safe='')}/decision", data=form)
    assert "unknown_case" in resp.text
    assert "<img src=x" not in resp.text
    assert "&lt;img src=x" in resp.text


def test_markup_in_a_reason_is_escaped_on_the_case_page(
    client: TestClient, signed_in: Callable[[str], TestClient], db: Path
) -> None:
    rid = _open(signed_in(OPENER), "T-901")
    reason = "Not a match <script>alert(1)</script> here."
    form = {
        "csrf": _csrf(client, f"/cases/{rid}"),
        "verdict": "reject",
        "reason": reason,
        "token": _token(db, rid, "reject", reason),
    }
    assert "rejected" in client.post(f"/cases/{rid}/decision", data=form).text
    assert "<script>alert(1)</script>" not in client.get(f"/cases/{rid}").text


def test_execute_is_refused_for_an_undecided_case(
    client: TestClient, signed_in: Callable[[str], TestClient]
) -> None:
    rid = _open(client, "T-901")
    lead = signed_in(EXECUTOR)
    resp = lead.post(f"/cases/{rid}/execute", data={"csrf": _csrf(lead, f"/cases/{rid}")})
    assert "not_approved" in resp.text


def test_metrics_export_model_cost(client: TestClient) -> None:
    resp = client.get("/metrics")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/plain")
    assert "model_cost_usd 0.0" in resp.text


SCRAPE = "s" * 40


def _anonymous(db: Path, metrics_token: str | None) -> TestClient:
    info = {"provider": "fake", "model": "recorded-replies"}
    app = create_app(db, _provider(), info, IDP, metrics_token=metrics_token)
    return TestClient(app, base_url="http://127.0.0.1")


@pytest.mark.parametrize(
    ("configured", "sent", "code"),
    [
        (None, None, 303),
        (None, "Bearer ", 303),
        (SCRAPE, None, 303),
        (SCRAPE, "Bearer " + "t" * 40, 303),
        (SCRAPE, SCRAPE, 303),
        (SCRAPE, "Bearer " + SCRAPE, 200),
    ],
    ids=["no_token_set", "empty_bearer", "no_header", "wrong_token", "no_scheme", "scraper"],
)
def test_metrics_need_a_session_or_the_scrape_token(
    db: Path, configured: str | None, sent: str | None, code: int
) -> None:
    headers = {"authorization": sent} if sent is not None else {}
    resp = _anonymous(db, configured).get("/metrics", headers=headers, follow_redirects=False)
    assert resp.status_code == code
    assert ("model_cost_usd" in resp.text) is (code == 200)


def test_a_short_scrape_token_is_refused_at_startup(db: Path) -> None:
    with pytest.raises(ValueError, match="at least 32"):
        _anonymous(db, "short")


def test_public_health_reveals_only_up_or_degraded(db: Path, client: TestClient) -> None:
    _open(client, "T-901")
    resp = _anonymous(db, None).get("/health")
    assert resp.status_code == 200
    assert resp.json() == {"db": "ok", "chains_ok": True}


# The wildcard addresses are the inputs the runner must refuse, not a bind
@pytest.mark.parametrize("host", ["0.0.0.0", "192.168.1.5", "example.com", "::"])  # noqa: S104
def test_runner_refuses_anything_but_loopback(host: str) -> None:
    with pytest.raises(ValueError):
        check_bind_host(host)


def test_runner_accepts_loopback() -> None:
    assert check_bind_host("127.0.0.1") == "127.0.0.1"


def test_the_queue_sorts_a_helpdesk_ticket_with_helpdesk_runbooks(db: Path) -> None:
    prompt = build_prompt(openable_ticket("T-104"), categories(runbooks_for("T-104")))
    reply = {"category": "vpn_connection", "priority": "low", "confidence": 0.9, "summary": "s"}
    app = create_app(db, FakeProvider({prompt: json.dumps(reply)}), {"provider": "fake"}, IDP)
    client = TestClient(app, base_url="http://127.0.0.1")
    token = IDP.issue_login(OPENER, at=datetime.now(UTC))
    client.post(
        "/login", data={"csrf": _csrf(client, "/login"), "principal": OPENER, "token": token}
    )
    page = client.post("/cases", data={"csrf": _csrf(client), "ticket_id": "T-104"}).text
    assert "Status: awaiting_review" in page and "RB-16" in page
