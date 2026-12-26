import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from triage.demo import KEY_ENV, identity_from_env, main
from triage.identity import LOGIN_TTL
from triage.splits import load_manifest

ROOT = Path(__file__).resolve().parents[1]
RECORDINGS = str(ROOT / "data" / "demo_recordings.json")
REASON = "Checked the payment record and runbook steps."


@pytest.fixture(autouse=True)
def key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(KEY_ENV, "ab" * 32)


def _rid(out: str) -> str:
    return next(line.split(": ")[1] for line in out.splitlines() if line.startswith("request_id"))


def test_open_token_review_verify_end_to_end(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db = str(tmp_path / "c.db")
    assert main(["open", "--db", db, "--ticket", "T-005", "--recordings", RECORDINGS]) == 0
    rid = _rid(capsys.readouterr().out)
    approver = ["--approver", "human:dana.reviewer", "--verdict", "approve"]
    assert main(["token", "--db", db, "--request-id", rid, "--reason", REASON, *approver]) == 0
    token = capsys.readouterr().out.strip()
    review = ["review", "--db", db, "--request-id", rid, "--reason", REASON, "--token", token]
    assert main([*review, *approver]) == 0
    assert "outcome: authorization_recorded" in capsys.readouterr().out
    assert main([*review, "--approver", "human:sam.lead", "--verdict", "approve"]) == 3
    assert main(["verify", "--db", db]) == 0
    assert "chain ok: 1 cases" in capsys.readouterr().out


def test_missing_key_refuses_tokens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    db = str(tmp_path / "c.db")
    main(["open", "--db", db, "--ticket", "T-005", "--recordings", RECORDINGS])
    rid = _rid(capsys.readouterr().out)
    monkeypatch.setenv(KEY_ENV, "")
    args = ["--approver", "human:dana.reviewer", "--verdict", "approve"]
    assert main(["token", "--db", db, "--request-id", rid, "--reason", REASON, *args]) == 1
    assert KEY_ENV in capsys.readouterr().err


def test_login_token_signs_the_principal_in_and_nobody_else(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main(["login-token", "--principal", "human:dana.reviewer"]) == 0
    token = capsys.readouterr().out.strip()
    idp, now = identity_from_env(), datetime.now(UTC)
    assert idp.verify_login(token, "human:dana.reviewer", at=now)
    assert not idp.verify_login(token, "human:sam.lead", at=now)
    assert not idp.verify_login(token, "human:dana.reviewer", at=now + LOGIN_TTL * 2)


@pytest.mark.parametrize(
    ("principal", "key_hex", "message"),
    [("human:nobody", "ab" * 32, "unknown principal"), ("human:dana.reviewer", "", KEY_ENV)],
)
def test_login_token_refuses_unknown_principal_or_missing_key(
    principal: str,
    key_hex: str,
    message: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv(KEY_ENV, key_hex)
    assert main(["login-token", "--principal", principal]) == 1
    captured = capsys.readouterr()
    assert message in captured.err
    assert captured.out == ""


def test_heldout_ticket_is_refused(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    heldout = sorted(load_manifest().splits["heldout"])[0]
    args = ["open", "--db", str(tmp_path / "c.db"), "--ticket", heldout]
    with pytest.raises(SystemExit) as exc:
        main([*args, "--recordings", RECORDINGS])
    assert exc.value.code == 2
    assert "is not a dev, pilot, demo or helpdesk ticket" in capsys.readouterr().err


def test_a_helpdesk_ticket_opens_with_helpdesk_runbooks(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    reply = {"category": "vpn_connection", "priority": "low", "confidence": 0.9, "summary": "s"}
    replies = tmp_path / "replies.json"
    replies.write_text(json.dumps({"T-104": json.dumps(reply)}), encoding="utf-8")
    db = str(tmp_path / "c.db")
    assert main(["open", "--db", db, "--ticket", "T-104", "--recordings", str(replies)]) == 0
    out = capsys.readouterr().out
    assert "outcome: awaiting_review" in out and "RB-16" in out
