import json
from pathlib import Path

import pytest

from triage.runbooks import RUNBOOKS_PATH, categories, load_runbooks
from triage.splits import (
    SPLITS_PATH,
    Manifest,
    find_leaks,
    load_manifest,
    split_tickets,
    ticket_hash,
    verify_manifest,
)
from triage.tickets import Ticket, load_tickets

ROOT = Path(__file__).resolve().parents[1]


def _tickets() -> tuple[Ticket, ...]:
    return load_tickets(allowed_categories=categories(load_runbooks())).tickets


def test_repo_manifest_matches_ticket_data() -> None:
    assert verify_manifest(_tickets(), load_manifest()) == []


def test_split_sizes_are_frozen() -> None:
    manifest = load_manifest()
    assert {name: len(ids) for name, ids in manifest.splits.items()} == {
        "dev": 5,
        "pilot": 10,
        "heldout": 5,
    }


def test_edited_ticket_breaks_the_manifest() -> None:
    tickets = list(_tickets())
    tickets[0] = tickets[0].model_copy(update={"body": tickets[0].body + " Edited."})
    problems = verify_manifest(tuple(tickets), load_manifest())
    assert problems == [f"{tickets[0].id}: content changed since freeze"]


def test_unassigned_ticket_is_reported() -> None:
    manifest = load_manifest()
    extra = _tickets()[0].model_copy(update={"id": "T-999"})
    assert "T-999: not in any split" in verify_manifest((*_tickets(), extra), manifest)


def test_ticket_in_two_splits_is_reported() -> None:
    m = load_manifest()
    dev_id, dev_hash = next(iter(m.splits["dev"].items()))
    pilot = {**m.splits["pilot"], dev_id: dev_hash}
    broken = Manifest(splits={**m.splits, "pilot": pilot})
    assert f"{dev_id}: in more than one split" in verify_manifest(_tickets(), broken)


def test_missing_ticket_is_reported() -> None:
    tickets = _tickets()
    assert f"{tickets[-1].id}: in manifest but missing from data" in verify_manifest(
        tickets[:-1], load_manifest()
    )


def test_hash_ignores_key_order_but_not_content() -> None:
    t = _tickets()[0]
    assert ticket_hash(t) == ticket_hash(Ticket.model_validate(t.model_dump()))
    assert ticket_hash(t) != ticket_hash(t.model_copy(update={"subject": "Other"}))


def test_split_tickets_returns_only_that_split() -> None:
    dev = split_tickets(_tickets(), load_manifest(), "dev")
    assert {t.id for t in dev} == set(load_manifest().splits["dev"])


def test_unknown_split_name_is_refused() -> None:
    with pytest.raises(KeyError):
        split_tickets(_tickets(), load_manifest(), "train")


def _heldout() -> tuple[Ticket, ...]:
    return split_tickets(_tickets(), load_manifest(), "heldout")


def _prompt_sources() -> dict[str, str]:
    """Everything a model or tuner sees: prompt code, few-shot data, runbooks, dev and pilot."""
    sources = {
        p.name: p.read_text(encoding="utf-8") for p in (ROOT / "src" / "triage").glob("*.py")
    }
    sources["runbooks.json"] = RUNBOOKS_PATH.read_text(encoding="utf-8")
    for fewshot in (ROOT / "data").glob("fewshot*"):
        sources[fewshot.name] = fewshot.read_text(encoding="utf-8")
    for name in ("dev", "pilot"):
        rows = split_tickets(_tickets(), load_manifest(), name)
        sources[f"split:{name}"] = "\n".join(t.model_dump_json() for t in rows)
    return sources


def test_no_heldout_ticket_leaks_into_prompts_fewshot_or_pilot() -> None:
    assert find_leaks(_heldout(), _prompt_sources()) == []


def test_leak_by_id_is_detected() -> None:
    victim = _heldout()[0]
    sources = {"prompt.py": f"Example: see {victim.id} for a typical case."}
    assert find_leaks(_heldout(), sources) == [("prompt.py", victim.id)]


def test_leak_by_copied_text_is_detected() -> None:
    victim = _heldout()[0]
    copied = " ".join(victim.body.split()[:10]).upper()
    sources = {"fewshot.jsonl": f'{{"input": "{copied}"}}'}
    assert find_leaks(_heldout(), sources) == [("fewshot.jsonl", victim.id)]


def test_short_common_phrase_is_not_a_leak() -> None:
    sources = {"prompt.py": "Reply with the payment status and next steps."}
    assert find_leaks(_heldout(), sources) == []


def test_manifest_file_is_committed_json() -> None:
    data = json.loads(SPLITS_PATH.read_text(encoding="utf-8"))
    assert data["frozen_at"] and data["algorithm"].startswith("sha256")
