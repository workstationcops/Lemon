"""Sprint Ship-Sales-Rules acceptance tests.

Exact-Decimal rules for 3%/0.25%/1.5% slabs, nil-rated 0% goods, one outward line
per (rate, HSN), per-rate credit notes, exports, invoice numbers, plain-English
reasons, return-impact classification, and one-document-one-entry GSTR-1 output.
"""

from __future__ import annotations

import tempfile
import unittest

from fastapi.testclient import TestClient
from pydantic import ValidationError
from datetime import date
from decimal import Decimal
from pathlib import Path

from src.api.main import app, set_workspace_store
from src.api.routers.filing import _compile_period_filing_context
from src.db.store import WorkspaceStore
from src.engine.gsp_bridge import prepare_gsp_filing_bundle
from src.engine.reconcile_sales import (
    VALID_GST_RATE_SLABS,
    affects_gst_return,
    nearest_gst_slab,
    product_key,
    reconcile_d2c_sales,
    sanitize_gst_invoice_number,
)
from src.export.gstn_gstr1 import validate_gstn_gstr1_payload
from src.ingest.razorpay_csv import read_razorpay_settlements
from src.ingest.shiprocket_csv import read_shiprocket_shipments
from src.ingest.shopify_csv import read_shopify_orders
from src.schema import (
    CompanyCreateRequest,
    CreditNoteTaxLine,
    EntityType,
    GSPAuthMode,
    GSPFilingPrepareRequest,
    GSPOutwardSupplyLine,
    SafeEndState,
    SKUHsnOverrideRecord,
    UnifiedFilingPrepareRequest,
)
from tests.ship_builders import (
    payment,
    razorpay_csv,
    shipment,
    shiprocket_csv,
    shopify_csv,
    shopify_order,
)

ZERO = Decimal("0.00")
SELLER_GSTIN = "27AABCL1234C1Z4"
BUYER_GSTIN_MH = "27AABCP3322K1ZI"
BUYER_GSTIN_KA = "29AABCK7788M1ZL"
RECON_DATE = date(2026, 12, 31)


def _override(
    sku: str,
    hsn: str,
    custom_rate: str | None = None,
) -> SKUHsnOverrideRecord:
    return SKUHsnOverrideRecord(
        override_id=f"ovr-{sku}",
        company_id="default",
        sku=sku,
        hsn_code=hsn,
        custom_gst_rate=Decimal(custom_rate) if custom_rate is not None else None,
    )


def _reconcile(
    *,
    rows: list[dict[str, str]],
    ship_rows: list[dict[str, str]] | None = None,
    rzp_rows: list[dict[str, str]] | None = None,
    overrides: dict[str, SKUHsnOverrideRecord] | None = None,
    seller_state: str = "MH",
    **order_updates: object,
):
    orders = read_shopify_orders(shopify_csv(rows))
    if order_updates:
        orders = [o.model_copy(update=order_updates) for o in orders]
    shipments = (
        read_shiprocket_shipments(shiprocket_csv(ship_rows)) if ship_rows else []
    )
    settlements = (
        read_razorpay_settlements(razorpay_csv(rzp_rows)) if rzp_rows else []
    )
    return reconcile_d2c_sales(
        orders=orders,
        shipments=shipments,
        settlements=settlements,
        seller_state=seller_state,
        recon_date=RECON_DATE,
        sku_overrides=overrides,
    )


def _balanced(summary) -> bool:
    return sum((p.dr for p in summary.trial_balance), ZERO) == sum(
        (p.cr for p in summary.trial_balance), ZERO
    )


def _tb(summary) -> dict[str, tuple[Decimal, Decimal]]:
    return {p.account: (p.dr, p.cr) for p in summary.trial_balance}


def _filing_context(summary):
    tmp = tempfile.TemporaryDirectory()
    store = WorkspaceStore(Path(tmp.name) / "sales_rules.db")
    store.create_company(
        CompanyCreateRequest(
            company_id="co-rules",
            brand_name="Rules Test Brand",
            gstin=SELLER_GSTIN,
            state_code="MH",
            entity_type=EntityType.PRIVATE_LIMITED,
            prior_fy_turnover_inr=Decimal("15000000.00"),
        )
    )
    store.save_sales_recon(
        summary,
        seller_state="MH",
        recon_date=RECON_DATE,
        return_period="122026",
        company_id="co-rules",
    )
    try:
        ctx = _compile_period_filing_context(
            store,
            "122026",
            UnifiedFilingPrepareRequest(
                company_id="co-rules",
                as_of_date=date(2027, 1, 5),
            ),
        )
    finally:
        tmp.cleanup()
    return ctx


def _prep(lines: list[GSPOutwardSupplyLine], period: str = "122026"):
    return prepare_gsp_filing_bundle(
        GSPFilingPrepareRequest(
            taxpayer_gstin=SELLER_GSTIN,
            brand_name="Rules Test Brand",
            entity_type=EntityType.PROPRIETORSHIP,
            return_period=period,
            as_of_date=date(2027, 1, 5),
            aato_inr=Decimal("15000000.00"),
            auth_mode=GSPAuthMode.EVC_OTP,
            outward_lines=lines,
        )
    )


class TestGstSlabsAndSmallOrders(unittest.TestCase):
    def test_slab_catalog_includes_jewellery_and_small_slabs(self) -> None:
        for slab in ("0", "0.25", "1.5", "3", "5", "12", "18", "28", "40"):
            self.assertIn(Decimal(slab), VALID_GST_RATE_SLABS)
        self.assertEqual(nearest_gst_slab(Decimal("1000.00"), Decimal("30.00")), Decimal("3"))
        self.assertEqual(
            nearest_gst_slab(Decimal("1000.00"), Decimal("2.50")), Decimal("0.25")
        )
        self.assertEqual(
            nearest_gst_slab(Decimal("1000.00"), Decimal("15.00")), Decimal("1.5")
        )
        self.assertIsNone(nearest_gst_slab(Decimal("1000.00"), Decimal("30.04")))
        self.assertEqual(
            nearest_gst_slab(Decimal("1000.00"), Decimal("30.03")), Decimal("3")
        )

    def test_case_01_three_percent_jewellery_order_uses_slab(self) -> None:
        rows = shopify_order("#1001", "2026-12-05", "1030.00", "30.00")
        summary = _reconcile(
            rows=rows,
            ship_rows=[shipment("#1001", "1030.00")],
            rzp_rows=[payment("#1001", "1030.00")],
        )
        self.assertNotIn(
            "ILLEGAL_GST_RATE_SLAB", {e.code for e in summary.exceptions}
        )
        self.assertEqual(len(summary.outward_lines), 1)
        line = summary.outward_lines[0]
        self.assertEqual(line.gst_rate_pct, Decimal("3.00"))
        self.assertEqual(line.supply_kind, "b2c")
        self.assertEqual(line.taxable_value, Decimal("1000.00"))
        self.assertEqual(line.cgst, Decimal("15.00"))
        self.assertEqual(line.sgst, Decimal("15.00"))
        self.assertEqual(line.igst, ZERO)
        self.assertTrue(_balanced(summary))

    def test_case_02_small_order_rounding_picks_five_percent(self) -> None:
        rows = shopify_order("#1002", "2026-12-05", "49.00", "2.33", state="KA")
        summary = _reconcile(
            rows=rows,
            ship_rows=[shipment("#1002", "49.00")],
            rzp_rows=[payment("#1002", "49.00")],
        )
        self.assertEqual(len(summary.outward_lines), 1)
        line = summary.outward_lines[0]
        self.assertEqual(line.gst_rate_pct, Decimal("5.00"))
        self.assertEqual(line.igst, Decimal("2.33"))
        self.assertEqual(line.taxable_value, Decimal("46.67"))
        self.assertEqual(line.cgst, ZERO)
        self.assertEqual(line.sgst, ZERO)

    def test_case_03_illegal_blended_rate_is_flagged_and_plain_english(self) -> None:
        rows = shopify_order("#1003", "2026-12-05", "1115.00", "115.00")
        summary = _reconcile(
            rows=rows,
            ship_rows=[shipment("#1003", "1115.00")],
            rzp_rows=[payment("#1003", "1115.00")],
        )
        self.assertEqual(summary.outward_lines, ())
        errors = [e for e in summary.exceptions if e.code == "ILLEGAL_GST_RATE_SLAB"]
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0].severity, SafeEndState.NEEDS_REVIEW)
        self.assertEqual(errors[0].amount_diff, Decimal("115.00"))
        narration = errors[0].narration
        self.assertEqual(
            narration,
            "Order #1003 has Rs 115.00 GST on Rs 1000.00, which is 11.5%. "
            "No GST rate matches that, so it is not in the return yet. "
            "Add the product tax codes so Lemon can split it.",
        )
        self.assertNotIn("Sales_Tax_Suspense", narration)
        self.assertNotIn("quarantined", narration.lower())
        self.assertEqual(summary.exceptions[0].metadata["implied_rate_pct"], "11.50")


