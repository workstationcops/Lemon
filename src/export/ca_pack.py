"""CA-ready Tally Prime XML, Zoho Books CSV, GSTR-2B CSV & GSTR-3B JSON export helpers.

Pure export serializer using exact Decimal string formatting (zero AI/HTTP imports,
zero floats, formula-injection sanitized CSV cells, and strict Dr == Cr Tally XML).
"""

from __future__ import annotations

import csv
import re
from decimal import Decimal
from io import StringIO
from typing import Any
from xml.sax.saxutils import escape as xml_escape

from src.schema import (
    GSTCheckResult,
    GSTR2BReconResult,
    PurchaseBillResult,
    Voucher,
)

ZERO = Decimal("0.00")
XML_ILLEGAL_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r", "\n", "\x0b", "\x0c")


def _sanitize_csv_cell(value: Any) -> str:
    """Neutralize spreadsheet formula injection (=, +, -, @, whitespace controls) on text cells."""
    text = str(value if value is not None else "")
    stripped = text.lstrip()
    if text.startswith(CSV_FORMULA_PREFIXES) or stripped.startswith(CSV_FORMULA_PREFIXES):
        return f"'{text}"
    return text


def _sanitize_xml_text(value: Any) -> str:
    """Strip XML 1.0 illegal control characters and XML-escape safely."""
    raw = str(value if value is not None else "")
    cleaned = XML_ILLEGAL_CONTROL_RE.sub("", raw)
    return xml_escape(cleaned, entities={'"': "&quot;", "'": "&apos;"})


def serialize_gst_check_pack(results: list[GSTCheckResult]) -> dict[str, object]:
    """Serialize GST check results into a CA-ready summary dictionary."""
    return {
        "count": len(results),
        "items": [
            {
                "safe_end_state": r.safe_end_state.value,
                "supply_type": r.supply_type.value,
                "paid_amount": str(r.paid_amount),
                "taxable_value": str(r.taxable_value),
                "gst_rate": str(r.gst_rate),
                "cgst": str(r.cgst),
                "sgst": str(r.sgst),
                "igst": str(r.igst),
                "total_tax": str(r.total_tax),
                "over_tax_risk": str(r.over_tax_risk),
                "warnings": list(r.warnings),
            }
            for r in results
        ],
    }


def export_gst_check_csv(results: list[GSTCheckResult]) -> str:
    """Export GST check results to CSV with exact stringified Decimals."""
    buf = StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        [
            "safe_end_state",
            "supply_type",
            "paid_amount",
            "taxable_value",
            "gst_rate",
            "cgst",
            "sgst",
            "igst",
            "total_tax",
            "over_tax_risk",
        ]
    )
    for r in results:
        writer.writerow(
            [
                r.safe_end_state.value,
                r.supply_type.value,
                str(r.paid_amount),
                str(r.taxable_value),
                str(r.gst_rate),
                str(r.cgst),
                str(r.sgst),
                str(r.igst),
                str(r.total_tax),
                str(r.over_tax_risk),
            ]
        )
    return buf.getvalue()


