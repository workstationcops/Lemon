"""Unit & API integration tests for F12: Multi-Channel, Quick-Commerce, ISD GSTR-6 & E-Invoicing."""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import date
from decimal import Decimal
from pathlib import Path

from fastapi.testclient import TestClient

from src.api.main import app, set_workspace_store
from src.db.store import WorkspaceStore
from src.engine.multichannel import (
    compute_isd_gstr6_distribution,
    generate_einvoice_irn_preflight,
    load_sample_multichannel_bundle,
    reconcile_multichannel_and_tcs,
    validate_nic_einvoice_v1_1_payload,
)
from src.schema import (
    ChannelOperatingModel,
    EInvoiceLineItem,
    EInvoicePreFlightRequest,
    EInvoiceSupplyCategory,
    ISDRecipientBranch,
    ISDServiceBill,
    ISDDistributionMethod,
    ISDGstr6Request,
    MultiChannelOrderLine,
    MultiChannelReconRequest,
    SafeEndState,
    SalesChannel,
)

ZERO = Decimal("0.00")


class TestF12MultiChannelAndQuickCommerce(unittest.TestCase):
    def test_sample_traps_and_clean_resolution(self) -> None:
        bundle = load_sample_multichannel_bundle()
        mc = dict(bundle["multichannel_default"])

        res = reconcile_multichannel_and_tcs(MultiChannelReconRequest.model_validate(mc))
        self.assertEqual(res.safe_end_state, SafeEndState.NEEDS_REVIEW)
        self.assertEqual(res.lines_processed, 6)
        self.assertEqual(res.net_sales_revenue_inr, Decimal("570000.00"))
        self.assertEqual(res.stock_transfer_value_inr, Decimal("80000.00"))
        self.assertEqual(res.total_statutory_tcs_inr, Decimal("1600.00"))
        self.assertEqual(res.tcs_cgst_inr, Decimal("250.00"))
        self.assertEqual(res.tcs_sgst_inr, Decimal("250.00"))
        self.assertEqual(res.tcs_igst_inr, Decimal("1100.00"))
        self.assertEqual(res.total_reported_tcs_inr, Decimal("2100.00"))
        self.assertEqual(res.tcs_variance_inr, Decimal("500.00"))
        self.assertEqual(res.total_po_short_receipt_inr, Decimal("4200.00"))
        self.assertEqual(res.unregistered_warehouse_states, ("HR",))
        self.assertTrue(res.books_balanced)

        codes = {ex.code for ex in res.exceptions}
        self.assertIn("ECO_TCS_RATE_OR_AMOUNT_MISMATCH", codes)
        self.assertIn("QCOMM_PO_SHORT_RECEIPT_DEDUCTION", codes)
        self.assertIn("UNREGISTERED_WAREHOUSE_STATE_APOB", codes)

        # Verify Dr == Cr on trial balance
        sum_dr = sum((p.dr for p in res.trial_balance), ZERO)
        sum_cr = sum((p.cr for p in res.trial_balance), ZERO)
        self.assertEqual(sum_dr, sum_cr)

        # Now register HR GSTIN, fix Flipkart TCS to 0.5% (Rs 500) + Blinkit PO receipt
        reg = dict(mc["registered_state_gstins"])
        reg["HR"] = "06AABCL1234C1Z8"
        mc["registered_state_gstins"] = reg
        mc["lines"] = [
            {**ln, "reported_tcs_deducted": "500.00", "net_payout_received": "86800.00"}
            if ln["line_id"] == "MC-FLK-02"
            else (
                {**ln, "po_short_receipt_deduction": "0.00", "net_payout_received": "157500.00"}
                if ln["line_id"] == "MC-BLK-03"
                else ln
            )
            for ln in mc["lines"]
        ]
        clean = reconcile_multichannel_and_tcs(MultiChannelReconRequest.model_validate(mc))
        self.assertEqual(clean.safe_end_state, SafeEndState.AUTO_VERIFIED)
        self.assertEqual(clean.tcs_variance_inr, ZERO)
        self.assertEqual(clean.unregistered_warehouse_states, ())
        self.assertTrue(clean.books_balanced)

    def test_settlement_overpay_and_invalid_b2b_gstin_hard_block(self) -> None:
        req = MultiChannelReconRequest(
            registered_state_gstins={"MH": "27AABCL1234C1Z4"},
            lines=[
                MultiChannelOrderLine(
                    line_id="BLK-BAD-GSTIN",
                    channel=SalesChannel.BLINKIT_B2B_PO,
                    operating_model=ChannelOperatingModel.B2B_OUTRIGHT_PO,
                    dispatch_warehouse_state="MH",
                    buyer_state="KA",
                    buyer_gstin="29INVALIDGSTIN1",
                    gross_taxable_value=Decimal("10000.00"),
                    net_gst_amount=Decimal("500.00"),
                    net_payout_received=Decimal("15000.00"),
                    irn_generated=True,
                )
            ],
        )
        res = reconcile_multichannel_and_tcs(req)
        self.assertEqual(res.safe_end_state, SafeEndState.HARD_INTEGRITY_BLOCK)
        codes = {ex.code for ex in res.exceptions}
        self.assertIn("INVALID_OR_MISSING_B2B_BUYER_GSTIN", codes)
        self.assertIn("CHANNEL_SETTLEMENT_OVERPAY_OR_MATH_ERROR", codes)
        self.assertTrue(res.books_balanced)

    def test_reported_tds_194o_asset_posting_and_negative_guard(self) -> None:
        bundle = load_sample_multichannel_bundle()
        mc = dict(bundle["multichannel_default"])
        reg = dict(mc["registered_state_gstins"])
        reg["HR"] = "06AABCL1234C1Z8"
        mc["registered_state_gstins"] = reg
        mc["lines"] = [
            {**ln, "reported_tcs_deducted": "500.00", "net_payout_received": "86800.00"}
            if ln["line_id"] == "MC-FLK-02"
            else (
                {
                    **ln,
                    "po_short_receipt_deduction": "0.00",
                    "reported_tds_194o_deducted": "200.00",
                    "net_payout_received": "157300.00",
                }
                if ln["line_id"] == "MC-BLK-03"
                else ln
            )
            for ln in mc["lines"]
        ]
        res = reconcile_multichannel_and_tcs(MultiChannelReconRequest.model_validate(mc))
        self.assertEqual(res.safe_end_state, SafeEndState.AUTO_VERIFIED)
        self.assertEqual(res.total_reported_tds_194o_inr, Decimal("200.00"))
        self.assertTrue(res.books_balanced)
        tds_postings = [
            p for p in res.trial_balance if p.account == "TDS_194O_Receivable_Asset"
        ]
        self.assertEqual(len(tds_postings), 1)
        self.assertEqual(tds_postings[0].dr, Decimal("200.00"))

        negative_mc = {
            **mc,
            "lines": [
                {
                    **mc["lines"][0],
                    "reported_tds_194o_deducted": "-1.00",
                }
            ],
        }
        neg_res = reconcile_multichannel_and_tcs(
            MultiChannelReconRequest.model_validate(negative_mc)
        )
        self.assertEqual(neg_res.safe_end_state, SafeEndState.HARD_INTEGRITY_BLOCK)
        self.assertIn(
            "NEGATIVE_CHANNEL_LINE_VALUE",
            {ex.code for ex in neg_res.exceptions},
        )


