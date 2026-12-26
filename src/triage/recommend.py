"""The next step suggested for each category, reviewed against the runbooks.

A suggestion never grants anything: policy.authorize still decides the tier. A category
without a supported action returns None, and the case goes to a person.
"""

import hashlib
import json
from collections.abc import Mapping
from types import MappingProxyType

from triage.policy import ACTION_TIER, TIER_BY_CATEGORY, TIER_RULE, Action

RECOMMENDED_ACTION: Mapping[str, Action | None] = MappingProxyType(
    {
        "wire_repair": Action.RELEASE_PAYMENT,  # RB-01: release after correction and 4-eyes check
        "ach_return": Action.DRAFT_REPLY,  # RB-02: notify the originator
        "duplicate_payment": Action.RECALL_REQUEST,  # RB-03
        "sanctions_hold": Action.ESCALATE,  # RB-04: operations never clears a sanctions hold
        "incorrect_amount": Action.ADJUST_FUNDS,  # RB-06
        "beneficiary_bank_reject": Action.DRAFT_REPLY,  # RB-08: funds return; no resend
        "recall_request": Action.RECALL_REQUEST,  # RB-09
        "fx_rate_dispute": None,  # RB-10: outcome depends on quote evidence and limits
        "unauthorized_debit": Action.ESCALATE,  # RB-11: fraud intake, never a refund
        "stop_payment": Action.STOP_PAYMENT,  # RB-12
        "payment_not_received": Action.TRACE_REQUEST,  # RB-05
        "missed_cutoff": Action.DRAFT_REPLY,  # RB-07
        "password_reset": Action.DRAFT_REPLY,  # RB-13: identity check first
        "account_lockout": Action.DRAFT_REPLY,  # RB-14
        "mfa_device_change": Action.DRAFT_REPLY,  # RB-15
        "vpn_connection": Action.DRAFT_REPLY,  # RB-16
        "email_delivery": Action.DRAFT_REPLY,  # RB-17
        "access_request": Action.DRAFT_REPLY,  # RB-18
        "software_install": Action.DRAFT_REPLY,  # RB-19
        "hardware_fault": Action.DRAFT_REPLY,  # RB-20
        "printer_scanner": Action.DRAFT_REPLY,  # RB-21
        "phishing_report": Action.ESCALATE,  # RB-22: security handles it
    }
)


def recommend(category: str) -> Action | None:
    """Unknown or unsupported categories fail closed to None."""
    return RECOMMENDED_ACTION.get(category)


def policy_version() -> str:
    """SHA-256 of the tables and the tier rule; reviews under a changed policy fail."""
    tables = {
        "tier_by_category": {k: int(v) for k, v in TIER_BY_CATEGORY.items()},
        "action_tier": {k.value: int(v) for k, v in ACTION_TIER.items()},
        "tier_rule": TIER_RULE,
        "recommended": {k: (v.value if v else None) for k, v in RECOMMENDED_ACTION.items()},
    }
    body = json.dumps(tables, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(body.encode("ascii")).hexdigest()
