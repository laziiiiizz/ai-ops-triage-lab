# ADR 0004: Approval and execution are separate steps

Status: accepted (2026-12-22).

## Context

A reviewer's approval and the simulated action it allows are both security-relevant, but they fail in different ways. An approval can be wrong, late or replayed. An action can be interrupted after its effect has landed. An independent acceptance suite had a strict xfail test expecting `decide` to start the execution itself. The code already had a separate `workflow.execute` step backed by `ExecutionLedger`.

## Decision

- **Approval** (`workflow.decide`) records a durable, audited authorization: who, which case digest, which verdict, and the reason, signed into the token (R6). It never touches the execution ledger and never produces an external effect.
- **Execution** (`workflow.execute`) is its own request, made by a `service:` principal. The ledger checks, in one `BEGIN IMMEDIATE` transaction:
  - an approved, unflagged decision exists;
  - the immutable parameter digest matches;
  - the 15-minute authorization window is open;
  - the authorization has not been consumed.

  It then consumes the authorization atomically before the effect.
- **Uncertain outcomes** (a lease expires mid-run) are settled by `recover_stale` and `reconcile` reading the target, never by retrying an action that may have completed. A run still `PENDING` when its authorization runs out is marked `FAILED` by `recover_stale`; it never started, so no effect can exist.

## Alternatives

| Option | For | Against |
|---|---|---|
| Separate steps (chosen) | Clear authorization boundary; the executor re-checks everything; failed or uncertain runs are reconciled without touching the approval; each step is audited on its own | Two calls instead of one |
| Approval executes immediately | One call | Approval code gains side effects; a crash between decision commit and effect leaves ambiguity inside the approval path; no point to re-check expiry or conflicts |

## Consequences

- That suite's `test_success_approval_itself_creates_the_execution` stays as a strict xfail with the reason recorded. If approval ever writes to the ledger, the run fails.
- `tests/test_approval_execution_separation.py` checks two things. Approval alone leaves the ledger empty. Non-service, expired and replayed execute requests are refused without an effect.

## Verification

`uv run pytest tests/test_approval_execution_separation.py tests/test_execute.py tests/independent tests/test_failure_recovery.py`. Mutants that let a human principal execute or stretch the authorization window are killed.