class TestF12ISDGstr6Mandatory(unittest.TestCase):
    def test_rule_39_1_tax_head_conversion_and_exact_paise_split(self) -> None:
        bundle = load_sample_multichannel_bundle()
        res = compute_isd_gstr6_distribution(ISDGstr6Request.model_validate(bundle["isd_default"]))
        self.assertEqual(res.safe_end_state, SafeEndState.AUTO_VERIFIED)
        self.assertTrue(res.allocation_balanced)
        self.assertEqual(res.gstr6_due_date, date(2027, 1, 13))
        self.assertEqual(res.total_eligible_input_itc, Decimal("28000.00"))
        self.assertEqual(res.total_distributed_eligible_itc, Decimal("28000.00"))
        self.assertEqual(res.total_ineligible_input_itc, Decimal("1000.00"))
        self.assertEqual(res.total_distributed_ineligible_itc, Decimal("1000.00"))

        by_state = {a.state_code: a for a in res.branch_allocations}
        # MH (same state as MH ISD): CGST+SGST stays CGST+SGST, IGST stays IGST
        self.assertEqual(by_state["MH"].eligible_cgst, Decimal("4950.00"))
        self.assertEqual(by_state["MH"].eligible_sgst, Decimal("4950.00"))
        self.assertEqual(by_state["MH"].eligible_igst, Decimal("5500.00"))
        self.assertEqual(by_state["MH"].ineligible_cgst, Decimal("275.00"))
        # KA & HR (different states from MH ISD): Rule 39(1)(f) converts CGST+SGST to IGST
        self.assertEqual(by_state["KA"].eligible_cgst, ZERO)
        self.assertEqual(by_state["KA"].eligible_igst, Decimal("8400.00"))
        self.assertEqual(by_state["HR"].eligible_igst, Decimal("4200.00"))

    def test_largest_remainder_equal_paise_split_and_attributable_bill(self) -> None:
        req = ISDGstr6Request(
            isd_gstin="27AABCL1234C2Z3",
            return_period="122026",
            recipient_branches=[
                ISDRecipientBranch(
                    state_code="MH",
                    gstin="27AABCL1234C1Z4",
                    prior_fy_turnover_inr=Decimal("1000000.00"),
                ),
                ISDRecipientBranch(
                    state_code="KA",
                    gstin="29AABCL1234C1Z0",
                    prior_fy_turnover_inr=Decimal("1000000.00"),
                ),
                ISDRecipientBranch(
                    state_code="HR",
                    gstin="06AABCL1234C1Z8",
                    prior_fy_turnover_inr=Decimal("1000000.00"),
                ),
            ],
            service_bills=[
                ISDServiceBill(
                    bill_id="ODD-PAISE",
                    vendor_name="SaaS Agency",
                    vendor_state="DL",
                    igst=Decimal("100.00"),
                ),
                ISDServiceBill(
                    bill_id="KA-ONLY",
                    vendor_name="Bengaluru Studio Shoot",
                    vendor_state="DL",
                    igst=Decimal("500.00"),
                    attributable_branch_gstin="29AABCL1234C1Z0",
                ),
            ],
        )
        res = compute_isd_gstr6_distribution(req)
        self.assertEqual(res.safe_end_state, SafeEndState.AUTO_VERIFIED)
        self.assertTrue(res.allocation_balanced)
        self.assertEqual(res.total_distributed_eligible_itc, Decimal("600.00"))
        by_state = {a.state_code: a for a in res.branch_allocations}
        self.assertEqual(by_state["MH"].eligible_igst, Decimal("33.34"))
        self.assertEqual(by_state["KA"].eligible_igst, Decimal("533.33"))
        self.assertEqual(by_state["HR"].eligible_igst, Decimal("33.33"))

    def test_april_2025_illegal_cross_charge_and_same_isd_gstin_blocked(self) -> None:
        bundle = load_sample_multichannel_bundle()
        bad_cross = ISDGstr6Request.model_validate(
            {
                **bundle["isd_default"],
                "attempted_method": ISDDistributionMethod.REGULAR_CROSS_CHARGE_INVOICE.value,
            }
        )
        res = compute_isd_gstr6_distribution(bad_cross)
        self.assertEqual(res.safe_end_state, SafeEndState.HARD_INTEGRITY_BLOCK)
        self.assertTrue(any(ex.code == "ILLEGAL_THIRD_PARTY_CROSS_CHARGE" for ex in res.exceptions))

        same_gstin = ISDGstr6Request.model_validate(
            {
                **bundle["isd_default"],
                "isd_gstin": "27AABCL1234C1Z4",
            }
        )
        res2 = compute_isd_gstr6_distribution(same_gstin)
        self.assertEqual(res2.safe_end_state, SafeEndState.HARD_INTEGRITY_BLOCK)
        self.assertTrue(any(ex.code == "ISD_GSTIN_SAME_AS_REGULAR_BRANCH" for ex in res2.exceptions))


