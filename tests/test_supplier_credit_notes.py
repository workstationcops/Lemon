"""A supplier credit note lowers the cost and the GST credit once, in every report."""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

from defusedxml import ElementTree as ET
from fastapi.testclient import TestClient

from checks.fixed_day import hold_december_2026
from src.api.deps import set_workspace_store
from src.api.main import app
from src.db.store import WorkspaceStore
from src.engine.gstr2b import reconcile_gstr2b
from src.engine.purchase_bills import reconcile_purchase_bill_batch
from src.export.ca_pack import export_tally_prime_xml, export_zoho_books_bills_csv
from src.ingest.gstr2b_json import parse_gstr2b_json
from src.schema import (
    BrandProfileUpdateRequest,
    ExpenseCategory,
    PurchaseBillDraft,
    SafeEndState,
)

setUpModule = hold_december_2026

D = Decimal
BRAND = "27AABCL1234C1Z4"
MILL = "24AABCS4321D1ZZ"

BILL = PurchaseBillDraft(
    bill_id="MILL-1",
    vendor_name="Surat Looms Textile Pvt. Ltd.",
    vendor_gstin=MILL,
    invoice_no="SL/2627/841",
    invoice_date=date(2026, 12, 2),
    hsn_or_sac="600622",
    description="Cotton knit fabric",
    taxable_value=D("120000.00"),
    igst=D("6000.00"),
    total_amount=D("126000.00"),
    confidence=D("0.98"),
    buyer_gstin_on_bill=True,
    company_on_bill=True,
    autopilot=True,
)
NOTE = BILL.model_copy(
    update={
        "bill_id": "MILL-CN",
        "invoice_no": "SL/CN/44",
        "invoice_date": date(2026, 12, 17),
        "description": "Rate difference",
        "hsn_or_sac": "",
        "taxable_value": D("12000.00"),
        "igst": D("600.00"),
        "total_amount": D("12600.00"),
        "against_invoice_no": "SL/2627/841",
        "raw_excerpt": "GST CREDIT NOTE | Against invoice SL/2627/841",
    }
)


def portal_file(*, note_tax: str | None = "600.00") -> str:
    """December's GST credit file, with the bill and (unless None) the credit note."""

    def line(tax: str, taxable: str) -> dict[str, Any]:
        return {
            "pos": "27",
            "rev": "N",
            "itcavl": "Y",
            "txval": taxable,
            "igst": tax,
            "cgst": "0.00",
            "sgst": "0.00",
            "cess": "0.00",
        }

    supplier = {"ctin": MILL, "trdnm": "Surat Looms Textile"}
    docs: dict[str, Any] = {
        "b2b": [
            supplier
            | {
                "inv": [
                    {"inum": "SL/2627/841", "dt": "02-12-2026", "val": "126000.00"}
                    | line("6000.00", "120000.00")
                ]
            }
        ]
    }
    if note_tax is not None:
        docs["cdnr"] = [
            supplier
            | {
                "nt": [
                    {"ntnum": "SL/CN/44", "typ": "C", "dt": "17-12-2026", "val": "12600.00"}
                    | line(note_tax, "12000.00")
                ]
            }
        ]
    return json.dumps({"data": {"gstin": BRAND, "rtnprd": "122026", "docdata": docs}})


class TestBooks(unittest.TestCase):
    def test_note_takes_back_cost_and_credit_in_the_category_of_its_bill(self) -> None:
        for order in ([BILL, NOTE], [NOTE, BILL]):
            with self.subTest(first=order[0].bill_id):
                batch = reconcile_purchase_bill_batch(order, brand_state="MH", brand_gstin=BRAND)
                note = next(b for b in batch.bills if b.bill_id == "MILL-CN")
                self.assertTrue(note.posted_to_ledger and note.is_credit_note)
                self.assertIs(note.category, ExpenseCategory.INVENTORY_GOODS)
                self.assertEqual(note.total_amount, D("-12600.00"))
                self.assertEqual(sum(b.eligible_goods_itc for b in batch.bills), D("5400.00"))
                self.assertEqual(
                    sum(line.dr for v in batch.vouchers for line in v.lines),
                    sum(line.cr for v in batch.vouchers for line in v.lines),
                )

    def test_note_whose_amounts_do_not_add_up_is_stopped(self) -> None:
        wrong = NOTE.model_copy(update={"total_amount": D("14600.00")})
        batch = reconcile_purchase_bill_batch([BILL, wrong], brand_state="MH", brand_gstin=BRAND)
        note = next(b for b in batch.bills if b.bill_id == "MILL-CN")
        self.assertIs(note.safe_end_state, SafeEndState.HARD_INTEGRITY_BLOCK)
        self.assertFalse(note.posted_to_ledger)


