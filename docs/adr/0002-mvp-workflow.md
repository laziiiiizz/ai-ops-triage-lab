# ADR 0002: MVP case workflow, identities, audit provenance and the action map

Status: decisions 1, 2 and 4 accepted (2026-12-19). Decisions 3 and 5 are implementation choices within them; the action map (5) is checked again once person-made labels exist.

## Context

The pipeline could triage and recommend, but nothing persisted a case, authenticated a reviewer or recorded which model and policy produced a decision. A separate prototype has a full authorization ledger, but its action kinds are IT-ops placeholders and it needs a store-backed ledger and a real verifier before it can be wired in.

## Decisions

| # | Decision | Alternatives considered | Why |
|---|---|---|---|
| 1 | Policy keyed on this project's action names (`triage.policy.Action`); other packages map to them through an adapter | New action kinds in the prototype for every banking action | One source of truth for actions |
| 2 | Synthetic reviewer identities: HMAC token bound to request id, verdict and case digest; roles from a synthetic directory; key from an environment variable | Unauthenticated reviewer name (previous demo); the prototype's signed approvals now | Real authentication shape for MVP tests without claiming production identity. Anyone with the key can mint tokens, so real human approval or recovery stays disabled until a signing design with separate verification is approved |
| 3 | Two-phase case workflow in SQLite: open stores the case and trail; decide checks token, role, policy version and earlier decisions, and commits decision plus events in one `BEGIN IMMEDIATE` transaction | In-memory run (previous demo); the prototype's in-process ledger | Survives restarts; the database repeats the rules (one decision per case, single-use tokens, no self-approval, tier 2 reject-only, append-only rows), so a bypass of the Python checks still fails |
| 4 | Audit provenance per case: provider, model, server version, temperature, max tokens, reasoning effort, timeout, prompt hash, latency, data-file hashes, policy version, request id as correlation id | Model name only | Lets a reviewer reproduce or question any decision; no credentials, tokens or raw ticket text are stored (only hashes and redacted fields) |
| 5 | Action map reviewed against the runbooks: sanctions holds and unauthorized debits escalate; ACH returns and beneficiary rejects draft a reply; FX disputes have no supported action and go to a person | The first map (release_hold for sanctions, adjust_funds for fraud) | The draft contradicted RB-04 ("operations never clears a sanctions hold") and RB-11 (fraud intake first). Ambiguity fails closed |

## Consequences

- A review under a changed policy table is refused (`policy_changed`), so tables can change without silently re-deciding old cases.
- File-level tampering with the database is detected by the hash chain on read, not prevented.

Added after this decision: a case expires after 24 hours without a review, and approved actions run through a durable execution ledger ([ADR 0004](0004-approval-execution-separation.md)).
