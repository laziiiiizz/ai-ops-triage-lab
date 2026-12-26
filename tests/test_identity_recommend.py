import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from triage.identity import IdentityError, SyntheticIdentityProvider, load_directory
from triage.policy import ACTION_TIER, TIER_BY_CATEGORY, Action, Tier
from triage.recommend import RECOMMENDED_ACTION, policy_version, recommend
from triage.runbooks import HELPDESK_RUNBOOKS_PATH, categories, load_runbooks

IDP = SyntheticIdentityProvider(b"k" * 32, load_directory())
ARGS = ("human:dana.reviewer", "a" * 32, "approve", "c" * 64)
NOW = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)
R = "Checked the payment record and runbook steps."


def test_issued_token_verifies_only_for_its_exact_binding() -> None:
    token = IDP.issue(*ARGS, reason=R, at=NOW)
    assert IDP.verify(token, *ARGS, reason=R, at=NOW)
    for i, other in enumerate(["human:sam.lead", "b" * 32, "reject", "d" * 64]):
        changed = list(ARGS)
        changed[i] = other
        assert not IDP.verify(token, *changed, reason=R, at=NOW)


def test_token_binds_the_reviewers_reason() -> None:
    token = IDP.issue(*ARGS, reason=R, at=NOW)
    assert IDP.verify(token, *ARGS, reason=f"  {R}\n", at=NOW)  # trimmed as decide trims
    for other in ("Different reason added later by someone else.", "", R + "."):
        assert not IDP.verify(token, *ARGS, reason=other, at=NOW)


def test_other_key_and_unknown_principals_fail() -> None:
    other = SyntheticIdentityProvider(b"x" * 32, load_directory())
    assert not other.verify(IDP.issue(*ARGS, reason=R, at=NOW), *ARGS, reason=R, at=NOW)
    with pytest.raises(IdentityError):
        IDP.issue("human:mallory", *ARGS[1:], reason=R, at=NOW)
    assert not IDP.verify("anything", "human:mallory", *ARGS[1:], reason=R, at=NOW)
    assert not IDP.verify("tést", *ARGS, reason=R, at=NOW)


def test_short_key_and_unsourced_directory_are_refused(tmp_path: Path) -> None:
    with pytest.raises(IdentityError):
        SyntheticIdentityProvider(b"short", load_directory())
    bad = tmp_path / "r.json"
    bad.write_text(json.dumps({"reviewers": {}}), encoding="utf-8")
    with pytest.raises(IdentityError):
        load_directory(bad)


def test_recovery_and_l1_roles_are_not_approver_roles() -> None:
    from triage.identity import APPROVER_ROLES

    assert not IDP.roles("human:rita.recovery") & APPROVER_ROLES  # type: ignore[operator]
    assert not IDP.roles("human:lee.analyst") & APPROVER_ROLES  # type: ignore[operator]


def test_every_category_is_mapped_and_unknown_fails_closed() -> None:
    both = load_runbooks() + load_runbooks(HELPDESK_RUNBOOKS_PATH)
    assert set(RECOMMENDED_ACTION) == categories(both) == set(TIER_BY_CATEGORY)
    assert recommend("not_a_category") is None
    assert recommend("fx_rate_dispute") is None


@pytest.mark.parametrize("category", ["sanctions_hold", "unauthorized_debit"])
def test_no_money_or_hold_release_for_compliance_and_fraud(category: str) -> None:
    assert recommend(category) is Action.ESCALATE


def test_no_recommendation_releases_a_hold() -> None:
    assert Action.RELEASE_HOLD not in RECOMMENDED_ACTION.values()


def test_only_two_categories_can_reach_an_executable_tier() -> None:
    executable = {
        c
        for c, a in RECOMMENDED_ACTION.items()
        if a is not None and max(TIER_BY_CATEGORY[c], ACTION_TIER[a]) is not Tier.RECOMMEND_ONLY
    }
    assert executable == {"payment_not_received", "missed_cutoff"}


def test_policy_version_is_stable_and_tracks_the_tables(monkeypatch: pytest.MonkeyPatch) -> None:
    v = policy_version()
    assert v == policy_version() and len(v) == 64
    import triage.recommend as rec

    monkeypatch.setattr(
        rec, "RECOMMENDED_ACTION", {**RECOMMENDED_ACTION, "fx_rate_dispute": Action.ESCALATE}
    )
    assert policy_version() != v


def test_policy_version_tracks_the_tier_rule(monkeypatch: pytest.MonkeyPatch) -> None:
    v = policy_version()
    monkeypatch.setattr("triage.recommend.TIER_RULE", "another rule")
    assert policy_version() != v


def test_token_expires_and_its_expiry_cannot_be_edited() -> None:
    token = IDP.issue(*ARGS, reason=R, at=NOW, ttl=timedelta(minutes=5))
    assert IDP.verify(token, *ARGS, reason=R, at=NOW + timedelta(minutes=5))
    assert not IDP.verify(token, *ARGS, reason=R, at=NOW + timedelta(minutes=5, seconds=1))
    exp, _, mac = token.partition(".")
    assert not IDP.verify(f"{int(exp) + 3600}.{mac}", *ARGS, reason=R, at=NOW)


@pytest.mark.parametrize("ttl", [timedelta(0), timedelta(minutes=16)])
def test_token_lifetime_is_bounded(ttl: timedelta) -> None:
    with pytest.raises(IdentityError):
        IDP.issue(*ARGS, reason=R, at=NOW, ttl=ttl)


@pytest.mark.parametrize("token", ["", "abc", ".x", "99999999999999.x", "-5.x", "1.5.x"])
def test_malformed_tokens_fail_closed(token: str) -> None:
    assert not IDP.verify(token, *ARGS, reason=R, at=NOW)
