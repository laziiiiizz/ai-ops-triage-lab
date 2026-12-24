"""Write data/splits.json once; refreezing is refused so held-out membership cannot drift."""

import argparse
import json
import sys
from datetime import date

from triage.runbooks import categories, load_runbooks
from triage.splits import SPLIT_NAMES, SPLITS_PATH, ticket_hash
from triage.tickets import load_tickets


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    for name in SPLIT_NAMES:
        parser.add_argument(f"--{name}", required=True, help="comma-separated ticket ids")
    args = parser.parse_args(argv)

    if SPLITS_PATH.exists():
        print(f"refused: {SPLITS_PATH.name} already exists; splits are frozen", file=sys.stderr)
        return 1

    result = load_tickets(allowed_categories=categories(load_runbooks()))
    if result.rejected:
        print(f"refused: {len(result.rejected)} ticket rows are rejected", file=sys.stderr)
        return 1
    by_id = {t.id: t for t in result.tickets}
    wanted = {name: [i.strip() for i in getattr(args, name).split(",")] for name in SPLIT_NAMES}
    assigned = [tid for ids in wanted.values() for tid in ids]
    if sorted(assigned) != sorted(by_id):
        print("refused: every ticket must be assigned to exactly one split", file=sys.stderr)
        return 1

    manifest = {
        "frozen_at": date.today().isoformat(),
        "algorithm": "sha256 over the ticket's JSON with sorted keys and compact separators",
        "provenance": "Split chosen with AI assistance and fixed by this manifest.",
        "splits": {n: {tid: ticket_hash(by_id[tid]) for tid in ids} for n, ids in wanted.items()},
    }
    SPLITS_PATH.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    print(f"froze {len(assigned)} tickets into {SPLITS_PATH.name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
