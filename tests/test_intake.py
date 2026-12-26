"""Authenticated alert intake: signature, freshness, replay, idempotency, size."""

import hashlib
import hmac
import json
import sqlite3
import threading
import time
from pathlib import Path

import pytest

from triage.intake import MAX_BODY, MAX_NAME, WINDOW_S, AlertIntake, recent_alerts

KEY = bytes.fromhex("11" * 32)
NOW = 1_798_000_000
NONCE = "n0nce-abcdefghij"


def _alert(fp: str, starts: str = "2026-12-22T10:00:00Z") -> dict[str, object]:
    return {"fingerprint": fp, "startsAt": starts, "status": "firing", "labels": {"alertname": "X"}}


def _body(*alerts: dict[str, object]) -> bytes:
    return json.dumps({"version": "4", "alerts": list(alerts)}).encode()


def _headers(body: bytes, *, ts: int = NOW, nonce: str = NONCE, key: bytes = KEY) -> dict[str, str]:
    mac = hmac.new(key, f"{ts}.{nonce}.".encode() + body, hashlib.sha256).hexdigest()
    return {"x-timestamp": str(ts), "x-nonce": nonce, "x-signature": f"sha256={mac}"}


@pytest.fixture
def intake(tmp_path: Path) -> AlertIntake:
    return AlertIntake(tmp_path / "intake.db", KEY)


def test_a_signed_fresh_alert_is_accepted_once(intake: AlertIntake) -> None:
    body = _body(_alert("aaa111"))
    res = intake.receive(_headers(body), body, now=NOW)
    assert (res.code, res.status, res.new, res.duplicate) == ("accepted", 202, ("aaa111",), ())


@pytest.mark.parametrize(
    "tamper",
    ["wrong_key", "body_changed", "nonce_changed", "ts_changed", "no_prefix", "missing", "not_hex"],
)
def test_a_bad_signature_is_refused_401_and_burns_no_nonce(
    intake: AlertIntake, tamper: str
) -> None:
    body = _body(_alert("aaa111"))
    h = _headers(body, key=bytes(32) if tamper == "wrong_key" else KEY)
    sent = body
    if tamper == "body_changed":
        sent = _body(_alert("bbb222"))
    elif tamper == "nonce_changed":
        h["x-nonce"] = "other-nonce-12345"
    elif tamper == "ts_changed":
        h["x-timestamp"] = str(NOW + 1)
    elif tamper == "no_prefix":
        h["x-signature"] = h["x-signature"].removeprefix("sha256=")
    elif tamper == "missing":
        del h["x-signature"]
    elif tamper == "not_hex":
        h["x-signature"] = "sha256=" + "zz" * 32
    res = intake.receive(h, sent, now=NOW)
    assert (res.code, res.status, res.new) == ("bad_signature", 401, ())
    # The genuine request still works: a forgery never consumed the nonce
    assert intake.receive(_headers(body), body, now=NOW).code == "accepted"


@pytest.mark.parametrize("skew", [-WINDOW_S - 1, WINDOW_S + 1])
def test_a_timestamp_outside_the_window_is_refused(intake: AlertIntake, skew: int) -> None:
    body = _body(_alert("aaa111"))
    res = intake.receive(_headers(body, ts=NOW + skew), body, now=NOW)
    assert (res.code, res.status) == ("stale", 401)


@pytest.mark.parametrize("skew", [-WINDOW_S, WINDOW_S])
def test_the_window_edges_are_inside(intake: AlertIntake, skew: int) -> None:
    body = _body(_alert("aaa111"))
    assert intake.receive(_headers(body, ts=NOW + skew), body, now=NOW).code == "accepted"


def test_a_replayed_nonce_is_refused_even_with_a_valid_signature(intake: AlertIntake) -> None:
    body = _body(_alert("aaa111"))
    assert intake.receive(_headers(body), body, now=NOW).code == "accepted"
    res = intake.receive(_headers(body), body, now=NOW + 5)
    assert (res.code, res.status, res.new) == ("replayed", 409, ())


def test_the_same_alert_twice_makes_one_ticket(intake: AlertIntake) -> None:
    body = _body(_alert("aaa111"), _alert("aaa111"))
    first = intake.receive(_headers(body), body, now=NOW)
    assert (first.new, first.duplicate) == (("aaa111",), ("aaa111",))
    again = _body(_alert("aaa111"), _alert("ccc333"))
    second = intake.receive(_headers(again, nonce="second-nonce-123"), again, now=NOW)
    assert (second.new, second.duplicate) == (("ccc333",), ("aaa111",))


def test_a_refiring_alert_with_a_new_start_is_a_new_ticket(intake: AlertIntake) -> None:
    body = _body(_alert("aaa111"))
    intake.receive(_headers(body), body, now=NOW)
    later = _body(_alert("aaa111", starts="2026-12-22T12:00:00Z"))
    res = intake.receive(_headers(later, nonce="later-nonce-1234"), later, now=NOW)
    assert res.new == ("aaa111",)


def test_an_oversized_body_is_refused_before_any_work(intake: AlertIntake) -> None:
    body = b"x" * (MAX_BODY + 1)
    res = intake.receive(_headers(body), body, now=NOW)
    assert (res.code, res.status) == ("too_large", 413)
    exact = _body(_alert("aaa111"))
    exact += b" " * (MAX_BODY - len(exact))
    assert intake.receive(_headers(exact), exact, now=NOW).code == "accepted"


@pytest.mark.parametrize(
    ("field", "value"),
    [("x-nonce", "short"), ("x-nonce", "bad nonce with spaces"), ("x-timestamp", "12abc")],
)
def test_malformed_headers_are_refused_400(intake: AlertIntake, field: str, value: str) -> None:
    body = _body(_alert("aaa111"))
    h = _headers(body)
    h[field] = value
    assert (intake.receive(h, body, now=NOW).status) == 400


