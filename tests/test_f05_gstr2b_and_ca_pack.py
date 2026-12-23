"""Comprehensive unit, adversarial, Tally XML/CSV export & API tests for F05."""

from __future__ import annotations

import csv
import json
import unittest
from defusedxml import ElementTree as ET
from datetime import date
from decimal import Decimal
from io import StringIO

from fastapi.testclient import TestClient

from checks.fixed_day import hold_december_2026
from src.api.main import app
from src.engine.gstr2b import reconcile_gstr2b
from src.engine.purchase_bills import reconcile_purchase_bill_batch
from src.export.ca_pack import (
    export_gstr2b_recon_csv,
    export_gstr3b_ca_summary_json,
    export_tally_prime_xml,
    export_zoho_books_bills_csv,
)
from src.ingest.gstr2b_json import load_sample_gstr2b_json, parse_gstr2b_json
from src.ingest.purchase_bills import load_sample_purchase_bill_texts
from src.ai.bill_extractor import extract_purchase_bill
from src.ai.gateway import AIGateway
from src.schema import (
    GSTR2BMatchStatus,
    Posting,
    PurchaseBillDraft,
    PurchaseBillSource,
    SafeEndState,
    Voucher,
)

ZERO = Decimal("0.00")


def _approved_sample_drafts() -> list[PurchaseBillDraft]:
    gw = AIGateway(offline_mode=True)
    drafts: list[PurchaseBillDraft] = []
    for item in load_sample_purchase_bill_texts():
        d = extract_purchase_bill(
            raw_text=item["raw_text"],
            filename=item["filename"],
            source=PurchaseBillSource(item["source"]),
            bill_id=item["bill_id"],
            brand_gstin="27AABCL1234C1Z4",
            gateway=gw,
        )
        if d.bill_id == "BILL-06":
            d = d.model_copy(update={"invoice_no": "SGP/2627/089", "founder_approved": True})
        elif d.bill_id in {"BILL-04", "BILL-05"}:
            d = d.model_copy(update={"founder_approved": True})
        drafts.append(d)
    return drafts


setUpModule = hold_december_2026


