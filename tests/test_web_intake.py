"""POST /alerts: signed by the sender's HMAC key, never by a browser session."""

import asyncio
import hashlib
import hmac
import json
import re
import secrets
import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi import Request
from fastapi.testclient import TestClient

from triage.identity import SyntheticIdentityProvider, load_directory
from triage.intake import MAX_BODY, WINDOW_S
from triage.provider import FakeProvider
from triage.web.__main__ import server_secrets
from triage.web.app import SESSION_COOKIE, _bounded_body, create_app

KEY = bytes.fromhex("22" * 32)
NOW = 1_798_000_000
IDP = SyntheticIdentityProvider(secrets.token_bytes(32), load_directory())
INFO = {"provider": "fake", "model": "recorded-replies"}


def _alert(fp: str, status: str = "firing") -> dict[str, object]:
    return {"fingerprint": fp, "startsAt": "2026-12-23T01:00:00Z", "status": status}


def _body(*fps: str, status: str = "firing") -> bytes:
    return json.dumps({"version": "4", "alerts": [_alert(f, status) for f in fps]}).encode()


def _signed(body: bytes, *, nonce: str, ts: int = NOW, key: bytes = KEY) -> dict[str, str]:
    mac = hmac.new(key, f"{ts}.{nonce}.".encode() + body, hashlib.sha256).hexdigest()
    return {"x-timestamp": str(ts), "x-nonce": nonce, "x-signature": f"sha256={mac}"}


def _client(db: Path, key: bytes | None = KEY) -> TestClient:
    app = create_app(
        db, FakeProvider({}), INFO, IDP, lambda: datetime.fromtimestamp(NOW, UTC), intake_key=key
    )
    return TestClient(app, base_url="http://127.0.0.1")


def _post(
    client: TestClient, body: bytes, headers: dict[str, str]
) -> tuple[int, dict[str, object]]:
    resp = client.post("/alerts", content=body, headers=headers)
    return resp.status_code, resp.json()


def _reply(code: str, new: int = 0, duplicate: int = 0, resolved: int = 0) -> dict[str, object]:
    return {"code": code, "new": new, "duplicate": duplicate, "resolved": resolved}


def _alert_rows(db: Path) -> int:
    with sqlite3.connect(db) as conn:
        return int(conn.execute("SELECT COUNT(*) FROM intake_alerts").fetchone()[0])


def test_a_signed_alert_is_stored_once_and_a_refire_is_a_duplicate(tmp_path: Path) -> None:
    db, body = tmp_path / "web.db", _body("fp-1")
    client = _client(db)
    first = _post(client, body, _signed(body, nonce="first-nonce-0001"))
    assert first == (202, _reply("accepted", new=1))
    second = _post(client, body, _signed(body, nonce="second-nonce-002"))
    assert second == (202, _reply("accepted", duplicate=1))
    assert _alert_rows(db) == 1


def test_resolved_alerts_are_counted_apart_from_new_and_duplicate_ones(tmp_path: Path) -> None:
    db = tmp_path / "web.db"
    client = _client(db)
    firing, cleared = _body("fp-7"), _body("fp-7", "fp-8", status="resolved")
    assert _post(client, firing, _signed(firing, nonce="firing-nonce-001"))[0] == 202
    out = _post(client, cleared, _signed(cleared, nonce="cleared-nonce-01"))
    assert out == (202, _reply("accepted", resolved=2))
    assert _alert_rows(db) == 1


@pytest.mark.parametrize(
    ("headers", "status", "code"),
    [
        (lambda b: {}, 400, "bad_headers"),
        (lambda b: _signed(b, nonce="wrong-key-nonce1", key=b"\x33" * 32), 401, "bad_signature"),
        (lambda b: _signed(b + b" ", nonce="body-changed-n01"), 401, "bad_signature"),
        (lambda b: _signed(b, nonce="stale-nonce-0001", ts=NOW - WINDOW_S - 1), 401, "stale"),
        (lambda b: _signed(b, nonce="future-nonce-001", ts=NOW + WINDOW_S + 1), 401, "stale"),
    ],
    ids=["unsigned", "wrong_key", "body_changed", "stale", "future"],
)
def test_unsigned_tampered_or_stale_alerts_are_refused_and_stored_nowhere(
    tmp_path: Path, headers: Callable[[bytes], dict[str, str]], status: int, code: str
) -> None:
    db, body = tmp_path / "web.db", _body("fp-2")
    assert _post(_client(db), body, headers(body)) == (status, _reply(code))
    assert _alert_rows(db) == 0


def test_a_replayed_request_is_refused(tmp_path: Path) -> None:
    client, body = _client(tmp_path / "web.db"), _body("fp-3")
    headers = _signed(body, nonce="replayed-nonce-1")
    assert _post(client, body, headers)[0] == 202
    assert _post(client, body, headers) == (409, _reply("replayed"))


def test_an_oversized_body_is_refused_before_it_is_read_whole(tmp_path: Path) -> None:
    body = b"x" * (MAX_BODY + 1)
    status, out = _post(_client(tmp_path / "web.db"), body, _signed(body, nonce="too-large-nonce1"))
    assert (status, out["code"]) == (413, "too_large")


