"""Sprint W2-Statutes tests: Tally export integrity, late GSTR-2B, TDS 393/140, 4(B)(1), IMS CN pending, ROC thresholds & honest GSTIN."""

from __future__ import annotations

import csv
import io
import json
import tempfile
import unittest
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

from defusedxml import ElementTree as ET
from fastapi.testclient import TestClient

from checks.fixed_day import hold_december_2026
from src.api.main import app, set_workspace_store
from src.db.store import WorkspaceStore
from src.engine.gsp_bridge import prepare_gsp_filing_bundle, recompute_ims_to_gstr2b
from src.engine.gstr2b import reconcile_gstr2b
from src.engine.roc_dataroom import evaluate_roc_compliance, load_sample_roc_bundle
from src.engine.tds import calculate_tds
from src.export.ca_pack import export_gstr3b_ca_summary_json, export_tally_prime_xml
from src.export.gstn_gstr3b import (
    dumps_gstn_gstr3b_json,
    validate_gstn_gstr3b_payload,
)
from src.export.tds_register import (
    build_tds_register_export,
    export_form_140_csv,
)
from src.ingest.gstr2b_json import parse_gstr2b_json
from src.schema import (
    EntityType,
    GSPAuthMode,
    GSPFilingPrepareRequest,
    IMSAction,
    IMSDocumentType,
    IMSInvoiceRecord,
    IMSRecomputeRequest,
    MetaTDSVendorKind,
    PurchaseBillDraft,
    ROCComplianceRequest,
    SafeEndState,
    TDSCheckRequest,
    TDSDeducteeType,
    TDSRegisterCreateRequest,
    TDSSection,
)
from src.engine.gst import validate_gstin

BRAND_GSTIN = "27AABCL1234C1Z4"
VENDOR_GSTIN_MH = "27AABCP3322K1ZI"


def _profile() -> dict[str, object]:
    return {
        "brand_name": "Kora Botanics Pvt Ltd",
        "brand_gstin": BRAND_GSTIN,
        "brand_state": "MH",
        "entity_type": "private_limited",
        "prior_fy_turnover_inr": "15000000.00",
    }


def _bill(
    *,
    bill_id: str,
    invoice_no: str,
    invoice_date: str,
    taxable: str = "1000.00",
    cgst: str = "50.00",
    sgst: str = "50.00",
    vendor_gstin: str = VENDOR_GSTIN_MH,
    vendor_name: str = "Test Vendor Pvt Ltd",
) -> dict[str, object]:
    return {
        "source": "pdf_digital",
        "bill_id": bill_id,
        "vendor_name": vendor_name,
        "vendor_gstin": vendor_gstin,
        "invoice_no": invoice_no,
        "invoice_date": invoice_date,
        "hsn_or_sac": "6109",
        "description": "Cotton T-shirts",
        "taxable_value": taxable,
        "cgst": cgst,
        "sgst": sgst,
        "igst": "0.00",
        "total_amount": str(Decimal(taxable) + Decimal(cgst) + Decimal(sgst)),
        "confidence": "0.98",
        "founder_approved": True,
    }


setUpModule = hold_december_2026


