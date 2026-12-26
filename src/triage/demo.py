"""Offline end-to-end demo on synthetic tickets: open a case, have an authenticated synthetic
reviewer decide it, and verify the stored audit trail. Nothing is sent, moved or changed.

  python -m triage.demo open   --db cases.db --ticket T-005 --recordings FILE
  python -m triage.demo token  --db cases.db --request-id ID --approver WHO --verdict approve
  python -m triage.demo review --db cases.db --request-id ID --approver WHO --verdict approve
                               --reason TEXT --token TOKEN
  python -m triage.demo show   --db cases.db --request-id ID
  python -m triage.demo verify --db cases.db
  python -m triage.demo login-token --principal WHO     # one-time web sign-in, 10 minutes

The reviewer key comes from AIOPS_SYNTHETIC_IDP_KEY (hex, 32+ bytes). It is a synthetic test
key: anyone holding it can mint approvals, so it never protects real actions.
"""

import argparse
import hashlib
import json
import os
import sys
import urllib.request
from datetime import UTC, datetime
from pathlib import Path

from triage.approval import Verdict
from triage.audit import AuditChainError, JsonValue
from triage.bankstub.store import load_store
from triage.casestore import CaseStore
from triage.catalog import openable_ticket, runbooks_for
from triage.identity import IdentityError, SyntheticIdentityProvider, load_directory
from triage.prompting import build_prompt
from triage.provider import (
    DEFAULT_MAX_TOKENS,
    FakeProvider,
    HttpProvider,
    ModelProvider,
)
from triage.runbooks import RUNBOOKS_PATH, categories, load_runbooks
from triage.tickets import TICKETS_PATH, Ticket
from triage.workflow import Runtime, decide, open_case

KEY_ENV = "AIOPS_SYNTHETIC_IDP_KEY"


def _file_sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _server_version(base_url: str) -> str:
    """Ollama's own version endpoint; anything else reports unknown rather than guessing."""
    root = base_url.rstrip("/").removesuffix("/v1")
    if not root.startswith(("http://", "https://")):
        return "unknown"
    try:
        with urllib.request.urlopen(f"{root}/api/version", timeout=2) as r:  # noqa: S310
            version = json.loads(r.read(4096)).get("version")
    except (OSError, ValueError):
        return "unknown"
    return f"ollama {version}" if isinstance(version, str) else "unknown"


def identity_from_env() -> SyntheticIdentityProvider:
    raw = os.environ.get(KEY_ENV, "")
    try:
        key = bytes.fromhex(raw)
    except ValueError as exc:
        raise IdentityError(f"{KEY_ENV} must be hex of at least 32 bytes") from exc
    try:
        return SyntheticIdentityProvider(key, load_directory())
    except IdentityError as exc:
        raise IdentityError(f"{KEY_ENV}: {exc}") from exc


def _provider(
    args: argparse.Namespace, ticket: Ticket
) -> tuple[ModelProvider, dict[str, JsonValue]]:
    artifacts: dict[str, JsonValue] = {
        "runbooks_sha256": _file_sha(RUNBOOKS_PATH),
        "tickets_sha256": _file_sha(TICKETS_PATH),
    }
    if args.provider == "fake":
        recordings = Path(args.recordings)
        by_id = json.loads(recordings.read_text(encoding="utf-8"))
        prompt = build_prompt(ticket, categories(runbooks_for(ticket.id)))
        info: dict[str, JsonValue] = {
            "provider": "fake",
            "model": "recorded-replies",
            "recordings_sha256": _file_sha(recordings),
            **artifacts,
        }
        return FakeProvider({prompt: by_id.get(ticket.id, "")}), info
    options = {
        k: v
        for k, v in (("max_tokens", args.max_tokens), ("reasoning_effort", args.reasoning_effort))
        if v is not None
    }
    provider = HttpProvider(args.base_url, args.model, timeout_s=args.timeout, **options)
    info = {
        "provider": "http",
        "model": args.model,
        "server_version": _server_version(args.base_url),
        "temperature": 0,
        "max_tokens": args.max_tokens or DEFAULT_MAX_TOKENS,
        "reasoning_effort": args.reasoning_effort,
        "timeout_s": args.timeout,
        **artifacts,
    }
    return provider, info


