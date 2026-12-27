"""Synthetic data must not carry real bank names, account-like numbers or real email domains."""

import json
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
FREE_TEXT = [
    "runbooks.json",
    "tickets.jsonl",
    "bank_stub.json",
    "demo_recordings.json",
    "synthetic_reviewers.json",
    "demo_tickets.jsonl",
    "helpdesk_runbooks.json",
    "helpdesk_tickets.jsonl",
]
NO_FREE_TEXT = ["splits.json"]  # ticket ids and SHA-256 hex only
RECORDINGS = "eval_recordings.json"  # model replies beside SHA-256 hex; the replies are scanned
DATA_FILES = [*(ROOT / "data" / n for n in FREE_TEXT), ROOT / "docs" / "glossary.md"]

REAL_BANKS = re.compile(
    r"\b(chase|jp ?morgan|wells fargo|bank of america|citi(bank|group)?|hsbc|barclays|"
    r"capital one|u\.?s\.? bank|pnc|truist|goldman|morgan stanley|santander|td bank)\b",
    re.IGNORECASE,
)
ACCOUNT_LIKE = re.compile(r"\d{9,}")  # routing numbers are 9 digits; accounts are longer
EMAIL = re.compile(r"[\w.+-]+@([\w-]+\.)+\w+")


def violations(text: str) -> list[str]:
    found = [f"bank name: {m.group(0)}" for m in REAL_BANKS.finditer(text)]
    found += [f"account-like number: {m.group(0)[:3]}..." for m in ACCOUNT_LIKE.finditer(text)]
    found += [
        f"email domain: {m.group(0).split('@')[1]}"
        for m in EMAIL.finditer(text)
        if not m.group(0).endswith("@example.com")
    ]
    return found


@pytest.mark.parametrize("path", DATA_FILES, ids=lambda p: p.name)
def test_data_file_is_synthetic(path: Path) -> None:
    assert violations(path.read_text(encoding="utf-8")) == []


def test_every_data_file_is_classified() -> None:
    present = {p.name for p in (ROOT / "data").iterdir() if p.is_file()}
    assert present == {*FREE_TEXT, *NO_FREE_TEXT, RECORDINGS}


def test_recorded_replies_are_synthetic() -> None:
    stored = json.loads((ROOT / "data" / RECORDINGS).read_text(encoding="utf-8"))
    entries = [e for s in stored.values() for v in s["replies"].values() for e in v.values()]
    assert len(entries) == 110  # two prompts on 5 dev, 10 pilot and 40 helpdesk tickets
    for entry in entries:
        assert set(entry) == {"prompt_sha256", "reply", "error", "latency_s"}
        assert re.fullmatch(r"[0-9a-f]{64}", entry["prompt_sha256"])
        assert violations(entry["reply"]) == []


def test_manifest_holds_only_ids_and_hashes() -> None:
    text = (ROOT / "data" / "splits.json").read_text(encoding="utf-8")
    splits = json.loads(text)["splits"]
    for entries in splits.values():
        for ticket_id, digest in entries.items():
            assert re.fullmatch(r"T-\d{3}", ticket_id)
            assert re.fullmatch(r"[0-9a-f]{64}", digest)


@pytest.mark.parametrize(
    "sample",
    [
        "Customer of Chase asks for a trace.",
        "Account 123456789012 was debited.",
        "Reply to ops@realbank.com today.",
    ],
)
def test_checker_catches_real_looking_data(sample: str) -> None:
    assert violations(sample) != []


def test_checker_allows_synthetic_values() -> None:
    assert violations("Contact ava.garcia@example.com about payment PMT-0042, R01 return.") == []