class TestW2TallyPrimeExport(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = WorkspaceStore(Path(self._tmp.name) / "w2_tally.db")
        set_workspace_store(self.store)
        self.client = TestClient(app)
        r_prof = self.client.post("/api/v1/workspace/profile", json=_profile())
        self.assertEqual(r_prof.status_code, 200, r_prof.text)

    def tearDown(self) -> None:
        set_workspace_store(None)
        self._tmp.cleanup()

    def _save(self, draft: dict[str, object]) -> None:
        resp = self.client.post("/api/v1/workspace/bills/save", json={"draft": draft})
        self.assertEqual(resp.status_code, 200, resp.text)

    def _export(self, **extra: object) -> dict[str, object]:
        payload = {
            "export_format": "tally_xml",
            "use_workspace_books": True,
            "return_period": "122026",
        }
        payload.update(extra)
        resp = self.client.post("/api/v1/export/ca-pack", json=payload)
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.json()

    def test_tally_filters_month_uses_real_dates_metadata_and_stable_guids(self) -> None:
        self._save(_bill(bill_id="W2-OCT", invoice_no="TV/101", invoice_date="2026-10-07"))
        self._save(_bill(bill_id="W2-NOV", invoice_no="TV/102", invoice_date="2026-11-12"))
        self._save(
            _bill(
                bill_id="W2-DEC",
                invoice_no="TV/103",
                invoice_date="2026-12-05",
                taxable="1000.00",
                cgst="25.00",
                sgst="25.00",
            )
        )

        first = self._export()
        xml_a = str(first["content"])
        self.assertEqual(first["vouchers_exported"], 1)
        for old in ("TV/101", "TV/102"):
            self.assertNotIn(old, xml_a)
        self.assertIn("TV/103", xml_a)
        self.assertIn("<DATE>20261205</DATE>", xml_a)
        self.assertIn("<EFFECTIVEDATE>20261205</EFFECTIVEDATE>", xml_a)
        self.assertIn("<REFERENCE>TV/103</REFERENCE>", xml_a)
        self.assertIn("<REFERENCEDATE>20261205</REFERENCEDATE>", xml_a)
        self.assertIn(f"<PARTYGSTIN>{VENDOR_GSTIN_MH}</PARTYGSTIN>", xml_a)
        today_str = datetime.now().strftime("%Y%m%d")
        if today_str != "20261205":
            self.assertNotIn(f"<DATE>{today_str}</DATE>", xml_a)

        root = ET.fromstring(xml_a)
        ledgers = [
            node.find("LEDGER")
            for node in root.findall(".//TALLYMESSAGE")
            if node.find("LEDGER") is not None
        ]
        gstin_ledgers = [
            ledg
            for ledg in ledgers
            if ledg is not None and ledg.findtext("PARTYGSTIN") == VENDOR_GSTIN_MH
        ]
        self.assertTrue(gstin_ledgers)

        second = self._export(booking_date="2026-12-24")
        xml_b = str(second["content"])
        guids_a = [g.text for g in ET.fromstring(xml_a).findall(".//GUID")]
        guids_b = [g.text for g in ET.fromstring(xml_b).findall(".//GUID")]
        remotes_a = [g.text for g in ET.fromstring(xml_a).findall(".//REMOTEID")]
        remotes_b = [g.text for g in ET.fromstring(xml_b).findall(".//REMOTEID")]
        self.assertTrue(guids_a)
        self.assertEqual(guids_a, guids_b)
        self.assertEqual(remotes_a, remotes_b)
        self.assertEqual(guids_a, remotes_a)

    def test_tally_direct_export_filters_by_return_period_and_bill_metadata(self) -> None:
        from src.engine.purchase_bills import reconcile_purchase_bill_batch

        d_oct = PurchaseBillDraft(
            bill_id="O1",
            vendor_name="Oct Vendor",
            vendor_gstin=VENDOR_GSTIN_MH,
            invoice_no="OCT/1",
            invoice_date=date(2026, 10, 7),
            hsn_or_sac="6109",
            taxable_value=Decimal("1000.00"),
            cgst=Decimal("25.00"),
            sgst=Decimal("25.00"),
            total_amount=Decimal("1050.00"),
            founder_approved=True,
        )
        d_dec = PurchaseBillDraft(
            bill_id="D1",
            vendor_name="Dec Vendor",
            vendor_gstin=VENDOR_GSTIN_MH,
            invoice_no="DEC/1",
            invoice_date=date(2026, 12, 5),
            hsn_or_sac="6109",
            taxable_value=Decimal("1000.00"),
            cgst=Decimal("25.00"),
            sgst=Decimal("25.00"),
            total_amount=Decimal("1050.00"),
            founder_approved=True,
        )
        batch = reconcile_purchase_bill_batch(
            [d_oct, d_dec],
            brand_state="MH",
            brand_gstin=BRAND_GSTIN,
            booking_date=date(2026, 12, 23),
        )
        xml = export_tally_prime_xml(
            list(batch.vouchers),
            return_period="122026",
            bill_results=list(batch.bills),
            brand_gstin=BRAND_GSTIN,
        )
        self.assertNotIn("OCT/1", xml)
        self.assertNotIn("Oct Vendor", xml)
        self.assertIn("DEC/1", xml)
        self.assertIn("<DATE>20261205</DATE>", xml)


class TestW2LateSupplierGSTR2B(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = WorkspaceStore(Path(self._tmp.name) / "w2_late2b.db")
        set_workspace_store(self.store)
        self.client = TestClient(app)
        r_prof = self.client.post("/api/v1/workspace/profile", json=_profile())
        self.assertEqual(r_prof.status_code, 200, r_prof.text)

    def tearDown(self) -> None:
        set_workspace_store(None)
        self._tmp.cleanup()

    def _gstr2b_doc(self) -> str:
        return json.dumps(
            {
                "chksum": "x",
                "data": {
                    "gstin": BRAND_GSTIN,
                    "rtnprd": "122026",
                    "version": "1.0",
                    "gendt": "14-01-2027",
                    "docdata": {
                        "b2b": [
                            {
                                "ctin": VENDOR_GSTIN_MH,
                                "trdnm": "Late Filer Pvt Ltd",
                                "supfildt": "10-01-2027",
                                "supprd": "122026",
                                "inv": [
                                    {
                                        "inum": "LF/55",
                                        "typ": "R",
                                        "dt": "20-10-2026",
                                        "val": 105000.00,
                                        "pos": "27",
                                        "rev": "N",
                                        "itcavl": "Y",
                                        "rsn": "",
                                        "diffprcnt": 1,
                                        "items": [
                                            {
                                                "num": 1,
                                                "rt": 5,
                                                "txval": 100000.00,
                                                "igst": 0,
                                                "cgst": 2500.00,
                                                "sgst": 2500.00,
                                                "cess": 0,
                                            }
                                        ],
                                        "txval": 100000.00,
                                        "igst": 0,
                                        "cgst": 2500.00,
                                        "sgst": 2500.00,
                                        "cess": 0,
                                    }
                                ],
                            }
                        ]
                    },
                },
            }
        )

    def test_oct_bill_auto_matches_dec_gstr2b_in_engine_api_and_filing_return(self) -> None:
        oct_draft = _bill(
            bill_id="OCT-LF-55",
            invoice_no="LF/55",
            invoice_date="2026-10-20",
            taxable="100000.00",
            cgst="2500.00",
            sgst="2500.00",
            vendor_name="Late Filer Pvt Ltd",
        )
        r_save = self.client.post(
            "/api/v1/workspace/bills/save", json={"draft": oct_draft}
        )
        self.assertEqual(r_save.status_code, 200, r_save.text)

        draft_model = PurchaseBillDraft.model_validate(oct_draft)
        doc = parse_gstr2b_json(self._gstr2b_doc())
        recon = reconcile_gstr2b(
            doc,
            [draft_model],
            brand_state="MH",
            brand_gstin=BRAND_GSTIN,
            booking_date=date(2027, 1, 5),
        )
        self.assertEqual(recon.safe_claimable_itc_table_4a5, Decimal("5000.00"))
        self.assertEqual(recon.only_in_2b_count, 0)
        self.assertEqual(recon.missing_in_2b_count, 0)
        self.assertNotIn("INVOICE_ONLY_IN_GSTR2B", {e.code for e in recon.exceptions})
        self.assertNotIn("ITC_MISSING_IN_GSTR2B", {e.code for e in recon.exceptions})
        lf_items = [it for it in recon.items if it.invoice_no == "LF/55"]
        self.assertEqual(len(lf_items), 1)
        item = lf_items[0]
        self.assertEqual(item.status.value, "matched")
        self.assertEqual(item.safe_claimable_itc, Decimal("5000.00"))
        joined_notes = " ".join(item.notes) + " " + item.action_required
        self.assertIn("October 2026", joined_notes)
        self.assertIn("LF/55", joined_notes)
        self.assertIn("confirm that you have not claimed it before", joined_notes.lower())
        self.assertIn("5,000.00", joined_notes)
        self.assertIn(
            "LATE_SUPPLIER_CREDIT_CONFIRM", {e.code for e in recon.exceptions}
        )

        r_save_2b = self.client.post(
            "/api/v1/workspace/gstr2b/save",
            json={
                "brand_state": "MH",
                "brand_gstin": BRAND_GSTIN,
                "gstr2b_json": self._gstr2b_doc(),
            },
        )
        self.assertEqual(r_save_2b.status_code, 422, r_save_2b.text)
        recon_body = r_save_2b.json()["recon"]
        self.assertEqual(recon_body["safe_claimable_itc_table_4a5"], "5000.00")
        self.assertEqual(recon_body["only_in_2b_count"], 0)
        self.assertIn(
            "LATE_SUPPLIER_CREDIT_CONFIRM",
            {e["code"] for e in recon_body["exceptions"]},
        )
        state = self.client.get("/api/v1/workspace/state").json()
        snapshot = state["latest_gstr2b_recon"]
        self.assertEqual(snapshot["safe_claimable_itc_table_4a5"], "5000.00")
        self.assertEqual(len(snapshot["late_bills"]), 1)

        r_prep = self.client.post(
            "/api/v1/filing/prepare/122026",
            json={"as_of_date": "2027-01-05", "nil_return_confirmed": True},
        )
        self.assertEqual(r_prep.status_code, 422, r_prep.text)
        body = r_prep.json()
        codes = {e["code"] for e in body.get("exceptions", [])}
        self.assertNotIn("INVOICE_ONLY_IN_GSTR2B", codes)
        self.assertNotIn("ITC_MISSING_IN_GSTR2B", codes)
        self.assertIn("LATE_SUPPLIER_CREDIT_CONFIRM", codes)
        gstr3b = body["gstr3b_payload"]
        oth = next(
            row for row in gstr3b["itc_elg"]["itc_avl"] if row["ty"] == "OTH"
        )
        self.assertEqual(oth["camt"], "2500.00")
        self.assertEqual(oth["samt"], "2500.00")
        self.assertEqual(body["safe_end_state"], "needs_review")


class TestW2TDS393AndForm140(unittest.TestCase):
    def test_tds_section_393_and_form_140_by_payment_date(self) -> None:
        pre = calculate_tds(
            TDSCheckRequest(
                entity_type=EntityType.PRIVATE_LIMITED,
                prior_fy_turnover_inr=Decimal("15000000.00"),
                vendor_kind=MetaTDSVendorKind.DOMESTIC_AGENCY,
                section=TDSSection.SEC_194C,
                deductee_type=TDSDeducteeType.COMPANY,
                invoice_taxable_inr=Decimal("50000.00"),
                invoice_date=date(2026, 3, 20),
            )
        )
        self.assertEqual(pre.statutory_act, "Income-tax Act, 1961")
        self.assertEqual(pre.legacy_section_ref, "194C")
        self.assertIn("194C", pre.applicable_section_label)
        self.assertEqual(pre.applicable_form, "Form 26Q")
        self.assertEqual(pre.tds_return_form, "26Q")

        post = calculate_tds(
            TDSCheckRequest(
                entity_type=EntityType.PRIVATE_LIMITED,
                prior_fy_turnover_inr=Decimal("15000000.00"),
                vendor_kind=MetaTDSVendorKind.DOMESTIC_AGENCY,
                section=TDSSection.SEC_194C,
                deductee_type=TDSDeducteeType.COMPANY,
                invoice_taxable_inr=Decimal("50000.00"),
                invoice_date=date(2026, 4, 15),
            )
        )
        self.assertEqual(post.statutory_act, "Income-tax Act, 2025")
        self.assertEqual(post.legacy_section_ref, "194C")
        self.assertEqual(post.applicable_section_label, "Section 393 (formerly 194C)")
        self.assertEqual(post.applicable_form, "Form 140")
        self.assertEqual(post.legacy_form_ref, "Form 26Q")
        self.assertEqual(post.tds_return_form, "26Q")

        post_195 = calculate_tds(
            TDSCheckRequest(
                entity_type=EntityType.PRIVATE_LIMITED,
                prior_fy_turnover_inr=Decimal("15000000.00"),
                vendor_kind=MetaTDSVendorKind.FOREIGN_SAAS,
                vendor_name="Foreign SaaS Ltd",
                section=TDSSection.SEC_195,
                invoice_taxable_inr=Decimal("100000.00"),
                invoice_date=date(2027, 3, 10),
                sec_195_treaty_rate=Decimal("0.10"),
                dtaa_country="Ireland",
                has_trc_and_form10f=True,
            )
        )
        self.assertEqual(post_195.statutory_act, "Income-tax Act, 2025")
        self.assertEqual(post_195.applicable_form, "Form 144")
        self.assertEqual(post_195.legacy_form_ref, "Form 27Q")
        self.assertIn("Section 393 (formerly 195)", post_195.applicable_section_label)

    def test_form_140_csv_export_and_api_with_injection_protection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = WorkspaceStore(Path(tmp) / "w2_tds.db")
            set_workspace_store(store)
            try:
                pre_result, _ = store.record_tds_entry(
                    TDSRegisterCreateRequest(
                        section=TDSSection.SEC_194C,
                        vendor_name="Old Vendor",
                        vendor_pan="AABCO1234A",
                        deductee_type=TDSDeducteeType.COMPANY,
                        invoice_no="OLD-1",
                        invoice_date=date(2026, 3, 20),
                        invoice_taxable_inr=Decimal("50000.00"),
                    )
                )
                post_result, _ = store.record_tds_entry(
                    TDSRegisterCreateRequest(
                        section=TDSSection.SEC_194C,
                        vendor_name='=HYPERLINK("http://evil","x")',
                        vendor_pan="AABCN1234B",
                        deductee_type=TDSDeducteeType.COMPANY,
                        invoice_no="NEW-1",
                        invoice_date=date(2026, 4, 15),
                        invoice_taxable_inr=Decimal("50000.00"),
                    )
                )
                self.assertEqual(pre_result.applicable_form, "Form 26Q")
                self.assertEqual(post_result.applicable_form, "Form 140")
                entries = store.list_tds_entries(financial_year="2026-27")
                totals = store.list_tds_vendor_fy_totals(financial_year="2026-27")
                export = build_tds_register_export("default", "2026-27", entries, totals)
                self.assertEqual(export.form_140_entry_count, 1)
                self.assertIn(
                    "applicable_section_label", export.form_140_csv.splitlines()[0]
                )
                self.assertIn("applicable_form", export.form_140_csv.splitlines()[0])
                rows = list(csv.DictReader(io.StringIO(export.form_140_csv)))
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]["invoice_no"], "NEW-1")
                self.assertNotIn("OLD-1", export.form_140_csv)
                self.assertTrue(rows[0]["deductee_name"].startswith("'="))
                self.assertEqual(
                    rows[0]["section_label"], "Section 393 (formerly 194C)"
                )
                self.assertEqual(rows[0]["applicable_form"], "Form 140")
                self.assertFalse(
                    any(
                        line.startswith(("=", "+", "-", "@"))
                        for line in export.form_140_csv.splitlines()
                    )
                )
                direct = export_form_140_csv(entries)
                self.assertTrue(direct.startswith("financial_year,quarter"))

                client = TestClient(app)
                token = client.get("/api/v1/security/csrf").json()["csrf_token"]
                headers = {"X-Lemon-CSRF": token}
                r_f26_format = client.get(
                    "/api/v1/tds/export/form-26q",
                    params={"financial_year": "2026-27", "format": "form_140_csv"},
                    headers=headers,
                )
                self.assertEqual(r_f26_format.status_code, 200, r_f26_format.text)
                self.assertIn(
                    "form_140_2026-27_all.csv",
                    r_f26_format.headers["content-disposition"],
                )
                self.assertIn("'=HYPERLINK", r_f26_format.text)
                self.assertNotIn("OLD-1", r_f26_format.text)
                r_f140 = client.get(
                    "/api/v1/tds/export/form-140",
                    params={"financial_year": "2026-27", "format": "csv"},
                    headers=headers,
                )
                self.assertEqual(r_f140.status_code, 200, r_f140.text)
                self.assertIn("text/csv", r_f140.headers["content-type"])
                self.assertIn("Form 140", r_f140.text)
            finally:
                set_workspace_store(None)


