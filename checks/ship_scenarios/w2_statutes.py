"""Ship-readiness acceptance scenarios for Sprint W2 statutes & CA-pack fixes."""

from __future__ import annotations

import json
import tempfile
from datetime import date
from decimal import Decimal
from pathlib import Path

from defusedxml import ElementTree as ET
from fastapi.testclient import TestClient

from checks.scenario_types import ScenarioOutcome
from src.api.main import app, set_workspace_store
from src.db.store import WorkspaceStore
from src.engine.gst import validate_gstin
from src.engine.gsp_bridge import prepare_gsp_filing_bundle, recompute_ims_to_gstr2b
from src.engine.roc_dataroom import evaluate_roc_compliance, load_sample_roc_bundle
from src.engine.tds import calculate_tds
from src.schema import (
    EntityType,
    GSPAuthMode,
    GSPFilingPrepareRequest,
    IMSAction,
    IMSDocumentType,
    IMSInvoiceRecord,
    IMSRecomputeRequest,
    MetaTDSVendorKind,
    ROCComplianceRequest,
    SafeEndState,
    TDSCheckRequest,
    TDSDeducteeType,
    TDSSection,
)

BRAND_GSTIN = "27AABCL1234C1Z4"
VENDOR_GSTIN_MH = "27AABCP3322K1ZI"


def _new_client(tmp: str) -> TestClient:
    store = WorkspaceStore(Path(tmp) / "w2_ship.db")
    set_workspace_store(store)
    client = TestClient(app)
    resp = client.post(
        "/api/v1/workspace/profile",
        json={
            "brand_name": "Kora Botanics Pvt Ltd",
            "brand_gstin": BRAND_GSTIN,
            "brand_state": "MH",
            "entity_type": "private_limited",
            "prior_fy_turnover_inr": "15000000.00",
        },
    )
    if resp.status_code != 200:
        raise RuntimeError(resp.text)
    return client


