"""Every role against every route. The expected table is written out, not read from the app."""

import re
import secrets
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from triage.catalog import openable_ticket
from triage.identity import SyntheticIdentityProvider, load_directory
from triage.prompting import build_prompt
from triage.provider import FakeProvider
from triage.runbooks import categories, load_runbooks
from triage.web.app import create_app

NOW = datetime(2026, 12, 23, 9, 0, tzinfo=UTC)
CSRF = re.compile(r'name="csrf" value="([^"]+)"')
WHO = {
    "requester": "human:lee.analyst",
    "approver": "human:dana.reviewer",
    "lead": "human:sam.lead",
    "viewer": "human:rita.recovery",
}
STAFF = frozenset(WHO)
EVERYONE = STAFF | {"nobody", "scraper"}
MAY = {
    ("GET", "/login"): EVERYONE,
    ("POST", "/login"): EVERYONE,
    ("GET", "/health"): EVERYONE,
    ("GET", "/style.css"): EVERYONE,
    ("GET", "/metrics"): STAFF | {"scraper"},
    ("GET", "/"): STAFF,
    ("GET", "/status"): STAFF,
    ("GET", "/features"): STAFF,
    ("GET", "/architecture.svg"): STAFF,
    ("GET", "/cases/{rid}"): STAFF,
    ("POST", "/logout"): STAFF,
    ("POST", "/cases"): frozenset({"requester", "approver", "lead"}),
    ("POST", "/cases/{rid}/decision"): frozenset({"approver", "lead"}),
    ("POST", "/cases/{rid}/execute"): frozenset({"approver", "lead"}),
    ("POST", "/expire"): frozenset({"lead"}),
    ("POST", "/repair"): frozenset({"lead"}),
    # Only a signed alert is accepted here; no session or scrape token stands in for the signature
    ("POST", "/alerts"): frozenset(),
}


class Site:
    def __init__(self, db: Path) -> None:
        self.idp = SyntheticIdentityProvider(secrets.token_bytes(32), load_directory())
        self.scrape_token = secrets.token_hex(32)
        prompt = build_prompt(openable_ticket("T-901"), categories(load_runbooks()))
        self.app = create_app(
            db,
            FakeProvider({prompt: "not json"}),
            {"provider": "fake", "model": "none"},
            self.idp,
            lambda: NOW,
            metrics_token=self.scrape_token,
            intake_key=secrets.token_bytes(32),
        )
        lead = self.client("lead")
        made = lead.post("/cases", data={"csrf": self.csrf(lead), "ticket_id": "T-901"})
        self.rid = str(made.url).rsplit("/", 1)[-1]

    def csrf(self, client: TestClient) -> str:
        found = CSRF.search(client.get("/login").text)
        assert found is not None
        return found.group(1)

    def client(self, role: str) -> TestClient:
        client = TestClient(self.app, base_url="http://127.0.0.1", raise_server_exceptions=False)
        if role == "scraper":
            client.headers["authorization"] = f"Bearer {self.scrape_token}"
        if role in WHO:
            token = self.idp.issue_login(WHO[role], at=NOW)
            form = {"csrf": self.csrf(client), "principal": WHO[role], "token": token}
            assert client.post("/login", data=form, follow_redirects=False).status_code == 303
        return client


@pytest.fixture(scope="module")
def site(tmp_path_factory: pytest.TempPathFactory) -> Site:
    return Site(tmp_path_factory.mktemp("matrix") / "web.db")


def test_the_table_lists_every_route(site: Site) -> None:
    assert len(site.rid) == 32
    routes = {
        (method, route.path)
        for route in site.app.routes
        if isinstance(route, APIRoute)
        for method in route.methods or ()
    }
    assert routes == set(MAY)


@pytest.mark.parametrize("role", sorted(EVERYONE))
@pytest.mark.parametrize("route", sorted(MAY), ids="{0[0]} {0[1]}".format)
def test_role_and_route(site: Site, route: tuple[str, str], role: str) -> None:
    method, path = route
    client = site.client(role)
    form = {"csrf": site.csrf(client), "ticket_id": "T-901"} if method == "POST" else None
    if path == "/alerts":
        # Well formed, so the wrong signature is the only reason left to refuse it
        client.headers["x-timestamp"] = str(int(NOW.timestamp()))
        client.headers["x-nonce"] = secrets.token_hex(16)
        client.headers["x-signature"] = "sha256=" + "0" * 64
    resp = client.request(method, path.format(rid=site.rid), data=form, follow_redirects=False)
    to_login = resp.status_code == 303 and resp.headers["location"] == "/login"
    if route == ("POST", "/login"):
        # Anyone may try, but a form without a valid token must not sign them in
        assert resp.status_code == 401
    elif role in MAY[route]:
        assert resp.status_code not in (401, 403, 404, 500)
        assert not to_login or path == "/logout"
    elif role in WHO and path != "/alerts":
        assert resp.status_code == 403
    else:
        assert resp.status_code == 401 or to_login