class TestF12EInvoicingIRN(unittest.TestCase):
    def test_clean_irn_under_5cr_b2c_and_30day_rule(self) -> None:
        bundle = load_sample_multichannel_bundle()
        base = dict(bundle["einvoice_default"])

        res_ok = generate_einvoice_irn_preflight(EInvoicePreFlightRequest.model_validate(base))
        self.assertEqual(res_ok.safe_end_state, SafeEndState.AUTO_VERIFIED)
        self.assertTrue(res_ok.einvoice_mandatory)
        self.assertTrue(res_ok.applicable_for_this_doc)
        self.assertEqual(len(res_ok.irn_preview), 64)
        self.assertEqual(res_ok.fin_year, "2026-27")
        self.assertEqual(
            res_ok.irn_status_label, "Pre-Flight Preview — Upload to NIC IRP"
        )
        self.assertFalse(res_ok.is_live_irp_registered)
        self.assertEqual(res_ok.mode, "preflight_preview_upload_to_nic_irp")
        self.assertFalse(res_ok.used_default_address_placeholders)

        nic_payload = res_ok.nic_schema_payload
        val_dtls = nic_payload["ValDtls"]
        self.assertEqual(val_dtls["TotInvVal"], 157500)
        self.assertIsInstance(val_dtls["TotInvVal"], (int, float))
        self.assertNotIsInstance(val_dtls["TotInvVal"], str)
        self.assertNotIn("Irn", nic_payload)
        self.assertEqual(validate_nic_einvoice_v1_1_payload(nic_payload), [])

        seller = nic_payload["SellerDtls"]
        self.assertEqual(seller["Addr1"], "Bandra Kurla Complex")
        self.assertEqual(seller["Loc"], "Mumbai")
        self.assertEqual(seller["Pin"], 400051)
        self.assertIsInstance(seller["Pin"], int)
        self.assertEqual(seller["Stcd"], "27")

        buyer = nic_payload["BuyerDtls"]
        self.assertEqual(buyer["Addr1"], "MG Road")
        self.assertEqual(buyer["Loc"], "Bengaluru")
        self.assertEqual(buyer["Pin"], 560001)
        self.assertIsInstance(buyer["Pin"], int)
        self.assertEqual(buyer["Pos"], "29")

        item0 = nic_payload["ItemList"][0]
        self.assertEqual(item0["UnitPrice"], 1000)
        self.assertEqual(item0["TotAmt"], 150000)
        self.assertEqual(item0["AssAmt"], 150000)
        self.assertIsInstance(item0["AssAmt"], (int, float))
        self.assertEqual(item0["Discount"], 0)
        self.assertEqual(item0["CesAmt"], 0)
        self.assertEqual(item0["TotItemVal"], 157500)

        # QR preview is explicitly a pre-flight preview, never a live IRN
        qr_preview = json.loads(res_ok.signed_qr_payload_preview)
        self.assertEqual(qr_preview["Status"], "Pre-Flight Preview — Upload to NIC IRP")
        self.assertFalse(qr_preview["IsLiveIrpRegistered"])
        self.assertEqual(qr_preview["IrnPreviewHash"], res_ok.irn_preview)
        self.assertNotIn("Irn", qr_preview)
        self.assertIn("Pre-flight preview only", qr_preview["Note"])
        self.assertTrue(
            res_ok.plain_english_summary.startswith(
                "Pre-Flight Preview — Upload to NIC IRP: "
            )
        )

        # Under Rs 5 Cr everywhere -> not mandatory
        res_small = generate_einvoice_irn_preflight(
            EInvoicePreFlightRequest.model_validate(
                {
                    **base,
                    "current_fy_aato_inr": "35000000.00",
                    "max_prior_fy_aato_since_2017_inr": "45000000.00",
                }
            )
        )
        self.assertEqual(res_small.safe_end_state, SafeEndState.AUTO_VERIFIED)
        self.assertFalse(res_small.einvoice_mandatory)
        self.assertEqual(res_small.mode, "not_mandatory_under_5cr")

        # B2C rejected from E-Invoice IRP
        res_b2c = generate_einvoice_irn_preflight(
            EInvoicePreFlightRequest.model_validate(
                {**base, "is_b2c": True, "supply_category": EInvoiceSupplyCategory.B2C.value}
            )
        )
        self.assertEqual(res_b2c.safe_end_state, SafeEndState.NEEDS_REVIEW)
        self.assertTrue(any(ex.code == "EINVOICE_NOT_APPLICABLE_B2C" for ex in res_b2c.exceptions))

        # >= Rs 10 Cr & > 30 days -> HARD_INTEGRITY_BLOCK
        res_30d = generate_einvoice_irn_preflight(
            EInvoicePreFlightRequest.model_validate(
                {**base, "current_fy_aato_inr": "110000000.00", "doc_date": "2026-10-20"}
            )
        )
        self.assertEqual(res_30d.safe_end_state, SafeEndState.HARD_INTEGRITY_BLOCK)
        self.assertTrue(
            any(ex.code == "EINVOICE_30DAY_IRP_WINDOW_EXPIRED" for ex in res_30d.exceptions)
        )

        # Rs 6.5 Cr & > 30 days -> NEEDS_REVIEW warning
        res_warn = generate_einvoice_irn_preflight(
            EInvoicePreFlightRequest.model_validate({**base, "doc_date": "2026-10-20"})
        )
        self.assertEqual(res_warn.safe_end_state, SafeEndState.NEEDS_REVIEW)
        self.assertTrue(
            any(ex.code == "EINVOICE_AGED_OVER_30_DAYS_WARNING" for ex in res_warn.exceptions)
        )

        # 4-digit HSN & leading-zero doc_no hard blocks
        bad_hsn = generate_einvoice_irn_preflight(
            EInvoicePreFlightRequest(
                buyer_name="Blinkit",
                buyer_gstin="29AABCB9012M1ZH",
                buyer_state="KA",
                doc_no="0INV1234",
                items=[
                    EInvoiceLineItem(
                        description="Tee",
                        hsn_code="6109",
                        quantity=Decimal("10"),
                        taxable_value=Decimal("10000.00"),
                        igst=Decimal("500.00"),
                    )
                ],
            )
        )
        self.assertEqual(bad_hsn.safe_end_state, SafeEndState.HARD_INTEGRITY_BLOCK)
        bad_codes = {ex.code for ex in bad_hsn.exceptions}
        self.assertIn("INVALID_EINVOICE_DOC_NO", bad_codes)
        self.assertIn("EINVOICE_HSN_INVALID_6DIGIT", bad_codes)

    def test_nic_v1_1_default_placeholders_and_invalid_address_guards(self) -> None:
        bundle = load_sample_multichannel_bundle()
        base = dict(bundle["einvoice_default"])
        no_addr = {
            k: v
            for k, v in base.items()
            if k
            not in {
                "supplier_addr1",
                "supplier_loc",
                "supplier_pin",
                "buyer_addr1",
                "buyer_loc",
                "buyer_pin",
            }
        }
        res = generate_einvoice_irn_preflight(EInvoicePreFlightRequest.model_validate(no_addr))
        self.assertEqual(res.safe_end_state, SafeEndState.AUTO_VERIFIED)
        self.assertTrue(res.used_default_address_placeholders)
        self.assertEqual(res.irn_status_label, "Pre-Flight Preview — Upload to NIC IRP")
        self.assertFalse(res.is_live_irp_registered)
        self.assertEqual(res.nic_schema_payload["SellerDtls"]["Pin"], 400051)
        self.assertEqual(res.nic_schema_payload["BuyerDtls"]["Pin"], 560001)
        self.assertEqual(validate_nic_einvoice_v1_1_payload(res.nic_schema_payload), [])

        bad_pin = generate_einvoice_irn_preflight(
            EInvoicePreFlightRequest.model_validate({**base, "supplier_pin": "12345"})
        )
        self.assertEqual(bad_pin.safe_end_state, SafeEndState.HARD_INTEGRITY_BLOCK)
        self.assertIn(
            "INVALID_EINVOICE_PIN_CODE", {ex.code for ex in bad_pin.exceptions}
        )
        self.assertEqual(bad_pin.irn_status_label, "Blocked")

        bad_loc = generate_einvoice_irn_preflight(
            EInvoicePreFlightRequest.model_validate({**base, "buyer_loc": "KA"})
        )
        self.assertEqual(bad_loc.safe_end_state, SafeEndState.HARD_INTEGRITY_BLOCK)
        self.assertIn(
            "INVALID_EINVOICE_ADDRESS", {ex.code for ex in bad_loc.exceptions}
        )

    def test_nic_v1_1_stock_transfer_export_suptyp_discount_cess_and_tamper(self) -> None:
        bundle = load_sample_multichannel_bundle()
        base = dict(bundle["einvoice_default"])

        # Stock transfer must map to official SupTyp "B2B", never "STF"
        stf = generate_einvoice_irn_preflight(
            EInvoicePreFlightRequest.model_validate(
                {
                    **base,
                    "supply_category": EInvoiceSupplyCategory.STOCK_TRANSFER.value,
                    "buyer_gstin": "29AABCL1234C1Z0",
                    "buyer_state": "KA",
                }
            )
        )
        self.assertEqual(stf.safe_end_state, SafeEndState.AUTO_VERIFIED)
        self.assertEqual(stf.nic_schema_payload["TranDtls"]["SupTyp"], "B2B")
        self.assertEqual(validate_nic_einvoice_v1_1_payload(stf.nic_schema_payload), [])

        # Export under LUT gets EXPWOP & foreign buyer placeholder address
        exp_lut_data = {
            **base,
            "supply_category": EInvoiceSupplyCategory.EXPORT_LUT.value,
            "buyer_name": "Global Retail LLC",
            "buyer_gstin": "",
            "reverse_charge": True,
            "items": [{**base["items"][0], "igst": "0.00"}],
        }
        for key in ("buyer_addr1", "buyer_loc", "buyer_pin"):
            exp_lut_data.pop(key, None)
        exp_lut = generate_einvoice_irn_preflight(
            EInvoicePreFlightRequest.model_validate(exp_lut_data)
        )
        self.assertEqual(exp_lut.safe_end_state, SafeEndState.AUTO_VERIFIED)
        self.assertTrue(exp_lut.used_default_address_placeholders)
        self.assertEqual(exp_lut.nic_schema_payload["TranDtls"]["SupTyp"], "EXPWOP")
        self.assertEqual(exp_lut.nic_schema_payload["TranDtls"]["RegRev"], "Y")
        buyer_dtls = exp_lut.nic_schema_payload["BuyerDtls"]
        self.assertEqual(buyer_dtls["Addr1"], "Foreign Buyer Address")
        self.assertEqual(buyer_dtls["Loc"], "Foreign")
        self.assertEqual(buyer_dtls["Pin"], 999999)

        exp_wp = generate_einvoice_irn_preflight(
            EInvoicePreFlightRequest.model_validate(
                {
                    **base,
                    "supply_category": EInvoiceSupplyCategory.EXPORT_WITH_TAX.value,
                    "buyer_name": "Global Retail DM LLC",
                    "buyer_gstin": "",
                }
            )
        )
        self.assertEqual(exp_wp.safe_end_state, SafeEndState.AUTO_VERIFIED)
        self.assertEqual(exp_wp.nic_schema_payload["TranDtls"]["SupTyp"], "EXPWP")

        # UnitPrice mismatch > Rs 1 hard blocks
        bad_unit = generate_einvoice_irn_preflight(
            EInvoicePreFlightRequest.model_validate(
                {
                    **base,
                    "items": [{**base["items"][0], "unit_price": "100.00"}],
                }
            )
        )
        self.assertEqual(bad_unit.safe_end_state, SafeEndState.HARD_INTEGRITY_BLOCK)
        self.assertIn(
            "EINVOICE_UNIT_PRICE_TOTAL_MISMATCH",
            {ex.code for ex in bad_unit.exceptions},
        )

        # Discount & cess flow through as exact numeric NIC v1.1 fields
        disc_cess = generate_einvoice_irn_preflight(
            EInvoicePreFlightRequest.model_validate(
                {
                    **base,
                    "items": [
                        {
                            **base["items"][0],
                            "quantity": "1",
                            "unit_price": "150500.00",
                            "discount": "500.00",
                            "cess_rate_pct": "12.00",
                            "cess_amt": "100.00",
                        }
                    ],
                }
            )
        )
        self.assertEqual(disc_cess.safe_end_state, SafeEndState.AUTO_VERIFIED)
        payload = disc_cess.nic_schema_payload
        self.assertEqual(validate_nic_einvoice_v1_1_payload(payload), [])
        self.assertEqual(payload["ItemList"][0]["TotAmt"], 150500)
        self.assertEqual(payload["ItemList"][0]["AssAmt"], 150000)
        self.assertEqual(payload["ItemList"][0]["Discount"], 500)
        self.assertEqual(payload["ItemList"][0]["CesRt"], 12)
        self.assertEqual(payload["ItemList"][0]["CesAmt"], 100)
        self.assertEqual(payload["ValDtls"]["Discount"], 500)
        self.assertEqual(payload["ValDtls"]["CesVal"], 100)
        self.assertEqual(payload["ValDtls"]["TotInvVal"], 157600)

        # Tampered payload fails official NIC v1.1 validator
        tampered = json.loads(json.dumps(payload))
        tampered["Irn"] = "FAKE"
        tampered["TranDtls"]["SupTyp"] = "STF"
        tampered["SellerDtls"]["Pin"] = "400051"
        tampered["ValDtls"]["TotInvVal"] = 157601
        errs = " | ".join(validate_nic_einvoice_v1_1_payload(tampered))
        self.assertIn("'Irn'", errs)
        self.assertIn("SupTyp", errs)
        self.assertIn("Pin must be an integer", errs)
        self.assertIn("TotInvVal must equal", errs)


