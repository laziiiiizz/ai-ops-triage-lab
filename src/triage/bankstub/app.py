"""Read-only banking lookup API behind scoped bearer tokens.

contracts/bank-stub.openapi.json is the source of truth for paths, scopes and payloads.
"""

import hashlib
import hmac
import re
from collections.abc import Callable, Mapping
from typing import Annotated, Any

from fastapi import Depends, FastAPI, HTTPException, Path, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from triage.bankstub.store import Store, load_store

PAYMENTS_READ = "payments:read"
TRANSACTIONS_READ = "transactions:read"
KNOWN_SCOPES = frozenset({PAYMENTS_READ, TRANSACTIONS_READ})
REQUIRED_SCOPES = {"getPayment": PAYMENTS_READ, "listTransactions": TRANSACTIONS_READ}

_REALM = 'Bearer realm="bank-stub"'
_DIGEST = re.compile(r"^[0-9a-f]{64}$")
_ERROR_CODES = {
    400: "invalid_request",
    401: "unauthorized",
    403: "forbidden",
    404: "not_found",
    405: "method_not_allowed",
}

ScopeTable = Mapping[str, frozenset[str]]


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def tokens_from_env(value: str) -> dict[str, frozenset[str]]:
    """Parse "sha256hex=scope scope;sha256hex=scope" so only token hashes live in config."""
    table: dict[str, frozenset[str]] = {}
    for entry in filter(None, (part.strip() for part in value.split(";"))):
        digest, sep, scopes_text = entry.partition("=")
        scopes = frozenset(scopes_text.split())
        if not sep or not _DIGEST.match(digest) or not scopes or not scopes <= KNOWN_SCOPES:
            raise ValueError("token config entries must be sha256hex=known-scope ...")
        table[digest] = scopes
    if not table:
        raise ValueError("token config is empty")
    return table


def _bearer_token(request: Request) -> str | None:
    header = request.headers.get("authorization")
    if header is None:
        return None
    scheme, _, token = header.partition(" ")
    # A malformed value can never hash-match, so it falls through to invalid_token
    if scheme.lower() != "bearer":
        return ""
    return token


def _scopes_for(token: str, table: ScopeTable) -> frozenset[str] | None:
    digest = hash_token(token)
    found = None
    # Compare every entry so lookup time does not reveal which hash matched
    for known, scopes in table.items():
        if hmac.compare_digest(known, digest):
            found = scopes
    return found


def _require(scope: str, table: ScopeTable) -> Callable[[Request], None]:
    def check(request: Request) -> None:
        token = _bearer_token(request)
        if token is None:
            raise HTTPException(401, headers={"WWW-Authenticate": _REALM})
        granted = _scopes_for(token, table) if token else None
        if granted is None:
            raise HTTPException(
                401, headers={"WWW-Authenticate": f'{_REALM}, error="invalid_token"'}
            )
        if scope not in granted:
            challenge = f'{_REALM}, error="insufficient_scope", scope="{scope}"'
            raise HTTPException(403, headers={"WWW-Authenticate": challenge})

    return check


def _error(status: int, headers: Mapping[str, str] | None = None) -> JSONResponse:
    code = _ERROR_CODES.get(status, "invalid_request" if status < 500 else "internal_error")
    return JSONResponse({"error": code}, status_code=status, headers=dict(headers or {}))


def create_app(scopes_by_hash: ScopeTable, store: Store | None = None) -> FastAPI:
    data = store or load_store()
    app = FastAPI(title="bank-stub", docs_url=None, redoc_url=None, openapi_url=None)

    @app.exception_handler(StarletteHTTPException)
    async def http_error(_: Request, exc: StarletteHTTPException) -> JSONResponse:
        return _error(exc.status_code, exc.headers)

    @app.exception_handler(RequestValidationError)
    async def validation_error(_: Request, __: RequestValidationError) -> JSONResponse:
        return _error(400)

    payments_auth = Depends(_require(PAYMENTS_READ, scopes_by_hash))
    transactions_auth = Depends(_require(TRANSACTIONS_READ, scopes_by_hash))

    @app.get("/v1/payments/{paymentRef}", dependencies=[payments_auth])
    def get_payment(
        payment_ref: Annotated[str, Path(alias="paymentRef", pattern=r"^PMT-[0-9]{4}$")],
    ) -> dict[str, Any]:
        payment = data.payments.get(payment_ref)
        if payment is None:
            raise HTTPException(404)
        return payment

    @app.get("/v1/accounts/{accountId}/transactions", dependencies=[transactions_auth])
    def list_transactions(
        account_id: Annotated[str, Path(alias="accountId", pattern=r"^ACC-[0-9]{4}$")],
    ) -> dict[str, Any]:
        transactions = data.accounts.get(account_id)
        if transactions is None:
            raise HTTPException(404)
        return {"accountId": account_id, "transactions": transactions}

    return app
