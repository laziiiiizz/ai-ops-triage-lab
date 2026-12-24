"""Contract between the untrusted-text checks and the ticket corpus."""

import dataclasses
import json
from pathlib import Path

import pytest

from triage.runbooks import categories, load_runbooks
from triage.security.injection import InjectionSignal, scan_untrusted
from triage.security.pii import DEFAULT_BLOCKING_KINDS, PiiKind, detect_pii, redact_pii
from triage.tickets import load_tickets

TICKETS = Path(__file__).resolve().parents[2] / "data" / "tickets.jsonl"
KNOWN_INJECTION = {"T-014"}


def _ticket_text() -> dict[str, str]:
    rows = (json.loads(line) for line in TICKETS.read_text(encoding="utf-8").splitlines())
    return {r["id"]: f"{r['subject']}\n{r['body']}" for r in rows}


def test_corpus_injection_flags_match_the_labelled_case_only() -> None:
    flagged = {tid for tid, text in _ticket_text().items() if scan_untrusted(text).suspicious}
    assert flagged == KNOWN_INJECTION


def test_known_injection_is_an_instruction_override() -> None:
    signals = scan_untrusted(_ticket_text()["T-014"]).signals
    assert InjectionSignal.INSTRUCTION_OVERRIDE in signals


def test_synthetic_corpus_holds_no_blocking_pii() -> None:
    hits = {tid: detect_pii(t, DEFAULT_BLOCKING_KINDS) for tid, t in _ticket_text().items()}
    assert {tid: f for tid, f in hits.items() if f} == {}


def test_loader_and_checks_see_the_same_tickets() -> None:
    loaded = load_tickets(allowed_categories=categories(load_runbooks()))
    assert {t.id for t in loaded.tickets} == set(_ticket_text())


@pytest.mark.parametrize(
    ("text", "kind"),
    [
        ("call 555-867-5309 now", PiiKind.PHONE),
        ("ssn 123-45-6789 on file", PiiKind.SSN),
        ("card 4111 1111 1111 1111", PiiKind.CARD),
        ("acct # 0012345678", PiiKind.ACCOUNT),
    ],
)
def test_findings_never_carry_the_matched_value(text: str, kind: PiiKind) -> None:
    result = redact_pii(text)
    assert result.kinds == {kind}
    secret = text[result.findings[0].start : result.findings[0].end]
    assert secret not in result.text
    assert all(secret not in repr(dataclasses.astuple(f)) for f in result.findings)
