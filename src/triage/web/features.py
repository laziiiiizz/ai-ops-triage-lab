"""What the app promises, where each part is, and whether it works; shown on /features."""

from dataclasses import dataclass

WORKS = "Works"
PARTLY = "Partly"
NOT_BUILT = "Not built"


@dataclass(frozen=True, slots=True)
class Feature:
    name: str
    what: str
    where: str
    link: str | None = None
    state: str = WORKS
    stories: tuple[str, ...] = ()


FEATURES: tuple[Feature, ...] = (
    Feature(
        "Open a ticket",
        "Badly formed tickets are refused before the model sees them.",
        "Queue, Open case",
        "/",
        stories=("US-01",),
    ),
    Feature(
        "Category, priority and confidence",
        "The model answers in a fixed format. Any other answer goes to a person.",
        "Case page, Suggestion",
        stories=("US-02",),
    ),
    Feature(
        "Three matching runbooks",
        "Search works. The 90% target has not been measured on tickets labeled by a person.",
        "Case page, Best-matching runbook",
        state=PARTLY,
        stories=("US-03",),
    ),
    Feature(
        "A person takes over when the model fails",
        "The case says what went wrong.",
        "Case page, top line",
        stories=("US-04",),
    ),
    Feature(
        "Risk level from fixed tables",
        "The model never sets it. The strictest rule wins.",
        "Case page, Suggested step",
        stories=("US-05",),
    ),
    Feature(
        "Approve or reject with a reason",
        "Never the person who opened the case. A decision is final.",
        "Case page, Decision",
        stories=("US-06",),
    ),
    Feature(
        "Payment status and recent transactions",
        "Read only, from the synthetic bank records.",
        "Case page, Suggestion",
        stories=("US-07",),
    ),
    Feature(
        "Audit trail",
        "Every step is logged. A changed entry shows as damaged.",
        "Case page, Audit trail",
        stories=("US-08",),
    ),
    Feature(
        "Test scores",
        "The same scores as the command line, with the number of tickets.",
        "Status, Saved test scores",
        "/status#scores",
        stories=("US-09",),
    ),
    Feature(
        "Hidden instructions have no effect",
        "A ticket that tries to steer the model is flagged and never run.",
        "Case page, top line",
        stories=("US-10",),
    ),
    Feature(
        "Read-only access for an auditor",
        "Every page opens. No button is offered or accepted.",
        "Any page, signed in as the auditor",
        stories=("US-11",),
    ),
    Feature(
        "Signed alerts",
        "Forged, old and repeated messages are refused. Needs a key when the app starts.",
        "Queue, Alerts received",
        "/#alerts",
        stories=("US-12",),
    ),
    Feature(
        "Run an approved action once",
        "Simulated. Someone other than the approver starts it.",
        "Case page, Run simulated execution",
        stories=("US-13",),
    ),
    Feature(
        "Repair a stopped run",
        "Checks whether the action happened and never runs it again. Leads only.",
        "Queue, Repair stopped runs",
        "/",
        stories=("US-13",),
    ),
    Feature(
        "Close overdue cases",
        "A case not decided within 24 hours can no longer be approved. Leads only.",
        "Queue, Expire overdue cases",
        "/",
    ),
    Feature(
        "Daily spend cap",
        "Off unless prices and a cap are given when the app starts.",
        "Status, Spend today",
        "/status",
    ),
    Feature(
        "Health check",
        "Says if the database and case logs are fine.",
        "Status, For monitoring tools",
        "/status#monitoring",
    ),
    Feature(
        "Raw numbers",
        "Model calls and spend for Prometheus.",
        "Status, For monitoring tools",
        "/status#monitoring",
    ),
    Feature(
        "Typing in your own ticket",
        "It would store free text that may hold personal data.",
        "-",
        state=NOT_BUILT,
    ),
    Feature("Turning an alert into a case", "Alerts are only listed.", "-", state=NOT_BUILT),
    Feature(
        "Alerts from a live system",
        "No sender is connected.",
        "-",
        state=NOT_BUILT,
    ),
    Feature(
        "Real sign-in",
        "The people are synthetic and tokens come from the command line.",
        "-",
        state=NOT_BUILT,
    ),
)
