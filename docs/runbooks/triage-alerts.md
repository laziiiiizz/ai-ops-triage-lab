# Triage alerts

Prometheus page: http://127.0.0.1:9091/alerts (only on the machine that runs the stack).

## TriageModelDown

The latest call to the model failed. New tickets still open, but each goes to a person without a suggestion. Nothing is approved or executed because of this.

1. See how it fails: query `triage_model_calls_total` and read the `outcome` label.
   - `provider_unreachable`: the model server is not running. `docker compose -f deploy/compose.yml ps model`, then `start model`.
   - `provider_timeout`: the server is up but slow. Check GPU memory and other work on the machine.
   - `provider_http_error` or `provider_bad_response`: check the model name and the server's log.
2. Work the tickets that arrived meanwhile by hand. Their cases say `human_review` with the same reason.
3. The alert clears on the next successful call, so open one ticket to confirm. With no new tickets it stays on: the app does not call the model by itself.

A refusal by the daily spend cap (`budget_exceeded`) does not raise this alert.

## TriageAppDown

Prometheus could not read `/metrics` for 30 seconds. No ticket can be opened, approved or executed.

1. `docker compose -f deploy/compose.yml ps app` and `logs app --tail 50`.
2. If the app is running, the scrape token may differ. Prometheus shows `401` or `403` on its targets page. Restart the stack so both read the same `AIOPS_METRICS_TOKEN`.
3. Start it again: `docker compose -f deploy/compose.yml up -d --wait app`.
4. Check the records before going on: `docker compose -f deploy/compose.yml exec app python -m triage.demo verify --db /state/web.db`.

Sessions and cases are stored in the database, so a restart keeps them. Call counters start again from zero.
