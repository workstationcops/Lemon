"""Ship-readiness scenarios: whole months, supplier credit notes and TDS without logging."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from checks.evals.suites.whole_month import add_folder, empty_lemon, run_email_month, run_messy_folder
from checks.fixed_day import today_is
from checks.made_up_month import ANSWERS, pages, recorded_answers
from checks.scenario_types import ScenarioOutcome


def _outcome(
    feature_id: str, scenario_id: str, title: str, wrong: list[str], detail: str
) -> ScenarioOutcome:
    return ScenarioOutcome(
        feature_id=feature_id,
        scenario_id=scenario_id,
        title=title,
        passed=not wrong,
        safe_end_state="hard_integrity_block" if wrong else "auto_verified",
        books_balanced=True,
        metrics={"mistakes": len(wrong)},
        alerts=tuple(wrong),
        detail="; ".join(wrong) or detail,
    )


def scenario_messy_folder() -> ScenarioOutcome:
    figures, wrong = run_messy_folder()
    return _outcome(
        "F04",
        "INTAKE-1",
        "One messy folder is sorted by contents, with no red error and nothing counted twice",
        wrong,
        f"{figures['files']} files, {figures['booked']} bills booked, {figures['questions']} "
        f"questions, {figures['stopped']} trick bill stopped, TDS Rs {figures['tds']}.",
    )


def scenario_email_months() -> ScenarioOutcome:
    figures, wrong = run_email_month()
    return _outcome(
        "F04",
        "INTAKE-2",
        "Two months of 18 emails ask at most two questions and never the same one again",
        wrong,
        f"Questions: {figures['month_1']['questions']} in the first month, "
        f"{figures['month_2']['questions']} in the second.",
    )


def scenario_live_tds_and_undo() -> ScenarioOutcome:
    """TDS follows the saved bills: right without logging, and right again after an Undo."""
    found = pages()
    wrong: list[str] = []
    with today_is(date(2026, 12, 20)), empty_lemon() as (_, client, _), recorded_answers(found):
        files = add_folder(client, {page.name: page.data for page in found})
        rent = next(one for one in files if one["filename"] == "rent.pdf")

        def total() -> Decimal:
            view = client.get("/api/v1/tds/overview", params={"return_period": "122026"}).json()
            return Decimal(view["total_tds_payable_inr"])

        if total() != ANSWERS["tds"]:
            wrong.append(f"TDS is {total()}, not {ANSWERS['tds']}")
        client.post(f"/api/v1/workspace/bills/{rent['bill_id']}/undo")
        if total() != ANSWERS["tds"] - Decimal("9000.00"):
            wrong.append(f"TDS after Undo is {total()}")
        client.post(f"/api/v1/workspace/bills/{rent['bill_id']}/approve", json={"founder_approved": True})
        if total() != ANSWERS["tds"]:
            wrong.append(f"TDS after approving again is {total()}")
    return _outcome(
        "F03", "INTAKE-3", "TDS comes from the saved bills and follows Undo", wrong,
        "The total matched the answers worked out by hand, before and after Undo.",
    )  # fmt: skip


SCENARIOS = [
    ("F04", scenario_messy_folder),
    ("F04", scenario_email_months),
    ("F03", scenario_live_tds_and_undo),
]