class TestW2GSTR3B4B1Circular170(unittest.TestCase):
    def test_ims_sec17_5_reports_full_4a5_and_reverses_in_4b1_net_unchanged(self) -> None:
        prep = prepare_gsp_filing_bundle(
            GSPFilingPrepareRequest(
                taxpayer_gstin=BRAND_GSTIN,
                entity_type=EntityType.PROPRIETORSHIP,
                return_period="122026",
                auth_mode=GSPAuthMode.EVC_OTP,
                ims_records=[
                    IMSInvoiceRecord(
                        ims_id="W2-ELIG-1",
                        supplier_gstin=VENDOR_GSTIN_MH,
                        supplier_name="Eligible Supplier",
                        invoice_no="ELIG-1",
                        invoice_date=date(2026, 12, 5),
                        doc_type=IMSDocumentType.B2B_INVOICE,
                        taxable_value=Decimal("10000.00"),
                        cgst=Decimal("500.00"),
                        sgst=Decimal("500.00"),
                        books_matched=True,
                        sec_17_5_ineligible=False,
                        action=IMSAction.ACCEPT,
                    ),
                    IMSInvoiceRecord(
                        ims_id="W2-FOOD-1",
                        supplier_gstin="27AABCG5544H1ZM",
                        supplier_name="Spice Garden",
                        invoice_no="FOOD-1",
                        invoice_date=date(2026, 12, 8),
                        doc_type=IMSDocumentType.B2B_INVOICE,
                        taxable_value=Decimal("2000.00"),
                        cgst=Decimal("100.00"),
                        sgst=Decimal("100.00"),
                        books_matched=True,
                        sec_17_5_ineligible=True,
                        action=IMSAction.ACCEPT,
                    ),
                ],
            )
        )
        self.assertEqual(prep.safe_end_state, SafeEndState.AUTO_VERIFIED)
        self.assertEqual(prep.ims_summary.recomputed_2b_net_itc, Decimal("1000.00"))
        self.assertEqual(prep.ims_summary.table_4b1_sec_17_5_reversal, Decimal("200.00"))
        self.assertEqual(prep.ims_summary.table_4d1_ineligible_itc, Decimal("200.00"))
        g3b = prep.gstr3b_payload
        avl = {row["ty"]: row for row in g3b["itc_elg"]["itc_avl"]}
        self.assertEqual(avl["OTH"]["camt"], "600.00")
        self.assertEqual(avl["OTH"]["samt"], "600.00")
        rev = {row["ty"]: row for row in g3b["itc_elg"]["itc_rev"]}
        self.assertEqual(rev["RUL"]["camt"], "100.00")
        self.assertEqual(rev["RUL"]["samt"], "100.00")
        net = g3b["itc_elg"]["itc_net"]
        self.assertEqual(net["camt"], "500.00")
        self.assertEqual(net["samt"], "500.00")
        inelg = {row["ty"]: row for row in g3b["itc_elg"]["itc_inelg"]}
        self.assertEqual(inelg["RUL"]["camt"], "0.00")
        self.assertEqual(inelg["RUL"]["samt"], "0.00")
        self.assertEqual(validate_gstn_gstr3b_payload(g3b), [])
        parsed = json.loads(dumps_gstn_gstr3b_json(g3b), parse_float=Decimal)
        self.assertEqual(validate_gstn_gstr3b_payload(parsed), [])

    def test_direct_gstr2b_blocked_credit_moves_to_4b1_and_net_same(self) -> None:
        prep = prepare_gsp_filing_bundle(
            GSPFilingPrepareRequest(
                taxpayer_gstin=BRAND_GSTIN,
                entity_type=EntityType.PROPRIETORSHIP,
                return_period="122026",
                auth_mode=GSPAuthMode.EVC_OTP,
                direct_gstr2b_itc_cgst=Decimal("500.00"),
                direct_gstr2b_itc_sgst=Decimal("500.00"),
                direct_gstr2b_inelig_cgst=Decimal("100.00"),
                direct_gstr2b_inelig_sgst=Decimal("100.00"),
            )
        )
        g3b = prep.gstr3b_payload
        avl = {row["ty"]: row for row in g3b["itc_elg"]["itc_avl"]}
        self.assertEqual(avl["OTH"]["camt"], "600.00")
        self.assertEqual(avl["OTH"]["samt"], "600.00")
        rev = {row["ty"]: row for row in g3b["itc_elg"]["itc_rev"]}
        self.assertEqual(rev["RUL"]["camt"], "100.00")
        self.assertEqual(rev["RUL"]["samt"], "100.00")
        self.assertEqual(g3b["itc_elg"]["itc_net"]["camt"], "500.00")
        self.assertEqual(g3b["itc_elg"]["itc_net"]["samt"], "500.00")
        self.assertEqual(validate_gstn_gstr3b_payload(g3b), [])

    def test_reconcile_gstr2b_and_ca_summary_expose_4b1(self) -> None:
        raw_2b = json.dumps(
            {
                "data": {
                    "gstin": BRAND_GSTIN,
                    "rtnprd": "122026",
                    "docdata": {
                        "b2b": [
                            {
                                "ctin": VENDOR_GSTIN_MH,
                                "trdnm": "Eligible Supplier",
                                "inv": [
                                    {
                                        "inum": "ELIG-1",
                                        "dt": "05-12-2026",
                                        "rev": "N",
                                        "itcavl": "Y",
                                        "txval": "10000.00",
                                        "cgst": "500.00",
                                        "sgst": "500.00",
                                        "val": "11000.00",
                                    }
                                ],
                            },
                            {
                                "ctin": "27AABCG5544H1ZM",
                                "trdnm": "Spice Garden",
                                "inv": [
                                    {
                                        "inum": "FOOD-1",
                                        "dt": "08-12-2026",
                                        "rev": "N",
                                        "itcavl": "Y",
                                        "txval": "2000.00",
                                        "cgst": "100.00",
                                        "sgst": "100.00",
                                        "val": "2200.00",
                                    }
                                ],
                            },
                        ]
                    },
                }
            }
        )
        bills = [
            PurchaseBillDraft(
                bill_id="ELIG-1",
                vendor_name="Eligible Supplier",
                vendor_gstin=VENDOR_GSTIN_MH,
                invoice_no="ELIG-1",
                invoice_date=date(2026, 12, 5),
                hsn_or_sac="6109",
                taxable_value=Decimal("10000.00"),
                cgst=Decimal("500.00"),
                sgst=Decimal("500.00"),
                total_amount=Decimal("11000.00"),
                founder_approved=True,
            ),
            PurchaseBillDraft(
                bill_id="FOOD-1",
                vendor_name="Spice Garden",
                vendor_gstin="27AABCG5544H1ZM",
                invoice_no="FOOD-1",
                invoice_date=date(2026, 12, 8),
                hsn_or_sac="996331",
                description="Team Lunch Food & Beverages",
                taxable_value=Decimal("2000.00"),
                cgst=Decimal("100.00"),
                sgst=Decimal("100.00"),
                total_amount=Decimal("2200.00"),
                founder_approved=True,
            ),
        ]
        recon = reconcile_gstr2b(
            parse_gstr2b_json(raw_2b),
            bills,
            brand_state="MH",
            brand_gstin=BRAND_GSTIN,
            booking_date=date(2026, 12, 14),
        )
        self.assertEqual(recon.safe_claimable_itc_table_4a5, Decimal("1000.00"))
        self.assertEqual(recon.ineligible_itc_table_4d1, Decimal("200.00"))
        self.assertEqual(recon.table_4b1_sec_17_5_reversal, Decimal("200.00"))
        self.assertEqual(recon.gstr3b_table_totals.get("4(B)(1)"), Decimal("200.00"))
        food_item = [it for it in recon.items if it.invoice_no == "FOOD-1"][0]
        self.assertEqual(food_item.gstr3b_table, "4(B)(1)")
        summary = export_gstr3b_ca_summary_json(recon, brand_gstin=BRAND_GSTIN)
        self.assertEqual(
            summary["gstr3b_tables"]["table_4_b_1_sec_17_5_reversal"], "200.00"
        )
        self.assertEqual(
            summary["gstr3b_tables"]["table_4_a_5_all_other_safe_itc"], "1000.00"
        )


