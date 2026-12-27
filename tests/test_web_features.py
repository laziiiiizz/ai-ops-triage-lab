"""Every promised feature can be reached from the website, and the pages say what is true."""

import re
import secrets
from datetime import UTC, datetime
from html import unescape
from pathlib import Path

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

import triage
from triage.budget import BudgetedProvider
from triage.catalog import openable_tickets
from triage.compare import saved_scores
from triage.identity import SyntheticIdentityProvider, load_directory
from triage.web import view
from triage.web.__main__ import build_provider, main
from triage.web.app import create_app
from triage.web.features import FEATURES, NOT_BUILT, PARTLY, WORKS

IDP = SyntheticIdentityProvider(secrets.token_bytes(32), load_directory())
LEE, DANA, RITA = "human:lee.analyst", "human:dana.reviewer", "human:rita.recovery"
NOW = datetime(2026, 12, 26, 19, 5, tzinfo=UTC)
ROOT = Path(__file__).parents[1]
SRC = Path(triage.__file__).parent
CODE = re.compile(
    r'(?:LedgerError|ApprovalError|StoreConflict|HTTPException)\((?:\d+, )?"([a-z0-9_]+)"'
    r'|"refused", "([a-z0-9_]+)"|error="([a-z_]+)"'
)
REVIEW = re.compile(r'(?:ProviderError\(|NeedsReview\(reason=)"([a-z_]+)"')


def client_for(db: Path, who: str = LEE, **options: object) -> TestClient:
    provider = options.pop("provider", build_provider(None)[0])
    app = create_app(db, provider, {"model": "recorded-replies"}, IDP, lambda: NOW, **options)  # type: ignore[arg-type]
    client = TestClient(app, base_url="http://127.0.0.1")
    client.get("/login")
    form = {"csrf": client.cookies["csrf"], "principal": who, "token": IDP.issue_login(who, at=NOW)}
    assert client.post("/login", data=form).status_code == 200
    return client


@pytest.fixture
def lee(tmp_path: Path) -> TestClient:
    return client_for(tmp_path / "web.db")


def open_case(client: TestClient, ticket: str) -> str:
    form = {"csrf": client.cookies["csrf"], "ticket_id": ticket}
    return str(client.post("/cases", data=form).text)


def test_the_case_page_lists_three_runbooks(lee: TestClient) -> None:
    page = open_case(lee, "T-901")
    assert len(set(re.findall(r"RB-\d+: ", page))) == 3
    assert page.index("RB-05: ") < page.index("Other runbooks")


def test_the_case_page_shows_the_account_transactions(lee: TestClient) -> None:
    page = open_case(lee, "T-901")
    assert "Wire PMT-7450" in page and "-3125.00 USD" in page
    assert "Incoming transfer" in page
    assert "WESTFIELD" not in page  # another account


def test_a_payment_without_transactions_says_so(lee: TestClient) -> None:
    assert "No account transactions on record" in open_case(lee, "T-005")


def test_every_refusal_code_has_plain_words() -> None:
    found = {
        next(filter(None, m.groups()))
        for path in SRC.rglob("*.py")
        if "bankstub" not in path.parts
        for m in CODE.finditer(path.read_text(encoding="utf-8"))
    }
    assert len(found) > 25
    assert not found - set(view.REFUSALS)


def test_every_review_reason_has_plain_words() -> None:
    found = {
        code
        for path in SRC.rglob("*.py")
        for code in REVIEW.findall(path.read_text(encoding="utf-8"))
    }
    assert len(found) > 12
    assert not found - set(view.REVIEW_REASONS)


def test_a_wrong_token_is_explained(tmp_path: Path) -> None:
    lee, dana = client_for(tmp_path / "web.db"), client_for(tmp_path / "web.db", DANA)
    rid = re.search(r"/cases/([0-9a-f]{32})", (open_case(lee, "T-901"), lee.get("/").text)[1])
    assert rid is not None
    form = {"csrf": dana.cookies["csrf"], "verdict": "approve", "reason": "Checked the record."}
    page = dana.post(f"/cases/{rid.group(1)}/decision", data=form | {"token": "x.y"}).text
    assert "The token does not match" in page
    assert "identity_unverified" in page


def test_an_unknown_page_is_a_page(lee: TestClient) -> None:
    resp = lee.get("/nope")
    assert resp.status_code == 404
    assert "There is no page at this address" in resp.text
    assert LEE in resp.text and 'href="/"' in resp.text
    assert resp.headers["content-security-policy"]


def test_a_machine_route_still_answers_in_json(lee: TestClient) -> None:
    resp = lee.post("/alerts", content=b"{}")
    assert (resp.status_code, resp.headers["content-type"]) == (404, "application/json")


def test_the_ticket_list_marks_recorded_replies(tmp_path: Path) -> None:
    ready = frozenset({"T-001", "T-901"})
    page = client_for(tmp_path / "web.db", recorded=ready).get("/").text
    groups = dict(re.findall(r'<optgroup label="([^"]+)">(.*?)</optgroup>', page, re.S))
    assert set(groups) == {"Saved reply", "Payments, no saved reply",
                           "Helpdesk, no saved reply"}  # fmt: skip
    assert re.findall(r'value="([^"]+)"', groups["Saved reply"]) == ["T-001", "T-901"]
    assert len(re.findall("<option", page)) == len(openable_tickets())


def test_a_live_model_needs_no_marks(lee: TestClient) -> None:
    page = lee.get("/").text
    assert "no saved reply" not in page
    assert '<optgroup label="Payments">' in page and '<optgroup label="Helpdesk">' in page


def test_the_status_page_follows_the_model(lee: TestClient) -> None:
    before = lee.get("/status").text
    assert "Not asked since the app started" in before
    assert "No daily cap is set" in before
    open_case(lee, "T-901")
    assert "Last call answered" in lee.get("/status").text


