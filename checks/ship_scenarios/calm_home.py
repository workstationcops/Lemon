"""Acceptance scenario for Home: what needs doing now, and money figures that stay true."""

from __future__ import annotations

import tempfile
from datetime import date
from pathlib import Path

from fastapi.testclient import TestClient

from checks.fixed_day import today_is
from checks.scenario_types import ScenarioOutcome
from src.api.deps import set_workspace_store
from src.api.main import app
from src.db.store import WorkspaceStore

DASHBOARD = "/api/v1/workspace/monthly-dashboard?return_period=122026"


def scenario_home_figures_stay_true() -> ScenarioOutcome:
    """Confirm the waiting foreign bill: Home's GST grows by exactly the amount it named."""
    with tempfile.TemporaryDirectory() as tmp, today_is(date(2026, 12, 24)):
        set_workspace_store(WorkspaceStore(Path(tmp) / "home.db"))
        try:
            client = TestClient(app)
            client.post("/api/v1/workspace/seed-sample")
            first = client.get(DASHBOARD).json()
            before = first["current_metrics"]
            inbox = client.get("/api/v1/founder/inbox").json()["items"]
            bill_id = next(i for i in inbox if "USD" in i["title"])["action_payload"]["bill_id"]
            client.post(f"/api/v1/workspace/bills/{bill_id}/approve", json={"founder_approved": True})
            after = client.get(DASHBOARD).json()["current_metrics"]
            state = client.get("/api/v1/workspace/state?return_period=122026").json()
        finally:
            set_workspace_store(None)

    checks = {
        "due_date_shown": (first["gst_due_date"], first["gst_days_left"]) == ("2027-01-20", 27),
        "waiting_gst_named": before["cash_gst_waiting_inr"] == "596.70",
        "gst_grew_by_that_amount": (
            before["cash_gst_due_inr"] == "0.00" and after["cash_gst_due_inr"] == "596.70"
        ),
        "nothing_waits_afterwards": after["cash_gst_waiting_inr"] == "0.00",
        "supplier_part_of_held_credit": before["credit_with_suppliers_inr"] == "900.00",
    }
    failed = tuple(name for name, ok in checks.items() if not ok)
    return ScenarioOutcome(
        feature_id="F10",
        scenario_id="HOME-1",
        title="Home names the GST that waits in To-Do, and confirming the bill adds exactly that",
        passed=not failed,
        safe_end_state=str(before["safe_end_state"]),
        books_balanced=bool(state.get("books_balanced", False)),
        metrics=checks,
        alerts=failed,
        detail=(
            "Home showed GST due on 20 Jan 2027, Rs 0 to pay and Rs 596.70 waiting. Confirming the "
            "foreign bill moved the Rs 596.70 into the GST to pay."
        ),
    )


SCENARIOS = [("F10", scenario_home_figures_stay_true)]