class TestW2IMSCreditNotePending(unittest.TestCase):
    def test_credit_note_pending_allowed_within_time_limit_and_rcm_blocked(self) -> None:
        cn_only = recompute_ims_to_gstr2b(
            IMSRecomputeRequest(
                recipient_gstin=BRAND_GSTIN,
                return_period="122026",
                as_of_date=date(2026, 12, 15),
                records=[
                    IMSInvoiceRecord(
                        ims_id="W2-CN-PEND",
                        supplier_gstin="24AABCS4321D1ZZ",
                        supplier_name="Surat Looms",
                        invoice_no="CN-1",
                        invoice_date=date(2026, 12, 5),
                        doc_type=IMSDocumentType.ORIGINAL_CREDIT_NOTE,
                        taxable_value=Decimal("5000.00"),
                        igst=Decimal("250.00"),
                        action=IMSAction.PENDING,
                    )
                ],
            )
        )
        self.assertEqual(cn_only.safe_end_state, SafeEndState.NEEDS_REVIEW)
        self.assertEqual(cn_only.pending_count, 1)
        self.assertNotIn(
            "IMS_PENDING_FORBIDDEN_ON_CN_OR_RCM",
            {e.code for e in cn_only.exceptions},
        )
        joined = " ".join(cn_only.warnings).lower()
        self.assertIn("credit note", joined)
        self.assertIn("next tax period", joined)
        self.assertIn("time limit", joined)
        self.assertEqual(cn_only.items[0].effective_2b_status, "held_pending_next_month")

        rcm_only = recompute_ims_to_gstr2b(
            IMSRecomputeRequest(
                recipient_gstin=BRAND_GSTIN,
                return_period="122026",
                as_of_date=date(2026, 12, 15),
                records=[
                    IMSInvoiceRecord(
                        ims_id="W2-RCM-PEND",
                        supplier_gstin="06AABCB7890E1ZO",
                        supplier_name="Transport GTA",
                        invoice_no="RCM-1",
                        invoice_date=date(2026, 12, 6),
                        doc_type=IMSDocumentType.RCM_INVOICE,
                        taxable_value=Decimal("2000.00"),
                        igst=Decimal("100.00"),
                        action=IMSAction.PENDING,
                    )
                ],
            )
        )
        self.assertEqual(rcm_only.safe_end_state, SafeEndState.HARD_INTEGRITY_BLOCK)
        self.assertIn(
            "IMS_PENDING_FORBIDDEN_ON_CN_OR_RCM",
            {e.code for e in rcm_only.exceptions},
        )

        expired_cn = recompute_ims_to_gstr2b(
            IMSRecomputeRequest(
                recipient_gstin=BRAND_GSTIN,
                return_period="122026",
                as_of_date=date(2026, 12, 15),
                records=[
                    IMSInvoiceRecord(
                        ims_id="W2-CN-OLD",
                        supplier_gstin="24AABCS4321D1ZZ",
                        supplier_name="Surat Looms",
                        invoice_no="CN-OLD",
                        invoice_date=date(2024, 1, 10),
                        doc_type=IMSDocumentType.ORIGINAL_CREDIT_NOTE,
                        taxable_value=Decimal("5000.00"),
                        igst=Decimal("250.00"),
                        action=IMSAction.PENDING,
                    )
                ],
            )
        )
        self.assertEqual(expired_cn.safe_end_state, SafeEndState.HARD_INTEGRITY_BLOCK)
        self.assertIn(
            "IMS_PENDING_FORBIDDEN_ON_CN_OR_RCM",
            {e.code for e in expired_cn.exceptions},
        )


