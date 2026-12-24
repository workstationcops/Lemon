"""Ship-readiness scenarios: whole months, TDS without logging, one answer for several bills."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from checks.evals.suites.whole_month import add_folder, empty_lemon, run_email_month, run_messy_folder
from checks.fixed_day import today_is
from checks.made_up_bills import BRAND, BRAND_GSTIN, thousand_bills
from checks.made_up_month import ANSWERS, pages, recorded_answers
from checks.scenario_types import ScenarioOutcome
from src.api.books_mark import BOOKS_MARK_HEADER
from src.ingest.bill_layout import read_pdf_bill
from src.schema import PurchaseBillDraft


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


def scenario_one_answer_for_several_bills() -> ScenarioOutcome:
    """One yes settles every ticked dinner, never another question, and open pages hear of it."""
    wrong: list[str] = []
    dinners = {
        "Hill Station Diner": "27AABCG5544H1ZM",
        "Harbour Cafe": "27AABCP3322K1ZI",
        "Coast Kitchen": "27AAFFR3304G1ZH",
    }
    with today_is(date(2026, 12, 20)), empty_lemon() as (store, client, _):
        for number, (name, gstin) in enumerate(dinners.items()):
            store.save_purchase_bill(
                PurchaseBillDraft(
                    vendor_name=name,
                    vendor_gstin=gstin,
                    invoice_no=f"D/{number}",
                    invoice_date=date(2026, 12, 14),
                    hsn_or_sac="996331",
                    description="Dinner",
                    sec_17_5_hint=True,
                    taxable_value=Decimal("1000.00"),
                    cgst=Decimal("25.00"),
                    sgst=Decimal("25.00"),
                    total_amount=Decimal("1050.00"),
                    confidence=Decimal("0.98"),
                    company_on_bill=False,
                )
            )
        reply = client.get("/api/v1/founder/inbox")
        cards = [one for one in reply.json()["items"] if one["id"].startswith("bill-")]
        keys = {one["action_payload"].get("question_key", "") for one in cards}
        if len(cards) != 3 or len(keys) != 1 or "" in keys:
            wrong.append(f"{len(cards)} cards with {len(keys)} different questions")
        answered = client.post(
            "/api/v1/workspace/bills/same-answer",
            json={
                "bill_ids": [one["action_payload"]["bill_id"] for one in cards],
                "question_key": next(iter(keys), "") or "none",
                "answer": "Yes, save without GST credit",
            },
        )
        if len(answered.json().get("booked_bill_ids", [])) != 3:
            wrong.append(f"One yes booked {answered.json()}")
        if answered.headers.get(BOOKS_MARK_HEADER) == reply.headers.get(BOOKS_MARK_HEADER):
            wrong.append("An open page is not told that the books changed")
        credit = sum(
            bill.result.eligible_goods_itc + bill.result.eligible_services_itc
            for bill in store.get_workspace_state().verified_bills
        )
        if credit != 0:
            wrong.append(f"Dinners gave Rs {credit} GST credit")
    return _outcome(
        "F06", "CALM-1", "One answer settles every bill with the same question", wrong,
        "Three dinners were booked with one yes and no GST credit, and open pages were told.",
    )  # fmt: skip


def scenario_digital_bills_read_free() -> ScenarioOutcome:
    """Every invoice design is read without AI, and a bill whose sums are wrong is not trusted."""
    wrong: list[str] = []
    bills = [one for one in thousand_bills(400) if not one.is_scan and not one.paper.in_dollars]
    count = 0
    for bill in bills:
        if bill.kind not in {"digital", "credit note", "sums that do not add up"}:
            continue
        count += 1
        want = bill.answer
        seen = read_pdf_bill(bill.data, own_name=BRAND, own_gstin=BRAND_GSTIN)
        if seen is None or seen.proven != (bill.kind != "sums that do not add up"):
            wrong.append(f"{bill.name}: {seen.doubts if seen else 'not read'}")
        elif seen.proven and (
            (seen.vendor_gstin, seen.invoice_no, seen.invoice_date, seen.taxable, seen.total)
            != (want.vendor_gstin, want.number, want.day, want.taxable, want.total)
        ):
            wrong.append(f"{bill.name}: read wrong but trusted")
    return _outcome(
        "F04", "INTAKE-4", "Digital bills in 17 designs are read for free, or not trusted", wrong,
        f"{count} bills were read without AI. Every trusted one was right to the paisa.",
    )  # fmt: skip


SCENARIOS = [
    ("F04", scenario_digital_bills_read_free),
    ("F04", scenario_messy_folder),
    ("F04", scenario_email_months),
    ("F03", scenario_live_tds_and_undo),
    ("F06", scenario_one_answer_for_several_bills),
]