def test_a_browser_session_does_not_authenticate_the_intake(tmp_path: Path) -> None:
    db = tmp_path / "web.db"
    client = _client(db)
    who = "human:sam.lead"
    token = IDP.issue_login(who, at=datetime.fromtimestamp(NOW, UTC))
    page = client.get("/login").text
    csrf = page.split('name="csrf" value="', 1)[1].split('"', 1)[0]
    form = {"csrf": csrf, "principal": who, "token": token}
    assert client.post("/login", data=form, follow_redirects=False).status_code == 303
    assert SESSION_COOKIE in client.cookies
    body = _body("fp-4")
    assert _post(client, body, {})[0] == 400
    assert _alert_rows(db) == 0


def test_without_a_configured_key_the_intake_does_not_exist(tmp_path: Path) -> None:
    body = _body("fp-5")
    resp = _client(tmp_path / "web.db", key=None).post(
        "/alerts", content=body, headers=_signed(body, nonce="no-key-nonce-001")
    )
    assert resp.status_code == 404


def test_a_short_intake_key_is_refused_at_startup(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="at least 32 bytes"):
        _client(tmp_path / "web.db", key=b"\x01" * 31)


def test_a_non_loopback_host_cannot_reach_the_intake(tmp_path: Path) -> None:
    body = _body("fp-6")
    client = _client(tmp_path / "web.db")
    resp = client.post(
        "/alerts",
        content=body,
        headers={**_signed(body, nonce="bad-host-nonce01"), "host": "evil.example"},
    )
    assert resp.status_code == 400


def test_the_body_reader_stops_one_chunk_past_the_limit() -> None:
    sent = {"chunks": 0}

    async def receive() -> dict[str, object]:
        sent["chunks"] += 1
        return {"type": "http.request", "body": b"abcd", "more_body": sent["chunks"] < 100}

    request = Request({"type": "http", "method": "POST", "headers": []}, receive)
    body = asyncio.run(_bounded_body(request, 10))
    assert body == b"abcdabcdabc"
    assert sent["chunks"] == 3


def test_server_secrets_come_from_the_environment_and_never_echo_a_bad_value() -> None:
    assert server_secrets({}) == (None, None)
    env = {"AIOPS_INTAKE_KEY": "22" * 32, "AIOPS_METRICS_TOKEN": "m" * 40}
    assert server_secrets(env) == ("m" * 40, KEY)
    with pytest.raises(ValueError, match="AIOPS_INTAKE_KEY must be hex") as bad:
        server_secrets({"AIOPS_INTAKE_KEY": "not-hex-secret-value"})
    assert "not-hex-secret-value" not in str(bad.value)


def _named(name: object) -> bytes:
    alert = {**_alert("fp-1"), "labels": {"alertname": name}}
    return json.dumps({"version": "4", "alerts": [alert]}).encode()


def _queue_page(client: TestClient) -> str:
    who = "human:dana.reviewer"
    csrf = re.search(r'name="csrf" value="([^"]+)"', client.get("/login").text)
    assert csrf is not None
    token = IDP.issue_login(who, at=datetime.fromtimestamp(NOW, UTC))
    client.post("/login", data={"csrf": csrf.group(1), "principal": who, "token": token})
    return str(client.get("/").text)


def test_a_stored_alert_shows_on_the_queue_page(tmp_path: Path) -> None:
    client, body = _client(tmp_path / "web.db"), _named("HostDown")
    assert "No alerts yet." in _queue_page(client)
    assert _post(client, body, _signed(body, nonce="named-nonce-0001"))[0] == 202
    page = client.get("/").text
    assert "HostDown" in page and "No alerts yet." not in page


def test_alerts_are_hidden_without_sign_in(tmp_path: Path) -> None:
    client, body = _client(tmp_path / "web.db"), _named("HostDown")
    _post(client, body, _signed(body, nonce="named-nonce-0002"))
    assert "HostDown" not in client.get("/").text


def test_an_alert_name_cannot_add_html(tmp_path: Path) -> None:
    client, body = _client(tmp_path / "web.db"), _named("<script>alert(1)</script>")
    _post(client, body, _signed(body, nonce="named-nonce-0003"))
    page = _queue_page(client)
    assert "<script>" not in page and "&lt;script&gt;" in page


@pytest.mark.parametrize("name", [None, 7, ["x"]])
def test_an_alert_without_a_usable_name_is_still_listed(tmp_path: Path, name: object) -> None:
    client, body = _client(tmp_path / "web.db"), _named(name)
    assert _post(client, body, _signed(body, nonce="named-nonce-0004"))[0] == 202
    assert "unnamed" in _queue_page(client)


def test_alerts_from_an_older_database_are_kept(tmp_path: Path) -> None:
    db = tmp_path / "web.db"
    with sqlite3.connect(db) as conn:
        conn.execute(
            "CREATE TABLE intake_alerts (alert_key TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, "
            "starts_at TEXT NOT NULL, received_at INTEGER NOT NULL)"
        )
        conn.execute("INSERT INTO intake_alerts VALUES ('k', 'old', '2026-12-01T00:00:00Z', 1)")
    client, body = _client(db), _named("HostDown")
    assert _post(client, body, _signed(body, nonce="named-nonce-0005"))[0] == 202
    page = _queue_page(client)
    assert "HostDown" in page and "unnamed" in page


def test_the_newest_alert_comes_first(tmp_path: Path) -> None:
    client = _client(tmp_path / "web.db")
    for n, name in enumerate(("FirstAlert", "SecondAlert")):
        alert = {**_alert(f"fp-{n}"), "labels": {"alertname": name}}
        body = json.dumps({"version": "4", "alerts": [alert]}).encode()
        _post(client, body, _signed(body, nonce=f"order-nonce-000{n}"))
    page = _queue_page(client)
    assert page.index("SecondAlert") < page.index("FirstAlert")