class TestW2ROCSmallCompanyThresholds(unittest.TestCase):
    def _clean_preset(self) -> dict[str, object]:
        bundle = load_sample_roc_bundle()
        return dict(bundle["presets"]["pvt_ltd_clean_all_filed"])

    def test_small_company_is_10cr_capital_and_100cr_turnover(self) -> None:
        small = evaluate_roc_compliance(
            ROCComplianceRequest.model_validate(
                {
                    **self._clean_preset(),
                    "paid_up_capital_inr": "80000000.00",
                    "turnover_inr": "800000000.00",
                }
            )
        )
        self.assertTrue(small.is_small_company)
        self.assertEqual(small.annual_return_form, "MGT-7A")
        self.assertEqual(small.safe_end_state, SafeEndState.AUTO_VERIFIED)

        boundary = evaluate_roc_compliance(
            ROCComplianceRequest.model_validate(
                {
                    **self._clean_preset(),
                    "paid_up_capital_inr": "100000000.00",
                    "turnover_inr": "1000000000.00",
                }
            )
        )
        self.assertTrue(boundary.is_small_company)

        large_cap = evaluate_roc_compliance(
            ROCComplianceRequest.model_validate(
                {
                    **self._clean_preset(),
                    "paid_up_capital_inr": "110000000.00",
                    "turnover_inr": "22000000.00",
                }
            )
        )
        self.assertFalse(large_cap.is_small_company)
        self.assertEqual(large_cap.annual_return_form, "MGT-7")

        large_turnover = evaluate_roc_compliance(
            ROCComplianceRequest.model_validate(
                {
                    **self._clean_preset(),
                    "paid_up_capital_inr": "1000000.00",
                    "turnover_inr": "1050000000.00",
                }
            )
        )
        self.assertFalse(large_turnover.is_small_company)
        self.assertEqual(large_turnover.annual_return_form, "MGT-7")


