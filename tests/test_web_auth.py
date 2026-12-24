"""Web queue login, sessions and route authorization (ADR 0005)."""

import json
import re
import secrets
import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from triage.casestore import CaseStore
from triage.catalog import openable_ticket
from triage.identity import LOGIN_TTL, SyntheticIdentityProvider, load_directory
from triage.prompting import build_prompt
from triage.provider import FakeProvider
from triage.runbooks import DATA_DIR, categories, load_runbooks
from triage.web.app import (
    PUBLIC_ROUTES,
    ROUTE_PERMISSIONS,
    SESSION_COOKIE,
    SIGNED_ROUTES,
    create_app,
)

IDP = SyntheticIdentityProvider(secrets.token_bytes(32), load_directory())
REASON = "Checked the payment record against the runbook steps."
LEE, DANA, SAM, RITA = (
    "human:lee.analyst",
    "human:dana.reviewer",
    "human:sam.lead",
    "human:rita.recovery",
)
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


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 12, 22, 9, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def db(tmp_path: Path) -> Path:
    return tmp_path / "web.db"


@pytest.fixture
def make_client(db: Path, clock: Clock) -> Callable[[], TestClient]:
    app = create_app(db, _provider(), {"provider": "fake", "model": "recorded-replies"}, IDP, clock)
    return lambda: TestClient(app, base_url="http://127.0.0.1")


def _csrf(client: TestClient, path: str = "/login") -> str:
    found = CSRF.search(client.get(path).text)
    assert found is not None
    return found.group(1)


def _login(client: TestClient, who: str, clock: Clock, token: str | None = None) -> int:
    token = token if token is not None else IDP.issue_login(who, at=clock())
    form = {"csrf": _csrf(client), "principal": who, "token": token}
    return int(client.post("/login", data=form, follow_redirects=False).status_code)


def _signed_in(make_client: Callable[[], TestClient], who: str, clock: Clock) -> TestClient:
    client = make_client()
    assert _login(client, who, clock) == 303
    return client


def _open(client: TestClient) -> str:
    resp = client.post(
        "/cases", data={"csrf": _csrf(client, "/"), "ticket_id": "T-901"}, follow_redirects=False
    )
    assert resp.status_code == 303
    return str(resp.headers["location"]).rsplit("/", 1)[-1]


def _decide(client: TestClient, db: Path, rid: str, signer: str, clock: Clock) -> str:
    store = CaseStore(db)
    case = store.case(rid)
    store.close()
    assert case is not None
    token = IDP.issue(signer, rid, "approve", case.case_digest, reason=REASON, at=clock())
    form = {"csrf": _csrf(client, f"/cases/{rid}"), "verdict": "approve", "reason": REASON,
            "token": token, "approver": signer}  # fmt: skip
    return str(client.post(f"/cases/{rid}/decision", data=form).text)


def _approver_rows(db: Path) -> list[str]:
    with sqlite3.connect(db) as conn:
        return [r[0] for r in conn.execute("SELECT approver FROM approvals")]


def test_every_route_is_public_or_has_a_permission(db: Path) -> None:
    app = create_app(db, _provider(), {"provider": "fake", "model": "recorded-replies"}, IDP)
    routes = {(m, r.path) for r in app.routes if isinstance(r, APIRoute) for m in r.methods or ()}
    public, signed, permitted = set(PUBLIC_ROUTES), set(SIGNED_ROUTES), set(ROUTE_PERMISSIONS)
    assert routes == public | signed | permitted
    assert not public & permitted and not signed & permitted and not public & signed


def test_without_a_session_pages_redirect_and_posts_get_401(
    make_client: Callable[[], TestClient],
) -> None:
    client = make_client()
    page = client.get("/", follow_redirects=False)
    assert page.status_code == 303
    assert page.headers["location"] == "/login"
    resp = client.post("/cases", data={"csrf": _csrf(client), "ticket_id": "T-901"})
    assert resp.status_code == 401
    assert client.get("/health").status_code == 200


@pytest.mark.parametrize(
    ("who", "action", "allowed"),
    [
        (LEE, "open", True),
        (RITA, "open", False),
        (LEE, "decide", False),
        (LEE, "execute", False),
        (RITA, "view", True),
        (DANA, "expire", False),
        (SAM, "expire", True),
    ],
)
def test_each_role_gets_only_its_permissions(
    make_client: Callable[[], TestClient], clock: Clock, who: str, action: str, allowed: bool
) -> None:
    rid = _open(_signed_in(make_client, SAM, clock))
    client = _signed_in(make_client, who, clock)
    csrf = _csrf(client, "/login")
    calls = {
        "open": lambda: client.post("/cases", data={"csrf": csrf, "ticket_id": "T-902"}),
        "decide": lambda: client.post(f"/cases/{rid}/decision", data={"csrf": csrf}),
        "execute": lambda: client.post(f"/cases/{rid}/execute", data={"csrf": csrf}),
        "view": lambda: client.get(f"/cases/{rid}"),
        "expire": lambda: client.post("/expire", data={"csrf": csrf}),
    }
    status = calls[action]().status_code
    assert (status != 403) is allowed
    if not allowed:
        assert status == 403


