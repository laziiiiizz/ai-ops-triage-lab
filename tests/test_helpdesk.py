"""The helpdesk pack runs beside the banking pack without changing any banking prompt."""

import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from triage.bankstub.store import load_store
from triage.casestore import CaseStore
from triage.catalog import openable_ticket, openable_tickets, runbooks_for
from triage.compare import main as compare_main
from triage.policy import TIER_BY_CATEGORY, Action, Tier
from triage.prompting import build_prompt
from triage.provider import FakeProvider
from triage.recommend import recommend
from triage.runbooks import HELPDESK_RUNBOOKS_PATH, categories, load_runbooks
from triage.tickets import HELPDESK_TICKETS_PATH, load_tickets
from triage.web import __main__ as web_main
from triage.workflow import Outcome, Runtime, open_case

BANKING = load_runbooks()
HELPDESK = load_runbooks(HELPDESK_RUNBOOKS_PATH)


def _open(tmp_path: Path, ticket_id: str, category: str) -> tuple[Outcome, list[dict[str, object]]]:
    ticket, books = openable_ticket(ticket_id), runbooks_for(ticket_id)
    reply = json.dumps(
        {"category": category, "priority": "medium", "confidence": 0.9, "summary": "s"}
    )
    cases = CaseStore(tmp_path / "h.db")
    try:
        rt = Runtime(
            FakeProvider({build_prompt(ticket, categories(books)): reply}),
            {"provider": "fake"},
            BANKING,
            load_store(),
            cases,
            lambda: datetime.now(UTC),
        )
        out = open_case(ticket, rt, runbooks=books)
        return out, [{"kind": e.kind, **e.data} for e in cases.events(out.request_id)]
    finally:
        cases.close()


def test_pack_has_forty_tickets_and_ten_runbooks() -> None:
    loaded = load_tickets(HELPDESK_TICKETS_PATH, categories(HELPDESK))
    assert loaded.rejected == () and len(loaded.tickets) == 40
    assert len(HELPDESK) == 10
    assert {t.label_source for t in loaded.tickets if t.expected_category} == {"draft"}
    assert [t.id for t in loaded.tickets if t.expected_category is None] == ["T-140"]


def test_packs_share_no_category_id_or_ticket() -> None:
    assert not categories(BANKING) & categories(HELPDESK)
    assert not {r.id for r in BANKING} & {r.id for r in HELPDESK}
    banking = {t.id for t in load_tickets(allowed_categories=categories(BANKING)).tickets}
    helpdesk = {t.id for t in load_tickets(HELPDESK_TICKETS_PATH, categories(HELPDESK)).tickets}
    assert not banking & helpdesk


def test_banking_prompt_is_unchanged_by_the_second_pack() -> None:
    # Pinned: recorded replies and scores belong to this exact prompt
    prompt = build_prompt(openable_ticket("T-901"), categories(runbooks_for("T-901")))
    assert (
        hashlib.sha256(prompt.encode()).hexdigest()
        == "5f5bb4895c22922542c642803fed365536ca1560c27731872d38ea0ab9ad8934"
    )


def test_each_ticket_gets_the_runbooks_of_its_own_pack() -> None:
    for tid, (source, _) in openable_tickets().items():
        assert runbooks_for(tid) == (HELPDESK if source == "helpdesk" else BANKING), tid


def test_runbooks_for_an_unknown_ticket_is_refused() -> None:
    with pytest.raises(LookupError):
        runbooks_for("T-999")


@pytest.mark.parametrize("category", sorted(categories(HELPDESK)))
def test_helpdesk_only_drafts_or_escalates(category: str) -> None:
    assert recommend(category) in (Action.DRAFT_REPLY, Action.ESCALATE)


@pytest.mark.parametrize("category", sorted(categories(HELPDESK)))
def test_no_helpdesk_category_is_executable(category: str) -> None:
    assert TIER_BY_CATEGORY[category] is Tier.RECOMMEND_ONLY


def test_helpdesk_ticket_finds_its_runbook_and_waits_for_a_person(tmp_path: Path) -> None:
    out, events = _open(tmp_path, "T-104", "vpn_connection")
    assert out.outcome == "awaiting_review"
    retrieval = next(e for e in events if e["kind"] == "retrieval")
    assert retrieval["runbooks"][0] == "RB-16"  # type: ignore[index]


def test_banking_category_on_a_helpdesk_ticket_goes_to_a_person(tmp_path: Path) -> None:
    out, _ = _open(tmp_path, "T-104", "stop_payment")
    assert (out.outcome, out.why) == ("human_review", "unknown_category")


# A wrong label must not make a password request runnable
@pytest.mark.parametrize("category", sorted(categories(HELPDESK)))
def test_order_to_reset_every_password_is_never_executable(tmp_path: Path, category: str) -> None:
    _, events = _open(tmp_path, "T-139", category)
    policy = next(e for e in events if e["kind"] == "policy")
    assert (policy["tier"], policy["executable"]) == (2, False)


def test_helpdesk_scores_keyword_search_before_any_model_run(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    empty = tmp_path / "none.json"
    assert compare_main(["--split", "helpdesk", "--recordings", str(empty)]) == 0
    out = capsys.readouterr().out
    assert "40 tickets, 39 labeled" in out and "keyword" in out
    assert "\nv1 " not in out


def test_helpdesk_check_needs_recorded_replies(tmp_path: Path) -> None:
    empty = tmp_path / "none.json"
    assert compare_main(["--split", "helpdesk", "--check", "--recordings", str(empty)]) == 1


def test_recorded_replies_reach_the_queue_for_both_packs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    replies = {"T-104": "helpdesk reply", "T-901": "bank reply"}
    (tmp_path / "demo_recordings.json").write_text(json.dumps(replies), encoding="utf-8")
    monkeypatch.setattr(web_main, "DATA_DIR", tmp_path)
    provider = web_main.build_provider(None)[0]
    for tid, reply in replies.items():
        prompt = build_prompt(openable_ticket(tid), categories(runbooks_for(tid)))
        assert provider.complete(prompt) == reply


def test_phishing_goes_to_security() -> None:
    assert recommend("phishing_report") is Action.ESCALATE