@pytest.mark.parametrize(
    "payload",
    [b"not json", b"[]", b'{"alerts": "x"}', b'{"alerts": [{"fingerprint": ""}]}',
     b'{"alerts": [{"startsAt": "t"}]}'],
)  # fmt: skip
def test_a_signed_but_malformed_payload_is_refused_400(intake: AlertIntake, payload: bytes) -> None:
    res = intake.receive(_headers(payload), payload, now=NOW)
    assert (res.code, res.status, res.new) == ("bad_payload", 400, ())


def test_concurrent_replays_accept_exactly_once(tmp_path: Path) -> None:
    body = _body(_alert("aaa111"))
    h = _headers(body)
    codes: list[str] = []
    lock = threading.Lock()

    def send() -> None:
        own = AlertIntake(tmp_path / "intake.db", KEY)
        try:
            code = own.receive(h, body, now=NOW).code
        finally:
            own.close()
        with lock:
            codes.append(code)

    AlertIntake(tmp_path / "intake.db", KEY).close()
    threads = [threading.Thread(target=send) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(codes) == ["accepted"] + ["replayed"] * 7


def test_a_short_key_is_refused_at_startup(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="32 bytes"):
        AlertIntake(tmp_path / "intake.db", b"short")


def test_a_resolved_message_is_neither_a_new_alert_nor_a_repeat(intake: AlertIntake) -> None:
    firing, resolved = _alert("aaa111"), {**_alert("aaa111"), "status": "resolved"}
    for nonce, alert in (("first-nonce-00001", firing), ("second-nonce-0002", resolved)):
        body = _body(alert)
        res = intake.receive(_headers(body, nonce=nonce), body, now=NOW)
    assert (res.code, res.new, res.duplicate, res.resolved) == ("accepted", (), (), ("aaa111",))


def test_a_resolved_message_that_comes_first_does_not_hide_the_alert(intake: AlertIntake) -> None:
    body = _body({**_alert("aaa111"), "status": "resolved"})
    first = intake.receive(_headers(body, nonce="first-nonce-00001"), body, now=NOW)
    assert (first.new, first.resolved) == ((), ("aaa111",))
    body = _body(_alert("aaa111"))
    late = intake.receive(_headers(body, nonce="second-nonce-0002"), body, now=NOW)
    assert late.new == ("aaa111",)


@pytest.mark.parametrize("status", [None, "", "FIRING", "pending", 1])
def test_an_alert_without_a_known_status_is_refused(intake: AlertIntake, status: object) -> None:
    body = _body({**_alert("aaa111"), "status": status})
    assert intake.receive(_headers(body), body, now=NOW).code == "bad_payload"


def test_a_name_that_is_not_valid_text_does_not_lose_the_other_alerts(tmp_path: Path) -> None:
    intake = AlertIntake(tmp_path / "i.db", KEY)
    body = _body(_alert("good"), {**_alert("odd"), "labels": {"alertname": "\ud800"}})
    assert intake.receive(_headers(body), body, now=NOW).new == ("good", "odd")
    assert {a.name for a in recent_alerts(tmp_path / "i.db")} == {"X", "?"}


@pytest.mark.parametrize("field", ["fingerprint", "startsAt"])
def test_an_id_that_is_not_valid_text_is_refused(intake: AlertIntake, field: str) -> None:
    body = _body({**_alert("aaa111"), field: "\ud800"})
    assert intake.receive(_headers(body), body, now=NOW).code == "bad_payload"


def test_the_alert_list_is_newest_first_and_stops_at_fifty(tmp_path: Path) -> None:
    db = tmp_path / "i.db"
    intake = AlertIntake(db, KEY)
    late, early = _body(_alert("late", "late")), _body(*(_alert(f"f{n}") for n in range(50)))
    intake.receive(_headers(late), late, now=NOW)
    intake.receive(_headers(early, nonce="n0nce-second-one1"), early, now=NOW - 10)
    listed = recent_alerts(db)
    assert len(listed) == 50
    assert listed[0].starts_at == "late"


def test_a_long_alert_name_is_cut(tmp_path: Path) -> None:
    body = _body({**_alert("long"), "labels": {"alertname": "n" * (MAX_NAME + 1)}})
    AlertIntake(tmp_path / "i.db", KEY).receive(_headers(body), body, now=NOW)
    assert recent_alerts(tmp_path / "i.db")[0].name == "n" * MAX_NAME


def test_two_processes_can_upgrade_an_old_database_at_once(tmp_path: Path) -> None:
    db = tmp_path / "old.db"
    other = sqlite3.connect(db, isolation_level=None)
    other.execute(
        "CREATE TABLE intake_alerts (alert_key TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, "
        "starts_at TEXT NOT NULL, received_at INTEGER NOT NULL)"
    )
    other.execute("CREATE TABLE intake_nonces (nonce TEXT PRIMARY KEY, ts INTEGER NOT NULL)")
    other.execute("BEGIN IMMEDIATE")
    other.execute("ALTER TABLE intake_alerts ADD COLUMN name TEXT NOT NULL DEFAULT ''")
    result: list[object] = []

    def upgrade() -> None:
        try:
            result.append(recent_alerts(db))
        except sqlite3.Error as exc:
            result.append(exc)

    thread = threading.Thread(target=upgrade)
    thread.start()
    time.sleep(0.5)  # the second upgrade is now waiting for the first
    other.execute("COMMIT")
    other.close()
    thread.join(timeout=10)
    assert result == [[]]
