"""Sprint B2 tests: 1-click Complete CA Audit Pack (.zip) & honest ROC Data Room."""

from __future__ import annotations

import base64
import csv
import hashlib
import io
import json
import re
import tempfile
import unittest
from defusedxml import ElementTree as ET
import zipfile
from datetime import date
from decimal import Decimal
from io import StringIO
from pathlib import Path

from fastapi.testclient import TestClient

from src.api.main import (
    _compile_period_filing_context,
    app,
    set_workspace_store,
)
from src.db.store import WorkspaceStore
from src.engine.purchase_bills import reconcile_purchase_bill_batch
from src.engine.roc_dataroom import (
    build_ca_cs_data_room_handoff,
    evaluate_roc_compliance,
    load_sample_roc_bundle,
)
from src.export.ca_audit_pack import CAAuditPackError, build_complete_ca_audit_pack_zip
from src.export.gstn_gstr1 import validate_gstn_gstr1_payload
from src.export.gstn_gstr3b import validate_gstn_gstr3b_payload
from src.schema import (
    CACSHandoffRequest,
    CompanyCreateRequest,
    EntityType,
    Posting,
    PurchaseBillDraft,
    ROCComplianceRequest,
    SafeEndState,
    SalesReconSummary,
    TDSRegisterCreateRequest,
    UnifiedFilingPrepareRequest,
)

ROOT = Path(__file__).resolve().parents[1]
BRAND_GSTIN = "27AABCL1234C1Z4"
BUYER_GSTIN_MH = "27AABCP3322K1ZI"
VENDOR_GSTIN_GJ = "24AABCS4321D1ZZ"
META_GSTIN = "06AABCF9012F1Z0"
SPICE_GSTIN = "27AABCG5544H1ZM"


def _sales_csvs(
    *,
    seller_state: str,
    order_prefix: int,
    month: int,
    day_start: int,
) -> tuple[str, str, str]:
    """Build deterministic Shopify + Shiprocket + Razorpay CSVs with B2B/B2C/RTO."""
    if seller_state == "MH":
        shopify_rows = [
            (
                f"#{order_prefix}1",
                f"2026-{month:02d}-{day_start:02d} 10:00:00 +0530",
                "paid",
                "fulfilled",
                BUYER_GSTIN_MH,
                "Maharashtra",
                "100000.00",
                "5000.00",
                "105000.00",
                "1000.00",
                "100",
                "610910",
                "Notes",
            ),
            (
                f"#{order_prefix}2",
                f"2026-{month:02d}-{day_start + 1:02d} 10:00:00 +0530",
                "paid",
                "fulfilled",
                "",
                "Karnataka",
                "100000.00",
                "18000.00",
                "118000.00",
                "100000.00",
                "1",
                "610910",
                "",
            ),
            (
                f"#{order_prefix}3",
                f"2026-{month:02d}-{day_start + 2:02d} 10:00:00 +0530",
                "paid",
                "fulfilled",
                "",
                "Maharashtra",
                "2000.00",
                "100.00",
                "2100.00",
                "1000.00",
                "2",
                "610910",
                "",
            ),
            (
                f"#{order_prefix}4",
                f"2026-{month:02d}-{day_start + 3:02d} 10:00:00 +0530",
                "paid",
                "fulfilled",
                BUYER_GSTIN_MH,
                "Maharashtra",
                "1000.00",
                "50.00",
                "1050.00",
                "1000.00",
                "1",
                "610910",
                "",
            ),
        ]
    else:
        shopify_rows = [
            (
                f"#{order_prefix}1",
                f"2026-{month:02d}-{day_start:02d} 10:00:00 +0530",
                "paid",
                "fulfilled",
                "",
                "Karnataka",
                "1000.00",
                "50.00",
                "1050.00",
                "1000.00",
                "1",
                "610910",
                "",
            )
        ]
    shopify_header = (
        "Name,Created at,Financial Status,Fulfillment Status,Payment Method,Shipping Name,"
        "Shipping Province,Buyer GSTIN,Subtotal,Taxes,Total,Lineitem price,Lineitem quantity,"
        "Lineitem name,Lineitem sku,HSN,Currency,Notes"
    )
    shopify_lines = [shopify_header]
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
            oid,
            created,
            fin,
            ful,
            gstin,
            state,
            subtotal,
            taxes,
            total,
            price,
            qty,
            hsn,
            notes,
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


def _gstr2b_payload(gstin: str, return_period: str) -> str:
    return json.dumps(
        {
            "data": {
                "gstin": gstin,
                "rtnprd": return_period,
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
                        },
                        {
                            "ctin": META_GSTIN,
                            "trdnm": "Facebook India Online Services Pvt. Ltd.",
                            "inv": [
                                {
                                    "inum": "FBIN-2627-8841",
                                    "dt": "08-12-2026",
                                    "rev": "N",
                                    "itcavl": "Y",
                                    "txval": "25000.00",
                                    "igst": "4500.00",
                                    "cess": "0.00",
                                    "val": "29500.00",
                                }
                            ],
                        },
                    ]
                },
            }
        }
    )


def _create_company(
    store: WorkspaceStore,
    company_id: str,
    name: str,
    gstin: str = BRAND_GSTIN,
    state: str = "MH",
) -> None:
    store.create_company(
        CompanyCreateRequest(
            company_id=company_id,
            brand_name=name,
            gstin=gstin,
            state_code=state,
            entity_type=EntityType.PRIVATE_LIMITED,
            prior_fy_turnover_inr=Decimal("15000000.00"),
        )
    )