class TestMixedRateOrdersAndGstr1(unittest.TestCase):
    def _mixed_rows(self, name: str = "#4001", *, notes: str = "") -> list[dict[str, str]]:
        return shopify_order(
            name,
            "2026-12-05",
            "2755.00",
            "255.00",
            lines=[
                ("Cotton Tee", "1050.00", "TEE-1", 1),
                ("Serum", "1180.00", "SER-1", 1),
                ("Cap", "525.00", "CAP-1", 1),
            ],
            Notes=notes,
        )

    def _mixed_overrides(self) -> dict[str, SKUHsnOverrideRecord]:
        return {
            "TEE-1": _override("TEE-1", "6109", "0.05"),
            "SER-1": _override("SER-1", "3304", "0.18"),
            "CAP-1": _override("CAP-1", "6505", "0.05"),
        }

    def test_case_04_one_outward_line_per_rate_and_hsn(self) -> None:
        summary = _reconcile(
            rows=self._mixed_rows(),
            overrides=self._mixed_overrides(),
            ship_rows=[shipment("#4001", "2755.00")],
            rzp_rows=[payment("#4001", "2755.00")],
        )
        self.assertEqual(
            [e.code for e in summary.exceptions if e.code == "ILLEGAL_GST_RATE_SLAB"], []
        )
        self.assertEqual(len(summary.outward_lines), 3)
        by_key = {
            (line.gst_rate_pct, line.hsn_code): line for line in summary.outward_lines
        }
        expected = {
            (Decimal("5.00"), "6109"): Decimal("1000.00"),
            (Decimal("5.00"), "6505"): Decimal("500.00"),
            (Decimal("18.00"), "3304"): Decimal("1000.00"),
        }
        self.assertEqual(set(by_key), set(expected))
        for key, taxable in expected.items():
            self.assertEqual(by_key[key].taxable_value, taxable)
            self.assertEqual(by_key[key].invoice_number, "4001")
            self.assertEqual(by_key[key].doc_no, "4001")
        self.assertEqual(
            sum(
                (
                    line.cgst + line.sgst + line.igst
                    for line in summary.outward_lines
                ),
                ZERO,
            ),
            Decimal("255.00"),
        )
        self.assertEqual(
            sum((line.taxable_value for line in summary.outward_lines), ZERO),
            Decimal("2500.00"),
        )
        self.assertTrue(_balanced(summary))

    def test_case_05_b2b_mixed_order_payload_one_invoice_two_rate_items(self) -> None:
        rows = self._mixed_rows(notes=f"GSTIN: {BUYER_GSTIN_MH}")
        summary = _reconcile(
            rows=rows,
            overrides=self._mixed_overrides(),
            ship_rows=[shipment("#4001", "2755.00")],
            rzp_rows=[payment("#4001", "2755.00")],
        )
        self.assertEqual(len(summary.outward_lines), 3)
        self.assertTrue(all(line.supply_kind == "b2b" for line in summary.outward_lines))
        prep = _prep(list(summary.outward_lines))
        self.assertEqual(prep.exceptions, ())
        payload = prep.gstr1_payload
        self.assertEqual(validate_gstn_gstr1_payload(payload), [])
        self.assertEqual(len(payload["b2b"]), 1)
        inv = payload["b2b"][0]["inv"]
        self.assertEqual(len(inv), 1)
        self.assertEqual(inv[0]["inum"], "4001")
        self.assertEqual(inv[0]["val"], "2755.00")
        self.assertEqual(len(inv[0]["itms"]), 2)
        self.assertEqual([item["num"] for item in inv[0]["itms"]], [1, 2])
        by_rate = {item["itm_det"]["rt"]: item["itm_det"] for item in inv[0]["itms"]}
        self.assertEqual(set(by_rate), {"5", "18"})
        self.assertEqual(by_rate["5"]["txval"], "1500.00")
        self.assertEqual(by_rate["18"]["txval"], "1000.00")
        hsn_rows = payload["hsn"]["hsn_b2b"]
        self.assertEqual(len(hsn_rows), 3)
        self.assertEqual({row["hsn_sc"] for row in hsn_rows}, {"6109", "6505", "3304"})
        doc_det = {entry["doc_num"]: entry for entry in payload["doc_issue"]["doc_det"]}
        self.assertEqual(len(doc_det[1]["docs"]), 1)
        self.assertEqual(doc_det[1]["docs"][0]["net_issue"], 1)