class TestPortalFile(unittest.TestCase):
    def _check(self, **portal: str | None) -> Any:
        return reconcile_gstr2b(
            parse_gstr2b_json(portal_file(**portal)),
            [BILL, NOTE],
            brand_state="MH",
            brand_gstin=BRAND,
            booking_date=date(2026, 12, 24),
        )

    def test_note_on_both_sides_is_taken_off_once_and_asks_nothing(self) -> None:
        recon = self._check()
        self.assertEqual(recon.safe_claimable_itc_table_4a5, D("5400.00"))
        self.assertEqual(recon.at_risk_itc_missing_or_mismatch, D("0.00"))
        self.assertIs(recon.safe_end_state, SafeEndState.AUTO_VERIFIED)
        self.assertEqual(recon.whatsapp_nudges, ())

    def test_note_the_supplier_has_not_reported_goes_to_the_ca(self) -> None:
        recon = self._check(note_tax=None)
        self.assertEqual(recon.safe_claimable_itc_table_4a5, D("6000.00"))
        self.assertEqual([e.code for e in recon.exceptions], ["CREDIT_NOTE_NOT_IN_GSTR2B"])
        self.assertIs(recon.safe_end_state, SafeEndState.NEEDS_REVIEW)

    def test_other_amount_on_the_portal_uses_the_portal_and_asks(self) -> None:
        recon = self._check(note_tax="700.00")
        self.assertEqual(recon.safe_claimable_itc_table_4a5, D("5300.00"))
        self.assertEqual([e.code for e in recon.exceptions], ["GSTR2B_SUPPLIER_CREDIT_NOTE"])


class TestReturnBeforeAndAfterThePortalFile(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store = WorkspaceStore(Path(folder.name) / "notes.db")
        set_workspace_store(self.store)
        self.addCleanup(set_workspace_store, None)
        self.store.update_brand_profile(
            BrandProfileUpdateRequest(brand_name="Audit Brand", brand_gstin=BRAND, brand_state="MH")
        )
        for draft in (NOTE, BILL):
            self.store.save_purchase_bill(draft)
        self.client = TestClient(app)

    def _return(self) -> dict[str, Any]:
        body = self.client.post("/api/v1/filing/prepare/122026", json={}).json()
        return dict(body.get("result", body))

    def test_books_first_then_only_the_portal(self) -> None:
        self.assertEqual(self.store.get_workspace_state().verified_goods_itc, D("5400.00"))
        waiting = next(
            e
            for e in self._return()["exceptions"]
            if e["code"] == "GSTR2B_NOT_AVAILABLE_FAIL_CLOSED"
        )
        self.assertEqual(D(waiting["amount_diff"]), D("5400.00"))

        sent = self.client.post(
            "/api/v1/workspace/gstr2b/save", json={"gstr2b_json": portal_file()}
        )
        self.assertIn(sent.status_code, {200, 422}, sent.text)
        recon = self.store.get_workspace_state().latest_gstr2b_recon
        assert recon is not None
        self.assertEqual(recon.safe_claimable_itc_table_4a5, D("5400.00"))
        self.assertIn("5400.00", json.dumps(self._return()))
        # The books still show it once as well.
        self.assertEqual(self.store.get_workspace_state().verified_goods_itc, D("5400.00"))

    def test_undo_of_the_note_gives_the_cost_and_credit_back(self) -> None:
        self.store.undo_booked_bill("MILL-CN")
        self.assertEqual(self.store.get_workspace_state().verified_goods_itc, D("6000.00"))


class TestFilesForTheCa(unittest.TestCase):
    def test_tally_gets_a_supplier_note_against_the_original_bill(self) -> None:
        batch = reconcile_purchase_bill_batch([BILL, NOTE], brand_state="MH", brand_gstin=BRAND)
        xml = export_tally_prime_xml(list(batch.vouchers), bill_results=list(batch.bills))
        entries = {
            entry.findtext("VOUCHERNUMBER"): entry for entry in ET.fromstring(xml).iter("VOUCHER")
        }
        note = entries["SL/CN/44"]
        self.assertEqual(note.findtext("VOUCHERTYPENAME"), "Debit Note")
        self.assertEqual(
            note.findtext("PARTYLEDGERNAME"), entries["SL/2627/841"].findtext("PARTYLEDGERNAME")
        )
        self.assertEqual(note.findtext("PARTYGSTIN"), MILL)
        against = next(note.iter("BILLALLOCATIONS.LIST"))
        self.assertEqual(against.findtext("BILLTYPE"), "Agst Ref")
        self.assertEqual(against.findtext("NAME"), "SL/2627/841")
        self.assertNotIn("<VOUCHERTYPENAME>Credit Note</VOUCHERTYPENAME>", xml)

    def test_bill_list_shows_the_note_with_a_minus(self) -> None:
        batch = reconcile_purchase_bill_batch([BILL, NOTE], brand_state="MH", brand_gstin=BRAND)
        row = next(
            line
            for line in export_zoho_books_bills_csv(list(batch.bills)).splitlines()
            if "SL/CN/44" in line
        )
        self.assertIn("-12600.00", row)
        self.assertIn("Eligible - Goods", row)


if __name__ == "__main__":
    unittest.main()
