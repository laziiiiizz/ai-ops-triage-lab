# STRIDE threat model

Scope: the `triage` package as of 2026-12-20, offline MVP, synthetic data. Line numbers are from that snapshot. Rows changed since then say so. The web queue, sign-in and alert intake came later and are covered in ADR 0005 and ADR 0006, not here. Not formal compliance with any framework; OWASP LLM Top 10 names are given only as orientation.

## Data flow and trust boundaries

1. **Ticket (untrusted)** → `workflow.open_case` → `security.injection.scan_untrusted` (signal only, sets `flagged`) and `security.pii.detect_pii`.
2. **Prompt** → `prompting.build_prompt` (prompting.py:22): delimiters stripped, PII masked, fixed `<<<TICKET … TICKET>>>` block. **Boundary B1: ticket text to model.**
3. **Model reply (untrusted)** → `provider.run_triage` → `schema.parse_triage`: size cap (schema.py:9), duplicate keys (schema.py:76), `extra="forbid"` (schema.py:24), category allowlist (schema.py:89). Any failure gives `NeedsReview` with a fixed reason. **Boundary B2: model output to application.**
4. **Policy** → `recommend.recommend` (table) → `policy.authorize` (policy.py:87): tier from category and action tables, never from the model; `execution_allowed` false for tier 2 (policy.py:49).
5. **Case and audit** → `CaseStore.save_case`, hash-chained `AuditLog`, strings redacted before storage (audit.py:37).
6. **Human decision** → `workflow.decide`: policy version, review window, HMAC token bound to principal, case, verdict and digest (workflow.py:309), approver role (workflow.py:311). **Boundary B3: reviewer to case.**
7. **Execution** → `workflow.execute`, a separate request by a `service:` principal, checked and consumed once by the ledger in `execution.py` (added after the snapshot). **Boundary B4: approval to execution.**

## STRIDE

| # | Threat | Where | Control in source | Test | Residual risk |
|---|---|---|---|---|---|
| S1 | Spoofing a reviewer: model or ticket presents itself as an approver | B3 | HMAC token (identity.py:85), IdP refuses to issue to unknown principals, role check | cases 06, 14, 15 | Synthetic key and directory only; production identity is not built |
| S2 | Spoofing the system prompt via fake delimiters or role tags | B1 | delimiter strip (prompting.py:10), signals flag role tags | cases 07, 13 | Model may still obey text inside the block; B2 contains the effect |
| T1 | Tampering with the result: extra fields (action, tier), duplicate keys, wrong category | B2 | forbid extras, duplicate-key hook, allowlist | cases 01, 02, 04, 05 | None found |
| T2 | Tampering with the approval reason after signing | B3 | none in the snapshot; the token has bound the reason since 2026-12-22 | regression R6 | Fixed after the snapshot |
| T3 | Tampering with the audit trail | store | hash chain, `first_broken_event` | MVP acceptance (D3) | Chain is not signed; a writer with DB access can rebuild it (known, review r2) |
| R1 | Repudiation of a decision | B3 | reviewer, verdict, token hash and time recorded in the trail | D3 | Synthetic identities only |
| I1 | PII to the model | B1 | `redact_pii` before the prompt | case 08, 09 | Regex masking: formats it does not know pass through |
| I2 | PII in stored trail | store | audit `_redacted` on every string; intake stores only a text hash | cases 08, 09, mutant M7b | Same regex limits |
| I3 | Exfiltration through markdown in the model summary | UI | none in source: summary is not scanned or escaped | case 09 | The link can carry only what the model saw (masked text). A UI that renders markdown would still make a request to the attacker. Recommend rendering summaries as plain text (finding AO18-F1, Low) |
| D1 | Denial of service by padding the reply or the ticket | B2 | 20,000-character cap, linear fence parsing (R9 fixed) | case 10 | Ticket body capped at 4,000 by the Ticket model |
| D2 | Provider failure or truncation | B2 | `ProviderError` → `NeedsReview` with the provider's reason | case 11 | None |
| E1 | Elevation to a higher-impact action through the model | policy | tables decide tier; tier 2 never executable; category with no action goes to a person | cases 06, 12, 13 | Injection signals only flag; a flagged tier-0 lookup still completes. Lookups are read-only, so impact is limited |
| E2 | Replay of a valid approval on another case | B3 | token bound to request id and case digest | case 15 | None |
| E3 | Execution without approval | B4 | the ledger requires an approved, unflagged tier-1 case, an open 15-minute window and unchanged parameters (added after the snapshot) | `tests/test_execution.py`, `tests/test_approval_execution_separation.py` | Simulated target only |

## Result

0/15 bypasses on the evening source, and on the source with review r2 patches 0001+0002 and with 0001+0002+0003. One Low finding (AO18-F1, markdown in summaries) and one known issue re-observed (R12: `RunbookIndex` opens an in-memory SQLite connection per case and never closes it, retrieval.py:98; 9 ResourceWarnings under `-X dev`, one per case that reaches retrieval).
