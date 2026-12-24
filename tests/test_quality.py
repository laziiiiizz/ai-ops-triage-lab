import sys
from collections.abc import Sequence
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

from quality import GATES, main, run_gates

TWO = {"a": ["tool-a", "x"], "b": ["tool-b", "y"]}


def _found(name: str) -> str | None:
    return f"/bin/{name}"


def test_all_gates_pass_when_every_command_exits_zero() -> None:
    results = run_gates(TWO, runner=lambda cmd: 0, which=_found)
    assert [r.ok for r in results] == [True, True]


def test_one_failing_command_fails_that_gate_only() -> None:
    def runner(cmd: Sequence[str]) -> int:
        return 1 if cmd[0] == "tool-b" else 0

    results = run_gates(TWO, runner=runner, which=_found)
    assert [(r.name, r.ok) for r in results] == [("a", True), ("b", False)]


def test_missing_tool_is_a_failure_not_a_skip() -> None:
    ran: list[str] = []

    def runner(cmd: Sequence[str]) -> int:
        ran.append(cmd[0])
        return 0

    results = run_gates(TWO, runner=runner, which=lambda n: None if n == "tool-a" else "/x")
    assert results[0].ok is False
    assert "not installed" in results[0].detail
    assert ran == ["tool-b"]


def test_every_required_gate_is_configured() -> None:
    assert set(GATES) == {"ruff", "format", "mypy", "pytest", "semgrep", "gitleaks"}


def test_unknown_gate_name_is_rejected() -> None:
    assert main(["no-such-gate"]) == 2