def _runtime(db: CaseStore, provider: ModelProvider, info: dict[str, JsonValue]) -> Runtime:
    return Runtime(
        provider=provider,
        provenance=info,
        runbooks=load_runbooks(),
        bank=load_store(),
        cases=db,
        clock=lambda: datetime.now(UTC),
    )


def _print_trail(db: CaseStore, request_id: str) -> None:
    for e in db.events(request_id):
        print(f"{e.seq:>2} {e.kind:<16} {json.dumps(e.data, sort_keys=True)}")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m triage.demo",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = parser.add_subparsers(dest="cmd", required=True)
    op = sub.add_parser("open")
    op.add_argument("--ticket", required=True)
    op.add_argument("--provider", choices=("fake", "http"), default="fake")
    op.add_argument("--recordings", help="fake: JSON object of ticket id -> raw reply")
    op.add_argument("--base-url", default="http://127.0.0.1:11434/v1")
    op.add_argument("--model")
    op.add_argument("--max-tokens", type=int)
    op.add_argument("--reasoning-effort")
    op.add_argument("--timeout", type=float, default=60.0)
    for name in ("token", "review"):
        p = sub.add_parser(name)
        p.add_argument("--request-id", required=True)
        p.add_argument("--approver", required=True)
        p.add_argument("--verdict", choices=[v.value for v in Verdict], required=True)
        p.add_argument("--reason", required=True)  # the token binds it
        if name == "review":
            p.add_argument("--token", required=True)
    sub.add_parser("show").add_argument("--request-id", required=True)
    sub.add_parser("verify")
    for p in sub.choices.values():
        p.add_argument("--db", type=Path, required=True)
    sub.add_parser("login-token").add_argument("--principal", required=True)  # needs no database
    return parser


def _login_token(principal: str) -> int:
    try:
        print(identity_from_env().issue_login(principal, at=datetime.now(UTC)))
    except IdentityError as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if args.cmd == "login-token":
        return _login_token(args.principal)
    db = CaseStore(args.db)
    try:
        return _dispatch(parser, args, db)
    except (IdentityError, AuditChainError) as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 1
    finally:
        db.close()


def _dispatch(parser: argparse.ArgumentParser, args: argparse.Namespace, db: CaseStore) -> int:
    if args.cmd == "verify":
        ids = db.request_ids()
        for rid in ids:
            db.events(rid)
        print(f"chain ok: {len(ids)} cases")
        return 0
    if args.cmd == "show":
        _print_trail(db, args.request_id)
        return 0
    if args.cmd == "token":
        case = db.case(args.request_id)
        if case is None:
            parser.error("unknown request id")
        print(
            identity_from_env().issue(
                args.approver,
                args.request_id,
                args.verdict,
                case.case_digest,
                reason=args.reason,
                at=datetime.now(UTC),
            )
        )
        return 0
    if args.cmd == "review":
        rt = _runtime(db, FakeProvider({}), {"provider": "none"})
        out = decide(
            args.request_id,
            approver=args.approver,
            verdict=Verdict(args.verdict),
            reason=args.reason,
            token=args.token,
            rt=rt,
            idp=identity_from_env(),
        )
        _print_trail(db, args.request_id)
        print(f"outcome: {out.outcome}" + (f" ({out.why})" if out.why else ""))
        return 0 if out.outcome != "refused" else 3
    return _open(parser, args, db)


def _open(parser: argparse.ArgumentParser, args: argparse.Namespace, db: CaseStore) -> int:
    try:
        ticket = openable_ticket(args.ticket)
    except LookupError as exc:
        parser.error(str(exc))
    if args.provider == "fake" and not args.recordings:
        parser.error("--provider fake needs --recordings")
    if args.provider == "http" and not args.model:
        parser.error("--provider http needs --model")
    try:
        provider, info = _provider(args, ticket)
    except ValueError as exc:
        parser.error(str(exc))
    out = open_case(ticket, _runtime(db, provider, info), runbooks=runbooks_for(ticket.id))
    _print_trail(db, out.request_id)
    print(f"request_id: {out.request_id}")
    print(f"outcome: {out.outcome}" + (f" ({out.why})" if out.why else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
