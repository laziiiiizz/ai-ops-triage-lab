from datetime import UTC, datetime

import pytest

from triage.retrieval import RunbookIndex, build_query, hit_at_k, main
from triage.runbooks import load_runbooks
from triage.tickets import Channel, Ticket


@pytest.fixture(scope="module")
def index() -> RunbookIndex:
    return RunbookIndex(load_runbooks())


def _ticket(i: int, subject: str, body: str, category: str | None) -> Ticket:
    return Ticket(
        id=f"T-{i:03d}",
        channel=Channel.EMAIL,
        subject=subject,
        body=body,
        created_at=datetime(2026, 12, 1, tzinfo=UTC),
        expected_category=category,
        label_source="ai-drafted" if category else None,
    )


def test_each_runbook_is_top_hit_for_its_own_title(index: RunbookIndex) -> None:
    for rb in load_runbooks():
        assert index.search(rb.title, k=1)[0].category == rb.category


def test_stemming_matches_word_forms(index: RunbookIndex) -> None:
    # Only "repair" and "screening" appear in the runbooks; the plurals match through stemming
    assert index.search("repairs", k=1)[0].category == "wire_repair"
    assert index.search("screenings", k=1)[0].category == "sanctions_hold"


@pytest.mark.parametrize(
    "hostile",
    [
        '"unbalanced quote',
        "NEAR(wire repair",
        "title:wire",
        "* OR *",
        "AND OR NOT",
        "x' --",
        "^wire",
    ],
)
def test_fts_syntax_in_ticket_text_cannot_break_the_query(
    index: RunbookIndex, hostile: str
) -> None:
    assert isinstance(index.search(hostile), list)


def test_query_quotes_every_term() -> None:
    assert (
        build_query('Wire "repair" NEAR(beneficiary')
        == '"wire" OR "repair" OR "near" OR "beneficiary"'
    )


def test_stopwords_only_gives_no_query_and_no_hits(index: RunbookIndex) -> None:
    assert build_query("the and of to it") == ""
    assert index.search("the and of to it") == []


def test_k_limits_results_and_scores_are_ranked(index: RunbookIndex) -> None:
    hits = index.search("payment wire beneficiary bank returned", k=3)
    assert len(hits) == 3
    assert [h.score for h in hits] == sorted(h.score for h in hits)


def test_hit_at_k_counts_labeled_tickets_only(index: RunbookIndex) -> None:
    tickets = [
        _ticket(
            1, "Sanctions screening hold", "Payment held by screening for review", "sanctions_hold"
        ),
        _ticket(2, "Hello", "Zebra quantum violin", "fx_rate_dispute"),
        _ticket(3, "Unlabeled", "Wire repair queue", None),
    ]
    result = hit_at_k(index, tickets, k=3)
    assert (result.hits, result.labeled) == (1, 2)
    assert result.rate == pytest.approx(0.5)


def test_hit_at_k_without_labels_is_refused(index: RunbookIndex) -> None:
    with pytest.raises(ValueError):
        hit_at_k(index, [_ticket(1, "Wire", "Repair", None)], k=3)


def test_cli_prints_hit_at_3_on_dev(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--split", "dev"]) == 0
    out = capsys.readouterr().out
    assert "split: dev" in out
    assert "hit@3:" in out


def test_cli_refuses_heldout_without_flag(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--split", "heldout"]) == 2
    assert "held-out" in capsys.readouterr().err
