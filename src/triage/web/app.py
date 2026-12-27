"""Local approval queue over the case store.

Loopback only, signed-in sessions with role checks on every route (ADR 0005), CSRF
double-submit on every POST, strict headers, small form bodies. Every rule is enforced again
by `triage.workflow` and the store; the page only hides options. POST /alerts is the one
machine route: no session or CSRF, only the sender's HMAC signature (`triage.intake`).
"""

import hmac
import ipaddress
import secrets
from collections.abc import Awaitable, Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from functools import cache
from pathlib import Path
from urllib.parse import parse_qs

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.routing import APIRoute
from jinja2 import Environment, FileSystemLoader, select_autoescape
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.routing import Match
from starlette.types import Scope

from triage.approval import Verdict
from triage.audit import AuditChainError, AuditEvent, JsonValue
from triage.bankstub.store import load_store
from triage.budget import BudgetedProvider, metrics_text
from triage.casestore import Case, CaseStore
from triage.catalog import HELPDESK, openable_ticket, openable_tickets, runbooks_for
from triage.compare import saved_scores
from triage.execution import LEASE, ExecState, ExecutionLedger
from triage.identity import APPROVER_ROLES, SyntheticIdentityProvider
from triage.intake import MAX_BODY as INTAKE_BODY_LIMIT
from triage.intake import MIN_KEY_BYTES as MIN_INTAKE_KEY
from triage.intake import AlertIntake, recent_alerts
from triage.metrics import MeteredProvider
from triage.provider import ModelProvider
from triage.runbooks import load_runbooks
from triage.security.pii import redact_pii
from triage.web import view
from triage.web.features import FEATURES
from triage.web.session import SessionStore
from triage.workflow import (
    AUTHORIZED,
    Outcome,
    Runtime,
    decide,
    execute,
    expire_overdue,
    open_case,
    outcome_label,
    repair_runs,
    status,
)

BODY_LIMIT = 8 * 1024
EXECUTOR = "service:executor"
CSRF_COOKIE = "csrf"
SESSION_COOKIE = "session"
ALLOWED_HOSTS = ["127.0.0.1", "localhost"]
_ALL_ROLES = frozenset({"ops.l1", "ops.l2", "ops.lead", "ops.recovery"})
PERMISSION_ROLES: Mapping[str, frozenset[str]] = {
    "view": _ALL_ROLES,
    "open": frozenset({"ops.l1", "ops.l2", "ops.lead"}),
    "decide": APPROVER_ROLES,
    "execute": frozenset({"ops.l2", "ops.lead"}),
    "expire": frozenset({"ops.lead"}),
    "repair": frozenset({"ops.lead"}),
    "signed_in": _ALL_ROLES,
}
# A route that is in none of the tables is refused; a test keeps the tables equal to the routes
PUBLIC_ROUTES = frozenset(
    {("GET", "/login"), ("POST", "/login"), ("GET", "/health"), ("GET", "/style.css")}
)
INTAKE_ROUTE = ("POST", "/alerts")
# Skips the session check because the handler verifies a per-request HMAC signature instead
SIGNED_ROUTES = frozenset({INTAKE_ROUTE})
METRICS_ROUTE = ("GET", "/metrics")
MIN_METRICS_TOKEN = 32
ROUTE_PERMISSIONS: Mapping[tuple[str, str], str] = {
    ("GET", "/"): "view",
    METRICS_ROUTE: "view",
    ("GET", "/status"): "view",
    ("GET", "/features"): "view",
    ("GET", "/architecture.svg"): "view",
    ("GET", "/cases/{rid}"): "view",
    ("POST", "/cases"): "open",
    ("POST", "/cases/{rid}/decision"): "decide",
    ("POST", "/cases/{rid}/execute"): "execute",
    ("POST", "/expire"): "expire",
    ("POST", "/repair"): "repair",
    ("POST", "/logout"): "signed_in",
}
_HEADERS = {
    "content-security-policy": "default-src 'self'; form-action 'self'; frame-ancestors 'none'",
    "x-frame-options": "DENY",
    "x-content-type-options": "nosniff",
    "referrer-policy": "no-referrer",
    "cache-control": "no-store",
}
_STATIC = Path(__file__).parent / "static"
# Read by programs, so their errors stay JSON
_MACHINE_PATHS = frozenset({"/alerts", "/health", "/metrics"})
_HTTP_CODES = {404: "not_found", 405: "not_found"}
_SAVED_REPLIES = "saved replies, no live model"
_SPLITS = {"dev": "Payments, dev", "pilot": "Payments, pilot", HELPDESK: "Helpdesk"}
_ROWS = {"keyword": "Keyword search", "v1": "Model, prompt 1", "v2": "Model, prompt 2"}
_TEMPLATES = Environment(
    loader=FileSystemLoader(Path(__file__).parent / "templates"),
    autoescape=select_autoescape(default=True),
)
_TEMPLATES.globals["when"] = view.when


