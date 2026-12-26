"""Pure deterministic Complete CA Audit Pack (.zip) generator.

Zero AI/HTTP imports, zero float()/float literals, exact Decimal money formatting,
CSV formula-injection neutralization, strict Dr == Cr trial balance enforcement,
zip-slip-safe original attachment names, and SHA-256 MANIFEST verification.
"""

from __future__ import annotations

import csv
import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from defusedxml import ElementTree as ET
import zipfile
from datetime import date, datetime, timezone
from decimal import ROUND_HALF_UP, Decimal
from io import BytesIO, StringIO
from pathlib import Path
from typing import Any

from src.db.migrations import normalize_return_period
from src.engine.gst import validate_gstin
from src.engine.ledger import Ledger, UnbalancedVoucherError
from src.engine.purchase_bills import reconcile_purchase_bill_batch
from src.engine.tds import indian_fy_for_date, indian_quarter_for_date
from src.export.ca_pack import (
    _itc_eligibility_label,
    _tally_parent_group,
    export_gstr2b_recon_csv,
    export_gstr3b_ca_summary_json,
    export_tally_prime_xml,
)
from src.export.month_books import (
    RETURN_KINDS,
    RETURNS_CLEARING,
    MonthBooksError,
    clearing_account,
    gst_on_sales,
    gst_on_sales_in_return,
    ordered_total,
    sales_after_returns,
    month_sales_vouchers,
)
from src.export.tds_register import (
    build_challan_281_rows,
    export_challan_281_csv,
    export_form_26q_working_csv,
    export_form_27q_review_csv,
    export_form_140_csv,
    export_form_144_csv,
)
from src.schema import (
    BankMatchLine,
    BrandProfile,
    CAAuditPackFileEntry,
    CAAuditPackMetadata,
    CreditNote,
    EntityType,
    GSPFilingPrepareResult,
    GSPOutwardSupplyLine,
    GSTR2BReconResult,
    Posting,
    PurchaseBillBatchResult,
    ReconciliationException,
    SafeEndState,
    SalesReconSummary,
    StoredPurchaseBill,
    TDSRegisterEntryRecord,
)

ZERO = Decimal("0.00")
PAISE = Decimal("0.01")
CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r", "\n", "\x0b", "\x0c")

ROC_SERVICE_POSITIONING = "ROC Deadline Tracker & CA Audit Data Room"
ROC_SCOPE_NOTICE = (
    "ROC Deadline Tracker & CA Audit Data Room — Offline preparation pack only; "
    "Lemon does NOT perform live MCA V3 or GSTN portal filing."
)

TALLY_IMPORT_NOTE = (
    "If this month was imported before, turn on 'Overwrite voucher when a voucher with same "
    "GUID exists' in Tally's import settings. Then entries do not double."
)

_SALES_REGISTER_HEADERS = [
    "row_type",
    "return_period",
    "sales_run_id",
    "doc_date",
    "doc_no",
    "orig_order_id",
    "supply_kind",
    "buyer_gstin",
    "place_of_supply",
    "hsn_code",
    "uqc",
    "quantity",
    "taxable_value_inr",
    "cgst_inr",
    "sgst_inr",
    "igst_inr",
    "cess_inr",
    "gross_or_metric_inr",
    "status_or_code",
    "notes",
]

_PURCHASE_REGISTER_HEADERS = [
    "bill_id",
    "return_period",
    "invoice_no",
    "invoice_date",
    "vendor_name",
    "vendor_gstin",
    "source",
    "category",
    "hsn_or_sac",
    "currency",
    "usd_amount",
    "fx_rate",
    "taxable_value_inr",
    "cgst_inr",
    "sgst_inr",
    "igst_inr",
    "rcm_igst_payable_inr",
    "total_amount_inr",
    "eligible_goods_itc_inr",
    "eligible_services_itc_inr",
    "blocked_itc_inr",
    "sec_17_5_blocked",
    "itc_eligibility",
    "posted_to_ledger",
    "founder_approved",
    "has_original_file",
    "safe_end_state",
    "summary",
]

