import pytest

from triage.metrics import MeteredProvider
from triage.provider import ProviderError


class Scripted:
    def __init__(self, *outcomes: str) -> None:
        self._outcomes = iter(outcomes)

    def complete(self, prompt: str) -> str:
        outcome = next(self._outcomes)
        if outcome != "ok":
            raise ProviderError(outcome)
        return f"reply to {prompt}"


def _run(*outcomes: str) -> MeteredProvider:
    metered = MeteredProvider(Scripted(*outcomes))
    for outcome in outcomes:
        if outcome == "ok":
            assert metered.complete("p") == "reply to p"
        else:
            with pytest.raises(ProviderError, match=outcome):
                metered.complete("p")
    return metered


def test_nothing_is_claimed_before_the_first_call() -> None:
    assert "triage_model_last_call_ok" not in _run().text()


def test_calls_are_counted_by_outcome() -> None:
    text = _run("ok", "provider_timeout", "ok", "provider_timeout", "provider_timeout").text()
    assert 'triage_model_calls_total{outcome="ok"} 2\n' in text
    assert 'triage_model_calls_total{outcome="provider_timeout"} 3\n' in text


@pytest.mark.parametrize(
    ("outcomes", "value"),
    [
        (("ok", "provider_unreachable"), 0),
        (("provider_unreachable", "ok"), 1),
        (("ok", "budget_exceeded"), 1),
        (("provider_timeout", "budget_exceeded"), 0),
    ],
)
def test_the_gauge_follows_the_last_call_that_reached_for_the_model(
    outcomes: tuple[str, ...], value: int
) -> None:
    assert f"triage_model_last_call_ok {value}\n" in _run(*outcomes).text()
