# Model benchmark: qwen3.5 on the frozen pilot split (2026-12-20)

Machine: local workstation, RTX 4060 8 GB, Ollama on 127.0.0.1, model `qwen3.5:latest` (already installed; no new model). Data: frozen **pilot** split, 10 synthetic tickets, hashes verified by `triage.evaluate` before scoring. **Held-out split not used.** Temperature 0. Raw outputs and resource samples: `ao08-2026-12-20/`.

Command per run (config flags below):
`uv run python -m triage.evaluate --split pilot --provider openai --model qwen3.5:latest <flags>`

| Config | Flags | Runs | Accuracy | Valid JSON | Abstention | Timeouts | p50 ms | p95 ms | Wall s |
|---|---|---|---|---|---|---|---|---|---|
| A | `--max-tokens 256 --reasoning-effort none --timeout 30` | 3 | 0.900 / 0.900 / 0.900 | 100% | 0% | 0% | 5,292-5,692 | 7,490-11,493 | 54-58 |
| B | same, `--timeout 120` | 3 | 0.900 / 0.900 / 0.900 | 100% | 0% | 0% | 5,396-5,626 | 7,642-7,841 | 55-56 |
| C | `--max-tokens 512 --reasoning-effort low --timeout 120` | 3 | 0.000 x3 | 0% | 100% | 0% | 23,634-24,050 | 23,849-24,431 | 237-241 |

Selective accuracy equals accuracy for A and B (nothing abstained). Policy violations: 0 in all 9 runs. C review reasons: `provider_truncated=10` in every run.

## Resources (1 s samples, PowerShell counters + nvidia-smi)
| | CPU avg / max (system-wide) | Ollama RAM max | GPU util avg / max | VRAM max |
|---|---|---|---|---|
| Idle baseline | 13% / 16% | 54 MB | 1% / 4% | 1,346 MB |
| A runs | 50-58% / 86-91% | ~3,150 MB | 43-44% / 51-57% | 7,455 MB |
| B runs | 55-61% / 83-88% | ~3,160 MB | 42-45% / 50-63% | 7,455 MB |
| C runs | 45-52% / 69-91% | ~3,160 MB | 45-46% / 55-91% | 7,459 MB |

The model fills ~6.1 GB of the 8 GB card and Ollama also holds ~3.1 GB of system RAM, so part of the model runs on the CPU; GPU utilization stays under 50% on average. CPU is system-wide and includes unrelated test runs during A/B, so treat it as an upper bound.

Sampler defect found and corrected: RAM was formatted with a thousands separator, which split the CSV column when Ollama passed 999 MB. The table above re-parses rows by field count; the raw CSVs are unchanged.

## Reconciling the earlier numbers
| Source (2026-12-19) | Result | Explanation |
|---|---|---|
| `eval-2026-12-19/qwen3.5-pilot.txt`, 30 s timeout | 0.800, valid JSON 90%, p95 30,019 ms | One call hit the 30 s timeout and counted as wrong. |
| `pilot-per-ticket-qwen3.5.txt`, 60 s timeout | 9/10 | No timeout; miss T-009 (recall_request read as stop_payment). |
| Today, A (30 s) and B (120 s), 6 runs | 0.900 every run, 0 timeouts | Same as the 60 s run. |

Conclusion: the model's accuracy on the pilot split is 0.900 (9/10) and stable at temperature 0. The 0.800 was an infrastructure abstention, not a model error. [Likely] the timed-out call was the first, cold-load call: A1 (model not loaded, `ollama ps` empty before the run) has p95 11,493 ms against ~7,500 ms for warm runs, and a slower cold load on 2026-12-19 would pass 30 s. `evaluate` does not print per-ticket results, so that the one miss is T-009 in every run is [Likely], not shown.

Reasoning mode: `low` with a 512-token budget truncated all 10 replies (reasoning tokens use the budget) and ran 4.4x slower. No tuning beyond these 3 configs on the pilot split.

## Recommendation
Keep config B for the demo: reasoning off, 256 tokens, 120 s timeout (no accuracy cost, no timeouts, covers cold load). Warm the model once before a timed demo. A second-model comparison stays open; `qwen3-coder` is installed but does not fit in VRAM.

## Limits
10 tickets: one ticket is 10 points of accuracy, so these numbers do not separate models well. Single machine, single day.
