"""Sprint B1 acceptance tests: rounding, ITC blocks, domestic reverse charge, dates, editing, inbox."""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import date
from decimal import Decimal
from pathlib import Path

from fastapi.testclient import TestClient

from checks.fixed_day import hold_december_2026
from src.api.main import app, set_workspace_store
from src.db.base import _stored_draft
from src.db.store import WorkspaceStore
from src.engine.gst import validate_gstin
from src.engine.purchase_bills import itc_claim_deadline, verify_and_book_purchase_bill
from src.engine.reverse_charge import detect_reverse_charge, reverse_charge_tax
from src.schema import (
    BrandProfileUpdateRequest,
    ExpenseCategory,
    PurchaseBillDraft,
    PurchaseBillResult,
    ReverseChargeKind,
    SafeEndState,
)

ZERO = Decimal("0.00")
BRAND_STATE = "MH"
BRAND_GSTIN = "27AABCL1234C1Z4"
BOOKING_DATE = date(2026, 12, 10)
TODAY = date(2026, 12, 23)


def mk(state: str) -> str:
    """Build a Mod-36-valid GSTIN for the requested state prefix."""
    for last in "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ":
        candidate = f"{state}AABCF1234C1Z{last}"
        if validate_gstin(candidate).valid:
            return candidate
    raise AssertionError(f"Could not build GSTIN for state {state}")


def _net(res: PurchaseBillResult, account: str) -> Decimal:
    return sum((p.dr - p.cr for p in res.trial_balance if p.account == account), ZERO)


def _assert_balanced(test: unittest.TestCase, res: PurchaseBillResult) -> None:
    dr = sum((p.dr for p in res.trial_balance), ZERO)
    cr = sum((p.cr for p in res.trial_balance), ZERO)
    test.assertEqual(dr, cr)
    test.assertGreater(dr, ZERO)


def base_draft(**updates: object) -> PurchaseBillDraft:
    fields: dict[str, object] = {
        "bill_id": "SHIP-01",
        "vendor_name": "Test Vendor Pvt Ltd",
        "vendor_gstin": mk("27"),
        "invoice_no": "TV/26-27/101",
        "invoice_date": date(2026, 12, 5),
        "hsn_or_sac": "6109",
        "taxable_value": Decimal("1000.00"),
        "cgst": Decimal("25.00"),
        "sgst": Decimal("25.00"),
        "igst": Decimal("0.00"),
        "total_amount": Decimal("1050.00"),
        "confidence": Decimal("0.98"),
    }
    fields.update(updates)
    return PurchaseBillDraft.model_validate(fields)


def verify(
    draft: PurchaseBillDraft,
    *,
    today: date = TODAY,
    brand_gstin: str = BRAND_GSTIN,
) -> PurchaseBillResult:
    return verify_and_book_purchase_bill(
        draft,
        brand_state=BRAND_STATE,
        brand_gstin=brand_gstin,
        booking_date=BOOKING_DATE,
        today=today,
    )


setUpModule = hold_december_2026


