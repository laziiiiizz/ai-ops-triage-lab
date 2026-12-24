"""Tickets the demo and the web app may open: dev, pilot and the demo scenarios.

The held-out split is never offered, so demos cannot contaminate final scoring. Demo
scenarios live in their own file and are not part of any evaluation split.
"""

from triage.runbooks import DATA_DIR, categories, load_runbooks
from triage.splits import load_manifest, split_tickets
from triage.tickets import Ticket, load_tickets

DEMO_TICKETS_PATH = DATA_DIR / "demo_tickets.jsonl"
EVAL_SPLITS = ("dev", "pilot")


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
    return found


def openable_ticket(ticket_id: str) -> Ticket:
    entry = openable_tickets().get(ticket_id)
    if entry is None:
        raise LookupError(f"{ticket_id} is not in the dev or pilot split or the demo set")
    return entry[1]