class TestF05GSTR2BAndCAPack(unittest.TestCase):
    def test_sample_dec_2026_gstr2b_exact_itc_and_nudges(self) -> None:
        doc = parse_gstr2b_json(load_sample_gstr2b_json())
        self.assertEqual(doc.parse_errors, ())
        self.assertEqual(doc.recipient_gstin, "27AABCL1234C1Z4")
        self.assertEqual(len(doc.invoices), 5)

        recon = reconcile_gstr2b(
            doc,
            _approved_sample_drafts(),
            brand_state="MH",
            brand_gstin="27AABCL1234C1Z4",
            booking_date=date(2026, 12, 14),
        )
        self.assertEqual(recon.safe_end_state, SafeEndState.NEEDS_REVIEW)
        self.assertEqual(recon.matched_count, 2)
        self.assertEqual(recon.value_mismatch_count, 1)
        self.assertEqual(recon.missing_in_2b_count, 1)
        self.assertEqual(recon.ineligible_count, 1)
        self.assertEqual(recon.only_in_2b_count, 1)
        self.assertEqual(recon.rcm_self_assessed_count, 1)

        self.assertEqual(recon.safe_claimable_itc_table_4a5, Decimal("10930.00"))
        self.assertEqual(recon.rcm_itc_table_4a3, Decimal("0.00"))
        self.assertEqual(recon.rcm_itc_table_4a2, Decimal("596.70"))
        self.assertEqual(recon.at_risk_itc_missing_or_mismatch, Decimal("1500.00"))
        self.assertEqual(recon.ineligible_itc_table_4d1, Decimal("210.00"))
        self.assertEqual(recon.unbooked_only_in_2b_itc, Decimal("540.00"))

        self.assertEqual(len(recon.whatsapp_nudges), 2)
        nudge_map = {n.invoice_no: n for n in recon.whatsapp_nudges}
        self.assertEqual(nudge_map["FBIN-2627-8841"].stuck_itc, Decimal("900.00"))
        self.assertEqual(nudge_map["SGP/2627/089"].stuck_itc, Decimal("600.00"))
        self.assertIn("https://wa.me/?text=", nudge_map["SGP/2627/089"].wa_me_url)

        # Ensure Spice Garden paired ONCE as INELIGIBLE_SEC_17_5 and did NOT leak into ONLY_IN_2B
        statuses = [(it.invoice_no, it.status) for it in recon.items]
        self.assertIn(("SG/2627/442", GSTR2BMatchStatus.INELIGIBLE_SEC_17_5), statuses)
        self.assertEqual(
            [it for it in recon.items if it.status == GSTR2BMatchStatus.ONLY_IN_2B][0].invoice_no,
            "RZP/2627/7712",
        )

    def test_relaxed_invoice_match_nested_items_cdnr_and_tax_head_mismatch(self) -> None:
        # Nested inv['items'] format + delimiter/leading-zero relaxed match + CDNR Credit Note reversal
        raw_2b = json.dumps(
            {
                "data": {
                    "gstin": "27AABCL1234C1Z4",
                    "rtnprd": "122026",
                    "docdata": {
                        "b2b": [
                            {
                                "ctin": "24AABCS4321D1ZZ",
                                "trdnm": "Surat Looms Textile Pvt. Ltd.",
                                "inv": [
                                    {
                                        "inum": "SL-2627-01104",
                                        "dt": "03-12-2026",
                                        "itcavl": "Y",
                                        "val": "1050.00",
                                        "items": [
                                            {"txval": "1000.00", "igst": "50.00", "cgst": "0.00", "sgst": "0.00"}
                                        ],
                                    }
                                ],
                            },
                            {
                                "ctin": "27AABCP3322K1ZI",
                                "trdnm": "Shree Ganesh Packaging Works",
                                "inv": [
                                    {
                                        "inum": "SGP/2627/090",
                                        "dt": "12-12-2026",
                                        "itcavl": "Y",
                                        "txval": "2000.00",
                                        "igst": "100.00",  # Head mismatch vs Books CGST+SGST!
                                        "val": "2100.00",
                                    }
                                ],
                            },
                        ],
                        "cdnr": [
                            {
                                "ctin": "24AABCS4321D1ZZ",
                                "trdnm": "Surat Looms Textile Pvt. Ltd.",
                                "nt": [
                                    {
                                        "ntnum": "CN-SL-09",
                                        "typ": "C",
                                        "dt": "13-12-2026",
                                        "txval": "2000.00",
                                        "igst": "100.00",
                                        "val": "2100.00",
                                    }
                                ],
                            }
                        ],
                    },
                }
            }
        )
        doc = parse_gstr2b_json(raw_2b)
        self.assertEqual(doc.parse_errors, ())
        bills = [
            PurchaseBillDraft(
                bill_id="B1",
                vendor_name="Surat Looms Textile Pvt. Ltd.",
                vendor_gstin="24AABCS4321D1ZZ",
                invoice_no="SL/2627/1104",
                invoice_date=date(2026, 12, 3),
                hsn_or_sac="600622",
                taxable_value=Decimal("1000.00"),
                igst=Decimal("50.00"),
                total_amount=Decimal("1050.00"),
            ),
            PurchaseBillDraft(
                bill_id="B2",
                vendor_name="Shree Ganesh Packaging Works",
                vendor_gstin="27AABCP3322K1ZI",
                invoice_no="SGP/2627/090",
                invoice_date=date(2026, 12, 12),
                hsn_or_sac="481910",
                taxable_value=Decimal("2000.00"),
                cgst=Decimal("50.00"),
                sgst=Decimal("50.00"),
                total_amount=Decimal("2100.00"),
            ),
        ]
        recon = reconcile_gstr2b(doc, bills, brand_state="MH", brand_gstin="27AABCL1234C1Z4")
        # SL/2627/1104 matched Rs 50.00; SGP head mismatch gave Rs 0.00; CN-SL-09 reversed Rs 100.00 -> net 0.00 + 50.00 Table 4(B) reversal!
        self.assertEqual(recon.matched_count, 1)
        self.assertEqual(recon.value_mismatch_count, 1)
        self.assertEqual(recon.safe_claimable_itc_table_4a5, ZERO)
        self.assertEqual(recon.net_itc_reversal_table_4b, Decimal("50.00"))
        self.assertIn("GSTR2B_TAX_HEAD_MISMATCH", {e.code for e in recon.exceptions})
        self.assertIn("NET_ITC_REVERSAL_REQUIRED", {e.code for e in recon.exceptions})

    def test_wrong_recipient_gstin_and_malformed_json_hard_block(self) -> None:
        raw_wrong = load_sample_gstr2b_json().replace("27AABCL1234C1Z4", "24AABCK5678D1ZL")
        recon_wrong = reconcile_gstr2b(
            parse_gstr2b_json(raw_wrong),
            _approved_sample_drafts(),
            brand_state="MH",
            brand_gstin="27AABCL1234C1Z4",
        )
        self.assertEqual(recon_wrong.safe_end_state, SafeEndState.HARD_INTEGRITY_BLOCK)
        self.assertIn("RECIPIENT_GSTIN_MISMATCH", {e.code for e in recon_wrong.exceptions})

        recon_bad_json = reconcile_gstr2b(
            parse_gstr2b_json("{not valid json"),
            _approved_sample_drafts(),
            brand_state="MH",
            brand_gstin="27AABCL1234C1Z4",
        )
        self.assertEqual(recon_bad_json.safe_end_state, SafeEndState.HARD_INTEGRITY_BLOCK)

    def test_tally_xml_valid_balanced_and_csv_formula_sanitized(self) -> None:
        batch = reconcile_purchase_bill_batch(
            _approved_sample_drafts(),
            brand_state="MH",
            brand_gstin="27AABCL1234C1Z4",
            booking_date=date(2026, 12, 14),
        )
        xml_str = export_tally_prime_xml(
            list(batch.vouchers), company_name='Lemon & <Co> "\x00Test'
        )
        root = ET.fromstring(xml_str)
        voucher_elems = root.findall(".//VOUCHER")
        self.assertEqual(len(voucher_elems), len(batch.vouchers))
        for v_elem in voucher_elems:
            net = ZERO
            for entry in v_elem.findall("ALLLEDGERENTRIES.LIST"):
                amt = Decimal(entry.findtext("AMOUNT") or "0.00")
                deemed = entry.findtext("ISDEEMEDPOSITIVE")
                if deemed == "Yes":
                    self.assertLess(amt, ZERO)
                else:
                    self.assertGreater(amt, ZERO)
                net += amt
            self.assertEqual(net, ZERO)

        # Unbalanced voucher must be refused
        bad_v = Voucher(
            posting_date=date(2026, 12, 14),
            purpose="Bad",
            lines=(
                Posting(account="A", dr=Decimal("100.00")),
                Posting(account="B", cr=Decimal("90.00")),
            ),
        )
        with self.assertRaises(ValueError):
            export_tally_prime_xml([bad_v])

        # Formula injection inside vendor name must be prefixed with apostrophe in CSV
        evil_bill = batch.bills[0].model_copy(update={"vendor_name": '=CMD("calc")'})
        zoho_csv = export_zoho_books_bills_csv([evil_bill], posted_only=False)
        rows = list(csv.reader(StringIO(zoho_csv)))
        self.assertTrue(rows[1][2].startswith("'="))

        recon = reconcile_gstr2b(
            parse_gstr2b_json(load_sample_gstr2b_json()),
            batch.bills,
            brand_state="MH",
            brand_gstin="27AABCL1234C1Z4",
        )
        recon_csv = export_gstr2b_recon_csv(recon)
        self.assertIn("FBIN-2627-8841", recon_csv)
        g3b = export_gstr3b_ca_summary_json(recon, brand_gstin="27AABCL1234C1Z4")
        self.assertEqual(
            g3b["gstr3b_tables"]["table_4_a_5_all_other_safe_itc"], "10930.00"
        )

    def test_api_f05_endpoints_uploads_exports_and_zero_500_guards(self) -> None:
        client = TestClient(app)

        r_sample = client.get("/api/v1/gstr2b/sample")
        self.assertEqual(r_sample.status_code, 200)
        self.assertEqual(
            r_sample.json()["recon"]["safe_claimable_itc_table_4a5"], "10930.00"
        )

        # Upload sample GSTR-2B file multipart
        r_up = client.post(
            "/api/v1/gstr2b/upload",
            files={
                "file": (
                    "gstr2b.json",
                    load_sample_gstr2b_json().encode("utf-8"),
                    "application/json",
                )
            },
            data={"brand_state": "MH", "brand_gstin": "27AABCL1234C1Z4"},
        )
        self.assertEqual(r_up.status_code, 422)
        self.assertEqual(
            r_up.json()["result"]["at_risk_itc_missing_or_mismatch"], "1500.00"
        )

        # Disallowed upload extension (.html) & invalid bills_json -> 422, NEVER 500
        r_bad_ext = client.post(
            "/api/v1/gstr2b/upload",
            files={"file": ("evil.html", b"<script>", "text/html")},
        )
        self.assertEqual(r_bad_ext.status_code, 422)
        r_bad_bills = client.post(
            "/api/v1/gstr2b/upload",
            files={"file": ("ok.json", b"{}", "application/json")},
            data={"bills_json": "{bad"},
        )
        self.assertEqual(r_bad_bills.status_code, 422)

        # All 4 export pack formats + attachment download endpoints
        for fmt in ("tally_xml", "zoho_csv", "gstr2b_csv", "gstr3b_json"):
            r_exp = client.post("/api/v1/export/ca-pack", json={"export_format": fmt})
            self.assertEqual(r_exp.status_code, 200, fmt)
            self.assertTrue(r_exp.json()["balanced"])
            r_dl = client.get(f"/api/v1/export/ca-pack/sample/{fmt}")
            self.assertEqual(r_dl.status_code, 200, fmt)
            self.assertIn("attachment; filename=", r_dl.headers.get("content-disposition", ""))

        r_bad_fmt = client.get("/api/v1/export/ca-pack/sample/unknown_fmt")
        self.assertEqual(r_bad_fmt.status_code, 422)

    def test_qa_audit_regressions_cdnr_bom_formula_and_explicit_empty_bills(self) -> None:
        client = TestClient(app)

        # 1. Unbooked CDNR Debit Note (typ="D", itcavl="Y") MUST NOT auto-claim ITC or return AUTO_VERIFIED!
        raw_dn = json.dumps(
            {
                "data": {
                    "gstin": "27AABCL1234C1Z4",
                    "rtnprd": "122026",
                    "docdata": {
                        "b2b": [],
                        "cdnr": [
                            {
                                "ctin": "24AABCS4321D1ZZ",
                                "trdnm": "Surat Looms",
                                "nt": [
                                    {
                                        "ntnum": "DN-01",
                                        "typ": "D",
                                        "dt": "10-12-2026",
                                        "itcavl": "Y",
                                        "txval": "10000.00",
                                        "igst": "1800.00",
                                        "val": "11800.00",
                                    }
                                ],
                            }
                        ],
                    },
                }
            }
        )
        r_dn = reconcile_gstr2b(
            parse_gstr2b_json(raw_dn), [], brand_state="MH", brand_gstin="27AABCL1234C1Z4"
        )
        self.assertEqual(r_dn.safe_end_state, SafeEndState.NEEDS_REVIEW)
        self.assertEqual(r_dn.safe_claimable_itc_table_4a5, ZERO)
        self.assertEqual(r_dn.unbooked_only_in_2b_itc, Decimal("1800.00"))
        self.assertEqual(len(r_dn.items), 1)
        self.assertEqual(r_dn.items[0].status, GSTR2BMatchStatus.ONLY_IN_2B)

        # 2. CDNR Credit Note with itcavl="N" MUST NOT reduce valid Table 4(A)(5) ITC!
        raw_cn_n = json.dumps(
            {
                "data": {
                    "gstin": "27AABCL1234C1Z4",
                    "rtnprd": "122026",
                    "docdata": {
                        "b2b": [
                            {
                                "ctin": "24AABCS4321D1ZZ",
                                "trdnm": "Surat Looms",
                                "inv": [
                                    {
                                        "inum": "SL/100",
                                        "dt": "03-12-2026",
                                        "itcavl": "Y",
                                        "txval": "10000.00",
                                        "igst": "500.00",
                                        "val": "10500.00",
                                    }
                                ],
                            }
                        ],
                        "cdnr": [
                            {
                                "ctin": "27AABCG5544H1ZM",
                                "trdnm": "Spice Garden",
                                "nt": [
                                    {
                                        "ntnum": "CN-SG-1",
                                        "typ": "C",
                                        "dt": "11-12-2026",
                                        "itcavl": "N",
                                        "txval": "2000.00",
                                        "cgst": "50.00",
                                        "sgst": "50.00",
                                        "val": "2100.00",
                                    }
                                ],
                            }
                        ],
                    },
                }
            }
        )
        bill_sl = PurchaseBillDraft(
            bill_id="SL-1",
            vendor_name="Surat Looms",
            vendor_gstin="24AABCS4321D1ZZ",
            invoice_no="SL/100",
            invoice_date=date(2026, 12, 3),
            hsn_or_sac="600622",
            taxable_value=Decimal("10000.00"),
            igst=Decimal("500.00"),
            total_amount=Decimal("10500.00"),
        )
        r_cn_n = reconcile_gstr2b(
            parse_gstr2b_json(raw_cn_n),
            [bill_sl],
            brand_state="MH",
            brand_gstin="27AABCL1234C1Z4",
        )
        self.assertEqual(r_cn_n.safe_claimable_itc_table_4a5, Decimal("500.00"))
        self.assertEqual(r_cn_n.cdnr_net_itc_adjustment, ZERO)

        # 3. Registered Rs 0-GST bill must NOT swallow matching Rs 500 GSTR-2B invoice!
        zero_tax_bill = PurchaseBillDraft(
            bill_id="Z-1",
            vendor_name="Surat Looms",
            vendor_gstin="24AABCS4321D1ZZ",
            invoice_no="SL/100",
            invoice_date=date(2026, 12, 3),
            hsn_or_sac="600622",
            taxable_value=Decimal("10000.00"),
            total_amount=Decimal("10000.00"),
        )
        r_zero_tax = reconcile_gstr2b(
            parse_gstr2b_json(raw_cn_n),
            [zero_tax_bill],
            brand_state="MH",
            brand_gstin="27AABCL1234C1Z4",
        )
        self.assertEqual(r_zero_tax.only_in_2b_count, 1)
        self.assertEqual(r_zero_tax.unbooked_only_in_2b_itc, Decimal("500.00"))

        # 4. Hard-blocked book bill consumes matching 2B invoice ONCE (never duplicated as ONLY_IN_2B)
        bad_math_sl = bill_sl.model_copy(update={"total_amount": Decimal("9000.00")})
        r_blk = reconcile_gstr2b(
            parse_gstr2b_json(raw_cn_n),
            [bad_math_sl],
            brand_state="MH",
            brand_gstin="27AABCL1234C1Z4",
        )
        self.assertEqual(r_blk.safe_end_state, SafeEndState.HARD_INTEGRITY_BLOCK)
        self.assertEqual(r_blk.only_in_2b_count, 0)
        self.assertEqual(r_blk.unbooked_only_in_2b_itc, ZERO)

        # 5. Explicit bills=[] exports 0 vouchers instead of falling back to sample bills
        r_empty_tally = client.post(
            "/api/v1/export/ca-pack", json={"export_format": "tally_xml", "bills": []}
        )
        self.assertEqual(r_empty_tally.status_code, 200)
        self.assertEqual(r_empty_tally.json()["vouchers_exported"], 0)

        # 6. CSV newline formula injection, Zoho unapproved bill label, BOM JSON & bad items error
        bom_doc = parse_gstr2b_json("\ufeff" + load_sample_gstr2b_json())
        self.assertEqual(bom_doc.parse_errors, ())
        bad_items_doc = parse_gstr2b_json(
            '{"data":{"gstin":"27AABCL1234C1Z4","docdata":{"b2b":[{"ctin":"24AABCS4321D1ZZ","inv":[{"inum":"X","items":"bad"}]}]}}}'
        )
        self.assertTrue(len(bad_items_doc.parse_errors) >= 1)

        batch_unapproved = reconcile_purchase_bill_batch(
            [bill_sl.model_copy(update={"confidence": Decimal("0.70")})],
            brand_state="MH",
        )
        evil_unapproved = batch_unapproved.bills[0].model_copy(
            update={"vendor_name": "\n=CMD('calc')"}
        )
        z_csv = export_zoho_books_bills_csv([evil_unapproved], posted_only=False)
        rows = list(csv.reader(StringIO(z_csv)))
        self.assertTrue(rows[1][2].startswith("'\n="))
        self.assertEqual(rows[1][12], "Pending Approval - Hold ITC")


if __name__ == "__main__":
    unittest.main()
