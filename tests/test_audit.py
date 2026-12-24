import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

from triage.audit import GENESIS, AuditLog, first_broken_event, read_jsonl

T0 = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)


def _clock() -> Callable[[], datetime]:
    ticks = iter(T0 + timedelta(seconds=i) for i in range(1000))
    return lambda: next(ticks)


def _log() -> AuditLog:
    log = AuditLog(_clock())
    log.append("intake", {"ticket_id": "T-005"})
    log.append("triage", {"category": "payment_not_received", "confidence": 0.9})
    log.append("outcome", {"outcome": "simulated"})
    return log


def _dicts(log: AuditLog) -> list[dict[str, object]]:
    return [dict(e.as_dict()) for e in log.events]


def test_events_link_from_genesis() -> None:
    events = _log().events
    assert events[0].prev == GENESIS
    assert [e.prev for e in events[1:]] == [e.digest for e in events[:-1]]
    assert first_broken_event(_dicts(_log())) is None


def test_edited_data_breaks_the_chain_at_that_event() -> None:
    rows = _dicts(_log())
    rows[1]["data"] = {"category": "wire_repair", "confidence": 0.9}
    assert first_broken_event(rows) == 1


def test_deleted_event_breaks_the_chain() -> None:
    rows = _dicts(_log())
    del rows[1]
    assert first_broken_event(rows) == 1


def test_recomputed_digest_still_breaks_the_next_link() -> None:
    log = _log()
    rows = _dicts(log)
    forged = AuditLog(_clock())
    forged.append("intake", {"ticket_id": "T-999"})
    rows[0] = dict(forged.events[0].as_dict())
    assert first_broken_event(rows) == 1


def test_edited_prev_link_alone_is_detected() -> None:
    rows = _dicts(_log())
    rows[2]["prev"] = GENESIS
    assert first_broken_event(rows) == 2


def test_missing_field_is_reported_not_raised() -> None:
    rows = _dicts(_log())
    del rows[2]["kind"]
    assert first_broken_event(rows) == 2


def test_pii_is_redacted_before_hashing(tmp_path: Path) -> None:
    log = AuditLog(_clock())
    log.append("review", {"reason": "called 555-867-5309 to confirm", "nested": ["x@corp.test"]})
    path = tmp_path / "audit.jsonl"
    log.write_jsonl(path)
    text = path.read_text(encoding="utf-8")
    assert "555-867-5309" not in text
    assert "x@corp.test" not in text
    assert "[REDACTED:PHONE]" in text
    assert first_broken_event(read_jsonl(path)) is None


def test_jsonl_round_trip_keeps_order(tmp_path: Path) -> None:
    path = tmp_path / "audit.jsonl"
    _log().write_jsonl(path)
    rows = read_jsonl(path)
    assert [r["kind"] for r in rows] == ["intake", "triage", "outcome"]
    assert all(json.dumps(r) for r in rows)
