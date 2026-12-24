"""Run every quality gate and exit non-zero if any gate fails or its tool is missing."""

import shutil
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass

GATES: dict[str, list[str]] = {
    "ruff": ["ruff", "check", "src", "tests", "tools"],
    "format": ["ruff", "format", "--check", "src", "tests", "tools"],
    "mypy": ["mypy", "src", "tests", "tools"],
    "pytest": ["pytest", "-q"],
    "semgrep": [
        "semgrep",
        "scan",
        "--config",
        "p/python",
        "--config",
        "p/secrets",
        "--error",
        "--quiet",
        "--metrics=off",
        "src",
        "tools",
    ],
    "gitleaks": ["gitleaks", "dir", ".", "--redact", "--no-banner", "--log-level", "warn"],
}


@dataclass(frozen=True, slots=True)
class GateResult:
    name: str
    ok: bool
    detail: str


Runner = Callable[[Sequence[str]], int]


def _run(cmd: Sequence[str]) -> int:
    return subprocess.run(list(cmd), check=False).returncode  # noqa: S603 (fixed argv, no shell)


def run_gates(
    gates: dict[str, list[str]],
    runner: Runner = _run,
    which: Callable[[str], str | None] = shutil.which,
) -> list[GateResult]:
    """Run each gate; a missing tool counts as a failure so a gate can never be skipped silently."""
    results = []
    for name, cmd in gates.items():
        if which(cmd[0]) is None:
            results.append(GateResult(name, ok=False, detail=f"{cmd[0]} not installed"))
            continue
        code = runner(cmd)
        results.append(GateResult(name, ok=code == 0, detail=f"exit {code}"))
    return results


def main(argv: Sequence[str] = ()) -> int:
    selected = {k: v for k, v in GATES.items() if not argv or k in argv}
    if not selected:
        print(f"unknown gate; choose from {', '.join(GATES)}")
        return 2
    results = run_gates(selected)
    for r in results:
        print(f"{'PASS' if r.ok else 'FAIL'}  {r.name:<9} {r.detail}")
    failed = [r.name for r in results if not r.ok]
    print(f"{len(results) - len(failed)}/{len(results)} gates passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
