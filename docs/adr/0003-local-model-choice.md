# ADR 0003: Local model for the MVP demo

Status: accepted (2026-12-22): option A as the provisional default. Nothing in the code depends on it; the model is a command-line flag, so the provider stays interchangeable.

## Context

The MVP needs a measured model choice with at least two candidates. Only models already installed on the workstation were considered (no download, no paid API): `qwen3.5:latest` (9.7B, Q4_K_M, 6.6 GB) and `qwen3-coder:latest` (18.6 GB). Hardware: RTX 4060 8 GB, Ollama on 127.0.0.1.

## Measurements

Same command, frozen pilot split (10 synthetic tickets, hashes verified), temperature 0, `--max-tokens 256 --reasoning-effort none --timeout 120`. Held-out split not used.

| Model | Runs | Accuracy | Valid JSON | Policy violations | Timeouts | p50 ms | p95 ms | Wall s |
|---|---|---|---|---|---|---|---|---|
| qwen3.5 (config B, 2026-12-20) | 3 | 0.900 x3 | 100% | 0 | 0% | 5,396-5,626 | 7,642-7,841 | 55-56 |
| qwen3-coder (2026-12-21) | 3 | 0.900 x3 | 100% | 0 | 0% | 4,977-5,617 | 6,489-15,518 | 52-67 |

The 15.5 s p95 is the first run, which loaded the model from disk; warm runs are 6.5 s. Evidence: [2026-12-20-model-benchmark.md](../evidence/2026-12-20-model-benchmark.md), `docs/evidence/ao08-2026-12-21/out-D1..D3.txt`, and the 2026-12-19 feasibility log (`eval-2026-12-19/qwen3-coder-feasibility.txt`: only 3.1 GB of qwen3-coder fits in VRAM; first call 38.8 s).

## Decision

| Option | For | Against |
|---|---|---|
| **A. qwen3.5, config B (recommended)** | Same accuracy; fits mostly in VRAM (~6.1 GB); cold load inside the 120 s timeout; 6 runs of evidence | p95 about 1 s slower warm |
| B. qwen3-coder | ~1 s faster warm p95 | 18.6 GB model, mostly on CPU and system RAM; cold start up to 39 s; a code model, not tuned for this text task |
| C. Keep both, choose per run | Flexibility | Two configurations to document and defend; no accuracy gain shown |

Chosen: A, provisionally. Warm the model once before a timed demo. The choice is reopened when person-reviewed labels and the held-out split can tell the models apart (see Limits).

## Limits

Ten tickets cannot separate two models at 0.900 (one ticket is 10 points). Single machine, two days, one prompt version. Per-ticket results are not printed by `triage.evaluate`, so whether both models miss the same ticket is not shown. A real choice needs person-reviewed labels and the held-out split, scored once.

## Verification

Rerun: `uv run python -m triage.evaluate --split pilot --provider openai --model <model> --max-tokens 256 --reasoning-effort none --timeout 120`.
