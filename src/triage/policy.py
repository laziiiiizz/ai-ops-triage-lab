"""Decide what a recommended action may do, from the category, the action and the top runbook.

The model never chooses a tier. Tables are set for simulation
only; this module returns decisions and never moves money or changes any system.
"""

from dataclasses import dataclass
from enum import IntEnum, StrEnum
from types import MappingProxyType

from triage.schema import TriageResult


class Tier(IntEnum):
    AUTO_READ_ONLY = 0  # lookups only; runs without a person
    ONE_APPROVER = 1  # drafts such as customer replies or trace requests; one approver
    RECOMMEND_ONLY = 2  # money, holds, identity or access; the system only recommends


class PolicyError(LookupError):
    """No tier is defined for the category, so the ticket goes to a person."""


TIER_BY_CATEGORY = MappingProxyType(
    {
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
        # A mislabeled password or access request must still stay with a person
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
)


# Part of the policy version: a new rule closes old cases
TIER_RULE = "strictest of category, action and top runbook"


def tier_for(result: TriageResult) -> Tier:
    try:
        return TIER_BY_CATEGORY[result.category]
    except KeyError:
        raise PolicyError(result.category) from None


def execution_allowed(tier: Tier) -> bool:
    return tier is not Tier.RECOMMEND_ONLY


class Action(StrEnum):
    LOOKUP = "lookup"
    DRAFT_REPLY = "draft_reply"
    TRACE_REQUEST = "trace_request"
    ESCALATE = "escalate"
    RECALL_REQUEST = "recall_request"
    STOP_PAYMENT = "stop_payment"
    ADJUST_FUNDS = "adjust_funds"
    RELEASE_PAYMENT = "release_payment"
    RELEASE_HOLD = "release_hold"


ACTION_TIER = MappingProxyType(
    {
        Action.LOOKUP: Tier.AUTO_READ_ONLY,
        Action.DRAFT_REPLY: Tier.ONE_APPROVER,
        Action.TRACE_REQUEST: Tier.ONE_APPROVER,
        Action.ESCALATE: Tier.ONE_APPROVER,
        Action.RECALL_REQUEST: Tier.RECOMMEND_ONLY,
        Action.STOP_PAYMENT: Tier.RECOMMEND_ONLY,
        Action.ADJUST_FUNDS: Tier.RECOMMEND_ONLY,
        Action.RELEASE_PAYMENT: Tier.RECOMMEND_ONLY,
        Action.RELEASE_HOLD: Tier.RECOMMEND_ONLY,
    }
)


@dataclass(frozen=True, slots=True)
class Decision:
    tier: Tier
    executable: bool
    requires_approval: bool


def authorize(result: TriageResult, action: Action, runbook_category: str | None) -> Decision:
    """The strictest of category, action and top runbook wins; lookups stay tier 0.

    runbook_category is the category of the best-matching runbook, or None if none matched.
    """
    category_tier = tier_for(result)  # unknown category raises before any decision
    action_tier = ACTION_TIER[action]
    # Search does not use the model's label, so it can catch a wrong one
    runbook_tier = TIER_BY_CATEGORY.get(runbook_category or "", Tier.RECOMMEND_ONLY)
    tier = max(category_tier, action_tier, runbook_tier)
    if action_tier is Tier.AUTO_READ_ONLY:
        tier = action_tier
    return Decision(
        tier=tier,
        executable=execution_allowed(tier),
        requires_approval=tier is Tier.ONE_APPROVER,
    )
