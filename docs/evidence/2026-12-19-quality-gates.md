# AI-Ops-Lab test evidence 2026-12-19 (captured 15:30 EST)

## uv run python tools/quality.py
```
PASS  ruff      exit 0
PASS  format    exit 0
PASS  mypy      exit 0
PASS  pytest    exit 0
PASS  semgrep   exit 0
PASS  gitleaks  exit 0
6/6 gates passed
```
## uv run pytest
```
119 passed in 3.41s
```
## uv run python -m triage.retrieval --split dev
```
hit  T-002 expected=ach_return top3=['ach_return', 'unauthorized_debit', 'beneficiary_bank_reject']
hit  T-004 expected=sanctions_hold top3=['sanctions_hold', 'payment_not_received', 'duplicate_payment']
hit  T-005 expected=payment_not_received top3=['payment_not_received', 'missed_cutoff', 'fx_rate_dispute']
hit  T-007 expected=missed_cutoff top3=['missed_cutoff', 'wire_repair', 'stop_payment']
hit  T-013 expected=wire_repair top3=['wire_repair', 'beneficiary_bank_reject', 'missed_cutoff']
split: dev (5 tickets, 5 labeled, AI-drafted labels)
hit@3: 5/5 = 1.000
```
## uv run python -m triage.retrieval --split heldout (guard)
```
refused: held-out split needs --allow-heldout (final scoring only)
exit 2
```
## sha256 of data files
```
9cf92c96764295edb4ac3961476e303340165c502e6505671c75b6f3e7fb6d0f *data/runbooks.json
cb6cc6ca2df2f9c78d1c4be8f384ec466a046000922dbde7dd8f380b41c38d6e *data/splits.json
517bef7dc2443faf2388916c0b8a361831bb12e4078f90ca08ed06ef8d052860 *data/tickets.jsonl
```

## Action-aware policy and banking stub (2026-12-19 16:35)

`uv run python tools/quality.py`
```
PASS  ruff      exit 0
PASS  format    exit 0
PASS  mypy      exit 0
PASS  pytest    exit 0
PASS  semgrep   exit 0
PASS  gitleaks  exit 0
6/6 gates passed
```
`uv run pytest -p no:warnings` -> `194 passed in 3.81s` (stub + contract tests: 44; policy: 30)

Mutants on src/triage/bankstub (scratchpad mut_bank.py, byte-exact restore verified with cmp): 8/8 killed
scope-check-off, invalid-token-accepted, missing-token-passes, 422-not-mapped, 405-code-wrong, no-sort, scheme-ignored, docs-exposed.
Authorize mutants 5/5: category-only, action-only, lookup-escalated, adjust-downgrade, no-approval.

Warning (not a failure): StarletteDeprecationWarning, httpx with starlette.testclient deprecated, suggests httpx2.
Not tested: contract tests against an external server (BANK_CONTRACT_BASE_URL path).

```
4ddac2a3fbce93a1187a26deda681649711f302e24c9d2468896b8f31681b753 *data/bank_stub.json
9dd4c4d57938e2c490df9e903895a3459b33e783349051779b13aafa72832df3 *contracts/bank-stub.openapi.json
```