class TestNilRatedGoods(unittest.TestCase):
    def test_case_06_zero_percent_notebook_intra_nil_table8_and_3b(self) -> None:
        rows = shopify_order(
            "#5001",
            "2026-12-05",
            "500.00",
            "0.00",
            lines=[("Notebook", "500.00", "NOTE-1", 1)],
        )
        overrides = {"NOTE-1": _override("NOTE-1", "482020")}
        summary = _reconcile(
            rows=rows,
            overrides=overrides,
            ship_rows=[shipment("#5001", "500.00")],
            rzp_rows=[payment("#5001", "500.00")],
        )
        self.assertNotIn(
            "ZERO_TAX_ON_TAXABLE_GOODS", {e.code for e in summary.exceptions}
        )
        self.assertEqual(len(summary.outward_lines), 1)
        line = summary.outward_lines[0]
        self.assertEqual(line.supply_kind, "nil_rated")
        self.assertEqual(line.gst_rate_pct, ZERO)
        self.assertEqual(line.hsn_code, "482020")
        self.assertEqual(line.taxable_value, Decimal("500.00"))
        prep = _prep(list(summary.outward_lines))
        self.assertEqual(prep.exceptions, ())
        payload = prep.gstr1_payload
        self.assertEqual(validate_gstn_gstr1_payload(payload), [])
        self.assertEqual(payload["b2cs"], [])
        self.assertEqual(
            payload["nil"],
            {
                "inv": [
                    {
                        "sply_ty": "INTRAB2C",
                        "nil_amt": "500.00",
                        "expt_amt": "0.00",
                        "ngsup_amt": "0.00",
                    }
                ]
            },
        )
        hsn_rows = payload["hsn"]["hsn_b2c"]
        row = next(r for r in hsn_rows if r["hsn_sc"] == "482020")
        self.assertEqual(row["rt"], "0")
        self.assertEqual(row["txval"], "500.00")
        self.assertEqual(row["iamt"], "0.00")
        self.assertEqual(row["camt"], "0.00")
        self.assertEqual(row["samt"], "0.00")
        sup = prep.gstr3b_payload["sup_details"]
        self.assertEqual(sup["osup_nil_exmp"]["txval"], "500.00")
        self.assertEqual(sup["osup_det"]["txval"], "0.00")
        doc_det = {entry["doc_num"]: entry for entry in payload["doc_issue"]["doc_det"]}
        self.assertEqual(sum(d["net_issue"] for d in doc_det[1]["docs"]), 1)

    def test_case_07_zero_percent_interstate_b2b_nil_sply_ty(self) -> None:
        rows = shopify_order(
            "#5002",
            "2026-12-05",
            "500.00",
            "0.00",
            state="KA",
            lines=[("Notebook", "500.00", "NOTE-1", 1)],
            Notes=f"GSTIN: {BUYER_GSTIN_KA}",
        )
        overrides = {"NOTE-1": _override("NOTE-1", "482020")}
        summary = _reconcile(
            rows=rows,
            overrides=overrides,
            ship_rows=[shipment("#5002", "500.00")],
            rzp_rows=[payment("#5002", "500.00")],
        )
        line = summary.outward_lines[0]
        self.assertEqual(line.supply_kind, "nil_rated")
        self.assertEqual(line.recipient_gstin, BUYER_GSTIN_KA)
        self.assertEqual(line.place_of_supply, "29")
        prep = _prep(list(summary.outward_lines))
        payload = prep.gstr1_payload
        self.assertEqual(payload["nil"]["inv"][0]["sply_ty"], "INTRB2B")
        self.assertEqual(payload["nil"]["inv"][0]["nil_amt"], "500.00")
        self.assertEqual(validate_gstn_gstr1_payload(payload), [])

    def test_case_08_zero_gst_confirmed_flag_and_unknown_product(self) -> None:
        rows = shopify_order(
            "#5003",
            "2026-12-05",
            "500.00",
            "0.00",
            lines=[("Mystery Gift", "500.00", "MYST-1", 1)],
        )
        confirmed = _reconcile(
            rows=rows,
            ship_rows=[shipment("#5003", "500.00")],
            rzp_rows=[payment("#5003", "500.00")],
            zero_gst_confirmed=True,
        )
        self.assertNotIn(
            "ZERO_TAX_ON_TAXABLE_GOODS", {e.code for e in confirmed.exceptions}
        )
        self.assertEqual(len(confirmed.outward_lines), 1)
        self.assertEqual(confirmed.outward_lines[0].supply_kind, "nil_rated")
        self.assertEqual(confirmed.outward_lines[0].taxable_value, Decimal("500.00"))

        unconfirmed = _reconcile(
            rows=rows,
            ship_rows=[shipment("#5003", "500.00")],
            rzp_rows=[payment("#5003", "500.00")],
        )
        self.assertIn(
            "ZERO_TAX_ON_TAXABLE_GOODS", {e.code for e in unconfirmed.exceptions}
        )
        self.assertEqual(len(unconfirmed.outward_lines), 1)
        self.assertEqual(unconfirmed.outward_lines[0].supply_kind, "nil_rated")

    def test_nil_key_omitted_when_no_nil_lines_and_validator_checks_nil(self) -> None:
        prep = _prep(
            [
                GSPOutwardSupplyLine(
                    doc_no="INV-PLAIN",
                    supply_kind="b2c",
                    place_of_supply="27",
                    hsn_code="610910",
                    taxable_value=Decimal("1000.00"),
                    cgst=Decimal("25.00"),
                    sgst=Decimal("25.00"),
                    doc_date=date(2026, 12, 5),
                    gst_rate_pct=Decimal("5"),
                )
            ]
        )
        payload = prep.gstr1_payload
        self.assertNotIn("nil", payload)
        self.assertEqual(validate_gstn_gstr1_payload(payload), [])

        bad_ty = {
            **payload,
            "nil": {
                "inv": [
                    {
                        "sply_ty": "BAD",
                        "nil_amt": "1.00",
                        "expt_amt": "0.00",
                        "ngsup_amt": "0.00",
                    }
                ]
            },
        }
        self.assertTrue(validate_gstn_gstr1_payload(bad_ty))
        bad_num = {
            **payload,
            "nil": {
                "inv": [
                    {
                        "sply_ty": "INTRAB2C",
                        "nil_amt": "abc",
                        "expt_amt": "0.00",
                        "ngsup_amt": "0.00",
                    }
                ]
            },
        }
        self.assertTrue(validate_gstn_gstr1_payload(bad_num))


