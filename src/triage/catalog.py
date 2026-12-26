"""Tickets the demo and the web app may open: dev, pilot, demo scenarios and helpdesk.

The held-out split is never offered, so demos cannot contaminate final scoring. Demo
scenarios live in their own file and are not part of any evaluation split.
"""

from triage.runbooks import (
    DATA_DIR,
    HELPDESK_RUNBOOKS_PATH,
    Runbook,
    categories,
    load_runbooks,
)
from triage.splits import load_manifest, split_tickets
from triage.tickets import HELPDESK_TICKETS_PATH, Ticket, load_tickets

DEMO_TICKETS_PATH = DATA_DIR / "demo_tickets.jsonl"
EVAL_SPLITS = ("dev", "pilot")
HELPDESK = "helpdesk"


def openable_tickets() -> dict[str, tuple[str, Ticket]]:
    """Ticket id -> (source, ticket) for every ticket a demo may open."""
    allowed = categories(load_runbooks())
    loaded = load_tickets(allowed_categories=allowed)
    manifest = load_manifest()
    found: dict[str, tuple[str, Ticket]] = {}
    for name in EVAL_SPLITS:
        for t in split_tickets(loaded.tickets, manifest, name):
            found[t.id] = (name, t)
    demo = load_tickets(DEMO_TICKETS_PATH, allowed_categories=allowed)
    if demo.rejected:
        raise ValueError(f"demo tickets rejected: {[r.line for r in demo.rejected]}")
    heldout = set(manifest.splits["heldout"])
    for t in demo.tickets:
        if t.id in found or t.id in heldout:
            raise ValueError(f"demo ticket id {t.id} collides with an evaluation ticket")
        found[t.id] = ("demo", t)
    helpdesk = load_tickets(
        HELPDESK_TICKETS_PATH, categories(load_runbooks(HELPDESK_RUNBOOKS_PATH))
    )
    if helpdesk.rejected:
        raise ValueError(f"helpdesk tickets rejected: {[r.line for r in helpdesk.rejected]}")
    for t in helpdesk.tickets:
        if t.id in found or t.id in heldout:
            raise ValueError(f"helpdesk ticket id {t.id} is already used")
        found[t.id] = (HELPDESK, t)
    return found


def openable_ticket(ticket_id: str) -> Ticket:
    return _entry(ticket_id)[1]


def runbooks_for(ticket_id: str) -> tuple[Runbook, ...]:
    """The runbooks of the ticket's own pack, so one pack never changes the other's prompt."""
    if _entry(ticket_id)[0] == HELPDESK:
        return load_runbooks(HELPDESK_RUNBOOKS_PATH)
    return load_runbooks()


def _entry(ticket_id: str) -> tuple[str, Ticket]:
    entry = openable_tickets().get(ticket_id)
    if entry is None:
        raise LookupError(f"{ticket_id} is not a dev, pilot, demo or helpdesk ticket")
    return entry
