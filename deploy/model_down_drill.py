"""Model-down drill on the compose stack: both alerts must fire and clear.

  python deploy/model_down_drill.py --report out/model-down.json

Starts its own stack with fresh keys and removes the stack and its database at the end.
"""

import argparse
import json
import os
import secrets
import subprocess
import time
import urllib.request
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
PROMETHEUS = "http://127.0.0.1:9091"
ANALYST = "human:lee.analyst"

# Runs inside the app container: signs in, opens one ticket and prints how the case ended
OPEN_CASE = """
import http.cookiejar, re, sys, urllib.parse, urllib.request
from datetime import UTC, datetime
from pathlib import Path
from triage.casestore import CaseStore
from triage.demo import identity_from_env
base, who, ticket = "http://127.0.0.1:8000", sys.argv[1], sys.argv[2]
jar = urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar())
web = urllib.request.build_opener(jar)
def csrf(path):
    return re.search(r'name="csrf" value="([^"]+)"', web.open(base + path).read().decode())[1]
def post(path, **form):
    return web.open(base + path, urllib.parse.urlencode(form).encode()).geturl()
token = identity_from_env().issue_login(who, at=datetime.now(UTC))
post("/login", csrf=csrf("/login"), principal=who, token=token)
rid = post("/cases", csrf=csrf("/"), ticket_id=ticket).rsplit("/", 1)[-1]
store = CaseStore(Path("/state/web.db"))
triage = next(e.data for e in store.events(rid) if e.kind == "triage")
print(triage.get("needs_review") or "suggested " + triage["result"]["category"])
"""


class Drill:
    def __init__(self) -> None:
        self.env = {
            **os.environ,
            "AIOPS_SYNTHETIC_IDP_KEY": secrets.token_hex(32),
            "AIOPS_METRICS_TOKEN": secrets.token_urlsafe(32),
        }
        self.steps: list[dict[str, Any]] = []

    def compose(self, *args: str) -> str:
        cmd = ["docker", "compose", "-f", str(HERE / "compose.yml"), *args]
        done = subprocess.run(  # noqa: S603
            cmd,
            env=self.env,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=300,
            check=False,
        )
        if done.returncode != 0:
            raise RuntimeError(f"docker compose {args[0]}: {done.stderr.strip()[-400:]}")
        return done.stdout.strip()

    def note(self, step: str, ok: bool, detail: str = "") -> None:
        at = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.steps.append({"at": at, "step": step, "ok": ok, "detail": detail})
        print("PASS" if ok else "FAIL", at, step, detail, flush=True)

    def open_case(self, ticket: str, want: str) -> None:
        got = self.compose("exec", "-T", "app", "python", "-c", OPEN_CASE, ANALYST, ticket)
        self.note(f"{ticket} ends as expected", got == want, got)

    def wait(self, step: str, done: Callable[[], bool], seconds: int = 90) -> None:
        start = time.monotonic()
        while time.monotonic() - start < seconds:
            if done():
                self.note(step, True, f"after {time.monotonic() - start:.0f} s")
                return
            time.sleep(1)
        self.note(step, False, f"not within {seconds} s")


def _prometheus(path: str) -> Any:
    try:
        with urllib.request.urlopen(PROMETHEUS + path, timeout=5) as resp:  # noqa: S310
            return json.load(resp)["data"]
    except (OSError, ValueError):
        return None


def firing() -> set[str] | None:
    data = _prometheus("/api/v1/alerts")
    if data is None:
        return None
    return {a["labels"]["alertname"] for a in data["alerts"] if a["state"] == "firing"}


def scraped() -> bool:
    data = _prometheus("/api/v1/targets")
    return bool(data) and [t["health"] for t in data["activeTargets"]] == ["up"]


def run(drill: Drill) -> None:
    drill.compose("up", "-d", "--build", "--wait")
    drill.wait("Prometheus scrapes the app", scraped)
    drill.open_case("T-901", "suggested payment_not_received")
    drill.note("no alert while healthy", firing() == set())

    drill.compose("stop", "model")
    drill.open_case("T-902", "provider_unreachable")
    drill.wait("TriageModelDown fires alone", lambda: firing() == {"TriageModelDown"})
    drill.compose("start", "model")
    time.sleep(2)
    drill.open_case("T-903", "suggested payment_not_received")
    drill.wait("TriageModelDown clears", lambda: firing() == set())

    drill.compose("stop", "app")
    drill.wait("TriageAppDown fires alone", lambda: firing() == {"TriageAppDown"})
    drill.compose("up", "-d", "--wait", "app")
    drill.wait("TriageAppDown clears", lambda: firing() == set())


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--report", type=Path, required=True)
    args = parser.parse_args()
    drill = Drill()
    try:
        run(drill)
    except (RuntimeError, subprocess.TimeoutExpired) as exc:
        drill.note("drill finished", False, str(exc))
    finally:
        drill.compose("down", "--volumes")
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(json.dumps(drill.steps, indent=1) + "\n", encoding="utf-8", newline="\n")
    passed = sum(s["ok"] for s in drill.steps)
    print(f"{passed}/{len(drill.steps)} steps passed")
    return 0 if passed == len(drill.steps) else 1


if __name__ == "__main__":
    raise SystemExit(main())