class TestCreditNotesPerRate(unittest.TestCase):
    def test_case_09_mixed_five_and_zero_rto_nets_b2cs_and_nil(self) -> None:
        rows = shopify_order(
            "#6001",
            "2026-12-05",
            "1550.00",
            "50.00",
            lines=[
                ("Cotton Tee", "1050.00", "TEE-1", 1),
                ("Notebook", "500.00", "NOTE-1", 1),
            ],
        )
        overrides = {
            "TEE-1": _override("TEE-1", "610910"),
            "NOTE-1": _override("NOTE-1", "482020"),
        }
        summary = _reconcile(
            rows=rows,
            overrides=overrides,
            ship_rows=[
                shipment(
                    "#6001",
                    "1550.00",
                    status="RTO Delivered",
                    RTO_Delivered_Date="2026-12-12",
                )
            ],
        )
        self.assertEqual(len(summary.credit_notes), 1)
        cn = summary.credit_notes[0]
        self.assertFalse(cn.date_is_estimated)
        self.assertEqual(len(cn.tax_lines), 2)
        by_rate = {tl.gst_rate_pct: tl for tl in cn.tax_lines}
        self.assertEqual(set(by_rate), {Decimal("0.00"), Decimal("5.00")})
        self.assertEqual(by_rate[Decimal("5.00")].taxable_value, Decimal("1000.00"))
        self.assertEqual(by_rate[Decimal("5.00")].cgst, Decimal("25.00"))
        self.assertEqual(by_rate[Decimal("0.00")].taxable_value, Decimal("500.00"))
        self.assertEqual(by_rate[Decimal("0.00")].hsn_code, "482020")
        self.assertEqual(
            sum((tl.taxable_value for tl in cn.tax_lines), ZERO), Decimal("1500.00")
        )

        ctx = _filing_context(summary)
        payload = ctx["prep"].gstr1_payload
        self.assertEqual(validate_gstn_gstr1_payload(payload), [])
        self.assertEqual(ctx["converted_cn_count"], 1)
        self.assertNotIn(
            "DUPLICATE_OUTWARD_DOC_NO",
            {e.code for e in ctx["all_exceptions"]},
        )
        self.assertEqual(
            sum(
                (Decimal(str(row["txval"])) for row in payload.get("b2cs", [])),
                ZERO,
            ),
            ZERO,
        )
        nil_rows = payload.get("nil", {}).get("inv", [])
        self.assertEqual(
            sum((Decimal(str(row["nil_amt"])) for row in nil_rows), ZERO), ZERO
        )
        self.assertTrue(all(isinstance(tl, CreditNoteTaxLine) for tl in cn.tax_lines))

    def test_case_10_mixed_rate_full_rto_credit_note_has_both_lines(self) -> None:
        rows = shopify_order(
            "#6002",
            "2026-12-05",
            "2230.00",
            "230.00",
            lines=[
                ("Cotton Tee", "1050.00", "TEE-1", 1),
                ("Perfume", "1180.00", "PRF-1", 1),
            ],
        )
        overrides = {
            "TEE-1": _override("TEE-1", "610910"),
            "PRF-1": _override("PRF-1", "330300"),
        }
        summary = _reconcile(
            rows=rows,
            overrides=overrides,
            ship_rows=[
                shipment(
                    "#6002",
                    "2230.00",
                    status="RTO Delivered",
                    RTO_Delivered_Date="2026-12-12",
                )
            ],
        )
        cn = summary.credit_notes[0]
        self.assertEqual(len(cn.tax_lines), 2)
        by_rate = {tl.gst_rate_pct: tl for tl in cn.tax_lines}
        self.assertEqual(by_rate[Decimal("5.00")].taxable_value, Decimal("1000.00"))
        self.assertEqual(by_rate[Decimal("18.00")].taxable_value, Decimal("1000.00"))
        self.assertEqual(by_rate[Decimal("5.00")].cgst, Decimal("25.00"))
        self.assertEqual(by_rate[Decimal("18.00")].cgst, Decimal("90.00"))
        self.assertEqual(cn.cgst, Decimal("115.00"))
        self.assertEqual(cn.sgst, Decimal("115.00"))

        ctx = _filing_context(summary)
        payload = ctx["prep"].gstr1_payload
        self.assertEqual(validate_gstn_gstr1_payload(payload), [])
        self.assertEqual(
            payload.get("b2cs", []),
            [],
        )
        self.assertEqual(
            sum(
                (Decimal(str(row["txval"])) for row in payload.get("b2cs", [])),
                ZERO,
            ),
            ZERO,
        )

    def test_case_11_mixed_rate_partial_refund_split_and_exception(self) -> None:
        rows = shopify_order(
            "#6003",
            "2026-12-05",
            "2230.00",
            "230.00",
            status="partially_refunded",
            Refunded_Amount="1115.00",
            lines=[
                ("Cotton Tee", "1050.00", "TEE-1", 1),
                ("Perfume", "1180.00", "PRF-1", 1),
            ],
        )
        overrides = {
            "TEE-1": _override("TEE-1", "610910"),
            "PRF-1": _override("PRF-1", "330300"),
        }
        summary = _reconcile(
            rows=rows,
            overrides=overrides,
            ship_rows=[shipment("#6003", "2230.00")],
        )
        self.assertEqual(len(summary.credit_notes), 1)
        cn = summary.credit_notes[0]
        self.assertEqual(len(cn.tax_lines), 2)
        by_rate = {tl.gst_rate_pct: tl for tl in cn.tax_lines}
        self.assertEqual(by_rate[Decimal("5.00")].taxable_value, Decimal("500.00"))
        self.assertEqual(by_rate[Decimal("5.00")].cgst, Decimal("12.50"))
        self.assertEqual(by_rate[Decimal("5.00")].sgst, Decimal("12.50"))
        self.assertEqual(by_rate[Decimal("18.00")].taxable_value, Decimal("500.00"))
        self.assertEqual(by_rate[Decimal("18.00")].cgst, Decimal("45.00"))
        self.assertEqual(by_rate[Decimal("18.00")].sgst, Decimal("45.00"))
        self.assertEqual(
            sum(
                (tl.taxable_value + tl.cgst + tl.sgst + tl.igst for tl in cn.tax_lines),
                ZERO,
            ),
            Decimal("1115.00"),
        )
        self.assertEqual(cn.taxable_value, Decimal("1000.00"))
        self.assertEqual(cn.cgst, Decimal("57.50"))
        self.assertEqual(cn.sgst, Decimal("57.50"))
        self.assertEqual(cn.igst, ZERO)
        self.assertEqual(cn.total_value, Decimal("1115.00"))
        mixed = [
            e for e in summary.exceptions if e.code == "MIXED_RATE_REFUND_SPLIT"
        ]
        self.assertEqual(len(mixed), 1)
        self.assertEqual(mixed[0].severity, SafeEndState.NEEDS_REVIEW)
        self.assertEqual(mixed[0].amount_diff, Decimal("1115.00"))
        self.assertEqual(
            mixed[0].narration,
            "Order #6003 had items at 5% and 18% GST and Rs 1115.00 was refunded. "
            "Lemon shared it across both. Check which item came back.",
        )

    def test_case_12_single_rate_partial_refund_keeps_same_numbers(self) -> None:
        rows = shopify_order(
            "#6004",
            "2026-12-05",
            "1050.00",
            "50.00",
            status="partially_refunded",
            Refunded_Amount="525.00",
            lines=[("Cotton Tee", "1050.00", "TEE-1", 1)],
        )
        overrides = {"TEE-1": _override("TEE-1", "610910")}
        summary = _reconcile(
            rows=rows,
            overrides=overrides,
            ship_rows=[shipment("#6004", "1050.00")],
        )
        cn = summary.credit_notes[0]
        self.assertEqual(cn.taxable_value, Decimal("500.00"))
        self.assertEqual(cn.cgst, Decimal("12.50"))
        self.assertEqual(cn.sgst, Decimal("12.50"))
        self.assertEqual(cn.igst, ZERO)
        self.assertEqual(cn.total_value, Decimal("525.00"))
        self.assertEqual(len(cn.tax_lines), 1)
        tl = cn.tax_lines[0]
        self.assertEqual(tl.gst_rate_pct, Decimal("5.00"))
        self.assertEqual(tl.taxable_value, Decimal("500.00"))
        self.assertEqual(tl.cgst, Decimal("12.50"))
        self.assertEqual(tl.sgst, Decimal("12.50"))
        self.assertNotIn(
            "MIXED_RATE_REFUND_SPLIT", {e.code for e in summary.exceptions}
        )

    def test_case_13_illegal_rate_return_never_reaches_gst_return(self) -> None:
        rows = shopify_order(
            "#6005",
            "2026-12-05",
            "1115.00",
            "115.00",
            lines=[("Mystery", "1115.00", "MYST-1", 1)],
        )
        summary = _reconcile(
            rows=rows,
            ship_rows=[
                shipment(
                    "#6005",
                    "1115.00",
                    status="RTO Delivered",
                    RTO_Delivered_Date="2026-12-12",
                )
            ],
        )
        self.assertEqual(summary.outward_lines, ())
        self.assertIn(
            "ILLEGAL_GST_RATE_SLAB", {e.code for e in summary.exceptions}
        )
        self.assertEqual(len(summary.credit_notes), 1)
        self.assertEqual(summary.credit_notes[0].tax_lines, ())
        ctx = _filing_context(summary)
        self.assertEqual(ctx["converted_cn_count"], 0)
        self.assertEqual(ctx["outward_lines"], [])
        payload = ctx["prep"].gstr1_payload
        self.assertEqual(payload["cdnr"], [])
        self.assertEqual(payload["cdnur"], [])
        self.assertEqual(validate_gstn_gstr1_payload(payload), [])

    def test_rto_credit_note_without_courier_date_marks_estimated(self) -> None:
        rows = shopify_order("#6006", "2026-12-05", "1050.00", "50.00")
        summary = _reconcile(
            rows=rows,
            ship_rows=[shipment("#6006", "1050.00", status="RTO Delivered")],
        )
        cn = summary.credit_notes[0]
        self.assertTrue(cn.date_is_estimated)
        self.assertEqual(cn.credit_note_date, date(2026, 12, 31))

    def test_nil_rated_return_kind_validation_and_mixed_document_allowed(self) -> None:
        # Mixed cdnr_credit_note + nil_rated_return on one credit note doc is allowed.
        prep = _prep(
            [
                GSPOutwardSupplyLine(
                    doc_no="CN-MIX-1",
                    doc_date=date(2026, 12, 12),
                    supply_kind="cdnr_credit_note",
                    recipient_gstin=BUYER_GSTIN_MH,
                    place_of_supply="27",
                    hsn_code="610910",
                    uqc="PCS",
                    quantity=Decimal("1"),
                    taxable_value=Decimal("1000.00"),
                    cgst=Decimal("25.00"),
                    sgst=Decimal("25.00"),
                    gst_rate_pct=Decimal("5.00"),
                ),
                GSPOutwardSupplyLine(
                    doc_no="CN-MIX-1",
                    doc_date=date(2026, 12, 12),
                    supply_kind="nil_rated_return",
                    recipient_gstin=BUYER_GSTIN_MH,
                    place_of_supply="27",
                    hsn_code="482020",
                    uqc="PCS",
                    quantity=Decimal("1"),
                    taxable_value=Decimal("500.00"),
                    gst_rate_pct=Decimal("0.00"),
                ),
            ]
        )
        self.assertNotIn(
            "DUPLICATE_OUTWARD_DOC_NO", {e.code for e in prep.exceptions}
        )
        self.assertEqual(
            prep.gstr1_payload["nil"]["inv"][0]["nil_amt"], "-500.00"
        )
        self.assertEqual(validate_gstn_gstr1_payload(prep.gstr1_payload), [])

        # nil_rated_return cannot carry tax.
        bad = _prep(
            [
                GSPOutwardSupplyLine(
                    doc_no="CN-BAD-TAX",
                    doc_date=date(2026, 12, 12),
                    supply_kind="nil_rated_return",
                    place_of_supply="27",
                    hsn_code="482020",
                    taxable_value=Decimal("500.00"),
                    igst=Decimal("25.00"),
                )
            ]
        )
        self.assertIn(
            "TAX_ON_EXEMPT_OR_NONGST_SUPPLY", {e.code for e in bad.exceptions}
        )

        # b2b -> b2c on one document is still a duplicate.
        bad_dup = _prep(
            [
                GSPOutwardSupplyLine(
                    doc_no="DUP-1",
                    supply_kind="b2b",
                    recipient_gstin=BUYER_GSTIN_KA,
                    place_of_supply="29",
                    hsn_code="610910",
                    taxable_value=Decimal("1000.00"),
                    igst=Decimal("50.00"),
                    gst_rate_pct=Decimal("5.00"),
                ),
                GSPOutwardSupplyLine(
                    doc_no="DUP-1",
                    supply_kind="b2c",
                    place_of_supply="29",
                    hsn_code="610910",
                    taxable_value=Decimal("500.00"),
                    igst=Decimal("25.00"),
                    gst_rate_pct=Decimal("5.00"),
                ),
            ]
        )
        self.assertIn(
            "DUPLICATE_OUTWARD_DOC_NO", {e.code for e in bad_dup.exceptions}
        )

        # b2b + nil_rated on one invoice is allowed.
        mixed_nil = _prep(
            [
                GSPOutwardSupplyLine(
                    doc_no="MIX-NIL-1",
                    supply_kind="b2b",
                    recipient_gstin=BUYER_GSTIN_MH,
                    place_of_supply="27",
                    hsn_code="610910",
                    taxable_value=Decimal("1000.00"),
                    cgst=Decimal("25.00"),
                    sgst=Decimal("25.00"),
                    gst_rate_pct=Decimal("5.00"),
                ),
                GSPOutwardSupplyLine(
                    doc_no="MIX-NIL-1",
                    supply_kind="nil_rated",
                    recipient_gstin=BUYER_GSTIN_MH,
                    place_of_supply="27",
                    hsn_code="482020",
                    taxable_value=Decimal("500.00"),
                    gst_rate_pct=Decimal("0.00"),
                ),
            ]
        )
        self.assertNotIn(
            "DUPLICATE_OUTWARD_DOC_NO", {e.code for e in mixed_nil.exceptions}
        )


