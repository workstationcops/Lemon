"""Ship-readiness scenario: the supplier's date and last year's bill numbers in the GST file."""

from __future__ import annotations

import json
from datetime import date
from decimal import Decimal
from typing import Any

from checks.evals.suites.whole_month import empty_lemon
from checks.fixed_day import today_is
from checks.made_up_month import BRAND_GSTIN
from checks.scenario_types import ScenarioOutcome
from src.schema import PurchaseBillDraft, PurchaseBillSource

SUPPLIER = "27AABCP3322K1ZI"


def _bill(bill_id: str, day: date, taxable: str) -> PurchaseBillDraft:
    amount = Decimal(taxable)
    tax = amount * Decimal("0.09")
    return PurchaseBillDraft(
        bill_id=bill_id,
        source=PurchaseBillSource.WHATSAPP_PHOTO,
        extractor_mode="live_test",
        vendor_name="Shree Ganesh Packaging Works",
        vendor_gstin=SUPPLIER,
        invoice_no="12",
        invoice_date=day,
        hsn_or_sac="481910",
        description="Corrugated mailer boxes",
        taxable_value=amount,
        cgst=tax,
        sgst=tax,
        total_amount=amount + 2 * tax,
        founder_approved=True,
    )


def _gst_file(day: date, taxable: str) -> str:
    tax = str(Decimal(taxable) * Decimal("0.09"))
    row = {"inum": "12", "dt": f"{day:%d-%m-%Y}", "pos": "27", "rev": "N", "itcavl": "Y"}
    row |= {"txval": taxable, "igst": "0", "cgst": tax, "sgst": tax, "cess": "0", "val": taxable}
    supplier = {"ctin": SUPPLIER, "trdnm": "Shree Ganesh Packaging Works", "inv": [row]}
    return json.dumps(
        {"data": {"gstin": BRAND_GSTIN, "rtnprd": "122026", "docdata": {"b2b": [supplier]}}}
    )


def scenario_dates_in_the_gst_file() -> ScenarioOutcome:
    """Bill 12 of last year and of this year are in the books, this year's with a misread day."""
    wrong: list[str] = []
    right, misread = date(2026, 12, 10), date(2026, 11, 10)
    with today_is(date(2026, 12, 20)), empty_lemon() as (store, client, _):
        client.headers["X-Lemon-CSRF"] = client.get("/api/v1/security/csrf").json()["csrf_token"]
        store.bills.save_purchase_bills(
            [_bill("OLD", date(2026, 2, 10), "7000.00"), _bill("NOW", misread, "10000.00")],
            booking_date=date(2026, 12, 20),
        )
        client.post("/api/v1/workspace/gstr2b/save", json={"gstr2b_json": _gst_file(right, "10000.00")})

        def questions() -> list[dict[str, Any]]:
            items = client.get("/api/v1/founder/inbox").json()["items"]
            return [one for one in items if one["category"] != "deadline"]

        asked = questions()
        if [one["id"] for one in asked] != ["bill-date-NOW"]:
            wrong.append(f"asked {[one['title'] for one in asked]}")
        else:
            client.post(
                "/api/v1/workspace/bills/NOW/approve",
                json=asked[0]["action_payload"]["choices"][0]["body"],
            )
            if questions():
                wrong.append("something is still asked after the answer")
        state = store.get_workspace_state()
        days = {one.bill_id: one.draft.invoice_date for one in state.verified_bills}
        if days != {"OLD": date(2026, 2, 10), "NOW": right}:
            wrong.append(f"the dates in the books are {days}")
        month = store.list_gstr2b_months()[0]
        if month.safe_claimable_itc_table_4a5 != Decimal("1800.00"):
            wrong.append(f"the GST credit is {month.safe_claimable_itc_table_4a5}, not 1800.00")
    return ScenarioOutcome(
        feature_id="F05",
        scenario_id="GST-RECORD-DATES-1",
        title="A bill date that differs from the GST records is asked about once, and last year's "
        "bill with the same number stays out of it",
        passed=not wrong,
        safe_end_state="hard_integrity_block" if wrong else "auto_verified",
        books_balanced=True,
        metrics={"mistakes": len(wrong)},
        alerts=tuple(wrong),
        detail="; ".join(wrong) or "One question, one answer, and the full GST credit is claimed.",
    )


SCENARIOS = [("F05", scenario_dates_in_the_gst_file)]
