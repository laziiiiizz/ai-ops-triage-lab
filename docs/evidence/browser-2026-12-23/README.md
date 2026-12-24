# Browser run, 2026-12-23: sign-in, roles and the two-person rule

Headless Edge, driven by playwright-core, against the real server on 127.0.0.1 with recorded model replies, a fresh synthetic key and a throwaway database. All 11 checks passed.

| Area | What was checked |
|---|---|
| Sign-in | A token signs in the person it was made for. The same token used again, a token made for someone else and a forged token are refused |
| Roles | An analyst gets 403 on a decision |
| Two-person rule | The approver cannot trigger execution; a second person can |
| Sign-out | The queue asks for sign-in again |

Afterwards `triage.demo verify` reported a sound chain for the one case, and the server log held no token text.

Screenshots: `1-login.png`, `2-queue.png`, `3-decision.png`, `4-case-after-execution.png`.

This run used recorded replies, so it says nothing about model quality.

## Reproduce

```
uv run python -m triage.web --db out/browser.db --port 8765
WEB_BASE=http://127.0.0.1:8765 WEB_DB=out/browser.db AIOPS_SYNTHETIC_IDP_KEY=<same key as the server> \
  PLAYWRIGHT_CORE=<path to playwright-core> BROWSER_EXE=<path to msedge.exe> \
  node docs/evidence/browser-2026-12-23/drive.cjs
```