class TestExports(unittest.TestCase):
    def _us_rows(self, name: str, total: str = "1000.00", taxes: str = "0.00"):
        return shopify_order(name, "2026-12-05", total, taxes, state="GA", country="US")

    def test_case_14_us_order_without_choice_explains_and_skips_return(self) -> None:
        rows = self._us_rows("#7001")
        summary = _reconcile(rows=rows)
        codes = {e.code for e in summary.exceptions}
        self.assertIn("EXPORT_ORDER_NEEDS_CHOICE", codes)
        self.assertNotIn("MISSING_BUYER_STATE", codes)
        self.assertNotIn("ZERO_TAX_ON_TAXABLE_GOODS", codes)
        self.assertEqual(summary.outward_lines, ())
        ex = [e for e in summary.exceptions if e.code == "EXPORT_ORDER_NEEDS_CHOICE"][0]
        self.assertEqual(ex.severity, SafeEndState.NEEDS_REVIEW)
        self.assertEqual(ex.amount_diff, Decimal("1000.00"))
        self.assertEqual(ex.metadata["order_id"], "#7001")
        self.assertEqual(ex.metadata["country"], "US")
        self.assertEqual(
            ex.narration,
            "Order #7001 goes to United States. Sales outside India are exports, so it is "
            "not in the return yet. Tell Lemon if you export without GST (LUT) or charged IGST.",
        )
        self.assertTrue(_balanced(summary))

    def test_case_15_export_without_tax_emits_exp_wop_and_3b_zero(self) -> None:
        rows = self._us_rows("#7002")
        summary = _reconcile(
            rows=rows,
            ship_rows=[shipment("#7002", "1000.00")],
            rzp_rows=[payment("#7002", "1000.00")],
            export_choice="without_tax",
        )
        self.assertEqual(summary.safe_end_state, SafeEndState.AUTO_VERIFIED)
        self.assertEqual(len(summary.outward_lines), 1)
        line = summary.outward_lines[0]
        self.assertEqual(line.supply_kind, "exp_wop")
        self.assertEqual(line.place_of_supply, "96")
        self.assertEqual(line.taxable_value, Decimal("1000.00"))
        self.assertEqual(line.cgst + line.sgst + line.igst, ZERO)
        self.assertEqual(line.gst_rate_pct, ZERO)
        self.assertEqual(line.doc_no, "7002")
        self.assertTrue(_balanced(summary))
        prep = _prep(list(summary.outward_lines))
        payload = prep.gstr1_payload
        self.assertEqual(validate_gstn_gstr1_payload(payload), [])
        exp_by_type = {grp["exp_typ"]: grp for grp in payload["exp"]}
        self.assertIn("WOPAY", exp_by_type)
        inv = exp_by_type["WOPAY"]["inv"][0]
        self.assertEqual(inv["inum"], "7002")
        self.assertEqual(inv["val"], "1000.00")
        self.assertEqual(inv["itms"][0]["rt"], "0")
        self.assertEqual(inv["itms"][0]["txval"], "1000.00")
        sup = prep.gstr3b_payload["sup_details"]
        self.assertEqual(sup["osup_zero"]["txval"], "1000.00")
        self.assertEqual(sup["osup_det"]["txval"], "0.00")

    def test_case_16_export_with_igst_and_error_choices(self) -> None:
        rows = self._us_rows("#7003", total="1050.00", taxes="50.00")
        with_tax = _reconcile(
            rows=rows,
            ship_rows=[shipment("#7003", "1050.00")],
            rzp_rows=[payment("#7003", "1050.00")],
            export_choice="with_tax",
        )
        self.assertEqual(with_tax.safe_end_state, SafeEndState.AUTO_VERIFIED)
        self.assertEqual(len(with_tax.outward_lines), 1)
        line = with_tax.outward_lines[0]
        self.assertEqual(line.supply_kind, "exp_wp")
        self.assertEqual(line.place_of_supply, "96")
        self.assertEqual(line.igst, Decimal("50.00"))
        self.assertEqual(line.taxable_value, Decimal("1000.00"))
        self.assertEqual(_tb(with_tax).get("Output_IGST"), (ZERO, Decimal("50.00")))
        self.assertTrue(_balanced(with_tax))

        without_tax = _reconcile(rows=rows, export_choice="without_tax")
        self.assertEqual(without_tax.outward_lines, ())
        charged = [
            e for e in without_tax.exceptions if e.code == "EXPORT_TAX_CHARGED"
        ]
        self.assertEqual(len(charged), 1)
        self.assertEqual(charged[0].severity, SafeEndState.NEEDS_REVIEW)
        self.assertEqual(
            charged[0].narration,
            "Order #7003 charged Rs 50.00 GST, but you chose export without GST. "
            "Choose export with IGST instead.",
        )
        self.assertTrue(_balanced(without_tax))

        missing_rows = self._us_rows("#7004", total="1000.00", taxes="0.00")
        missing = _reconcile(rows=missing_rows, export_choice="with_tax")
        self.assertEqual(missing.outward_lines, ())
        missing_ex = [e for e in missing.exceptions if e.code == "EXPORT_TAX_MISSING"]
        self.assertEqual(len(missing_ex), 1)
        self.assertEqual(missing_ex[0].severity, SafeEndState.NEEDS_REVIEW)
        self.assertTrue(_balanced(missing))

    def test_returned_export_order_emits_cdnur_typ_expwop(self) -> None:
        rows = self._us_rows("#7005")
        summary = _reconcile(
            rows=rows,
            ship_rows=[
                shipment(
                    "#7005",
                    "1000.00",
                    status="RTO Delivered",
                    RTO_Delivered_Date="2026-12-12",
                )
            ],
            export_choice="without_tax",
        )
        self.assertEqual(len(summary.credit_notes), 1)
        cn = summary.credit_notes[0]
        self.assertEqual(cn.export_kind, "EXPWOP")
        self.assertEqual(len(cn.tax_lines), 1)
        self.assertEqual(cn.tax_lines[0].gst_rate_pct, ZERO)
        ctx = _filing_context(summary)
        self.assertEqual(ctx["converted_cn_count"], 1)
        payload = ctx["prep"].gstr1_payload
        self.assertEqual(validate_gstn_gstr1_payload(payload), [])
        self.assertTrue(payload["cdnur"])
        note = payload["cdnur"][0]
        self.assertEqual(note["typ"], "EXPWOP")
        self.assertEqual(note["ntty"], "C")
        cn_lines = [
            line
            for line in ctx["outward_lines"]
            if line.supply_kind == "cdnur_credit_note"
        ]
        self.assertEqual(len(cn_lines), 1)
        self.assertEqual(cn_lines[0].cdnur_typ, "EXPWOP")
        self.assertEqual(cn_lines[0].place_of_supply, "96")
        self.assertEqual(ctx["gstr1_errors"], [])


