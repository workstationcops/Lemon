"""CA-ready deterministic TDS exports: Challan 281, Form 26Q, Form 140 & Form 144 working CSV.

Pure deterministic stdlib export module:
- Zero AI or HTTP client imports (enforced by checks/lint_ai_boundary.py).
- Zero float() calls or float literals (enforced by checks/lint_decimal_money.py).
- Exact Decimal money sums only.
- CSV formula-injection defense neutralizes leading =, +, -, @, tab, CR/LF and newlines.
"""

from __future__ import annotations

import csv
import io
from datetime import date
from decimal import Decimal
from typing import Any

from src.schema import (
    TDS_ACT_2025_EFFECTIVE_DATE,
    Challan281Row,
    SafeEndState,
    TDSDeducteeType,
    TDSRegisterEntryRecord,
    TDSRegisterExportResult,
    TDSSection,
    TDSVendorFYSummary,
)
from src.schemas.tds import tds_form_name, tds_non_resident_form_text

ZERO = Decimal("0.00")
_DANGEROUS_PREFIXES = ("=", "+", "-", "@", "\t", "\r", "\n", "\x0b", "\x0c")

CHALLAN_281_HEADERS = [
    "financial_year",
    "assessment_year",
    "deduction_month",
    "return_period",
    "major_head_code",
    "major_head_label",
    "minor_head_code",
    "nature_of_payment_code",
    "tds_section",
    "tds_return_form",
    "entry_count",
    "total_taxable_value_inr",
    "regular_tds_inr",
    "catchup_tds_inr",
    "total_tds_payable_inr",
    "deposit_due_date",
    "sec_206aa_entries_count",
    "sec_195_review_count",
    "statutory_act",
    "applicable_section_label",
    "applicable_form",
    "legacy_section_ref",
]

FORM_26Q_HEADERS = [
    "financial_year",
    "quarter",
    "form_26q_due_date",
    "deductee_code",
    "deductee_pan",
    "deductee_name",
    "vendor_gstin",
    "nature_of_payment_code",
    "section_label",
    "invoice_no",
    "date_of_payment_or_credit",
    "date_of_deduction",
    "amount_paid_or_credited_inr",
    "fy_cumulative_vendor_spend_inr",
    "tds_rate_pct",
    "regular_tds_inr",
    "catchup_tds_inr",
    "total_tds_deducted_inr",
    "surcharge_inr",
    "health_education_cess_inr",
    "total_tax_deposited_inr",
    "challan_281_due_date",
    "reason_code",
    "remarks",
    "statutory_act",
    "applicable_section_label",
    "applicable_form",
    "legacy_section_ref",
    "legacy_form_ref",
]

FORM_27Q_HEADERS = [
    "financial_year",
    "quarter",
    "deductee_name",
    "deductee_pan",
    "vendor_gstin",
    "section_code",
    "invoice_no",
    "invoice_date",
    "amount_inr",
    "tds_rate_pct",
    "tds_deducted_inr",
    "rcm_igst_18_inr",
    "dtaa_review_required",
    "tds_deposit_due_date",
    "form_15ca_15cb_note",
    "remarks",
    "statutory_act",
    "applicable_section_label",
    "applicable_form",
    "legacy_section_ref",
    "legacy_form_ref",
]

FORM_140_HEADERS = [
    "financial_year",
    "quarter",
    "form_140_due_date",
    *FORM_26Q_HEADERS[3:],
]

FORM_144_HEADERS = [
    "financial_year",
    "quarter",
    "form_144_due_date",
    *FORM_27Q_HEADERS[2:],
]


def _form_15ca_note(payment_date: date | None = None) -> str:
    form_label = tds_non_resident_form_text(payment_date)
    form_10f = tds_form_name("10F", payment_date)
    form_15ca = tds_form_name("15CA", payment_date)
    form_15cb = tds_form_name("15CB", payment_date)
    form_26q = tds_form_name("26Q", payment_date)
    return (
        f"Collect TRC + {form_10f} + No-PE declaration; obtain "
        f"{form_15ca}/{form_15cb} (CA {form_15cb} mandatory if taxable FY remittance "
        f"> Rs 5,00,000); report in {form_label} (NOT {form_26q})."
    )


_FORM_15CA_NOTE = _form_15ca_note(date(2026, 3, 31))


