"""Unit & API tests for Smart Vendor Memory (auto-learn, matching, pre-fill, TDS, integrity safety)."""

from __future__ import annotations

import tempfile
import unittest
from datetime import date
from decimal import Decimal
from pathlib import Path

from fastapi.testclient import TestClient

from src.api.deps import set_workspace_store
from src.api.main import app
from src.db.store import WorkspaceStore
from src.engine.gst import compute_gstin_checksum_char
from src.schema import (
    BrandProfileUpdateRequest,
    ExpenseCategory,
    PurchaseBillDraft,
    SafeEndState,
    TDSDeducteeType,
    TDSSection,
)


def _gstin(state: str, pan: str, entity: str = "1") -> str:
    prefix = f"{state}{pan}{entity}Z"
    return prefix + compute_gstin_checksum_char(prefix)


BRAND_GSTIN = "27AABCL1234C1Z4"
SWIGGY_GSTIN = _gstin("29", "AABCS1122K", "1")
BLUEDART_GSTIN = _gstin("27", "AAACB5566D", "1")


def _csrf_headers(client: TestClient) -> dict[str, str]:
    resp = client.get("/api/v1/health")
    token = resp.cookies.get("lemon_csrf", "")
    return {"X-Lemon-CSRF": token} if token else {}


class SmartVendorMemoryTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.store = WorkspaceStore(self.tmp_path / "vendor_mem.db")
        self.store.update_brand_profile(
            BrandProfileUpdateRequest(
                brand_name="Kaya Glow D2C",
                brand_state="MH",
                brand_gstin=BRAND_GSTIN,
                prior_fy_turnover_inr=Decimal("30000000.00"),
            )
        )
        set_workspace_store(self.store)
        self.client = TestClient(app)
        self.headers = _csrf_headers(self.client)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_01_auto_learn_on_approval_and_prefill_next_month(self) -> None:
        # Month 1: Founder approves Swiggy as Team meal (blocked Sec 17(5), no GST credit)
        nov_swiggy = PurchaseBillDraft(
            vendor_name="Swiggy Bundl Technologies",
            vendor_gstin=SWIGGY_GSTIN,
            invoice_no="SWG-NOV-01",
            invoice_date=date(2026, 11, 10),
            place_of_supply="27",
            taxable_value=Decimal("1000.00"),
            cgst=Decimal("25.00"),
            sgst=Decimal("25.00"),
            igst=Decimal("0.00"),
            total_amount=Decimal("1050.00"),
            buyer_gstin_on_bill=True,
            founder_approved=False,
        )
        _, ws_nov = self.store.save_purchase_bill(nov_swiggy)
        nov_rec = next(b for b in (*ws_nov.pending_bills, *ws_nov.verified_bills) if b.draft.invoice_no == "SWG-NOV-01")
        approve_resp = self.client.post(
            f"/api/v1/workspace/bills/{nov_rec.bill_id}/approve",
            json={
                "founder_category": "blocked_sec_17_5",
                "claim_credit": False,
                "founder_approved": True,
            },
            headers=self.headers,
        )
        self.assertEqual(approve_resp.status_code, 200, approve_resp.text)

        # Verify Swiggy was auto-learned into Smart Vendor Memory
        mem_resp = self.client.get("/api/v1/workspace/vendor-memory")
        self.assertEqual(mem_resp.status_code, 200)
        mems = mem_resp.json()["items"]
        self.assertEqual(len(mems), 1)
        self.assertEqual(mems[0]["expense_category"], ExpenseCategory.BLOCKED_SEC_17_5.value)
        self.assertFalse(mems[0]["claim_credit"])

        # Month 2: New Swiggy bill uploaded -> automatically pre-filled!
        dec_swiggy = PurchaseBillDraft(
            vendor_name="Swiggy",
            vendor_gstin=SWIGGY_GSTIN,
            invoice_no="SWG-DEC-01",
            invoice_date=date(2026, 12, 8),
            place_of_supply="27",
            taxable_value=Decimal("1200.00"),
            cgst=Decimal("30.00"),
            sgst=Decimal("30.00"),
            igst=Decimal("0.00"),
            total_amount=Decimal("1260.00"),
            buyer_gstin_on_bill=True,
            founder_approved=False,
        )
        _, ws_dec = self.store.save_purchase_bill(dec_swiggy)
        saved_dec = next(b for b in (*ws_dec.pending_bills, *ws_dec.verified_bills) if b.draft.invoice_no == "SWG-DEC-01")
        self.assertEqual(saved_dec.draft.founder_category, ExpenseCategory.BLOCKED_SEC_17_5)
        self.assertFalse(saved_dec.draft.claim_credit)
        self.assertTrue(saved_dec.draft.vendor_memory_id)
        self.assertIn("no credit", saved_dec.draft.vendor_memory_label)

        # Usage count incremented to 1
        updated_mems = self.store.list_vendor_memory()
        self.assertEqual(updated_mems[0].times_applied, 1)

    def test_02_fuzzy_normalized_brand_matching_and_tds_auto_learn(self) -> None:
        # Save manual rule for BlueDart = Courier
        r_bd = self.client.post(
            "/api/v1/workspace/vendor-memory",
            json={
                "vendor_name": "BlueDart",
                "friendly_label": "Courier",
                "expense_category": "logistics_service",
                "claim_credit": True,
                "auto_confirm": True,
            },
            headers=self.headers,
        )
        self.assertEqual(r_bd.status_code, 200, r_bd.text)

        # Match "Blue Dart Express Pvt Ltd" (different spacing + corporate suffix)
        match_resp = self.client.get(
            "/api/v1/workspace/vendor-memory/match",
            params={"vendor_name": "Blue Dart Express Pvt Ltd"},
        )
        self.assertEqual(match_resp.status_code, 200)
        m_body = match_resp.json()
        self.assertTrue(m_body["matched"])
        self.assertEqual(m_body["memory"]["friendly_label"], "Courier")

        # Record TDS for Landlord -> auto-learns Rent + TDS 194I_LAND
        tds_resp = self.client.post(
            "/api/v1/tds/register/entries",
            json={
                "vendor_name": "Ramesh Sharma Landlord",
                "vendor_pan": "ABCPS1234K",
                "deductee_type": TDSDeducteeType.INDIVIDUAL_HUF.value,
                "section": TDSSection.SEC_194I_LAND.value,
                "invoice_taxable_inr": "60000.00",
                "gst_rate": "0.00",
                "invoice_date": "2026-11-05",
                "invoice_no": "RENT-NOV-26",
            },
            headers=self.headers,
        )
        self.assertIn(tds_resp.status_code, (200, 422), tds_resp.text)
        self.assertTrue(tds_resp.json().get("entry", {}).get("entry_id"))

        # Next month rent bill arrives -> TDS overview suggests 194I_LAND from Vendor Memory!
        dec_rent = PurchaseBillDraft(
            vendor_name="Ramesh Sharma Landlord",
            vendor_gstin="",
            invoice_no="RENT-DEC-26",
            invoice_date=date(2026, 12, 5),
            place_of_supply="27",
            taxable_value=Decimal("60000.00"),
            cgst=Decimal("0.00"),
            sgst=Decimal("0.00"),
            igst=Decimal("0.00"),
            total_amount=Decimal("60000.00"),
            claim_credit=False,
            founder_approved=True,
        )
        _, ws_rent = self.store.save_purchase_bill(dec_rent)
        saved_rent = next(b for b in (*ws_rent.pending_bills, *ws_rent.verified_bills) if b.draft.invoice_no == "RENT-DEC-26")
        self.assertEqual(saved_rent.draft.vendor_memory_tds_section, "194I_LAND")

        tds_overview = self.client.get("/api/v1/tds/overview")
        self.assertEqual(tds_overview.status_code, 200)
        candidates = tds_overview.json().get("candidate_bills", [])
        rent_cand = [c for c in candidates if c.get("invoice_no") == "RENT-DEC-26"]
        self.assertTrue(rent_cand, f"Expected RENT-DEC-26 TDS candidate, got {candidates}")
        self.assertEqual(rent_cand[0]["suggested_section"], TDSSection.SEC_194I_LAND.value)

    def test_03_auto_confirm_never_bypasses_hard_integrity_blocks(self) -> None:
        self.client.post(
            "/api/v1/workspace/vendor-memory",
            json={
                "vendor_name": "BlueDart Express",
                "vendor_gstin": BLUEDART_GSTIN,
                "friendly_label": "Courier",
                "expense_category": "logistics_service",
                "claim_credit": True,
                "auto_confirm": True,
            },
            headers=self.headers,
        )

        # Broken math bill (taxable 1000 + GST 180 != total 9999) MUST still hard block!
        broken_bill = PurchaseBillDraft(
            vendor_name="BlueDart Express",
            vendor_gstin=BLUEDART_GSTIN,
            invoice_no="BD-BROKEN-01",
            invoice_date=date(2026, 12, 10),
            place_of_supply="27",
            taxable_value=Decimal("1000.00"),
            cgst=Decimal("90.00"),
            sgst=Decimal("90.00"),
            igst=Decimal("0.00"),
            total_amount=Decimal("9999.00"),
            buyer_gstin_on_bill=True,
            founder_approved=False,
        )
        res, ws_b = self.store.save_purchase_bill(broken_bill)
        saved = next(b for b in (*ws_b.pending_bills, *ws_b.verified_bills) if b.draft.invoice_no == "BD-BROKEN-01")
        self.assertEqual(res.safe_end_state, SafeEndState.HARD_INTEGRITY_BLOCK)
        self.assertFalse(saved.draft.founder_approved)


    # -- the rule follows one business, and never unlocks credit the law blocks --------------

    def _bill(self, vendor: str, invoice_no: str, *, gstin: str = "", month: int = 12, **over: object) -> PurchaseBillDraft:
        fields: dict[str, object] = {
            "vendor_name": vendor,
            "vendor_gstin": gstin,
            "invoice_no": invoice_no,
            "invoice_date": date(2026, month, 5),
            "place_of_supply": "27",
            "taxable_value": Decimal("20000.00"),
            "cgst": Decimal("1800.00"),
            "sgst": Decimal("1800.00"),
            "total_amount": Decimal("23600.00"),
            "buyer_gstin_on_bill": True,
        }
        fields.update(over)
        return PurchaseBillDraft(**fields)  # type: ignore[arg-type]

    def _saved(self, draft: PurchaseBillDraft):  # type: ignore[no-untyped-def]
        _, ws = self.store.save_purchase_bill(draft)
        return next(
            b for b in (*ws.pending_bills, *ws.verified_bills) if b.draft.invoice_no == draft.invoice_no
        )

    def _approve(self, draft: PurchaseBillDraft, **choices: object) -> None:
        saved = self._saved(draft)
        resp = self.client.post(
            f"/api/v1/workspace/bills/{saved.bill_id}/approve",
            json={"founder_approved": True, **choices},
            headers=self.headers,
        )
        self.assertEqual(resp.status_code, 200, resp.text)

    def test_04_similar_names_are_different_businesses(self) -> None:
        foods, traders = _gstin("27", "AABCR1111K"), _gstin("27", "AAXCR2222L")
        self._approve(
            self._bill("Raj Foods Pvt Ltd", "F-1", gstin=foods, month=11),
            founder_category="blocked_sec_17_5",
            claim_credit=False,
        )
        fabric = self._saved(
            self._bill("Raj Traders", "T-1", gstin=traders, description="Cotton fabric rolls", hsn_or_sac="5208")
        )
        self.assertEqual(fabric.draft.vendor_memory_id, "")
        self.assertEqual(fabric.result.eligible_goods_itc, Decimal("3600.00"))
        self.assertEqual(fabric.result.safe_end_state, SafeEndState.AUTO_VERIFIED)

        # The same name with another company's GST number is still another business.
        namesake = self._saved(self._bill("Raj Foods Pvt Ltd", "F-9", gstin=traders, hsn_or_sac="5208"))
        self.assertEqual(namesake.draft.vendor_memory_id, "")

        # The same company billing from another state is the same business.
        other_state = self._saved(self._bill("Raj Foods Pvt Ltd", "F-2", gstin=_gstin("29", "AABCR1111K")))
        self.assertTrue(other_state.draft.vendor_memory_id)

    def test_05_supplier_gst_number_is_never_filled_in(self) -> None:
        self._approve(self._bill("Delhi Boxes", "B-1", gstin=_gstin("27", "AABCB7777Q"), month=11, hsn_or_sac="4819"))
        later = self._saved(self._bill("Delhi Boxes", "B-2", hsn_or_sac="4819"))
        self.assertTrue(later.draft.vendor_memory_id)
        self.assertEqual(later.draft.vendor_gstin, "")

    def test_06_saved_rule_never_claims_credit_on_a_food_bill(self) -> None:
        hotel = _gstin("27", "AABCH3333M")
        self._approve(self._bill("Hotel Grand", "H-1", gstin=hotel, month=11, description="Printed cartons", hsn_or_sac="4819"))
        dinner = self._saved(self._bill("Hotel Grand", "H-2", gstin=hotel, description="Team dinner, food and beverages"))
        self.assertEqual(dinner.result.safe_end_state, SafeEndState.NEEDS_REVIEW)
        self.assertEqual(dinner.result.eligible_goods_itc + dinner.result.eligible_services_itc, Decimal("0.00"))
        self.assertEqual(dinner.result.blocked_itc, Decimal("3600.00"))
        self.assertEqual(self.store.list_vendor_memory()[0].times_applied, 0)

    def test_07_auto_confirm_waits_when_the_scan_is_unclear(self) -> None:
        self.client.post(
            "/api/v1/workspace/vendor-memory",
            json={"vendor_name": "BlueDart", "expense_category": "logistics_service", "auto_confirm": True},
            headers=self.headers,
        )
        blurry = self._saved(self._bill("BlueDart", "BD-1", gstin=BLUEDART_GSTIN, confidence=Decimal("0.40")))
        self.assertFalse(blurry.draft.founder_approved)
        self.assertEqual(blurry.result.safe_end_state, SafeEndState.NEEDS_REVIEW)

    def test_08_one_different_bill_does_not_change_a_rule_the_founder_typed(self) -> None:
        self.client.post(
            "/api/v1/workspace/vendor-memory",
            json={
                "vendor_name": "BlueDart",
                "vendor_gstin": BLUEDART_GSTIN,
                "friendly_label": "Courier",
                "expense_category": "logistics_service",
            },
            headers=self.headers,
        )
        self._approve(
            self._bill("BlueDart", "BD-2", gstin=BLUEDART_GSTIN, description="Packing tape"),
            founder_category="packaging_goods",
        )
        rule = self.store.list_vendor_memory()[0]
        self.assertEqual(rule.expense_category, ExpenseCategory.LOGISTICS_SERVICE)
        self.assertEqual(rule.friendly_label, "Courier")

    def test_09_reverse_charge_is_still_asked_unless_the_founder_answered(self) -> None:
        legal = _gstin("27", "AABCK5555R")
        self._approve(self._bill("Kapoor Associates", "K-1", gstin=legal, month=11, description="Office chairs", hsn_or_sac="9401"))
        self.assertIsNone(self.store.list_vendor_memory()[0].rcm_choice)


if __name__ == "__main__":
    unittest.main()