class TestInvoiceNumbersOverridesAndMisc(unittest.TestCase):
    def test_case_17_invoice_number_keeps_plain_digits(self) -> None:
        self.assertEqual(sanitize_gst_invoice_number("#1001"), "1001")
        self.assertEqual(sanitize_gst_invoice_number("1001"), "1001")
        self.assertEqual(sanitize_gst_invoice_number("#A-12"), "A-12")
        self.assertEqual(sanitize_gst_invoice_number(""), "INV")
        self.assertEqual(sanitize_gst_invoice_number("###"), "INV")
        self.assertEqual(
            sanitize_gst_invoice_number(" inv 2026! 001 "), "INV-2026-001"
        )
        long_a = sanitize_gst_invoice_number("#VERY-LONG-ORDER-NUMBER-0001")
        self.assertLessEqual(len(long_a), 16)
        self.assertEqual(
            long_a, sanitize_gst_invoice_number("#VERY-LONG-ORDER-NUMBER-0001")
        )

    def test_case_18_override_hsn_not_in_list_still_reaches_return(self) -> None:
        rows = shopify_order(
            "#8001",
            "2026-12-05",
            "1050.00",
            "50.00",
            Tax_1_Name="GST 5%",
            Tax_1_Value="50.00",
        )
        overrides = {"TEE-1": _override("TEE-1", "62044290")}
        summary = _reconcile(
            rows=rows,
            overrides=overrides,
            ship_rows=[shipment("#8001", "1050.00")],
            rzp_rows=[payment("#8001", "1050.00")],
        )
        self.assertNotIn(
            "ILLEGAL_GST_RATE_SLAB", {e.code for e in summary.exceptions}
        )
        self.assertEqual(len(summary.outward_lines), 1)
        line = summary.outward_lines[0]
        self.assertEqual(line.hsn_code, "62044290")
        self.assertEqual(line.gst_rate_pct, Decimal("5.00"))
        self.assertEqual(line.taxable_value, Decimal("1000.00"))

    def test_case_19_product_without_sku_looked_up_by_name(self) -> None:
        self.assertEqual(product_key("", "  Blue   Kurta "), "BLUE KURTA")
        self.assertEqual(product_key("TEE-1", "Tee"), "TEE-1")
        rows = shopify_order(
            "#8002",
            "2026-12-05",
            "1050.00",
            "50.00",
            lines=[("Blue  Kurta", "1050.00", "", 1)],
        )
        overrides = {"BLUE KURTA": _override("BLUE KURTA", "620442")}
        summary = _reconcile(
            rows=rows,
            overrides=overrides,
            ship_rows=[shipment("#8002", "1050.00")],
            rzp_rows=[payment("#8002", "1050.00")],
        )
        self.assertEqual(len(summary.outward_lines), 1)
        line = summary.outward_lines[0]
        self.assertEqual(line.hsn_code, "620442")
        self.assertEqual(line.gst_rate_pct, Decimal("5.00"))

    def test_case_20_partial_cod_without_courier_row_books_sale(self) -> None:
        rows = shopify_order(
            "#8003",
            "2026-12-05",
            "1050.00",
            "50.00",
            status="partially_paid",
        )
        summary = _reconcile(rows=rows)
        codes = {e.code for e in summary.exceptions}
        self.assertIn("PARTIAL_COD_SPLIT_UNKNOWN", codes)
        self.assertEqual(len(summary.outward_lines), 1)
        self.assertEqual(summary.outward_lines[0].doc_no, "8003")
        self.assertIn("Sales_Revenue", _tb(summary))
        self.assertTrue(_balanced(summary))

    def test_case_21_affects_gst_return_classification(self) -> None:
        self.assertTrue(affects_gst_return("MISSING_BUYER_STATE"))
        self.assertTrue(affects_gst_return("SOMETHING_NEW"))
        self.assertFalse(affects_gst_return("PREPAID_UNSETTLED"))
        self.assertFalse(affects_gst_return("COD_SHORT_REMITTANCE"))
        self.assertFalse(affects_gst_return("RAZORPAY_MISSING_UTR"))
        self.assertFalse(affects_gst_return("UTR_DATE_MISMATCH"))
        self.assertFalse(affects_gst_return("SHIPROCKET_WEIGHT_DISCREPANCY"))
        self.assertFalse(affects_gst_return("PARTIAL_COD_SPLIT_UNKNOWN"))
        self.assertTrue(affects_gst_return("MIXED_RATE_REFUND_SPLIT"))

    def test_case_11_export_tax_choice_validation_rejects_unknown_value(self) -> None:
        rows = shopify_order(
            "#8004", "2026-12-05", "1000.00", "0.00", state="GA", country="US"
        )
        order = read_shopify_orders(shopify_csv(rows))[0]
        with self.assertRaises(ValidationError):
            type(order).model_validate(
                {**order.model_dump(), "export_choice": "invalid_choice"}
            )

