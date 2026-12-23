"""Sprint A5a tests: official GSTN GSTR-1/3B JSON, opening credit ledger, Tally XML & filing API."""

from __future__ import annotations

import json
import sqlite3
import tempfile
import time
import unittest
from defusedxml import ElementTree as ET
from datetime import date
from decimal import Decimal
from pathlib import Path

from fastapi.testclient import TestClient

from checks.fixed_day import hold_december_2026
from src.api.main import app, set_workspace_store
from src.db.migrations import LATEST_SCHEMA_VERSION, get_schema_version
from src.db.store import WorkspaceStore
from src.engine.gsp_bridge import compute_gstr3b_utilization, prepare_gsp_filing_bundle
from src.export.ca_pack import export_tally_prime_xml
from src.export.gstn_gstr1 import (
    build_gstn_gstr1_payload,
    dumps_gstn_gstr1_json,
    validate_gstn_gstr1_payload,
)
from src.export.gstn_gstr3b import (
    build_gstn_gstr3b_payload,
    compute_table_3_2_inter_sup,
    dumps_gstn_gstr3b_json,
    validate_gstn_gstr3b_payload,
)
from src.schema import (
    CompanyCreateRequest,
    EntityType,
    GSPAuthMode,
    GSPFilingPrepareRequest,
    GSPOutwardSupplyLine,
    GSTR2BTaxHeads,
    Posting,
    PurchaseBillDraft,
    SafeEndState,
    SalesReconSummary,
    Voucher,
)

ZERO = Decimal("0.00")
BRAND_GSTIN = "27AABCL1234C1Z4"
BUYER_GSTIN_MH = "27AABCP3322K1ZI"
VENDOR_GSTIN_GJ = "24AABCS4321D1ZZ"


def _line(**kwargs: object) -> GSPOutwardSupplyLine:
    defaults: dict[str, object] = {
        "doc_no": "INV-1",
        "supply_kind": "b2c",
        "recipient_gstin": "",
        "place_of_supply": "27",
        "hsn_code": "610910",
        "taxable_value": Decimal("1000.00"),
        "cgst": ZERO,
        "sgst": ZERO,
        "igst": ZERO,
        "doc_date": date(2026, 12, 5),
    }
    defaults.update(kwargs)
    return GSPOutwardSupplyLine(**defaults)  # type: ignore[arg-type]


def _sales_csvs(
    *,
    seller_state: str,
    order_prefix: int,
    month: int,
    day_start: int,
) -> tuple[str, str, str]:
    """Build deterministic Shopify + Shiprocket + Razorpay CSVs for real-company tests."""
    if seller_state == "MH":
        shopify_rows = [
            # B2B intra-state 5% GST: 1000 * 100 = 1,00,000 + 5,000
            (f"#{order_prefix}1", f"2026-{month:02d}-{day_start:02d} 10:00:00 +0530",
             "paid", "fulfilled", BUYER_GSTIN_MH, "Maharashtra",
             "100000.00", "5000.00", "105000.00", "1000.00", "100", "610910", "Notes"),
            # B2CL inter-state 18% GST > Rs 1,00,000
            (f"#{order_prefix}2", f"2026-{month:02d}-{day_start + 1:02d} 10:00:00 +0530",
             "paid", "fulfilled", "", "Karnataka",
             "100000.00", "18000.00", "118000.00", "100000.00", "1", "610910", ""),
            # B2CS intra-state 5% GST
            (f"#{order_prefix}3", f"2026-{month:02d}-{day_start + 2:02d} 10:00:00 +0530",
             "paid", "fulfilled", "", "Maharashtra",
             "2000.00", "100.00", "2100.00", "1000.00", "2", "610910", ""),
            # B2B intra-state RTO Delivered -> Credit Note
            (f"#{order_prefix}4", f"2026-{month:02d}-{day_start + 3:02d} 10:00:00 +0530",
             "paid", "fulfilled", BUYER_GSTIN_MH, "Maharashtra",
             "1000.00", "50.00", "1050.00", "1000.00", "1", "610910", ""),
        ]
    else:
        shopify_rows = [
            (f"#{order_prefix}1", f"2026-{month:02d}-{day_start:02d} 10:00:00 +0530",
             "paid", "fulfilled", "", "Karnataka",
             "1000.00", "50.00", "1050.00", "1000.00", "1", "610910", ""),
        ]
    shopify_header = (
        "Name,Created at,Financial Status,Fulfillment Status,Payment Method,Shipping Name,"
        "Shipping Province,Buyer GSTIN,Subtotal,Taxes,Total,Lineitem price,Lineitem quantity,"
        "Lineitem name,Lineitem sku,HSN,Currency,Notes\n"
    )
    shopify_lines = [shopify_header.rstrip("\n")]
    ship_header = (
        "Channel Order ID,AWB Code,Courier Company,Status,Payment Mode,Order Total,COD Amount,"
        "Remitted Amount,Remittance UTR,Remittance Date,Forward Freight,RTO Freight,"
        "Weight Discrepancy,Shipped Date,RTO Delivered Date"
    )
    ship_rows = [ship_header]
    rzp_header = (
        "entity_id,order_receipt,type,amount,fee,tax,credit,debit,settlement_utr,settled_at"
    )
    rzp_rows = [rzp_header]
    for idx, row in enumerate(shopify_rows, start=1):
        (
            oid, created, fin, ful, gstin, state, subtotal, taxes, total,
            price, qty, hsn, notes,
        ) = row
        shopify_lines.append(
            f"{oid},{created},{fin},{ful},Razorpay,Customer,{state},{gstin},"
            f"{subtotal},{taxes},{total},{price},{qty},Cotton Tee,TEE-1,{hsn},INR,{notes}"
        )
        is_rto = seller_state == "MH" and idx == 4
        ship_rows.append(
            f"{oid},AWB{order_prefix}{idx},Delhivery,"
            f"{'RTO Delivered' if is_rto else 'Delivered'},Prepaid,{total},0.00,0.00,,,"
            f"0.00,0.00,0.00,2026-{month:02d}-{day_start + idx - 1:02d},"
            f"{f'2026-{month:02d}-{day_start + 5:02d}' if is_rto else ''}"
        )
        rzp_rows.append(
            f"pay_{order_prefix}{idx},{oid},payment,{total},0.00,0.00,{total},0.00,"
            f"UTR{order_prefix}{idx},2026-{month:02d}-{day_start + idx:02d}"
        )
        if is_rto:
            rzp_rows.append(
                f"ref_{order_prefix}{idx},{oid},refund,{total},0.00,0.00,0.00,{total},"
                f"UTRR{order_prefix}{idx},2026-{month:02d}-{day_start + 6:02d}"
            )
    return "\n".join(shopify_lines), "\n".join(ship_rows), "\n".join(rzp_rows)


def _gstr2b_json_for_domestic_bill() -> str:
    return json.dumps(
        {
            "data": {
                "gstin": BRAND_GSTIN,
                "rtnprd": "122026",
                "docdata": {
                    "b2b": [
                        {
                            "ctin": VENDOR_GSTIN_GJ,
                            "trdnm": "Surat Looms",
                            "inv": [
                                {
                                    "inum": "SL-122026-01",
                                    "dt": "05-12-2026",
                                    "rev": "N",
                                    "itcavl": "Y",
                                    "txval": "20000.00",
                                    "igst": "1000.00",
                                    "cess": "0.00",
                                    "val": "21000.00",
                                }
                            ],
                        }
                    ]
                },
            }
        }
    )


setUpModule = hold_december_2026


