# Model-down drill, 2026-12-23

A practice failure on the local Docker stack, not a real incident. The model is a stub with one fixed answer. Raw log: [drill.json](drill.json), times in UTC.

| Time | Event |
|---|---|
| 04:01:40 | T-901 opened, model answers, no alert |
| 04:01:42 | Model stopped. T-902 opened: goes to a person, reason `provider_unreachable` |
| 04:02:24 | `TriageModelDown` fires, 42 s later. No other alert |
| 04:02:28 | Model started. T-903 opened: model answers |
| 04:02:40 | `TriageModelDown` clears |
| 04:03:25 | App stopped. `TriageAppDown` fires after 44 s, alone |
| 04:03:39 | App started again, `TriageAppDown` clears |

## What went well

- No ticket was lost. The one opened without a model went to a person with the reason recorded.
- Each failure raised its own alert and only that one.

## What the drill showed

- The first run did not start: Compose cannot put a secret from the environment into a read-only container. Prometheus now runs with a writable root filesystem; its other limits stay.
- The model alert needs a ticket to notice both the failure and the repair, because the app never calls the model on its own. A quiet night would hide a dead model until the first ticket.
- Alerts stop at the Prometheus page. Nothing notifies a person yet.

## Reproduce

```
uv run python deploy/model_down_drill.py --report out/model-down.json
```

It starts its own stack with new keys and removes the stack and its database at the end.
