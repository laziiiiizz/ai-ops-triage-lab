"""Any implementation of the banking lookup API must pass these checks against the contract.

By default they run against the Python stub. Set BANK_CONTRACT_BASE_URL plus
BANK_CONTRACT_TOKEN_PAYMENTS and BANK_CONTRACT_TOKEN_TRANSACTIONS to check another server,
for example a later Java/Spring service.
"""

import json
import os
import secrets
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from jsonschema import Draft202012Validator

from triage.bankstub.app import REQUIRED_SCOPES, create_app, hash_token
from triage.bankstub.store import load_store

CONTRACT_PATH = Path(__file__).resolve().parents[1] / "contracts" / "bank-stub.openapi.json"
CONTRACT: dict[str, Any] = json.loads(CONTRACT_PATH.read_text(encoding="utf-8"))
OPERATIONS = [
    (path, op)
    for path, item in CONTRACT["paths"].items()
    for method, op in item.items()
    if method == "get"
]
NOT_FOUND_IDS = {"paymentRef": "PMT-0000", "accountId": "ACC-0000"}


def _schema(ref_holder: dict[str, Any]) -> Draft202012Validator:
    return Draft202012Validator({**ref_holder, "components": CONTRACT["components"]})


def _response_schema(op: dict[str, Any], status: str) -> Draft202012Validator:
    response = op["responses"][status]
    if "$ref" in response:
        response = CONTRACT["components"]["responses"][response["$ref"].rsplit("/", 1)[1]]
    return _schema(response["content"]["application/json"]["schema"])


def _url(path: str, op: dict[str, Any], value: str | None = None) -> str:
    param = op["parameters"][0]
    return path.replace("{" + param["name"] + "}", value or param["example"])


@pytest.fixture(scope="module")
def setup() -> Iterator[tuple[httpx.Client, dict[str, str]]]:
    base = os.environ.get("BANK_CONTRACT_BASE_URL")
    if base:
        tokens = {
            "payments:read": os.environ["BANK_CONTRACT_TOKEN_PAYMENTS"],
            "transactions:read": os.environ["BANK_CONTRACT_TOKEN_TRANSACTIONS"],
        }
        with httpx.Client(base_url=base) as client:
            yield client, tokens
        return
    tokens = {scope: secrets.token_urlsafe(32) for scope in ("payments:read", "transactions:read")}
    app = create_app({hash_token(t): frozenset({s}) for s, t in tokens.items()})
    with TestClient(app) as client:
        yield client, tokens


def _other_scope(scope: str) -> str:
    return next(s for s in ("payments:read", "transactions:read") if s != scope)


@pytest.mark.parametrize(
    ("path", "op"), OPERATIONS, ids=[op["operationId"] for _, op in OPERATIONS]
)
class TestOperation:
    def test_success_matches_schema(
        self, setup: tuple[httpx.Client, dict[str, str]], path: str, op: dict[str, Any]
    ) -> None:
        client, tokens = setup
        r = client.get(
            _url(path, op), headers={"Authorization": f"Bearer {tokens[op['x-required-scope']]}"}
        )
        assert r.status_code == 200
        _response_schema(op, "200").validate(r.json())

    def test_missing_token(
        self, setup: tuple[httpx.Client, dict[str, str]], path: str, op: dict[str, Any]
    ) -> None:
        client, _ = setup
        r = client.get(_url(path, op))
        assert r.status_code == 401
        _response_schema(op, "401").validate(r.json())

    def test_insufficient_scope(
        self, setup: tuple[httpx.Client, dict[str, str]], path: str, op: dict[str, Any]
    ) -> None:
        client, tokens = setup
        token = tokens[_other_scope(op["x-required-scope"])]
        r = client.get(_url(path, op), headers={"Authorization": f"Bearer {token}"})
        assert r.status_code == 403
        _response_schema(op, "403").validate(r.json())

    def test_invalid_parameter(
        self, setup: tuple[httpx.Client, dict[str, str]], path: str, op: dict[str, Any]
    ) -> None:
        client, tokens = setup
        auth = {"Authorization": f"Bearer {tokens[op['x-required-scope']]}"}
        r = client.get(_url(path, op, "X-1"), headers=auth)
        assert r.status_code == 400
        _response_schema(op, "400").validate(r.json())

    def test_not_found(
        self, setup: tuple[httpx.Client, dict[str, str]], path: str, op: dict[str, Any]
    ) -> None:
        client, tokens = setup
        auth = {"Authorization": f"Bearer {tokens[op['x-required-scope']]}"}
        r = client.get(_url(path, op, NOT_FOUND_IDS[op["parameters"][0]["name"]]), headers=auth)
        assert r.status_code == 404
        _response_schema(op, "404").validate(r.json())


def test_stub_routes_match_contract_paths() -> None:
    app = create_app({hash_token("x"): frozenset()})
    routes = {r.path for r in app.routes if getattr(r, "methods", None)}  # type: ignore[attr-defined]
    assert routes == set(CONTRACT["paths"])


def test_stub_scopes_match_contract() -> None:
    assert {op["operationId"]: op["x-required-scope"] for _, op in OPERATIONS} == REQUIRED_SCOPES


def test_all_stub_data_matches_contract_schemas() -> None:
    store = load_store()
    payment = _schema({"$ref": "#/components/schemas/Payment"})
    listing = _schema({"$ref": "#/components/schemas/TransactionList"})
    for p in store.payments.values():
        payment.validate(p)
    for account_id, txns in store.accounts.items():
        listing.validate({"accountId": account_id, "transactions": txns})


def test_contract_is_read_only() -> None:
    methods = {m for item in CONTRACT["paths"].values() for m in item}
    assert methods == {"get"}
