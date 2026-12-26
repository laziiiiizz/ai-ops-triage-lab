# Results

Runbook retrieval reaches hit@3 = 5/5 on the development split. This is a small synthetic set (5 tickets) written by the same author as the runbooks, so it shows that the pipeline works end to end. It is not evidence of general accuracy. The held-out split has not been scored.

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

On the pilot set the model does no better at choosing a category than plain keyword search. Prompt v2 is ahead by one ticket, which is too little to act on, so the workflow still uses v1.

The only pilot miss with v1 (T-009, a recall read as a stop payment) is recommend-only either way. Fifteen tickets written by the same author are a smoke test, not a benchmark. Evidence: [docs/evidence/2026-12-19-mvp.md](evidence/2026-12-19-mvp.md).

## Helpdesk

Keyword search on the 40 helpdesk tickets (`python -m triage.compare --split helpdesk`), against 39 draft labels; one ticket is too vague to label:

| Run | Accuracy | Macro F1 | Right runbook in the top 3 |
|---|---|---|---|
| Keyword search, no model | 0.872 | 0.891 | 37/39 |

No model run is recorded for helpdesk. `--record <model>` asks a local model and saves its replies.
