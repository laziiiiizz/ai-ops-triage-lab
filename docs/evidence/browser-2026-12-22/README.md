# Browser run, 2026-12-22: approval UI with the local model

A real browser (headless Edge, driven by playwright-core) took one synthetic ticket through the web queue. Classification came from the local model, qwen3.5:latest (9.7B, Q4_K_M), through Ollama on 127.0.0.1. The server was bound to 127.0.0.1:8765. The reviewer key was a fresh synthetic key, and the database was a throwaway file.

## Result

| Step | What happened | Screenshot |
|---|---|---|
| Open T-901 | Model answered in 13.9 s: `payment_not_received`, confidence 0.95. Policy chose `trace_request`, tier 1; status `awaiting_review` | 1-queue.png, 2-case.png |
| Approve | `human:dana.reviewer`, token minted out of band with `triage.demo token`. Decision recorded; **no execution row and no effect** | 3-decision.png |
| Execute | Separate POST to `/cases/{id}/execute` by `service:executor`: `succeeded`, 1 simulated effect | 4-execute.png |
| Replay | Second execute POST with a valid CSRF token: `refused (already_consumed)`; still 1 execution, 1 effect | 5-replay-post.png |
| Audit | `triage.demo verify`: `chain ok: 1 cases` (11 events, the refusal included) | |

How the run shows approval and execution are separate (ADR 0004):
- The server log orders the requests as POST decision, then GET case, then a separate POST execute.
- The only `sim_effects` row is stamped 12:52:51.839. The approval was recorded at 12:52:51.690, so the effect came from the execute call.

## Finding

The decision step returns `Result: simulated` and writes an audit event of kind `simulated_action`. Neither has a side effect, but both read as if something ran. A rename would change the audit contract, so it is left for a decision.

## Reproduce

```
uv run python -m triage.web --db out/browser.db --model qwen3.5:latest --port 8765
PLAYWRIGHT_CORE=<path to playwright-core> BROWSER_EXE=<path to msedge.exe> WEB_DB=out/browser.db \
  AIOPS_SYNTHETIC_IDP_KEY=<hex, 32+ bytes, same as the server> node docs/evidence/browser-2026-12-22/drive.cjs
node docs/evidence/browser-2026-12-22/replay.cjs <case id>
```

The model's answer can differ between runs, so the category and confidence may change. The approval, execution and replay results do not depend on the model.
