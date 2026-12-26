# ADR 0007: The best-matching runbook can only make a case stricter

Status: accepted (2026-12-26).

## Context

The tier of a case came from the category the model picked and the action that category maps to. A valid but wrong label could lower it: a sanctions hold labeled `payment_not_received` got a trace request that one approver could release. The action is simulated and money stays blocked, but a person should handle that ticket.

## Decision

- The tier is the strictest of three: the model's category, the action, and the category of the best-matching runbook.
- Runbook search reads the ticket text, not the model's label, so it can catch a wrong label. No match counts as recommend-only.
- The rule is part of the policy version. Cases opened under the old rule are refused with `policy_changed` and can be opened again after they expire.

## Alternatives

| Option | Why not |
|---|---|
| Keep the label alone | One wrong label is enough to make a case runnable |
| Make every bank category recommend-only | Nothing could be approved, so the approval path would have no use |
| Send every mismatch to human review | Also stops cases where both labels are recommend-only anyway |

## Result

Checked on the 21 bank tickets outside the held-out set, giving each person-only ticket both runnable labels:

| | Before | After |
|---|---|---|
| Person-only tickets that a wrong label makes approvable | 14 of 14 | 0 of 14 |
| Runnable tickets with the right label that can be approved | 7 of 7 | 6 of 7 |

The lost one is T-904: its text matches the unauthorized-debit runbook best, so a person handles it.

## Limits

A wrong label still gets through if search makes the same mistake. The tickets and runbooks were drafted together, so real tickets would match less cleanly.