def export_tally_prime_xml(
    vouchers: list[Voucher],
    *,
    company_name: str = "Lemon Apparel Studio Pvt. Ltd.",
    voucher_type: str = "Journal",
) -> str:
    """Generate Tally Prime XML Voucher Import envelope with verified Dr == Cr lines."""
    safe_company = _sanitize_xml_text(company_name or "Lemon D2C Brand")
    safe_vtype = _sanitize_xml_text(voucher_type or "Journal")

    parts = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        "<ENVELOPE>",
        "  <HEADER>",
        "    <TALLYREQUEST>Import Data</TALLYREQUEST>",
        "  </HEADER>",
        "  <BODY>",
        "    <IMPORTDATA>",
        "      <REQUESTDESC>",
        "        <REPORTNAME>Vouchers</REPORTNAME>",
        "        <STATICVARIABLES>",
        f"          <SVCURRENTCOMPANY>{safe_company}</SVCURRENTCOMPANY>",
        "        </STATICVARIABLES>",
        "      </REQUESTDESC>",
        "      <REQUESTDATA>",
    ]

    for idx, v in enumerate(vouchers, start=1):
        if not v.lines:
            raise ValueError(f"Voucher #{idx} ('{v.purpose}') has zero ledger lines.")
        dr_sum = ZERO
        cr_sum = ZERO
        for line in v.lines:
            if line.dr < ZERO or line.cr < ZERO or (line.dr > ZERO and line.cr > ZERO):
                raise ValueError(
                    f"Invalid Dr/Cr amounts in voucher #{idx} ('{line.account}')."
                )
            dr_sum += line.dr
            cr_sum += line.cr
        if dr_sum != cr_sum or dr_sum <= ZERO:
            raise ValueError(
                f"Unbalanced voucher #{idx} ('{v.purpose}'): Dr={dr_sum} != Cr={cr_sum}."
            )

        tally_date = v.posting_date.strftime("%Y%m%d")
        safe_narration = _sanitize_xml_text(v.purpose)
        parts.extend(
            [
                '        <TALLYMESSAGE xmlns:UDF="TallyUDF">',
                f'          <VOUCHER VCHTYPE="{safe_vtype}" ACTION="Create">',
                f"            <DATE>{tally_date}</DATE>",
                f"            <VOUCHERTYPENAME>{safe_vtype}</VOUCHERTYPENAME>",
                f"            <NARRATION>{safe_narration}</NARRATION>",
            ]
        )
        for line in v.lines:
            safe_ledger = _sanitize_xml_text(line.account)
            if line.dr > ZERO:
                deemed = "Yes"
                amount_str = f"-{line.dr}"
            else:
                deemed = "No"
                amount_str = f"{line.cr}"
            parts.extend(
                [
                    "            <ALLLEDGERENTRIES.LIST>",
                    f"              <LEDGERNAME>{safe_ledger}</LEDGERNAME>",
                    f"              <ISDEEMEDPOSITIVE>{deemed}</ISDEEMEDPOSITIVE>",
                    f"              <AMOUNT>{amount_str}</AMOUNT>",
                    "            </ALLLEDGERENTRIES.LIST>",
                ]
            )
        parts.extend(
            [
                "          </VOUCHER>",
                "        </TALLYMESSAGE>",
            ]
        )

    parts.extend(
        [
            "      </REQUESTDATA>",
            "    </IMPORTDATA>",
            "  </BODY>",
            "</ENVELOPE>",
        ]
    )
    return "\n".join(parts)


def _itc_eligibility_label(bill: PurchaseBillResult) -> str:
    if bill.sec_17_5_blocked:
        return "Ineligible - Sec 17(5)"
    if bill.blocked_itc > ZERO:
        return "Ineligible - Other State GST"
    if not bill.posted_to_ledger:
        return "Pending Approval - Hold ITC"
    if bill.is_rcm:
        return "Eligible - RCM Services"
    if bill.eligible_goods_itc > ZERO:
        return "Eligible - Goods"
    if bill.eligible_services_itc > ZERO:
        return "Eligible - Services"
    return "No GST Credit"


def export_zoho_books_bills_csv(
    bills: list[PurchaseBillResult],
    *,
    posted_only: bool = True,
) -> str:
    """Export purchase bills in Zoho Books import format with exact Decimals & formula safety."""
    buf = StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        [
            "Bill Number",
            "Bill Date",
            "Vendor Name",
            "Vendor GSTIN",
            "Category",
            "HSN/SAC",
            "Currency",
            "SubTotal",
            "CGST Amount",
            "SGST Amount",
            "IGST Amount",
            "Total",
            "ITC Eligibility",
            "Safe Status",
        ]
    )
    for b in bills:
        if posted_only and not b.posted_to_ledger:
            continue
        writer.writerow(
            [
                _sanitize_csv_cell(b.invoice_no or b.bill_id),
                b.invoice_date.isoformat() if b.invoice_date else "",
                _sanitize_csv_cell(b.vendor_name),
                _sanitize_csv_cell(b.vendor_gstin),
                _sanitize_csv_cell(b.category.value),
                _sanitize_csv_cell(b.hsn_or_sac),
                _sanitize_csv_cell(b.currency),
                str(b.taxable_value),
                str(b.cgst),
                str(b.sgst),
                str(b.igst),
                str(b.total_amount),
                _sanitize_csv_cell(_itc_eligibility_label(b)),
                _sanitize_csv_cell(b.safe_end_state.value),
            ]
        )
    return buf.getvalue()


