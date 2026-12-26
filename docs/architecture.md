# Architecture

Offline MVP, last checked against the code on 2026-12-26. Everything runs on one workstation; the model is a local Ollama endpoint on 127.0.0.1.

## Who uses what

Each row is one job: who does it, the page or button, the code behind it and the tables it uses. The app shows the same drawing under Features.

![Nine jobs, each with its role, pages, code and tables](../src/triage/web/static/architecture.svg)

## The path of one ticket

```mermaid
flowchart LR
    T[Synthetic ticket<br/>dev, pilot, demo or helpdesk] --> I[Intake<br/>injection signals, PII kinds, text hash]
    I --> M[Triage<br/>provider -> parse_triage]
    M -->|invalid, timeout, unknown category| HR[Human review]
    M --> R[Runbook retrieval<br/>FTS5 BM25 top 3]
    R --> L[Read-only lookup<br/>bank stub, tier 0]
    L --> P[Policy<br/>recommend + strictest tier]
    P -->|no supported action| HR
    P --> C[(Case store<br/>SQLite, append-only)]
    C --> D{Reviewer decision<br/>token bound to case, verdict, reason<br/>+ role + policy version}
    D -->|reject| X[Rejected]
    D -->|approve, tier 1, not flagged| AU[Authorization recorded<br/>no side effects]
    AU -->|separate execute request| E[Execution ledger<br/>service executor, consume once,<br/>15-min window, lease, reconcile]
    E --> S[Simulated action<br/>sent = false]
    D -->|approve, tier 2| RF[Refused: reject-only]
    D -->|approve, flagged| HR
    I -. every step .-> A[(Audit chain<br/>SHA-256 links, PII redacted)]
    M -. provenance, prompt hash, latency .-> A
    D -. decision .-> A
```

## Trust boundaries

| Boundary | Untrusted side | Control |
|---|---|---|
| Browser -> web queue | Every request | Loopback only, sign-in, a role check on every route except sign-in, health and the stylesheet, CSRF token on every form ([ADR 0005](adr/0005-web-login-and-roles.md)) |
| Alert sender -> intake | Headers and body | HMAC signature, five-minute window, single-use nonce, 64 KiB limit; stored, never sent to the model ([ADR 0006](adr/0006-alert-intake.md)) |
| Ticket text -> model | Ticket body and subject | Fixed delimiters in the prompt; injection signals recorded; flagged tickets never simulated |
| Model output -> pipeline | Everything the model returns | Strict schema, extra fields refused, known categories only; the model never sets tier or action |
| Category -> action | Model's category | Reviewed map and fixed tier tables; strictest of category, action and top runbook tier; unknown or unsupported fails closed |
| Reviewer -> decision | Reviewer claims | Token bound to case, verdict and digest; directory role; one decision per case; database repeats the rules |
| Stored trail -> reader | Database file | Hash chain verified on every read; a broken chain refuses further writes |

## Components

| Module | Role |
|---|---|
| `triage.tickets`, `triage.splits` | Load and validate tickets; frozen dev/pilot/held-out splits; demo refuses held-out tickets |
| `triage.provider`, `triage.schema` | Local model call with caps; strict output parsing |
| `triage.prompting` | Prompt with fixed delimiters; identifiers masked before the model sees them |
| `triage.retrieval`, `triage.runbooks` | Runbook search |
| `triage.bankstub` | Read-only lookup API with scoped tokens (OpenAPI contract) |
| `triage.recommend`, `triage.policy` | Action map, tier tables, policy version hash |
| `triage.workflow` | `open_case`, `decide`, `expire_overdue`, `execute` and `repair_runs` |
| `triage.execution` | Execution ledger: consume an approval once, lease, crash recovery, read-only reconcile |
| `triage.scenarios` | 14 scripted scenarios with expected outcomes |
| `triage.web` | Local approval queue: loopback only, trusted Host check, CSRF double-submit cookie, strict headers, 8 KB form limit; decisions and execution go through `triage.workflow` |
| `triage.web.view` | Turns a stored case into the words on the page. Ticket text is masked, and shown only if it still matches the text that was sorted |
| `triage.web.features` | The list of features and their state, shown on the Features page |
| `triage.web.session` | Sign-in sessions and used login tokens, stored as hashes |
| `triage.intake` | Receives signed alerts and drops repeats; opens no case |
| `triage.metrics`, `triage.budget` | Model health and spend for `/metrics`; the daily cap refuses a call before it is made |
| `triage.compare` | Keyword baseline against two prompts, on recorded replies; also fills the score table on the Status page |
| `triage.casestore` | SQLite cases, decisions and audit rows |
| `triage.audit` | Hash-chained events with PII redaction |
| `triage.identity` | Synthetic reviewer tokens (test-only) |
| `triage.security` | PII and injection checks |

The tables and the rules the database enforces are listed in the [database design](requirements/database-design.md).

## Not built

- Real identity. Reviewers are synthetic and their login tokens are issued on the command line.
- A sender for the alert intake. Alertmanager cannot sign its webhooks, so the Homelab's alerts are not connected.
- Delivery of alerts to a person. The local Compose stack in `deploy/` shows model-down alerts in Prometheus only ([runbook](runbooks/triage-alerts.md)).