class TestShipBillsCore(unittest.TestCase):
    def _check_booked(self, res: PurchaseBillResult) -> None:
        self.assertEqual(res.safe_end_state, SafeEndState.AUTO_VERIFIED)
        self.assertTrue(res.posted_to_ledger)
        _assert_balanced(self, res)

    def test_01_tally_rounding_down_is_accepted(self) -> None:
        res = verify(
            base_draft(
                taxable_value=Decimal("1124.19"),
                cgst=Decimal("28.11"),
                sgst=Decimal("28.11"),
                total_amount=Decimal("1180.00"),
            )
        )
        self._check_booked(res)
        self.assertEqual(res.rounding_diff, Decimal("-0.41"))
        self.assertEqual(res.eligible_goods_itc, Decimal("56.22"))

    def test_02_printed_round_off_is_accepted(self) -> None:
        res = verify(
            base_draft(
                taxable_value=Decimal("1124.19"),
                cgst=Decimal("28.11"),
                sgst=Decimal("28.11"),
                total_amount=Decimal("1180.00"),
                round_off=Decimal("-0.41"),
            )
        )
        self._check_booked(res)
        self.assertEqual(res.rounding_diff, Decimal("-0.41"))
        self.assertEqual(res.eligible_goods_itc, Decimal("56.22"))
        self.assertEqual(res.round_off, Decimal("-0.41"))

    def test_03_one_rupee_rounding_edge_and_hard_block(self) -> None:
        ok = verify(base_draft(total_amount=Decimal("1051.00")))
        self._check_booked(ok)
        self.assertEqual(ok.rounding_diff, Decimal("1.00"))
        self.assertTrue(any("Total rounded by Rs 1.00." == w for w in ok.warnings))

        bad = verify(base_draft(total_amount=Decimal("1051.01")))
        self.assertEqual(bad.safe_end_state, SafeEndState.HARD_INTEGRITY_BLOCK)
        self.assertFalse(bad.posted_to_ledger)
        self.assertIn(
            "BILL_ARITHMETIC_MISMATCH", {e.code for e in bad.exceptions}
        )

    def test_03b_the_hint_fits_a_total_that_is_too_high_or_too_low(self) -> None:
        for total, wanted, unwanted in (
            ("1200.00", "enter them as other charges", "after any discount"),
            ("900.00", "after any discount", "enter them as other charges"),
        ):
            with self.subTest(total=total):
                bad = verify(base_draft(total_amount=Decimal(total)))
                hint = next(
                    e.narration for e in bad.exceptions if e.code == "BILL_ARITHMETIC_MISMATCH"
                )
                self.assertIn(wanted, hint)
                self.assertNotIn(unwanted, hint)

    def test_04_other_charges_without_gst_become_expense(self) -> None:
        res = verify(
            base_draft(other_charges=Decimal("10.00"), total_amount=Decimal("1060.00"))
        )
        self._check_booked(res)
        self.assertEqual(res.eligible_goods_itc, Decimal("50.00"))
        self.assertEqual(
            _net(res, "Inventory_Purchases_Expense"), Decimal("1010.00")
        )

    def test_05_goa_hotel_other_state_blocks_credit_but_books_when_approved(self) -> None:
        draft = base_draft(
            bill_id="GOA-HOTEL",
            vendor_name="Goa Beach Hotel",
            vendor_gstin=mk("30"),
            hsn_or_sac="996311",
            taxable_value=Decimal("4000.00"),
            cgst=Decimal("360.00"),
            sgst=Decimal("360.00"),
            total_amount=Decimal("4720.00"),
        )
        pending = verify(draft)
        self.assertEqual(pending.safe_end_state, SafeEndState.NEEDS_REVIEW)
        self.assertIn(
            "OTHER_STATE_CGST_SGST_INELIGIBLE",
            {e.code for e in pending.exceptions},
        )
        self.assertFalse(pending.posted_to_ledger)

        approved = verify(draft.model_copy(update={"founder_approved": True}))
        self._check_booked(approved)
        self.assertEqual(approved.blocked_itc, Decimal("720.00"))
        self.assertEqual(approved.itc_block_reason, "other_state")
        self.assertEqual(approved.eligible_goods_itc, ZERO)
        self.assertEqual(approved.eligible_services_itc, ZERO)
        self.assertEqual(
            {e.code for e in approved.exceptions} & {"OTHER_STATE_CGST_SGST_INELIGIBLE"},
            set(),
        )
        self.assertEqual(
            _net(approved, "General_Business_Expense"), Decimal("4720.00")
        )
        self.assertNotIn("Expense_Ineligible_Other_State_GST", {
            p.account for p in approved.trial_balance
        })

    def test_06_buyer_gstin_missing_blocks_until_confirmed(self) -> None:
        draft = base_draft(buyer_gstin_on_bill=False)
        pending = verify(draft)
        self.assertEqual(pending.safe_end_state, SafeEndState.NEEDS_REVIEW)
        self.assertIn(
            "BUYER_GSTIN_MISSING", {e.code for e in pending.exceptions}
        )
        approved = verify(draft.model_copy(update={"founder_approved": True}))
        self._check_booked(approved)
        self.assertEqual(approved.blocked_itc, Decimal("50.00"))
        self.assertEqual(approved.eligible_goods_itc, ZERO)
        self.assertEqual(approved.itc_block_reason, "buyer_gstin_missing")

        confirmed = verify(
            base_draft(
                buyer_gstin_on_bill=True, founder_approved=True
            )
        )
        self._check_booked(confirmed)
        self.assertEqual(confirmed.eligible_goods_itc, Decimal("50.00"))

    def test_07_gst_without_vendor_gstin_and_founder_choice_no_credit(self) -> None:
        draft = base_draft(vendor_gstin="", founder_approved=True)
        res = verify(draft)
        self.assertEqual(res.safe_end_state, SafeEndState.HARD_INTEGRITY_BLOCK)
        self.assertIn(
            "GST_CHARGED_WITHOUT_VENDOR_GSTIN",
            {e.code for e in res.exceptions},
        )
        self.assertFalse(res.posted_to_ledger)

        no_credit = verify(draft.model_copy(update={"claim_credit": False}))
        self._check_booked(no_credit)
        self.assertEqual(no_credit.itc_block_reason, "founder_choice")
        self.assertEqual(no_credit.blocked_itc, Decimal("50.00"))
        self.assertEqual(no_credit.eligible_goods_itc, ZERO)

    def test_08_lawyer_bill_domestic_reverse_charge(self) -> None:
        res = verify(
            base_draft(
                bill_id="LEGAL-1",
                vendor_name="Adv. R. Mehta",
                vendor_gstin="",
                hsn_or_sac="998211",
                taxable_value=Decimal("50000.00"),
                cgst=ZERO,
                sgst=ZERO,
                total_amount=Decimal("50000.00"),
                founder_approved=True,
            )
        )
        self._check_booked(res)
        self.assertTrue(res.is_rcm)
        self.assertEqual(res.rcm_kind, ReverseChargeKind.LEGAL)
        self.assertEqual(res.cgst, Decimal("4500.00"))
        self.assertEqual(res.sgst, Decimal("4500.00"))
        self.assertEqual(res.igst, ZERO)
        self.assertEqual(res.rcm_cgst_payable, Decimal("4500.00"))
        self.assertEqual(res.rcm_sgst_payable, Decimal("4500.00"))
        self.assertEqual(res.eligible_services_itc, Decimal("9000.00"))
        self.assertEqual(_net(res, "Vendor_Accounts_Payable"), Decimal("-50000.00"))
        self.assertIn(
            "Make a self-invoice for this bill within 30 days (your CA can help).",
            res.warnings,
        )
        self.assertEqual(
            _net(res, "Input_GST_ITC_Services_RCM"), Decimal("9000.00")
        )

    def test_09_commercial_rent_and_date_cutoff(self) -> None:
        draft = base_draft(
            bill_id="RENT-1",
            vendor_name="Suresh Patil (landlord)",
            vendor_gstin="",
            hsn_or_sac="997212",
            taxable_value=Decimal("60000.00"),
            cgst=ZERO,
            sgst=ZERO,
            total_amount=Decimal("60000.00"),
            founder_approved=True,
        )
        res = verify(draft)
        self._check_booked(res)
        self.assertEqual(res.rcm_kind, ReverseChargeKind.COMMERCIAL_RENT)
        self.assertEqual(res.cgst, Decimal("5400.00"))
        self.assertEqual(res.sgst, Decimal("5400.00"))

        old = verify(
            draft.model_copy(update={"invoice_date": date(2024, 10, 9)})
        )
        self.assertFalse(old.is_rcm)
        self.assertEqual(old.rcm_kind, ReverseChargeKind.NONE)
        self.assertEqual(old.cgst, ZERO)
        self.assertEqual(old.sgst, ZERO)

    def test_10_gta_same_and_inter_state_reverse_charge(self) -> None:
        draft = base_draft(
            bill_id="GTA-1",
            vendor_name="Sharma Roadlines",
            vendor_gstin=mk("27"),
            hsn_or_sac="996791",
            taxable_value=Decimal("20000.00"),
            cgst=ZERO,
            sgst=ZERO,
            total_amount=Decimal("20000.00"),
            founder_approved=True,
        )
        res = verify(draft)
        self._check_booked(res)
        self.assertEqual(res.rcm_kind, ReverseChargeKind.GOODS_TRANSPORT)
        self.assertEqual(res.rcm_rate_pct, Decimal("5"))
        self.assertEqual(res.category, ExpenseCategory.LOGISTICS_SERVICE)
        self.assertEqual(res.cgst, Decimal("500.00"))
        self.assertEqual(res.sgst, Decimal("500.00"))
        self.assertEqual(res.igst, ZERO)

        inter = verify(draft.model_copy(update={"vendor_gstin": mk("29")}))
        self._check_booked(inter)
        self.assertEqual(inter.cgst, ZERO)
        self.assertEqual(inter.sgst, ZERO)
        self.assertEqual(inter.igst, Decimal("1000.00"))
        self.assertEqual(inter.rcm_igst_payable, Decimal("1000.00"))

    def test_11_reverse_charge_check_and_founder_no_answer(self) -> None:
        draft = base_draft(
            bill_id="LEGAL-2",
            vendor_name="Adv. R. Mehta",
            vendor_gstin="",
            hsn_or_sac="998211",
            taxable_value=Decimal("50000.00"),
            cgst=ZERO,
            sgst=ZERO,
            total_amount=Decimal("50000.00"),
        )
        pending = verify(draft)
        self.assertEqual(pending.safe_end_state, SafeEndState.NEEDS_REVIEW)
        self.assertIn("REVERSE_CHARGE_CHECK", {e.code for e in pending.exceptions})
        self.assertFalse(pending.posted_to_ledger)

        no_rcm = verify(
            draft.model_copy(
                update={
                    "founder_approved": True,
                    "rcm_choice": ReverseChargeKind.NONE,
                }
            )
        )
        self._check_booked(no_rcm)
        self.assertFalse(no_rcm.is_rcm)
        self.assertEqual(no_rcm.rcm_kind, ReverseChargeKind.NONE)
        self.assertEqual(no_rcm.eligible_goods_itc, ZERO)
        self.assertEqual(no_rcm.eligible_services_itc, ZERO)

    def test_12_company_lawyer_firm_is_not_rcm(self) -> None:
        res = verify(
            base_draft(
                bill_id="Vakil-1",
                vendor_name="Vakil Services Private Limited",
                vendor_gstin="",
                hsn_or_sac="998211",
                taxable_value=Decimal("50000.00"),
                cgst=ZERO,
                sgst=ZERO,
                total_amount=Decimal("50000.00"),
            )
        )
        self.assertFalse(res.is_rcm)
        self.assertEqual(res.rcm_kind, ReverseChargeKind.NONE)

    def test_13_lawyer_charging_gst_is_normal_forward_bill(self) -> None:
        res = verify(
            base_draft(
                bill_id="LEGAL-GST",
                vendor_name="Adv. R. Mehta",
                vendor_gstin=mk("27"),
                hsn_or_sac="998211",
                taxable_value=Decimal("50000.00"),
                cgst=Decimal("4500.00"),
                sgst=Decimal("4500.00"),
                total_amount=Decimal("59000.00"),
                founder_approved=True,
            )
        )
        self._check_booked(res)
        self.assertFalse(res.is_rcm)
        self.assertEqual(res.eligible_services_itc, Decimal("9000.00"))

    def test_14_gta_printed_informational_gst_does_not_break_math(self) -> None:
        res = verify(
            base_draft(
                bill_id="GTA-INFO",
                vendor_name="Sharma Roadlines",
                vendor_gstin=mk("27"),
                hsn_or_sac="996791",
                taxable_value=Decimal("20000.00"),
                cgst=Decimal("500.00"),
                sgst=Decimal("500.00"),
                total_amount=Decimal("20000.00"),
                founder_approved=True,
            )
        )
        self._check_booked(res)
        self.assertTrue(res.is_rcm)
        self.assertEqual(res.rcm_kind, ReverseChargeKind.GOODS_TRANSPORT)
        self.assertEqual(res.cgst, Decimal("500.00"))
        self.assertEqual(res.sgst, Decimal("500.00"))
        self.assertEqual(res.eligible_services_itc, Decimal("1000.00"))
        self.assertNotIn(
            "BILL_ARITHMETIC_MISMATCH", {e.code for e in res.exceptions}
        )

    def test_15_reverse_charge_printed_other_kind_and_unknown_rate(self) -> None:
        draft = base_draft(
            bill_id="OTHER-RCM",
            vendor_name="Farm Co-op",
            vendor_gstin="",
            hsn_or_sac="",
            taxable_value=Decimal("1000.00"),
            cgst=ZERO,
            sgst=ZERO,
            total_amount=Decimal("1000.00"),
            reverse_charge_printed=True,
            founder_approved=True,
        )
        missing = verify(draft)
        self.assertEqual(missing.safe_end_state, SafeEndState.NEEDS_REVIEW)
        self.assertIn("RCM_RATE_UNKNOWN", {e.code for e in missing.exceptions})
        self.assertEqual(missing.rcm_kind, ReverseChargeKind.OTHER)
        self.assertFalse(missing.posted_to_ledger)

        with_gst = verify(
            draft.model_copy(
                update={"cgst": Decimal("25.00"), "sgst": Decimal("25.00")}
            )
        )
        self._check_booked(with_gst)
        self.assertTrue(with_gst.is_rcm)
        self.assertEqual(with_gst.rcm_kind, ReverseChargeKind.OTHER)
        self.assertEqual(with_gst.cgst, Decimal("25.00"))
        self.assertEqual(with_gst.sgst, Decimal("25.00"))
        self.assertEqual(with_gst.eligible_services_itc, Decimal("50.00"))

    def test_16_professional_bucket_needs_lawyer_answer(self) -> None:
        draft = base_draft(
            bill_id="PRO-1",
            vendor_name="R. Shah & Associates",
            vendor_gstin="",
            hsn_or_sac="6109",
            taxable_value=Decimal("10000.00"),
            cgst=ZERO,
            sgst=ZERO,
            total_amount=Decimal("10000.00"),
            expense_bucket_hint="professional_or_agency_fees",
            founder_approved=True,
        )
        pending = verify(draft)
        self.assertEqual(pending.safe_end_state, SafeEndState.NEEDS_REVIEW)
        self.assertIn(
            "REVERSE_CHARGE_ANSWER_NEEDED",
            {e.code for e in pending.exceptions},
        )
        self.assertFalse(pending.posted_to_ledger)
        self.assertEqual(pending.rcm_cgst_payable, ZERO)
        self.assertEqual(pending.rcm_sgst_payable, ZERO)

        none = verify(draft.model_copy(update={"rcm_choice": ReverseChargeKind.NONE}))
        self._check_booked(none)
        self.assertFalse(none.is_rcm)
        self.assertEqual(none.eligible_services_itc, ZERO)

        legal = verify(
            draft.model_copy(update={"rcm_choice": ReverseChargeKind.LEGAL})
        )
        self._check_booked(legal)
        self.assertTrue(legal.is_rcm)
        self.assertEqual(legal.rcm_kind, ReverseChargeKind.LEGAL)
        self.assertEqual(legal.cgst, Decimal("900.00"))
        self.assertEqual(legal.sgst, Decimal("900.00"))

    def test_17_future_invoice_date_hard_blocks(self) -> None:
        res = verify(
            base_draft(
                bill_id="FUTURE-1",
                invoice_date=date(2027, 12, 5),
                founder_approved=True,
            )
        )
        self.assertEqual(res.safe_end_state, SafeEndState.HARD_INTEGRITY_BLOCK)
        self.assertFalse(res.posted_to_ledger)
        self.assertIn("FUTURE_INVOICE_DATE", {e.code for e in res.exceptions})

    def test_18_time_barred_bill_blocks_credit_and_books_as_expense(self) -> None:
        draft = base_draft(
            bill_id="OLD-1",
            invoice_date=date(2021, 8, 10),
        )
        pending = verify(draft)
        self.assertEqual(pending.safe_end_state, SafeEndState.NEEDS_REVIEW)
        self.assertIn("ITC_TIME_BARRED", {e.code for e in pending.exceptions})
        self.assertEqual(pending.itc_claim_deadline, date(2022, 11, 30))
        self.assertEqual(pending.blocked_itc, Decimal("50.00"))
        self.assertEqual(pending.eligible_goods_itc, ZERO)

        approved = verify(draft.model_copy(update={"founder_approved": True}))
        self._check_booked(approved)
        self.assertEqual(approved.itc_claim_deadline, date(2022, 11, 30))
        self.assertEqual(approved.blocked_itc, Decimal("50.00"))
        self.assertEqual(approved.eligible_goods_itc, ZERO)
        self.assertEqual(approved.itc_block_reason, "time_barred")
        self.assertEqual(
            _net(approved, "Inventory_Purchases_Expense"), Decimal("1050.00")
        )

    def test_19_received_on_keeps_credit_alive_years_later(self) -> None:
        draft = base_draft(
            bill_id="RECV-1",
            received_on=date(2026, 12, 10),
        )
        res = verify(draft, today=date(2029, 1, 1))
        self._check_booked(res)
        self.assertEqual(res.eligible_goods_itc, Decimal("50.00"))
        self.assertNotIn("ITC_TIME_BARRED", {e.code for e in res.exceptions})

    def test_20_itc_deadline_boundary(self) -> None:
        allowed = verify(
            base_draft(
                bill_id="DEADLINE-OK",
                invoice_date=date(2025, 6, 1),
                received_on=date(2026, 11, 30),
            )
        )
        self._check_booked(allowed)
        self.assertEqual(allowed.eligible_goods_itc, Decimal("50.00"))
        self.assertEqual(allowed.itc_claim_deadline, date(2026, 11, 30))

        late = verify(
            base_draft(
                bill_id="DEADLINE-LATE",
                invoice_date=date(2025, 6, 1),
                received_on=date(2026, 12, 1),
            )
        )
        self.assertEqual(late.safe_end_state, SafeEndState.NEEDS_REVIEW)
        self.assertIn("ITC_TIME_BARRED", {e.code for e in late.exceptions})
        self.assertEqual(late.eligible_goods_itc, ZERO)
        self.assertEqual(late.blocked_itc, Decimal("50.00"))

    def test_21_beverages_vendor_founder_category_wins_but_blocked_sac_stays_blocked(self) -> None:
        draft = base_draft(
            bill_id="COCOA-1",
            vendor_name="Kerala Beverages LLP",
            hsn_or_sac="1805",
            category_hint=ExpenseCategory.INVENTORY_GOODS,
        )
        pending = verify(draft)
        self.assertEqual(pending.safe_end_state, SafeEndState.NEEDS_REVIEW)
        self.assertTrue(pending.sec_17_5_blocked)
        self.assertEqual(pending.eligible_goods_itc, ZERO)

        approved = verify(draft.model_copy(update={"founder_approved": True}))
        self._check_booked(approved)
        self.assertFalse(approved.sec_17_5_blocked)
        self.assertEqual(approved.category, ExpenseCategory.INVENTORY_GOODS)
        self.assertEqual(approved.eligible_goods_itc, Decimal("50.00"))
        self.assertIn(
            "You marked this as a business cost. GST on food, drinks or personal use cannot be claimed.",
            approved.warnings,
        )

        blocked_sac = verify(
            base_draft(
                bill_id="COCOA-2",
                vendor_name="Kerala Beverages LLP",
                hsn_or_sac="996331",
                founder_category=ExpenseCategory.INVENTORY_GOODS,
                founder_approved=True,
            )
        )
        self.assertTrue(blocked_sac.sec_17_5_blocked)
        self.assertEqual(blocked_sac.eligible_goods_itc, ZERO)
        self.assertEqual(blocked_sac.eligible_services_itc, ZERO)

    def test_28_courier_bill_that_names_food_parcels_stays_a_courier_bill(self) -> None:
        def category(vendor: str, *, hsn: str = "") -> tuple[ExpenseCategory, bool]:
            result = verify_and_book_purchase_bill(
                PurchaseBillDraft(
                    bill_id="C-1",
                    vendor_name=vendor,
                    description="Courier charges for food parcels",
                    hsn_or_sac=hsn,
                    invoice_no="C/1",
                    invoice_date=date(2026, 12, 5),
                    taxable_value=Decimal("1000.00"),
                    total_amount=Decimal("1000.00"),
                )
            )
            return result.category, result.sec_17_5_blocked

        self.assertEqual(category("Delhivery Limited"), (ExpenseCategory.LOGISTICS_SERVICE, False))
        self.assertEqual(
            category("Fast Movers", hsn="996511"), (ExpenseCategory.LOGISTICS_SERVICE, False)
        )
        self.assertEqual(category("Zomato Logistics"), (ExpenseCategory.BLOCKED_SEC_17_5, True))
        self.assertEqual(category("Annapurna Caterers"), (ExpenseCategory.BLOCKED_SEC_17_5, True))

    def test_22_landlord_with_is_rcm_hint_stays_domestic_rent(self) -> None:
        res = verify(
            base_draft(
                bill_id="RENT-HINT",
                vendor_name="Suresh Patil (landlord)",
                vendor_gstin="",
                hsn_or_sac="997212",
                taxable_value=Decimal("60000.00"),
                cgst=ZERO,
                sgst=ZERO,
                total_amount=Decimal("60000.00"),
                is_rcm_hint=True,
                founder_approved=True,
            )
        )
        self._check_booked(res)
        self.assertEqual(res.rcm_kind, ReverseChargeKind.COMMERCIAL_RENT)
        self.assertNotEqual(res.rcm_kind, ReverseChargeKind.IMPORT_OF_SERVICES)
        self.assertEqual(res.cgst, Decimal("5400.00"))
        self.assertEqual(res.sgst, Decimal("5400.00"))

    def test_26_legacy_saved_draft_json_without_new_fields_loads(self) -> None:
        legacy = {
            "bill_id": "LEGACY-1",
            "source": "text_paste",
            "vendor_name": "Test Vendor Pvt Ltd",
            "vendor_gstin": mk("27"),
            "invoice_no": "TV/26-27/101",
            "invoice_date": "2026-12-05",
            "hsn_or_sac": "6109",
            "taxable_value": "1000.00",
            "cgst": "25.00",
            "sgst": "25.00",
            "igst": "0.00",
            "total_amount": "1050.00",
            "confidence": "0.98",
        }
        draft = PurchaseBillDraft.model_validate_json(json.dumps(legacy))
        self.assertEqual(draft.round_off, ZERO)
        self.assertEqual(draft.other_charges, ZERO)
        self.assertIsNone(draft.founder_category)
        self.assertTrue(draft.claim_credit)
        res = verify(draft)
        self._check_booked(res)
        self.assertEqual(res.eligible_goods_itc, Decimal("50.00"))
        self.assertEqual(res.rcm_kind, ReverseChargeKind.NONE)

        legacy_result = PurchaseBillResult.model_validate(
            {
                "bill_id": "LEGACY-1",
                "safe_end_state": "auto_verified",
                "posted_to_ledger": True,
                "founder_approved": False,
                "source": "text_paste",
                "filename": "",
                "extractor_mode": "deterministic_text",
                "confidence": "0.98",
                "vendor_name": "Test Vendor Pvt Ltd",
                "vendor_gstin": mk("27"),
                "vendor_gstin_valid": True,
                "invoice_no": "TV/26-27/101",
                "category": "inventory_goods",
            }
        )
        self.assertEqual(legacy_result.rcm_kind, ReverseChargeKind.NONE)