_GSTR2B_RECON_HEADERS = [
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


class CAAuditPackError(ValueError):
    """Fail-closed error raised when a Complete CA Audit Pack cannot be built safely."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code.strip()
        self.message = message.strip()
        super().__init__(self.message)


def _q(value: Decimal) -> Decimal:
    return value.quantize(PAISE, rounding=ROUND_HALF_UP)


def _money(value: Decimal) -> str:
    return format(_q(value), "f")


def _sanitize_csv_cell(value: Any) -> str:
    """Flatten newlines and neutralize spreadsheet formula-injection prefixes safely."""
    if value is None:
        return ""
    text = str(value)
    text = text.replace("\r\n", " ").replace("\r", " ").replace("\n", " ")
    stripped = text.lstrip()
    if text.startswith(CSV_FORMULA_PREFIXES) or stripped.startswith(CSV_FORMULA_PREFIXES):
        return f"'{text}"
    return text


def _sanitize_slug(raw: str, default: str = "company") -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (raw or "").strip().lower()).strip("-")
    slug = slug[:32].strip("-")
    return slug or default


def _sanitize_attachment_filename(
    bill_id: str,
    raw_filename: str,
    used_names: set[str],
) -> str:
    """Return a zip-slip-safe, deduplicated attachment filename prefixed with bill_id."""
    raw = (raw_filename or "").replace("\\", "/")
    base = Path(raw).name
    base = re.sub(r"[^A-Za-z0-9._-]", "_", base)
    while ".." in base:
        base = base.replace("..", "_")
    base = base.lstrip("._")
    if not base or base in {".", ".."}:
        base = "bill.bin"

    id_raw = (bill_id or "").replace("\\", "/")
    id_base = Path(id_raw).name
    id_clean = re.sub(r"[^A-Za-z0-9._-]", "_", id_base)
    while ".." in id_clean:
        id_clean = id_clean.replace("..", "_")
    id_clean = id_clean.lstrip("._")[:40] or "bill"

    candidate = f"{id_clean}_{base}"
    if candidate not in used_names:
        used_names.add(candidate)
        return candidate

    if "." in candidate:
        stem, ext = candidate.rsplit(".", 1)
        ext = f".{ext}"
    else:
        stem, ext = candidate, ""
    idx = 2
    while True:
        alt = f"{stem}_{idx}{ext}"
        if alt not in used_names:
            used_names.add(alt)
            return alt
        idx += 1


def _write_csv(headers: list[str], rows: list[list[Any]]) -> str:
    buf = StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow([_sanitize_csv_cell(h) for h in headers])
    for row in rows:
        writer.writerow(row)
    return buf.getvalue()


def _sales_row(
    row_type: str,
    *,
    return_period: str,
    sales_run_id: str = "",
    doc_date: str = "",
    doc_no: str = "",
    orig_order_id: str = "",
    supply_kind: str = "",
    buyer_gstin: str = "",
    place_of_supply: str = "",
    hsn_code: str = "",
    uqc: str = "",
    quantity: Decimal = ZERO,
    taxable_value: Decimal = ZERO,
    cgst: Decimal = ZERO,
    sgst: Decimal = ZERO,
    igst: Decimal = ZERO,
    cess: Decimal = ZERO,
    gross_or_metric: Decimal = ZERO,
    status_or_code: str = "",
    notes: str = "",
) -> list[str]:
    return [
        _sanitize_csv_cell(row_type),
        _sanitize_csv_cell(return_period),
        _sanitize_csv_cell(sales_run_id),
        _sanitize_csv_cell(doc_date),
        _sanitize_csv_cell(doc_no),
        _sanitize_csv_cell(orig_order_id),
        _sanitize_csv_cell(supply_kind),
        _sanitize_csv_cell(buyer_gstin),
        _sanitize_csv_cell(place_of_supply),
        _sanitize_csv_cell(hsn_code),
        _sanitize_csv_cell(uqc),
        _money(quantity),
        _money(taxable_value),
        _money(cgst),
        _money(sgst),
        _money(igst),
        _money(cess),
        _money(gross_or_metric),
        _sanitize_csv_cell(status_or_code),
        _sanitize_csv_cell(notes),
    ]


def export_sales_rto_cod_razorpay_register_csv(
    sales_summary: SalesReconSummary | None,
    *,
    return_period: str,
    sales_run_id: str = "",
    recon_date: date | None = None,
    period_credit_notes: Sequence[CreditNote] | None = None,
    marketplace_sales: Mapping[str, Sequence[GSPOutwardSupplyLine]] | None = None,
) -> str:
    """Export invoice-level sales + RTO credit notes + COD/Razorpay/Shiprocket recon KPIs."""
    rows: list[list[str]] = []
    credit_notes = (
        list(period_credit_notes)
        if period_credit_notes is not None
        else (list(sales_summary.credit_notes) if sales_summary is not None else [])
    )
    marketplace_lines = [
        (channel, line) for channel, lines in (marketplace_sales or {}).items() for line in lines
    ]
    if sales_summary is None and not credit_notes and not marketplace_lines:
        rows.append(
            _sales_row(
                "RECON_SUMMARY_NO_SALES",
                return_period=return_period,
                sales_run_id=sales_run_id,
                doc_date=recon_date.isoformat() if recon_date else "",
                status_or_code="NO_SALES_RUN",
                notes=(
                    f"No sales reconciliation run was saved for {return_period}; "
                    "register contains zero sales rows."
                ),
            )
        )
        return _write_csv(_SALES_REGISTER_HEADERS, rows)

    if sales_summary is not None:
        for line in sales_summary.outward_lines:
            gross = _q(line.taxable_value + line.cgst + line.sgst + line.igst + line.cess)
            rows.append(
                _sales_row(
                    "SALE_INVOICE",
                    return_period=return_period,
                    sales_run_id=sales_run_id,
                    doc_date=line.doc_date.isoformat() if line.doc_date else "",
                    doc_no=line.doc_no,
                    orig_order_id=line.orig_doc_no,
                    supply_kind=line.supply_kind,
                    buyer_gstin=line.recipient_gstin,
                    place_of_supply=line.place_of_supply,
                    hsn_code=line.hsn_code,
                    uqc=line.uqc,
                    quantity=line.quantity,
                    taxable_value=line.taxable_value,
                    cgst=line.cgst,
                    sgst=line.sgst,
                    igst=line.igst,
                    cess=line.cess,
                    gross_or_metric=gross,
                    status_or_code="SALE",
                    notes="reverse_charge=true" if line.reverse_charge else "",
                )
            )

    for cn in credit_notes:
        gross = _q(cn.taxable_value + cn.cgst + cn.sgst + cn.igst)
        rows.append(
            _sales_row(
                "RTO_CREDIT_NOTE",
                return_period=return_period,
                sales_run_id=sales_run_id,
                doc_date=cn.credit_note_date.isoformat(),
                doc_no=cn.credit_note_no,
                orig_order_id=cn.original_order_id,
                supply_kind="cdnr_credit_note",
                buyer_gstin=cn.buyer_gstin,
                place_of_supply=cn.buyer_state,
                hsn_code=cn.hsn_code,
                uqc=cn.uqc,
                quantity=cn.quantity,
                taxable_value=cn.taxable_value,
                cgst=cn.cgst,
                sgst=cn.sgst,
                igst=cn.igst,
                cess=ZERO,
                gross_or_metric=gross,
                status_or_code="RTO_CREDIT_NOTE",
                notes=cn.reason,
            )
        )

    for channel, line in marketplace_lines:
        returned = line.supply_kind.strip().lower() in RETURN_KINDS
        rows.append(
            _sales_row(
                "MARKETPLACE_CREDIT_NOTE" if returned else "MARKETPLACE_INVOICE",
                return_period=return_period,
                doc_date=line.doc_date.isoformat() if line.doc_date else "",
                doc_no=line.doc_no,
                orig_order_id=line.orig_doc_no,
                supply_kind=line.supply_kind,
                buyer_gstin=line.recipient_gstin,
                place_of_supply=line.place_of_supply,
                hsn_code=line.hsn_code,
                uqc=line.uqc,
                quantity=line.quantity,
                taxable_value=line.taxable_value,
                cgst=line.cgst,
                sgst=line.sgst,
                igst=line.igst,
                cess=line.cess,
                gross_or_metric=_q(
                    line.taxable_value + line.cgst + line.sgst + line.igst + line.cess
                ),
                status_or_code="CREDIT_NOTE" if returned else "SALE",
                notes=channel,
            )
        )

    if sales_summary is None:
        return _write_csv(_SALES_REGISTER_HEADERS, rows)

    net_sales = sales_after_returns(sales_summary, credit_notes)
    rows.append(
        _sales_row(
            "RECON_SUMMARY_ORDERS",
            return_period=return_period,
            sales_run_id=sales_run_id,
            gross_or_metric=sales_summary.gross_sales_total,
            status_or_code="SUMMARY",
            notes=(
                f"total_orders={sales_summary.total_orders};"
                f"prepaid_orders={sales_summary.prepaid_orders};"
                f"cod_orders={sales_summary.cod_orders};"
                f"delivered_or_dispatched_orders={sales_summary.delivered_or_dispatched_orders};"
                f"rto_orders={sales_summary.rto_orders};"
                f"cancelled_or_unshipped_orders={sales_summary.cancelled_or_unshipped_orders}"
            ),
        )
    )
    rows.append(
        _sales_row(
            "RECON_SUMMARY_NET_GST_SALES",
            return_period=return_period,
            sales_run_id=sales_run_id,
            gross_or_metric=net_sales,
            status_or_code="SUMMARY",
            notes=(
                f"net_gst_sales_total={_money(net_sales)};"
                f"credit_notes_total={_money(ordered_total(sales_summary) - net_sales)}"
            ),
        )
    )
    rows.append(
        _sales_row(
            "RECON_SUMMARY_RAZORPAY",
            return_period=return_period,
            sales_run_id=sales_run_id,
            gross_or_metric=sales_summary.prepaid_settled_net_total,
            status_or_code="SUMMARY",
            notes=(
                f"prepaid_settled_net_total={_money(sales_summary.prepaid_settled_net_total)};"
                f"prepaid_expected_total={_money(sales_summary.prepaid_expected_total)};"
                f"gateway_fees_total={_money(sales_summary.gateway_fees_total)};"
                f"gateway_gst_itc_total={_money(sales_summary.gateway_gst_itc_total)}"
            ),
        )
    )
    rows.append(
        _sales_row(
            "RECON_SUMMARY_COD",
            return_period=return_period,
            sales_run_id=sales_run_id,
            gross_or_metric=sales_summary.cod_remitted_total,
            status_or_code="SUMMARY",
            notes=(
                f"cod_remitted_total={_money(sales_summary.cod_remitted_total)};"
                f"cod_expected_total={_money(sales_summary.cod_expected_total)};"
                f"cod_pending_total={_money(sales_summary.cod_pending_total)}"
            ),
        )
    )
    rows.append(
        _sales_row(
            "RECON_SUMMARY_SHIPROCKET_FREIGHT",
            return_period=return_period,
            sales_run_id=sales_run_id,
            gross_or_metric=sales_summary.freight_and_rto_charges_total,
            status_or_code="SUMMARY",
            notes=(
                f"freight_and_rto_charges_total={_money(sales_summary.freight_and_rto_charges_total)};"
                f"weight_discrepancy_total={_money(sales_summary.weight_discrepancy_total)};"
                f"rounding_drift_total={_money(sales_summary.rounding_drift_total)}"
            ),
        )
    )
    for ex in sales_summary.exceptions:
        rows.append(
            _sales_row(
                "RECON_EXCEPTION",
                return_period=return_period,
                sales_run_id=sales_run_id,
                gross_or_metric=ex.amount_diff,
                status_or_code=ex.code,
                notes=ex.narration,
            )
        )
    return _write_csv(_SALES_REGISTER_HEADERS, rows)


def export_purchase_register_csv(bills: list[StoredPurchaseBill]) -> str:
    """Export every saved purchase bill with ITC eligibility, RCM and ledger flags."""
    rows: list[list[Any]] = []
    for b in bills:
        res = b.result
        invoice_date = res.invoice_date or b.draft.invoice_date
        rows.append(
            [
                _sanitize_csv_cell(b.bill_id),
                _sanitize_csv_cell(b.return_period),
                _sanitize_csv_cell(res.invoice_no),
                invoice_date.isoformat() if invoice_date else "",
                _sanitize_csv_cell(res.vendor_name),
                _sanitize_csv_cell(res.vendor_gstin),
                _sanitize_csv_cell(res.source.value),
                _sanitize_csv_cell(res.category.value),
                _sanitize_csv_cell(res.hsn_or_sac),
                _sanitize_csv_cell(res.currency or b.draft.currency),
                _money(res.usd_amount),
                _money(res.fx_rate),
                _money(res.taxable_value),
                _money(res.cgst),
                _money(res.sgst),
                _money(res.igst),
                _money(res.rcm_igst_payable),
                _money(res.total_amount),
                _money(res.eligible_goods_itc),
                _money(res.eligible_services_itc),
                _money(res.blocked_itc),
                "true" if res.sec_17_5_blocked else "false",
                _sanitize_csv_cell(_itc_eligibility_label(res)),
                "true" if res.posted_to_ledger else "false",
                "true" if res.founder_approved else "false",
                "true" if b.has_document else "false",
                _sanitize_csv_cell(res.safe_end_state.value),
                _sanitize_csv_cell(res.plain_english_summary),
            ]
        )
    return _write_csv(_PURCHASE_REGISTER_HEADERS, rows)


def export_trial_balance_csv(postings: tuple[Posting, ...]) -> str:
    """Export pure tabular trial-balance rows with no footer so column sums stay exact."""
    rows: list[list[Any]] = []
    for p in postings:
        rows.append(
            [
                _sanitize_csv_cell(p.account),
                _sanitize_csv_cell(_tally_parent_group(p.account)),
                _money(p.dr),
                _money(p.cr),
            ]
        )
    return _write_csv(
        ["account", "tally_parent_group", "debit_inr", "credit_inr"],
        rows,
    )


def _books_notes(
    postings: tuple[Posting, ...],
    marketplace_sales: Mapping[str, Sequence[GSPOutwardSupplyLine]],
) -> list[str]:
    """Explain the open accounts that a CA would otherwise ask about."""
    accounts = {p.account for p in postings}
    notes = []
    if RETURNS_CLEARING in accounts:
        notes.append(
            f"{RETURNS_CLEARING} holds goods sold in one month and returned in another. "
            "It closes when both months are in the books."
        )
    if "Sales_Tax_Suspense" in accounts:
        notes.append(
            "Sales_Tax_Suspense holds the GST of orders that are not in the return yet. "
            "Lemon's To-Do list names them."
        )
    notes += [
        f"{clearing_account(channel)} is the full invoice value. "
        f"{channel}'s fees, TCS, TDS and payouts are not booked here."
        for channel in marketplace_sales
        if clearing_account(channel) in accounts
    ]
    return notes


def export_trial_balance_json(
    postings: tuple[Posting, ...],
    *,
    company_id: str,
    company_name: str,
    brand_gstin: str,
    return_period: str,
    vouchers_count: int,
    gst_in_books: Decimal,
    gst_in_return: Decimal,
    notes: Sequence[str] = (),
) -> str:
    """Export exact Decimal-string trial balance JSON with Dr == Cr proof."""
    total_dr = sum((p.dr for p in postings), ZERO)
    total_cr = sum((p.cr for p in postings), ZERO)
    payload = {
        "company_id": company_id,
        "company_name": company_name,
        "brand_gstin": brand_gstin,
        "return_period": return_period,
        "books_balanced": total_dr == total_cr,
        "total_dr_inr": _money(total_dr),
        "total_cr_inr": _money(total_cr),
        "difference_inr": _money(total_dr - total_cr),
        "vouchers_count": vouchers_count,
        "accounts_count": len(postings),
        "gst_on_sales_in_books_inr": _money(gst_in_books),
        "gst_on_sales_in_return_inr": _money(gst_in_return),
        "notes": list(notes),
        "postings": [
            {
                "account": p.account,
                "tally_parent_group": _tally_parent_group(p.account),
                "debit_inr": _money(p.dr),
                "credit_inr": _money(p.cr),
            }
            for p in postings
        ],
    }
    return json.dumps(payload, indent=2, ensure_ascii=False)


def export_gstr3b_audit_summary_json(
    *,
    company_id: str,
    company_name: str,
    brand_gstin: str,
    return_period: str,
    safe_end_state: SafeEndState,
    filing_ready: bool,
    gstr2b_recon: GSTR2BReconResult | None,
    prep: GSPFilingPrepareResult,
    gstr1_errors: list[str],
    gstr3b_errors: list[str],
    warnings: list[str],
    exceptions: list[ReconciliationException],
) -> str:
    """Export GSTR-3B utilization + GSTR-2B ITC summary + schema validation JSON."""
    if gstr2b_recon is not None:
        gstr2b_itc_summary: dict[str, Any] = export_gstr3b_ca_summary_json(
            gstr2b_recon,
            brand_gstin=brand_gstin,
            return_period=return_period,
        )
    else:
        gstr2b_itc_summary = {
            "schema_version": "1.0",
            "brand_gstin": brand_gstin,
            "return_period": return_period,
            "gstr2b_available": False,
            "fail_closed_rule_36_4": True,
            "note": (
                f"No GSTR-2B reconciliation is available for {return_period}; Rule 36(4) "
                "fail-closed treatment applies and Rs 0.00 GSTR-2B ITC is claimed."
            ),
            "gstr3b_tables": {
                "table_3_1_d_inward_rcm_igst_liability": "0.00",
                "table_4_a_2_import_of_services_itc": "0.00",
                "table_4_a_3_inward_rcm_itc": "0.00",
                "table_4_a_1_import_of_goods_itc": "0.00",
                "table_4_a_4_isd_itc": "0.00",
                "table_4_a_5_all_other_safe_itc": "0.00",
                "table_4_a_5_all_other_gross_itc": "0.00",
                "table_4_b_net_itc_reversal": "0.00",
                "table_4_b_1_sec_17_5_reversal": "0.00",
                "table_4_d_1_ineligible_sec_17_5_and_blocked": "0.00",
            },
            "reconciliation_kpis": {
                "matched_count": 0,
                "value_mismatch_count": 0,
                "missing_in_2b_count": 0,
                "ineligible_count": 0,
                "only_in_2b_count": 0,
                "rcm_self_assessed_count": 0,
                "at_risk_itc_missing_or_mismatch": "0.00",
                "unbooked_only_in_2b_itc": "0.00",
                "cdnr_net_itc_adjustment": "0.00",
            },
            "vendor_followups_needed": [],
            "plain_english_summary": (
                "GSTR-2B not available; Rule 36(4) fail-closed Rs 0.00 GSTR-2B ITC claimed."
            ),
        }

    util_dump = prep.gstr3b_utilization.model_dump()
    gstr3b_utilization = {str(k): str(v) for k, v in util_dump.items()}
    payload = {
        "schema_version": "2.0",
        "service_positioning": ROC_SERVICE_POSITIONING,
        "live_mca_filing_supported": False,
        "company_id": company_id,
        "company_name": company_name,
        "brand_gstin": brand_gstin,
        "return_period": return_period,
        "safe_end_state": safe_end_state.value,
        "filing_ready": filing_ready,
        "gstr2b_itc_summary": gstr2b_itc_summary,
        "gstr3b_utilization": gstr3b_utilization,
        "schema_validation": {
            "gstr1_valid": len(gstr1_errors) == 0,
            "gstr3b_valid": len(gstr3b_errors) == 0,
            "gstr1_errors": list(gstr1_errors),
            "gstr3b_errors": list(gstr3b_errors),
        },
        "warnings": list(warnings),
        "exceptions": [ex.model_dump(mode="json") for ex in exceptions],
    }
    return json.dumps(payload, indent=2, ensure_ascii=False)


def export_roc_dataroom_summary_json(
    *,
    company_id: str,
    company_name: str,
    brand_gstin: str,
    brand_state: str,
    entity_type: EntityType,
    return_period: str,
    financial_year: str,
    quarter: str,
    practitioner_name: str,
    books_balanced: bool,
    trial_balance_dr: Decimal,
    trial_balance_cr: Decimal,
    vouchers_count: int,
    purchase_bills_count: int,
    verified_bills_count: int,
    pending_bills_count: int,
    original_bill_files_attached: int,
    tds_quarter_entries_count: int,
    has_sales_recon: bool,
    has_gstr2b_recon: bool,
    safe_end_state: SafeEndState,
    filing_ready: bool,
    warnings: list[str],
    exceptions: list[ReconciliationException],
) -> str:
    """Export honest ROC Deadline Tracker & CA Audit Data Room summary JSON."""
    corporate_roc_applicable = entity_type in {
        EntityType.PRIVATE_LIMITED,
        EntityType.OPC,
        EntityType.LLP,
    }
    payload = {
        "service_positioning": ROC_SERVICE_POSITIONING,
        "live_mca_filing_supported": False,
        "honest_scope_note": (
            "Lemon tracks MCA/ROC statutory deadlines and builds offline CA Audit Data Room "
            "packs; it does NOT submit live MCA V3 forms or perform live MCA portal filing."
        ),
        "company_id": company_id,
        "company_name": company_name,
        "brand_gstin": brand_gstin,
        "brand_state": brand_state,
        "entity_type": entity_type.value,
        "corporate_roc_applicable": corporate_roc_applicable,
        "return_period": return_period,
        "financial_year": financial_year,
        "quarter": quarter,
        "practitioner_name": practitioner_name,
        "ethics_attestations": [
            "0% platform commission and Rs 0.00 referral fee on CA/CS engagements.",
            "ICAI 13th Edition (Apr 2026), ICSI and BCI Rule 36 solicitation norms enforced.",
            "Companies Act Section 144 auditor independence strictly enforced.",
        ],
        "books_summary": {
            "books_balanced": books_balanced,
            "trial_balance_dr_inr": _money(trial_balance_dr),
            "trial_balance_cr_inr": _money(trial_balance_cr),
            "vouchers_count": vouchers_count,
            "purchase_bills_count": purchase_bills_count,
            "verified_bills_count": verified_bills_count,
            "pending_bills_count": pending_bills_count,
            "original_bill_files_attached": original_bill_files_attached,
            "tds_quarter_entries_count": tds_quarter_entries_count,
            "has_sales_recon": has_sales_recon,
            "has_gstr2b_recon": has_gstr2b_recon,
        },
        "safe_end_state": safe_end_state.value,
        "filing_ready": filing_ready,
        "warnings": list(warnings),
        "exceptions": [ex.model_dump(mode="json") for ex in exceptions],
    }
    return json.dumps(payload, indent=2, ensure_ascii=False)


def _clean_manifest_header(val: str) -> str:
    return str(val).replace("\r\n", " ").replace("\r", " ").replace("\n", " ").strip()


def build_sha256_manifest_text(
    *,
    company_id: str,
    company_name: str,
    brand_gstin: str,
    brand_state: str,
    entity_type: EntityType,
    return_period: str,
    financial_year: str,
    quarter: str,
    generated_at_utc: str,
    safe_end_state: SafeEndState,
    filing_ready: bool,
    books_balanced: bool,
    trial_balance_dr_inr: Decimal,
    trial_balance_cr_inr: Decimal,
    gstr1_valid: bool,
    gstr3b_valid: bool,
    original_bills_attached_count: int,
    warnings: list[str],
    exceptions: list[ReconciliationException],
    files: tuple[CAAuditPackFileEntry, ...],
) -> str:
    """Build # metadata header + strict sha256sum-compatible checksum lines."""
    exception_codes = sorted({ex.code for ex in exceptions})
    safe_company = _clean_manifest_header(company_name)
    safe_company_id = _clean_manifest_header(company_id)
    safe_gstin = _clean_manifest_header(brand_gstin)
    safe_state = _clean_manifest_header(brand_state)
    safe_entity = _clean_manifest_header(entity_type.value)
    safe_period = _clean_manifest_header(return_period)
    safe_fy = _clean_manifest_header(financial_year)
    safe_quarter = _clean_manifest_header(quarter)
    safe_generated = _clean_manifest_header(generated_at_utc)
    safe_codes = _clean_manifest_header(
        ", ".join(exception_codes) if exception_codes else "NONE"
    )
    lines = [
        "# Lemon Complete CA Audit Pack — SHA-256 Manifest",
        f"# Company: {safe_company} ({safe_company_id})",
        f"# GSTIN: {safe_gstin} | State: {safe_state} | Entity: {safe_entity}",
        f"# Return Period: {safe_period} | FY: {safe_fy} | Quarter: {safe_quarter}",
        f"# Generated (UTC): {safe_generated}",
        f"# Safe End State: {safe_end_state.value} | Filing Ready: {'true' if filing_ready else 'false'}",
        (
            f"# Books Balanced: {'true' if books_balanced else 'false'} | "
            f"Dr: {_money(trial_balance_dr_inr)} | Cr: {_money(trial_balance_cr_inr)}"
        ),
        (
            f"# GSTN Schema Valid — GSTR-1: {'true' if gstr1_valid else 'false'} | "
            f"GSTR-3B: {'true' if gstr3b_valid else 'false'}"
        ),
        f"# File Count: {len(files)} audited files (+ MANIFEST.txt)",
        f"# Original Bill Files Attached: {original_bills_attached_count}",
        f"# Scope: {ROC_SCOPE_NOTICE}",
        f"# Tally: {TALLY_IMPORT_NOTE}",
        f"# Warnings Count: {len(warnings)}",
        f"# Exception Codes: {safe_codes}",
        "",
        "# SHA-256 Checksums (sha256sum format):",
    ]
    for entry in sorted(files, key=lambda e: e.path):
        lines.append(f"{entry.sha256}  {entry.path}")
    return "\n".join(lines) + "\n"


def export_bank_lines_to_sort_csv(lines: Sequence[BankMatchLine]) -> str:
    """Bank lines Lemon could not match, for the CA to place in the right account."""
    return _write_csv(
        ["Date", "Narration", "Reference", "Money Out", "Money In", "Balance", "Note"],
        [
            [
                line.txn_date.isoformat(),
                _sanitize_csv_cell(line.narration),
                _sanitize_csv_cell(line.utr),
                _money(line.debit),
                _money(line.credit),
                _money(line.balance) if line.balance is not None else "",
                _sanitize_csv_cell(line.plain_english_note),
            ]
            for line in lines
        ],
    )


def _empty_gstr2b_recon_csv() -> str:
    buf = StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow([_sanitize_csv_cell(h) for h in _GSTR2B_RECON_HEADERS])
    return buf.getvalue()


def _unique_strings(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


def build_complete_ca_audit_pack_zip(
    *,
    company_id: str,
    profile: BrandProfile,
    return_period: str,
    as_of_date: date,
    prep: GSPFilingPrepareResult,
    gstr1_offline_text: str,
    gstr3b_offline_text: str,
    gstr1_errors: list[str],
    gstr3b_errors: list[str],
    sales_summary: SalesReconSummary | None = None,
    sales_recon_date: date | None = None,
    sales_run_id: str = "",
    period_bills: list[StoredPurchaseBill] | None = None,
    gstr2b_recon: GSTR2BReconResult | None = None,
    purchase_batch: PurchaseBillBatchResult | None = None,
    tds_quarter_entries: list[TDSRegisterEntryRecord] | None = None,
    tds_period_entries: list[TDSRegisterEntryRecord] | None = None,
    original_bill_files: list[tuple[str, str, str, bytes]] | None = None,
    opening_credit_ledger: dict[str, Decimal] | None = None,
    compile_warnings: list[str] | None = None,
    compile_exceptions: list[ReconciliationException] | None = None,
    final_state: SafeEndState | None = None,
    require_auto_verified: bool = False,
    practitioner_name: str = "",
    generated_at: datetime | None = None,
    period_credit_notes: Sequence[CreditNote] | None = None,
    marketplace_sales: Mapping[str, Sequence[GSPOutwardSupplyLine]] | None = None,
    bank_lines_to_sort: Sequence[BankMatchLine] = (),
) -> tuple[bytes, CAAuditPackMetadata]:
    """Build the Complete CA Audit Pack ZIP bytes and verified SHA-256 metadata."""
    _ = as_of_date, opening_credit_ledger
    try:
        period = normalize_return_period(return_period)
    except ValueError as exc:
        raise CAAuditPackError("INVALID_RETURN_PERIOD", str(exc)) from exc
    if not period:
        raise CAAuditPackError(
            "INVALID_RETURN_PERIOD",
            "return_period must be MMYYYY (e.g. '122026').",
        )

    gstin_check = validate_gstin(profile.brand_gstin)
    if not gstin_check.valid:
        raise CAAuditPackError(
            "INVALID_BRAND_GSTIN",
            f"Brand GSTIN '{profile.brand_gstin}' is missing or invalid: {gstin_check.error}",
        )
    brand_gstin = gstin_check.gstin

    if gstr1_errors:
        raise CAAuditPackError(
            "INVALID_GSTN_GSTR1_SCHEMA",
            f"GSTR-1 JSON failed GSTN schema validation: {gstr1_errors[0]}",
        )
    if gstr3b_errors:
        raise CAAuditPackError(
            "INVALID_GSTN_GSTR3B_SCHEMA",
            f"GSTR-3B JSON failed GSTN schema validation: {gstr3b_errors[0]}",
        )

    resolved_final_state = final_state or prep.safe_end_state
    if require_auto_verified and resolved_final_state != SafeEndState.AUTO_VERIFIED:
        raise CAAuditPackError(
            "AUTO_VERIFIED_REQUIRED",
            (
                "Complete CA Audit Pack export requires auto_verified state, but this period "
                f"is '{resolved_final_state.value}'. Clear review exceptions first."
            ),
        )

    raw_period_bills = list(period_bills or [])
    bills = [
        b
        for b in raw_period_bills
        if not b.return_period or b.return_period == period
    ]
    batch = purchase_batch
    if batch is None or len(bills) != len(raw_period_bills):
        batch = reconcile_purchase_bill_batch(
            [b.draft for b in bills],
            brand_state=profile.brand_state,
            brand_gstin=brand_gstin,
            booking_date=None,
        )
    if batch.hard_blocked_count > 0:
        raise CAAuditPackError(
            "PURCHASE_BILL_HARD_BLOCK",
            "One or more purchase bills have a hard integrity block; resolve them before export.",
        )
    effective_bills = bills
    if len(batch.bills) == len(bills):
        effective_bills = [
            b.model_copy(update={"result": fresh_res})
            for b, fresh_res in zip(bills, batch.bills, strict=True)
        ]

    period_start = date(int(period[2:]), int(period[:2]), 1)
    financial_year = indian_fy_for_date(period_start)
    quarter = indian_quarter_for_date(period_start)

    combined_ledger = Ledger()
    try:
        sales_vouchers = month_sales_vouchers(
            period,
            sales_summary=sales_summary,
            credit_notes=period_credit_notes or (),
            marketplace_sales=marketplace_sales or {},
        )
    except MonthBooksError as exc:
        raise CAAuditPackError(exc.code, exc.message) from exc
    for voucher in sales_vouchers:
        combined_ledger.post(voucher)

    for voucher in batch.vouchers:
        try:
            combined_ledger.post(voucher)
        except UnbalancedVoucherError as exc:
            raise CAAuditPackError("UNBALANCED_PURCHASE_VOUCHER", str(exc)) from exc

    combined_tb = combined_ledger.trial_balance()
    total_dr = sum((p.dr for p in combined_tb), ZERO)
    total_cr = sum((p.cr for p in combined_tb), ZERO)
    if total_dr != total_cr:
        raise CAAuditPackError(
            "UNBALANCED_TRIAL_BALANCE",
            f"Combined trial balance is unbalanced: Dr {total_dr} != Cr {total_cr}.",
        )
    books_balanced = True

    tally_xml = export_tally_prime_xml(
        list(combined_ledger.vouchers),
        company_name=profile.brand_name,
        company_id=company_id,
        return_period=period,
        bill_results=list(batch.bills),
        brand_gstin=brand_gstin,
    )
    ET.fromstring(tally_xml)

    gstr2b_csv = (
        export_gstr2b_recon_csv(gstr2b_recon)
        if gstr2b_recon is not None
        else _empty_gstr2b_recon_csv()
    )
    tds_quarter = list(tds_quarter_entries or [])
    tds_period = list(tds_period_entries or [])
    tds_26q_csv = export_form_26q_working_csv(tds_quarter)
    tds_challan_csv = export_challan_281_csv(build_challan_281_rows(tds_period))
    tds_27q_csv = export_form_27q_review_csv(tds_quarter)
    tds_140_csv = export_form_140_csv(tds_quarter)
    tds_144_csv = export_form_144_csv(tds_quarter)

    warnings = _unique_strings(list(prep.warnings) + list(compile_warnings or []))
    books_gst = gst_on_sales(combined_tb)
    return_gst = gst_on_sales_in_return(gstr3b_offline_text)
    if books_gst != return_gst:
        warnings.append(
            f"GST on sales is Rs {_money(books_gst)} in the trial balance and "
            f"Rs {_money(return_gst)} in the return. Your CA should check the difference "
            "before using the trial balance."
        )
    exceptions = list(prep.exceptions) + list(compile_exceptions or [])
    gstr1_valid = len(gstr1_errors) == 0
    gstr3b_valid = len(gstr3b_errors) == 0
    filing_ready = (
        resolved_final_state == SafeEndState.AUTO_VERIFIED
        and books_balanced
        and gstr1_valid
        and gstr3b_valid
    )

    files_map: dict[str, tuple[bytes, str]] = {
        f"01_gst_filing/gstr1_offline_{period}.json": (
            gstr1_offline_text.encode("utf-8"),
            "GST Filing",
        ),
        f"01_gst_filing/gstr3b_offline_{period}.json": (
            gstr3b_offline_text.encode("utf-8"),
            "GST Filing",
        ),
        f"01_gst_filing/gstr3b_summary_{period}.json": (
            export_gstr3b_audit_summary_json(
                company_id=company_id,
                company_name=profile.brand_name,
                brand_gstin=brand_gstin,
                return_period=period,
                safe_end_state=resolved_final_state,
                filing_ready=filing_ready,
                gstr2b_recon=gstr2b_recon,
                prep=prep,
                gstr1_errors=list(gstr1_errors),
                gstr3b_errors=list(gstr3b_errors),
                warnings=warnings,
                exceptions=exceptions,
            ).encode("utf-8"),
            "GST Filing",
        ),
        f"01_gst_filing/gstr2b_recon_{period}.csv": (
            gstr2b_csv.encode("utf-8"),
            "GST Filing",
        ),
        f"02_registers/sales_rto_cod_razorpay_register_{period}.csv": (
            export_sales_rto_cod_razorpay_register_csv(
                sales_summary,
                return_period=period,
                sales_run_id=sales_run_id,
                recon_date=sales_recon_date,
                period_credit_notes=period_credit_notes,
                marketplace_sales=marketplace_sales,
            ).encode("utf-8"),
            "Registers",
        ),
        f"02_registers/purchase_register_{period}.csv": (
            export_purchase_register_csv(effective_bills).encode("utf-8"),
            "Registers",
        ),
        f"02_registers/tds_26q_working_{period}.csv": (
            tds_26q_csv.encode("utf-8"),
            "Registers",
        ),
        f"02_registers/tds_challan_281_{period}.csv": (
            tds_challan_csv.encode("utf-8"),
            "Registers",
        ),
        f"02_registers/tds_27q_sec195_review_{period}.csv": (
            tds_27q_csv.encode("utf-8"),
            "Registers",
        ),
        f"02_registers/tds_140_working_{period}.csv": (
            tds_140_csv.encode("utf-8"),
            "Registers",
        ),
        f"02_registers/tds_144_non_resident_{period}.csv": (
            tds_144_csv.encode("utf-8"),
            "Registers",
        ),
        f"03_books_and_tally/tally_prime_vouchers_{period}.xml": (
            tally_xml.encode("utf-8"),
            "Books & Tally",
        ),
        f"03_books_and_tally/trial_balance_{period}.csv": (
            export_trial_balance_csv(combined_tb).encode("utf-8"),
            "Books & Tally",
        ),
        f"03_books_and_tally/trial_balance_{period}.json": (
            export_trial_balance_json(
                combined_tb,
                company_id=company_id,
                company_name=profile.brand_name,
                brand_gstin=brand_gstin,
                return_period=period,
                vouchers_count=len(combined_ledger.vouchers),
                gst_in_books=books_gst,
                gst_in_return=return_gst,
                notes=_books_notes(combined_tb, marketplace_sales or {}),
            ).encode("utf-8"),
            "Books & Tally",
        ),
    }

    if bank_lines_to_sort:
        files_map[f"02_registers/bank_lines_to_sort_{period}.csv"] = (
            export_bank_lines_to_sort_csv(bank_lines_to_sort).encode("utf-8"),
            "Registers",
        )

    original_bills_attached_count = 0
    used_attachment_names: set[str] = set()
    allowed_attachment_ids = {b.bill_id for b in bills}
    sorted_original = sorted(
        list(original_bill_files or []),
        key=lambda item: (str(item[0]), str(item[1])),
    )
    for bill_id, raw_fn, _mime_type, raw_bytes in sorted_original:
        if not raw_bytes or str(bill_id) not in allowed_attachment_ids:
            continue
        safe_name = _sanitize_attachment_filename(bill_id, raw_fn, used_attachment_names)
        archive_path = f"05_original_bills/{safe_name}"
        files_map[archive_path] = (bytes(raw_bytes), "Original Purchase Bills")
        original_bills_attached_count += 1

    ts = generated_at or datetime.now(timezone.utc)
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    else:
        ts = ts.astimezone(timezone.utc)
    generated_at_utc = ts.replace(microsecond=0).isoformat()
    utc_stamp = ts.strftime("%Y%m%d_%H%M%SZ")
    company_slug = _sanitize_slug(profile.brand_name or company_id, default="company")
    filename = f"lemon_ca_audit_pack_{company_slug}_{period}_{utc_stamp}.zip"

    verified_count = sum(
        1 for b in effective_bills if b.result.safe_end_state == SafeEndState.AUTO_VERIFIED
    )
    pending_count = len(effective_bills) - verified_count

    # ROC summary JSON needs the original attachment count, so add it before final manifest.
    files_map[f"04_roc_and_ca_dataroom/roc_dataroom_summary_{period}.json"] = (
        export_roc_dataroom_summary_json(
            company_id=company_id,
            company_name=profile.brand_name,
            brand_gstin=brand_gstin,
            brand_state=profile.brand_state,
            entity_type=profile.entity_type,
            return_period=period,
            financial_year=financial_year,
            quarter=quarter,
            practitioner_name=practitioner_name.strip(),
            books_balanced=books_balanced,
            trial_balance_dr=total_dr,
            trial_balance_cr=total_cr,
            vouchers_count=len(combined_ledger.vouchers),
            purchase_bills_count=len(effective_bills),
            verified_bills_count=verified_count,
            pending_bills_count=pending_count,
            original_bill_files_attached=original_bills_attached_count,
            tds_quarter_entries_count=len(tds_quarter),
            has_sales_recon=sales_summary is not None,
            has_gstr2b_recon=gstr2b_recon is not None,
            safe_end_state=resolved_final_state,
            filing_ready=filing_ready,
            warnings=warnings,
            exceptions=exceptions,
        ).encode("utf-8"),
        "ROC & CA Data Room",
    )

    entries = tuple(
        CAAuditPackFileEntry(
            path=archive_path,
            sha256=hashlib.sha256(files_map[archive_path][0]).hexdigest(),
            size_bytes=len(files_map[archive_path][0]),
            category=files_map[archive_path][1],
        )
        for archive_path in sorted(files_map)
    )
    manifest_text = build_sha256_manifest_text(
        company_id=company_id,
        company_name=profile.brand_name,
        brand_gstin=brand_gstin,
        brand_state=profile.brand_state,
        entity_type=profile.entity_type,
        return_period=period,
        financial_year=financial_year,
        quarter=quarter,
        generated_at_utc=generated_at_utc,
        safe_end_state=resolved_final_state,
        filing_ready=filing_ready,
        books_balanced=books_balanced,
        trial_balance_dr_inr=total_dr,
        trial_balance_cr_inr=total_cr,
        gstr1_valid=gstr1_valid,
        gstr3b_valid=gstr3b_valid,
        original_bills_attached_count=original_bills_attached_count,
        warnings=warnings,
        exceptions=exceptions,
        files=entries,
    )

    if ts.year < 1980:
        zip_dt = (1980, 1, 1, 0, 0, 0)
    else:
        zip_dt = (ts.year, ts.month, ts.day, ts.hour, ts.minute, ts.second)
    buf = BytesIO()
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        for entry in entries:
            info = zipfile.ZipInfo(entry.path, date_time=zip_dt)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            zf.writestr(info, files_map[entry.path][0])
        manifest_info = zipfile.ZipInfo("MANIFEST.txt", date_time=zip_dt)
        manifest_info.compress_type = zipfile.ZIP_DEFLATED
        manifest_info.external_attr = 0o644 << 16
        zf.writestr(manifest_info, manifest_text.encode("utf-8"))
    zip_bytes = buf.getvalue()
    zip_sha256 = hashlib.sha256(zip_bytes).hexdigest()

    plain_summary = (
        f"Complete CA Audit Pack ZIP '{filename}' contains {len(entries)} audited files "
        f"(+ MANIFEST.txt), including {original_bills_attached_count} original purchase bill file(s). "
        f"Books balanced (Dr {_money(total_dr)} == Cr {_money(total_cr)}); "
        f"GSTR-1 valid: {'yes' if gstr1_valid else 'no'}, "
        f"GSTR-3B valid: {'yes' if gstr3b_valid else 'no'}; "
        f"filing ready: {'yes' if filing_ready else 'no'} ({resolved_final_state.value}). "
        "ROC Deadline Tracker & CA Audit Data Room — offline preparation pack only; "
        "Lemon does NOT perform live MCA V3 or GSTN portal filing."
    )
    metadata = CAAuditPackMetadata(
        safe_end_state=resolved_final_state,
        filing_ready=filing_ready,
        company_id=company_id,
        company_name=profile.brand_name,
        brand_gstin=brand_gstin,
        brand_state=profile.brand_state,
        entity_type=profile.entity_type,
        return_period=period,
        financial_year=financial_year,
        quarter=quarter,
        generated_at_utc=generated_at_utc,
        filename=filename,
        zip_sha256=zip_sha256,
        zip_size_bytes=len(zip_bytes),
        files_count=len(entries),
        original_bills_attached_count=original_bills_attached_count,
        books_balanced=books_balanced,
        trial_balance_dr_inr=total_dr,
        trial_balance_cr_inr=total_cr,
        vouchers_count=len(combined_ledger.vouchers),
        gstr1_valid=gstr1_valid,
        gstr3b_valid=gstr3b_valid,
        files=entries,
        warnings=tuple(warnings),
        exceptions=tuple(exceptions),
        plain_english_summary=plain_summary,
    )
    return zip_bytes, metadata