class TestFixRoundOneSalesRules(unittest.TestCase):
    def test_full_product_codes_keep_known_catalog_rates(self) -> None:
        rows = shopify_order(
            "#8101",
            "2026-12-05",
            "2230.00",
            "230.00",
            lines=[
                ("Cotton Tee", "1050.00", "TEE-1", 1),
                ("Serum", "1180.00", "SER-1", 1),
            ],
        )
        overrides = {
            "TEE-1": _override("TEE-1", "61091000"),
            "SER-1": _override("SER-1", "33049990"),
        }
        summary = _reconcile(
            rows=rows,
            overrides=overrides,
            ship_rows=[shipment("#8101", "2230.00")],
            rzp_rows=[payment("#8101", "2230.00")],
        )
        self.assertNotIn(
            "ILLEGAL_GST_RATE_SLAB", {e.code for e in summary.exceptions}
        )
        self.assertEqual(len(summary.outward_lines), 2)
        by_key = {
            (line.gst_rate_pct, line.hsn_code): line for line in summary.outward_lines
        }
        self.assertEqual(set(by_key), {(Decimal("5.00"), "61091000"), (Decimal("18.00"), "33049990")})
        self.assertEqual(by_key[(Decimal("5.00"), "61091000")].taxable_value, Decimal("1000.00"))
        self.assertEqual(by_key[(Decimal("18.00"), "33049990")].taxable_value, Decimal("1000.00"))
        line_5 = by_key[(Decimal("5.00"), "61091000")]
        line_18 = by_key[(Decimal("18.00"), "33049990")]
        self.assertEqual(line_5.cgst + line_5.sgst + line_5.igst, Decimal("50.00"))
        self.assertEqual(line_5.cgst, Decimal("25.00"))
        self.assertEqual(line_5.sgst, Decimal("25.00"))
        self.assertEqual(line_18.cgst + line_18.sgst + line_18.igst, Decimal("180.00"))
        self.assertEqual(line_18.cgst, Decimal("90.00"))
        self.assertEqual(line_18.sgst, Decimal("90.00"))

    def test_four_digit_override_keeps_known_rate_and_founder_code(self) -> None:
        rows = shopify_order("#8102", "2026-12-05", "1050.00", "50.00")
        overrides = {"TEE-1": _override("TEE-1", "6109")}
        summary = _reconcile(
            rows=rows,
            overrides=overrides,
            ship_rows=[shipment("#8102", "1050.00")],
            rzp_rows=[payment("#8102", "1050.00")],
        )
        self.assertEqual(len(summary.outward_lines), 1)
        line = summary.outward_lines[0]
        self.assertEqual(line.hsn_code, "6109")
        self.assertEqual(line.gst_rate_pct, Decimal("5.00"))
        self.assertEqual(line.taxable_value, Decimal("1000.00"))

    def test_unknown_founder_code_still_reaches_return_with_taxed_rate(self) -> None:
        rows = shopify_order(
            "#8103",
            "2026-12-05",
            "1050.00",
            "50.00",
            Tax_1_Name="GST 5%",
            Tax_1_Value="50.00",
        )
        overrides = {"TEE-1": _override("TEE-1", "99999999")}
        summary = _reconcile(
            rows=rows,
            overrides=overrides,
            ship_rows=[shipment("#8103", "1050.00")],
            rzp_rows=[payment("#8103", "1050.00")],
        )
        self.assertNotIn(
            "ILLEGAL_GST_RATE_SLAB", {e.code for e in summary.exceptions}
        )
        self.assertEqual(len(summary.outward_lines), 1)
        line = summary.outward_lines[0]
        self.assertEqual(line.hsn_code, "99999999")
        self.assertEqual(line.gst_rate_pct, Decimal("5.00"))
        self.assertEqual(line.taxable_value, Decimal("1000.00"))

    def test_multi_hsn_same_rate_refund_has_no_mixed_rate_question(self) -> None:
        rows = shopify_order(
            "#8201",
            "2026-12-05",
            "2100.00",
            "100.00",
            status="partially_refunded",
            Refunded_Amount="1050.00",
            lines=[
                ("Cotton Tee", "1050.00", "TEE-1", 1),
                ("Cap", "1050.00", "CAP-1", 1),
            ],
        )
        overrides = {
            "TEE-1": _override("TEE-1", "610910"),
            "CAP-1": _override("CAP-1", "650500"),
        }
        summary = _reconcile(
            rows=rows,
            overrides=overrides,
            ship_rows=[shipment("#8201", "2100.00")],
        )
        self.assertNotIn(
            "MIXED_RATE_REFUND_SPLIT", {e.code for e in summary.exceptions}
        )
        cn = summary.credit_notes[0]
        self.assertEqual(len(cn.tax_lines), 2)
        self.assertEqual({tl.gst_rate_pct for tl in cn.tax_lines}, {Decimal("5.00")})
        self.assertEqual({tl.hsn_code for tl in cn.tax_lines}, {"610910", "650500"})
        self.assertEqual(
            sum((tl.taxable_value + tl.cgst + tl.sgst + tl.igst for tl in cn.tax_lines), ZERO),
            Decimal("1050.00"),
        )
        self.assertEqual(
            sum((tl.taxable_value for tl in cn.tax_lines), ZERO),
            Decimal("1000.00"),
        )

    def test_large_interstate_b2c_refund_goes_to_cdnur_b2cl(self) -> None:
        rows = shopify_order(
            "#8301",
            "2026-12-05",
            "157500.00",
            "7500.00",
            state="KA",
            status="partially_refunded",
            Refunded_Amount="11800.00",
            lines=[("Cotton Tee", "157500.00", "TEE-1", 1)],
        )
        overrides = {"TEE-1": _override("TEE-1", "650500")}
        summary = _reconcile(
            rows=rows,
            overrides=overrides,
            ship_rows=[shipment("#8301", "157500.00")],
        )
        self.assertEqual(len(summary.credit_notes), 1)
        self.assertEqual(summary.credit_notes[0].export_kind, "B2CL")
        ctx = _filing_context(summary)
        payload = ctx["prep"].gstr1_payload
        self.assertEqual(validate_gstn_gstr1_payload(payload), [])
        self.assertEqual(payload["b2cs"], [])
        self.assertEqual(len(payload["cdnur"]), 1)
        note = payload["cdnur"][0]
        self.assertEqual(note["typ"], "B2CL")
        self.assertEqual(note["ntty"], "C")
        self.assertEqual(note["val"], "11800.00")
        self.assertEqual(note["pos"], "29")

    def test_large_interstate_b2c_full_return_also_goes_to_cdnur_b2cl(self) -> None:
        rows = shopify_order(
            "#8302",
            "2026-12-05",
            "157500.00",
            "7500.00",
            state="KA",
            lines=[("Cotton Tee", "157500.00", "TEE-1", 1)],
        )
        overrides = {"TEE-1": _override("TEE-1", "650500")}
        summary = _reconcile(
            rows=rows,
            overrides=overrides,
            ship_rows=[
                shipment(
                    "#8302",
                    "157500.00",
                    status="RTO Delivered",
                    RTO_Delivered_Date="2026-12-12",
                )
            ],
        )
        self.assertEqual(summary.credit_notes[0].export_kind, "B2CL")
        ctx = _filing_context(summary)
        payload = ctx["prep"].gstr1_payload
        self.assertEqual(validate_gstn_gstr1_payload(payload), [])
        self.assertEqual(payload["b2cs"], [])
        self.assertEqual(len(payload["cdnur"]), 1)
        self.assertEqual(payload["cdnur"][0]["typ"], "B2CL")
        self.assertEqual(payload["cdnur"][0]["val"], "157500.00")

    def test_smaller_interstate_refund_still_nets_in_b2cs(self) -> None:
        rows = shopify_order(
            "#8303",
            "2026-12-05",
            "94500.00",
            "4500.00",
            state="KA",
            status="partially_refunded",
            Refunded_Amount="9450.00",
            lines=[("Cotton Tee", "94500.00", "TEE-1", 1)],
        )
        overrides = {"TEE-1": _override("TEE-1", "650500")}
        summary = _reconcile(
            rows=rows,
            overrides=overrides,
            ship_rows=[shipment("#8303", "94500.00")],
        )
        self.assertEqual(summary.credit_notes[0].export_kind, "")
        ctx = _filing_context(summary)
        payload = ctx["prep"].gstr1_payload
        self.assertEqual(validate_gstn_gstr1_payload(payload), [])
        self.assertEqual(payload["cdnur"], [])
        self.assertEqual(len(payload["b2cs"]), 1)
        self.assertEqual(payload["b2cs"][0]["txval"], "81000.00")
        self.assertEqual(payload["b2cs"][0]["iamt"], "4050.00")

    def test_old_12_percent_rate_after_gst2_warns_and_stays_outward(self) -> None:
        rows = shopify_order("#8401", "2026-12-05", "1120.00", "120.00")
        summary = _reconcile(
            rows=rows,
            ship_rows=[shipment("#8401", "1120.00")],
            rzp_rows=[payment("#8401", "1120.00")],
        )
        self.assertEqual(len(summary.outward_lines), 1)
        line = summary.outward_lines[0]
        self.assertEqual(line.gst_rate_pct, Decimal("12.00"))
        self.assertEqual(line.taxable_value, Decimal("1000.00"))
        old_ex = [e for e in summary.exceptions if e.code == "OLD_GST_RATE_CHARGED"]
        self.assertEqual(len(old_ex), 1)
        self.assertEqual(old_ex[0].severity, SafeEndState.NEEDS_REVIEW)
        self.assertEqual(old_ex[0].amount_diff, Decimal("120.00"))
        self.assertEqual(
            old_ex[0].narration,
            "Order #8401 charged 12% GST. For most goods this rate ended on "
            "22 September 2025. Check the tax settings in Shopify.",
        )
        self.assertFalse(affects_gst_return("OLD_GST_RATE_CHARGED"))
        self.assertEqual(summary.safe_end_state, SafeEndState.NEEDS_REVIEW)

        before_rows = shopify_order("#8402", "2025-09-05", "1120.00", "120.00")
        before = _reconcile(
            rows=before_rows,
            ship_rows=[shipment("#8402", "1120.00")],
            rzp_rows=[payment("#8402", "1120.00")],
        )
        self.assertEqual(len(before.outward_lines), 1)
        self.assertEqual(before.outward_lines[0].gst_rate_pct, Decimal("12.00"))
        self.assertNotIn(
            "OLD_GST_RATE_CHARGED", {e.code for e in before.exceptions}
        )

    def test_old_rate_warning_suppressed_when_tax_mismatch_raised(self) -> None:
        rows = shopify_order(
            "#8403",
            "2026-12-05",
            "1120.00",
            "120.00",
            lines=[("Cotton Tee", "1120.00", "TEE-1", 1)],
        )
        overrides = {"TEE-1": _override("TEE-1", "610910")}
        summary = _reconcile(
            rows=rows,
            overrides=overrides,
            ship_rows=[shipment("#8403", "1120.00")],
            rzp_rows=[payment("#8403", "1120.00")],
        )
        codes = {e.code for e in summary.exceptions}
        self.assertIn("TAX_RATE_MISMATCH", codes)
        self.assertNotIn("OLD_GST_RATE_CHARGED", codes)