def _bill(
    bill_id: str,
    invoice_no: str,
    invoice_date: str,
    taxable: str = "1000.00",
    cgst: str = "50.00",
    sgst: str = "50.00",
    vendor_name: str = "Test Vendor Pvt Ltd",
) -> dict[str, object]:
    return {
        "source": "pdf_digital",
        "bill_id": bill_id,
        "vendor_name": vendor_name,
        "vendor_gstin": VENDOR_GSTIN_MH,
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


def scenario_w2_tally_and_late_2b() -> ScenarioOutcome:
    """Verify month-filtered Tally XML metadata/stable GUIDs and late supplier GSTR-2B."""
    try:
        with tempfile.TemporaryDirectory() as tmp:
            client = _new_client(tmp)
            try:
                for draft in (
                    _bill("W2S-OCT", "TV/101", "2026-10-07"),
                    _bill("W2S-NOV", "TV/102", "2026-11-12"),
                    _bill("W2S-DEC", "TV/103", "2026-12-05", cgst="25.00", sgst="25.00"),
                ):
                    r = client.post(
                        "/api/v1/workspace/bills/save", json={"draft": draft}
                    )
                    if r.status_code != 200:
                        raise RuntimeError(r.text)
                r_xml = client.post(
                    "/api/v1/export/ca-pack",
                    json={
                        "export_format": "tally_xml",
                        "use_workspace_books": True,
                        "return_period": "122026",
                    },
                )
                xml_a = r_xml.json().get("content", "")
                r_xml_b = client.post(
                    "/api/v1/export/ca-pack",
                    json={
                        "export_format": "tally_xml",
                        "use_workspace_books": True,
                        "return_period": "122026",
                        "booking_date": "2026-12-24",
                    },
                )
                xml_b = r_xml_b.json().get("content", "")
                guids_a = [g.text for g in ET.fromstring(xml_a).findall(".//GUID")]
                guids_b = [g.text for g in ET.fromstring(xml_b).findall(".//GUID")]
                root = ET.fromstring(xml_a)
                tally_ok = (
                    r_xml.status_code == 200
                    and r_xml.json().get("vouchers_exported") == 1
                    and "TV/103" in xml_a
                    and "TV/101" not in xml_a
                    and "TV/102" not in xml_a
                    and "<DATE>20261205</DATE>" in xml_a
                    and "<REFERENCE>TV/103</REFERENCE>" in xml_a
                    and f"<PARTYGSTIN>{VENDOR_GSTIN_MH}</PARTYGSTIN>" in xml_a
                    and guids_a
                    and guids_a == guids_b
                    and root.find(".//VOUCHER") is not None
                )
            finally:
                set_workspace_store(None)

        with tempfile.TemporaryDirectory() as tmp:
            client = _new_client(tmp)
            try:
                late_bill = _bill(
                    "W2S-OCT-LF",
                    "LF/55",
                    "2026-10-20",
                    taxable="100000.00",
                    cgst="2500.00",
                    sgst="2500.00",
                    vendor_name="Late Filer Pvt Ltd",
                )
                r_bill = client.post(
                    "/api/v1/workspace/bills/save", json={"draft": late_bill}
                )
                g2b_json = json.dumps(
                    {
                        "data": {
                            "gstin": BRAND_GSTIN,
                            "rtnprd": "122026",
                            "docdata": {
                                "b2b": [
                                    {
                                        "ctin": VENDOR_GSTIN_MH,
                                        "trdnm": "Late Filer Pvt Ltd",
                                        "inv": [
                                            {
                                                "inum": "LF/55",
                                                "dt": "20-10-2026",
                                                "rev": "N",
                                                "itcavl": "Y",
                                                "txval": "100000.00",
                                                "cgst": "2500.00",
                                                "sgst": "2500.00",
                                                "val": "105000.00",
                                            }
                                        ],
                                    }
                                ]
                            },
                        }
                    }
                )
                r_2b = client.post(
                    "/api/v1/workspace/gstr2b/save",
                    json={
                        "brand_state": "MH",
                        "brand_gstin": BRAND_GSTIN,
                        "gstr2b_json": g2b_json,
                    },
                )
                r_prep = client.post(
                    "/api/v1/filing/prepare/122026",
                    json={"as_of_date": "2027-01-05"},
                )
                prep_body = r_prep.json()
                oth = next(
                    (
                        row
                        for row in prep_body.get("gstr3b_payload", {})
                        .get("itc_elg", {})
                        .get("itc_avl", [])
                        if row.get("ty") == "OTH"
                    ),
                    {},
                )
                recon_body = r_2b.json().get("recon", {})
                item_notes = " ".join(
                    " ".join(it.get("notes", []))
                    for it in recon_body.get("items", [])
                    if it.get("invoice_no") == "LF/55"
                )
                late_ok = (
                    r_bill.status_code == 200
                    and r_2b.status_code == 422
                    and recon_body.get("safe_claimable_itc_table_4a5") == "5000.00"
                    and recon_body.get("only_in_2b_count") == 0
                    and recon_body.get("matched_count") == 1
                    and "October 2026" in item_notes
                    and "LF/55" in item_notes
                    and "LATE_SUPPLIER_CREDIT_CONFIRM"
                    in {e.get("code") for e in recon_body.get("exceptions", [])}
                    and oth.get("camt") == "2500.00"
                    and oth.get("samt") == "2500.00"
                    and "INVOICE_ONLY_IN_GSTR2B"
                    not in {e.get("code") for e in prep_body.get("exceptions", [])}
                )
            finally:
                set_workspace_store(None)

        passed = tally_ok and late_ok and bool(guids_a)
        return ScenarioOutcome(
            feature_id="F05",
            scenario_id="W2-STATUTES-TALLY-LATE-2B",
            title="Tally XML Month Filter, Real Invoice Dates, Metadata, Stable GUIDs & Late Supplier GSTR-2B Match",
            passed=passed,
            safe_end_state="auto_verified" if passed else "needs_review",
            books_balanced=passed,
            metrics={"tally_ok": tally_ok, "late_2b_ok": late_ok},
            alerts=(),
            detail=(
                "Verified Dec-only Tally XML with bill dates, supplier invoice reference/GSTIN and cross-day stable GUIDs; "
                "Oct bill auto-matched Dec GSTR-2B to Rs 5,000 with no false ONLY_IN_2B alert."
            )
            if passed
            else f"W2 tally/late-2B scenario mismatch: tally_ok={tally_ok}, late_ok={late_ok}",
        )
    except Exception as exc:  # pragma: no cover - defensive harness boundary
        return ScenarioOutcome(
            feature_id="F05",
            scenario_id="W2-STATUTES-TALLY-LATE-2B",
            title="Tally XML & Late Supplier GSTR-2B Scenario",
            passed=False,
            safe_end_state="hard_integrity_block",
            books_balanced=False,
            metrics={},
            alerts=(f"Scenario crashed: {type(exc).__name__}: {exc}",),
            detail=f"W2 tally/late-2B scenario crashed: {type(exc).__name__}: {exc}",
        )


def scenario_w2_tds_gstr3b_ims() -> ScenarioOutcome:
    """Verify TDS Sec 393/Form 140, GSTR-3B 4(B)(1) Circular 170 and IMS Credit Note Pending."""
    try:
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
        tds_ok = (
            pre.statutory_act == "Income-tax Act, 1961"
            and pre.applicable_form == "Form 26Q"
            and post.statutory_act == "Income-tax Act, 2025"
            and post.applicable_section_label == "Section 393 (formerly 194C)"
            and post.applicable_form == "Form 140"
        )

        prep = prepare_gsp_filing_bundle(
            GSPFilingPrepareRequest(
                taxpayer_gstin=BRAND_GSTIN,
                entity_type=EntityType.PROPRIETORSHIP,
                return_period="122026",
                auth_mode=GSPAuthMode.EVC_OTP,
                ims_records=[
                    IMSInvoiceRecord(
                        ims_id="W2S-ELIG",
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
                        ims_id="W2S-FOOD",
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
        avl = {
            row["ty"]: row
            for row in prep.gstr3b_payload.get("itc_elg", {}).get("itc_avl", [])
        }
        rev = {
            row["ty"]: row
            for row in prep.gstr3b_payload.get("itc_elg", {}).get("itc_rev", [])
        }
        net = prep.gstr3b_payload.get("itc_elg", {}).get("itc_net", {})
        gstr3b_ok = (
            avl.get("OTH", {}).get("camt") == "600.00"
            and avl.get("OTH", {}).get("samt") == "600.00"
            and rev.get("RUL", {}).get("camt") == "100.00"
            and rev.get("RUL", {}).get("samt") == "100.00"
            and net.get("camt") == "500.00"
            and net.get("samt") == "500.00"
            and prep.table_4b1_sec_17_5_reversal == Decimal("200.00")
        )
        cn_pending = recompute_ims_to_gstr2b(
            IMSRecomputeRequest(
                recipient_gstin=BRAND_GSTIN,
                return_period="122026",
                as_of_date=date(2026, 12, 15),
                records=[
                    IMSInvoiceRecord(
                        ims_id="W2S-CN-PEND",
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
        ims_ok = (
            cn_pending.safe_end_state == SafeEndState.NEEDS_REVIEW
            and cn_pending.pending_count == 1
            and "IMS_PENDING_FORBIDDEN_ON_CN_OR_RCM"
            not in {e.code for e in cn_pending.exceptions}
            and any("next tax period" in w for w in cn_pending.warnings)
        )
        passed = tds_ok and gstr3b_ok and ims_ok
        return ScenarioOutcome(
            feature_id="F09",
            scenario_id="W2-STATUTES-TDS-4B1-IMS",
            title="TDS Sec 393/Form 140 by Date, GSTR-3B 4(B)(1) Per Circular 170 & IMS Credit Note Pending",
            passed=passed,
            safe_end_state="auto_verified" if passed else "needs_review",
            books_balanced=True,
            metrics={
                "tds_ok": tds_ok,
                "gstr3b_4b1_ok": gstr3b_ok,
                "ims_cn_pending_ok": ims_ok,
            },
            alerts=(),
            detail=(
                "Verified pre/post 1-Apr-2026 TDS regimes, Circular 170 full 4(A)(5) credit + 4(B)(1) reversal "
                "with unchanged net ITC, and IMS Credit Note Pending allowed within the time limit."
            )
            if passed
            else f"W2 TDS/4(B)(1)/IMS mismatch: tds={tds_ok}, gstr3b={gstr3b_ok}, ims={ims_ok}",
        )
    except Exception as exc:  # pragma: no cover
        return ScenarioOutcome(
            feature_id="F09",
            scenario_id="W2-STATUTES-TDS-4B1-IMS",
            title="TDS, 4(B)(1) and IMS Pending Scenario",
            passed=False,
            safe_end_state="hard_integrity_block",
            books_balanced=False,
            metrics={},
            alerts=(f"Scenario crashed: {type(exc).__name__}: {exc}",),
            detail=f"W2 TDS/4(B)(1)/IMS scenario crashed: {type(exc).__name__}: {exc}",
        )


def scenario_w2_roc_and_honest_gstin() -> ScenarioOutcome:
    """Verify MCA Dec 2025 Rs 10 Cr / Rs 100 Cr small-company limits and honest GSTIN label."""
    try:
        preset = dict(load_sample_roc_bundle()["presets"]["pvt_ltd_clean_all_filed"])
        small = evaluate_roc_compliance(
            ROCComplianceRequest.model_validate(
                {
                    **preset,
                    "paid_up_capital_inr": "80000000.00",
                    "turnover_inr": "800000000.00",
                }
            )
        )
        large = evaluate_roc_compliance(
            ROCComplianceRequest.model_validate(
                {
                    **preset,
                    "paid_up_capital_inr": "110000000.00",
                    "turnover_inr": "800000000.00",
                }
            )
        )
        roc_ok = (
            small.is_small_company
            and small.annual_return_form == "MGT-7A"
            and not large.is_small_company
            and large.annual_return_form == "MGT-7"
        )
        gstin_res = validate_gstin(BRAND_GSTIN)
        note = str(getattr(gstin_res, "verification_note", ""))
        gstin_ok = (
            gstin_res.valid
            and "format looks right" in note.lower()
            and "Maharashtra" in note
            and "verify active status on gst.gov.in" in note.lower()
            and "verified" not in note.lower()
        )
        passed = roc_ok and gstin_ok
        return ScenarioOutcome(
            feature_id="F13",
            scenario_id="W2-STATUTES-ROC-GSTIN",
            title="ROC Small Company Rs 10 Cr / Rs 100 Cr Thresholds & Honest GSTIN Format Wording",
            passed=passed,
            safe_end_state="auto_verified" if passed else "needs_review",
            books_balanced=True,
            metrics={"roc_ok": roc_ok, "gstin_honest_ok": gstin_ok},
            alerts=(),
            detail=(
                "Verified Rs 8 Cr / Rs 80 Cr private limited is Small Company eligible for MGT-7A, "
                "over-limit company uses MGT-7, and GSTIN checksum wording never claims portal verification."
            )
            if passed
            else f"W2 ROC/GSTIN mismatch: roc_ok={roc_ok}, gstin_ok={gstin_ok}",
        )
    except Exception as exc:  # pragma: no cover
        return ScenarioOutcome(
            feature_id="F13",
            scenario_id="W2-STATUTES-ROC-GSTIN",
            title="ROC Thresholds & Honest GSTIN Scenario",
            passed=False,
            safe_end_state="hard_integrity_block",
            books_balanced=False,
            metrics={},
            alerts=(f"Scenario crashed: {type(exc).__name__}: {exc}",),
            detail=f"W2 ROC/GSTIN scenario crashed: {type(exc).__name__}: {exc}",
        )


SCENARIOS = [
    ("F05", scenario_w2_tally_and_late_2b),
    ("F09", scenario_w2_tds_gstr3b_ims),
    ("F13", scenario_w2_roc_and_honest_gstin),
]
