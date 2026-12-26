# AI Ops Triage Lab

An assistant that triages synthetic banking payment exceptions and IT helpdesk tickets. It classifies each ticket, finds the matching runbook, drafts a note, and waits for a person to approve anything that matters. Every step is logged and the whole pipeline is evaluated against labeled cases.

Status: offline MVP. A synthetic ticket goes through intake, local-model triage, runbook retrieval, a read-only lookup and the policy check; an authenticated synthetic reviewer approves or rejects it; a service executor then runs the approved tier-1 action once, as a simulation, through an execution ledger; every step lands in a hash-chained audit trail in SQLite. A loopback-only web queue covers the same steps; real-browser runs are recorded for [the local model](docs/evidence/browser-2026-12-22/README.md) and for [sign-in and roles](docs/evidence/browser-2026-12-23/README.md). Reviewer identities are synthetic, and no action is ever sent.

## Try it

```powershell
uv sync
uv run python tools/demo_run.py --db out/demo.db                          # 5 dev tickets, recorded replies
uv run python tools/demo_run.py --db out/live.db --model qwen3.5:latest   # same, local Ollama model
uv run python -m triage.demo verify --db out/demo.db                      # re-check every audit chain
uv run python tools/demo_run.py --db out/scenarios.db --scenarios         # 13 scripted scenarios with expected outcomes
uv run python -m triage.web --db out/web.db                               # approval queue on http://127.0.0.1:8000 (loopback only)
uv run python -m triage.demo login-token --principal human:dana.reviewer  # one-time sign-in token for the queue
```

The queue and the token command must see the same `AIOPS_SYNTHETIC_IDP_KEY` (hex, 32+ bytes). A browser run of sign-in, roles and the two-person rule is in [docs/evidence/browser-2026-12-23](docs/evidence/browser-2026-12-23/README.md).

Step by step (`python -m triage.demo open | token | login-token | review | show | verify`) is described in `src/triage/demo.py`. The architecture is in [docs/architecture.md](docs/architecture.md).

`deploy/compose.yml` runs the queue with a model stub and Prometheus, which raises one alert when the model stops answering and one when the app does. Only the Prometheus page is published, on 127.0.0.1:9091; the queue itself stays inside the stack. `uv run python deploy/model_down_drill.py --report out/model-down.json` stops each part in turn and checks that the right alert fires and clears ([result](docs/evidence/model-down-2026-12-23/README.md), [runbook](docs/runbooks/triage-alerts.md)). No alert is sent to a person yet.

## What works today