def test_the_status_page_says_when_answers_are_saved(tmp_path: Path) -> None:
    saved = client_for(tmp_path / "a.db", recorded=frozenset({"T-901"})).get("/status").text
    assert "saved replies, no live model" in saved and "recorded-replies" not in saved
    live = client_for(tmp_path / "b.db", provider=build_provider("some-model")[0])
    assert "no live model" not in live.get("/status").text


def test_the_status_page_shows_the_saved_scores(lee: TestClient) -> None:
    page = re.sub(r"\s+", " ", re.sub("<[^>]+>", " ", lee.get("/status").text))
    assert re.search(r"Payments, pilot 10 Keyword search 90% ", page)
    assert re.search(r"Helpdesk 39 Keyword search 87% ", page)
    assert re.search(r"Helpdesk 39 Model, prompt 1 95% ", page)
    assert "not scored" not in page
    assert "draft labels" in page


def test_a_set_without_saved_replies_shows_as_not_scored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    missing = tmp_path / "none.json"
    monkeypatch.setattr("triage.web.app.saved_scores", lambda: saved_scores(missing))
    assert client_for(tmp_path / "web.db").get("/status").text.count("not scored") == 3


def test_the_daily_cap_works_from_the_command_line(tmp_path: Path) -> None:
    provider = build_provider("some-model", (1.0, 1.0, 0.0001), lambda: NOW)[0]
    assert isinstance(provider, BudgetedProvider)
    client = client_for(tmp_path / "web.db", provider=provider)
    assert "daily spend cap" in open_case(client, "T-901")
    assert "$0.0000 of $0.0001" in client.get("/status").text


@pytest.mark.parametrize(
    "extra",
    [
        ["--daily-cap-usd", "5"],
        ["--model", "m", "--daily-cap-usd", "5"],
        ["--model", "m", "--usd-per-1k-input", "1", "--usd-per-1k-output", "1"],
        ["--model", "m", "--usd-per-1k-input", "1", "--usd-per-1k-output", "1",
         "--daily-cap-usd", "0"],
    ],
)  # fmt: skip
def test_half_a_budget_is_refused(tmp_path: Path, extra: list[str]) -> None:
    with pytest.raises(SystemExit) as stop:
        main(["--db", str(tmp_path / "web.db"), *extra])
    assert stop.value.code == 2


def test_every_feature_link_opens(lee: TestClient) -> None:
    page = lee.get("/features").text
    links = {f.link for f in FEATURES if f.link}
    assert links >= {"/", "/#alerts", "/status#scores", "/status#monitoring"}
    for link in links:
        assert f'href="{link}"' in page
        assert lee.get(link, follow_redirects=False).status_code == 200


def test_every_link_opens_a_page_with_the_menu(tmp_path: Path) -> None:
    sam = client_for(tmp_path / "web.db", "human:sam.lead")
    open_case(sam, "T-901")
    todo, seen = ["/"], set()
    while todo:
        link = todo.pop()
        if link in seen:
            continue
        seen.add(link)
        page = sam.get(link)
        assert page.status_code == 200, link
        assert "<nav>" in page.text, f"{link} has no menu, so there is no way back"
        section = link.partition("#")[2]
        assert not section or f'id="{section}"' in page.text, link
        todo += re.findall(r'<a [^>]*href="([^"]+)"', page.text)
    assert len(seen) >= 7


def test_the_status_page_shows_what_monitoring_tools_read(lee: TestClient) -> None:
    open_case(lee, "T-901")
    page = lee.get("/status").text
    assert "Database and case logs are fine" in page
    assert lee.get("/metrics").text.strip() in unescape(page)


def test_the_features_page_lists_every_feature(lee: TestClient) -> None:
    page = unescape(lee.get("/features").text)
    assert not [f.name for f in FEATURES if f.name not in page or f.where not in page]


def test_the_features_match_the_requirements() -> None:
    text = (ROOT / "docs/requirements/requirements.md").read_text(encoding="utf-8")
    rows = re.findall(r"^\| (US-\d+) \|.*\| (Built|Partly|Not built)[^|]*\|$", text, re.M)
    states = {"Built": WORKS, "Partly": PARTLY, "Not built": NOT_BUILT}
    assert len(rows) >= 13
    for story, state in rows:
        listed = [f.state for f in FEATURES if story in f.stories]
        assert listed, f"{story} is not on the features page"
        assert set(listed) == {states[state]}, story


def test_the_drawing_shows_every_route_role_and_table(lee: TestClient) -> None:
    resp = lee.get("/architecture.svg")
    assert resp.headers["content-type"].startswith("image/svg+xml")
    drawing = unescape(resp.text)
    routes = {
        f"{method} {route.path}"
        for route in lee.app.routes  # type: ignore[attr-defined]
        if isinstance(route, APIRoute)
        for method in route.methods or ()
    }
    labels = set(re.findall(r">([^<>]+)</text>", drawing))
    assert not routes - labels
    tables = {
        t
        for path in SRC.rglob("*.py")
        for t in re.findall(r"CREATE TABLE IF NOT EXISTS (\w+)", path.read_text(encoding="utf-8"))
    }
    assert len(tables) == 11
    words = set(re.findall(r"[\w.]+", drawing))
    assert not tables - words
    modules = {p.stem for p in SRC.glob("*.py")} - {"__init__"}
    assert not modules - words


def test_an_auditor_sees_the_new_pages_without_buttons(tmp_path: Path) -> None:
    rita = client_for(tmp_path / "web.db", RITA)
    for path in ("/status", "/features"):
        page = rita.get(path)
        assert page.status_code == 200
        assert page.text.count("<form") == 1  # sign out
