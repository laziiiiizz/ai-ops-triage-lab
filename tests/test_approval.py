from datetime import UTC, datetime

import pytest

from triage.approval import ApprovalError, Verdict, review
from triage.policy import Decision, Tier

AT = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)
TIER0 = Decision(Tier.AUTO_READ_ONLY, executable=True, requires_approval=False)
TIER1 = Decision(Tier.ONE_APPROVER, executable=True, requires_approval=True)
TIER2 = Decision(Tier.RECOMMEND_ONLY, executable=False, requires_approval=False)
REASON = "Checked the record and the runbook."


def _review(decision: Decision, **overrides: object) -> object:
    kwargs: dict[str, object] = {
        "requester": "model:triage",
        "approver": "human:dana",
        "verdict": Verdict.APPROVE,
        "reason": REASON,
        "at": AT,
    }
    kwargs.update(overrides)
    return review(decision, **kwargs)  # type: ignore[arg-type]


def test_tier1_approval_by_another_human_is_recorded() -> None:
    r = _review(TIER1)
    assert r.approved  # type: ignore[attr-defined]


def test_tier2_can_be_rejected() -> None:
    r = _review(TIER2, verdict=Verdict.REJECT)
    assert not r.approved  # type: ignore[attr-defined]


@pytest.mark.parametrize(
    ("decision", "overrides", "code"),
    [
        (TIER2, {}, "tier2_reject_only"),
        (TIER0, {}, "no_review_for_tier0"),
        (TIER1, {"approver": "model:triage"}, "approver_not_human"),
        (TIER1, {"approver": "svc:executor"}, "approver_not_human"),
        (TIER1, {"approver": "human:Dana"}, "approver_not_human"),
        (TIER1, {"approver": "human:dana​"}, "approver_not_human"),
        (TIER1, {"requester": "human:dana"}, "self_approval"),
        (TIER1, {"reason": "ok"}, "reason_length"),
        (TIER1, {"reason": "          ok          "}, "reason_length"),
        (TIER1, {"reason": "x" * 301}, "reason_length"),
    ],
)
def test_refusals(decision: Decision, overrides: dict[str, object], code: str) -> None:
    with pytest.raises(ApprovalError) as exc:
        _review(decision, **overrides)
    assert exc.value.code == code


def test_reason_boundaries_are_inclusive() -> None:
    assert _review(TIER1, reason="x" * 10)
    assert _review(TIER1, reason="x" * 300)


def test_reason_is_redacted_before_it_is_stored() -> None:
    r = _review(TIER1, reason="Called the customer on 555-867-5309 to confirm.")
    assert "555-867-5309" not in r.reason  # type: ignore[attr-defined]
    assert "[REDACTED:PHONE]" in r.reason  # type: ignore[attr-defined]


def test_card_number_in_a_reason_is_never_stored() -> None:
    r = _review(TIER1, reason="Matched card 4111 1111 1111 1111 to the payment record.")
    assert "4111" not in r.reason  # type: ignore[attr-defined]
