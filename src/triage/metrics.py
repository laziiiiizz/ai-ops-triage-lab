"""Counts model calls so a monitor can tell a dead model from a quiet day."""

import threading
from collections import Counter

from triage.provider import ModelProvider, ProviderError

# Refused on purpose by our own cap, so it says nothing about the model's health
_NOT_AN_OUTAGE = frozenset({"budget_exceeded"})


class MeteredProvider:
    def __init__(self, inner: ModelProvider) -> None:
        self._inner = inner
        self._lock = threading.Lock()
        self._calls: Counter[str] = Counter()
        self._last_ok: bool | None = None

    def complete(self, prompt: str) -> str:
        try:
            reply = self._inner.complete(prompt)
        except ProviderError as exc:
            self._note(exc.reason, None if exc.reason in _NOT_AN_OUTAGE else False)
            raise
        self._note("ok", True)
        return reply

    def _note(self, outcome: str, healthy: bool | None) -> None:
        with self._lock:
            self._calls[outcome] += 1
            if healthy is not None:
                self._last_ok = healthy

    def snapshot(self) -> tuple[dict[str, int], bool | None]:
        """Calls by outcome, and whether the latest call got a reply (None before the first)."""
        with self._lock:
            return dict(self._calls), self._last_ok

    def text(self) -> str:
        """Prometheus text; the last-call gauge is absent until the model was asked once."""
        counts, last_ok = self.snapshot()
        calls = sorted(counts.items())
        lines = [
            "# HELP triage_model_calls_total Model calls by outcome since the server started.",
            "# TYPE triage_model_calls_total counter",
            *(f'triage_model_calls_total{{outcome="{name}"}} {n}' for name, n in calls),
        ]
        if last_ok is not None:
            lines += [
                "# HELP triage_model_last_call_ok 1 if the latest model call gave a reply.",
                "# TYPE triage_model_last_call_ok gauge",
                f"triage_model_last_call_ok {int(last_ok)}",
            ]
        return "\n".join(lines) + "\n"