class TestW2HonestGSTINFormatLabel(unittest.TestCase):
    def test_valid_gstin_uses_honest_format_only_phrasing(self) -> None:
        res = validate_gstin(BRAND_GSTIN)
        self.assertTrue(res.valid)
        self.assertEqual(res.state_code, "MH")
        self.assertEqual(res.state_name, "Maharashtra")
        note = res.verification_note
        self.assertIn("format looks right", note.lower())
        self.assertIn("Maharashtra", note)
        self.assertIn("verify active status on gst.gov.in", note.lower())
        self.assertNotIn("verified", note.lower())
        dump = res.model_dump(mode="json")
        self.assertEqual(dump.get("verification_status"), "format_only")
        self.assertEqual(dump.get("verification_note"), note)

        client = TestClient(app)
        r_ok = client.get(f"/api/v1/gst/validate-gstin/{BRAND_GSTIN}")
        self.assertEqual(r_ok.status_code, 200)
        body = r_ok.json()
        self.assertIn("format looks right", body["verification_note"].lower())
        self.assertIn(
            "verify active status on gst.gov.in", body["verification_note"].lower()
        )
        self.assertNotIn("Verified GST", json.dumps(body))

    def test_invalid_gstin_does_not_claim_format_ok(self) -> None:
        res = validate_gstin("27AABCL1234C1Z9")
        self.assertFalse(res.valid)
        note = res.verification_note
        self.assertIn("One of its letters or digits is wrong", note)
        self.assertNotIn("format looks right", note.lower())


if __name__ == "__main__":
    unittest.main()
