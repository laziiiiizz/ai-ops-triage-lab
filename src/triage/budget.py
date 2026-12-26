"""Daily spend cap for a paid model endpoint.

Each call reserves its worst case (estimated prompt tokens plus the full output cap) before the
model is asked; a call that would pass the cap is refused and the ticket goes to a person. Local
models cost nothing, so this matters only for priced endpoints. Spend is kept per process.
"""

import math
import threading
from collections.abc import Callable
from datetime import datetime

from triage.provider import ModelProvider, ProviderError

# Rough English average; the reservation errs high through the output cap, not this ratio
CHARS_PER_TOKEN = 4


def _price(name: str, value: float, *, positive: bool = False) -> float:
    ok = type(value) in (int, float) and math.isfinite(value) and value >= 0
    if not ok or (positive and value == 0):
        raise ValueError(f"{name} must be a finite number {'> 0' if positive else '>= 0'}")
    return float(value)


class BudgetedProvider:
    def __init__(
        self,
        inner: ModelProvider,
        *,
        usd_per_1k_input: float,
        usd_per_1k_output: float,
        max_output_tokens: int,
        daily_cap_usd: float,
        clock: Callable[[], datetime],
    ) -> None:
        if type(max_output_tokens) is not int or max_output_tokens < 1:
            raise ValueError("max_output_tokens must be an int >= 1")
        self._inner = inner
        self._in = _price("usd_per_1k_input", usd_per_1k_input)
        self._out = _price("usd_per_1k_output", usd_per_1k_output)
        self._max_out = max_output_tokens
        self.cap_usd = _price("daily_cap_usd", daily_cap_usd, positive=True)
        self._clock = clock
        self._lock = threading.Lock()
        self._day = clock().date()
        self._spent = 0.0

    def estimate(self, prompt: str) -> float:
        tokens_in = math.ceil(len(prompt) / CHARS_PER_TOKEN)
        return (tokens_in * self._in + self._max_out * self._out) / 1000

    @property
    def spent_today_usd(self) -> float:
        with self._lock:
            self._roll()
            return self._spent

    def complete(self, prompt: str) -> str:
        cost = self.estimate(prompt)
        with self._lock:
            self._roll()
            # Small tolerance so a cap that is an exact multiple of the cost is reachable
            if self._spent + cost > self.cap_usd + 1e-9:
                raise ProviderError("budget_exceeded")
            self._spent += cost  # reserved up front: a failed call may still be billed
        return self._inner.complete(prompt)

    def _roll(self) -> None:
        today = self._clock().date()
        if today != self._day:
            self._day, self._spent = today, 0.0


def metrics_text(budget: BudgetedProvider | None) -> str:
    """Prometheus text exposition of today's reserved spend and the cap."""
    spent = round(budget.spent_today_usd, 6) if budget else 0.0
    cap = budget.cap_usd if budget else 0.0
    return (
        "# HELP model_cost_usd Reserved model spend today (UTC), worst case per call.\n"
        "# TYPE model_cost_usd gauge\n"
        f"model_cost_usd {spent}\n"
        "# HELP model_budget_cap_usd Daily model spend cap; 0 means no priced endpoint.\n"
        "# TYPE model_budget_cap_usd gauge\n"
        f"model_budget_cap_usd {cap}\n"
    )
