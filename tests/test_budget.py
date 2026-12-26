"""Daily model spend cap: refused before the call, worst-case reservation, metric text."""

import contextlib
import threading
import time
from datetime import UTC, datetime, timedelta

import pytest

from triage.budget import BudgetedProvider, metrics_text
from triage.catalog import openable_ticket
from triage.prompting import build_prompt
from triage.provider import ProviderError, run_triage
from triage.runbooks import categories, load_runbooks
from triage.schema import NeedsReview

DAY = datetime(2026, 12, 22, 9, 0, tzinfo=UTC)
PROMPT = "x" * 400  # about 100 input tokens


class Counting:
    def __init__(self) -> None:
        self.calls = 0
        self.lock = threading.Lock()

    def complete(self, prompt: str) -> str:
        with self.lock:
            self.calls += 1
        return '{"category": "ach_return"}'


class Clock:
    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


def _budget(inner: Counting, cap: float, clock: Clock | None = None) -> BudgetedProvider:
    # 100 input tokens at $1/1k + 100 output tokens at $2/1k = $0.30 per call
    return BudgetedProvider(
        inner,
        usd_per_1k_input=1.0,
        usd_per_1k_output=2.0,
        max_output_tokens=100,
        daily_cap_usd=cap,
        clock=clock or Clock(DAY),
    )


def test_each_call_reserves_its_worst_case_cost() -> None:
    inner = Counting()
    budget = _budget(inner, cap=1.0)
    assert budget.estimate(PROMPT) == pytest.approx(0.30)
    budget.complete(PROMPT)
    assert budget.spent_today_usd == pytest.approx(0.30)
    assert inner.calls == 1


def test_a_call_over_the_cap_is_refused_before_the_model_is_called() -> None:
    inner = Counting()
    budget = _budget(inner, cap=0.90)
    for _ in range(3):
        budget.complete(PROMPT)
    with pytest.raises(ProviderError) as err:
        budget.complete(PROMPT)
    assert err.value.reason == "budget_exceeded"
    assert inner.calls == 3
    assert budget.spent_today_usd == pytest.approx(0.90)


def test_the_cap_resets_on_a_new_utc_day() -> None:
    inner, clock = Counting(), Clock(DAY)
    budget = _budget(inner, cap=0.30, clock=clock)
    budget.complete(PROMPT)
    with pytest.raises(ProviderError):
        budget.complete(PROMPT)
    clock.now = DAY + timedelta(days=1)
    budget.complete(PROMPT)
    assert inner.calls == 2


def test_racing_callers_never_pass_the_cap() -> None:
    inner = Counting()
    budget = _budget(inner, cap=0.90)
    gate = threading.Barrier(10)

    def call() -> None:
        gate.wait()
        with contextlib.suppress(ProviderError):
            budget.complete(PROMPT)

    threads = [threading.Thread(target=call) for _ in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert inner.calls == 3


class SlowFloat(float):
    """Widens the gap between the cap check and the reservation, so an unlocked check races."""

    def __add__(self, other: object) -> float:
        time.sleep(0.05)
        return float(self) + float(other)  # type: ignore[arg-type]


def test_check_and_reserve_are_one_atomic_step() -> None:
    inner = Counting()
    budget = _budget(inner, cap=0.90)
    budget._spent = SlowFloat(0.60)  # test seam: room for exactly one more $0.30 call
    gate = threading.Barrier(2)

    def call() -> None:
        gate.wait()
        with contextlib.suppress(ProviderError):
            budget.complete(PROMPT)

    threads = [threading.Thread(target=call) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert inner.calls == 1
    assert budget.spent_today_usd == pytest.approx(0.90)


class Failing:
    def __init__(self) -> None:
        self.calls = 0

    def complete(self, prompt: str) -> str:
        self.calls += 1
        raise ProviderError("provider_timeout")


def test_a_failed_call_keeps_its_reservation_and_a_retry_pays_again() -> None:
    inner = Failing()
    budget = BudgetedProvider(
        inner,
        usd_per_1k_input=1.0,
        usd_per_1k_output=2.0,
        max_output_tokens=100,
        daily_cap_usd=0.60,
        clock=Clock(DAY),
    )
    for _ in range(2):
        with pytest.raises(ProviderError, match="provider_timeout"):
            budget.complete(PROMPT)
    with pytest.raises(ProviderError) as err:
        budget.complete(PROMPT)
    assert err.value.reason == "budget_exceeded"
    assert inner.calls == 2
    assert budget.spent_today_usd == pytest.approx(0.60)


def test_an_over_budget_ticket_goes_to_a_person() -> None:
    budget = _budget(Counting(), cap=0.10)
    allowed = categories(load_runbooks())
    result = run_triage(budget, build_prompt(openable_ticket("T-901"), allowed), allowed)
    assert isinstance(result, NeedsReview)
    assert result.reason == "budget_exceeded"


@pytest.mark.parametrize(
    "kwargs",
    [
        {"usd_per_1k_input": -1.0},
        {"usd_per_1k_output": float("nan")},
        {"daily_cap_usd": 0.0},
        {"daily_cap_usd": float("inf")},
        {"max_output_tokens": 0},
        {"max_output_tokens": True},
    ],
)
def test_bad_settings_are_refused(kwargs: dict[str, object]) -> None:
    settings: dict[str, object] = {
        "usd_per_1k_input": 1.0,
        "usd_per_1k_output": 2.0,
        "max_output_tokens": 100,
        "daily_cap_usd": 1.0,
    } | kwargs
    with pytest.raises(ValueError):
        BudgetedProvider(Counting(), clock=Clock(DAY), **settings)  # type: ignore[arg-type]


def test_metrics_text_exports_spend_and_cap() -> None:
    budget = _budget(Counting(), cap=1.0)
    budget.complete(PROMPT)
    text = metrics_text(budget)
    assert "# TYPE model_cost_usd gauge" in text
    assert "model_cost_usd 0.3" in text
    assert "model_budget_cap_usd 1.0" in text


def test_metrics_text_without_a_budget_reports_zero() -> None:
    assert "model_cost_usd 0.0" in metrics_text(None)
