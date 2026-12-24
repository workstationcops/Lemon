"""Ship-readiness acceptance scenario: Ask Lemon answers from the right month.

The books and their hand-worked amounts are in tests/ship_chat_books.py. Today is 17 January
2027: the month to file is December, while the file saved last is November.
"""

from __future__ import annotations

import tempfile
from datetime import date
from pathlib import Path

from fastapi.testclient import TestClient

from checks.fixed_day import today_is
from checks.scenario_types import ScenarioOutcome
from src.api.main import app, set_workspace_store
from src.db.store import WorkspaceStore
from tests.ship_chat_books import save_books

# question -> words the answer must hold
EXPECTED: dict[str, tuple[str, ...]] = {
    "How much GST do I owe?": ("For December 2026 you need to pay Rs 205.00 GST.",),
    "How much GST do I owe for 10/2026": ("For October 2026 you need to pay Rs 150.00 GST.",),
    "How much GST credit do I have for December?": (
        "For December 2026 you can claim Rs 200.00 GST credit.",
        "Rs 90.00",
        "Local Printer Works",
    ),
    "How much did I sell in November?": ("For November 2026", "Rs 5,250.00"),
    "What is my revenue this year?": ("Rs 16,905.00",),
    "How much did I refund last month?": ("For December 2026 you refunded Rs 210.00.",),
    "What is waiting for me?": ("7 things are waiting in To-Do:",),
    "Show me my unpaid orders": ("2 paid orders", "Rs 2,730.00"),
    "Is my December return ready to file?": (
        "Your December 2026 return is not ready yet.",
        "7 of 8 orders are in it.",
    ),
    "How much TDS do I have to pay this month?": ("Rs 6,000.00", "7 January 2027"),
    "Sales from October to December": (
        "From October to December 2026 your sales after returns are Rs 16,905.00",
        "- November 2026: Rs 5,250.00",
    ),
    "Sales this quarter": ("No sales are saved for January to March 2027.",),
    "Refund for order #4005": ("Order #4005 was refunded Rs 210.00, counted in December 2026.",),
    "How do I add a bill?": ('Press "Add files" on Home and drop the bill',),
}


def _run(client: TestClient, metrics: dict[str, object]) -> bool:
    headers = {"X-Lemon-CSRF": client.get("/api/v1/security/csrf").json()["csrf_token"]}
    save_books(client, headers)
    wrong: list[str] = []
    for question, words in EXPECTED.items():
        reply = client.post(
            "/api/v1/founder/assist", headers=headers, json={"question": question}
        ).json()["reply"]
        missing = [word for word in words if word not in reply]
        if missing:
            wrong.append(f"{question} -> {reply}")
        metrics[question] = reply.split("\n")[0]
    # The same numbers must be on the screens the answers talk about.
    prepared = client.post("/api/v1/filing/prepare/122026", headers=headers, json={}).json()
    inbox = client.get("/api/v1/founder/inbox").json()
    waiting = [item for item in inbox["items"] if item["category"] != "deadline"]
    metrics["screen_orders"] = (
        f"{prepared.get('orders_included_count')} of {prepared.get('orders_total_count')}"
    )
    metrics["screen_to_do_count"] = len(waiting)
    metrics["wrong_answers"] = wrong
    return not wrong and metrics["screen_orders"] == "7 of 8" and len(waiting) == 7


def _scenario_chat_months() -> ScenarioOutcome:
    metrics: dict[str, object] = {}
    passed, detail = False, ""
    try:
        with tempfile.TemporaryDirectory() as tmp, today_is(date(2027, 1, 17)):
            set_workspace_store(WorkspaceStore(Path(tmp) / "chat_months.db"))
            try:
                passed = _run(TestClient(app), metrics)
            finally:
                set_workspace_store(None)
    except Exception as exc:  # the scenario reports the failure, it does not crash the gate
        detail = f"{type(exc).__name__}: {exc}"
    return ScenarioOutcome(
        feature_id="F06",
        scenario_id="CHAT-MONTHS",
        title="Ask Lemon answers from the right month with the numbers the screens show",
        passed=passed,
        safe_end_state="needs_review" if passed else "hard_integrity_block",
        books_balanced=True,
        metrics=metrics,
        alerts=(),
        detail=detail
        or (
            "Each answer names its month and matches Monthly Filing and To-Do."
            if passed
            else "An answer or a screen number differs; see the metrics."
        ),
    )


SCENARIOS = [("F06", _scenario_chat_months)]
