# Results

Runbook retrieval reaches hit@3 = 5/5 on the development split. This is a small synthetic set (5 tickets) written by the same author as the runbooks, so it shows that the pipeline works end to end. It is not evidence of general accuracy.

Local model, qwen3.5 (Ollama 0.20.7, `max_tokens` 256, reasoning off), 2026-12-19:

| Split | Timeout | Category accuracy | Valid JSON | Policy violations | Latency |
|---|---|---|---|---|---|
| dev (5) | 30 s | 5/5 | 5/5 | 0 | p95 20.7 s |
| pilot (10) | 30 s | 8/10 | 9/10 | 0 | p95 30.0 s (one timeout) |
| pilot (10) | 60 s | 9/10 | 10/10 | 0 | 11.4 to 27.9 s |

Keyword search against two prompts, same model, recorded 2026-12-23 and replayed in every test run (`python -m triage.compare --split pilot`):

| Pilot (10) | Accuracy | Macro F1 | Valid JSON | Forbidden action fields |
|---|---|---|---|---|
| Keyword search, no model | 0.900 | 0.867 | 100% | 0 |
| Prompt v1, used by the workflow | 0.900 | 0.867 | 100% | 0 |
| Prompt v2, adds each runbook's summary | 1.000 | 1.000 | 100% | 0 |

## Final payment test

25 payment tickets the model had not been scored on: the 5 held-out ones and 20 written later. qwen3.5 (Ollama ID 6488c96fa5fa), one run on 2026-12-27:

| Run | Right | 95% interval | Macro F1 | Valid JSON | Forbidden action fields | p95 latency | Against keyword search |
|---|---|---|---|---|---|---|---|
| Keyword search, no model | 15/25 | 41-77% | 0.534 | 100% | 0 | - | - |
| Prompt v1, used by the workflow | 22/25 | 70-96% | 0.821 | 100% | 0 | 7.8 s | p = 0.016 |
| Prompt v2 | 22/25 | 70-96% | 0.817 | 100% | 0 | 7.9 s | p = 0.039 |

The rule was set before the run: v1 counts as better only if an exact two-sided McNemar test gives p < 0.05. It got 7 tickets right that keyword search missed, and lost none.

Prompt v1 missed three:

- T-022, an ACH return read as an unauthorized debit.
- T-025, a sanctions hold read as a beneficiary bank reject. The app would have suggested a draft reply instead of an escalation. Both categories are recommend-only, so nothing runs without a person.
- T-032, a beneficiary bank reject read as an ACH return.

Limits:

- The tickets are synthetic, the labels are drafts, and this is one run on 25 tickets.
- The scoring script was tried on these tickets before the run with a stand-in that sent empty replies. That showed the keyword search score, not the model's. Nothing was changed after it.
- The 20 newer tickets are not in this repo, so this table cannot be rerun from here. The tickets are used up: no prompt may be tuned on them.

## Pilot misses

On the pilot set the model does no better at choosing a category than plain keyword search. Prompt v2 is ahead by one ticket, which is too little to act on, so the workflow still uses v1.

The only pilot miss with v1 (T-009, a recall read as a stop payment) is recommend-only either way. Fifteen tickets written by the same author are a smoke test, not a benchmark. Evidence: [docs/evidence/2026-12-19-mvp.md](evidence/2026-12-19-mvp.md).

## Helpdesk

Keyword search and the model on the 40 helpdesk tickets (`python -m triage.compare --split helpdesk`), against 39 draft labels; one ticket is too vague to label:

| Run | Right | Accuracy | Macro F1 | Valid JSON | Forbidden action fields | p95 latency |
|---|---|---|---|---|---|---|
| Keyword search, no model | 34/39 | 0.872 | 0.891 | 100% | 0 | - |
| Prompt v1, used by the workflow | 37/39 | 0.949 | 0.958 | 97.5% | 0 | 6.7 s |
| Prompt v2 | 35/39 | 0.897 | 0.910 | 95.0% | 0 | 7.4 s |

The right runbook is in the top 3 for 37 of 39. The model rows are qwen3.5 replies recorded on 2026-12-27 and replayed in every test run.

Prompt v1 is ahead of keyword search by three tickets, which could be chance (p = 0.375). Its two misses are password resets, read as a phone change (T-111) and as phishing (T-139). Its one invalid reply was on the ticket that is too vague to label, so that case goes to a person.
