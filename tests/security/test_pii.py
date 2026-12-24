"""PII detector/redactor tests. Synthetic values only."""

from __future__ import annotations

import hashlib

import pytest

from triage.security.pii import (
    DEFAULT_BLOCKING_KINDS,
    PiiBlockedError,
    PiiKind,
    detect_pii,
    iban_valid,
    luhn_valid,
    redact_pii,
    scan_or_block,
)

pytestmark = pytest.mark.security


@pytest.mark.parametrize(
    ("text", "kind"),
    [
        ("mail jane.roe@example.com now", PiiKind.EMAIL),
        ("card 4111 1111 1111 1111", PiiKind.CARD),
        ("card 4111-1111-1111-1111", PiiKind.CARD),
        ("ssn 900-12-3456", PiiKind.SSN),
        ("ssn 000 12 3456", PiiKind.SSN),
        ("call (315) 555-0142", PiiKind.PHONE),
        ("call +1 315.555.0199", PiiKind.PHONE),
        ("call 555-0101", PiiKind.PHONE),
        ("iban GB82 WEST 1234 5698 7654 32", PiiKind.IBAN),
        ("iban DE89370400440532013000", PiiKind.IBAN),
        ("account no: 00012345678", PiiKind.ACCOUNT),
        ("acct #9988776655", PiiKind.ACCOUNT),
        ("host 192.0.2.10", PiiKind.IPV4),
    ],
)
def test_detects_each_kind(text: str, kind: PiiKind) -> None:
    assert [f.kind for f in detect_pii(text)] == [kind]


def test_full_width_digits_are_detected() -> None:
    # Obfuscation via non-ASCII digits must not bypass the card check.
    full_width = "".join(chr(0xFF10 + int(d)) for d in "4111111111111111")
    assert detect_pii(f"card {full_width}")[0].kind is PiiKind.CARD


@pytest.mark.parametrize(
    "text",
    [
        "TKT-1001 RB-001 job-4410 2026-12-19 09:10",
        "order ref 1234567812345678",  # fails Luhn
        "iban GB00 WEST 1234 5698 7654 32",  # fails mod-97
        "version 2.10",
        "exit code 2 after 300 seconds",
    ],
)
def test_no_false_positive_on_ops_text(text: str) -> None:
    assert detect_pii(text, DEFAULT_BLOCKING_KINDS) == ()


def test_hex_digest_is_not_a_card() -> None:
    for i in range(500):
        digest = hashlib.sha256(str(i).encode()).hexdigest()
        assert not any(f.kind is PiiKind.CARD for f in detect_pii(digest))


def test_luhn_and_iban_helpers() -> None:
    assert luhn_valid("4111111111111111")
    assert not luhn_valid("4111111111111112")
    assert not luhn_valid("4111")
    assert iban_valid("GB82WEST12345698765432")
    assert not iban_valid("GB82WEST12345698765433")
    assert not iban_valid("short")


def test_iban_digits_not_double_reported_as_card() -> None:
    kinds = [f.kind for f in detect_pii("GB82 WEST 1234 5698 7654 32")]
    assert kinds == [PiiKind.IBAN]


def test_redaction_replaces_values_and_keeps_rest() -> None:
    src = "Pat at pat.example@example.org or (315) 555-0142, card 4111111111111111."
    res = redact_pii(src)
    assert res.text == "Pat at [REDACTED:EMAIL] or [REDACTED:PHONE], card [REDACTED:CARD]."
    assert res.kinds == {PiiKind.EMAIL, PiiKind.PHONE, PiiKind.CARD}


def test_findings_do_not_carry_values() -> None:
    finding = detect_pii("ssn 900-12-3456")[0]
    assert "900" not in repr(finding)


def test_redaction_is_idempotent() -> None:
    once = redact_pii("x jane.roe@example.com 4111111111111111").text
    assert redact_pii(once).text == once


def test_kind_filter() -> None:
    assert detect_pii("192.0.2.1 jane.roe@example.com", frozenset({PiiKind.IPV4}))[0].kind is (
        PiiKind.IPV4
    )


def test_scan_or_block() -> None:
    assert scan_or_block("host 192.0.2.10 down") == "host 192.0.2.10 down"
    with pytest.raises(PiiBlockedError) as err:
        scan_or_block("ssn 900-12-3456 and jane.roe@example.com")
    assert err.value.kinds == {PiiKind.SSN, PiiKind.EMAIL}
    assert "900-12" not in str(err.value)