class TestA5aGSTR1Schema(unittest.TestCase):
    def test_a_big_month_does_not_slow_the_return_down(self) -> None:
        # Every invoice number was compared with all others: 16,000 invoices took 10.6 s of
        # processor time, now 0.3 s.
        lines = [_line(doc_no=f"INV-{number:05d}") for number in range(16000)]
        start = time.process_time()
        payload = build_gstn_gstr1_payload(gstin=BRAND_GSTIN, fp="122026", lines=lines)
        self.assertLess(time.process_time() - start, 4)
        invoices = payload["doc_issue"]["doc_det"][0]["docs"]
        self.assertEqual(sum(row["totnum"] for row in invoices), 16000)

    def test_b2cl_b2cs_b2b_grouping_and_strict_tax_heads(self) -> None:
        lines = [
            # Inter-state B2C > Rs 1 lakh -> B2CL
            _line(
                doc_no="INV-B2CL-01",
                place_of_supply="29",
                taxable_value=Decimal("150000.00"),
                igst=Decimal("27000.00"),
            ),
            # Intra-state B2C > Rs 1 lakh MUST stay in b2cs INTRA
            _line(
                doc_no="INV-B2C-MH-BIG",
                place_of_supply="27",
                taxable_value=Decimal("150000.00"),
                cgst=Decimal("7500.00"),
                sgst=Decimal("7500.00"),
            ),
            # Inter-state B2C <= Rs 1 lakh stays in b2cs INTER
            _line(
                doc_no="INV-B2C-KA-SMALL",
                place_of_supply="29",
                taxable_value=Decimal("50000.00"),
                igst=Decimal("2500.00"),
            ),
            # Another inter-state B2C at same POS+rate with different HSN must merge in b2cs
            _line(
                doc_no="INV-B2C-KA-SMALL-2",
                place_of_supply="29",
                hsn_code="611020",
                taxable_value=Decimal("10000.00"),
                igst=Decimal("500.00"),
            ),
            # Inter-state B2B
            _line(
                doc_no="INV-B2B-01",
                supply_kind="b2b",
                recipient_gstin="29AABCK7788M1ZL",
                place_of_supply="29",
                taxable_value=Decimal("50000.00"),
                igst=Decimal("9000.00"),
            ),
            # Intra-state B2B
            _line(
                doc_no="INV-B2B-02",
                supply_kind="b2b",
                recipient_gstin=BUYER_GSTIN_MH,
                place_of_supply="27",
                taxable_value=Decimal("20000.00"),
                cgst=Decimal("1000.00"),
                sgst=Decimal("1000.00"),
            ),
        ]
        payload = build_gstn_gstr1_payload(
            gstin=BRAND_GSTIN,
            fp="122026",
            lines=lines,
            cancelled_doc_nos=["INV-B2B-02"],
        )
        self.assertEqual(validate_gstn_gstr1_payload(payload), [])
        self.assertEqual(payload["fp"], "122026")
        self.assertEqual(payload["version"], "GST3.2.2")

        # B2CL has only the inter-state > 1L invoice
        self.assertEqual(len(payload["b2cl"]), 1)
        b2cl_pos = payload["b2cl"][0]
        self.assertEqual(b2cl_pos["pos"], "29")
        self.assertEqual(len(b2cl_pos["inv"]), 1)
        b2cl_inv = b2cl_pos["inv"][0]
        self.assertEqual(b2cl_inv["inum"], "INV-B2CL-01")
        self.assertEqual(b2cl_inv["idt"], "05-12-2026")
        self.assertEqual(b2cl_inv["val"], "177000.00")
        det = b2cl_inv["itms"][0]["itm_det"]
        self.assertIn("iamt", det)
        self.assertNotIn("camt", det)
        self.assertNotIn("samt", det)

        # b2cs grouped by (pos, rt, sply_ty, typ), never by HSN
        b2cs = payload["b2cs"]
        self.assertTrue(all("hsn_sc" not in row for row in b2cs))
        intra_big = [r for r in b2cs if r["pos"] == "27" and r["sply_ty"] == "INTRA"]
        self.assertEqual(len(intra_big), 1)
        self.assertEqual(intra_big[0]["txval"], "150000.00")
        self.assertEqual(intra_big[0]["camt"], "7500.00")
        self.assertEqual(intra_big[0]["samt"], "7500.00")
        self.assertNotIn("iamt", intra_big[0])
        inter_small = [r for r in b2cs if r["pos"] == "29" and r["sply_ty"] == "INTER"]
        self.assertEqual(len(inter_small), 1)
        self.assertEqual(inter_small[0]["txval"], "60000.00")
        self.assertEqual(inter_small[0]["iamt"], "3000.00")
        self.assertEqual(inter_small[0]["rt"], "5")
        self.assertNotIn("camt", inter_small[0])

        # Nested b2b ctin -> inv -> itms -> itm_det with strict tax keys
        by_ctin = {grp["ctin"]: grp for grp in payload["b2b"]}
        inter_b2b = by_ctin["29AABCK7788M1ZL"]["inv"][0]
        self.assertEqual(inter_b2b["val"], "59000.00")
        self.assertEqual(inter_b2b["itms"][0]["num"], 1)
        self.assertIn("iamt", inter_b2b["itms"][0]["itm_det"])
        self.assertNotIn("camt", inter_b2b["itms"][0]["itm_det"])
        intra_b2b = by_ctin[BUYER_GSTIN_MH]["inv"][0]
        self.assertIn("camt", intra_b2b["itms"][0]["itm_det"])
        self.assertIn("samt", intra_b2b["itms"][0]["itm_det"])
        self.assertNotIn("iamt", intra_b2b["itms"][0]["itm_det"])

        # Table 13 doc_issue: 1 cancelled invoice reduces net_issue
        doc_det = {entry["doc_num"]: entry for entry in payload["doc_issue"]["doc_det"]}
        total_tot = sum(d["totnum"] for d in doc_det[1]["docs"])
        total_cancel = sum(d["cancel"] for d in doc_det[1]["docs"])
        total_net = sum(d["net_issue"] for d in doc_det[1]["docs"])
        self.assertEqual(total_tot - total_cancel, total_net)
        self.assertEqual(total_cancel, 1)

    def test_cdnr_cdnur_exp_hsn_and_serializer(self) -> None:
        lines = [
            _line(
                doc_no="CN-REG-01",
                supply_kind="cdnr_credit_note",
                recipient_gstin=BUYER_GSTIN_MH,
                place_of_supply="27",
                taxable_value=Decimal("2000.00"),
                cgst=Decimal("100.00"),
                sgst=Decimal("100.00"),
            ),
            _line(
                doc_no="DN-REG-01",
                supply_kind="cdnr_debit_note",
                recipient_gstin=BUYER_GSTIN_MH,
                place_of_supply="27",
                taxable_value=Decimal("1000.00"),
                cgst=Decimal("50.00"),
                sgst=Decimal("50.00"),
                quantity=Decimal("2"),
            ),
            _line(
                doc_no="CN-UNREG-B2CL",
                supply_kind="cdnur_credit_note",
                place_of_supply="29",
                cdnur_typ="B2CL",
                taxable_value=Decimal("120000.00"),
                igst=Decimal("21600.00"),
            ),
            _line(
                doc_no="EXP-WPAY-01",
                supply_kind="exp_wp",
                place_of_supply="96",
                taxable_value=Decimal("50000.00"),
                igst=Decimal("9000.00"),
            ),
            _line(
                doc_no="EXP-WOPAY-01",
                supply_kind="exp_wop",
                place_of_supply="",
                taxable_value=Decimal("40000.00"),
            ),
            _line(
                doc_no="SVC-01",
                place_of_supply="27",
                hsn_code="998314",
                taxable_value=Decimal("10000.00"),
                cgst=Decimal("900.00"),
                sgst=Decimal("900.00"),
            ),
        ]
        payload = build_gstn_gstr1_payload(gstin=BRAND_GSTIN, fp="122026", lines=lines)
        self.assertEqual(validate_gstn_gstr1_payload(payload), [])
        self.assertEqual(len(payload["cdnr"]), 1)
        notes = payload["cdnr"][0]["nt"]
        self.assertEqual({n["ntty"] for n in notes}, {"C", "D"})
        self.assertEqual(len(payload["cdnur"]), 1)
        self.assertEqual(payload["cdnur"][0]["typ"], "B2CL")
        self.assertEqual(payload["cdnur"][0]["pos"], "29")
        exp_map = {grp["exp_typ"]: grp for grp in payload["exp"]}
        self.assertIn("WPAY", exp_map)
        self.assertIn("WOPAY", exp_map)
        self.assertEqual(exp_map["WPAY"]["inv"][0]["val"], "59000.00")

        all_hsn = payload["hsn"]["hsn_b2b"] + payload["hsn"]["hsn_b2c"]
        sac_row = [r for r in all_hsn if r["hsn_sc"] == "998314"][0]
        self.assertEqual(sac_row["uqc"], "NA")
        self.assertEqual(sac_row["qty"], "0.00")
        goods_row = [r for r in all_hsn if r["hsn_sc"] == "610910"][0]
        self.assertEqual(goods_row["uqc"], "PCS")
        self.assertNotEqual(goods_row["qty"], "0.00")
        for row in all_hsn:
            self.assertIn("rt", row)
            self.assertIn("txval", row)

        json_text = dumps_gstn_gstr1_json(payload)
        self.assertIn('"txval": 50000.00', json_text)
        self.assertIn('"rt": 18', json_text)
        parsed = json.loads(json_text, parse_float=Decimal)
        self.assertEqual(parsed["exp"][1]["inv"][0]["itms"][0]["txval"], Decimal("50000.00"))
        self.assertEqual(validate_gstn_gstr1_payload(parsed), [])

    def test_table13_cancelled_only_docs_multiline_b2cl_and_debit_note_cdnur(self) -> None:
        # Multi-line inter-state B2C invoice combined value > Rs 1L must route to B2CL
        lines = [
            _line(
                doc_no="INV-MULTI-B2CL",
                place_of_supply="29",
                taxable_value=Decimal("60000.00"),
                igst=Decimal("10800.00"),
            ),
            _line(
                doc_no="INV-MULTI-B2CL",
                place_of_supply="29",
                taxable_value=Decimal("50000.00"),
                igst=Decimal("9000.00"),
            ),
            _line(
                doc_no="INV-NORMAL",
                place_of_supply="27",
                taxable_value=Decimal("1000.00"),
                cgst=Decimal("25.00"),
                sgst=Decimal("25.00"),
            ),
            # Unregistered inter-state B2CL debit note > Rs 1L routes to cdnur
            _line(
                doc_no="DN-B2CL-1",
                supply_kind="cdnr_debit_note",
                place_of_supply="29",
                taxable_value=Decimal("150000.00"),
                igst=Decimal("27000.00"),
            ),
        ]
        payload = build_gstn_gstr1_payload(
            gstin=BRAND_GSTIN,
            fp="122026",
            lines=lines,
            cancelled_doc_nos=["INV-CANCELLED-9", "CN-2627-0099"],
        )
        self.assertEqual(validate_gstn_gstr1_payload(payload), [])
        self.assertEqual(len(payload["b2cl"]), 1)
        multi = payload["b2cl"][0]["inv"][0]
        self.assertEqual(multi["inum"], "INV-MULTI-B2CL")
        self.assertEqual(multi["val"], "129800.00")
        self.assertEqual(len(multi["itms"]), 1)
        self.assertEqual(multi["itms"][0]["itm_det"]["rt"], "18")
        self.assertEqual(multi["itms"][0]["itm_det"]["txval"], "110000.00")
        self.assertEqual(multi["itms"][0]["itm_det"]["iamt"], "19800.00")
        self.assertEqual(len(payload["cdnur"]), 1)
        self.assertEqual(payload["cdnur"][0]["ntty"], "D")
        self.assertEqual(payload["cdnur"][0]["typ"], "B2CL")

        doc_det = {entry["doc_num"]: entry for entry in payload["doc_issue"]["doc_det"]}
        inv_docs = doc_det[1]["docs"]
        cancelled_series = [d for d in inv_docs if d["from"] == "INV-CANCELLED-9"]
        self.assertEqual(len(cancelled_series), 1)
        self.assertEqual(cancelled_series[0]["totnum"], 1)
        self.assertEqual(cancelled_series[0]["cancel"], 1)
        self.assertEqual(cancelled_series[0]["net_issue"], 0)
        active_series = [d for d in inv_docs if d["from"] == "INV-MULTI-B2CL"]
        self.assertEqual(active_series[0]["totnum"], 1)
        self.assertEqual(active_series[0]["cancel"], 0)
        self.assertEqual(active_series[0]["net_issue"], 1)
        cn_docs = doc_det[5]["docs"]
        self.assertTrue(any(d["cancel"] == 1 and d["net_issue"] == 0 for d in cn_docs))

    def test_gstr1_validator_mutations(self) -> None:
        payload = build_gstn_gstr1_payload(
            gstin=BRAND_GSTIN,
            fp="122026",
            lines=[
                _line(
                    doc_no="INV-B2CL-01",
                    place_of_supply="29",
                    taxable_value=Decimal("150000.00"),
                    igst=Decimal("27000.00"),
                ),
                _line(
                    doc_no="INV-B2B-01",
                    supply_kind="b2b",
                    recipient_gstin="29AABCK7788M1ZL",
                    place_of_supply="29",
                    hsn_code="998314",
                    taxable_value=Decimal("10000.00"),
                    igst=Decimal("1800.00"),
                ),
            ],
        )
        self.assertEqual(validate_gstn_gstr1_payload(payload), [])

        missing_fp = json.loads(json.dumps(payload))
        missing_fp.pop("fp")
        self.assertTrue(validate_gstn_gstr1_payload(missing_fp))

        low_b2cl = json.loads(json.dumps(payload))
        low_b2cl["b2cl"][0]["inv"][0]["val"] = "90000.00"
        self.assertTrue(any("100000" in e for e in validate_gstn_gstr1_payload(low_b2cl)))

        mixed = json.loads(json.dumps(payload))
        mixed["b2b"][0]["inv"][0]["itms"][0]["itm_det"]["camt"] = "900.00"
        self.assertTrue(
            any("mix iamt" in e for e in validate_gstn_gstr1_payload(mixed))
        )

        bad_doc = json.loads(json.dumps(payload))
        bad_doc["doc_issue"]["doc_det"][0]["docs"][0]["net_issue"] = "99"
        self.assertTrue(
            any("net_issue" in e for e in validate_gstn_gstr1_payload(bad_doc))
        )

        bad_sac = json.loads(json.dumps(payload))
        bad_sac["hsn"]["hsn_b2b"][0]["uqc"] = "PCS"
        self.assertTrue(
            any("SAC 99xx" in e for e in validate_gstn_gstr1_payload(bad_sac))
        )


