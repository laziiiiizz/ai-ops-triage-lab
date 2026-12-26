"""Load the synthetic bank records; repo data, so any defect stops the load."""

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from triage.runbooks import DATA_DIR

BANK_STUB_PATH = DATA_DIR / "bank_stub.json"


class StoreError(ValueError):
    """The bank stub file is malformed or inconsistent."""


@dataclass(frozen=True)
class Store:
    payments: dict[str, dict[str, Any]]
    accounts: dict[str, list[dict[str, Any]]]

    def accounts_with(self, payment_ref: str) -> list[str]:
        """Accounts holding a transaction that names this payment."""
        named = re.compile(rf"\b{re.escape(payment_ref)}\b")
        return [
            account
            for account, txns in self.accounts.items()
            if any(named.search(t["description"]) for t in txns)
        ]


def load_store(path: Path = BANK_STUB_PATH) -> Store:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not data.get("provenance"):
        raise StoreError("bank stub file must state its provenance")
    payments: dict[str, dict[str, Any]] = {}
    for payment in data.get("payments", []):
        ref = payment.get("paymentRef")
        if not isinstance(ref, str) or ref in payments:
            raise StoreError(f"missing or duplicate paymentRef: {ref!r}")
        payments[ref] = payment
    accounts = data.get("accounts", {})
    if not isinstance(accounts, dict):
        raise StoreError("accounts must map account id to transactions")
    ordered = {
        account_id: sorted(txns, key=lambda t: t["postedAt"], reverse=True)
        for account_id, txns in accounts.items()
    }
    return Store(payments=payments, accounts=ordered)
