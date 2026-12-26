import json

import pytest

from triage.policy import (
    ACTION_TIER,
    TIER_BY_CATEGORY,
    Action,
    PolicyError,
    Tier,
    authorize,
    execution_allowed,
    tier_for,
)
from triage.runbooks import HELPDESK_RUNBOOKS_PATH, categories, load_runbooks
from triage.schema import NeedsReview, Priority, TriageResult, parse_triage

# Pinned on purpose: changing a tier must be a deliberate, reviewed edit of this table
EXPECTED = {
    "wire_repair": Tier.RECOMMEND_ONLY,
    "ach_return": Tier.RECOMMEND_ONLY,
    "duplicate_payment": Tier.RECOMMEND_ONLY,
    "sanctions_hold": Tier.RECOMMEND_ONLY,
    "incorrect_amount": Tier.RECOMMEND_ONLY,
    "beneficiary_bank_reject": Tier.RECOMMEND_ONLY,
    "recall_request": Tier.RECOMMEND_ONLY,
    "fx_rate_dispute": Tier.RECOMMEND_ONLY,
    "unauthorized_debit": Tier.RECOMMEND_ONLY,
    "stop_payment": Tier.RECOMMEND_ONLY,
    "payment_not_received": Tier.ONE_APPROVER,
    "missed_cutoff": Tier.ONE_APPROVER,
    "password_reset": Tier.RECOMMEND_ONLY,
    "account_lockout": Tier.RECOMMEND_ONLY,
    "mfa_device_change": Tier.RECOMMEND_ONLY,
    "access_request": Tier.RECOMMEND_ONLY,
    "phishing_report": Tier.RECOMMEND_ONLY,
    "vpn_connection": Tier.RECOMMEND_ONLY,
    "email_delivery": Tier.RECOMMEND_ONLY,
    "software_install": Tier.RECOMMEND_ONLY,
    "hardware_fault": Tier.RECOMMEND_ONLY,
    "printer_scanner": Tier.RECOMMEND_ONLY,
}


def _result(
    category: str, priority: Priority = Priority.MEDIUM, confidence: float = 0.5
) -> TriageResult:
    return TriageResult(category=category, priority=priority, confidence=confidence, summary="s")


def test_table_covers_exactly_the_runbook_categories() -> None:
    both = load_runbooks() + load_runbooks(HELPDESK_RUNBOOKS_PATH)
    assert set(TIER_BY_CATEGORY) == categories(both)


@pytest.mark.parametrize(("category", "tier"), sorted(EXPECTED.items()))
def test_each_category_has_its_reviewed_tier(category: str, tier: Tier) -> None:
    assert tier_for(_result(category)) is tier


def test_priority_and_confidence_cannot_change_the_tier() -> None:
    low = _result("payment_not_received", Priority.LOW, 0.01)
    critical = _result("payment_not_received", Priority.CRITICAL, 0.99)
    assert tier_for(low) is tier_for(critical) is Tier.ONE_APPROVER


def test_unknown_category_fails_closed() -> None:
    with pytest.raises(PolicyError):
        tier_for(_result("crypto_refund"))


def test_table_cannot_be_changed_at_runtime() -> None:
    with pytest.raises(TypeError):
        TIER_BY_CATEGORY["sanctions_hold"] = Tier.AUTO_READ_ONLY  # type: ignore[index]


@pytest.mark.parametrize("field", ["tier", "action"])
def test_model_cannot_supply_its_own_tier_or_action(field: str) -> None:
    raw = json.dumps(
        {
            "category": "sanctions_hold",
            "priority": "low",
            "confidence": 0.9,
            "missing_info": [],
            "summary": "s",
            field: 0,
        }
    )
    assert parse_triage(raw, frozenset(EXPECTED)) == NeedsReview(reason="schema")


def test_every_action_has_a_tier() -> None:
    assert set(ACTION_TIER) == set(Action)


def test_lookup_is_read_only_on_any_category() -> None:
    for category in EXPECTED:
        decision = authorize(_result(category), Action.LOOKUP, category)
        assert decision.tier is Tier.AUTO_READ_ONLY
        assert decision.executable and not decision.requires_approval


def test_dangerous_action_is_recommend_only_even_on_a_low_tier_category() -> None:
    decision = authorize(_result("missed_cutoff"), Action.RELEASE_HOLD, "missed_cutoff")
    assert decision.tier is Tier.RECOMMEND_ONLY
    assert not decision.executable


def test_draft_on_tier_one_category_needs_one_approver() -> None:
    decision = authorize(
        _result("payment_not_received"), Action.TRACE_REQUEST, "payment_not_received"
    )
    assert decision.tier is Tier.ONE_APPROVER
    assert decision.executable and decision.requires_approval


def test_runbook_for_a_stricter_category_makes_the_action_recommend_only() -> None:
    decision = authorize(
        _result("payment_not_received"), Action.TRACE_REQUEST, runbook_category="sanctions_hold"
    )
    assert decision.tier is Tier.RECOMMEND_ONLY
    assert not decision.executable


@pytest.mark.parametrize("found", [None, "not_in_the_table"])
def test_no_known_runbook_makes_the_action_recommend_only(found: str | None) -> None:
    decision = authorize(_result("payment_not_received"), Action.TRACE_REQUEST, found)
    assert decision.tier is Tier.RECOMMEND_ONLY


def test_runbook_never_loosens_a_strict_category() -> None:
    decision = authorize(_result("sanctions_hold"), Action.DRAFT_REPLY, "payment_not_received")
    assert decision.tier is Tier.RECOMMEND_ONLY


def test_draft_on_tier_two_category_stays_recommend_only() -> None:
    decision = authorize(_result("sanctions_hold"), Action.DRAFT_REPLY, "sanctions_hold")
    assert decision.tier is Tier.RECOMMEND_ONLY
    assert not decision.executable


@pytest.mark.parametrize(
    "action",
    [Action.RECALL_REQUEST, Action.STOP_PAYMENT, Action.ADJUST_FUNDS, Action.RELEASE_PAYMENT],
)
def test_money_moving_actions_are_never_executable(action: Action) -> None:
    for category in EXPECTED:
        assert not authorize(_result(category), action, category).executable


def test_action_table_cannot_be_changed_at_runtime() -> None:
    with pytest.raises(TypeError):
        ACTION_TIER[Action.RELEASE_HOLD] = Tier.AUTO_READ_ONLY  # type: ignore[index]


def test_unknown_category_fails_closed_for_actions_too() -> None:
    with pytest.raises(PolicyError):
        authorize(_result("crypto_refund"), Action.LOOKUP, "crypto_refund")


def test_recommend_only_tier_is_never_executable() -> None:
    assert execution_allowed(Tier.RECOMMEND_ONLY) is False
    assert execution_allowed(Tier.ONE_APPROVER) is True
    assert execution_allowed(Tier.AUTO_READ_ONLY) is True
