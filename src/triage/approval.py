"""Human review of a policy decision: who may approve, and what an approval may never do."""

import re
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from triage.policy import Decision, Tier
from triage.security.pii import redact_pii

_HUMAN = re.compile(r"^human:[a-z0-9][a-z0-9._-]{0,63}$")
MIN_REASON, MAX_REASON = 10, 300


class Verdict(StrEnum):
    APPROVE = "approve"
    REJECT = "reject"


class ApprovalError(ValueError):
    """The review was refused; code is a stable value for audit and tests."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True, slots=True)
class Review:
    approver: str
    verdict: Verdict
    reason: str
    at: datetime

    @property
    def approved(self) -> bool:
        return self.verdict is Verdict.APPROVE


def review(
    decision: Decision,
    *,
    requester: str,
    approver: str,
    verdict: Verdict,
    reason: str,
    at: datetime,
) -> Review:
    """Record one person's decision; tier 2 can only be rejected and nobody approves their own."""
    if decision.tier is Tier.AUTO_READ_ONLY:
        raise ApprovalError("no_review_for_tier0")
    if not _HUMAN.fullmatch(approver):
        raise ApprovalError("approver_not_human")
    if approver == requester:
        raise ApprovalError("self_approval")
    # Stored in the approvals table as well as the audit trail, so redact before both
    text = redact_pii(reason.strip()).text
    if not MIN_REASON <= len(text) <= MAX_REASON:
        raise ApprovalError("reason_length")
    if verdict is Verdict.APPROVE and not decision.executable:
        raise ApprovalError("tier2_reject_only")
    return Review(approver, verdict, text, at)