- `triage.schema.parse_triage`: model output must be strict JSON with a known category, a priority, a confidence between 0 and 1 and a short summary. Anything else (prose, extra fields such as an injected `"action"`, oversized output) becomes "needs human review" instead of an action.
- `triage.provider`: one interface for a deterministic fake and any server with a `/chat/completions` API (local by default). Output is capped (512 tokens by default); `max_tokens`, `reasoning_effort` and `seed` are set per provider and sent only when set. Timeouts, HTTP errors, unreachable hosts, oversized, truncated and incomplete replies all end in "needs human review". `triage.evaluate` takes the same options as flags.
- `triage.workflow` and `triage.casestore`: two-phase cases. Opening a case stores it with its audit trail and the signed-in person who opened it; deciding it needs a reviewer token bound to that case, verdict, reason and case digest, a reviewer role, the same policy version as when the case opened, and no earlier decision. SQLite repeats the rules (one decision per case, single-use tokens, neither the person who opened the case nor the model may approve it, tier 2 reject-only, append-only rows) and takes the write lock before checking, so two reviewers cannot both decide. A case not reviewed within 24 hours expires and can no longer be approved.
- `triage.execution` and `workflow.execute`: an approval is consumed once by a `service:` executor inside its own 15-minute window (shorter than the 24-hour review window), with an idempotency key, a lease, crash recovery and reconciliation by reading the target, never by sending again. Recovery covers runs left `IN_PROGRESS` past their lease and runs still `PENDING` past their authorization. The rule that the approver cannot start the run is checked when the caller names who asked for it: the web queue always does, a direct call to `workflow.execute` may leave it out. Replays, rejected or flagged cases, changed parameters, expired authorizations and non-service executors are refused, and the end state is added to the case's audit trail. Approving never executes anything by itself ([ADR 0004](docs/adr/0004-approval-execution-separation.md)).
- `triage.recommend`: the suggested next step per category, reviewed against the runbooks. Sanctions holds and unauthorized debits are escalations, never releases or refunds; an FX dispute has no supported action and goes to a person. A hash of all policy tables is recorded with every case.
- `triage.audit`: every event commits to the previous one by SHA-256; PII is redacted before hashing. The triage event records provider, model, server version, generation settings, prompt hash, latency and data-file hashes.
- `triage.identity`: synthetic reviewer identities (HMAC tokens, test key from `AIOPS_SYNTHETIC_IDP_KEY`). Anyone with the key can mint tokens, so this is test-only; real human approval or recovery needs a separate signing design first.
- `triage.intake`: `POST /alerts` for HMAC-signed Alertmanager-style webhooks, with a 300 s freshness window, single-use nonces, fingerprint + startsAt idempotency and a 64 KiB limit (ADR 0006). It is off unless `AIOPS_INTAKE_KEY` (hex, 32+ bytes) is set. `AIOPS_METRICS_TOKEN` (32+ characters) lets a local scraper read `/metrics`. Accepted alerts are stored, but they do not open triage cases yet.
- `triage.security`: PII detection and redaction, and prompt-injection signals. A flagged ticket is never simulated, even if approved.
- `triage.tickets`: loads JSON Lines tickets and rejects oversized, malformed, HTML or control-character rows with a reason code, without echoing their content.
- `triage.splits` and `triage.evaluate`: dev / pilot / held-out splits frozen by a SHA-256 manifest, a test that fails if a held-out ticket leaks into prompts, few-shot data or the pilot set, and one command that prints accuracy, valid-JSON rate, policy violations and p95 latency. The held-out split needs an explicit flag.
- `triage.policy`: the risk tier comes from a fixed, read-only table keyed by the validated category, never from the model. Tier 2 (money movement or hold release) is recommend-only. An unknown category fails closed. Authorization also depends on the requested action: the stricter of the category tier and the action tier wins, so releasing a hold is recommend-only on any ticket, while a read-only lookup is always tier 0. The tables are provisionally accepted for simulation only.
- `triage.budget`: a daily spend cap for priced model endpoints. Each call reserves its worst case (estimated prompt tokens plus the full output cap) before the model is asked; a call over the cap is refused and the ticket goes to a person. The web queue exports `model_cost_usd` at `/metrics`. Spend is kept per process, and local models cost nothing.
- `triage.retrieval`: runbook search with SQLite FTS5 and BM25. Ticket text is reduced to plain quoted terms, so it cannot inject FTS query syntax.
- `triage.bankstub`: a synthetic, read-only payment and transaction lookup API (FastAPI). Each route needs a bearer token with its own scope; missing or invalid tokens get 401 and the wrong scope gets 403 (RFC 6750 challenges), checked before any lookup. Only SHA-256 hashes of tokens are held. The interface is fixed by [contracts/bank-stub.openapi.json](contracts/bank-stub.openapi.json), and `tests/test_bank_contract.py` can run the same checks against another implementation, such as a later Java/Spring service, through `BANK_CONTRACT_BASE_URL`. It has no write routes and moves no money.

## Data

All data is synthetic and was written with AI assistance: 12 runbooks (`data/runbooks.json`), 20 tickets whose labels are marked `label_source: "draft"` (`data/tickets.jsonl`), payment and account records for the banking stub (`data/bank_stub.json`) and a payments glossary ([docs/glossary.md](docs/glossary.md)). A test fails on real bank names, account-like numbers or email domains other than `example.com`.

## Results so far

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

On this set the model does no better at choosing a category than plain keyword search. Prompt v2 is ahead by one ticket, which is too little to act on, so the workflow still uses v1.

The only pilot miss with v1 (T-009, a recall read as a stop payment) is recommend-only either way. Fifteen tickets written by the same author are a smoke test, not a benchmark. Evidence: [docs/evidence/2026-12-19-mvp.md](docs/evidence/2026-12-19-mvp.md).

## Run the checks

```powershell
uv sync
uv run pytest
uv run ruff check src tests tools
uv run mypy src tests
uv run python tools/quality.py                      # all gates, including semgrep and gitleaks
uv run python -m triage.retrieval --split dev       # hit@3 on the dev split
uv run python -m triage.compare --split pilot       # keyword search against both prompts, recorded replies
```

## Design

Decisions and the alternatives behind them: [docs/adr/0001-initial-decisions.md](docs/adr/0001-initial-decisions.md) and [docs/adr/0002-mvp-workflow.md](docs/adr/0002-mvp-workflow.md). [docs/adr/0003-local-model-choice.md](docs/adr/0003-local-model-choice.md) (accepted: qwen3.5 as the provisional default; it and qwen3-coder both scored 0.900 on the pilot split over 3 runs each) and [docs/adr/0004-approval-execution-separation.md](docs/adr/0004-approval-execution-separation.md). Sign-in and roles: [docs/adr/0005-web-login-and-roles.md](docs/adr/0005-web-login-and-roles.md). Signed alert intake (proposed): [docs/adr/0006-alert-intake.md](docs/adr/0006-alert-intake.md).

`tests/independent/` holds acceptance and prompt-injection suites written separately from the code they test. One acceptance test stays `xfail(strict=True)` on purpose: it expected approval to execute, which ADR 0004 rules out.

All ticket data in this repository is invented. Nothing comes from a real bank or customer.

Licensed under the [MIT License](LICENSE).