def _all_rows(db: Path) -> dict[str, list[tuple[object, ...]]]:
    with sqlite3.connect(db) as conn:
        names = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
        return {n: conn.execute(f"SELECT * FROM {n}").fetchall() for n in names}  # noqa: S608


def test_an_auditor_reads_cases_and_the_trail_but_changes_nothing(
    make_client: Callable[[], TestClient], clock: Clock, db: Path
) -> None:
    rid = _open(_signed_in(make_client, SAM, clock))
    auditor = _signed_in(make_client, RITA, clock)
    assert rid in auditor.get("/").text
    page = auditor.get(f"/cases/{rid}")
    assert page.status_code == 200
    store = CaseStore(db)
    kinds = {e.kind for e in store.events(rid)}
    store.close()
    assert kinds and all(kind in page.text for kind in kinds)

    before = _all_rows(db)
    writes = [k for k, p in ROUTE_PERMISSIONS.items() if p not in ("view", "signed_in")]
    assert len(writes) == 4
    for method, path in writes:
        form = {"csrf": _csrf(auditor), "ticket_id": "T-902", "verdict": "approve"}
        assert auditor.request(method, path.format(rid=rid), data=form).status_code == 403
    assert _all_rows(db) == before


@pytest.mark.parametrize(
    "bad",
    [
        lambda c: IDP.issue_login(DANA, at=c() - LOGIN_TTL - timedelta(seconds=1)),
        lambda c: IDP.issue_login(SAM, at=c()),
        lambda c: "9999999999.forged",
        lambda c: IDP.issue(DANA, "r", "approve", "d", reason=REASON, at=c()),
    ],
    ids=["expired", "other_principal", "forged", "review_token"],
)
def test_a_bad_login_token_gives_no_session(
    make_client: Callable[[], TestClient], clock: Clock, bad: Callable[[Clock], str]
) -> None:
    client = make_client()
    assert _login(client, DANA, clock, token=bad(clock)) == 401
    assert SESSION_COOKIE not in client.cookies
    assert client.get("/", follow_redirects=False).status_code == 303


def test_a_login_token_works_once(make_client: Callable[[], TestClient], clock: Clock) -> None:
    token = IDP.issue_login(DANA, at=clock())
    assert _login(make_client(), DANA, clock, token) == 303
    assert _login(make_client(), DANA, clock, token) == 401


def _session_count(db: Path) -> int:
    with sqlite3.connect(db) as conn:
        return int(conn.execute("SELECT COUNT(*) FROM web_sessions").fetchone()[0])


@pytest.mark.parametrize("alias", ["0", "00"])
def test_a_spent_login_token_with_a_padded_expiry_gives_no_session(
    make_client: Callable[[], TestClient], db: Path, clock: Clock, alias: str
) -> None:
    token = IDP.issue_login(DANA, at=clock())
    assert _login(make_client(), DANA, clock, token) == 303
    before = _session_count(db)
    replay = make_client()
    assert _login(replay, DANA, clock, alias + token) == 401
    assert SESSION_COOKIE not in replay.cookies
    assert _session_count(db) == before


def test_tokens_minted_in_the_same_second_are_distinct_and_each_works_once(
    make_client: Callable[[], TestClient], clock: Clock
) -> None:
    first, second = IDP.issue_login(SAM, at=clock()), IDP.issue_login(SAM, at=clock())
    assert first != second
    assert _login(make_client(), SAM, clock, first) == 303
    assert _login(make_client(), SAM, clock, second) == 303
    assert _login(make_client(), SAM, clock, first) == 401


@pytest.mark.parametrize(
    "tamper",
    [
        lambda t: t.split(".")[0] + "." + t.split(".")[2],
        lambda t: t.replace(t.split(".")[1], "A" * 16),
        lambda t: t + ".extra",
    ],
    ids=["nonce_dropped", "nonce_swapped", "extra_part"],
)
def test_a_tampered_login_nonce_is_refused(
    make_client: Callable[[], TestClient], clock: Clock, tamper: Callable[[str], str]
) -> None:
    assert _login(make_client(), DANA, clock, tamper(IDP.issue_login(DANA, at=clock()))) == 401


def test_unknown_principal_cannot_get_a_login_token(clock: Clock) -> None:
    with pytest.raises(ValueError, match="unknown principal"):
        IDP.issue_login("human:nobody", at=clock())


def test_session_cookie_is_httponly_strict_and_only_its_hash_is_stored(
    make_client: Callable[[], TestClient], clock: Clock, db: Path
) -> None:
    client = make_client()
    form = {"csrf": _csrf(client), "principal": DANA, "token": IDP.issue_login(DANA, at=clock())}
    resp = client.post("/login", data=form, follow_redirects=False)
    header = next(h for h in resp.headers.get_list("set-cookie") if h.startswith(SESSION_COOKIE))
    assert "httponly" in header.lower()
    assert "samesite=strict" in header.lower()
    assert "path=/" in header.lower()
    raw = client.cookies[SESSION_COOKIE]
    assert len(raw) >= 43
    assert raw.encode() not in db.read_bytes()