class TestA5aGSTR3BAndCreditLedger(unittest.TestCase):
    def test_table_3_2_inter_sup_and_official_payload(self) -> None:
        lines = [
            _line(
                doc_no="B2CL-1",
                place_of_supply="29",
                taxable_value=Decimal("150000.00"),
                igst=Decimal("27000.00"),
            ),
            _line(
                doc_no="B2C-KA-SMALL",
                place_of_supply="29",
                taxable_value=Decimal("50000.00"),
                igst=Decimal("2500.00"),
            ),
            _line(
                doc_no="CN-KA-1",
                supply_kind="cdnr_credit_note",
                place_of_supply="29",
                taxable_value=Decimal("10000.00"),
                igst=Decimal("500.00"),
            ),
            _line(
                doc_no="DN-KA-1",
                supply_kind="cdnur_debit_note",
                place_of_supply="29",
                cdnur_typ="B2CL",
                taxable_value=Decimal("5000.00"),
                igst=Decimal("900.00"),
            ),
            # Intra-state B2C must NOT appear in Table 3.2
            _line(
                doc_no="B2C-MH-1",
                place_of_supply="27",
                taxable_value=Decimal("20000.00"),
                cgst=Decimal("500.00"),
                sgst=Decimal("500.00"),
            ),
            # Export must NOT appear in Table 3.2
            _line(
                doc_no="EXP-1",
                supply_kind="exp_wop",
                place_of_supply="96",
                taxable_value=Decimal("40000.00"),
            ),
        ]
        inter = compute_table_3_2_inter_sup(lines, "27")
        self.assertEqual(len(inter["unreg_details"]), 1)
        row = inter["unreg_details"][0]
        self.assertEqual(row["pos"], "29")
        self.assertEqual(row["txval"], "195000.00")
        self.assertEqual(row["iamt"], "29900.00")
        self.assertEqual(inter["comp_details"], [])
        self.assertEqual(inter["uin_details"], [])

        util = compute_gstr3b_utilization(
            output_igst=Decimal("18000.00"),
            output_cgst=Decimal("2500.00"),
            output_sgst=Decimal("2500.00"),
            rcm_igst=Decimal("1530.00"),
            itc_igst=Decimal("2530.00"),
            itc_cgst=Decimal("500.00"),
            itc_sgst=Decimal("500.00"),
            table_4a3_rcm_itc=Decimal("1530.00"),
            table_4a5_eligible_itc=Decimal("2000.00"),
            opening_itc_igst=Decimal("2000.00"),
            opening_itc_cgst=Decimal("500.00"),
            opening_itc_sgst=Decimal("200.00"),
        )
        self.assertEqual(util.opening_itc_igst, Decimal("2000.00"))
        self.assertEqual(util.igst_itc_used_for_igst, Decimal("4530.00"))
        self.assertEqual(util.igst_itc_used_for_cgst, ZERO)
        self.assertEqual(util.igst_itc_used_for_sgst, ZERO)
        self.assertEqual(util.cgst_itc_used_for_igst, Decimal("1000.00"))
        self.assertEqual(util.cgst_itc_used_for_cgst, ZERO)
        self.assertEqual(util.sgst_itc_used_for_igst, Decimal("700.00"))
        self.assertEqual(util.sgst_itc_used_for_sgst, ZERO)
        self.assertEqual(util.cash_payable_igst, Decimal("11770.00"))
        self.assertEqual(util.cash_payable_cgst, Decimal("2500.00"))
        self.assertEqual(util.cash_payable_sgst, Decimal("2500.00"))
        self.assertEqual(util.cash_payable_rcm_igst, Decimal("1530.00"))
        self.assertEqual(util.total_cash_payable, Decimal("18300.00"))
        self.assertNotIn("cgst_itc_used_for_sgst", util.model_dump())
        self.assertNotIn("sgst_itc_used_for_cgst", util.model_dump())

        payload = build_gstn_gstr3b_payload(
            gstin=BRAND_GSTIN,
            ret_period="122026",
            utilization=util,
            osup_det_txval=Decimal("220000.00"),
            osup_det_igst=Decimal("29900.00"),
            osup_det_cgst=Decimal("2500.00"),
            osup_det_sgst=Decimal("2500.00"),
            osup_zero_txval=Decimal("40000.00"),
            osup_nil_exmp_txval=Decimal("5000.00"),
            isup_rev_txval=Decimal("8500.00"),
            isup_rev_igst=Decimal("1530.00"),
            osup_nongst_txval=Decimal("1000.00"),
            inter_sup=inter,
            itc_4a3_isrc=GSTR2BTaxHeads(igst=Decimal("1530.00")),
            itc_4a5_oth=GSTR2BTaxHeads(igst=Decimal("1000.00"), cgst=ZERO, sgst=ZERO),
        )
        self.assertEqual(validate_gstn_gstr3b_payload(payload), [])
        self.assertIn("osup_det", payload["sup_details"])
        self.assertIn("osup_zero", payload["sup_details"])
        self.assertIn("osup_nil_exmp", payload["sup_details"])
        self.assertIn("isup_rev", payload["sup_details"])
        self.assertIn("osup_nongst", payload["sup_details"])
        self.assertEqual(payload["inter_sup"]["unreg_details"][0]["pos"], "29")
        avl = {row["ty"]: row for row in payload["itc_elg"]["itc_avl"]}
        self.assertEqual(set(avl), {"IMPG", "IMPS", "ISRC", "ISD", "OTH"})
        self.assertEqual(avl["ISRC"]["iamt"], "1530.00")
        self.assertEqual(avl["OTH"]["iamt"], "1000.00")
        self.assertEqual(payload["itc_elg"]["itc_net"]["iamt"], "2530.00")
        self.assertEqual(payload["tx_pmt"]["pditc"]["c_pdi"], "1000.00")
        self.assertEqual(payload["tx_pmt"]["pditc"]["c_pdc"], "0.00")
        self.assertEqual(payload["tx_pmt"]["pditc"]["s_pdi"], "700.00")
        self.assertEqual(payload["tx_pmt"]["credit_ledger_summary"]["opening"]["igst"], "2000.00")

        json_text = dumps_gstn_gstr3b_json(payload)
        self.assertIn('"txval": 220000.00', json_text)
        parsed = json.loads(json_text, parse_float=Decimal)
        self.assertEqual(parsed["sup_details"]["osup_det"]["txval"], Decimal("220000.00"))
        self.assertEqual(validate_gstn_gstr3b_payload(parsed), [])

    def test_export_wpay_igst_sec17_4d1_heads_negative_itc_net_and_serializer(self) -> None:
        # 1. Export WPAY IGST (3.1(b)) must be included in utilization / tx_pmt, not 3.1(a)
        prep_exp = prepare_gsp_filing_bundle(
            GSPFilingPrepareRequest(
                taxpayer_gstin=BRAND_GSTIN,
                entity_type=EntityType.PROPRIETORSHIP,
                return_period="122026",
                auth_mode=GSPAuthMode.EVC_OTP,
                outward_lines=[
                    _line(
                        doc_no="INV-DOM-1",
                        place_of_supply="27",
                        taxable_value=Decimal("1000.00"),
                        cgst=Decimal("25.00"),
                        sgst=Decimal("25.00"),
                    ),
                    _line(
                        doc_no="EXP-WPAY-1",
                        supply_kind="exp_wp",
                        place_of_supply="96",
                        taxable_value=Decimal("100000.00"),
                        igst=Decimal("18000.00"),
                    ),
                ],
                opening_itc_igst=Decimal("2000.00"),
            )
        )
        self.assertEqual(prep_exp.gstr3b_utilization.output_igst, Decimal("18000.00"))
        self.assertEqual(prep_exp.gstr3b_utilization.cash_payable_igst, Decimal("16000.00"))
        self.assertEqual(prep_exp.gstr3b_utilization.total_cash_payable, Decimal("16050.00"))
        g3b_exp = prep_exp.gstr3b_payload
        self.assertEqual(validate_gstn_gstr3b_payload(g3b_exp), [])
        self.assertEqual(g3b_exp["sup_details"]["osup_det"]["iamt"], "0.00")
        self.assertEqual(g3b_exp["sup_details"]["osup_zero"]["iamt"], "18000.00")
        self.assertEqual(g3b_exp["sup_details"]["osup_zero"]["txval"], "100000.00")
        self.assertEqual(
            g3b_exp["tx_pmt"]["tx_py"]["other_than_rcm"]["igst"], "18000.00"
        )

        # 2. IMS Sec 17(5) intra-state CGST 105 + SGST 105 must show in 4(A)(5) and reverse in 4(B)(1)
        prep_sec17 = prepare_gsp_filing_bundle(
            GSPFilingPrepareRequest(
                taxpayer_gstin=BRAND_GSTIN,
                entity_type=EntityType.PROPRIETORSHIP,
                return_period="122026",
                auth_mode=GSPAuthMode.EVC_OTP,
                ims_records=[
                    {
                        "ims_id": "IMS-SPICE-1",
                        "supplier_gstin": "27AABCG5544H1ZM",
                        "supplier_name": "Spice Garden",
                        "invoice_no": "SPICE-1",
                        "invoice_date": "2026-12-08",
                        "doc_type": "b2b_invoice",
                        "taxable_value": "1000.00",
                        "cgst": "105.00",
                        "sgst": "105.00",
                        "igst": "0.00",
                        "books_matched": True,
                        "sec_17_5_ineligible": True,
                        "action": "accept",
                    }
                ],
            )
        )
        # Backward-compatible legacy 4(D)(1) fields still expose the blocked amount.
        self.assertEqual(prep_sec17.ims_summary.table_4d1_igst, ZERO)
        self.assertEqual(prep_sec17.ims_summary.table_4d1_cgst, Decimal("105.00"))
        self.assertEqual(prep_sec17.ims_summary.table_4d1_sgst, Decimal("105.00"))
        self.assertEqual(
            prep_sec17.ims_summary.table_4b1_sec_17_5_reversal, Decimal("210.00")
        )
        g3b_sec17 = prep_sec17.gstr3b_payload["itc_elg"]
        avl_rows = {r["ty"]: r for r in g3b_sec17["itc_avl"]}
        self.assertEqual(avl_rows["OTH"]["camt"], "105.00")
        self.assertEqual(avl_rows["OTH"]["samt"], "105.00")
        rev_rows = {r["ty"]: r for r in g3b_sec17["itc_rev"]}
        self.assertEqual(rev_rows["RUL"]["camt"], "105.00")
        self.assertEqual(rev_rows["RUL"]["samt"], "105.00")
        self.assertEqual(g3b_sec17["itc_net"]["camt"], "0.00")
        self.assertEqual(g3b_sec17["itc_net"]["samt"], "0.00")
        inelig_rows = prep_sec17.gstr3b_payload["itc_elg"]["itc_inelg"]
        rul_row = [r for r in inelig_rows if r["ty"] == "RUL"][0]
        self.assertEqual(rul_row["iamt"], "0.00")
        self.assertEqual(rul_row["camt"], "0.00")
        self.assertEqual(rul_row["samt"], "0.00")
        self.assertEqual(validate_gstn_gstr3b_payload(prep_sec17.gstr3b_payload), [])

        # 3. Negative Table 4(C) itc_net is legal; inter_sup iamt cap is enforced
        util_neg = compute_gstr3b_utilization(
            output_igst=ZERO,
            output_cgst=ZERO,
            output_sgst=ZERO,
            rcm_igst=ZERO,
            itc_igst=ZERO,
            itc_cgst=ZERO,
            itc_sgst=ZERO,
            table_4a3_rcm_itc=ZERO,
            table_4a5_eligible_itc=ZERO,
            table_4b2_reversal=Decimal("100.00"),
            table_4b2_igst_reversal=Decimal("100.00"),
        )
        neg_payload = build_gstn_gstr3b_payload(
            gstin=BRAND_GSTIN,
            ret_period="122026",
            utilization=util_neg,
            osup_det_txval=ZERO,
            osup_det_igst=ZERO,
            osup_det_cgst=ZERO,
            osup_det_sgst=ZERO,
            itc_4b2_oth=GSTR2BTaxHeads(igst=Decimal("100.00")),
        )
        self.assertEqual(neg_payload["itc_elg"]["itc_net"]["iamt"], "-100.00")
        self.assertEqual(validate_gstn_gstr3b_payload(neg_payload), [])

        bad_inter_payload = build_gstn_gstr3b_payload(
            gstin=BRAND_GSTIN,
            ret_period="122026",
            utilization=util_neg,
            osup_det_txval=Decimal("1000.00"),
            osup_det_igst=Decimal("50.00"),
            osup_det_cgst=ZERO,
            osup_det_sgst=ZERO,
            inter_sup={
                "unreg_details": [{"pos": "29", "txval": "1000.00", "iamt": "60.00"}],
                "comp_details": [],
                "uin_details": [],
            },
        )
        self.assertTrue(
            any(
                "inter_sup total iamt" in e
                for e in validate_gstn_gstr3b_payload(bad_inter_payload)
            )
        )

        util_num = compute_gstr3b_utilization(
            output_igst=Decimal("1000.00"),
            output_cgst=ZERO,
            output_sgst=ZERO,
            rcm_igst=ZERO,
            itc_igst=Decimal("200.00"),
            itc_cgst=ZERO,
            itc_sgst=ZERO,
            table_4a3_rcm_itc=ZERO,
            table_4a5_eligible_itc=Decimal("200.00"),
            opening_itc_igst=Decimal("100.00"),
        )
        num_payload = build_gstn_gstr3b_payload(
            gstin=BRAND_GSTIN,
            ret_period="122026",
            utilization=util_num,
            osup_det_txval=Decimal("1000.00"),
            osup_det_igst=Decimal("1000.00"),
            osup_det_cgst=ZERO,
            osup_det_sgst=ZERO,
        )
        num_text = dumps_gstn_gstr3b_json(num_payload)
        self.assertIn('"i_pdi": 300.00', num_text)
        self.assertIn('"opening": {', num_text)
        parsed_num = json.loads(num_text, parse_float=Decimal)
        self.assertEqual(
            parsed_num["tx_pmt"]["pditc"]["i_pdi"], Decimal("300.00")
        )
        self.assertEqual(
            parsed_num["tx_pmt"]["credit_ledger_summary"]["opening"]["igst"],
            Decimal("100.00"),
        )

    def test_gstr3b_validator_and_rcm_cash_opening_ledger(self) -> None:
        util = compute_gstr3b_utilization(
            output_igst=Decimal("1000.00"),
            output_cgst=Decimal("2000.00"),
            output_sgst=Decimal("2000.00"),
            rcm_igst=Decimal("500.00"),
            itc_igst=Decimal("4000.00"),
            itc_cgst=Decimal("2000.00"),
            itc_sgst=Decimal("500.00"),
            table_4a3_rcm_itc=Decimal("500.00"),
            table_4a5_eligible_itc=Decimal("6000.00"),
        )
        self.assertEqual(util.cash_payable_sgst, Decimal("500.00"))
        self.assertEqual(util.closing_itc_cgst, Decimal("2000.00"))
        self.assertEqual(util.sgst_itc_used_for_igst, ZERO)
        self.assertEqual(util.sgst_itc_used_for_sgst, Decimal("500.00"))
        payload = build_gstn_gstr3b_payload(
            gstin=BRAND_GSTIN,
            ret_period="122026",
            utilization=util,
            osup_det_txval=Decimal("10000.00"),
            osup_det_igst=Decimal("1000.00"),
            osup_det_cgst=Decimal("2000.00"),
            osup_det_sgst=Decimal("2000.00"),
        )
        self.assertEqual(validate_gstn_gstr3b_payload(payload), [])

        bad_net = json.loads(json.dumps(payload))
        bad_net["itc_elg"]["itc_net"]["iamt"] = "1.00"
        self.assertTrue(any("itc_net" in e for e in validate_gstn_gstr3b_payload(bad_net)))

        bad_inter = json.loads(json.dumps(payload))
        bad_inter["inter_sup"]["unreg_details"] = [
            {"pos": "29", "txval": "999999.00", "iamt": "0.00"}
        ]
        self.assertTrue(
            any("exceeds" in e for e in validate_gstn_gstr3b_payload(bad_inter))
        )

        missing_avl = json.loads(json.dumps(payload))
        missing_avl["itc_elg"]["itc_avl"] = missing_avl["itc_elg"]["itc_avl"][:1]
        self.assertTrue(
            any("missing required head" in e for e in validate_gstn_gstr3b_payload(missing_avl))
        )

        bad_cross = json.loads(json.dumps(payload))
        bad_cross["tx_pmt"]["pditc"]["c_pds"] = "10.00"
        self.assertTrue(
            any("cross-utilized" in e for e in validate_gstn_gstr3b_payload(bad_cross))
        )

        # Engine-level opening credit ledger + RCM cash rule
        prep = prepare_gsp_filing_bundle(
            GSPFilingPrepareRequest(
                taxpayer_gstin=BRAND_GSTIN,
                entity_type=EntityType.PROPRIETORSHIP,
                return_period="122026",
                auth_mode=GSPAuthMode.EVC_OTP,
                outward_lines=[
                    _line(
                        doc_no="INV-1",
                        place_of_supply="27",
                        taxable_value=Decimal("10000.00"),
                        cgst=Decimal("250.00"),
                        sgst=Decimal("250.00"),
                    )
                ],
                rcm_taxable_value=Decimal("1000.00"),
                rcm_igst=Decimal("180.00"),
                opening_itc_cgst=Decimal("500.00"),
                opening_itc_sgst=Decimal("500.00"),
            )
        )
        # Opening CGST/SGST covers output CGST/SGST; RCM IGST still paid 100% in cash.
        self.assertEqual(prep.gstr3b_utilization.cash_payable_cgst, ZERO)
        self.assertEqual(prep.gstr3b_utilization.cash_payable_sgst, ZERO)
        self.assertEqual(prep.gstr3b_utilization.cash_payable_rcm_igst, Decimal("180.00"))
        self.assertEqual(prep.gstr3b_utilization.total_cash_payable, Decimal("180.00"))
        self.assertEqual(prep.gstr3b_utilization.opening_itc_cgst, Decimal("500.00"))
        # Rule 88A exhausts IGST ITC (including RCM credit) on CGST before CGST ITC.
        self.assertEqual(prep.gstr3b_utilization.igst_itc_used_for_cgst, Decimal("180.00"))
        self.assertEqual(prep.gstr3b_utilization.cgst_itc_used_for_igst, ZERO)
        self.assertEqual(prep.gstr3b_utilization.cgst_itc_used_for_cgst, Decimal("70.00"))
        self.assertEqual(prep.gstr3b_utilization.sgst_itc_used_for_igst, ZERO)
        self.assertEqual(prep.gstr3b_utilization.sgst_itc_used_for_sgst, Decimal("250.00"))
        self.assertEqual(prep.gstr3b_utilization.closing_itc_cgst, Decimal("430.00"))
        self.assertEqual(prep.gstr3b_utilization.closing_itc_sgst, Decimal("250.00"))


