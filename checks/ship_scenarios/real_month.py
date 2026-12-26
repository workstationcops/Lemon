"""Ship-readiness scenario: what a first real month brought, dropped into Lemon in one go."""

from __future__ import annotations

from datetime import date
from unittest.mock import patch

from checks.bill_pages import as_pdf
from checks.evals.suites.whole_month import add_folder, empty_lemon
from checks.fixed_day import today_is
from checks.real_month_papers import (
    dollar_at_90,
    dollar_page,
    joined,
    portal_workbook,
    print_bill,
)
from checks.scenario_types import ScenarioOutcome


def scenario_joined_bills_receipt_and_excel() -> ScenarioOutcome:
    numbers = ["MP/PRD/101", "MP/PRD/102", "MP/PRD/103"]
    wrong: list[str] = []
    with (
        today_is(date(2026, 12, 20)),
        empty_lemon() as (store, client, _),
        patch("src.api.routers.bills.look_up_rupee_rate", dollar_at_90),
    ):
        files = add_folder(
            client,
            {
                "all bills.pdf": joined(*(as_pdf(print_bill(one)) for one in numbers)),
                "receipt.pdf": as_pdf(dollar_page("Receipt", paid="3307-5518")),
                "software.pdf": as_pdf(dollar_page()),
                "from my CA.xlsx": portal_workbook(),
            },
        )
        told = {one["filename"]: one for one in files}
        drafts = {one.invoice_no: one for one in store.get_saved_drafts()}
        books = store.get_workspace_state()
    if sorted(drafts) != [*numbers, "QX7-0041"]:
        wrong.append(f"the books hold {sorted(drafts)}")
    if any(str(drafts[one].cgst) != "31.58" for one in numbers if one in drafts):
        wrong.append("the GST in the columns was not read")
    if len(books.verified_bills) != 4:
        wrong.append(f"{len(books.verified_bills)} of 4 bills were finished without a question")
    if told["receipt.pdf"]["group"] != "skipped":
        wrong.append(f"the payment receipt: {told['receipt.pdf']['summary']!r}")
    if "Friendface India (" not in told["from my CA.xlsx"]["summary"]:
        wrong.append(f"the missing bills were not named: {told['from my CA.xlsx']['summary']!r}")
    return ScenarioOutcome(
        feature_id="F04",
        scenario_id="REAL-MONTH-1",
        title="A joined PDF, a payment receipt and GSTR-2B in Excel give the right books",
        passed=not wrong,
        safe_end_state="hard_integrity_block" if wrong else "auto_verified",
        books_balanced=True,
        metrics={"bills": len(drafts), "mistakes": len(wrong)},
        alerts=tuple(wrong),
        detail="; ".join(wrong)
        or "Took the PDF apart, kept the receipt out, read the Excel and named the missing bills.",
    )


SCENARIOS = [("F04", scenario_joined_bills_receipt_and_excel)]