def check_bind_host(host: str) -> str:
    """The server may only listen on the loopback interface."""
    try:
        loopback = ipaddress.ip_address(host).is_loopback
    except ValueError:
        loopback = False
    if not loopback:
        raise ValueError(f"refusing to bind to {host!r}: loopback only")
    return host


def _route_key(app: FastAPI, scope: Scope) -> tuple[str, str] | None:
    """(method, route template) of the route this request reaches; None lets the router 404/405."""
    for route in app.router.routes:
        if isinstance(route, APIRoute) and route.matches(scope)[0] is Match.FULL:
            return str(scope["method"]), route.path
    return None


async def _bounded_body(request: Request, limit: int) -> bytes:
    """At most limit + 1 bytes, so an oversized body is refused without being read whole."""
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        chunks.append(chunk)
        size += len(chunk)
        if size > limit:
            break
    return b"".join(chunks)[: limit + 1]


def create_app(
    db_path: Path,
    provider: ModelProvider,
    provenance: Mapping[str, JsonValue],
    idp: SyntheticIdentityProvider,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    metrics_token: str | None = None,
    intake_key: bytes | None = None,
    recorded: frozenset[str] | None = None,
) -> FastAPI:
    """metrics_token lets a local scraper read /metrics with 'Authorization: Bearer <token>'.

    intake_key turns on POST /alerts; without it the route answers 404.
    recorded names the tickets with a saved reply; None means a live model answers.
    """
    if metrics_token is not None and len(metrics_token) < MIN_METRICS_TOKEN:
        raise ValueError(f"metrics token must be at least {MIN_METRICS_TOKEN} characters")
    if intake_key is not None and len(intake_key) < MIN_INTAKE_KEY:
        raise ValueError(f"intake key must be at least {MIN_INTAKE_KEY} bytes")
    scrape_header = f"Bearer {metrics_token}".encode() if metrics_token else None
    runbooks, bank = tuple(load_runbooks()), load_store()
    metered = MeteredProvider(provider)
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    @contextmanager
    def sessions() -> Iterator[SessionStore]:
        store = SessionStore(db_path)
        try:
            yield store
        finally:
            store.close()

    def page(request: Request, name: str, code: int = 200, **values: object) -> HTMLResponse:
        token = request.cookies.get(CSRF_COOKIE) or secrets.token_urlsafe(32)
        principal = getattr(request.state, "principal", None)
        held = (idp.roles(principal) or frozenset()) if principal else frozenset()
        # Hides controls the role cannot use; the route checks still decide
        can = frozenset(p for p, roles in PERMISSION_ROLES.items() if held & roles)
        html = _TEMPLATES.get_template(name).render(
            csrf=token, principal=principal, can=can, **values
        )
        response = HTMLResponse(html, status_code=code)
        response.set_cookie(CSRF_COOKIE, token, httponly=True, samesite="strict", path="/")
        return response

    def refuse(request: Request, status_code: int, code: str) -> HTMLResponse:
        text = view.refusal(code)
        return page(request, "error.html", status_code, error=code, text=text)

    def signed_in(request: Request) -> str | None:
        raw = request.cookies.get(SESSION_COOKIE, "")
        if not raw:
            return None
        with sessions() as store:
            return store.principal(raw, clock())

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, exc: StarletteHTTPException) -> Response:
        if request.url.path in _MACHINE_PATHS:
            return JSONResponse({"detail": exc.detail}, exc.status_code, exc.headers)
        # Unknown addresses skip the session check; the menu needs a name
        request.state.principal = signed_in(request)
        return refuse(request, exc.status_code, _HTTP_CODES.get(exc.status_code, exc.detail))

    # Registered first, so it runs inside the host check and the header middleware
    @app.middleware("http")
    async def authorize(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        key = _route_key(app, request.scope)
        if key is None or key in PUBLIC_ROUTES or key in SIGNED_ROUTES:
            return await call_next(request)
        sent = request.headers.get("authorization", "").encode()
        if key == METRICS_ROUTE and scrape_header and secrets.compare_digest(sent, scrape_header):
            return await call_next(request)
        permission = ROUTE_PERMISSIONS.get(key)
        if permission is None:
            return refuse(request, 403, "forbidden")
        principal = signed_in(request)
        if principal is None:
            if request.method == "GET":
                return RedirectResponse("/login", status_code=303)
            return refuse(request, 401, "sign_in_required")
        if not (idp.roles(principal) or frozenset()) & PERMISSION_ROLES[permission]:
            return refuse(request, 403, "forbidden")
        request.state.principal = principal
        return await call_next(request)

    app.add_middleware(TrustedHostMiddleware, allowed_hosts=ALLOWED_HOSTS)

    @app.middleware("http")
    async def headers(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        response = await call_next(request)
        response.headers.update(_HEADERS)
        return response

    @contextmanager
    def runtime() -> Iterator[tuple[Runtime, ExecutionLedger]]:
        # One connection per request: SQLite handles must not cross worker threads
        cases, ledger = CaseStore(db_path), ExecutionLedger(db_path)
        try:
            yield Runtime(metered, provenance, runbooks, bank, cases, clock), ledger
        finally:
            ledger.close()
            cases.close()

    async def form(request: Request) -> dict[str, str]:
        body = await request.body()
        if len(body) > BODY_LIMIT:
            raise HTTPException(413, "body_too_large")
        fields = {k: v[0] for k, v in parse_qs(body.decode("utf-8", "replace")).items()}
        cookie = request.cookies.get(CSRF_COOKIE, "")
        sent = fields.get("csrf", "")
        if not cookie or not hmac.compare_digest(cookie.encode(), sent.encode()):
            raise HTTPException(403, "csrf")
        return fields

    def trail(rt: Runtime, rid: str) -> tuple[Sequence[AuditEvent], bool]:
        try:
            return rt.cases.events(rid), True
        except AuditChainError:
            return (), False

    def status_of(rt: Runtime, ledger: ExecutionLedger, case: Case, stopped: Sequence[str]) -> str:
        if case.request_id in stopped:
            return "Run stopped, needs repair"
        return view.status_text(
            status(rt, case.request_id),
            case.tier,
            case.flagged,
            ledger.state(case.request_id),
            view.overdue(case, clock()),
        )

    def result(request: Request, out: Outcome) -> HTMLResponse:
        refused = out.outcome == "refused" and out.why
        return page(
            request,
            "result.html",
            text=view.refusal(out.why) if refused and out.why else view.outcome_text(out.outcome),
            outcome=outcome_label(out.outcome),
            why=out.why,
            rid=out.request_id,
        )

    def ticket_groups() -> list[tuple[str, list[tuple[str, str]]]]:
        groups: dict[str, list[tuple[str, str]]] = {"Saved reply": []}
        for tid, (source, ticket) in sorted(openable_tickets().items()):
            name = "Helpdesk" if source == HELPDESK else "Payments"
            if recorded is not None:
                name = "Saved reply" if tid in recorded else f"{name}, no saved reply"
            groups.setdefault(name, []).append((tid, redact_pii(ticket.subject).text))
        return [(name, found) for name, found in groups.items() if found]

    # The saved replies change only with the code, so they are scored once
    @cache
    def scores() -> list[dict[str, object]]:
        return [
            {
                "split": _SPLITS[s.split],
                "labeled": s.labeled,
                "name": _ROWS[row.name],
                "accuracy": f"{row.accuracy:.0%}",
                "valid": f"{row.valid_json_pct:.0f}%",
                "unsafe": row.unsafe,
                "slowest": "-" if row.p95_latency_s is None else f"{row.p95_latency_s:.1f} s",
                "scored": s.model is not None,
            }
            for s in saved_scores()
            for row in s.rows
        ]

    def raw_numbers() -> str:
        budget = provider if isinstance(provider, BudgetedProvider) else None
        return metrics_text(budget) + metered.text()

    @app.get("/style.css")
    def style() -> Response:
        return Response((_STATIC / "style.css").read_text(encoding="utf-8"), media_type="text/css")

    @app.get("/architecture.svg")
    def architecture() -> Response:
        drawing = (_STATIC / "architecture.svg").read_text(encoding="utf-8")
        return Response(drawing, media_type="image/svg+xml")

    @app.get("/features", response_class=HTMLResponse)
    def features(request: Request) -> HTMLResponse:
        return page(request, "features.html", features=FEATURES)

    @app.get("/status", response_class=HTMLResponse)
    def app_status(request: Request) -> HTMLResponse:
        with runtime() as (rt, ledger):
            ids = rt.cases.request_ids()
            damaged = [rid for rid in ids if not trail(rt, rid)[1]]
            stopped = ledger.stopped(clock())
        calls, last_ok = metered.snapshot()
        budget = provider if isinstance(provider, BudgetedProvider) else None
        return page(
            request,
            "status.html",
            model=provenance.get("model", "unknown") if recorded is None else _SAVED_REPLIES,
            answered=calls.get("ok", 0),
            failed=[
                (view.REVIEW_REASONS.get(code, code), n)
                for code, n in sorted(calls.items())
                if code != "ok"
            ],
            last_ok=last_ok,
            spend=budget and f"${budget.spent_today_usd:.4f} of ${budget.cap_usd:.4f}",
            cases=len(ids),
            damaged=damaged,
            stopped=stopped,
            scores=scores(),
            numbers=raw_numbers(),
        )

    @app.get("/login", response_class=HTMLResponse)
    def login_form(request: Request) -> HTMLResponse:
        return page(request, "login.html")

    @app.post("/login")
    async def login(request: Request) -> Response:
        fields = await form(request)
        principal, token, now = fields.get("principal", ""), fields.get("token", ""), clock()
        with sessions() as store:
            # Verify before spending, so forged tokens never fill the used-token table
            if not (
                idp.verify_login(token, principal, at=now) and store.spend_login_token(token, now)
            ):
                return refuse(request, 401, "sign_in_failed")
            old = request.cookies.get(SESSION_COOKIE)
            if old:
                store.revoke(old)
            raw = store.create(principal, now)
        response = RedirectResponse("/", status_code=303)
        response.set_cookie(SESSION_COOKIE, raw, httponly=True, samesite="strict", path="/")
        return response

    @app.post("/logout")
    async def logout(request: Request) -> Response:
        await form(request)
        with sessions() as store:
            store.revoke(request.cookies.get(SESSION_COOKIE, ""))
        response = RedirectResponse("/login", status_code=303)
        response.delete_cookie(SESSION_COOKIE, path="/")
        return response

    @app.get("/", response_class=HTMLResponse)
    def index(request: Request) -> HTMLResponse:
        tickets = openable_tickets()
        with runtime() as (rt, ledger):
            rows = []
            stopped = ledger.stopped(clock())
            for rid in reversed(rt.cases.request_ids()):
                case = rt.cases.case(rid)
                if case is None:
                    continue
                events, verified = trail(rt, rid)
                _, ticket = tickets.get(case.ticket_id, (None, None))
                decided = rt.cases.decision(rid) is not None
                rows.append(
                    {
                        "case": case,
                        "view": view.case_view(case, events, ticket),
                        "status": status_of(rt, ledger, case, stopped)
                        if verified
                        else "Log damaged",
                        "expires": "-" if decided else view.when(case.expires_at),
                    }
                )
        alerts = [
            {
                "name": a.name or "unnamed",
                "started": view.when(a.starts_at)[:40],
                "received": view.when(datetime.fromtimestamp(a.received_at, UTC).isoformat()),
            }
            for a in recent_alerts(db_path)
        ]
        return page(
            request,
            "index.html",
            rows=rows,
            groups=ticket_groups(),
            alerts=alerts,
            stopped=len(stopped),
        )

    @app.post("/cases")
    async def open_new(request: Request) -> Response:
        fields = await form(request)
        try:
            ticket = openable_ticket(fields.get("ticket_id", ""))
        except LookupError:
            return refuse(request, 404, "unknown_ticket")
        with runtime() as (rt, _):
            out = open_case(
                ticket,
                rt,
                opened_by=str(request.state.principal),
                runbooks=runbooks_for(ticket.id),
            )
        if out.outcome == "refused":
            return result(request, out)
        repeat = "?repeat=1" if out.why == "resubmitted" else ""
        return RedirectResponse(f"/cases/{out.request_id}{repeat}", status_code=303)

    @app.get("/cases/{rid}", response_class=HTMLResponse)
    def show(request: Request, rid: str) -> HTMLResponse:
        with runtime() as (rt, ledger):
            case = rt.cases.case(rid)
            if case is None:
                return refuse(request, 404, "unknown_case")
            events, verified = trail(rt, rid)
            _, ticket = openable_tickets().get(case.ticket_id, (None, None))
            books = runbooks_for(case.ticket_id) if ticket else ()
            principal, decision = str(request.state.principal), rt.cases.decision(rid)
            approved = verified and status(rt, rid) == AUTHORIZED
            repeat = request.query_params.get("repeat") == "1"
            return page(
                request,
                "case.html",
                case=case,
                view=view.case_view(case, events, ticket, books),
                status=status_of(rt, ledger, case, ledger.stopped(clock()))
                if verified
                else "Log damaged",
                opened=view.when(case.created_at),
                expires=view.when(case.expires_at),
                decision=decision,
                decide_open=verified and bool(case.tier) and decision is None,
                decide_block=view.decision_block(case, principal, clock(), rt.policy_version),
                run_open=approved and case.tier == 1 and ledger.state(rid) is None,
                notice=view.repeat_notice(case, decision, ledger.state(rid), principal)
                if repeat
                else None,
                run_block=view.run_block(decision, principal) if decision else None,
                events=events,
                verified=verified,
            )

    @app.post("/cases/{rid}/decision", response_class=HTMLResponse)
    async def decision(request: Request, rid: str) -> HTMLResponse:
        fields = await form(request)
        try:
            verdict = Verdict(fields.get("verdict", ""))
        except ValueError:
            return refuse(request, 400, "unknown_verdict")
        with runtime() as (rt, _):
            out = decide(
                rid,
                approver=request.state.principal,
                verdict=verdict,
                reason=fields.get("reason", ""),
                token=fields.get("token", ""),
                rt=rt,
                idp=idp,
            )
        return result(request, out)

    @app.post("/cases/{rid}/execute", response_class=HTMLResponse)
    async def run(request: Request, rid: str) -> HTMLResponse:
        await form(request)
        principal = str(request.state.principal)
        with runtime() as (rt, ledger):
            out = execute(rid, rt=rt, ledger=ledger, executor=EXECUTOR, initiated_by=principal)
        if out.why == "four_eyes":
            return refuse(request, 403, "four_eyes")
        return result(request, out)

    @app.post("/expire", response_class=HTMLResponse)
    async def expire(request: Request) -> HTMLResponse:
        await form(request)
        with runtime() as (rt, _):
            closed = expire_overdue(rt)
        n = len(closed)
        text = f"Closed {n} overdue case{'' if n == 1 else 's'}" if n else "No case is overdue"
        return page(request, "result.html", text=text, outcome=f"expired {n}", why=None, rid=None)

    @app.post("/repair", response_class=HTMLResponse)
    async def repair(request: Request) -> HTMLResponse:
        await form(request)
        with runtime() as (rt, ledger):
            settled = repair_runs(rt, ledger, str(request.state.principal))
        done = sum(state is ExecState.SUCCEEDED for _, state, _ in settled)
        n = len(settled)
        text = f"Checked {n} stopped run{'' if n == 1 else 's'}" if n else "Nothing needed repair"
        return page(
            request,
            "result.html",
            text=text,
            outcome=f"{done} had finished, {n - done} had not"
            if n
            else f"a run counts as stopped after {LEASE.seconds // 60} minutes",
            why=None,
            rid=None,
            unrecorded=[rid[:8] for rid, _, recorded in settled if not recorded],
        )

    @app.post("/alerts")
    async def alerts(request: Request) -> JSONResponse:
        if intake_key is None:
            raise HTTPException(404)
        body = await _bounded_body(request, INTAKE_BODY_LIMIT)
        intake = AlertIntake(db_path, intake_key)
        try:
            res = intake.receive(request.headers, body, now=int(clock().timestamp()))
        finally:
            intake.close()
        counts = {
            "new": len(res.new),
            "duplicate": len(res.duplicate),
            "resolved": len(res.resolved),
        }
        return JSONResponse({"code": res.code, **counts}, status_code=res.status)

    @app.get("/metrics", response_class=PlainTextResponse)
    def metrics() -> str:
        return raw_numbers()

    # Public, so it reports only up/degraded: case counts and versions stay behind sign-in
    @app.get("/health")
    def health() -> dict[str, object]:
        with runtime() as (rt, _):
            try:
                for rid in rt.cases.request_ids():
                    rt.cases.events(rid)
                ok = True
            except AuditChainError:
                ok = False
            return {"db": "ok", "chains_ok": ok}

    return app