def _is_non_resident_entry(entry: TDSRegisterEntryRecord) -> bool:
    raw_form = (entry.tds_return_form or "").strip().upper()
    if raw_form in {"27Q", "FORM 27Q", "144", "FORM 144"}:
        return True
    return (
        (entry.section_code or "").strip().upper() == "195"
        or entry.sec_195_dtaa_review_required
    )


def _entry_form_at_export(entry: TDSRegisterEntryRecord) -> str:
    """Resolve the statutory TDS form from return form/section and payment date."""
    non_resident = _is_non_resident_entry(entry)
    if entry.invoice_date >= TDS_ACT_2025_EFFECTIVE_DATE:
        return "Form 144" if non_resident else "Form 140"
    return "Form 27Q" if non_resident else "Form 26Q"


def _sanitize_csv_cell(value: Any) -> str:
    """Flatten newlines and neutralize CSV formula-injection prefixes safely."""
    if value is None:
        return ""
    text = str(value)
    text = text.replace("\r\n", " ").replace("\r", " ").replace("\n", " ")
    stripped = text.lstrip()
    if text[:1] in _DANGEROUS_PREFIXES or stripped[:1] in _DANGEROUS_PREFIXES:
        return f"'{text}"
    return text


def _money(value: Decimal) -> str:
    return format(value.quantize(Decimal("0.01")), "f")