def _assert_manifest_digests(test: unittest.TestCase, zf: zipfile.ZipFile) -> str:
    manifest = zf.read("MANIFEST.txt").decode("utf-8")
    test.assertTrue(manifest.strip())
    all_other = {name for name in zf.namelist() if name != "MANIFEST.txt"}
    checksum_lines = [
        line for line in manifest.splitlines() if line.strip() and not line.startswith("#")
    ]
    test.assertEqual(len(checksum_lines), len(all_other))
    seen: set[str] = set()
    for line in checksum_lines:
        digest, path = line.split("  ", 1)
        test.assertRegex(digest, r"^[0-9a-f]{64}$")
        test.assertEqual(digest, hashlib.sha256(zf.read(path)).hexdigest(), path)
        seen.add(path)
    test.assertEqual(seen, all_other)
    return manifest


class TestB2CAAuditPack(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = WorkspaceStore(Path(self._tmp.name) / "lemon_b2_test.db")
        set_workspace_store(self.store)
        self.client = TestClient(app)
        token_resp = self.client.get("/api/v1/security/csrf")
        self.assertEqual(token_resp.status_code, 200)
        self.headers = {"X-Lemon-CSRF": token_resp.json()["csrf_token"]}

    def tearDown(self) -> None:
        set_workspace_store(None)
        self._tmp.cleanup()

    def test_complete_ca_audit_pack_e2e_zip_contents_and_sha256(self) -> None:
        cid = "co-b2"
        _create_company(self.store, cid, "Kora Botanics Pvt Ltd", BRAND_GSTIN, "MH")

        # Sales + Shiprocket COD + Razorpay + RTO credit note
        shopify_csv, shiprocket_csv, razorpay_csv = _sales_csvs(
            seller_state="MH", order_prefix=3000, month=12, day_start=2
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
                "company_id": cid,
                "return_period": "122026",
            },
        )
        self.assertIn(r_sales.status_code, (200, 422), r_sales.text)
        self.assertGreaterEqual(len(r_sales.json()["summary"]["outward_lines"]), 4)
        self.assertGreaterEqual(len(r_sales.json()["summary"]["credit_notes"]), 1)

        # Purchase bills: goods, Meta ads, foreign SaaS RCM, Sec 17(5) blocked, formula injection.
        bill_specs = [
            PurchaseBillDraft(
                bill_id="B2-GOODS",
                vendor_name="Surat Looms",
                vendor_gstin=VENDOR_GSTIN_GJ,
                invoice_no="SL-122026-01",
                invoice_date=date(2026, 12, 5),
                hsn_or_sac="600622",
                description="Cotton Interlock Knit Fabric Rolls",
                taxable_value=Decimal("20000.00"),
                igst=Decimal("1000.00"),
                total_amount=Decimal("21000.00"),
                confidence=Decimal("0.98"),
                founder_approved=True,
            ),
            PurchaseBillDraft(
                bill_id="B2-META",
                vendor_name="Facebook India Online Services Pvt. Ltd.",
                vendor_gstin=META_GSTIN,
                invoice_no="FBIN-2627-8841",
                invoice_date=date(2026, 12, 8),
                hsn_or_sac="998365",
                description="Meta India Instagram & Facebook Ad Spend",
                taxable_value=Decimal("25000.00"),
                igst=Decimal("4500.00"),
                total_amount=Decimal("29500.00"),
                confidence=Decimal("0.98"),
                founder_approved=True,
            ),
            PurchaseBillDraft(
                bill_id="B2-SAAS",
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
            PurchaseBillDraft(
                bill_id="B2-BLOCKED",
                vendor_name="Spice Garden Restaurant & Cafe",
                vendor_gstin=SPICE_GSTIN,
                invoice_no="SG/2627/442",
                invoice_date=date(2026, 12, 10),
                hsn_or_sac="996331",
                description="Team Lunch Food & Beverages (Restaurant Dine-In)",
                taxable_value=Decimal("4200.00"),
                cgst=Decimal("105.00"),
                sgst=Decimal("105.00"),
                total_amount=Decimal("4410.00"),
                confidence=Decimal("0.98"),
                founder_approved=True,
            ),
            PurchaseBillDraft(
                bill_id="B2-EVIL",
                vendor_name='=HYPERLINK("http://evil","x")',
                vendor_gstin=BUYER_GSTIN_MH,
                invoice_no="EVIL-122026",
                invoice_date=date(2026, 12, 12),
                hsn_or_sac="481910",
                description="Corrugated shipping cartons",
                taxable_value=Decimal("500.00"),
                cgst=Decimal("25.00"),
                sgst=Decimal("25.00"),
                total_amount=Decimal("550.00"),
                confidence=Decimal("0.98"),
                founder_approved=True,
            ),
        ]
        for draft in bill_specs:
            self.store.save_purchase_bill(
                draft,
                company_id=cid,
                booking_date=date(2026, 12, 14),
                return_period="122026",
            )

        # Original bill files: PDF + PNG, malicious traversal name + duplicate raw invoice.pdf.
        pdf_bytes = b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog >>\nendobj\n%%EOF\n"
        png_bytes = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR-original-png-bytes"
        blocked_pdf_bytes = b"%PDF-1.4\nblocked invoice original\n%%EOF\n"
        self.store.save_bill_document(
            "B2-GOODS",
            filename="../../escape/inv#1.pdf",
            mime_type="application/pdf",
            file_bytes=pdf_bytes,
            company_id=cid,
        )
        self.store.save_bill_document(
            "B2-META",
            filename="invoice.pdf",
            mime_type="image/png",
            file_bytes=png_bytes,
            company_id=cid,
        )
        self.store.save_bill_document(
            "B2-BLOCKED",
            filename="invoice.pdf",
            mime_type="application/pdf",
            file_bytes=blocked_pdf_bytes,
            company_id=cid,
        )

        r_g2b = self.client.post(
            "/api/v1/workspace/gstr2b/save",
            headers=self.headers,
            json={
                "brand_state": "MH",
                "brand_gstin": BRAND_GSTIN,
                "gstr2b_json": _gstr2b_payload(BRAND_GSTIN, "122026"),
                "booking_date": "2026-12-14",
                "company_id": cid,
            },
        )
        self.assertIn(r_g2b.status_code, (200, 422), r_g2b.text)

        # TDS entries: resident 194C + 194J for 26Q/Challan 281, non-resident 195 for 27Q.
        self.store.record_tds_entry(
            TDSRegisterCreateRequest(
                company_id=cid,
                section="194C",
                vendor_name="Acme Packaging Pvt Ltd",
                vendor_pan="AABCP1234C",
                deductee_type="company",
                invoice_no="B2-26Q-1",
                invoice_date=date(2026, 12, 14),
                invoice_taxable_inr=Decimal("50000.00"),
            )
        )
        self.store.record_tds_entry(
            TDSRegisterCreateRequest(
                company_id=cid,
                section="194J_PROF",
                vendor_name="Sharma Legal LLP",
                vendor_pan="AABCS5678L",
                deductee_type="firm_llp",
                invoice_no="B2-26Q-2",
                invoice_date=date(2026, 12, 16),
                invoice_taxable_inr=Decimal("40000.00"),
            )
        )
        self.store.record_tds_entry(
            TDSRegisterCreateRequest(
                company_id=cid,
                section="195",
                vendor_name="Foreign SaaS Ltd",
                deductee_type="foreign_non_resident",
                invoice_no="B2-195-1",
                invoice_date=date(2026, 12, 17),
                invoice_taxable_inr=Decimal("100000.00"),
                sec_195_treaty_rate=Decimal("0.10"),
                dtaa_country="Ireland",
                has_trc_and_form10f=True,
            )
        )

        r_put = self.client.put(
            "/api/v1/filing/credit-ledger/122026",
            headers=self.headers,
            json={
                "company_id": cid,
                "opening_itc_igst": "1000.00",
                "opening_itc_cgst": "200.00",
                "opening_itc_sgst": "200.00",
            },
        )
        self.assertEqual(r_put.status_code, 200, r_put.text)

        resp = self.client.get(
            "/api/v1/export/ca-audit-pack/122026",
            params={"company_id": cid},
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertTrue(resp.headers["content-type"].startswith("application/zip"))
        disposition = resp.headers["content-disposition"]
        self.assertIn("attachment; filename=", disposition)
        self.assertRegex(
            disposition,
            r'filename="lemon_ca_audit_pack_[a-z0-9-]+_122026_\d{8}_\d{6}Z\.zip"',
        )
        self.assertEqual(resp.headers.get("x-content-type-options"), "nosniff")
        expected_sha = hashlib.sha256(resp.content).hexdigest()
        self.assertEqual(resp.headers.get("x-lemon-audit-pack-sha256"), expected_sha)

        with zipfile.ZipFile(io.BytesIO(resp.content)) as zf:
            self.assertIsNone(zf.testzip())
            names = zf.namelist()
            required = [
                "01_gst_filing/gstr1_offline_122026.json",
                "01_gst_filing/gstr3b_offline_122026.json",
                "01_gst_filing/gstr3b_summary_122026.json",
                "01_gst_filing/gstr2b_recon_122026.csv",
                "02_registers/sales_rto_cod_razorpay_register_122026.csv",
                "02_registers/purchase_register_122026.csv",
                "02_registers/tds_26q_working_122026.csv",
                "02_registers/tds_challan_281_122026.csv",
                "02_registers/tds_27q_sec195_review_122026.csv",
                "03_books_and_tally/tally_prime_vouchers_122026.xml",
                "03_books_and_tally/trial_balance_122026.csv",
                "03_books_and_tally/trial_balance_122026.json",
                "04_roc_and_ca_dataroom/roc_dataroom_summary_122026.json",
                "MANIFEST.txt",
            ]
            for path in required:
                self.assertIn(path, names)
                self.assertGreater(len(zf.read(path)), 0, path)

            # Zip-slip checks
            for name in names:
                self.assertNotIn("..", name)
                self.assertFalse(name.startswith("/"))
                self.assertNotIn("\\", name)

            # GSTR-1 & GSTR-3B schema validation (official JSON uses unquoted numbers).
            gstr1_obj = json.loads(
                zf.read("01_gst_filing/gstr1_offline_122026.json").decode("utf-8"),
                parse_float=Decimal,
            )
            gstr3b_obj = json.loads(
                zf.read("01_gst_filing/gstr3b_offline_122026.json").decode("utf-8"),
                parse_float=Decimal,
            )
            self.assertEqual(validate_gstn_gstr1_payload(gstr1_obj), [])
            self.assertEqual(validate_gstn_gstr3b_payload(gstr3b_obj), [])

            g3b_summary = json.loads(zf.read("01_gst_filing/gstr3b_summary_122026.json"))
            self.assertEqual(g3b_summary["schema_version"], "2.0")
            self.assertEqual(
                g3b_summary["service_positioning"],
                "ROC Deadline Tracker & CA Audit Data Room",
            )
            self.assertIs(g3b_summary["live_mca_filing_supported"], False)
            self.assertIn("gstr3b_utilization", g3b_summary)
            self.assertEqual(
                Decimal(g3b_summary["gstr3b_utilization"]["opening_itc_igst"]),
                Decimal("1000.00"),
            )
            self.assertEqual(
                g3b_summary["schema_validation"]["gstr1_valid"],
                True,
            )
            self.assertEqual(
                g3b_summary["schema_validation"]["gstr3b_valid"],
                True,
            )

            gstr2b_csv = zf.read("01_gst_filing/gstr2b_recon_122026.csv").decode("utf-8")
            g2b_rows = list(csv.reader(StringIO(gstr2b_csv)))
            self.assertGreater(len(g2b_rows), 1)
            self.assertIn("Surat Looms", gstr2b_csv)

            sales_csv = zf.read(
                "02_registers/sales_rto_cod_razorpay_register_122026.csv"
            ).decode("utf-8")
            sales_rows = list(csv.DictReader(StringIO(sales_csv)))
            sales_types = {row["row_type"] for row in sales_rows}
            self.assertIn("SALE_INVOICE", sales_types)
            self.assertIn("RTO_CREDIT_NOTE", sales_types)
            self.assertIn("RECON_SUMMARY_COD", sales_types)
            self.assertIn("RECON_SUMMARY_RAZORPAY", sales_types)

            purchase_csv = zf.read("02_registers/purchase_register_122026.csv").decode(
                "utf-8"
            )
            purchase_rows = list(csv.DictReader(StringIO(purchase_csv)))
            purchase_ids = {row["bill_id"] for row in purchase_rows}
            for bill_id in ("B2-GOODS", "B2-META", "B2-SAAS", "B2-BLOCKED", "B2-EVIL"):
                self.assertIn(bill_id, purchase_ids)
            evil_row = [r for r in purchase_rows if r["bill_id"] == "B2-EVIL"][0]
            self.assertTrue(evil_row["vendor_name"].startswith("'="))
            self.assertIn("HYPERLINK", evil_row["vendor_name"])

            tds_26q = zf.read("02_registers/tds_26q_working_122026.csv").decode("utf-8")
            self.assertIn("Acme Packaging Pvt Ltd", tds_26q)
            self.assertIn("Sharma Legal LLP", tds_26q)
            self.assertNotIn("Foreign SaaS Ltd", tds_26q)

            tds_challan = zf.read("02_registers/tds_challan_281_122026.csv").decode(
                "utf-8"
            )
            challan_rows = list(csv.DictReader(StringIO(tds_challan)))
            self.assertGreaterEqual(len(challan_rows), 1)
            self.assertEqual(challan_rows[0]["financial_year"], "2026-27")
            self.assertEqual(challan_rows[0]["return_period"], "122026")
            total_challan = sum(
                (Decimal(row["total_tds_payable_inr"]) for row in challan_rows),
                Decimal("0.00"),
            )
            self.assertGreater(total_challan, Decimal("0.00"))

            tds_27q = zf.read(
                "02_registers/tds_27q_sec195_review_122026.csv"
            ).decode("utf-8")
            tds_27q_rows = list(csv.DictReader(StringIO(tds_27q)))
            # The one logged by hand, and the saved foreign bill nobody logged (no amount on it).
            self.assertEqual(len(tds_27q_rows), 2)
            self.assertIn("Foreign SaaS Ltd", {row["deductee_name"] for row in tds_27q_rows})
            self.assertEqual({row["section_code"] for row in tds_27q_rows}, {"195"})

            # Tally Prime XML: masters before vouchers, GUID/REMOTEID and per-voucher Dr==Cr.
            xml_text = zf.read(
                "03_books_and_tally/tally_prime_vouchers_122026.xml"
            ).decode("utf-8")
            root = ET.fromstring(xml_text)
            all_elems = list(root.iter())
            ledger_positions = [i for i, e in enumerate(all_elems) if e.tag == "LEDGER"]
            voucher_positions = [
                i for i, e in enumerate(all_elems) if e.tag == "VOUCHER"
            ]
            self.assertTrue(ledger_positions)
            self.assertTrue(voucher_positions)
            self.assertLess(max(ledger_positions), min(voucher_positions))
            vouchers = root.findall(".//VOUCHER")
            for voucher in vouchers:
                self.assertTrue((voucher.findtext("GUID") or "").strip())
                self.assertTrue((voucher.findtext("REMOTEID") or "").strip())
                amounts = [
                    Decimal(a.text or "0.00")
                    for a in voucher.findall(".//ALLLEDGERENTRIES.LIST/AMOUNT")
                ]
                self.assertTrue(amounts)
                self.assertEqual(sum(amounts, Decimal("0.00")), Decimal("0.00"))
            consolidated_vouchers = [
                v
                for v in vouchers
                if "Consolidated Sales" in (v.findtext("NARRATION") or "")
            ]
            self.assertTrue(consolidated_vouchers)
            self.assertEqual(
                consolidated_vouchers[0].findtext("VOUCHERTYPENAME"),
                "Journal",
            )
            self.assertNotEqual(
                consolidated_vouchers[0].findtext("VOUCHERTYPENAME"),
                "Credit Note",
            )

            tb_csv = zf.read("03_books_and_tally/trial_balance_122026.csv").decode(
                "utf-8"
            )
            tb_rows = list(csv.DictReader(StringIO(tb_csv)))
            tb_dr = sum((Decimal(r["debit_inr"]) for r in tb_rows), Decimal("0.00"))
            tb_cr = sum((Decimal(r["credit_inr"]) for r in tb_rows), Decimal("0.00"))
            self.assertEqual(tb_dr, tb_cr)
            self.assertGreater(tb_dr, Decimal("0.00"))

            tb_json = json.loads(
                zf.read("03_books_and_tally/trial_balance_122026.json")
            )
            self.assertIs(tb_json["books_balanced"], True)
            self.assertEqual(Decimal(tb_json["total_dr_inr"]), tb_dr)
            self.assertEqual(Decimal(tb_json["total_cr_inr"]), tb_cr)
            self.assertEqual(Decimal(tb_json["difference_inr"]), Decimal("0.00"))

            roc_json = json.loads(
                zf.read("04_roc_and_ca_dataroom/roc_dataroom_summary_122026.json")
            )
            self.assertEqual(
                roc_json["service_positioning"],
                "ROC Deadline Tracker & CA Audit Data Room",
            )
            self.assertIs(roc_json["live_mca_filing_supported"], False)
            self.assertIn("does NOT", roc_json["honest_scope_note"])
            self.assertIs(roc_json["books_summary"]["books_balanced"], True)
            self.assertEqual(roc_json["books_summary"]["original_bill_files_attached"], 3)
            self.assertGreaterEqual(roc_json["books_summary"]["tds_quarter_entries_count"], 3)
            self.assertIs(roc_json["books_summary"]["has_sales_recon"], True)
            self.assertIs(roc_json["books_summary"]["has_gstr2b_recon"], True)

            original_paths = [
                n for n in names if n.startswith("05_original_bills/")
            ]
            self.assertEqual(len(original_paths), 3)
            original_bytes = {zf.read(p) for p in original_paths}
            self.assertIn(pdf_bytes, original_bytes)
            self.assertIn(png_bytes, original_bytes)
            self.assertIn(blocked_pdf_bytes, original_bytes)
            self.assertFalse(any("inv#" in p for p in original_paths))

            manifest = _assert_manifest_digests(self, zf)
            self.assertIn("ROC Deadline Tracker & CA Audit Data Room", manifest)
            self.assertIn("does NOT perform live MCA V3 or GSTN portal filing", manifest)
            self.assertIn("Books Balanced: true", manifest)

        ws = self.store.get_workspace_state(company_id=cid)
        self.assertIn("ca_audit_pack_exported", {ev.action for ev in ws.audit_events})

    def test_seeded_sample_workspace_one_click_zip(self) -> None:
        r_seed = self.client.post("/api/v1/workspace/seed-sample", headers=self.headers)
        self.assertEqual(r_seed.status_code, 200, r_seed.text)

        resp = self.client.get("/api/v1/export/ca-audit-pack/122026")
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertTrue(resp.headers["content-type"].startswith("application/zip"))
        self.assertEqual(resp.headers.get("x-lemon-filing-ready"), "false")
        self.assertEqual(
            resp.headers.get("x-lemon-audit-pack-sha256"),
            hashlib.sha256(resp.content).hexdigest(),
        )

        with zipfile.ZipFile(io.BytesIO(resp.content)) as zf:
            self.assertIsNone(zf.testzip())
            manifest = _assert_manifest_digests(self, zf)
            summary = json.loads(
                zf.read("01_gst_filing/gstr3b_summary_122026.json")
            )
            self.assertGreater(len(summary["exceptions"]), 0)
            self.assertIs(summary["filing_ready"], False)
            exception_codes = {ex["code"] for ex in summary["exceptions"]}
            self.assertTrue(any(code in manifest for code in exception_codes))
            self.assertNotIn("Exception Codes: NONE", manifest)
            self.assertIn("ROC Deadline Tracker & CA Audit Data Room", manifest)

    def test_company_and_period_isolation(self) -> None:
        _create_company(self.store, "co-iso-a", "Alpha Threads Pvt Ltd", BRAND_GSTIN, "MH")
        _create_company(
            self.store,
            "co-iso-b",
            "Beta Secret Weaves LLP",
            "29AABCK7788M1ZL",
            "KA",
        )

        # Company A December bill + original PDF
        self.store.save_purchase_bill(
            PurchaseBillDraft(
                bill_id="A-DEC-1",
                vendor_name="A Dec Fabrics",
                vendor_gstin=VENDOR_GSTIN_GJ,
                invoice_no="A-DEC-INV",
                invoice_date=date(2026, 12, 5),
                hsn_or_sac="600622",
                taxable_value=Decimal("10000.00"),
                igst=Decimal("500.00"),
                total_amount=Decimal("10500.00"),
                confidence=Decimal("0.98"),
                founder_approved=True,
            ),
            company_id="co-iso-a",
            return_period="122026",
            booking_date=date(2026, 12, 14),
        )
        self.store.save_bill_document(
            "A-DEC-1",
            filename="a_dec_invoice.pdf",
            mime_type="application/pdf",
            file_bytes=b"%PDF-1.4\nA DEC PDF\n%%EOF\n",
            company_id="co-iso-a",
        )
        # Company A November bill + original PDF (different period)
        self.store.save_purchase_bill(
            PurchaseBillDraft(
                bill_id="A-NOV-1",
                vendor_name="A Nov Fabrics",
                vendor_gstin=VENDOR_GSTIN_GJ,
                invoice_no="A-NOV-INV",
                invoice_date=date(2026, 11, 10),
                hsn_or_sac="600622",
                taxable_value=Decimal("8000.00"),
                igst=Decimal("400.00"),
                total_amount=Decimal("8400.00"),
                confidence=Decimal("0.98"),
                founder_approved=True,
            ),
            company_id="co-iso-a",
            return_period="112026",
            booking_date=date(2026, 11, 20),
        )
        self.store.save_bill_document(
            "A-NOV-1",
            filename="a_nov_invoice.pdf",
            mime_type="application/pdf",
            file_bytes=b"%PDF-1.4\nA NOV PDF\n%%EOF\n",
            company_id="co-iso-a",
        )
        # Company B December bill + original PDF
        self.store.save_purchase_bill(
            PurchaseBillDraft(
                bill_id="B-DEC-1",
                vendor_name="B Secret Supplier",
                vendor_gstin=VENDOR_GSTIN_GJ,
                invoice_no="B-DEC-INV",
                invoice_date=date(2026, 12, 6),
                hsn_or_sac="600622",
                taxable_value=Decimal("15000.00"),
                igst=Decimal("750.00"),
                total_amount=Decimal("15750.00"),
                confidence=Decimal("0.98"),
                founder_approved=True,
            ),
            company_id="co-iso-b",
            return_period="122026",
            booking_date=date(2026, 12, 14),
        )
        self.store.save_bill_document(
            "B-DEC-1",
            filename="b_dec_invoice.pdf",
            mime_type="application/pdf",
            file_bytes=b"%PDF-1.4\nB SECRET PDF\n%%EOF\n",
            company_id="co-iso-b",
        )

        # Distinct TDS entries per company (and a Nov entry for A to verify Challan period scoping)
        self.store.record_tds_entry(
            TDSRegisterCreateRequest(
                company_id="co-iso-a",
                section="194C",
                vendor_name="A Dec Fabrics",
                vendor_pan="AABCP1234C",
                deductee_type="company",
                invoice_no="A-TDS-DEC",
                invoice_date=date(2026, 12, 14),
                invoice_taxable_inr=Decimal("50000.00"),
            )
        )
        self.store.record_tds_entry(
            TDSRegisterCreateRequest(
                company_id="co-iso-a",
                section="194J_PROF",
                vendor_name="A Nov Legal",
                vendor_pan="AABCS5678L",
                deductee_type="firm_llp",
                invoice_no="A-TDS-NOV",
                invoice_date=date(2026, 11, 20),
                invoice_taxable_inr=Decimal("40000.00"),
            )
        )
        self.store.record_tds_entry(
            TDSRegisterCreateRequest(
                company_id="co-iso-b",
                section="194C",
                vendor_name="B Secret Supplier",
                vendor_pan="AABCB9012D",
                deductee_type="company",
                invoice_no="B-TDS-DEC",
                invoice_date=date(2026, 12, 15),
                invoice_taxable_inr=Decimal("60000.00"),
            )
        )

        resp = self.client.get(
            "/api/v1/export/ca-audit-pack/122026",
            params={"company_id": "co-iso-a"},
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        with zipfile.ZipFile(io.BytesIO(resp.content)) as zf:
            _assert_manifest_digests(self, zf)
            all_bytes = {name: zf.read(name) for name in zf.namelist()}
            joined = b"\n".join(all_bytes.values())
            self.assertIn(b"A DEC PDF", all_bytes["05_original_bills/A-DEC-1_a_dec_invoice.pdf"])
            self.assertNotIn(b"A NOV PDF", joined)
            self.assertNotIn(b"B SECRET PDF", joined)
            self.assertNotIn(b"A-NOV-1", joined)
            self.assertNotIn(b"B-DEC-1", joined)
            self.assertNotIn(b"B Secret Supplier", joined)
            self.assertNotIn(b"112026", joined)

            purchase_csv = all_bytes["02_registers/purchase_register_122026.csv"].decode(
                "utf-8"
            )
            self.assertIn("A-DEC-1", purchase_csv)
            self.assertNotIn("A-NOV-1", purchase_csv)
            self.assertNotIn("B-DEC-1", purchase_csv)

            tds_26q_csv = all_bytes[
                "02_registers/tds_26q_working_122026.csv"
            ].decode("utf-8")
            self.assertIn("A Nov Legal", tds_26q_csv)
            self.assertIn("A-TDS-NOV", tds_26q_csv)
            self.assertNotIn("B Secret Supplier", tds_26q_csv)
            self.assertNotIn("B-TDS-DEC", tds_26q_csv)

            challan_csv = all_bytes[
                "02_registers/tds_challan_281_122026.csv"
            ].decode("utf-8")
            self.assertIn("122026", challan_csv)
            self.assertNotIn("A-TDS-NOV", challan_csv)
            self.assertNotIn("A Nov Legal", challan_csv)
            self.assertNotIn("B Secret Supplier", challan_csv)
            self.assertNotIn("B-TDS-DEC", challan_csv)

            roc_json = json.loads(
                all_bytes["04_roc_and_ca_dataroom/roc_dataroom_summary_122026.json"]
            )
            self.assertEqual(roc_json["company_id"], "co-iso-a")
            self.assertEqual(roc_json["company_name"], "Alpha Threads Pvt Ltd")

    def test_fail_closed_blocks_and_json_format_and_post_endpoint(self) -> None:
        # Invalid periods
        for bad_period in ("2026-12", "132026"):
            r_bad = self.client.get(f"/api/v1/export/ca-audit-pack/{bad_period}")
            self.assertEqual(r_bad.status_code, 422, bad_period)
            self.assertEqual(r_bad.json()["safe_end_state"], "hard_integrity_block")

        # CR/LF injection attempt in return_period must fail closed cleanly (no header injection).
        r_crlf = self.client.get(
            "/api/v1/export/ca-audit-pack/122026%0D%0AX-Injected:1"
        )
        self.assertEqual(r_crlf.status_code, 422)
        self.assertNotIn("x-injected", {k.lower() for k in r_crlf.headers})

        # Unknown company
        r_unknown = self.client.get(
            "/api/v1/export/ca-audit-pack/122026",
            params={"company_id": "does-not-exist"},
        )
        self.assertEqual(r_unknown.status_code, 422)
        self.assertEqual(r_unknown.json()["safe_end_state"], "hard_integrity_block")

        # Missing GSTIN company
        _create_company(self.store, "co-blank-gst", "Blank GSTIN Co", "", "MH")
        r_blank = self.client.get(
            "/api/v1/export/ca-audit-pack/122026",
            params={"company_id": "co-blank-gst"},
        )
        self.assertEqual(r_blank.status_code, 422)
        self.assertEqual(r_blank.json()["code"], "INVALID_BRAND_GSTIN")

        # Seed sample workspace -> needs_review workspace for require_auto_verified + JSON/POST tests.
        r_seed = self.client.post("/api/v1/workspace/seed-sample", headers=self.headers)
        self.assertEqual(r_seed.status_code, 200, r_seed.text)
        sample_company_id = r_seed.json()["active_company_id"]

        r_require = self.client.get(
            "/api/v1/export/ca-audit-pack/122026",
            params={"require_auto_verified": "true"},
        )
        self.assertEqual(r_require.status_code, 422)
        self.assertEqual(r_require.json()["code"], "AUTO_VERIFIED_REQUIRED")

        r_bad_fmt = self.client.get(
            "/api/v1/export/ca-audit-pack/122026", params={"format": "pdf"}
        )
        self.assertEqual(r_bad_fmt.status_code, 422)
        self.assertEqual(r_bad_fmt.json()["code"], "INVALID_OUTPUT_FORMAT")

        # format=json returns metadata + zip_base64 whose decoded bytes match zip_sha256.
        r_json = self.client.get(
            "/api/v1/export/ca-audit-pack/122026", params={"format": "json"}
        )
        self.assertEqual(r_json.status_code, 200, r_json.text)
        body = r_json.json()
        decoded_zip = base64.b64decode(body["zip_base64"])
        self.assertEqual(hashlib.sha256(decoded_zip).hexdigest(), body["zip_sha256"])
        self.assertEqual(body["files_count"], len(body["files"]))
        self.assertEqual(body["service_positioning"], "ROC Deadline Tracker & CA Audit Data Room")
        self.assertIs(body["live_mca_filing_supported"], False)

        # POST endpoint respects practitioner_name + opening ITC overrides.
        r_post = self.client.post(
            "/api/v1/export/ca-audit-pack/122026",
            headers=self.headers,
            params={"format": "json"},
            json={
                "company_id": sample_company_id,
                "practitioner_name": "CA B2 Auditor",
                "opening_itc_igst": "1234.00",
                "opening_itc_cgst": "100.00",
                "opening_itc_sgst": "100.00",
            },
        )
        self.assertEqual(r_post.status_code, 200, r_post.text)
        post_body = r_post.json()
        post_zip = base64.b64decode(post_body["zip_base64"])
        self.assertEqual(hashlib.sha256(post_zip).hexdigest(), post_body["zip_sha256"])
        with zipfile.ZipFile(io.BytesIO(post_zip)) as zf:
            roc_json = json.loads(
                zf.read("04_roc_and_ca_dataroom/roc_dataroom_summary_122026.json")
            )
            self.assertEqual(roc_json["practitioner_name"], "CA B2 Auditor")
            g3b_json = json.loads(
                zf.read("01_gst_filing/gstr3b_summary_122026.json")
            )
            self.assertEqual(
                Decimal(g3b_json["gstr3b_utilization"]["opening_itc_igst"]),
                Decimal("1234.00"),
            )
            self.assertEqual(
                Decimal(g3b_json["gstr3b_utilization"]["opening_itc_cgst"]),
                Decimal("100.00"),
            )

        # Direct builder rejects unbalanced sales trial balance.
        ctx = _compile_period_filing_context(
            self.store,
            "122026",
            UnifiedFilingPrepareRequest(company_id=sample_company_id),
        )
        unbalanced_sales = SalesReconSummary(
            safe_end_state=SafeEndState.AUTO_VERIFIED,
            total_orders=1,
            prepaid_orders=1,
            cod_orders=0,
            delivered_or_dispatched_orders=1,
            rto_orders=0,
            cancelled_or_unshipped_orders=0,
            trial_balance=(
                Posting(account="Sales_Revenue", dr=Decimal("0.00"), cr=Decimal("100.00")),
                Posting(account="Bank_Account", dr=Decimal("90.00"), cr=Decimal("0.00")),
            ),
        )
        empty_batch = reconcile_purchase_bill_batch(
            [],
            brand_state="MH",
            brand_gstin=BRAND_GSTIN,
            booking_date=None,
        )
        with self.assertRaises(CAAuditPackError) as cm:
            build_complete_ca_audit_pack_zip(
                company_id=sample_company_id,
                profile=ctx["profile"],
                return_period="122026",
                as_of_date=date(2026, 12, 15),
                prep=ctx["prep"],
                gstr1_offline_text=ctx["gstr1_offline_text"],
                gstr3b_offline_text=ctx["gstr3b_offline_text"],
                gstr1_errors=[],
                gstr3b_errors=[],
                sales_summary=unbalanced_sales,
                sales_recon_date=date(2026, 12, 15),
                sales_run_id="SAL-UNBAL",
                period_bills=[],
                gstr2b_recon=None,
                purchase_batch=empty_batch,
                tds_quarter_entries=[],
                tds_period_entries=[],
                original_bill_files=[],
                final_state=SafeEndState.AUTO_VERIFIED,
            )
        self.assertEqual(cm.exception.code, "UNBALANCED_SALES_TRIAL_BALANCE")

        # Negative dr/cr posting in sales trial balance raises INVALID_SALES_TRIAL_BALANCE_LINE.
        negative_sales = SalesReconSummary(
            safe_end_state=SafeEndState.AUTO_VERIFIED,
            total_orders=1,
            prepaid_orders=1,
            cod_orders=0,
            delivered_or_dispatched_orders=1,
            rto_orders=0,
            cancelled_or_unshipped_orders=0,
            trial_balance=(
                Posting(account="Sales_Revenue", dr=Decimal("-1.00"), cr=Decimal("100.00")),
                Posting(account="Bank_Account", dr=Decimal("101.00"), cr=Decimal("0.00")),
            ),
        )
        with self.assertRaises(CAAuditPackError) as cm_neg:
            build_complete_ca_audit_pack_zip(
                company_id=sample_company_id,
                profile=ctx["profile"],
                return_period="122026",
                as_of_date=date(2026, 12, 15),
                prep=ctx["prep"],
                gstr1_offline_text=ctx["gstr1_offline_text"],
                gstr3b_offline_text=ctx["gstr3b_offline_text"],
                gstr1_errors=[],
                gstr3b_errors=[],
                sales_summary=negative_sales,
                sales_recon_date=date(2026, 12, 15),
                sales_run_id="SAL-NEG",
                period_bills=[],
                gstr2b_recon=None,
                purchase_batch=empty_batch,
                tds_quarter_entries=[],
                tds_period_entries=[],
                original_bill_files=[],
                final_state=SafeEndState.AUTO_VERIFIED,
            )
        self.assertEqual(cm_neg.exception.code, "INVALID_SALES_TRIAL_BALANCE_LINE")

        # Crafted company_name with newline + forged checksum line cannot break MANIFEST headers.
        forged_line = "0" * 64 + "  forged.txt"
        crafted_profile = ctx["profile"].model_copy(
            update={"brand_name": f"Evil Co\n{forged_line}"}
        )
        forged_zip, forged_meta = build_complete_ca_audit_pack_zip(
            company_id=sample_company_id,
            profile=crafted_profile,
            return_period="122026",
            as_of_date=date(2026, 12, 15),
            prep=ctx["prep"],
            gstr1_offline_text=ctx["gstr1_offline_text"],
            gstr3b_offline_text=ctx["gstr3b_offline_text"],
            gstr1_errors=[],
            gstr3b_errors=[],
            sales_summary=None,
            sales_recon_date=None,
            sales_run_id="",
            period_bills=[],
            gstr2b_recon=None,
            purchase_batch=empty_batch,
            tds_quarter_entries=[],
            tds_period_entries=[],
            original_bill_files=[],
            final_state=SafeEndState.AUTO_VERIFIED,
        )
        self.assertIn("audited files (+ MANIFEST.txt)", forged_meta.plain_english_summary)
        with zipfile.ZipFile(io.BytesIO(forged_zip)) as zf:
            forged_manifest = _assert_manifest_digests(self, zf)
            self.assertIn("audited files (+ MANIFEST.txt)", forged_manifest)
            self.assertNotIn(f"\n{forged_line}\n", forged_manifest)
            for line in forged_manifest.splitlines():
                self.assertFalse(line.startswith(forged_line))

    def test_honest_roc_positioning_and_ui_wiring(self) -> None:
        b = load_sample_roc_bundle()
        roc_model = evaluate_roc_compliance(
            ROCComplianceRequest.model_validate(b["presets"]["pvt_ltd_clean_all_filed"])
        )
        self.assertEqual(
            roc_model.service_positioning,
            "ROC Deadline Tracker & CA Audit Data Room",
        )
        self.assertIs(roc_model.live_mca_filing_supported, False)
        self.assertIn("does not perform live MCA V3", roc_model.honest_scope_note)

        hand_model = build_ca_cs_data_room_handoff(
            CACSHandoffRequest.model_validate(
                {**b["handoff_default"], "include_workspace_books": False}
            )
        )
        self.assertEqual(
            hand_model.service_positioning,
            "ROC Deadline Tracker & CA Audit Data Room",
        )
        self.assertIs(hand_model.live_mca_filing_supported, False)
        self.assertIn("does not file forms directly on MCA V3", hand_model.honest_scope_note)
        self.assertEqual(hand_model.audit_pack_download_url, "")

        r_roc = self.client.post(
            "/api/v1/roc/evaluate",
            headers=self.headers,
            json=b["presets"]["pvt_ltd_clean_all_filed"],
        )
        self.assertEqual(r_roc.status_code, 200, r_roc.text)
        self.assertEqual(
            r_roc.json()["service_positioning"],
            "ROC Deadline Tracker & CA Audit Data Room",
        )
        self.assertIs(r_roc.json()["live_mca_filing_supported"], False)

        r_hand = self.client.post(
            "/api/v1/roc/ca-handoff",
            headers=self.headers,
            json=b["handoff_default"],
        )
        self.assertEqual(r_hand.status_code, 200, r_hand.text)
        hand_body = r_hand.json()
        self.assertEqual(
            hand_body["service_positioning"],
            "ROC Deadline Tracker & CA Audit Data Room",
        )
        self.assertIs(hand_body["live_mca_filing_supported"], False)
        self.assertRegex(
            hand_body["audit_pack_download_url"],
            r"^/api/v1/export/ca-audit-pack/\d{6}$",
        )

        pages_dir = ROOT / "frontend" / "src" / "pages"
        for filename in ("SetupPage.tsx", "MonthlyFilingTab.tsx"):
            source = (pages_dir / filename).read_text(encoding="utf-8")
            self.assertIn("Download Complete CA Audit Pack (.zip)", source, filename)
            self.assertIn("ROC Deadline Tracker & CA Audit Data Room", source, filename)
        setup_source = (pages_dir / "SetupPage.tsx").read_text(encoding="utf-8")
        features_dir = pages_dir.parent / "features" / "helpers"
        helper_source = (pages_dir / "HelpersTab.tsx").read_text(encoding="utf-8") + (
            features_dir / "DeadlinesHelper.tsx"
        ).read_text(encoding="utf-8")
        self.assertIn("Download Complete CA Audit Pack (.zip)", helper_source)
        self.assertIn("Yearly deadlines and CA pack", helper_source)
        self.assertIn("does not file forms directly on the MCA portal", setup_source)
        self.assertIn("It does not file with the company register.", helper_source)
        self.assertNotRegex(
            setup_source + helper_source,
            r"(?i)(we|lemon)\s+(file|files|submit|submits)\s+forms\s+directly\s+on\s+mca",
        )
        self.assertIsNotNone(re.search(r"ROC Deadline Tracker", setup_source))


if __name__ == "__main__":
    unittest.main()