def test_idle_session_expires_and_activity_keeps_it_alive(
    make_client: Callable[[], TestClient], clock: Clock
) -> None:
    client = _signed_in(make_client, DANA, clock)
    for _ in range(3):
        clock.now += timedelta(minutes=14)
        assert client.get("/", follow_redirects=False).status_code == 200
    clock.now += timedelta(minutes=16)
    assert client.get("/", follow_redirects=False).status_code == 303


def test_a_session_ends_after_8_hours_even_when_active(
    make_client: Callable[[], TestClient], clock: Clock
) -> None:
    client = _signed_in(make_client, DANA, clock)
    for _ in range(34):
        clock.now += timedelta(minutes=14)
        assert client.get("/", follow_redirects=False).status_code == 200
    clock.now += timedelta(minutes=14)
    assert client.get("/", follow_redirects=False).status_code == 303


def _home_status(make_client: Callable[[], TestClient], raw: str) -> int:
    """Status of '/' for a fresh client that presents only this session id."""
    client = make_client()
    client.cookies.set(SESSION_COOKIE, raw, domain="127.0.0.1", path="/")
    return int(client.get("/", follow_redirects=False).status_code)


def test_login_replaces_a_planted_session_id(
    make_client: Callable[[], TestClient], clock: Clock
) -> None:
    client = make_client()
    client.cookies.set(SESSION_COOKIE, "planted-by-someone-else", domain="127.0.0.1", path="/")
    assert _login(client, DANA, clock) == 303
    old = client.cookies.get(SESSION_COOKIE, domain="127.0.0.1")
    assert old is not None and old != "planted-by-someone-else"
    assert _home_status(make_client, "planted-by-someone-else") == 303
    assert _home_status(make_client, old) == 200
    assert _login(client, DANA, clock) == 303
    assert _home_status(make_client, old) == 303


def test_logout_revokes_the_session_on_the_server(
    make_client: Callable[[], TestClient], clock: Clock
) -> None:
    client = _signed_in(make_client, DANA, clock)
    raw = client.cookies[SESSION_COOKIE]
    assert _home_status(make_client, raw) == 200
    logout = client.post("/logout", data={"csrf": _csrf(client, "/")}, follow_redirects=False)
    assert logout.status_code == 303
    assert _home_status(make_client, raw) == 303


def test_the_approver_is_the_signed_in_reviewer_not_the_form_field(
    make_client: Callable[[], TestClient], clock: Clock, db: Path
) -> None:
    rid = _open(_signed_in(make_client, LEE, clock))
    sam = _signed_in(make_client, SAM, clock)
    # Dana's valid token, sent from Sam's session with approver=Dana in the form
    assert "refused" in _decide(sam, db, rid, DANA, clock)
    assert _approver_rows(db) == []
    assert "authorized, not executed" in _decide(sam, db, rid, SAM, clock)
    assert _approver_rows(db) == [SAM]


@pytest.mark.parametrize(
    ("who", "shown"),
    [
        (LEE, {"Open case"}),
        (DANA, {"Open case", "Deciding as"}),
        (SAM, {"Open case", "Deciding as", "Expire overdue cases"}),
        (RITA, set()),
    ],
)
def test_pages_offer_only_the_controls_the_role_may_use(
    make_client: Callable[[], TestClient], clock: Clock, who: str, shown: set[str]
) -> None:
    rid = _open(_signed_in(make_client, LEE, clock))
    client = _signed_in(make_client, who, clock)
    html = client.get("/").text + client.get(f"/cases/{rid}").text
    controls = {"Open case", "Deciding as", "Expire overdue cases"}
    assert {c for c in controls if c in html} == shown


def test_whoever_opened_a_case_may_not_approve_it(
    make_client: Callable[[], TestClient], clock: Clock, db: Path
) -> None:
    sam = _signed_in(make_client, SAM, clock)
    rid = _open(sam)
    assert "self_approval" in _decide(sam, db, rid, SAM, clock)
    assert _approver_rows(db) == []
    dana = _signed_in(make_client, DANA, clock)
    assert "authorized, not executed" in _decide(dana, db, rid, DANA, clock)
    assert _approver_rows(db) == [DANA]


def test_the_approver_may_not_trigger_execution(
    make_client: Callable[[], TestClient], clock: Clock, db: Path
) -> None:
    rid = _open(_signed_in(make_client, LEE, clock))
    dana = _signed_in(make_client, DANA, clock)
    assert "authorized, not executed" in _decide(dana, db, rid, DANA, clock)
    blocked = dana.post(f"/cases/{rid}/execute", data={"csrf": _csrf(dana, "/")})
    assert blocked.status_code == 403
    assert "four_eyes" in blocked.text
    sam = _signed_in(make_client, SAM, clock)
    assert "succeeded" in sam.post(f"/cases/{rid}/execute", data={"csrf": _csrf(sam, "/")}).text
    store = CaseStore(db)
    trail = [(e.kind, e.data.get("code"), e.data.get("initiated_by")) for e in store.events(rid)]
    store.close()
    assert trail[-2:] == [("execution_refused", "four_eyes", DANA), ("execution", None, SAM)]
