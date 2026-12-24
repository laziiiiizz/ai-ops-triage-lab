import json
from pathlib import Path

import pytest

from triage.runbooks import RunbookError, load_runbooks


def _runbook(i: int, **overrides: object) -> dict[str, object]:
    body: dict[str, object] = {
        "id": f"RB-{i:02d}",
        "category": f"cat_{chr(96 + i)}",
        "title": f"Title {i}",
        "summary": "Short summary.",
        "steps": ["Step one.", "Step two.", "Step three."],
        "escalation": "Escalate to the lead.",
    }
    body.update(overrides)
    return body


def _write(tmp_path: Path, runbooks: list[dict[str, object]]) -> Path:
    path = tmp_path / "runbooks.json"
    path.write_text(json.dumps({"provenance": "test", "runbooks": runbooks}), encoding="utf-8")
    return path


def test_repo_runbooks_load_with_twelve_unique_categories() -> None:
    runbooks = load_runbooks()
    assert len(runbooks) == 12
    assert len({r.category for r in runbooks}) == 12
    assert all(3 <= len(r.steps) <= 10 and r.escalation for r in runbooks)


def test_duplicate_id_is_refused(tmp_path: Path) -> None:
    path = _write(tmp_path, [_runbook(1), _runbook(2, id="RB-01")])
    with pytest.raises(RunbookError, match="duplicate id"):
        load_runbooks(path)


def test_duplicate_category_is_refused(tmp_path: Path) -> None:
    path = _write(tmp_path, [_runbook(1), _runbook(2, category="cat_a")])
    with pytest.raises(RunbookError, match="duplicate category"):
        load_runbooks(path)


def test_too_few_steps_is_refused(tmp_path: Path) -> None:
    path = _write(tmp_path, [_runbook(1, steps=["Only one."])])
    with pytest.raises(RunbookError, match="RB-01"):
        load_runbooks(path)


def test_unknown_field_is_refused(tmp_path: Path) -> None:
    path = _write(tmp_path, [_runbook(1, action="release_payment")])
    with pytest.raises(RunbookError):
        load_runbooks(path)


def test_bad_id_format_is_refused(tmp_path: Path) -> None:
    path = _write(tmp_path, [_runbook(1, id="runbook-1")])
    with pytest.raises(RunbookError):
        load_runbooks(path)


def test_missing_provenance_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "runbooks.json"
    path.write_text(json.dumps({"runbooks": [_runbook(1)]}), encoding="utf-8")
    with pytest.raises(RunbookError, match="provenance"):
        load_runbooks(path)