class TestShipBillsExtraEdges(unittest.TestCase):
    def test_itc_claim_deadline_examples(self) -> None:
        self.assertEqual(itc_claim_deadline(date(2021, 8, 10)), date(2022, 11, 30))
        self.assertEqual(itc_claim_deadline(date(2026, 12, 5)), date(2027, 11, 30))
        self.assertEqual(itc_claim_deadline(date(2027, 3, 31)), date(2027, 11, 30))
        self.assertEqual(itc_claim_deadline(date(2027, 4, 1)), date(2028, 11, 30))

    def test_detect_reverse_charge_table_and_boundaries(self) -> None:
        legal = detect_reverse_charge(
            vendor_name="Adv. R. Mehta",
            description="",
            sac="998211",
            vendor_registered=False,
            gst_charged=ZERO,
            invoice_date=date(2026, 12, 5),
            reverse_charge_printed=None,
        )
        self.assertIsNotNone(legal)
        assert legal is not None
        self.assertEqual(legal.kind, ReverseChargeKind.LEGAL)
        self.assertFalse(legal.needs_answer)
        self.assertIn("lawyer's fee without GST", legal.question)

        company = detect_reverse_charge(
            vendor_name="Vakil Services Private Limited",
            description="Advocate",
            sac="998211",
            vendor_registered=False,
            gst_charged=ZERO,
            invoice_date=date(2026, 12, 5),
            reverse_charge_printed=None,
        )
        self.assertIsNone(company)

        courier = detect_reverse_charge(
            vendor_name="Roadlines Express",
            description="transporter",
            sac="996812",
            vendor_registered=True,
            gst_charged=ZERO,
            invoice_date=date(2026, 12, 5),
            reverse_charge_printed=None,
        )
        self.assertIsNone(courier)

        rent_early = detect_reverse_charge(
            vendor_name="Suresh Patil (landlord)",
            description="warehouse rent",
            sac="997212",
            vendor_registered=False,
            gst_charged=ZERO,
            invoice_date=date(2024, 10, 9),
            reverse_charge_printed=None,
        )
        self.assertIsNone(rent_early)

        rent_ok = detect_reverse_charge(
            vendor_name="Suresh Patil (landlord)",
            description="warehouse rent",
            sac="",
            vendor_registered=False,
            gst_charged=ZERO,
            invoice_date=date(2024, 10, 10),
            reverse_charge_printed=None,
        )
        self.assertIsNotNone(rent_ok)
        assert rent_ok is not None
        self.assertEqual(rent_ok.kind, ReverseChargeKind.COMMERCIAL_RENT)

        home_early = detect_reverse_charge(
            vendor_name="Landlord",
            description="residential flat rent",
            sac="",
            vendor_registered=False,
            gst_charged=ZERO,
            invoice_date=date(2022, 7, 17),
            reverse_charge_printed=None,
        )
        self.assertIsNone(home_early)
        home_ok = detect_reverse_charge(
            vendor_name="Landlord",
            description="residential flat rent",
            sac="",
            vendor_registered=False,
            gst_charged=ZERO,
            invoice_date=date(2022, 7, 18),
            reverse_charge_printed=None,
        )
        self.assertIsNotNone(home_ok)
        assert home_ok is not None
        self.assertEqual(home_ok.kind, ReverseChargeKind.RESIDENTIAL_RENT)

        security_early = detect_reverse_charge(
            vendor_name="Guard Services",
            description="security guards",
            sac="",
            vendor_registered=False,
            gst_charged=ZERO,
            invoice_date=date(2018, 12, 31),
            reverse_charge_printed=None,
        )
        self.assertIsNone(security_early)
        sponsorship = detect_reverse_charge(
            vendor_name="Event Partners",
            description="sponsorship fee",
            sac="",
            vendor_registered=False,
            gst_charged=ZERO,
            invoice_date=date(2018, 12, 31),
            reverse_charge_printed=None,
        )
        self.assertIsNotNone(sponsorship)
        assert sponsorship is not None
        self.assertEqual(sponsorship.kind, ReverseChargeKind.SPONSORSHIP)
        director = detect_reverse_charge(
            vendor_name="R. Director",
            description="director's fees",
            sac="",
            vendor_registered=False,
            gst_charged=ZERO,
            invoice_date=date(2026, 12, 5),
            reverse_charge_printed=None,
        )
        self.assertIsNotNone(director)
        assert director is not None
        self.assertEqual(director.kind, ReverseChargeKind.DIRECTOR)

        printed = detect_reverse_charge(
            vendor_name="Farm Co-op",
            description="",
            sac="",
            vendor_registered=False,
            gst_charged=ZERO,
            invoice_date=date(2026, 12, 5),
            reverse_charge_printed=True,
        )
        self.assertIsNotNone(printed)
        assert printed is not None
        self.assertEqual(printed.kind, ReverseChargeKind.OTHER)

        professional = detect_reverse_charge(
            vendor_name="R. Shah & Associates",
            description="",
            sac="",
            vendor_registered=False,
            gst_charged=ZERO,
            invoice_date=date(2026, 12, 5),
            reverse_charge_printed=None,
            expense_bucket_hint="professional_or_agency_fees",
        )
        self.assertIsNotNone(professional)
        assert professional is not None
        self.assertEqual(professional.kind, ReverseChargeKind.LEGAL)
        self.assertTrue(professional.needs_answer)
        self.assertIn("Is this bill from a lawyer (advocate)?", professional.question)

        self.assertIsNone(
            detect_reverse_charge(
                vendor_name="Adv. R. Mehta",
                description="",
                sac="998211",
                vendor_registered=False,
                gst_charged=Decimal("0.01"),
                invoice_date=date(2026, 12, 5),
                reverse_charge_printed=None,
            )
        )

    def test_reverse_charge_tax_heads(self) -> None:
        intra = reverse_charge_tax(
            ReverseChargeKind.LEGAL,
            Decimal("50000.00"),
            supplier_state="",
            brand_state="MH",
        )
        self.assertEqual(
            intra,
            type(intra)(
                rate_pct=Decimal("18.00"),
                cgst=Decimal("4500.00"),
                sgst=Decimal("4500.00"),
                igst=ZERO,
            ),
        )
        inter = reverse_charge_tax(
            ReverseChargeKind.GOODS_TRANSPORT,
            Decimal("20000.00"),
            supplier_state="KA",
            brand_state="MH",
        )
        assert inter is not None
        self.assertEqual(inter.rate_pct, Decimal("5.00"))
        self.assertEqual(inter.cgst, ZERO)
        self.assertEqual(inter.sgst, ZERO)
        self.assertEqual(inter.igst, Decimal("1000.00"))
        imp = reverse_charge_tax(
            ReverseChargeKind.IMPORT_OF_SERVICES,
            Decimal("1000.00"),
            supplier_state="MH",
            brand_state="MH",
        )
        assert imp is not None
        self.assertEqual(imp.igst, Decimal("180.00"))
        self.assertEqual(imp.cgst, ZERO)
        self.assertIsNone(
            reverse_charge_tax(
                ReverseChargeKind.OTHER,
                Decimal("1000.00"),
                supplier_state="MH",
                brand_state="MH",
            )
        )
        self.assertIsNone(
            reverse_charge_tax(
                ReverseChargeKind.NONE,
                Decimal("1000.00"),
                supplier_state="MH",
                brand_state="MH",
            )
        )

    def test_edges_claim_credit_invalid_gstin_large_roundoff_both_flags(self) -> None:
        invalid_ok = verify(
            base_draft(
                vendor_gstin="27AABCP3322K1Z9",
                claim_credit=False,
                founder_approved=True,
            )
        )
        self.assertEqual(invalid_ok.safe_end_state, SafeEndState.AUTO_VERIFIED)
        self.assertNotIn(
            "INVALID_VENDOR_GSTIN", {e.code for e in invalid_ok.exceptions}
        )
        self.assertEqual(invalid_ok.itc_block_reason, "founder_choice")
        self.assertEqual(invalid_ok.blocked_itc, Decimal("50.00"))
        _assert_balanced(self, invalid_ok)

        large_unapproved = verify(
            base_draft(total_amount=Decimal("1070.00"), round_off=Decimal("20.00"))
        )
        self.assertEqual(large_unapproved.safe_end_state, SafeEndState.NEEDS_REVIEW)
        self.assertIn("LARGE_ROUND_OFF", {e.code for e in large_unapproved.exceptions})
        large_approved = verify(
            base_draft(
                total_amount=Decimal("1070.00"),
                round_off=Decimal("20.00"),
                founder_approved=True,
            )
        )
        self.assertEqual(large_approved.safe_end_state, SafeEndState.AUTO_VERIFIED)
        self.assertEqual(large_approved.rounding_diff, Decimal("20.00"))
        _assert_balanced(self, large_approved)

        both_unapproved = verify(
            base_draft(reverse_charge_printed=True)
        )
        self.assertEqual(both_unapproved.safe_end_state, SafeEndState.NEEDS_REVIEW)
        self.assertIn(
            "REVERSE_CHARGE_AND_GST_BOTH",
            {e.code for e in both_unapproved.exceptions},
        )
        self.assertFalse(both_unapproved.is_rcm)
        both_approved = verify(
            base_draft(reverse_charge_printed=True, founder_approved=True)
        )
        self.assertEqual(both_approved.safe_end_state, SafeEndState.AUTO_VERIFIED)
        self.assertFalse(both_approved.is_rcm)

        goa_no_credit = verify(
            base_draft(
                vendor_gstin=mk("30"),
                hsn_or_sac="996311",
                taxable_value=Decimal("4000.00"),
                cgst=Decimal("360.00"),
                sgst=Decimal("360.00"),
                total_amount=Decimal("4720.00"),
                claim_credit=False,
                founder_approved=True,
            )
        )
        self.assertEqual(goa_no_credit.safe_end_state, SafeEndState.AUTO_VERIFIED)
        self.assertEqual(goa_no_credit.itc_block_reason, "founder_choice")
        self.assertEqual(goa_no_credit.blocked_itc, Decimal("720.00"))
        _assert_balanced(self, goa_no_credit)

    def test_stored_draft_backfill_and_save_received_on(self) -> None:
        old_json = base_draft(bill_id="DB-LEGACY").model_dump(mode="json")
        backfilled = _stored_draft(json.dumps(old_json), "2026-11-05T10:00:00+00:00")
        self.assertEqual(backfilled.received_on, date(2026, 11, 5))
        bad_updated = _stored_draft(json.dumps(old_json), "not-an-iso")
        self.assertIsNone(bad_updated.received_on)

        with tempfile.TemporaryDirectory() as tmp:
            store = WorkspaceStore(Path(tmp) / "recv.db")
            first = base_draft(bill_id="DB-RECV")
            store.save_purchase_bill(first)
            stored_first = next(
                d for d in store.get_saved_drafts() if d.bill_id == "DB-RECV"
            )
            self.assertIsNotNone(stored_first.received_on)
            kept = store.save_purchase_bill(
                base_draft(
                    bill_id="DB-RECV",
                    invoice_no="TV/26-27/101",
                    received_on=None,
                )
            )
            _ = kept
            stored_after = next(
                d for d in store.get_saved_drafts() if d.bill_id == "DB-RECV"
            )
            self.assertEqual(stored_after.received_on, stored_first.received_on)