def _rate_pct(rate: Decimal) -> str:
    pct = (rate * Decimal("100")).normalize()
    text = format(pct, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def _write_csv(headers: list[str], rows: list[list[Any]]) -> str:
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow([_sanitize_csv_cell(h) for h in headers])
    for row in rows:
        writer.writerow([_sanitize_csv_cell(cell) for cell in row])
    return buf.getvalue()


def fy_to_assessment_year(financial_year: str) -> str:
    """Convert '2026-27' -> '2027-28' (empty string if not parseable)."""
    raw = (financial_year or "").strip()
    parts = raw.split("-")
    if len(parts) != 2 or not parts[0].isdigit():
        return ""
    start_year = int(parts[0])
    return f"{start_year + 1:04d}-{(start_year + 2) % 100:02d}"


def _major_head_label(code: str) -> str:
    if code == "0020":
        return "Corporation Tax"
    if code == "0021":
        return "Income Tax (Other than Companies)"
    return "Income Tax"


def _entry_taxable_value(entry: TDSRegisterEntryRecord) -> Decimal:
    """Defensively fall back to gross INR base for legacy Sec 195 USD entries stored at 0."""
    if entry.section_code == "195" and entry.invoice_taxable_inr <= ZERO:
        return entry.gross_invoice_inr
    return entry.invoice_taxable_inr


def _form_26q_section_label(section_enum: TDSSection, section_code: str) -> str:
    """Return precise NSDL Form 26Q sub-clause label for 194J / 194I clauses."""
    if section_enum == TDSSection.SEC_194J_TECH:
        return "194J(a) Technical"
    if section_enum == TDSSection.SEC_194J_PROF:
        return "194J(b) Professional"
    if section_enum == TDSSection.SEC_194J_DIRECTOR:
        return "194J(ba) Director"
    if section_enum == TDSSection.SEC_194I_PLANT:
        return "194I(a) Plant & Machinery"
    if section_enum == TDSSection.SEC_194I_LAND:
        return "194I(b) Land & Building"
    return section_code


def build_challan_281_rows(
    entries: list[TDSRegisterEntryRecord],
) -> tuple[Challan281Row, ...]:
    """Group deposited/applicable TDS entries into Challan 281 month/section/major-head rows."""
    groups: dict[tuple[Any, ...], dict[str, Any]] = {}
    for entry in entries:
        if (
            not entry.tds_applicable
            or entry.total_tds_payable_inr <= ZERO
            or entry.tds_deposit_due_date is None
        ):
            continue
        rp = entry.return_period.strip() or (
            f"{entry.invoice_date.month:02d}{entry.invoice_date.year:04d}"
        )
        key = (
            entry.financial_year,
            rp,
            entry.challan_281_major_head,
            entry.challan_281_code,
            entry.section_code,
            entry.tds_return_form,
            entry.tds_deposit_due_date,
        )
        bucket = groups.get(key)
        if bucket is None:
            bucket = {
                "deduction_month": (
                    f"{entry.invoice_date.year:04d}-{entry.invoice_date.month:02d}"
                ),
                "entry_count": 0,
                "total_taxable_value_inr": ZERO,
                "regular_tds_inr": ZERO,
                "catchup_tds_inr": ZERO,
                "total_tds_payable_inr": ZERO,
                "sec_206aa_entries_count": 0,
                "sec_195_review_count": 0,
                "statutory_act": entry.statutory_act,
                "applicable_section_label": entry.applicable_section_label,
                "applicable_form": _entry_form_at_export(entry),
                "legacy_section_ref": entry.legacy_section_ref,
            }
            groups[key] = bucket
        bucket["entry_count"] = int(bucket["entry_count"]) + 1
        bucket["total_taxable_value_inr"] = (
            bucket["total_taxable_value_inr"] + _entry_taxable_value(entry)
        )
        bucket["regular_tds_inr"] = bucket["regular_tds_inr"] + entry.tds_amount_inr
        bucket["catchup_tds_inr"] = bucket["catchup_tds_inr"] + entry.catchup_tds_inr
        bucket["total_tds_payable_inr"] = (
            bucket["total_tds_payable_inr"] + entry.total_tds_payable_inr
        )
        if entry.sec_206aa_applied:
            bucket["sec_206aa_entries_count"] = (
                int(bucket["sec_206aa_entries_count"]) + 1
            )
        if entry.sec_195_dtaa_review_required or entry.section_code == "195":
            bucket["sec_195_review_count"] = int(bucket["sec_195_review_count"]) + 1

    rows: list[Challan281Row] = []
    for key in sorted(groups.keys()):
        (
            fy,
            rp,
            major_head,
            challan_code,
            section_code,
            return_form,
            due_date,
        ) = key
        bucket = groups[key]
        rows.append(
            Challan281Row(
                financial_year=str(fy),
                assessment_year=fy_to_assessment_year(str(fy)),
                deduction_month=str(bucket["deduction_month"]),
                return_period=str(rp),
                major_head_code=str(major_head),
                major_head_label=_major_head_label(str(major_head)),
                minor_head_code="200",
                nature_of_payment_code=str(challan_code or section_code),
                section_code=str(section_code),
                tds_return_form=str(return_form),
                entry_count=int(bucket["entry_count"]),
                total_taxable_value_inr=Decimal(str(bucket["total_taxable_value_inr"])),
                regular_tds_inr=Decimal(str(bucket["regular_tds_inr"])),
                catchup_tds_inr=Decimal(str(bucket["catchup_tds_inr"])),
                total_tds_payable_inr=Decimal(str(bucket["total_tds_payable_inr"])),
                deposit_due_date=due_date,
                sec_206aa_entries_count=int(bucket["sec_206aa_entries_count"]),
                sec_195_review_count=int(bucket["sec_195_review_count"]),
                statutory_act=str(bucket["statutory_act"]),
                applicable_section_label=str(bucket["applicable_section_label"]),
                applicable_form=str(bucket["applicable_form"]),
                legacy_section_ref=str(bucket["legacy_section_ref"]),
            )
        )
    return tuple(rows)


def export_challan_281_csv(
    rows: list[Challan281Row] | tuple[Challan281Row, ...],
) -> str:
    """Serialize Challan 281 summary rows to a formula-safe CSV."""
    out_rows: list[list[Any]] = []
    for row in rows:
        out_rows.append(
            [
                row.financial_year,
                row.assessment_year,
                row.deduction_month,
                row.return_period,
                row.major_head_code,
                row.major_head_label,
                row.minor_head_code,
                row.nature_of_payment_code,
                row.section_code,
                row.tds_return_form,
                str(row.entry_count),
                _money(row.total_taxable_value_inr),
                _money(row.regular_tds_inr),
                _money(row.catchup_tds_inr),
                _money(row.total_tds_payable_inr),
                row.deposit_due_date.isoformat(),
                str(row.sec_206aa_entries_count),
                str(row.sec_195_review_count),
                row.statutory_act,
                row.applicable_section_label,
                row.applicable_form,
                row.legacy_section_ref,
            ]
        )
    return _write_csv(CHALLAN_281_HEADERS, out_rows)


def export_form_26q_working_csv(entries: list[TDSRegisterEntryRecord]) -> str:
    """Serialize resident domestic entries into NSDL/Protean RPU Annex-I working CSV."""
    domestic = [
        e
        for e in entries
        if e.tds_return_form == "26Q" and e.section_code != "195"
    ]
    domestic.sort(
        key=lambda e: (
            e.financial_year,
            e.quarter,
            e.invoice_date.isoformat(),
            e.vendor_name,
            e.invoice_no,
            e.entry_id,
        )
    )
    out_rows: list[list[Any]] = []
    for e in domestic:
        if e.deductee_type == TDSDeducteeType.COMPANY:
            deductee_code = "1"
        else:
            deductee_code = "2"
        if e.sec_206aa_applied:
            deductee_pan = "PANNOTAVBL"
        elif e.vendor_pan:
            deductee_pan = e.vendor_pan
        else:
            deductee_pan = "PAN_PENDING"
        if e.sec_206aa_applied:
            reason_code = "C"
        elif e.tds_applicable:
            reason_code = ""
        else:
            reason_code = "BELOW_THRESHOLD"
        deposit_due = (
            e.tds_deposit_due_date.isoformat()
            if e.tds_deposit_due_date is not None
            else ""
        )
        return_due = (
            e.form_26q_due_date.isoformat()
            if e.form_26q_due_date is not None
            else ""
        )
        date_of_deduction = e.invoice_date.isoformat() if e.tds_applicable else ""
        out_rows.append(
            [
                e.financial_year,
                e.quarter,
                return_due,
                deductee_code,
                deductee_pan,
                e.vendor_name,
                e.vendor_gstin,
                e.challan_281_code or e.section_code,
                _form_26q_section_label(e.section_enum, e.section_code),
                e.invoice_no,
                e.invoice_date.isoformat(),
                date_of_deduction,
                _money(e.invoice_taxable_inr),
                _money(e.new_fy_cumulative_spend_inr),
                _rate_pct(e.tds_rate),
                _money(e.tds_amount_inr),
                _money(e.catchup_tds_inr),
                _money(e.total_tds_payable_inr),
                "0.00",
                "0.00",
                _money(e.total_tds_payable_inr),
                deposit_due,
                reason_code,
                e.plain_english_summary,
                e.statutory_act,
                e.applicable_section_label,
                _entry_form_at_export(e),
                e.legacy_section_ref,
                e.legacy_form_ref,
            ]
        )
    return _write_csv(FORM_26Q_HEADERS, out_rows)


def export_form_27q_review_csv(entries: list[TDSRegisterEntryRecord]) -> str:
    """Serialize Sec 195 non-resident entries into a Form 27Q / DTAA review CSV."""
    non_resident = [e for e in entries if _is_non_resident_entry(e)]
    non_resident.sort(
        key=lambda e: (
            e.financial_year,
            e.quarter,
            e.invoice_date.isoformat(),
            e.vendor_name,
            e.invoice_no,
            e.entry_id,
        )
    )
    out_rows: list[list[Any]] = []
    for e in non_resident:
        review_required = e.sec_195_dtaa_review_required or e.section_code == "195"
        deposit_due = (
            e.tds_deposit_due_date.isoformat()
            if e.tds_deposit_due_date is not None
            else ""
        )
        out_rows.append(
            [
                e.financial_year,
                e.quarter,
                e.vendor_name,
                e.vendor_pan,
                e.vendor_gstin,
                e.section_code,
                e.invoice_no,
                e.invoice_date.isoformat(),
                _money(e.gross_invoice_inr),
                _rate_pct(e.tds_rate),
                _money(e.total_tds_payable_inr),
                _money(e.rcm_igst_inr),
                "true" if review_required else "false",
                deposit_due,
                _form_15ca_note(e.invoice_date),
                e.plain_english_summary,
                e.statutory_act,
                e.applicable_section_label,
                _entry_form_at_export(e),
                e.legacy_section_ref,
                e.legacy_form_ref,
            ]
        )
    return _write_csv(FORM_27Q_HEADERS, out_rows)


def export_form_140_csv(entries: list[TDSRegisterEntryRecord]) -> str:
    """Serialize post-1-April-2026 resident entries into Form 140 working CSV."""
    eligible = [
        e for e in entries if _entry_form_at_export(e) == "Form 140"
    ]
    eligible.sort(
        key=lambda e: (
            e.financial_year,
            e.quarter,
            e.invoice_date.isoformat(),
            e.vendor_name,
            e.invoice_no,
            e.entry_id,
        )
    )
    out_rows: list[list[Any]] = []
    for e in eligible:
        deductee_code = "1" if e.deductee_type == TDSDeducteeType.COMPANY else "2"
        if e.sec_206aa_applied:
            deductee_pan = "PANNOTAVBL"
        elif e.vendor_pan:
            deductee_pan = e.vendor_pan
        else:
            deductee_pan = "PAN_PENDING"
        if e.sec_206aa_applied:
            reason_code = "C"
        elif e.tds_applicable:
            reason_code = ""
        else:
            reason_code = "BELOW_THRESHOLD"
        deposit_due = (
            e.tds_deposit_due_date.isoformat()
            if e.tds_deposit_due_date is not None
            else ""
        )
        return_due = (
            e.form_26q_due_date.isoformat()
            if e.form_26q_due_date is not None
            else ""
        )
        date_of_deduction = e.invoice_date.isoformat() if e.tds_applicable else ""
        out_rows.append(
            [
                e.financial_year,
                e.quarter,
                return_due,
                deductee_code,
                deductee_pan,
                e.vendor_name,
                e.vendor_gstin,
                e.challan_281_code or e.section_code,
                e.applicable_section_label
                or _form_26q_section_label(e.section_enum, e.section_code),
                e.invoice_no,
                e.invoice_date.isoformat(),
                date_of_deduction,
                _money(_entry_taxable_value(e)),
                _money(e.new_fy_cumulative_spend_inr),
                _rate_pct(e.tds_rate),
                _money(e.tds_amount_inr),
                _money(e.catchup_tds_inr),
                _money(e.total_tds_payable_inr),
                "0.00",
                "0.00",
                _money(e.total_tds_payable_inr),
                deposit_due,
                reason_code,
                e.plain_english_summary,
                e.statutory_act,
                e.applicable_section_label,
                _entry_form_at_export(e),
                e.legacy_section_ref,
                e.legacy_form_ref,
            ]
        )
    return _write_csv(FORM_140_HEADERS, out_rows)


def export_form_144_csv(entries: list[TDSRegisterEntryRecord]) -> str:
    """Serialize post-1-April-2026 non-resident entries into Form 144 working CSV."""
    eligible = [
        e for e in entries if _entry_form_at_export(e) == "Form 144"
    ]
    eligible.sort(
        key=lambda e: (
            e.financial_year,
            e.quarter,
            e.invoice_date.isoformat(),
            e.vendor_name,
            e.invoice_no,
            e.entry_id,
        )
    )
    out_rows: list[list[Any]] = []
    for e in eligible:
        review_required = e.sec_195_dtaa_review_required or e.section_code == "195"
        deposit_due = (
            e.tds_deposit_due_date.isoformat()
            if e.tds_deposit_due_date is not None
            else ""
        )
        return_due = (
            e.form_26q_due_date.isoformat()
            if e.form_26q_due_date is not None
            else ""
        )
        out_rows.append(
            [
                e.financial_year,
                e.quarter,
                return_due,
                e.vendor_name,
                e.vendor_pan,
                e.vendor_gstin,
                e.section_code,
                e.invoice_no,
                e.invoice_date.isoformat(),
                _money(e.gross_invoice_inr),
                _rate_pct(e.tds_rate),
                _money(e.total_tds_payable_inr),
                _money(e.rcm_igst_inr),
                "true" if review_required else "false",
                deposit_due,
                _form_15ca_note(e.invoice_date),
                e.plain_english_summary,
                e.statutory_act,
                e.applicable_section_label,
                _entry_form_at_export(e),
                e.legacy_section_ref,
                e.legacy_form_ref,
            ]
        )
    return _write_csv(FORM_144_HEADERS, out_rows)


def build_tds_register_export(
    company_id: str,
    financial_year: str,
    entries: list[TDSRegisterEntryRecord],
    vendor_fy_totals: list[TDSVendorFYSummary],
    *,
    quarter: str = "",
) -> TDSRegisterExportResult:
    """Build full CA-ready Challan 281 + Form 26Q/27Q/140/144 export bundle with exact Decimal totals."""
    entry_count = len(entries)
    form_26q_entries = [
        e for e in entries if e.tds_return_form == "26Q" and e.section_code != "195"
    ]
    sec_195_entries = [
        e
        for e in entries
        if e.tds_return_form == "27Q"
        or e.section_code == "195"
        or e.sec_195_dtaa_review_required
    ]
    sec_195_review_count = len(sec_195_entries)
    sec_206aa_count = sum(1 for e in entries if e.sec_206aa_applied)

    total_taxable = ZERO
    total_regular = ZERO
    total_catchup = ZERO
    total_payable = ZERO
    total_sec_195_remittance = ZERO
    for e in entries:
        total_taxable += _entry_taxable_value(e)
        total_regular += e.tds_amount_inr
        total_catchup += e.catchup_tds_inr
        total_payable += e.total_tds_payable_inr
        if e.section_code == "195" or e.tds_return_form == "27Q":
            total_sec_195_remittance += e.gross_invoice_inr

    challan_rows = build_challan_281_rows(entries)
    challan_csv = export_challan_281_csv(challan_rows)
    form_26q_csv = export_form_26q_working_csv(entries)
    form_27q_csv = export_form_27q_review_csv(entries)
    form_140_csv = export_form_140_csv(entries)
    form_144_csv = export_form_144_csv(entries)
    form_140_entry_count = sum(
        1 for e in entries if _entry_form_at_export(e) == "Form 140"
    )
    form_144_entry_count = sum(
        1 for e in entries if _entry_form_at_export(e) == "Form 144"
    )

    warnings: list[str] = []
    if entry_count == 0:
        warnings.append("No TDS register entries matched the selected filters.")
    if sec_195_review_count > 0:
        sec_195_date = max(e.invoice_date for e in sec_195_entries)
        form_10f = tds_form_name("10F", sec_195_date)
        form_15ca = tds_form_name("15CA", sec_195_date)
        form_15cb = tds_form_name("15CB", sec_195_date)
        form_27q = tds_non_resident_form_text(sec_195_date)
        form_26q = tds_form_name("26Q", sec_195_date)
        warnings.append(
            f"{sec_195_review_count} Section 195 non-resident entries require DTAA / TRC / "
            f"{form_10f} / No-PE / {form_15ca}/{form_15cb} review and {form_27q} filing "
            f"(excluded from {form_26q})."
        )
    if sec_206aa_count > 0:
        warnings.append(
            f"{sec_206aa_count} entries were taxed at the higher Section 206AA missing-PAN "
            "rate; collect vendor PAN to avoid future higher deductions."
        )
    if any(e.catchup_tds_inr > ZERO for e in entries):
        warning_date = max(e.invoice_date for e in entries)
        warnings.append(
            "Catch-up TDS on prior untaxed bills is included; verify Challan 281 deposit "
            f"timing and {tds_form_name('26Q', warning_date)} reporting for the catch-up amounts."
        )

    needs_review = (
        entry_count == 0
        or sec_195_review_count > 0
        or sec_206aa_count > 0
        or any(e.catchup_tds_inr > ZERO for e in entries)
    )
    safe_end_state = (
        SafeEndState.NEEDS_REVIEW if needs_review else SafeEndState.AUTO_VERIFIED
    )

    return TDSRegisterExportResult(
        safe_end_state=safe_end_state,
        company_id=company_id,
        financial_year=financial_year,
        quarter=quarter,
        entry_count=entry_count,
        form_26q_entry_count=len(form_26q_entries),
        form_140_entry_count=form_140_entry_count,
        form_144_entry_count=form_144_entry_count,
        sec_195_review_count=sec_195_review_count,
        sec_206aa_count=sec_206aa_count,
        total_taxable_inr=total_taxable,
        total_regular_tds_inr=total_regular,
        total_catchup_tds_inr=total_catchup,
        total_tds_payable_inr=total_payable,
        total_sec_195_remittance_inr=total_sec_195_remittance,
        challan_281_rows=challan_rows,
        challan_281_csv=challan_csv,
        form_26q_csv=form_26q_csv,
        form_27q_review_csv=form_27q_csv,
        form_140_csv=form_140_csv,
        form_144_csv=form_144_csv,
        vendor_fy_totals=tuple(vendor_fy_totals),
        warnings=tuple(warnings),
    )