class TestA5aTallyPrimeXML(unittest.TestCase):
    def _vouchers(self) -> list[Voucher]:
        return [
            Voucher(
                posting_date=date(2026, 12, 5),
                purpose="Shopify Sale Invoice #2001",
                lines=(
                    Posting(account="Bank_Account", dr=Decimal("1050.00")),
                    Posting(account="Sales_Revenue", cr=Decimal("1000.00")),
                    Posting(account="Output_IGST", cr=Decimal("50.00")),
                ),
            ),
            Voucher(
                posting_date=date(2026, 12, 6),
                purpose="Purchase Bill SL-122026-01",
                lines=(
                    Posting(account="Inventory_Goods", dr=Decimal("1000.00")),
                    Posting(account="Input_GST_ITC_Goods", dr=Decimal("50.00")),
                    Posting(account="Accounts_Payable_Surat", cr=Decimal("1050.00")),
                ),
            ),
            Voucher(
                posting_date=date(2026, 12, 11),
                purpose="RTO Credit Note CN-2627-12-0001 for #2004",
                lines=(
                    Posting(account="Sales_Returns_RTO", dr=Decimal("1000.00")),
                    Posting(account="Output_CGST", dr=Decimal("25.00")),
                    Posting(account="Output_SGST", dr=Decimal("25.00")),
                    Posting(account="Customer_Refund_Payable", cr=Decimal("1050.00")),
                ),
            ),
            Voucher(
                posting_date=date(2026, 12, 12),
                purpose="Razorpay Remittance UTR2001",
                lines=(
                    Posting(account="Bank_Account", dr=Decimal("1000.00")),
                    Posting(account="Razorpay_Clearing_Asset", cr=Decimal("1000.00")),
                ),
            ),
            Voucher(
                posting_date=date(2026, 12, 13),
                purpose="Vendor Payment to Surat Looms",
                lines=(
                    Posting(account="Accounts_Payable_Surat", dr=Decimal("1000.00")),
                    Posting(account="Bank_Account", cr=Decimal("1000.00")),
                ),
            ),
            Voucher(
                posting_date=date(2026, 12, 14),
                purpose="Monthly Provision Adjustment",
                lines=(
                    Posting(account="Depreciation_Expense", dr=Decimal("500.00")),
                    Posting(account="Accumulated_Depreciation", cr=Decimal("500.00")),
                ),
            ),
        ]

    def test_masters_parent_groups_guid_and_voucher_types(self) -> None:
        vouchers = self._vouchers()
        xml_text = export_tally_prime_xml(vouchers, company_id="co-a")
        xml_again = export_tally_prime_xml(vouchers, company_id="co-a")
        self.assertEqual(xml_text, xml_again)

        root = ET.fromstring(xml_text)
        request_data = root.find(".//REQUESTDATA")
        assert request_data is not None
        seen_voucher = False
        ledgers: dict[str, ET.Element] = {}
        v_nodes: list[ET.Element] = []
        for msg in request_data.findall("TALLYMESSAGE"):
            ledger = msg.find("LEDGER")
            voucher = msg.find("VOUCHER")
            if ledger is not None:
                self.assertFalse(seen_voucher, "LEDGER masters must appear before VOUCHER nodes.")
                self.assertEqual(ledger.attrib.get("ACTION"), "Create")
                name = ledger.attrib.get("NAME", "")
                ledgers[name] = ledger
            if voucher is not None:
                seen_voucher = True
                v_nodes.append(voucher)

        expected_parents = {
            "Bank_Account": "Bank Accounts",
            "Sales_Revenue": "Sales Accounts",
            "Sales_Returns_RTO": "Sales Accounts",
            "Output_IGST": "Duties & Taxes",
            "Output_CGST": "Duties & Taxes",
            "Output_SGST": "Duties & Taxes",
            "Input_GST_ITC_Goods": "Duties & Taxes",
            "Inventory_Goods": "Purchase Accounts",
            "Accounts_Payable_Surat": "Sundry Creditors",
            "Razorpay_Clearing_Asset": "Sundry Debtors",
            "Customer_Refund_Payable": "Sundry Creditors",
            "Depreciation_Expense": "Indirect Expenses",
            "Accumulated_Depreciation": "Indirect Expenses",
        }
        for name, parent in expected_parents.items():
            self.assertIn(name, ledgers)
            self.assertEqual(ledgers[name].findtext("PARENT"), parent)
            self.assertEqual(ledgers[name].findtext("AFFECTSSTOCK"), "No")
        self.assertEqual(ledgers["Output_IGST"].findtext("TAXTYPE"), "GST")
        self.assertEqual(ledgers["Output_IGST"].findtext("GSTDUTYHEAD"), "Integrated Tax")
        self.assertEqual(ledgers["Output_CGST"].findtext("GSTDUTYHEAD"), "Central Tax")
        self.assertEqual(ledgers["Output_SGST"].findtext("GSTDUTYHEAD"), "State Tax")
        self.assertEqual(ledgers["Sales_Revenue"].findtext("ISGSTAPPLICABLE"), "Applicable")
        self.assertEqual(ledgers["Inventory_Goods"].findtext("ISGSTAPPLICABLE"), "Applicable")
        self.assertEqual(ledgers["Accounts_Payable_Surat"].findtext("ISBILLWISEON"), "Yes")

        self.assertEqual(len(v_nodes), 6)
        expected_types = ["Sales", "Purchase", "Credit Note", "Receipt", "Payment", "Journal"]
        guids: list[str] = []
        for v_node, expected_type in zip(v_nodes, expected_types, strict=True):
            self.assertEqual(v_node.attrib.get("ACTION"), "Create")
            self.assertEqual(v_node.findtext("VOUCHERTYPENAME"), expected_type)
            self.assertEqual(v_node.attrib.get("VCHTYPE"), expected_type)
            guid = v_node.findtext("GUID") or ""
            remote = v_node.findtext("REMOTEID") or ""
            self.assertTrue(guid.startswith("lemon-co-a-"))
            self.assertEqual(guid, remote)
            self.assertEqual(v_node.attrib.get("REMOTEID"), remote)
            self.assertEqual(v_node.findtext("DATE"), v_node.findtext("EFFECTIVEDATE"))
            self.assertTrue(v_node.findtext("VOUCHERNUMBER"))
            party = v_node.findtext("PARTYLEDGERNAME") or ""
            entry_ledgers = {
                e.findtext("LEDGERNAME") for e in v_node.findall("ALLLEDGERENTRIES.LIST")
            }
            self.assertIn(party, entry_ledgers)
            net = sum(
                (Decimal(e.findtext("AMOUNT") or "0.00") for e in v_node.findall("ALLLEDGERENTRIES.LIST")),
                ZERO,
            )
            self.assertEqual(net, ZERO)
            guids.append(guid)
        self.assertEqual(len(set(guids)), 6)

        # Duplicate identical vouchers get distinct GUIDs, still deterministic on re-export
        dup_xml_a = export_tally_prime_xml([vouchers[0], vouchers[0]], company_id="co-a")
        dup_xml_b = export_tally_prime_xml([vouchers[0], vouchers[0]], company_id="co-a")
        self.assertEqual(dup_xml_a, dup_xml_b)
        dup_guids = [g.text for g in ET.fromstring(dup_xml_a).findall(".//GUID")]
        self.assertEqual(len(dup_guids), 2)
        self.assertEqual(len(set(dup_guids)), 2)

        # Explicit voucher_type is honored
        explicit_xml = export_tally_prime_xml([vouchers[0]], voucher_type="Journal")
        explicit_v = ET.fromstring(explicit_xml).find(".//VOUCHER")
        assert explicit_v is not None
        self.assertEqual(explicit_v.findtext("VOUCHERTYPENAME"), "Journal")

    def test_master_group_tds_tag_and_rto_freight_inference_fixes(self) -> None:
        extra_vouchers = [
            Voucher(
                posting_date=date(2026, 12, 15),
                purpose="Provisional Shiprocket RTO Freight #2004",
                lines=(
                    Posting(account="Logistics_Freight_Expense", dr=Decimal("100.00")),
                    Posting(account="Shiprocket_Wallet_Payable", cr=Decimal("100.00")),
                ),
            ),
            Voucher(
                posting_date=date(2026, 12, 16),
                purpose="Tax Suspense Adjustment",
                lines=(
                    Posting(account="Sales_Tax_Suspense", dr=Decimal("100.00")),
                    Posting(account="Bank_Account", cr=Decimal("100.00")),
                ),
            ),
            Voucher(
                posting_date=date(2026, 12, 17),
                purpose="TDS 194C Deduction",
                lines=(
                    Posting(account="Professional_Fees_Expense", dr=Decimal("1000.00")),
                    Posting(account="TDS_Payable_194C", cr=Decimal("100.00")),
                    Posting(account="Bank_Account", cr=Decimal("900.00")),
                ),
            ),
        ]
        xml_text = export_tally_prime_xml(extra_vouchers, company_id="co-a")
        root = ET.fromstring(xml_text)
        ledgers = {
            node.find("LEDGER").attrib["NAME"]: node.find("LEDGER")
            for node in root.findall(".//TALLYMESSAGE")
            if node.find("LEDGER") is not None
        }
        self.assertEqual(ledgers["Sales_Tax_Suspense"].findtext("PARENT"), "Duties & Taxes")
        self.assertEqual(ledgers["Sales_Tax_Suspense"].findtext("TAXTYPE"), "GST")
        self.assertEqual(ledgers["TDS_Payable_194C"].findtext("PARENT"), "Duties & Taxes")
        self.assertEqual(ledgers["TDS_Payable_194C"].findtext("TAXTYPE"), "TDS")
        self.assertIsNone(ledgers["TDS_Payable_194C"].find("GSTDUTYHEAD"))

        vouchers = root.findall(".//VOUCHER")
        self.assertEqual(vouchers[0].findtext("VOUCHERTYPENAME"), "Journal")
        self.assertEqual(vouchers[1].findtext("VOUCHERTYPENAME"), "Journal")
        self.assertEqual(vouchers[2].findtext("VOUCHERTYPENAME"), "Journal")


