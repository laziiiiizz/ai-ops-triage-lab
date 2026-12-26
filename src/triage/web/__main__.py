"""Run the approval queue on 127.0.0.1.

  uv run python -m triage.web --db out/web.db                          # recorded replies
  uv run python -m triage.web --db out/web.db --model qwen3.5:latest   # local Ollama model

Tokens are issued out of band: `python -m triage.demo login-token ...` to sign in and
`python -m triage.demo token ...` for each decision.
A priced model needs --usd-per-1k-input, --usd-per-1k-output and --daily-cap-usd together.
Optional: AIOPS_INTAKE_KEY (hex, 32+ bytes) turns on POST /alerts; AIOPS_METRICS_TOKEN
(32+ characters) lets a local scraper read /metrics.
"""

import argparse
import json
import os
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path

import uvicorn

from triage.budget import BudgetedProvider
from triage.catalog import openable_tickets, runbooks_for
from triage.compare import RECORDINGS_PATH, prompt_sha256
from triage.demo import identity_from_env
from triage.prompting import build_prompt
from triage.provider import FakeProvider, HttpProvider, ModelProvider
from triage.runbooks import DATA_DIR, categories
from triage.web.app import check_bind_host, create_app

INTAKE_KEY_ENV = "AIOPS_INTAKE_KEY"
SCRAPE_ENV = "AIOPS_METRICS_TOKEN"
MAX_TOKENS = 256
BUDGET_FLAGS = ("usd_per_1k_input", "usd_per_1k_output", "daily_cap_usd")


def server_secrets(environ: Mapping[str, str]) -> tuple[str | None, bytes | None]:
    """(metrics token, intake key) from the environment; an unset variable leaves it off."""
    raw_key = environ.get(INTAKE_KEY_ENV)
    try:
        intake_key = bytes.fromhex(raw_key) if raw_key else None
    except ValueError:
        raise ValueError(f"{INTAKE_KEY_ENV} must be hex of at least 32 bytes") from None
    return environ.get(SCRAPE_ENV) or None, intake_key


def _recorded_replies() -> dict[str, tuple[str, str]]:
    """Ticket id -> (prompt, reply) for tickets the queue can sort without a model."""
    demo = json.loads((DATA_DIR / "demo_recordings.json").read_text(encoding="utf-8"))
    scored = json.loads(RECORDINGS_PATH.read_text(encoding="utf-8"))
    found = {}
    for tid, (split, ticket) in openable_tickets().items():
        prompt = build_prompt(ticket, categories(runbooks_for(tid)))
        entry = scored.get(split, {}).get("replies", {}).get("v1", {}).get(tid, {})
        if tid in demo:
            found[tid] = prompt, demo[tid]
        elif entry.get("prompt_sha256") == prompt_sha256(prompt):
            found[tid] = prompt, entry["reply"]
    return found


def build_provider(
    model: str | None,
    budget: tuple[float, float, float] | None = None,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> tuple[ModelProvider, dict[str, str], frozenset[str] | None]:
    """The model, what to record about it, and the tickets with a recorded reply (None: live).

    budget is (USD per 1k input tokens, USD per 1k output tokens, daily cap in USD)."""
    if model:
        provider: ModelProvider = HttpProvider(
            "http://127.0.0.1:11434/v1",
            model,
            timeout_s=120,
            max_tokens=MAX_TOKENS,
            reasoning_effort="none",
        )
        if budget:
            provider = BudgetedProvider(
                provider,
                usd_per_1k_input=budget[0],
                usd_per_1k_output=budget[1],
                daily_cap_usd=budget[2],
                max_output_tokens=MAX_TOKENS,
                clock=clock,
            )
        return provider, {"provider": "http", "model": model}, None
    replies = _recorded_replies()
    info = {"provider": "fake", "model": "recorded-replies"}
    return FakeProvider(dict(replies.values())), info, frozenset(replies)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--model", help="local Ollama model; omit for recorded replies")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--usd-per-1k-input", type=float, help="price of 1,000 input tokens")
    parser.add_argument("--usd-per-1k-output", type=float, help="price of 1,000 output tokens")
    parser.add_argument("--daily-cap-usd", type=float, help="calls past this are refused")
    args = parser.parse_args(argv)
    prices = [getattr(args, name) for name in BUDGET_FLAGS]
    given = [p is not None for p in prices]
    if any(given) and not (all(given) and args.model):
        parser.error("a spend cap needs --model, both prices and --daily-cap-usd")
    host = check_bind_host(args.host)
    try:
        budget = (prices[0], prices[1], prices[2]) if all(given) else None
        provider, info, recorded = build_provider(args.model, budget)
    except ValueError as exc:
        parser.error(str(exc))
    metrics_token, intake_key = server_secrets(os.environ)
    app = create_app(
        args.db,
        provider,
        info,
        identity_from_env(),
        metrics_token=metrics_token,
        intake_key=intake_key,
        recorded=recorded,
    )
    uvicorn.run(app, host=host, port=args.port)


if __name__ == "__main__":
    main()
