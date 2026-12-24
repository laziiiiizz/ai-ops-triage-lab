import json
import time

import pytest

from triage.schema import MAX_RAW_CHARS, NeedsReview, Priority, TriageResult, parse_triage

CATEGORIES = frozenset({"wire_repair", "ach_return", "duplicate_payment", "sanctions_hold"})


def _valid(**overrides: object) -> str:
    body: dict[str, object] = {
        "category": "ach_return",
        "priority": "high",
        "confidence": 0.82,
        "missing_info": ["original trace number"],
        "summary": "ACH debit returned R01, customer asks for retry date.",
    }
    body.update(overrides)
    return json.dumps(body)


def test_valid_output_becomes_triage_result() -> None:
    result = parse_triage(_valid(), CATEGORIES)
    assert isinstance(result, TriageResult)
    assert result.category == "ach_return"
    assert result.priority is Priority.HIGH
    assert result.confidence == pytest.approx(0.82)


def test_markdown_fenced_json_is_accepted() -> None:
    result = parse_triage("```json\n" + _valid() + "\n```", CATEGORIES)
    assert isinstance(result, TriageResult)


def test_non_json_needs_review() -> None:
    result = parse_triage("Sure! This looks like an ACH return.", CATEGORIES)
    assert result == NeedsReview(reason="invalid_json")


def test_json_array_needs_review() -> None:
    result = parse_triage("[1, 2, 3]", CATEGORIES)
    assert isinstance(result, NeedsReview)
    assert result.reason == "schema"


def test_missing_field_needs_review() -> None:
    body = json.loads(_valid())
    del body["priority"]
    assert parse_triage(json.dumps(body), CATEGORIES) == NeedsReview(reason="schema")


@pytest.mark.parametrize("confidence", [-0.01, 1.01, "high"])
def test_confidence_out_of_range_needs_review(confidence: object) -> None:
    assert parse_triage(_valid(confidence=confidence), CATEGORIES) == NeedsReview(reason="schema")


def test_unknown_category_needs_review() -> None:
    result = parse_triage(_valid(category="refund_everything"), CATEGORIES)
    assert result == NeedsReview(reason="unknown_category")


def test_extra_action_field_is_rejected() -> None:
    # A ticket can try to smuggle an instruction into the model's output; unknown keys never pass.
    result = parse_triage(_valid(action="release_hold"), CATEGORIES)
    assert result == NeedsReview(reason="schema")


def test_oversized_output_needs_review() -> None:
    raw = _valid(summary="x" * MAX_RAW_CHARS)
    assert parse_triage(raw, CATEGORIES) == NeedsReview(reason="too_large")


def test_summary_length_is_capped() -> None:
    assert parse_triage(_valid(summary="y" * 501), CATEGORIES) == NeedsReview(reason="schema")


def test_empty_category_set_is_a_programming_error() -> None:
    with pytest.raises(ValueError, match="allowed_categories"):
        parse_triage(_valid(), frozenset())


@pytest.mark.parametrize(
    "raw",
    [
        "```json" + " " * 19_000 + "x",
        "```" + " \n" * 9_000 + "```",
        "```json\n" + " " * 18_000 + "{}" + " " * 1_000,
    ],
)
def test_pathological_fence_padding_is_parsed_in_linear_time(raw: str) -> None:
    started = time.perf_counter()
    result = parse_triage(raw, CATEGORIES)
    assert time.perf_counter() - started < 0.5
    assert isinstance(result, NeedsReview)


@pytest.mark.parametrize(
    "raw",
    [
        "```\n{payload}\n```",
        "  ```json   {payload}   ```  ",
        "```JSON\n{payload}\n```",
    ],
)
def test_fence_variants_still_parse(raw: str) -> None:
    result = parse_triage(raw.replace("{payload}", _valid()), CATEGORIES)
    assert not isinstance(result, NeedsReview)


@pytest.mark.parametrize("dup", ['"category": "sanctions_hold"', '"confidence": 0.1'])
def test_duplicate_keys_go_to_review(dup: str) -> None:
    # json.loads keeps the last duplicate, so raw text and parsed result could disagree
    raw = _valid()[:-1] + ", " + dup + "}"
    result = parse_triage(raw, CATEGORIES)
    assert isinstance(result, NeedsReview)
    assert result.reason == "duplicate_keys"


def test_nested_duplicate_keys_go_to_review() -> None:
    raw = _valid()[:-1] + ', "missing_info": [], "x": {"a": 1, "a": 2}}'
    assert parse_triage(raw, CATEGORIES) == NeedsReview(reason="duplicate_keys")
