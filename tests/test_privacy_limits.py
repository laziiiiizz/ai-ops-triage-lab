"""Customer identifiers stay out of the prompt and the stored files; text length is bounded."""

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from pydantic import ValidationError

from triage.bankstub.store import load_store
from triage.casestore import CaseStore
from triage.prompting import build_prompt
from triage.runbooks import categories, load_runbooks
from triage.schema import MAX_RAW_CHARS
from triage.tickets import Channel, Ticket
from triage.workflow import Runtime, open_case

NOW = datetime(2026, 12, 23, tzinfo=UTC)
RUNBOOKS = load_runbooks()
ALLOWED = categories(RUNBOOKS)
SECRETS = (
    "4111 1111 1111 1111",
    "GB82 WEST 1234 5698 7654 32",
    "0012345678",
    "123-45-6789",
    "pat.doe@corp.test",
)


def _ticket(body: str, subject: str = "Payment missing") -> Ticket:
    return Ticket(id="T-901", channel=Channel.EMAIL, subject=subject, body=body, created_at=NOW)


class Echo:
    """A model that repeats every identifier back in its summary."""

    def __init__(self, reply: str) -> None:
        self.reply = reply
        self.prompts: list[str] = []

    def complete(self, prompt: str) -> str:
        self.prompts.append(prompt)
        return self.reply


def test_identifiers_reach_neither_the_model_nor_the_database(tmp_path: Path) -> None:
    card, iban, account, ssn, email = SECRETS
    text = f"Card {card}, IBAN {iban}, account {account}, SSN {ssn}, mail {email}."
    reply = {
        "category": "payment_not_received",
        "priority": "medium",
        "summary": text,
        "missing_info": [f"confirm account {account}"],
        "confidence": 0.9,
    }
    model = Echo(json.dumps(reply))
    store = CaseStore(tmp_path / "cases.db")
    try:
        rt = Runtime(
            provider=model,
            provenance={"provider": "fake", "model": "echo"},
            runbooks=RUNBOOKS,
            bank=load_store(),
            cases=store,
            clock=lambda: NOW,
        )
        open_case(_ticket(text, subject=f"Acct # {account}"), rt)
        # Read before close as well: recent rows can live only in the write-ahead log
        stored = b"".join(p.read_bytes() for p in tmp_path.iterdir())
    finally:
        store.close()
    stored += b"".join(p.read_bytes() for p in tmp_path.iterdir())
    assert len(model.prompts) == 1
    assert b"T-901" in stored
    for secret in SECRETS:
        assert secret not in model.prompts[0]
        assert secret.encode() not in stored


@pytest.mark.parametrize(("field", "limit"), [("subject", 200), ("body", 4_000)])
def test_ticket_text_is_accepted_up_to_its_limit_only(field: str, limit: int) -> None:
    text = {"subject": "s", "body": "b"}
    _ticket(**{**text, field: "x" * limit})
    with pytest.raises(ValidationError, match=field):
        _ticket(**{**text, field: "x" * (limit + 1)})


def test_the_longest_ticket_still_fits_the_prompt_limit_after_masking() -> None:
    # Masking a short address makes the text longer, so this is the worst case
    body = ("a@b.co " * 600)[:4_000]
    prompt = build_prompt(_ticket(body, subject="a@b.co " * 28), ALLOWED)
    assert "a@b.co" not in prompt
    assert 2 * 4_200 < len(prompt) <= MAX_RAW_CHARS
