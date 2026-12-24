"""An approval records an authorization; nothing runs. Old trails still read and verify."""

from pathlib import Path

import pytest

from triage.audit import load_events, read_jsonl
from triage.workflow import AUTHORIZATION_KINDS, AUTHORIZED, outcome_label

LEGACY = Path(__file__).parents[1] / "docs/evidence/demo-2026-12-19/T-005-recorded.jsonl"


def test_the_new_kind_and_outcome_say_authorization_not_simulation() -> None:
    assert AUTHORIZED == "authorization_recorded"
    assert outcome_label(AUTHORIZED) == "authorized, not executed"


def test_a_trail_written_before_the_rename_still_verifies_and_reads_as_an_authorization() -> None:
    events = load_events(read_jsonl(LEGACY))
    kinds = [e.kind for e in events]
    assert "simulated_action" in kinds
    assert set(kinds) & AUTHORIZATION_KINDS == {"simulated_action"}
    outcome = [e.data["outcome"] for e in events if e.kind == "outcome"][-1]
    assert outcome_label(str(outcome)) == "authorized, not executed"


@pytest.mark.parametrize("other", ["rejected", "human_review", "awaiting_review", "expired"])
def test_other_outcomes_keep_their_own_words(other: str) -> None:
    assert outcome_label(other) == other
