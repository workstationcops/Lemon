"""Ship-readiness scenario: a GST number misread on a photo, from a supplier Lemon already knows."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from unittest.mock import patch

from checks.evals.suites.whole_month import add_folder, empty_lemon
from checks.fixed_day import today_is
from checks.made_up_month import READING_COST, pages
from checks.scenario_types import ScenarioOutcome
from checks.ship_scenarios.second_look import _photo_of
from src.ai.datalab_reader import BillReading
from src.ai.gateway import AIGateway


def scenario_a_known_supplier_on_an_unclear_photo() -> ScenarioOutcome:
    """The first photo is clear. On the second one digit is misread, on the third the number is torn."""
    bill = next(page for page in pages() if page.name == "tape.png")
    right = bill.reading["vendor_gstin"]
    number = bill.reading["invoice_no"]
    slip = right[:8] + str((int(right[8]) + 3) % 10) + right[9:]
    torn = right[:11]
    wrong: list[str] = []

    def photo(new_number: str) -> bytes:
        return _photo_of(tuple(line.replace(number, new_number) for line in bill.lines))

    files = {photo(f"{number}{n}"): (f"{number}{n}", gstin) for n, gstin in ((1, right), (2, slip), (3, torn))}

    def read(
        self: AIGateway, file_bytes: bytes, *, mode: str, filename: str, mime_type: str
    ) -> tuple[BillReading, Decimal]:
        new_number, gstin = files[file_bytes]
        text = "\n".join(bill.lines).replace(number, new_number).replace(right, gstin)
        fields = {**bill.reading, "invoice_no": new_number, "vendor_gstin": gstin}
        return BillReading(fields, text, 1, Decimal("4")), READING_COST

    with (
        today_is(date(2026, 12, 20)),
        empty_lemon() as (store, client, _),
        patch.object(AIGateway, "read_bill_file", read),
    ):
        groups = []
        for place, content in enumerate(files):
            (one,) = add_folder(client, {f"photo{place}.png": content})
            groups.append(one["group"])
        if groups[:2] != ["added", "added"]:
            wrong.append(f"the clear and the slightly misread photo ended as {groups[:2]}")
        booked = {kept.draft.invoice_no: kept for kept in store.get_workspace_state().verified_bills}
        second = booked.get(f"{number}2")
        if second is not None and second.draft.vendor_gstin != right:
            wrong.append("the misread number is in the books")
        if second is not None and "hard to read" not in second.result.auto_booked_reason:
            wrong.append("Lemon did not say that it used the known number")
        if f"{number}3" in booked:
            wrong.append("a torn number was filled in without a question")
        cards = client.get("/api/v1/founder/inbox").json()["items"]
        choices = [c["action_payload"].get("choices") or [{}] for c in cards]
        offered = next((c[0] for c in choices if right in str(c[0].get("label"))), None)
        if offered is None:
            wrong.append("the known number was not offered for the torn one")
        else:
            card = next(c for c in cards if (c["action_payload"].get("choices") or [{}])[0] == offered)
            address = f"/api/v1/workspace/bills/{card['action_payload']['bill_id']}/approve"
            client.post(address, json=offered["body"])
            numbers = {draft.vendor_gstin for draft in store.get_saved_drafts()}
            if numbers != {right}:
                wrong.append(f"after the tap the bills have the numbers {sorted(numbers)}")
    return ScenarioOutcome(
        feature_id="F04",
        scenario_id="SUPPLIER-NUMBER-1",
        title="A GST number misread on a photo is put right from the supplier's other bills",
        passed=not wrong,
        safe_end_state="hard_integrity_block" if wrong else "auto_verified",
        books_balanced=True,
        metrics={"mistakes": len(wrong)},
        alerts=tuple(wrong),
        detail="; ".join(wrong)
        or "One digit was put right and explained. A torn number was offered and took one tap.",
    )


SCENARIOS = [("F04", scenario_a_known_supplier_on_an_unclear_photo)]
