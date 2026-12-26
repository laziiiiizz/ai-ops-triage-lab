# ADR 0001: Initial architecture decisions

Status: partly accepted (2026-12-19).

- Accepted: 2 (FastAPI with Jinja), 3 (SQLite), 4 (local model behind a provider interface), 6 (FTS5 retrieval first), 9 (risk tiers with human approval; recommending and executing use separate privileges). Offline-first operation with deterministic replay is accepted as well.
- Replaced: 8. The MVP uses a read-only Python banking stub with an OpenAPI contract that a later Java/Spring service must satisfy unchanged (provisional).
- Still proposed: 1, 5, 7, 10, 11, 12, 13, 14.

## Context

An assistant triages two kinds of synthetic tickets: banking payment exceptions and IT helpdesk requests. It must be safe to run next to money-moving workflows, measurable, and cheap to operate on a laptop.

## Decisions

| # | Decision | Alternatives considered | Why |
|---|---|---|---|
| 1 | Python 3.13 with uv | TypeScript, Java | Strongest tooling; 3.12 is security-only |
| 2 | FastAPI with server-rendered Jinja pages | CLI only, Streamlit, React | A real REST API without a front-end build |
| 3 | SQLite, raw parameterized SQL | PostgreSQL | Zero operations, FTS5 built in, reproducible evaluation runs |
| 4 | Any server with a `/chat/completions` API behind a provider interface (local model by default) | Hosted API only | Runs at no cost; a hosted model is a configuration change |
| 5 | Model output must match a strict JSON schema; anything else goes to human review | Free text, regex parsing | Fails closed: bad output never triggers an action |
| 6 | Keyword retrieval (SQLite FTS5, BM25) first | Embeddings and a vector store | Add embeddings only if measured recall@3 is below 90% |
| 7 | Plain Python orchestration | LangChain, LangGraph | Fewer dependencies; every step is visible and testable |
| 8 | Read-only lookups against a separate core banking API (Java, Spring Boot) with a scoped service token | Stub inside this repo | Realistic integration and least privilege; stub is the fallback |
| 9 | Risk tiers: 0 read-only runs automatically, 1 drafts need one approver, 2 money movement or hold release is never executed, only recommended | Full automation | Human accountability where errors cost money |
| 10 | docker compose with Prometheus and Grafana | Cloud VM | A CPU-only VM cannot serve the model; local demo is reproducible |
| 11 | Per-request token count, cost estimate and daily budget cap inside the app | Cost tracking in a separate repo | The cost belongs to the workload that creates it |
| 12 | The agent has its own identity, governed through midPoint, with one read scope | Shared admin credentials | The agent is reviewed and revoked like any other account |
| 13 | Gold labels set by a human, a second labeler for agreement (Cohen's kappa) | Model-written labels only | Evaluation is only as good as its labels |
| 14 | pytest with a fake model, recorded responses in CI, mutation checks on validators | Tests that call a live model | Deterministic CI; tests prove they can fail |

## Consequences

- The evaluation suite needs a running model, so it runs locally and its results are committed; CI replays recorded responses.
- PostgreSQL, embeddings and a hosted model stay possible later without changing the pipeline shape.