def export_gstr2b_recon_csv(recon: GSTR2BReconResult) -> str:
    """Export line-by-line GSTR-2B vs Books reconciliation sheet for CA review."""
    buf = StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        [
            "Match Status",
            "Supplier GSTIN",
            "Supplier Name",
            "Invoice No",
            "Invoice Date",
            "Books Taxable",
            "Books Tax",
            "GSTR-2B Taxable",
            "GSTR-2B Tax",
            "Tax Variance",
            "Safe Claimable ITC",
            "At Risk ITC",
            "Ineligible ITC",
            "Action Required",
        ]
    )
    for item in recon.items:
        writer.writerow(
            [
                _sanitize_csv_cell(item.status.value),
                _sanitize_csv_cell(item.supplier_gstin),
                _sanitize_csv_cell(item.supplier_name),
                _sanitize_csv_cell(item.invoice_no),
                item.invoice_date.isoformat() if item.invoice_date else "",
                str(item.books_taxable),
                str(item.books_tax),
                str(item.gstr2b_taxable),
                str(item.gstr2b_tax),
                str(item.tax_variance),
                str(item.safe_claimable_itc),
                str(item.at_risk_itc),
                str(item.ineligible_itc),
                _sanitize_csv_cell(item.action_required),
            ]
        )
    return buf.getvalue()


def export_gstr3b_ca_summary_json(
    recon: GSTR2BReconResult,
    *,
    brand_gstin: str = "",
    return_period: str = "",
) -> dict[str, Any]:
    """Produce CA-ready GSTR-3B ITC Table 3.1(d) / 4(A) / 4(B) / 4(D)(1) JSON summary."""
    gstin = brand_gstin.strip().upper() or recon.recipient_gstin
    period = return_period.strip() or recon.return_period
    return {
        "schema_version": "1.0",
        "brand_gstin": gstin,
        "return_period": period,
        "safe_end_state": recon.safe_end_state.value,
        "gstr3b_tables": {
            "table_3_1_d_inward_rcm_igst_liability": str(recon.rcm_itc_table_4a3),
            "table_4_a_3_inward_rcm_itc": str(recon.rcm_itc_table_4a3),
            "table_4_a_1_import_of_goods_itc": str(recon.import_goods_itc_table_4a1),
            "table_4_a_4_isd_itc": str(recon.isd_itc_table_4a4),
            "table_4_a_5_all_other_safe_itc": str(recon.safe_claimable_itc_table_4a5),
            "table_4_b_net_itc_reversal": str(recon.net_itc_reversal_table_4b),
            "table_4_d_1_ineligible_sec_17_5_and_blocked": str(
                recon.ineligible_itc_table_4d1
            ),
        },
        "reconciliation_kpis": {
            "matched_count": recon.matched_count,
            "value_mismatch_count": recon.value_mismatch_count,
            "missing_in_2b_count": recon.missing_in_2b_count,
            "ineligible_count": recon.ineligible_count,
            "only_in_2b_count": recon.only_in_2b_count,
            "rcm_self_assessed_count": recon.rcm_self_assessed_count,
            "at_risk_itc_missing_or_mismatch": str(recon.at_risk_itc_missing_or_mismatch),
            "unbooked_only_in_2b_itc": str(recon.unbooked_only_in_2b_itc),
            "cdnr_net_itc_adjustment": str(recon.cdnr_net_itc_adjustment),
        },
        "vendor_followups_needed": [
            {
                "vendor_name": n.vendor_name,
                "vendor_gstin": n.vendor_gstin,
                "invoice_no": n.invoice_no,
                "stuck_itc": str(n.stuck_itc),
                "issue_status": n.issue_status.value,
                "whatsapp_message": n.whatsapp_message,
            }
            for n in recon.whatsapp_nudges
        ],
        "plain_english_summary": recon.plain_english_summary,
    }