class TestFilingApiCreditNoteEdges(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = WorkspaceStore(Path(self._tmp.name) / "rules_api.db")
        set_workspace_store(self.store)
        self.client = TestClient(app)
        token = self.client.get("/api/v1/security/csrf").json()["csrf_token"]
        self.headers = {"X-Lemon-CSRF": token}
        r_prof = self.client.post(
            "/api/v1/workspace/profile",
            headers=self.headers,
            json={
                "brand_name": "Rules API Brand",
                "brand_state": "MH",
                "brand_gstin": SELLER_GSTIN,
                "entity_type": "private_limited",
                "prior_fy_turnover_inr": "15000000.00",
            },
        )
        self.assertEqual(r_prof.status_code, 200, r_prof.text)

    def tearDown(self) -> None:
        set_workspace_store(None)
        self._tmp.cleanup()

    def test_invalid_buyer_gstin_credit_note_does_not_block_return(self) -> None:
        rows = shopify_order(
            "#2",
            "2026-12-05",
            "2100.00",
            "100.00",
            Notes="GSTIN: 27AABCF1234C1Z9",
        )
        ship = shipment(
            "#2",
            "2100.00",
            status="RTO Delivered",
            RTO_Delivered_Date="2026-12-12",
        )
        r_sales = self.client.post(
            "/api/v1/workspace/sales/save",
            headers=self.headers,
            json={
                "seller_state": "MH",
                "shopify_csv": shopify_csv(rows),
                "shiprocket_csv": shiprocket_csv([ship]),
                "razorpay_csv": "",
                "recon_date": "2026-12-31",
                "return_period": "122026",
            },
        )
        self.assertIn(r_sales.status_code, (200, 422), r_sales.text)
        r_prep = self.client.post(
            "/api/v1/filing/prepare/122026",
            headers=self.headers,
            json={"as_of_date": "2027-01-05"},
        )
        body = r_prep.json()
        codes = {e["code"] for e in body.get("exceptions", [])}
        self.assertNotIn("INVALID_OUTWARD_RECIPIENT_GSTIN", codes)
        self.assertNotEqual(body.get("safe_end_state"), "hard_integrity_block")
        self.assertTrue(body.get("gstr1_valid"))
        self.assertTrue(body.get("gstr3b_valid"))
        b2cs = body["gstr1_payload"].get("b2cs", [])
        self.assertEqual(
            sum((Decimal(str(row["txval"])) for row in b2cs), ZERO), ZERO
        )
        self.assertEqual(
            sum(
                (Decimal(str(row["cgst"])) + Decimal(str(row["sgst"])) for row in b2cs),
                ZERO,
            ),
            ZERO,
        )


if __name__ == "__main__":
    unittest.main()
