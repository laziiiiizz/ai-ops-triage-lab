# Database design

The code is the only copy of the DDL, so this page names the tables and rules and says where each one lives.

One SQLite file holds everything. Tickets are not stored: they stay in the data files, and a case keeps the ticket ID and hashes.

## Tables

| Table | One row is | Can change? | Defined in |
|---|---|---|---|
| `cases` | A ticket opened for review: action, tier, the proposing model, the person who opened it, policy version, digest, review deadline | No | `src/triage/casestore.py` |
| `approvals` | The single decision on a case: approver, verdict, reason, token hash | No | `src/triage/casestore.py` |
| `audit_log` | One event on a case, linked to the previous one by hash | No | `src/triage/casestore.py` |
| `active_cases` | A ticket that has a case waiting for a reviewer | Yes, it is an index | `src/triage/casestore.py` |
| `executions` | An approval that was used, with its idempotency key and deadline | No | `src/triage/execution.py` |
| `execution_events` | One state change of an execution | No | `src/triage/execution.py` |
| `sim_effects` | A simulated effect; the key makes a repeat impossible | No | `src/triage/execution.py` |
| `web_sessions` | A signed-in browser session (hashed ID) | Yes | `src/triage/web/session.py` |
| `web_login_tokens_used` | A login token that was already used (hashed) | Rows are only added | `src/triage/web/session.py` |
| `intake_nonces` | A signed alert message already seen, kept for the replay window | Yes, old rows are removed | `src/triage/intake.py` |
| `intake_alerts` | An alert received; spots repeats and fills the list on the queue page | Rows are only added | `src/triage/intake.py` |

"No" means a trigger refuses UPDATE and DELETE. The other tables have no such trigger.

## Rules the database enforces itself

The workflow checks these first. The database repeats them, so a bug in the Python code cannot store a bad decision.

| Rule | How | Test |
|---|---|---|
| Decisions and the trail cannot be edited or deleted | Triggers | `test_casestore.py::test_rows_are_append_only` |
| One decision per case, and a review token works once | Primary key and unique token hash | `test_casestore.py::test_one_decision_per_case_and_tokens_are_single_use` |
| Neither the model nor the person who opened a case approves it; tier 2 can only be rejected | Triggers on `approvals` | `test_casestore.py::test_database_repeats_review_rules`, `test_casestore.py::test_a_store_from_before_openers_refuses_the_opener_after_migration` |
| No decision after the review deadline | Trigger on `approvals` | `test_casestore.py::test_database_refuses_decisions_after_the_window` |
| An action is never stored below its policy tier | Trigger on `cases` | `test_casestore.py::test_action_cannot_be_stored_below_its_policy_tier` |
| Execution states move only along the allowed steps | Trigger on `execution_events` | `test_execution.py::test_database_enforces_the_transition_table` |
| Two writers at once produce one decision | `BEGIN IMMEDIATE` | `test_casestore.py::test_concurrent_reviewers_produce_exactly_one_decision` |
| A ticket runs once, even if two of its cases are approved | Checked in `ExecutionLedger.consume` under the write lock | `test_duplicates.py::test_two_approved_cases_of_one_ticket_run_once` |
| A trail is read and extended under one write lock | `CaseStore.append_built` | `test_failure_recovery.py::test_a_refusal_overtaken_after_every_read_is_still_recorded` |

## Limits

- Triggers stop ordinary SQL. Someone with write access to the file can remove a trigger or replace the file.
- The hash chain shows an edit made without recomputing the hashes. Someone who can rewrite the whole chain can hide a change, because no copy of the last hash is kept elsewhere.
- SQLite allows one writer at a time. A write that waits longer than five seconds is refused, not lost silently.
- Decisions are final; there is no correction record yet. Only finished sessions and old alert nonces are removed; cases are kept indefinitely.