class TestA5aUnifiedFilingCompilerAPI(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "lemon_a5a_test.db"
        self.store = WorkspaceStore(self.db_path)
        set_workspace_store(self.store)
        self.client = TestClient(app)
        token_resp = self.client.get("/api/v1/security/csrf")
        self.assertEqual(token_resp.status_code, 200)
        self.headers = {"X-Lemon-CSRF": token_resp.json()["csrf_token"]}

    def tearDown(self) -> None:
        set_workspace_store(None)
        self._tmp.cleanup()

    def _create_real_company(
        self,
        company_id: str,
        name: str,
        gstin: str,
        state: str,
        entity_type: EntityType = EntityType.PRIVATE_LIMITED,
    ) -> None:
        self.store.create_company(
            CompanyCreateRequest(
                company_id=company_id,
                brand_name=name,
                gstin=gstin,
                state_code=state,
                entity_type=entity_type,
                prior_fy_turnover_inr=Decimal("15000000.00"),
            )
        )

    def test_end_to_end_sqlite_filing_and_isolation(self) -> None:
        self._create_real_company("co-a", "Aura Botanics Pvt Ltd", BRAND_GSTIN, "MH")
        self._create_real_company(
            "co-b",
            "Banyan Threads LLP",
            "29AABCK7788M1ZL",
            "KA",
            EntityType.LLP,
        )

        # 1. Real domestic purchase + foreign SaaS RCM bills saved into company A
        rcm_result, _ = self.store.save_purchase_bill(
            PurchaseBillDraft(
                bill_id="RCM-OAI-1",
                vendor_name="OpenAI LLC",
                invoice_no="OAI-122026",
                invoice_date=date(2026, 12, 10),
                description="API credits",
                currency="USD",
                usd_amount=Decimal("100.00"),
                fx_rate=Decimal("85.00"),
                taxable_value=Decimal("8500.00"),
                total_amount=Decimal("8500.00"),
                confidence=Decimal("0.98"),
                founder_approved=True,
            ),
            company_id="co-a",
            booking_date=date(2026, 12, 14),
        )
        self.assertTrue(rcm_result.is_rcm)
        self.assertTrue(rcm_result.posted_to_ledger)
        self.assertEqual(rcm_result.rcm_igst_payable, Decimal("1530.00"))

        dom_result, _ = self.store.save_purchase_bill(
            PurchaseBillDraft(
                bill_id="DOM-SL-1",
                vendor_name="Surat Looms",
                vendor_gstin=VENDOR_GSTIN_GJ,
                invoice_no="SL-122026-01",
                invoice_date=date(2026, 12, 5),
                hsn_or_sac="600622",
                taxable_value=Decimal("20000.00"),
                igst=Decimal("1000.00"),
                total_amount=Decimal("21000.00"),
                confidence=Decimal("0.98"),
                founder_approved=True,
            ),
            company_id="co-a",
            booking_date=date(2026, 12, 14),
        )
        self.assertTrue(dom_result.posted_to_ledger)

        # 2. Real Shopify + Shiprocket + Razorpay CSVs saved for company A (Dec 2026)
        shopify_csv, shiprocket_csv, razorpay_csv = _sales_csvs(
            seller_state="MH", order_prefix=2000, month=12, day_start=2
        )
        r_sales = self.client.post(
            "/api/v1/workspace/sales/save",
            headers=self.headers,
            json={
                "seller_state": "MH",
                "shopify_csv": shopify_csv,
                "shiprocket_csv": shiprocket_csv,
                "razorpay_csv": razorpay_csv,
                "recon_date": "2026-12-15",
                "company_id": "co-a",
                "return_period": "122026",
            },
        )
        self.assertIn(r_sales.status_code, (200, 422))
        sales_body = r_sales.json()
        summary = sales_body["summary"]
        self.assertGreaterEqual(len(summary["outward_lines"]), 4)
        self.assertGreaterEqual(len(summary["credit_notes"]), 1)

        # 3. Save GSTR-2B run matched to company A period
        r_g2b = self.client.post(
            "/api/v1/workspace/gstr2b/save",
            headers=self.headers,
            json={
                "brand_state": "MH",
                "brand_gstin": BRAND_GSTIN,
                "gstr2b_json": _gstr2b_json_for_domestic_bill(),
                "booking_date": "2026-12-14",
                "company_id": "co-a",
            },
        )
        self.assertEqual(r_g2b.status_code, 200, r_g2b.text)

        # 4. Opening Electronic Credit Ledger via PUT (CSRF protected)
        r_put = self.client.put(
            "/api/v1/filing/credit-ledger/122026",
            headers=self.headers,
            json={
                "company_id": "co-a",
                "opening_itc_igst": "500.00",
                "opening_itc_cgst": "1000.00",
                "opening_itc_sgst": "1000.00",
            },
        )
        self.assertEqual(r_put.status_code, 200, r_put.text)
        self.assertEqual(r_put.json()["opening_itc_igst"], "500.00")
        self.assertEqual(r_put.json()["company_id"], "co-a")

        r_get = self.client.get(
            "/api/v1/filing/credit-ledger/122026", params={"company_id": "co-a"}
        )
        self.assertEqual(r_get.status_code, 200)
        self.assertEqual(r_get.json()["opening_itc_cgst"], "1000.00")
        # Invalid period rejected with 422
        self.assertEqual(
            self.client.get("/api/v1/filing/credit-ledger/INVALID").status_code, 422
        )

        # 5. Unified compiler endpoint compiles directly from SQLite books
        r_prep = self.client.post(
            "/api/v1/filing/prepare/122026",
            headers=self.headers,
            json={"company_id": "co-a", "as_of_date": "2027-01-10"},
        )
        self.assertEqual(r_prep.status_code, 200, r_prep.text)
        body = r_prep.json()
        self.assertEqual(body["status"], "auto_verified")
        self.assertEqual(body["safe_end_state"], "auto_verified")
        self.assertTrue(body["has_sales_data"])
        self.assertGreaterEqual(body["outward_lines_count"], 4)
        self.assertGreaterEqual(body["credit_notes_count"], 1)
        self.assertEqual(Decimal(body["rcm_taxable_value"]), Decimal("8500.00"))
        self.assertEqual(Decimal(body["rcm_igst"]), Decimal("1530.00"))
        self.assertTrue(body["schema_validation"]["gstr1_valid"])
        self.assertTrue(body["schema_validation"]["gstr3b_valid"])
        self.assertEqual(body["schema_validation"]["gstr1_errors"], [])
        self.assertEqual(body["schema_validation"]["gstr3b_errors"], [])

        gstr1 = body["gstr1_payload"]
        self.assertTrue(gstr1["b2cl"])
        self.assertTrue(gstr1["b2b"])
        self.assertTrue(gstr1["cdnr"])
        self.assertTrue(any(r["pos"] == "27" and r["sply_ty"] == "INTRA" for r in gstr1["b2cs"]))

        gstr3b = body["gstr3b_payload"]
        avl = {row["ty"]: row for row in gstr3b["itc_elg"]["itc_avl"]}
        self.assertEqual(avl["OTH"]["iamt"], "1000.00")
        self.assertEqual(avl["IMPS"]["iamt"], "1530.00")
        self.assertEqual(avl["ISRC"]["iamt"], "0.00")
        unreg = gstr3b["inter_sup"]["unreg_details"]
        self.assertEqual(len(unreg), 1)
        self.assertEqual(unreg[0]["pos"], "29")
        self.assertEqual(unreg[0]["txval"], "100000.00")
        self.assertEqual(unreg[0]["iamt"], "18000.00")
        self.assertEqual(
            gstr3b["tx_pmt"]["credit_ledger_summary"]["opening"]["igst"], "500.00"
        )
        self.assertEqual(
            gstr3b["tx_pmt"]["credit_ledger_summary"]["opening"]["cgst"], "1000.00"
        )
        # Opening balances reduced closing cash under Rule 88A (no CGST<->SGST cross-use)
        self.assertEqual(body["result"]["gstr3b_utilization"]["total_cash_payable"], "19600.00")
        self.assertNotIn("c_pds", gstr3b["tx_pmt"]["pditc"])
        self.assertNotIn("s_pdc", gstr3b["tx_pmt"]["pditc"])

        parsed_g1 = json.loads(body["gstr1_offline_json_text"], parse_float=Decimal)
        parsed_g3b = json.loads(body["gstr3b_offline_json_text"], parse_float=Decimal)
        self.assertEqual(validate_gstn_gstr1_payload(parsed_g1), [])
        self.assertEqual(validate_gstn_gstr3b_payload(parsed_g3b), [])
        self.assertIn('"txval": 2000.00', body["gstr1_offline_json_text"])
        self.assertIn('"txval": 202000.00', body["gstr3b_offline_json_text"])

        # 6. Company B (Nov 2026) isolated from Company A (Dec 2026)
        b_shop, b_ship, b_rzp = _sales_csvs(
            seller_state="KA", order_prefix=9000, month=11, day_start=2
        )
        r_b_sales = self.client.post(
            "/api/v1/workspace/sales/save",
            headers=self.headers,
            json={
                "seller_state": "KA",
                "shopify_csv": b_shop,
                "shiprocket_csv": b_ship,
                "razorpay_csv": b_rzp,
                "recon_date": "2026-11-15",
                "company_id": "co-b",
                "return_period": "112026",
            },
        )
        self.assertIn(r_b_sales.status_code, (200, 422))
        r_b_prep = self.client.post(
            "/api/v1/filing/prepare/112026",
            headers=self.headers,
            json={"company_id": "co-b", "as_of_date": "2027-01-10"},
        )
        self.assertEqual(r_b_prep.status_code, 200, r_b_prep.text)
        b_body = r_b_prep.json()
        self.assertTrue(b_body["has_sales_data"])
        self.assertGreaterEqual(b_body["outward_lines_count"], 1)
        b_doc_nos = [
            inv["inum"]
            for grp in b_body["gstr1_payload"]["b2b"]
            for inv in grp["inv"]
        ]
        self.assertTrue(all(doc.startswith("9000") or doc == "" for doc in b_doc_nos))
        self.assertFalse(any(doc.startswith("INV-200") for doc in b_doc_nos))
        self.assertTrue(b_body["schema_validation"]["gstr1_valid"])
        self.assertTrue(b_body["schema_validation"]["gstr3b_valid"])

        # Company A Nov has no sales run (no leakage from Dec or Company B):
        # an empty month must ask for Nil-return confirmation, never claim "Verified Cleanly".
        r_a_nov = self.client.post(
            "/api/v1/filing/prepare/112026",
            headers=self.headers,
            json={"company_id": "co-a", "as_of_date": "2027-01-10"},
        )
        self.assertEqual(r_a_nov.status_code, 422, r_a_nov.text)
        a_nov = r_a_nov.json()
        self.assertFalse(a_nov["has_sales_data"])
        self.assertEqual(a_nov["outward_lines_count"], 0)
        self.assertEqual(a_nov["safe_end_state"], "needs_review")
        self.assertNotIn("Verified Cleanly", a_nov["plain_english_summary"])
        self.assertIn(
            "No sales have been uploaded for November 2026 yet",
            a_nov["plain_english_summary"],
        )
        self.assertEqual(a_nov["orders_total_count"], 0)
        self.assertEqual(a_nov["orders_included_count"], 0)

        r_a_nov_nil = self.client.post(
            "/api/v1/filing/prepare/112026",
            headers=self.headers,
            json={
                "company_id": "co-a",
                "as_of_date": "2027-01-10",
                "nil_return_confirmed": True,
            },
        )
        self.assertEqual(r_a_nov_nil.status_code, 200, r_a_nov_nil.text)
        a_nov_nil = r_a_nov_nil.json()
        self.assertEqual(a_nov_nil["safe_end_state"], "auto_verified")
        self.assertFalse(a_nov_nil["has_sales_data"])
        self.assertEqual(a_nov_nil["outward_lines_count"], 0)
        self.assertIs(a_nov_nil["result"]["is_nil_return"], True)

        # Company B Dec has no Company A sales leak
        b_ledger = self.client.get(
            "/api/v1/filing/credit-ledger/122026", params={"company_id": "co-b"}
        )
        self.assertEqual(b_ledger.status_code, 200)
        self.assertEqual(b_ledger.json()["opening_itc_igst"], "0.00")

    def test_gstr2b_missing_mismatch_and_domestic_rcm_review_propagation(self) -> None:
        self._create_real_company("co-g2b", "G2B Review Co Pvt Ltd", BRAND_GSTIN, "MH")
        shopify_csv, shiprocket_csv, razorpay_csv = _sales_csvs(
            seller_state="MH", order_prefix=5000, month=12, day_start=2
        )
        r_sales = self.client.post(
            "/api/v1/workspace/sales/save",
            headers=self.headers,
            json={
                "seller_state": "MH",
                "shopify_csv": shopify_csv,
                "shiprocket_csv": shiprocket_csv,
                "razorpay_csv": razorpay_csv,
                "recon_date": "2026-12-15",
                "company_id": "co-g2b",
                "return_period": "122026",
            },
        )
        self.assertIn(r_sales.status_code, (200, 422))
        self.store.save_purchase_bill(
            PurchaseBillDraft(
                bill_id="DOM-G2B-1",
                vendor_name="Surat Looms",
                vendor_gstin=VENDOR_GSTIN_GJ,
                invoice_no="SL-122026-01",
                invoice_date=date(2026, 12, 5),
                hsn_or_sac="600622",
                taxable_value=Decimal("20000.00"),
                igst=Decimal("1000.00"),
                total_amount=Decimal("21000.00"),
                confidence=Decimal("0.98"),
                founder_approved=True,
            ),
            company_id="co-g2b",
            booking_date=date(2026, 12, 14),
        )
        # Empty 2B -> domestic bill is MISSING_IN_2B -> filing must be 422 review_draft
        r_g2b_missing = self.client.post(
            "/api/v1/workspace/gstr2b/save",
            headers=self.headers,
            json={
                "brand_state": "MH",
                "brand_gstin": BRAND_GSTIN,
                "gstr2b_json": json.dumps(
                    {
                        "data": {
                            "gstin": BRAND_GSTIN,
                            "rtnprd": "122026",
                            "docdata": {"b2b": []},
                        }
                    }
                ),
                "company_id": "co-g2b",
            },
        )
        self.assertEqual(r_g2b_missing.status_code, 422)
        r_prep_missing = self.client.post(
            "/api/v1/filing/prepare/122026",
            headers=self.headers,
            json={"company_id": "co-g2b", "as_of_date": "2027-01-10"},
        )
        self.assertEqual(r_prep_missing.status_code, 422)
        body_missing = r_prep_missing.json()
        self.assertEqual(body_missing["status"], "review_draft")
        missing_codes = {e["code"] for e in body_missing["exceptions"]}
        self.assertIn("ITC_MISSING_IN_GSTR2B", missing_codes)
        self.assertEqual(body_missing["taxpayer_gstin"], BRAND_GSTIN)
        self.assertEqual(body_missing["brand_name"], "G2B Review Co Pvt Ltd")
        self.assertIn("compiled_sources", body_missing)
        self.assertTrue(body_missing["compiled_sources"]["sales_run_id"])
        self.assertTrue(body_missing["compiled_sources"]["gstr2b_run_id"])
        self.assertEqual(body_missing["compiled_sources"]["purchase_bills_count"], 1)

        # Value mismatch 2B -> 422 review_draft (never silent auto_verified)
        r_g2b_mismatch = self.client.post(
            "/api/v1/workspace/gstr2b/save",
            headers=self.headers,
            json={
                "brand_state": "MH",
                "brand_gstin": BRAND_GSTIN,
                "gstr2b_json": json.dumps(
                    {
                        "data": {
                            "gstin": BRAND_GSTIN,
                            "rtnprd": "122026",
                            "docdata": {
                                "b2b": [
                                    {
                                        "ctin": VENDOR_GSTIN_GJ,
                                        "trdnm": "Surat Looms",
                                        "inv": [
                                            {
                                                "inum": "SL-122026-01",
                                                "dt": "05-12-2026",
                                                "rev": "N",
                                                "itcavl": "Y",
                                                "txval": "19000.00",
                                                "igst": "950.00",
                                                "cess": "0.00",
                                                "val": "19950.00",
                                            }
                                        ],
                                    }
                                ]
                            },
                        }
                    }
                ),
                "company_id": "co-g2b",
            },
        )
        self.assertEqual(r_g2b_mismatch.status_code, 422)
        r_prep_mismatch = self.client.post(
            "/api/v1/filing/prepare/122026",
            headers=self.headers,
            json={"company_id": "co-g2b", "as_of_date": "2027-01-10"},
        )
        self.assertEqual(r_prep_mismatch.status_code, 422)
        mismatch_codes = {e["code"] for e in r_prep_mismatch.json()["exceptions"]}
        self.assertIn("GSTR2B_VALUE_MISMATCH", mismatch_codes)

        # Domestic GSTR-2B rev="Y" RCM uses real taxable value (not txval == tax)
        self._create_real_company("co-rcmy", "RCM Review Co Pvt Ltd", BRAND_GSTIN, "MH")
        r_rcm_2b = self.client.post(
            "/api/v1/workspace/gstr2b/save",
            headers=self.headers,
            json={
                "brand_state": "MH",
                "brand_gstin": BRAND_GSTIN,
                "gstr2b_json": json.dumps(
                    {
                        "data": {
                            "gstin": BRAND_GSTIN,
                            "rtnprd": "122026",
                            "docdata": {
                                "b2b": [
                                    {
                                        "ctin": VENDOR_GSTIN_GJ,
                                        "trdnm": "Surat Looms",
                                        "inv": [
                                            {
                                                "inum": "RCM-G2B-1",
                                                "dt": "06-12-2026",
                                                "rev": "Y",
                                                "itcavl": "Y",
                                                "txval": "1000.00",
                                                "igst": "180.00",
                                                "cess": "0.00",
                                                "val": "1180.00",
                                            }
                                        ],
                                    }
                                ]
                            },
                        }
                    }
                ),
                "company_id": "co-rcmy",
            },
        )
        self.assertEqual(r_rcm_2b.status_code, 422)
        r_prep_rcm = self.client.post(
            "/api/v1/filing/prepare/122026",
            headers=self.headers,
            json={"company_id": "co-rcmy", "as_of_date": "2027-01-10"},
        )
        self.assertEqual(r_prep_rcm.status_code, 422)
        body_rcm = r_prep_rcm.json()
        self.assertEqual(Decimal(body_rcm["rcm_taxable_value"]), Decimal("1000.00"))
        self.assertEqual(Decimal(body_rcm["rcm_igst"]), Decimal("180.00"))
        self.assertNotEqual(body_rcm["rcm_taxable_value"], body_rcm["rcm_igst"])
        self.assertEqual(
            body_rcm["gstr3b_payload"]["sup_details"]["isup_rev"]["txval"], "1000.00"
        )
        self.assertEqual(
            body_rcm["gstr3b_payload"]["sup_details"]["isup_rev"]["iamt"], "180.00"
        )
        rcm_codes = {e["code"] for e in body_rcm["exceptions"]}
        self.assertIn("GSTR2B_DOMESTIC_RCM_DETECTED", rcm_codes)

    def test_legacy_sales_summary_splits_intra_and_inter_lines(self) -> None:
        self._create_real_company("co-legacy", "Legacy Retail Pvt Ltd", BRAND_GSTIN, "MH")
        legacy_summary = SalesReconSummary(
            safe_end_state=SafeEndState.NEEDS_REVIEW,
            total_orders=1,
            prepaid_orders=1,
            cod_orders=0,
            delivered_or_dispatched_orders=1,
            rto_orders=0,
            cancelled_or_unshipped_orders=0,
            trial_balance=(
                Posting(account="Razorpay_Clearing_Asset", dr=Decimal("12800.00")),
                Posting(account="Sales_Revenue", cr=Decimal("10000.00")),
                Posting(account="Output_CGST", cr=Decimal("500.00")),
                Posting(account="Output_SGST", cr=Decimal("500.00")),
                Posting(account="Output_IGST", cr=Decimal("1800.00")),
            ),
        )
        self.store.save_sales_recon(
            legacy_summary,
            seller_state="MH",
            recon_date=date(2026, 12, 15),
            return_period="122026",
            company_id="co-legacy",
        )
        r_prep = self.client.post(
            "/api/v1/filing/prepare/122026",
            headers=self.headers,
            json={"company_id": "co-legacy", "as_of_date": "2027-01-10"},
        )
        self.assertEqual(r_prep.status_code, 422)
        body = r_prep.json()
        codes = {e["code"] for e in body["exceptions"]}
        self.assertIn("LEGACY_SALES_SUMMARY_AGGREGATED", codes)
        self.assertNotIn("MIXED_CGST_IGST_TAX_HEADS", codes)
        self.assertEqual(body["outward_lines_count"], 2)
        self.assertTrue(body["schema_validation"]["gstr1_valid"])
        self.assertTrue(body["schema_validation"]["gstr3b_valid"])

    def test_migration_v4_to_v5_and_backup_restore_preserves_opening_ledger(self) -> None:
        self.assertGreaterEqual(LATEST_SCHEMA_VERSION, 5)
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "mig.db"
            store = WorkspaceStore(db)
            self.assertEqual(store.schema_version, LATEST_SCHEMA_VERSION)
            self._store_save_opening(store, "122026")

            # Simulate a v4 database by dropping the v5 table and lowering user_version
            conn = sqlite3.connect(str(db))
            try:
                conn.execute("DROP TABLE electronic_credit_ledger_opening")
                conn.execute("DELETE FROM schema_migrations WHERE version = 5")
                conn.execute("PRAGMA user_version = 4")
                conn.commit()
            finally:
                conn.close()
            self.assertEqual(get_schema_version(db), 4)

            upgraded = WorkspaceStore(db)
            self.assertEqual(upgraded.schema_version, LATEST_SCHEMA_VERSION)
            self.assertEqual(get_schema_version(db), LATEST_SCHEMA_VERSION)
            self.assertIsNotNone(upgraded.last_migration_snapshot)
            rec = upgraded.get_opening_credit_ledger("122026")
            self.assertEqual(rec.opening_itc_igst, ZERO)  # table re-created cleanly

            # Persist opening ledger + backup/restore
            self._store_save_opening(upgraded, "122026")
            zip_bytes, meta = upgraded.create_backup_zip()
            self.assertIn("electronic_credit_ledger_opening", meta["counts"])
            self.assertEqual(meta["counts"]["electronic_credit_ledger_opening"], 1)

            upgraded.save_opening_credit_ledger(
                "122026",
                opening_itc_igst=Decimal("999.00"),
                opening_itc_cgst=ZERO,
                opening_itc_sgst=ZERO,
            )
            upgraded.restore_from_backup_zip(zip_bytes)
            restored = upgraded.get_opening_credit_ledger("122026")
            self.assertEqual(restored.opening_itc_igst, Decimal("500.00"))
            self.assertEqual(restored.opening_itc_cgst, Decimal("1000.00"))
            self.assertEqual(restored.opening_itc_sgst, Decimal("1000.00"))

    def _store_save_opening(self, store: WorkspaceStore, period: str) -> None:
        store.save_opening_credit_ledger(
            period,
            opening_itc_igst=Decimal("500.00"),
            opening_itc_cgst=Decimal("1000.00"),
            opening_itc_sgst=Decimal("1000.00"),
        )


if __name__ == "__main__":
    unittest.main()
