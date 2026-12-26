from pathlib import Path

import pytest

from triage.catalog import openable_ticket, openable_tickets
from triage.scenarios import run_scenarios
from triage.splits import load_manifest


def test_every_scenario_reaches_its_expected_outcome(tmp_path: Path) -> None:
    results = run_scenarios(tmp_path / "s.db")
    failed = [(r.name, r.expected, r.actual) for r in results if not r.passed]
    assert failed == []
    assert len(results) == 14


def test_execution_scenarios_run_once_inside_their_own_window(tmp_path: Path) -> None:
    actual = {r.name: r.actual for r in run_scenarios(tmp_path / "s.db")}
    assert actual["approved case executes once through the ledger"] == "succeeded"
    assert actual["replayed execution is refused"] == "refused (already_consumed)"
    assert (
        actual["execution after the 15-minute window is refused"]
        == "refused (authorization_expired)"
    )
    assert actual["rejected case never executes"] == "refused (not_approved)"


def test_scenario_run_refuses_to_overwrite_evidence(tmp_path: Path) -> None:
    db = tmp_path / "s.db"
    db.write_bytes(b"")
    with pytest.raises(FileExistsError):
        run_scenarios(db)


def test_catalog_never_offers_heldout_tickets() -> None:
    heldout = set(load_manifest().splits["heldout"])
    offered = openable_tickets()
    assert heldout.isdisjoint(offered)
    assert {s for s, _ in offered.values()} == {"dev", "pilot", "demo", "helpdesk"}
    with pytest.raises(LookupError):
        openable_ticket(sorted(heldout)[0])
