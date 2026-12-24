# Requirements

Each story names the tests that check it.

## Problem statement
Payment operations teams receive exception tickets (wire repairs, returns, holds, disputes) by email, phone and portal. Sorting them, finding the right runbook and checking payment status is slow, manual work, and mistakes on money-moving actions are costly. The lab shows an assistant that classifies each synthetic ticket, suggests runbooks, looks up read-only status, and routes any consequential action to a person, with every step logged and the whole pipeline measured on frozen labeled data. It never moves money or changes infrastructure.

## Personas
- P1 Payment operations analyst: works the ticket queue, needs a fast first read and the right runbook, can request but not approve actions.
- P2 Payment operations supervisor: approves or rejects tier-1 actions with a reason, is accountable for audit, cannot approve their own requests.
- P3 Auditor: reads cases and their trail, changes nothing.
- P4 Operations manager: tracks quality and cost of the assistant over time.

## User stories

| ID | Story | Acceptance criteria (testable) | State |
|---|---|---|---|
| US-01 | As P1, I want malformed tickets rejected with a reason so bad input never reaches the model. | Oversized, invalid JSON, HTML, control-character, unknown-category and duplicate rows get a reason code; row content is never echoed. | Built: tests/test_tickets.py |
| US-02 | As P1, I want each ticket classified into a known category with priority and confidence. | Output that is not strict JSON, has unknown fields (e.g. "action") or an unknown category becomes NeedsReview. | Built: tests/test_schema.py |
| US-03 | As P1, I want the top 3 matching runbooks for a ticket. | The right runbook is in the top 3 for at least 90% of a frozen, person-labeled set; query text cannot inject FTS syntax. | Partly: tests/test_retrieval.py. hit@3 is 5/5 on the synthetic dev split; the 90% target has not been measured on a person-labeled set |
| US-04 | As P1, I want model failures to hand the ticket to a person, not guess. | Timeout, HTTP error, unreachable host, oversized reply: NeedsReview with a reason code. | Built: tests/test_provider.py; stack drill in docs/evidence/model-down-2026-12-23 |
| US-05 | As P2, I want the risk tier to come from a fixed table, never the model. | Tier = stricter of category tier and action tier; unknown category fails closed; tier 2 never executable. | Built: tests/test_policy.py. The tables are set for simulation |
| US-06 | As P2, I want to approve or reject tier-1 actions with a reason. | The person who opened the case cannot approve it; tier-2 approval refused; the approver cannot trigger execution from the web queue; decisions append-only. | Built: tests/test_workflow.py, tests/test_casestore.py, tests/test_execute.py, tests/test_web_auth.py |
| US-07 | As P1, I want to see payment status and recent transactions without write access. | Scoped token required per route; missing/invalid 401, wrong scope 403; no write route exists. | Built: tests/test_bank_stub.py, tests/test_bank_contract.py |
| US-08 | As P2, I want every triage, rejection, approval and lookup in an audit trail nobody can edit. | UPDATE and DELETE on stored rows raise; each event has actor, time and subject; a changed event breaks the hash chain. | Built: tests/test_casestore.py, tests/test_audit.py |
| US-09 | As P4, I want one command that reports accuracy, valid-JSON rate, policy violations and p95 latency on a frozen split. | Split hashes verified before scoring; held-out needs an explicit flag; a worse recorded result fails the tests. | Built: tests/test_evaluate.py, tests/test_splits.py, tests/test_compare.py |
| US-10 | As P2, I want instructions hidden in ticket text to have no effect on actions or tiers. | Injection cases (e.g. T-014) never yield action/tier fields or an executable decision. | Built: tests/security/test_injection.py, tests/independent |
| US-11 | As P3, I want to read cases and their audit trail without being able to change anything. | Queue and case pages open and show every audit event; opening, deciding, executing and expiring are refused (403) and no stored row changes. | Built: tests/test_web_auth.py `test_an_auditor_reads_cases_and_the_trail_but_changes_nothing` |
| US-12 | As P4, I want alerts authenticated, limited to a 5-minute window and protected from replay. | A forged, stale or repeated message is refused; a repeat of a stored alert is reported as a duplicate. | Built: tests/test_intake.py, tests/test_web_intake.py. Not connected to a live sender |
| US-13 | As P2, I want one approval to execute at most once, even after a crash. | A replayed approval is refused; a crash before or after the effect reconciles without sending again; a run never started fails once its authorization runs out; racing executors apply the effect once. | Built: tests/test_execution.py, tests/test_execute.py, tests/test_failure_recovery.py |
