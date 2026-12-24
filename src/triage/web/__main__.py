"""Run the approval queue on 127.0.0.1.

  uv run python -m triage.web --db out/web.db                          # recorded replies
  uv run python -m triage.web --db out/web.db --model qwen3.5:latest   # local Ollama model

Tokens are issued out of band: `python -m triage.demo login-token ...` to sign in and
`python -m triage.demo token ...` for each decision.
Optional: AIOPS_INTAKE_KEY (hex, 32+ bytes) turns on POST /alerts; AIOPS_METRICS_TOKEN
(32+ characters) lets a local scraper read /metrics.
"""

import argparse
import json
import os
from collections.abc import Mapping
from pathlib import Path

import uvicorn

from triage.catalog import openable_tickets
from triage.demo import identity_from_env
from triage.prompting import build_prompt
from triage.provider import FakeProvider, LLMProvider, OpenAICompatibleProvider
from triage.runbooks import DATA_DIR, categories, load_runbooks
from triage.web.app import check_bind_host, create_app

INTAKE_KEY_ENV = "AIOPS_INTAKE_KEY"
SCRAPE_ENV = "AIOPS_METRICS_TOKEN"


def server_secrets(environ: Mapping[str, str]) -> tuple[str | None, bytes | None]:
    """(metrics token, intake key) from the environment; an unset variable leaves it off."""
    raw_key = environ.get(INTAKE_KEY_ENV)
    try:
        intake_key = bytes.fromhex(raw_key) if raw_key else None
    except ValueError:
        raise ValueError(f"{INTAKE_KEY_ENV} must be hex of at least 32 bytes") from None
    return environ.get(SCRAPE_ENV) or None, intake_key


def _provider(model: str | None) -> tuple[LLMProvider, dict[str, str]]:
    if model:
        provider = OpenAICompatibleProvider(
            "http://127.0.0.1:11434/v1",
            model,
            timeout_s=120,
            max_tokens=256,
            reasoning_effort="none",
        )
        return provider, {"provider": "openai-compatible", "model": model}
    allowed = categories(load_runbooks())
    replies = json.loads((DATA_DIR / "demo_recordings.json").read_text(encoding="utf-8"))
    recordings = {
        build_prompt(ticket, allowed): replies[tid]
        for tid, (_, ticket) in openable_tickets().items()
        if tid in replies
    }
    return FakeProvider(recordings), {"provider": "fake", "model": "recorded-replies"}


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--model", help="local Ollama model; omit for recorded replies")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args(argv)
    host = check_bind_host(args.host)
    provider, info = _provider(args.model)
    metrics_token, intake_key = server_secrets(os.environ)
    app = create_app(
        args.db,
        provider,
        info,
        identity_from_env(),
        metrics_token=metrics_token,
        intake_key=intake_key,
    )
    uvicorn.run(app, host=host, port=args.port)


if __name__ == "__main__":
    main()