class TestShipBillsApiAndInbox(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = WorkspaceStore(Path(self._tmp.name) / "ship_bills.db")
        self.store.update_brand_profile(
            BrandProfileUpdateRequest(
                brand_name="Ship Test Pvt Ltd",
                brand_gstin=BRAND_GSTIN,
                brand_state=BRAND_STATE,
            )
        )
        set_workspace_store(self.store)
        self.client = TestClient(app)

    def tearDown(self) -> None:
        self.set_workspace_store_none()
        self._tmp.cleanup()

    def set_workspace_store_none(self) -> None:
        set_workspace_store(None)

    def _save(self, draft: PurchaseBillDraft, **payload_extra: object) -> tuple[int, dict]:
        body = {"draft": draft.model_dump(mode="json"), **payload_extra}
        resp = self.client.post("/api/v1/workspace/bills/save", json=body)
        return resp.status_code, resp.json()

    def _approve(self, bill_id: str, body: dict) -> tuple[int, dict]:
        resp = self.client.post(
            f"/api/v1/workspace/bills/{bill_id}/approve", json=body
        )
        return resp.status_code, resp.json()

    def test_23_api_fix_total_and_edit_all_new_fields(self) -> None:
        wrong = base_draft(
            bill_id="API-ROUND-1",
            taxable_value=Decimal("1124.19"),
            cgst=Decimal("28.11"),
            sgst=Decimal("28.11"),
            total_amount=Decimal("1190.00"),
        )
        status, body = self._save(wrong)
        self.assertEqual(status, 422)
        self.assertEqual(body["bill"]["safe_end_state"], "hard_integrity_block")
        self.assertIn(
            "BILL_ARITHMETIC_MISMATCH",
            {e["code"] for e in body["bill"]["exceptions"]},
        )

        status, body = self._approve(
            "API-ROUND-1", {"founder_approved": True, "total_amount": "1180.00"}
        )
        self.assertEqual(status, 200)
        self.assertEqual(body["safe_end_state"], "auto_verified")
        self.assertEqual(body["bill"]["rounding_diff"], "-0.41")
        self.assertEqual(body["bill"]["eligible_goods_itc"], "56.22")

        edit_draft = base_draft(bill_id="API-EDIT-1", invoice_no="TV/26-27/102")
        status, _ = self._save(edit_draft)
        self.assertEqual(status, 200)
        status, body = self._approve(
            "API-EDIT-1",
            {
                "founder_approved": True,
                "place_of_supply": "KA",
                "hsn_or_sac": "610910",
                "description": "Cotton tees",
                "other_charges": "10.00",
                "total_amount": "1060.00",
                "founder_category": "inventory_goods",
            },
        )
        self.assertEqual(status, 200, body)
        stored = next(
            d for d in self.store.get_saved_drafts() if d.bill_id == "API-EDIT-1"
        )
        self.assertEqual(stored.place_of_supply, "KA")
        self.assertEqual(stored.hsn_or_sac, "610910")
        self.assertEqual(stored.description, "Cotton tees")
        self.assertEqual(stored.other_charges, Decimal("10.00"))
        self.assertEqual(stored.founder_category, ExpenseCategory.INVENTORY_GOODS)

        usd_draft = base_draft(
            bill_id="API-USD-1",
            invoice_no="USD/1",
            vendor_name="OpenAI",
            vendor_gstin="",
            hsn_or_sac="998314",
            currency="USD",
            usd_amount=Decimal("10.00"),
            fx_rate=Decimal("85.00"),
            taxable_value=Decimal("850.00"),
            cgst=ZERO,
            sgst=ZERO,
            total_amount=Decimal("850.00"),
            founder_approved=True,
        )
        self._save(usd_draft)
        status, body = self._approve(
            "API-USD-1", {"founder_approved": True, "usd_amount": "20.00"}
        )
        self.assertEqual(status, 200, body)
        stored_usd = next(
            d for d in self.store.get_saved_drafts() if d.bill_id == "API-USD-1"
        )
        self.assertEqual(stored_usd.taxable_value, Decimal("1700.00"))
        self.assertEqual(stored_usd.total_amount, Decimal("1700.00"))

    def _gta_draft(self, invoice_no: str = "SR/2627/991") -> PurchaseBillDraft:
        return base_draft(
            bill_id="API-GTA-1",
            vendor_name="Sharma Roadlines",
            vendor_gstin=mk("27"),
            invoice_no=invoice_no,
            hsn_or_sac="996791",
            taxable_value=Decimal("20000.00"),
            cgst=ZERO,
            sgst=ZERO,
            total_amount=Decimal("20000.00"),
            founder_approved=True,
        )

    def test_24_gta_reverse_charge_reaches_gstr3b_once(self) -> None:
        status, body = self._save(self._gta_draft())
        self.assertEqual(status, 200, body)
        resp = self.client.post(
            "/api/v1/filing/prepare/122026",
            json={"as_of_date": "2027-01-05"},
        )
        self.assertIn(resp.status_code, (200, 422))
        data = resp.json()
        self.assertEqual(data["rcm_cgst"], "500.00")
        self.assertEqual(data["rcm_sgst"], "500.00")
        self.assertEqual(data["rcm_igst"], "0.00")
        isup = data["gstr3b_payload"]["sup_details"]["isup_rev"]
        self.assertEqual(isup["camt"], "500.00")
        self.assertEqual(isup["samt"], "500.00")
        self.assertEqual(isup["iamt"], "0.00")

    def test_25_gstr2b_reverse_charge_row_is_not_double_counted(self) -> None:
        status, body = self._save(self._gta_draft())
        self.assertEqual(status, 200, body)
        gstr2b = {
            "data": {
                "gstin": BRAND_GSTIN,
                "rtnprd": "122026",
                "docdata": {
                    "b2b": [
                        {
                            "ctin": mk("27"),
                            "trdnm": "Sharma Roadlines",
                            "inv": [
                                {
                                    "inum": "SR/2627/991",
                                    "dt": "05-12-2026",
                                    "pos": "27",
                                    "rev": "Y",
                                    "itcavl": "Y",
                                    "txval": "20000.00",
                                    "cgst": "500.00",
                                    "sgst": "500.00",
                                    "igst": "0.00",
                                    "val": "21000.00",
                                }
                            ],
                        }
                    ]
                },
            }
        }
        r_2b = self.client.post(
            "/api/v1/workspace/gstr2b/save",
            json={
                "brand_state": BRAND_STATE,
                "brand_gstin": BRAND_GSTIN,
                "gstr2b_json": json.dumps(gstr2b),
                "booking_date": "2026-12-14",
            },
        )
        self.assertEqual(r_2b.status_code, 200, r_2b.text)
        resp = self.client.post(
            "/api/v1/filing/prepare/122026",
            json={"as_of_date": "2027-01-05"},
        )
        self.assertIn(resp.status_code, (200, 422))
        data = resp.json()
        self.assertEqual(data["rcm_cgst"], "500.00")
        self.assertEqual(data["rcm_sgst"], "500.00")
        isup = data["gstr3b_payload"]["sup_details"]["isup_rev"]
        self.assertEqual(isup["camt"], "500.00")
        self.assertEqual(isup["samt"], "500.00")

    def test_27_inbox_titles_problems_choices_and_posting_book(self) -> None:
        goa = base_draft(
            bill_id="INBOX-GOA",
            vendor_name="Goa Beach Hotel",
            vendor_gstin=mk("30"),
            invoice_no="GBH/1",
            hsn_or_sac="996311",
            taxable_value=Decimal("4000.00"),
            cgst=Decimal("360.00"),
            sgst=Decimal("360.00"),
            total_amount=Decimal("4720.00"),
        )
        lawyer = base_draft(
            bill_id="INBOX-LEGAL",
            vendor_name="Adv. R. Mehta",
            vendor_gstin="",
            invoice_no="ARM/1",
            hsn_or_sac="998211",
            taxable_value=Decimal("50000.00"),
            cgst=ZERO,
            sgst=ZERO,
            total_amount=Decimal("50000.00"),
        )
        pro = base_draft(
            bill_id="INBOX-PRO",
            vendor_name="R. Shah & Associates",
            vendor_gstin="",
            invoice_no="RSA/1",
            hsn_or_sac="6109",
            taxable_value=Decimal("10000.00"),
            cgst=ZERO,
            sgst=ZERO,
            total_amount=Decimal("10000.00"),
            expense_bucket_hint="professional_or_agency_fees",
            founder_approved=True,
        )
        old = base_draft(
            bill_id="INBOX-OLD",
            invoice_no="OLD/1",
            invoice_date=date(2021, 8, 10),
        )
        beverages = base_draft(
            bill_id="INBOX-BEV",
            vendor_name="Kerala Beverages LLP",
            invoice_no="KB/1",
            hsn_or_sac="1805",
            category_hint=ExpenseCategory.INVENTORY_GOODS,
        )
        gap_bill = base_draft(
            bill_id="INBOX-GAP",
            invoice_no="GAP/1",
            total_amount=Decimal("1060.00"),
        )
        for draft in (goa, lawyer, pro, old, beverages, gap_bill):
            status, body = self._save(draft)
            self.assertEqual(status, 422, body)

        inbox = self.client.get("/api/v1/founder/inbox").json()
        items = {it["id"]: it for it in inbox["items"] if it["id"].startswith("bill-")}

        goa_item = items["bill-INBOX-GOA"]
        self.assertEqual(
            goa_item["title"], "Save Goa Beach Hotel without GST credit"
        )
        self.assertIn("another state's CGST/SGST", goa_item["plain_reason"])
        self.assertEqual(
            goa_item["action_payload"]["choices"],
            [
                {
                    "label": "Save without GST credit",
                    "body": {"founder_approved": True},
                }
            ],
        )

        legal_item = items["bill-INBOX-LEGAL"]
        self.assertEqual(legal_item["title"], "Who pays the GST on Adv. R. Mehta?")
        self.assertEqual(
            legal_item["action_payload"]["choices"],
            [
                {
                    "label": "Yes, I pay the GST myself",
                    "body": {
                        "founder_approved": True,
                        "rcm_choice": "legal_services",
                    },
                },
                {
                    "label": "No reverse charge on this bill",
                    "body": {"founder_approved": True, "rcm_choice": "none"},
                },
            ],
        )

        pro_item = items["bill-INBOX-PRO"]
        self.assertEqual(
            pro_item["title"], "Who pays the GST on R. Shah & Associates?"
        )
        self.assertEqual(pro_item["action_kind"], "edit_bill")
        self.assertEqual(pro_item["action_label"], "Fix this bill")
        self.assertEqual(
            pro_item["action_payload"]["choices"],
            [
                {
                    "label": "Yes, I pay the GST myself",
                    "body": {
                        "founder_approved": True,
                        "rcm_choice": "legal_services",
                    },
                },
                {
                    "label": "No reverse charge on this bill",
                    "body": {"founder_approved": True, "rcm_choice": "none"},
                },
            ],
        )

        old_item = items["bill-INBOX-OLD"]
        self.assertEqual(old_item["title"], "Save Test Vendor Pvt Ltd without GST credit")
        self.assertEqual(
            old_item["action_payload"]["choices"],
            [
                {
                    "label": "Save without GST credit",
                    "body": {"founder_approved": True},
                }
            ],
        )

        bev_item = items["bill-INBOX-BEV"]
        self.assertEqual(
            bev_item["title"], "Is the Kerala Beverages LLP bill food or personal use?"
        )
        self.assertEqual(bev_item["action_kind"], "acknowledge_blocked")
        self.assertEqual(bev_item["action_label"], "Yes, save without GST credit")
        self.assertEqual(
            bev_item["action_payload"]["choices"],
            [
                {
                    "label": "Yes, save without GST credit",
                    "body": {"founder_approved": True},
                },
                {
                    "label": "This is stock or a business cost",
                    "body": {
                        "founder_approved": True,
                        "founder_category": "inventory_goods",
                    },
                },
            ],
        )

        gap_item = items["bill-INBOX-GAP"]
        self.assertEqual(gap_item["title"], "Amounts do not add up on Test Vendor Pvt Ltd")
        self.assertEqual(gap_item["action_kind"], "edit_bill")
        self.assertEqual(gap_item["action_label"], "Fix this bill")
        self.assertEqual(
            gap_item["action_payload"]["choices"],
            [
                {
                    "label": "The extra ₹10.00 has no GST",
                    "body": {
                        "founder_approved": True,
                        "other_charges": "10.00",
                    },
                }
            ],
        )

        for item in items.values():
            payload = item["action_payload"]
            self.assertIn("bill_fields", payload)
            self.assertIn("problems", payload)
            self.assertIn("choices", payload)
            self.assertIsInstance(payload["bill_fields"], dict)
            self.assertIsInstance(payload["problems"], list)
            texts = [p["text"] for p in payload["problems"]]
            self.assertEqual(len(texts), len(set(texts)))
        self.assertEqual(
            set(items["bill-INBOX-GOA"]["action_payload"]["bill_fields"]),
            {
                "vendor_name",
                "vendor_gstin",
                "invoice_no",
                "invoice_date",
                "place_of_supply",
                "hsn_or_sac",
                "description",
                "currency",
                "usd_amount",
                "fx_rate",
                "taxable_value",
                "cgst",
                "sgst",
                "igst",
                "other_charges",
                "round_off",
                "total_amount",
                "founder_category",
                "rcm_choice",
                "claim_credit",
                "buyer_gstin_on_bill",
            },
        )

        for item_id, item in items.items():
            bill_id = item["action_payload"]["bill_id"]
            for choice in item["action_payload"]["choices"]:
                status, body = self._approve(bill_id, choice["body"])
                self.assertEqual(status, 200, f"{item_id} / {choice}: {body}")
                self.assertEqual(body["safe_end_state"], "auto_verified")


if __name__ == "__main__":
    unittest.main()
