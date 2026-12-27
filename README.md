# AI Ops Triage Lab

An assistant that sorts synthetic bank payment problems and IT helpdesk tickets. A local AI model, qwen3.5, picks a category, the app finds the matching runbook and suggests the next step, and a person decides. Every step goes into a hash-chained log, so a changed entry shows up. The log is not signed: someone with full access to the database could rebuild it.

![The queue page with four payment cases and one helpdesk case](docs/images/queue.png)

All data is invented. Reviewers are synthetic, actions are simulated, and nothing is ever sent.

## How it works

1. A ticket comes in. Personal data is masked before the model sees it.
2. The model answers in strict JSON. Anything else goes to a person.
3. Fixed tables decide what may happen next. If the model's label and the best-matching runbook disagree, the stricter one wins.
4. Someone other than the person who opened the case approves or rejects it.
5. An approved action runs once, as a simulation.

The app masks private numbers and suggests a step. This picture uses an example answer:

![A payment ticket with the phone and account numbers masked, and the suggested step](docs/images/suggestion.png)

Someone else decides, and has to give a reason:

![The decision form with the verdict, the reason and the one-time token](docs/images/decision.png)

A ticket that was already handled is not opened again:

![A notice that says who opened the ticket and that nothing is left to run](docs/images/already-open.png)

Moving money and releasing holds are never run by the app. Neither is anything on a helpdesk ticket: the app suggests a next step, and a person does the work.

Alerts from Alertmanager can also be received over a signed webhook. They are listed on the queue page and do not open cases.

More detail: [architecture](docs/architecture.md), [modules](docs/modules.md), [threat model](docs/threat-model.md).

## Try it

```powershell
uv sync
uv run python tools/demo_run.py --db out/demo.db                 # 5 payment tickets, example answers
uv run python tools/demo_run.py --db out/s.db --scenarios        # 14 scenarios with expected outcomes
```

The web queue needs a test key, and a one-time token to sign in. Run both commands in windows that share the key:

```powershell
$env:AIOPS_SYNTHETIC_IDP_KEY = "<64 hex characters>"
uv run python -m triage.web --db out/web.db --model qwen3.5:latest        # http://127.0.0.1:8000
uv run python -m triage.demo login-token --principal human:dana.reviewer
```

Without `--model`, the queue uses saved replies: example answers for 11 tickets and recorded qwen3.5 replies for 10 more. The ticket list shows which tickets have one; the others go to a person.

The Features page lists what works, what does not, and where to find it. The Status page shows the model, damaged logs, stopped runs and test scores.

`deploy/compose.yml` runs the queue with Prometheus, which raises an alert when the model or the app stops ([drill result](docs/evidence/model-down-2026-12-23/README.md), [runbook](docs/runbooks/triage-alerts.md)).

## Results

| Set | Keyword search | qwen3.5 |
|---|---|---|
| Payments, final test (25 tickets) | 15/25 | 22/25 |
| Payments, pilot (10 tickets) | 9/10 | 9/10 |
| Helpdesk (39 labeled tickets) | 34/39 | 37/39 |

The final test used payment tickets the model had not been scored on. It ran once, and qwen3.5 did better than keyword search (exact McNemar test, p = 0.016). On helpdesk it is ahead by three tickets, which could be chance. All tickets are synthetic and the labels are drafts, so this is not accuracy on real tickets. Full tables, misses and limits: [docs/results.md](docs/results.md).

## Data

20 payment tickets with 12 runbooks, and 40 helpdesk tickets with 10 runbooks, all in `data/`. All of it is synthetic, and the labels are drafts. Payment terms are explained in the [glossary](docs/glossary.md).

## Run the checks

```powershell
uv run pytest
uv run python tools/quality.py                      # lint, types, tests, semgrep and gitleaks
uv run python -m triage.compare --split pilot       # keyword search against the model
```

A test fails if the data holds a real bank name, an account-like number or a real email domain.

## Decisions

[First choices](docs/adr/0001-initial-decisions.md) · [workflow](docs/adr/0002-mvp-workflow.md) · [local model](docs/adr/0003-local-model-choice.md) · [approval before execution](docs/adr/0004-approval-execution-separation.md) · [sign-in and roles](docs/adr/0005-web-login-and-roles.md) · [alert intake, proposed](docs/adr/0006-alert-intake.md) · [runbook check](docs/adr/0007-runbook-tier-check.md)

`tests/independent/` holds suites written separately from the code they test. One of them is expected to fail: it wants approval to run the action, which ADR 0004 rules out.

Licensed under the [MIT License](LICENSE).