class TestF12RestApiAndCockpitUI(unittest.TestCase):
    def test_f12_api_roundtrip_audit_and_ui_policy_isolation(self) -> None:
        b = load_sample_multichannel_bundle()
        mc = dict(b["multichannel_default"])
        reg = dict(mc["registered_state_gstins"])
        reg["HR"] = "06AABCL1234C1Z8"
        mc["registered_state_gstins"] = reg
        mc["lines"] = [
            {**ln, "reported_tcs_deducted": "500.00", "net_payout_received": "86800.00"}
            if ln["line_id"] == "MC-FLK-02"
            else (
                {**ln, "po_short_receipt_deduction": "0.00", "net_payout_received": "157500.00"}
                if ln["line_id"] == "MC-BLK-03"
                else ln
            )
            for ln in mc["lines"]
        ]

        with tempfile.TemporaryDirectory() as tmp:
            store = WorkspaceStore(Path(tmp) / "lemon_f12_test.db")
            set_workspace_store(store)
            try:
                client = TestClient(app)
                r_home = client.get("/")
                r_sample = client.get("/api/v1/multichannel/sample-bundle")
                r_recon = client.post("/api/v1/multichannel/reconcile", json=mc)
                r_isd = client.post("/api/v1/multichannel/isd-gstr6", json=b["isd_default"])
                r_einv = client.post("/api/v1/multichannel/einvoice-irn", json=b["einvoice_default"])
                r_bad_isd = client.post(
                    "/api/v1/multichannel/isd-gstr6",
                    json={
                        **b["isd_default"],
                        "attempted_method": "regular_cross_charge_invoice",
                    },
                )
                ws = store.get_workspace_state()
            finally:
                set_workspace_store(None)

        self.assertEqual(r_home.status_code, 200)
        self.assertIn('id="root"', r_home.text)
        shopify_tsx = (
            Path(__file__).resolve().parents[1]
            / "frontend"
            / "src"
            / "features"
            / "setup"
            / "ShopifyConnectSection.tsx"
        )
        self.assertTrue(shopify_tsx.exists())
        self.assertNotIn("razorpay", shopify_tsx.read_text(encoding="utf-8").lower())

        self.assertEqual(r_sample.status_code, 200)
        self.assertEqual(r_recon.status_code, 200)
        self.assertEqual(r_isd.status_code, 200)
        self.assertEqual(r_einv.status_code, 200)
        self.assertEqual(r_bad_isd.status_code, 422)

        actions = {ev.action for ev in ws.audit_events}
        self.assertIn("multichannel_recon_verified", actions)
        self.assertIn("isd_gstr6_computed", actions)
        self.assertIn("einvoice_irn_preflight_ok", actions)


if __name__ == "__main__":
    unittest.main()
