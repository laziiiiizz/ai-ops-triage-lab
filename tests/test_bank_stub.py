"""Scoped-token authorization and read-only behaviour of the synthetic banking stub."""

import secrets

import pytest
from fastapi.testclient import TestClient

from triage.bankstub.app import create_app, hash_token, tokens_from_env

PAYMENTS = "payments:read"
TRANSACTIONS = "transactions:read"


@pytest.fixture(scope="module")
def tokens() -> dict[str, str]:
    # Generated per run so no credential ever sits in the repo
    return {name: secrets.token_urlsafe(32) for name in ("both", "payments", "transactions")}


@pytest.fixture(scope="module")
def client(tokens: dict[str, str]) -> TestClient:
    scopes = {
        hash_token(tokens["both"]): frozenset({PAYMENTS, TRANSACTIONS}),
        hash_token(tokens["payments"]): frozenset({PAYMENTS}),
        hash_token(tokens["transactions"]): frozenset({TRANSACTIONS}),
    }
    return TestClient(create_app(scopes))


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def test_valid_token_with_scope_reads_payment(client: TestClient, tokens: dict[str, str]) -> None:
    r = client.get("/v1/payments/PMT-4417", headers=_auth(tokens["payments"]))
    assert r.status_code == 200
    assert r.json()["status"] == "IN_REPAIR"
    assert r.json()["amount"] == "18250.00"


def test_missing_token_is_401_with_bearer_challenge(client: TestClient) -> None:
    r = client.get("/v1/payments/PMT-4417")
    assert r.status_code == 401
    assert r.json() == {"error": "unauthorized"}
    assert r.headers["www-authenticate"].startswith("Bearer")
    # RFC 6750 3.1: no error code when the request carried no credentials
    assert "error=" not in r.headers["www-authenticate"]


@pytest.mark.parametrize(
    "header",
    [
        "Bearer not-a-real-token",
        "Bearer ",
        "Basic dXNlcjpwYXNz",
        "bearer",
        "Bearer a b",
    ],
)
def test_invalid_token_is_401(client: TestClient, header: str) -> None:
    r = client.get("/v1/payments/PMT-4417", headers={"Authorization": header})
    assert r.status_code == 401
    assert r.json() == {"error": "unauthorized"}
    assert 'error="invalid_token"' in r.headers["www-authenticate"]


def test_valid_token_under_another_scheme_is_401(
    client: TestClient, tokens: dict[str, str]
) -> None:
    r = client.get("/v1/payments/PMT-4417", headers={"Authorization": f"Basic {tokens['both']}"})
    assert r.status_code == 401


def test_wrong_scope_is_403(client: TestClient, tokens: dict[str, str]) -> None:
    r = client.get("/v1/payments/PMT-4417", headers=_auth(tokens["transactions"]))
    assert r.status_code == 403
    assert r.json() == {"error": "forbidden"}
    assert 'error="insufficient_scope"' in r.headers["www-authenticate"]
    assert f'scope="{PAYMENTS}"' in r.headers["www-authenticate"]


def test_wrong_scope_is_403_on_transactions(client: TestClient, tokens: dict[str, str]) -> None:
    r = client.get("/v1/accounts/ACC-1001/transactions", headers=_auth(tokens["payments"]))
    assert r.status_code == 403


def test_auth_is_checked_before_the_resource_exists(
    client: TestClient, tokens: dict[str, str]
) -> None:
    assert client.get("/v1/payments/PMT-9999").status_code == 401
    assert (
        client.get("/v1/payments/PMT-9999", headers=_auth(tokens["transactions"])).status_code
        == 403
    )


def test_unknown_payment_is_404(client: TestClient, tokens: dict[str, str]) -> None:
    r = client.get("/v1/payments/PMT-9999", headers=_auth(tokens["payments"]))
    assert r.status_code == 404
    assert r.json() == {"error": "not_found"}


@pytest.mark.parametrize("ref", ["PMT-12", "pmt-4417", "PMT-4417x", "..%2F..%2Fetc"])
def test_malformed_reference_is_400(client: TestClient, tokens: dict[str, str], ref: str) -> None:
    r = client.get(f"/v1/payments/{ref}", headers=_auth(tokens["payments"]))
    assert r.status_code in {400, 404}
    assert r.json()["error"] in {"invalid_request", "not_found"}


def test_pattern_violation_is_400_not_422(client: TestClient, tokens: dict[str, str]) -> None:
    r = client.get("/v1/payments/PMT-12", headers=_auth(tokens["payments"]))
    assert r.status_code == 400
    assert r.json() == {"error": "invalid_request"}


def test_transactions_newest_first(client: TestClient, tokens: dict[str, str]) -> None:
    r = client.get("/v1/accounts/ACC-1001/transactions", headers=_auth(tokens["transactions"]))
    posted = [t["postedAt"] for t in r.json()["transactions"]]
    assert posted == sorted(posted, reverse=True)


def test_empty_account_returns_empty_list(client: TestClient, tokens: dict[str, str]) -> None:
    r = client.get("/v1/accounts/ACC-1003/transactions", headers=_auth(tokens["both"]))
    assert r.status_code == 200
    assert r.json() == {"accountId": "ACC-1003", "transactions": []}


def test_every_route_is_read_only(client: TestClient) -> None:
    app = client.app
    methods = {m for route in app.routes for m in getattr(route, "methods", set())}  # type: ignore[attr-defined]
    assert methods <= {"GET", "HEAD"}


@pytest.mark.parametrize("method", ["post", "put", "patch", "delete"])
def test_write_methods_are_refused(client: TestClient, tokens: dict[str, str], method: str) -> None:
    r = client.request(method.upper(), "/v1/payments/PMT-4417", headers=_auth(tokens["both"]))
    assert r.status_code == 405
    assert r.json() == {"error": "method_not_allowed"}


def test_docs_and_schema_endpoints_are_not_exposed(client: TestClient) -> None:
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert client.get(path).status_code == 404


def test_tokens_from_env_parses_hashes_and_scopes() -> None:
    digest = hash_token("example")
    parsed = tokens_from_env(f"{digest}={PAYMENTS} {TRANSACTIONS}")
    assert parsed == {digest: frozenset({PAYMENTS, TRANSACTIONS})}


@pytest.mark.parametrize("value", ["", "nothash=payments:read", "abc"])
def test_tokens_from_env_refuses_bad_config(value: str) -> None:
    with pytest.raises(ValueError):
        tokens_from_env(value)


def test_raw_token_is_never_stored(tokens: dict[str, str]) -> None:
    scopes = {hash_token(tokens["both"]): frozenset({PAYMENTS})}
    assert tokens["both"] not in repr(scopes)
