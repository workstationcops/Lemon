"""Deterministic Indian TDS engine: 194C, 194O, 194H, 194J, 194I, 194Q & Sec 195.

Implements:
- Section 194C (contractors, ad agencies, Meta India, logistics, packaging job-work)
- Section 194O (e-commerce operators: 0.1% w.e.f. 2024-10-01, 1% prior 2020-10-01..2024-09-30)
- Section 194H (commission/brokerage: 2% w.e.f. 2024-10-01 vs 5% prior; Rs 20k/15k threshold)
- Section 194J (technical 2%/10%, professional 10%, director 10% Rs 0 threshold)
- Section 194I (plant 2%, land/building 10%; Rs 50k/month w.e.f. 2025-04-01 vs Rs 2.4L/FY prior)
- Section 194Q (goods purchases: 0.1% on excess over Rs 50L per vendor/FY if buyer turnover > Rs 10 Cr)
- Section 195 (non-resident / foreign SaaS: ALWAYS needs_review, DTAA/TRC/15CA-15CB/Form 27Q
  before 1 April 2026 and Form 144 (earlier Form 27Q) from that date,
  preserves 18% IGST RCM, supports optional CA-confirmed treaty withholding rate)
- Section 206AA missing-PAN higher-rate rules (20%, or 5% for 194O/194Q per provisos)
- March -> April 30 deposit due date; quarterly Form 26Q/27Q/140/144 due dates
- CBDT Circular 23/2017 (TDS strictly on pre-GST taxable value)
- Exact Decimal math only (zero floats).
"""

from __future__ import annotations

import re
from datetime import date
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from src.engine.gst import format_inr
from src.schema import (
    MAX_SAFE_MONEY,
    EntityType,
    MetaTDSVendorKind,
    SafeEndState,
    TDSCheckRequest,
    TDSCheckResult,
    TDSDeducteeType,
    TDSSection,
    TDSVendorFYSummary,
    tds_statutory_regime_fields,
)
from src.schemas.tds import (
    TDSPrePayCheckRequest,
    TDSPrePayWarningResponse,
    TDSVendorOverviewRow,
    tds_form_name,
    tds_non_resident_form_text,
)

ZERO = Decimal("0.00")
PAISE = Decimal("0.01")
RATE_0_1_PCT = Decimal("0.001")
RATE_1_PCT = Decimal("0.01")
RATE_2_PCT = Decimal("0.02")
RATE_5_PCT = Decimal("0.05")
RATE_10_PCT = Decimal("0.10")
RATE_18_PCT = Decimal("0.18")
RATE_20_PCT = Decimal("0.20")
MAX_RATE = Decimal("0.40")
HUNDRED = Decimal("100")

ONE_CRORE_INR = Decimal("10000000.00")
TEN_CRORE_INR = Decimal("100000000.00")
SEC_194C_SINGLE_LIMIT = Decimal("30000.00")
SEC_194C_AGGREGATE_LIMIT = Decimal("100000.00")
SEC_194O_INDIVIDUAL_LIMIT = Decimal("500000.00")
SEC_194H_LIMIT_PRE_2025 = Decimal("15000.00")
SEC_194H_LIMIT_POST_2025 = Decimal("20000.00")
SEC_194J_LIMIT_PRE_2025 = Decimal("30000.00")
SEC_194J_LIMIT_POST_2025 = Decimal("50000.00")
SEC_194I_MONTHLY_LIMIT_2025 = Decimal("50000.00")
SEC_194I_FY_LIMIT_PRE_2025 = Decimal("240000.00")
SEC_194Q_LIMIT = Decimal("5000000.00")

_PAN_RE = re.compile(r"^[A-Z]{5}[0-9]{4}[A-Z]$")
_SOLE_PROP_EXEMPT_SECTIONS = frozenset(
    {
        TDSSection.SEC_194C,
        TDSSection.SEC_194H,
        TDSSection.SEC_194J_TECH,
        TDSSection.SEC_194J_PROF,
        TDSSection.SEC_194J_DIRECTOR,
        TDSSection.SEC_194I_PLANT,
        TDSSection.SEC_194I_LAND,
    }
)


def _is_safe(val: Decimal) -> bool:
    return val.is_finite() and abs(val) <= MAX_SAFE_MONEY


def _q(amount: Decimal) -> Decimal:
    if not amount.is_finite():
        raise ValueError(f"Non-finite monetary value: {amount}")
    try:
        return amount.quantize(PAISE, rounding=ROUND_HALF_UP)
    except InvalidOperation as exc:
        raise ValueError(f"Monetary value out of supported precision range: {amount}") from exc


_FY_LABEL_RE = re.compile(r"^(\d{4})-(\d{2})$")
_TDS_QUARTERS = frozenset({"Q1", "Q2", "Q3", "Q4"})
_TDS_SECTION_CODES = frozenset({"194C", "194O", "194H", "194J", "194I", "194Q", "195"})


def validate_pan(pan: str) -> bool:
    """Return True iff pan is a strict 10-character Indian PAN (AAAAA9999A)."""
    return bool(_PAN_RE.fullmatch(pan or ""))


def normalize_indian_fy(raw: str) -> str:
    """Validate and normalize an Indian FY label ('2026-27'), or return '' when blank."""
    cleaned = (raw or "").strip()
    if not cleaned:
        return ""
    match = _FY_LABEL_RE.fullmatch(cleaned)
    if not match:
        raise ValueError(
            f"Financial year '{cleaned}' must look like '2026-27' (YYYY-YY)."
        )
    start_year = int(match.group(1))
    end_short = int(match.group(2))
    if start_year < 2017 or start_year > 2100 or end_short != (start_year + 1) % 100:
        raise ValueError(
            f"Financial year '{cleaned}' is not a valid contiguous Indian FY (2017-18 to 2100-01)."
        )
    return f"{start_year:04d}-{end_short:02d}"


def normalize_tds_quarter(raw: str) -> str:
    """Validate and normalize a TDS return quarter ('Q1'..'Q4'), or return '' when blank."""
    cleaned = (raw or "").strip().upper()
    if not cleaned:
        return ""
    if cleaned not in _TDS_QUARTERS:
        raise ValueError(f"TDS quarter '{cleaned}' must be one of Q1, Q2, Q3, Q4.")
    return cleaned


def normalize_tds_section_code(raw: str) -> str:
    """Validate and normalize a canonical TDS section code, or return '' when blank."""
    cleaned = (raw or "").strip().upper()
    if not cleaned:
        return ""
    if cleaned not in _TDS_SECTION_CODES:
        raise ValueError(
            f"TDS section_code '{cleaned}' must be one of 194C, 194O, 194H, "
            "194J, 194I, 194Q, 195."
        )
    return cleaned


def derive_vendor_key(
    vendor_name: str,
    vendor_pan: str = "",
    vendor_gstin: str = "",
) -> tuple[str, str]:
    """Resolve deterministic vendor key ('PAN:...' preferred, else 'NAME:...')."""
    pan_clean = (vendor_pan or "").strip().upper()
    if validate_pan(pan_clean):
        return f"PAN:{pan_clean}", pan_clean
    gstin_clean = (vendor_gstin or "").strip().upper()
    if len(gstin_clean) == 15 and validate_pan(gstin_clean[2:12]):
        return f"PAN:{gstin_clean[2:12]}", gstin_clean[2:12]
    normalized = re.sub(r"[^A-Z0-9]+", "_", (vendor_name or "").strip().upper()).strip("_")
    if not normalized:
        normalized = "UNKNOWN"
    return f"NAME:{normalized}", ""


def threshold_bucket_for_section(section: TDSSection) -> str:
    """Return the cumulative-threshold bucket (194I plant+land share one combined bucket)."""
    if section == TDSSection.SEC_194C:
        return "194C"
    if section == TDSSection.SEC_194O:
        return "194O"
    if section == TDSSection.SEC_194H:
        return "194H"
    if section == TDSSection.SEC_194J_TECH:
        return "194J_TECH"
    if section == TDSSection.SEC_194J_PROF:
        return "194J_PROF"
    if section == TDSSection.SEC_194J_DIRECTOR:
        return "194J_DIRECTOR"
    if section in {TDSSection.SEC_194I_PLANT, TDSSection.SEC_194I_LAND}:
        return "194I"
    if section == TDSSection.SEC_194Q:
        return "194Q"
    return "195"


def indian_fy_for_date(dt: date) -> str:
    """Return Indian financial year label (e.g. '2026-27')."""
    start_year = dt.year if dt.month >= 4 else dt.year - 1
    return f"{start_year:04d}-{(start_year + 1) % 100:02d}"


def indian_quarter_for_date(dt: date) -> str:
    """Return Indian FY TDS quarter label ('Q1'..'Q4')."""
    if dt.month in (4, 5, 6):
        return "Q1"
    if dt.month in (7, 8, 9):
        return "Q2"
    if dt.month in (10, 11, 12):
        return "Q3"
    return "Q4"


def _section_code(section: TDSSection) -> str:
    if section in {
        TDSSection.SEC_194J_TECH,
        TDSSection.SEC_194J_PROF,
        TDSSection.SEC_194J_DIRECTOR,
    }:
        return "194J"
    if section in {TDSSection.SEC_194I_PLANT, TDSSection.SEC_194I_LAND}:
        return "194I"
    if section == TDSSection.SEC_195:
        return "195"
    return section.value


def _challan_section_code(section: TDSSection) -> str:
    code = _section_code(section)
    if code == "195":
        return "195"
    return f"94{code[-1]}"


def _pct_label(rate: Decimal) -> str:
    pct = (rate * HUNDRED).normalize()
    text = format(pct, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return f"{text}%"


def _tds_deposit_due_date(invoice_date: date) -> date:
    """TDS deducted in a month is due by the 7th of the next month (March -> April 30)."""
    if invoice_date.month == 3:
        return date(invoice_date.year, 4, 30)
    if invoice_date.month == 12:
        return date(invoice_date.year + 1, 1, 7)
    return date(invoice_date.year, invoice_date.month + 1, 7)


def _form_26q_schedule(invoice_date: date) -> tuple[str, date]:
    """Return Indian FY quarter label and Form 26Q/27Q quarterly return due date."""
    m = invoice_date.month
    y = invoice_date.year
    if m in (4, 5, 6):
        return f"Q1 FY {y % 100:02d}-{(y + 1) % 100:02d}", date(y, 7, 31)
    if m in (7, 8, 9):
        return f"Q2 FY {y % 100:02d}-{(y + 1) % 100:02d}", date(y, 10, 31)
    if m in (10, 11, 12):
        return f"Q3 FY {y % 100:02d}-{(y + 1) % 100:02d}", date(y + 1, 1, 31)
    return f"Q4 FY {(y - 1) % 100:02d}-{y % 100:02d}", date(y, 5, 31)


def _meta_form_16a_oct_deadline(invoice_date: date) -> date:
    """Return the October 31 annual Form 16A submission cutoff following the invoice FY."""
    fy_end_year = invoice_date.year + 1 if invoice_date.month >= 4 else invoice_date.year
    return date(fy_end_year, 10, 31)


def _block_result(request: TDSCheckRequest, message: str, warning: str) -> TDSCheckResult:
    fallback_section = request.section
    if fallback_section is None:
        fallback_section = (
            TDSSection.SEC_195
            if request.vendor_kind
            in {MetaTDSVendorKind.META_IRELAND, MetaTDSVendorKind.FOREIGN_SAAS}
            else TDSSection.SEC_194C
        )
    legacy_form = "27Q" if fallback_section == TDSSection.SEC_195 else "26Q"
    regime = tds_statutory_regime_fields(
        request.invoice_date,
        fallback_section.value,
        _section_code(fallback_section),
        legacy_form,
    )
    return TDSCheckResult(
        safe_end_state=SafeEndState.HARD_INTEGRITY_BLOCK,
        vendor_kind=request.vendor_kind,
        vendor_name=request.vendor_name,
        tds_applicable=False,
        plain_english_summary=message,
        warnings=(warning,),
        payment_date=request.invoice_date,
        statutory_act=regime["statutory_act"],
        applicable_section_label=regime["applicable_section_label"],
        applicable_form=regime["applicable_form"],
        legacy_section_ref=regime["legacy_section_ref"],
        legacy_form_ref=regime["legacy_form_ref"],
    )


def _tax_act_2025_note(payment_date: date, section: TDSSection, legacy_form: str) -> str:
    factors = tds_statutory_regime_fields(
        payment_date, section.value, _section_code(section), legacy_form
    )
    if factors.get("statutory_act") != "Income-tax Act, 2025":
        return ""
    if factors.get("applicable_form") == "Form 144":
        return (
            "Income-tax Act, 2025 (w.e.f. 1 April 2026): Section 393 "
            f"(formerly {factors.get('legacy_section_ref', '')}) applies; report in "
            f"{tds_form_name('27Q', payment_date)}."
        )
    return (
        "Income-tax Act, 2025 (w.e.f. 1 April 2026): Section 393 "
        f"(formerly {factors.get('legacy_section_ref', '')}) applies; report in "
        f"{tds_form_name('26Q', payment_date)}."
    )


def _fy_threshold_catchup(
    prior_spend: Decimal,
    prior_tds_paid: Decimal,
    limit: Decimal,
    eff_rate: Decimal,
    new_cumulative: Decimal,
) -> Decimal:
    if prior_spend > ZERO and prior_spend <= limit and new_cumulative > limit:
        expected_prior = _q(prior_spend * eff_rate)
        return max(ZERO, _q(expected_prior - prior_tds_paid))
    return ZERO


def _applicable_section_label(
    section: TDSSection,
    rate: Decimal,
    deductee_type: TDSDeducteeType,
) -> str:
    pct = _pct_label(rate)
    if section == TDSSection.SEC_194C:
        if deductee_type == TDSDeducteeType.INDIVIDUAL_HUF and rate == RATE_1_PCT:
            return "Sec 194C (1% — Individual/HUF Contractor)"
        if rate == RATE_2_PCT:
            return "Sec 194C (2% — Company / Meta India)"
        return f"Sec 194C ({pct} — Contractor TDS)"
    if section == TDSSection.SEC_194O:
        return f"Sec 194O ({pct} — E-Commerce Operator TDS)"
    if section == TDSSection.SEC_194H:
        return f"Sec 194H ({pct} — Commission / Brokerage TDS)"
    if section == TDSSection.SEC_194J_TECH:
        return f"Sec 194J ({pct} — Fees for Technical Services)"
    if section == TDSSection.SEC_194J_PROF:
        return f"Sec 194J ({pct} — Professional Services)"
    if section == TDSSection.SEC_194J_DIRECTOR:
        return f"Sec 194J ({pct} — Director Remuneration)"
    if section == TDSSection.SEC_194I_PLANT:
        return f"Sec 194I ({pct} — Plant & Machinery Rent)"
    if section == TDSSection.SEC_194I_LAND:
        return f"Sec 194I ({pct} — Land / Building / Warehouse / Furniture Rent)"
    if section == TDSSection.SEC_194Q:
        return f"Sec 194Q ({pct} — Purchase of Goods over Rs 50 Lakh)"
    return f"Sec {_section_code(section)} ({pct})"


def calculate_tds(request: TDSCheckRequest) -> TDSCheckResult:
    """Calculate exact TDS obligations and filing schedules for all Indian D2C sections."""
    money_fields = (
        request.invoice_taxable_inr,
        request.fy_cumulative_spend_inr,
        request.prior_tds_deducted_inr,
        request.prior_fy_turnover_inr,
        request.usd_amount,
        request.month_cumulative_spend_inr,
        request.prior_month_tds_deducted_inr,
        request.prior_194i_plant_spend_inr,
        request.prior_194i_land_spend_inr,
    )
    if (
        any(not _is_safe(v) or v < ZERO for v in money_fields)
        or not _is_safe(request.fx_rate)
        or request.fx_rate <= ZERO
        or not _is_safe(request.gst_rate)
        or request.gst_rate < ZERO
        or request.gst_rate > MAX_RATE
        or (
            request.sec_195_treaty_rate is not None
            and (
                not _is_safe(request.sec_195_treaty_rate)
                or request.sec_195_treaty_rate < ZERO
                or request.sec_195_treaty_rate > MAX_RATE
            )
        )
        or request.invoice_date.year < 2017
        or request.invoice_date.year > 2100
    ):
        return _block_result(
            request,
            "Invalid spend, turnover, date, GST rate, or exchange rate provided.",
            "Monetary amounts must be finite and >= Rs 0; FX rate > 0; GST/treaty rate 0-40%; valid invoice date required.",
        )

    pan_input = (request.vendor_pan or "").strip().upper()
    if pan_input and not validate_pan(pan_input):
        return _block_result(
            request,
            "Invalid 10-character PAN format.",
            "Vendor PAN must match the 10-character Indian PAN format (e.g. AABCL1234C).",
        )

    if request.section is not None:
        section = request.section
    elif request.vendor_kind in {
        MetaTDSVendorKind.META_IRELAND,
        MetaTDSVendorKind.FOREIGN_SAAS,
    }:
        section = TDSSection.SEC_195
    else:
        section = TDSSection.SEC_194C

    if request.deductee_type is not None:
        deductee_type = request.deductee_type
    elif section == TDSSection.SEC_195:
        deductee_type = TDSDeducteeType.FOREIGN_NON_RESIDENT
    elif request.payee_is_individual and request.vendor_kind != MetaTDSVendorKind.META_INDIA:
        deductee_type = TDSDeducteeType.INDIVIDUAL_HUF
    else:
        deductee_type = TDSDeducteeType.COMPANY

    major_head = (
        "0021"
        if deductee_type in {TDSDeducteeType.INDIVIDUAL_HUF, TDSDeducteeType.FIRM_LLP}
        else "0020"
    )
    section_code = _section_code(section)
    challan_code = _challan_section_code(section)
    fy = indian_fy_for_date(request.invoice_date)
    quarter = indian_quarter_for_date(request.invoice_date)
    q_label, q_due = _form_26q_schedule(request.invoice_date)
    deposit_due = _tds_deposit_due_date(request.invoice_date)

    # Branch 1: Section 195 non-resident / foreign SaaS (ALWAYS needs review).
    if section == TDSSection.SEC_195:
        inr_base = (
            _q(request.usd_amount * request.fx_rate)
            if request.usd_amount > ZERO
            else _q(request.invoice_taxable_inr)
        )
        if inr_base <= ZERO or not _is_safe(inr_base):
            return _block_result(
                request,
                "Enter a valid positive USD amount or INR bill amount.",
                "Bill amount must be strictly greater than Rs 0.00.",
            )
        rcm_igst = _q(inr_base * RATE_18_PCT) if request.apply_gst_rcm else ZERO
        new_fy_cum = _q(request.fy_cumulative_spend_inr + inr_base)
        new_month_cum = _q(request.month_cumulative_spend_inr + inr_base)

        form_195_label = tds_non_resident_form_text(request.invoice_date)
        form_26q_label = tds_form_name("26Q", request.invoice_date)
        form_10f_label = tds_form_name("10F", request.invoice_date)
        form_15ca_label = tds_form_name("15CA", request.invoice_date)
        form_15cb_label = tds_form_name("15CB", request.invoice_date)
        sec_195_warnings: list[str] = [
            "Section 195 non-resident withholding review required: verify India DTAA "
            "(Business Profits Art. 7 vs Royalty/FTS Art. 12), collect TRC + "
            f"{form_10f_label} + No-PE declaration, obtain {form_15ca_label}/"
            f"{form_15cb_label} (mandatory CA {form_15cb_label} if taxable FY "
            f"remittance > Rs 5,00,000), and report in {form_195_label} "
            f"(NOT {form_26q_label})."
        ]
        country = request.dtaa_country.strip()
        if country:
            sec_195_warnings.append(
                f"DTAA country: {country} — verify the applicable treaty article and "
                "beneficial ownership before remitting."
            )
        if not request.has_trc_and_form10f:
            sec_195_warnings.append(
                f"TRC + {form_10f_label} + No-PE declaration are NOT yet on file; obtain "
                "them before remitting to support treaty withholding."
            )

        if (
            request.sec_195_treaty_rate is not None
            and request.sec_195_treaty_rate > ZERO
        ):
            tds_rate = request.sec_195_treaty_rate
            tds_amount = _q(inr_base * tds_rate)
            tds_applicable = True
            net_payable = _q(inr_base - tds_amount)
            tds_section = (
                f"Sec 195 ({_pct_label(tds_rate)} DTAA / Non-Resident — "
                f"{form_15ca_label}/{form_15cb_label} & {form_195_label} Review)"
            )
            summary = (
                f"{request.vendor_name} is a non-resident vendor: Section 195 withholding "
                f"applies at {_pct_label(tds_rate)} on Rs {inr_base} = Rs {tds_amount} "
                f"({form_195_label}; deposit by {deposit_due.isoformat()}). "
                f"Pay Rs {net_payable} to the vendor. Preserve Rs {rcm_igst} 18% IGST under "
                "Reverse Charge (Sec 5(3) IGST Act) in GSTR-3B Table 3.1(d) and claim the same "
                f"credit in Table 4(A)(2). Verify DTAA/TRC/{form_10f_label}/No-PE and obtain "
                f"{form_15ca_label}/{form_15cb_label} before remittance."
            )
        else:
            tds_rate = ZERO
            tds_amount = ZERO
            tds_applicable = False
            net_payable = inr_base
            tds_section = (
                "Sec 195 (Foreign Vendor — DTAA / TRC / "
                f"{form_15ca_label}/{form_15cb_label} Review Required)"
            )
            summary = (
                f"{request.vendor_name} is a foreign/non-resident entity: Section 195 review "
                "is required before remitting — no CA-confirmed DTAA treaty rate was provided. "
                f"Preserve Rs {rcm_igst} 18% IGST under Reverse Charge (Sec 5(3) IGST Act) in "
                "GSTR-3B Table 3.1(d) and claim the same credit in Table 4(A)(2). Collect "
                f"TRC + {form_10f_label} + No-PE declaration, determine DTAA Art. 7 vs Art. 12 taxability, "
                f"obtain {form_15ca_label}/{form_15cb_label} where applicable, and report any "
                f"withholding in {form_195_label} (NOT {form_26q_label})."
            )

        act_note_195 = _tax_act_2025_note(
            request.invoice_date, section, "27Q"
        )
        if act_note_195:
            sec_195_warnings.append(act_note_195)
            summary = f"{summary} {act_note_195}"
        regime_195 = tds_statutory_regime_fields(
            request.invoice_date, section.value, section_code, "27Q"
        )
        return TDSCheckResult(
            safe_end_state=SafeEndState.NEEDS_REVIEW,
            vendor_kind=request.vendor_kind,
            vendor_name=request.vendor_name,
            tds_applicable=tds_applicable,
            tds_section=tds_section,
            tds_rate=tds_rate,
            tds_amount=tds_amount,
            prior_spend_catchup_tds=ZERO,
            gst_forward_charge_18=ZERO,
            rcm_applicable=request.apply_gst_rcm,
            rcm_igst_18=rcm_igst,
            gross_invoice_inr=inr_base,
            net_payable_to_vendor=net_payable,
            tds_deposit_due_date=deposit_due if tds_applicable else None,
            form_26q_quarter=q_label,
            form_26q_due_date=q_due if tds_applicable else None,
            form_16a_meta_credit_note="",
            plain_english_summary=summary,
            warnings=tuple(sec_195_warnings),
            section_code="195",
            section_enum=section.value,
            challan_281_section_code="195",
            challan_281_major_head=major_head,
            tds_return_form="27Q",
            financial_year=fy,
            quarter=quarter,
            threshold_applied_inr=ZERO,
            threshold_basis="sec_195_dtaa_review",
            effective_rule_note=(
                f"Section 195 read with DTAA Art. 7/12; {form_15ca_label}/{form_15cb_label} "
                f"and {form_195_label} apply."
                + (f" {act_note_195}" if act_note_195 else "")
            ),
            taxable_base_for_tds=inr_base if tds_applicable else ZERO,
            total_tds_payable=tds_amount,
            sec_206aa_applied=False,
            sec_195_dtaa_review_required=True,
            new_fy_cumulative_spend_inr=new_fy_cum,
            new_month_cumulative_spend_inr=new_month_cum,
            payment_date=request.invoice_date,
            statutory_act=regime_195["statutory_act"],
            applicable_section_label=regime_195["applicable_section_label"],
            applicable_form=regime_195["applicable_form"],
            legacy_section_ref=regime_195["legacy_section_ref"],
            legacy_form_ref=regime_195["legacy_form_ref"],
        )

    # Branch 2: Domestic resident sections.
    taxable = _q(request.invoice_taxable_inr)
    if taxable <= ZERO:
        return _block_result(
            request,
            "Enter a positive domestic invoice taxable amount (before GST).",
            "Domestic invoice taxable amount must be strictly greater than Rs 0.00.",
        )
    gst_amt = _q(taxable * request.gst_rate)
    gross_invoice = _q(taxable + gst_amt)

    def claim_note(words: str = "GST credit") -> str:
        return f" and claim Rs {gst_amt} {words}" if gst_amt > ZERO else ""
    prior_fy = request.fy_cumulative_spend_inr
    prior_tds = request.prior_tds_deducted_inr
    prior_month = request.month_cumulative_spend_inr
    prior_month_tds = request.prior_month_tds_deducted_inr
    new_fy_cum = _q(prior_fy + taxable)
    new_month_cum = _q(prior_month + taxable)

    def _auto_result(
        tds_section_text: str,
        summary: str,
        *,
        threshold_applied: Decimal = ZERO,
        threshold_basis: str = "",
        effective_rule_note: str = "",
        warnings: tuple[str, ...] | list[str] = (),
    ) -> TDSCheckResult:
        regime = tds_statutory_regime_fields(
            request.invoice_date, section.value, section_code, "26Q"
        )
        act_note = _tax_act_2025_note(request.invoice_date, section, "26Q")
        full_summary = f"{summary} {act_note}".strip() if act_note else summary
        full_effective = (
            f"{effective_rule_note} {act_note}".strip()
            if act_note
            else effective_rule_note
        )
        full_warnings = tuple(warnings) + ((act_note,) if act_note else ())
        return TDSCheckResult(
            safe_end_state=SafeEndState.AUTO_VERIFIED,
            vendor_kind=request.vendor_kind,
            vendor_name=request.vendor_name,
            tds_applicable=False,
            tds_section=tds_section_text,
            tds_rate=ZERO,
            tds_amount=ZERO,
            prior_spend_catchup_tds=ZERO,
            gst_forward_charge_18=gst_amt,
            rcm_applicable=False,
            rcm_igst_18=ZERO,
            gross_invoice_inr=gross_invoice,
            net_payable_to_vendor=gross_invoice,
            form_26q_quarter="",
            form_26q_due_date=None,
            plain_english_summary=full_summary,
            warnings=full_warnings,
            section_code=section_code,
            section_enum=section.value,
            challan_281_section_code=challan_code,
            challan_281_major_head=major_head,
            tds_return_form="26Q",
            financial_year=fy,
            quarter=quarter,
            threshold_applied_inr=threshold_applied,
            threshold_basis=threshold_basis,
            effective_rule_note=full_effective,
            taxable_base_for_tds=ZERO,
            total_tds_payable=ZERO,
            sec_206aa_applied=False,
            sec_195_dtaa_review_required=False,
            new_fy_cumulative_spend_inr=new_fy_cum,
            new_month_cumulative_spend_inr=new_month_cum,
            payment_date=request.invoice_date,
            statutory_act=regime["statutory_act"],
            applicable_section_label=regime["applicable_section_label"],
            applicable_form=regime["applicable_form"],
            legacy_section_ref=regime["legacy_section_ref"],
            legacy_form_ref=regime["legacy_form_ref"],
        )

    # Effective-date pre-inception checks.
    if section == TDSSection.SEC_194O and request.invoice_date < date(2020, 10, 1):
        return _auto_result(
            "Not Applicable (Sec 194O effective from 2020-10-01)",
            "Sec 194O was not in force before 2020-10-01; no e-commerce operator TDS applies.",
            threshold_basis="pre_inception_194O",
            effective_rule_note="Sec 194O effective from 2020-10-01.",
        )
    if section == TDSSection.SEC_194Q and request.invoice_date < date(2021, 7, 1):
        return _auto_result(
            "Not Applicable (Sec 194Q effective from 2021-07-01)",
            "Sec 194Q was not in force before 2021-07-01; no TDS on purchase of goods applies.",
            threshold_basis="pre_inception_194Q",
            effective_rule_note="Sec 194Q effective from 2021-07-01.",
        )

    # Turnover / entity exemptions.
    if section == TDSSection.SEC_194Q:
        if request.prior_fy_turnover_inr <= TEN_CRORE_INR:
            return _auto_result(
                "Exempt u/s 194Q (Buyer prior-FY turnover <= Rs 10 Cr)",
                "No TDS under Section 194Q: buyer's prior-FY turnover is <= Rs 10 Crore. "
                f"Pay Rs {gross_invoice}{claim_note('GST Input Tax Credit')}.",
                threshold_applied=SEC_194Q_LIMIT,
                threshold_basis="exempt_buyer_turnover_le_10cr",
                effective_rule_note="Sec 194Q applies only if buyer prior-FY turnover > Rs 10 Cr.",
            )
    elif section in _SOLE_PROP_EXEMPT_SECTIONS:
        if request.entity_type == EntityType.PROPRIETORSHIP:
            if request.prior_fy_turnover_inr <= ONE_CRORE_INR:
                exempt_warnings: list[str] = []
                if (
                    section in {TDSSection.SEC_194I_PLANT, TDSSection.SEC_194I_LAND}
                    and taxable > Decimal("50000.00")
                ):
                    exempt_warnings.append(
                        "Section 194-IB reminder: even though Sec 194I TDS is exempt for a "
                        "Sole Proprietorship <= Rs 1 Cr, verify Section 194-IB (2% w.e.f. "
                        "2024-10-01 on monthly rent > Rs 50,000 paid by non-audit "
                        "Individuals/HUFs — including sole proprietors not subject to tax "
                        "audit for the preceding FY)."
                    )
                return _auto_result(
                    f"Exempt u/s {section_code} (Sole Prop prior-FY turnover <= Rs 1 Cr)",
                    f"No TDS required! As a Sole Proprietorship with prior-year turnover of "
                    f"Rs {request.prior_fy_turnover_inr} (<= Rs 1 Crore), you are exempt from "
                    f"Section {section_code} TDS. Pay the full Rs {gross_invoice} "
                    f"(Rs {taxable} + Rs {gst_amt} GST) and claim Rs {gst_amt} as normal GST "
                    "Input Tax Credit (NOT Reverse Charge).",
                    warnings=tuple(exempt_warnings),
                )

    warnings: list[str] = []
    if (
        section in _SOLE_PROP_EXEMPT_SECTIONS
        and request.entity_type == EntityType.PROPRIETORSHIP
        and request.prior_fy_turnover_inr > ONE_CRORE_INR
    ):
        warnings.append(
            "Sole Proprietor > Rs 1 Cr Rule (Finance Act 2020): Even if you are exempt from "
            "the Rs 10 Cr digital tax audit, prior-FY turnover > Rs 1 Crore makes "
            f"Section {section_code} TDS mandatory!"
        )

    pan_available = request.vendor_pan_available
    normal_rate = ZERO
    missing_pan_rate = RATE_20_PCT
    threshold_applied = ZERO
    threshold_basis = ""
    effective_rule_note = ""
    crosses = False

    if section == TDSSection.SEC_194C:
        normal_rate = (
            RATE_1_PCT if deductee_type == TDSDeducteeType.INDIVIDUAL_HUF else RATE_2_PCT
        )
        missing_pan_rate = RATE_20_PCT
        threshold_applied = SEC_194C_AGGREGATE_LIMIT
        threshold_basis = "single_gt_30000_or_fy_aggregate_gt_100000"
        effective_rule_note = (
            "Sec 194C: 1% Individual/HUF, 2% others; Rs 30,000 single / "
            "Rs 1,00,000 FY aggregate threshold."
        )
        crosses = (
            taxable > SEC_194C_SINGLE_LIMIT or new_fy_cum > SEC_194C_AGGREGATE_LIMIT
        )
    elif section == TDSSection.SEC_194O:
        if request.invoice_date >= date(2024, 10, 1):
            normal_rate = RATE_0_1_PCT
            effective_rule_note = "Finance (No. 2) Act 2024: 0.1% w.e.f. 2024-10-01"
        else:
            normal_rate = RATE_1_PCT
            effective_rule_note = "Pre-Oct 2024 rate: 1% (2020-10-01 to 2024-09-30)"
        missing_pan_rate = RATE_5_PCT
        if deductee_type == TDSDeducteeType.INDIVIDUAL_HUF and pan_available:
            threshold_applied = SEC_194O_INDIVIDUAL_LIMIT
            threshold_basis = "fy_aggregate_gt_500000_individual_huf"
            crosses = new_fy_cum > threshold_applied
        else:
            threshold_applied = ZERO
            threshold_basis = "zero_first_rupee_company_or_missing_pan"
            crosses = True
    elif section == TDSSection.SEC_194H:
        normal_rate = RATE_2_PCT if request.invoice_date >= date(2024, 10, 1) else RATE_5_PCT
        missing_pan_rate = RATE_20_PCT
        if request.invoice_date >= date(2025, 4, 1):
            threshold_applied = SEC_194H_LIMIT_POST_2025
            threshold_basis = "fy_aggregate_gt_20000"
            effective_rule_note = (
                "Sec 194H: 2% w.e.f. 2024-10-01; FY threshold Rs 20,000 w.e.f. 2025-04-01."
            )
        elif request.invoice_date >= date(2024, 10, 1):
            threshold_applied = SEC_194H_LIMIT_PRE_2025
            threshold_basis = "fy_aggregate_gt_15000"
            effective_rule_note = (
                "Sec 194H: 2% w.e.f. 2024-10-01; FY threshold Rs 15,000 (pre-Apr 2025)."
            )
        else:
            threshold_applied = SEC_194H_LIMIT_PRE_2025
            threshold_basis = "fy_aggregate_gt_15000"
            effective_rule_note = "Sec 194H: 5% pre-Oct 2024; FY threshold Rs 15,000."
        crosses = new_fy_cum > threshold_applied
    elif section in {
        TDSSection.SEC_194J_TECH,
        TDSSection.SEC_194J_PROF,
        TDSSection.SEC_194J_DIRECTOR,
    }:
        missing_pan_rate = RATE_20_PCT
        if section == TDSSection.SEC_194J_DIRECTOR:
            normal_rate = RATE_10_PCT
            threshold_applied = ZERO
            threshold_basis = "zero_director_remuneration"
            effective_rule_note = "Sec 194J director remuneration: 10%, Rs 0 threshold."
            crosses = True
        else:
            post_apr_2025 = request.invoice_date >= date(2025, 4, 1)
            limit = SEC_194J_LIMIT_POST_2025 if post_apr_2025 else SEC_194J_LIMIT_PRE_2025
            threshold_applied = limit
            threshold_basis = (
                "fy_aggregate_gt_50000" if post_apr_2025 else "fy_aggregate_gt_30000"
            )
            if section == TDSSection.SEC_194J_TECH:
                normal_rate = (
                    RATE_2_PCT if request.invoice_date >= date(2020, 4, 1) else RATE_10_PCT
                )
                effective_rule_note = (
                    f"Sec 194J technical fees: {_pct_label(normal_rate)}; "
                    f"FY threshold Rs {limit} "
                    f"({'w.e.f. 2025-04-01' if post_apr_2025 else 'pre-Apr 2025'})."
                )
            else:
                normal_rate = RATE_10_PCT
                effective_rule_note = (
                    f"Sec 194J professional fees: 10%; FY threshold Rs {limit} "
                    f"({'w.e.f. 2025-04-01' if post_apr_2025 else 'pre-Apr 2025'})."
                )
            crosses = new_fy_cum > threshold_applied
    elif section in {TDSSection.SEC_194I_PLANT, TDSSection.SEC_194I_LAND}:
        normal_rate = (
            RATE_2_PCT if section == TDSSection.SEC_194I_PLANT else RATE_10_PCT
        )
        missing_pan_rate = RATE_20_PCT
        if request.invoice_date >= date(2025, 4, 1):
            threshold_applied = SEC_194I_MONTHLY_LIMIT_2025
            threshold_basis = "monthly_aggregate_gt_50000_finance_act_2025"
            effective_rule_note = (
                "Finance Act 2025: Sec 194I threshold Rs 50,000 per month w.e.f. 2025-04-01."
            )
            crosses = new_month_cum > SEC_194I_MONTHLY_LIMIT_2025
        else:
            threshold_applied = SEC_194I_FY_LIMIT_PRE_2025
            threshold_basis = "fy_aggregate_gt_240000"
            effective_rule_note = (
                "Pre-Apr 2025 Sec 194I rule: Rs 2,40,000 FY aggregate threshold."
            )
            crosses = new_fy_cum > SEC_194I_FY_LIMIT_PRE_2025
    elif section == TDSSection.SEC_194Q:
        normal_rate = RATE_0_1_PCT
        missing_pan_rate = RATE_5_PCT
        threshold_applied = SEC_194Q_LIMIT
        threshold_basis = "excess_over_5000000_per_vendor_fy"
        effective_rule_note = (
            "Finance Act 2021: Sec 194Q 0.1% w.e.f. 2021-07-01 on purchases over "
            "Rs 50,00,000 per vendor per FY (buyer turnover > Rs 10 Cr)."
        )
        crosses = new_fy_cum > SEC_194Q_LIMIT

    if not crosses:
        if section == TDSSection.SEC_194C:
            below_section = "Below Sec 194C threshold (<= Rs 30k single & <= Rs 1L FY)"
            below_summary = (
                f"Below Section 194C limit (this bill Rs {taxable} <= Rs 30,000 and yearly "
                f"total Rs {new_fy_cum} <= Rs 1,00,000). No TDS due on this invoice yet — "
                f"pay Rs {gross_invoice}{claim_note('domestic GST credit')}."
            )
        elif section == TDSSection.SEC_194I_PLANT or section == TDSSection.SEC_194I_LAND:
            if request.invoice_date >= date(2025, 4, 1):
                below_section = (
                    "Below Sec 194I threshold (monthly aggregate <= Rs 50,000)"
                )
                below_summary = (
                    f"Below Section 194I monthly limit (this month Rs {new_month_cum} <= "
                    f"Rs 50,000). No TDS due yet — pay Rs {gross_invoice}{claim_note()}."
                )
            else:
                below_section = "Below Sec 194I threshold (FY aggregate <= Rs 2,40,000)"
                below_summary = (
                    f"Below Section 194I yearly limit (this FY Rs {new_fy_cum} <= "
                    f"Rs 2,40,000). No TDS due yet — pay Rs {gross_invoice}{claim_note()}."
                )
        else:
            below_section = (
                f"Below Sec {section_code} threshold "
                f"(aggregate Rs {new_fy_cum} <= Rs {threshold_applied})"
            )
            below_summary = (
                f"Below Section {section_code} threshold (aggregate Rs {new_fy_cum} <= "
                f"Rs {threshold_applied}). No TDS due on this invoice yet — pay "
                f"Rs {gross_invoice}{claim_note()}."
            )
        return _auto_result(
            below_section,
            below_summary,
            threshold_applied=threshold_applied,
            threshold_basis=threshold_basis,
            effective_rule_note=effective_rule_note,
            warnings=tuple(warnings),
        )

    sec_206aa_applied = False
    if not pan_available:
        eff_rate = missing_pan_rate
        sec_206aa_applied = True
        if section == TDSSection.SEC_194C:
            tds_section = "Sec 194C + Sec 206AA (20% — Missing Vendor PAN)"
        else:
            tds_section = (
                f"Sec {section_code} + Sec 206AA "
                f"({_pct_label(missing_pan_rate)} — Missing Vendor PAN)"
            )
        warnings.append(
            f"Vendor PAN is missing! Section 206AA forces a {_pct_label(missing_pan_rate)} "
            f"TDS deduction instead of {_pct_label(normal_rate)}. "
            "Collect vendor PAN immediately before paying."
        )
    else:
        eff_rate = normal_rate
        tds_section = _applicable_section_label(section, normal_rate, deductee_type)

    taxable_base = taxable
    catchup = ZERO
    if section == TDSSection.SEC_194C:
        catchup = _fy_threshold_catchup(
            prior_fy, prior_tds, SEC_194C_AGGREGATE_LIMIT, eff_rate, new_fy_cum
        )
    elif section == TDSSection.SEC_194O:
        if threshold_applied > ZERO:
            catchup = _fy_threshold_catchup(
                prior_fy, prior_tds, threshold_applied, eff_rate, new_fy_cum
            )
    elif section == TDSSection.SEC_194H:
        catchup = _fy_threshold_catchup(
            prior_fy, prior_tds, threshold_applied, eff_rate, new_fy_cum
        )
    elif section in {
        TDSSection.SEC_194J_TECH,
        TDSSection.SEC_194J_PROF,
    }:
        catchup = _fy_threshold_catchup(
            prior_fy, prior_tds, threshold_applied, eff_rate, new_fy_cum
        )
    elif section == TDSSection.SEC_194J_DIRECTOR:
        catchup = ZERO
    elif section in {TDSSection.SEC_194I_PLANT, TDSSection.SEC_194I_LAND}:
        has_194i_split = (
            request.prior_194i_plant_spend_inr > ZERO
            or request.prior_194i_land_spend_inr > ZERO
        )
        if request.invoice_date >= date(2025, 4, 1):
            if (
                prior_month > ZERO
                and prior_month <= SEC_194I_MONTHLY_LIMIT_2025
                and new_month_cum > SEC_194I_MONTHLY_LIMIT_2025
            ):
                if has_194i_split:
                    plant_rate = RATE_20_PCT if not pan_available else RATE_2_PCT
                    land_rate = RATE_20_PCT if not pan_available else RATE_10_PCT
                    expected_prior = _q(
                        request.prior_194i_plant_spend_inr * plant_rate
                        + request.prior_194i_land_spend_inr * land_rate
                    )
                    catchup = max(ZERO, _q(expected_prior - prior_month_tds))
                else:
                    expected_prior = _q(prior_month * eff_rate)
                    catchup = max(ZERO, _q(expected_prior - prior_month_tds))
        else:
            if (
                prior_fy > ZERO
                and prior_fy <= SEC_194I_FY_LIMIT_PRE_2025
                and new_fy_cum > SEC_194I_FY_LIMIT_PRE_2025
            ):
                if has_194i_split:
                    plant_rate = RATE_20_PCT if not pan_available else RATE_2_PCT
                    land_rate = RATE_20_PCT if not pan_available else RATE_10_PCT
                    expected_prior = _q(
                        request.prior_194i_plant_spend_inr * plant_rate
                        + request.prior_194i_land_spend_inr * land_rate
                    )
                    catchup = max(ZERO, _q(expected_prior - prior_tds))
                else:
                    expected_prior = _q(prior_fy * eff_rate)
                    catchup = max(ZERO, _q(expected_prior - prior_tds))
    elif section == TDSSection.SEC_194Q:
        prior_excess = max(ZERO, _q(prior_fy - SEC_194Q_LIMIT))
        new_excess = max(ZERO, _q(new_fy_cum - SEC_194Q_LIMIT))
        taxable_base = _q(new_excess - prior_excess)
        if taxable_base < ZERO:
            taxable_base = ZERO
        if prior_excess > ZERO:
            expected_prior = _q(prior_excess * eff_rate)
            catchup = max(ZERO, _q(expected_prior - prior_tds))

    tds_amount = _q(taxable_base * eff_rate)
    total_tds_to_deposit = _q(tds_amount + catchup)

    if catchup > ZERO:
        if section == TDSSection.SEC_194C:
            warnings.append(
                f"Rs 1,00,000 FY Limit Crossed (Total Rs {new_fy_cum}): Under Sec 194C, "
                f"TDS also applies retroactively to your earlier FY bills (Rs {prior_fy}). "
                f"Catch-up TDS due on prior untaxed bills: Rs {catchup} "
                f"(Total TDS to deposit now: Rs {total_tds_to_deposit})."
            )
        elif (
            section in {TDSSection.SEC_194I_PLANT, TDSSection.SEC_194I_LAND}
            and request.invoice_date >= date(2025, 4, 1)
        ):
            warnings.append(
                f"Rs 50,000 Monthly Limit Crossed (Month total Rs {new_month_cum}): "
                f"Sec 194I monthly catch-up TDS on earlier bills this month is Rs {catchup} "
                f"(Total TDS to deposit now: Rs {total_tds_to_deposit})."
            )
        elif section == TDSSection.SEC_194Q:
            warnings.append(
                "Prior Sec 194Q excess over Rs 50,00,000 was under-deducted: "
                f"catch-up TDS Rs {catchup} (Total TDS to deposit now: "
                f"Rs {total_tds_to_deposit})."
            )
        else:
            warnings.append(
                f"FY threshold crossed (Total Rs {new_fy_cum}): Sec {section_code} "
                f"catch-up TDS on earlier FY bills is Rs {catchup} "
                f"(Total TDS to deposit now: Rs {total_tds_to_deposit})."
            )

    oct_cutoff = _meta_form_16a_oct_deadline(request.invoice_date)
    form_26q_label = tds_form_name("26Q", request.invoice_date)
    form_16a_label = tds_form_name("16A", request.invoice_date)
    if request.vendor_kind == MetaTDSVendorKind.META_INDIA and section == TDSSection.SEC_194C:
        net_payable = gross_invoice
        meta_note = (
            f"Deposit Rs {total_tds_to_deposit} TDS to govt by {deposit_due.isoformat()} "
            f"(Challan 281), file {form_26q_label} ({q_label}) by {q_due.isoformat()}, download "
            f"{form_16a_label} from TRACES, and submit it to Meta India (cutoff "
            f"{oct_cutoff.isoformat()}) so Meta refunds Rs {total_tds_to_deposit} right "
            "back into your ad account as ad credits!"
        )
        warnings.append(
            f"Meta India Action Required: Deposit Rs {total_tds_to_deposit} TDS by "
            f"{deposit_due.isoformat()} and upload {form_16a_label} after {q_label} filing to "
            f"recover Rs {total_tds_to_deposit} as Meta ad credits."
        )
    else:
        net_payable = _q(gross_invoice - total_tds_to_deposit)
        meta_note = (
            f"Deduct Rs {total_tds_to_deposit} TDS when paying vendor (pay Rs {net_payable} "
            f"to vendor), deposit Rs {total_tds_to_deposit} via Challan 281 by "
            f"{deposit_due.isoformat()}, and file {form_26q_label} ({q_label}) by "
            f"{q_due.isoformat()}."
        )

    summary = (
        f"TDS Applies ({tds_section}): Rs {tds_amount} on taxable base Rs {taxable_base} "
        f"(pre-GST value Rs {taxable} per CBDT Circular 23/2017; GST of Rs {gst_amt} is "
        "claimable ITC)"
        f"{f' + Rs {catchup} catch-up TDS on prior untaxed bills' if catchup > ZERO else ''}. "
        f"Deposit by {deposit_due.isoformat()} and report in {form_26q_label} ({q_label}) by "
        f"{q_due.isoformat()}."
    )

    act_note = _tax_act_2025_note(request.invoice_date, section, "26Q")
    if act_note:
        summary = f"{summary} {act_note}"
        meta_note = f"{meta_note} {act_note}"
        warnings.append(act_note)
    regime = tds_statutory_regime_fields(
        request.invoice_date, section.value, section_code, "26Q"
    )

    return TDSCheckResult(
        safe_end_state=SafeEndState.NEEDS_REVIEW,
        vendor_kind=request.vendor_kind,
        vendor_name=request.vendor_name,
        tds_applicable=True,
        tds_section=tds_section,
        tds_rate=eff_rate,
        tds_amount=tds_amount,
        prior_spend_catchup_tds=catchup,
        gst_forward_charge_18=gst_amt,
        rcm_applicable=False,
        rcm_igst_18=ZERO,
        gross_invoice_inr=gross_invoice,
        net_payable_to_vendor=net_payable,
        tds_deposit_due_date=deposit_due,
        form_26q_quarter=q_label,
        form_26q_due_date=q_due,
        form_16a_meta_credit_note=meta_note,
        plain_english_summary=summary,
        warnings=tuple(warnings),
        section_code=section_code,
        section_enum=section.value,
        challan_281_section_code=challan_code,
        challan_281_major_head=major_head,
        tds_return_form="26Q",
        financial_year=fy,
        quarter=quarter,
        threshold_applied_inr=threshold_applied,
        threshold_basis=threshold_basis,
        effective_rule_note=(
            f"{effective_rule_note} {act_note}".strip()
            if act_note
            else effective_rule_note
        ),
        taxable_base_for_tds=taxable_base,
        total_tds_payable=total_tds_to_deposit,
        sec_206aa_applied=sec_206aa_applied,
        sec_195_dtaa_review_required=False,
        new_fy_cumulative_spend_inr=new_fy_cum,
        new_month_cumulative_spend_inr=new_month_cum,
        payment_date=request.invoice_date,
        statutory_act=regime["statutory_act"],
        applicable_section_label=regime["applicable_section_label"],
        applicable_form=regime["applicable_form"],
        legacy_section_ref=regime["legacy_section_ref"],
        legacy_form_ref=regime["legacy_form_ref"],
    )


def check_meta_ads_and_tds(request: TDSCheckRequest) -> TDSCheckResult:
    """Backward-compatible entrypoint delegating to the full multi-section TDS engine."""
    return calculate_tds(request)


_APPROACHING_RATIO = Decimal("0.75")
_BUCKET_LABELS: dict[str, str] = {
    "194C": "Sec 194C (Contractors & Ads)",
    "194O": "Sec 194O (E-Com Operator)",
    "194H": "Sec 194H (Commission)",
    "194J_TECH": "Sec 194J (Technical Fees)",
    "194J_PROF": "Sec 194J (Professional Fees)",
    "194J_DIRECTOR": "Sec 194J (Director Fees)",
    "194I": "Sec 194I (Rent)",
    "194Q": "Sec 194Q (Goods > ₹50L)",
    "195": "Sec 195 (Foreign / DTAA)",
    "UNSORTED": "Payment type not chosen yet",
}
_BUCKET_EXEMPT_SECTIONS = frozenset({"194C", "194H", "194J_TECH", "194J_PROF", "194J_DIRECTOR", "194I"})


def section_for_threshold_bucket(bucket: str) -> TDSSection:
    mapping = {
        "194C": TDSSection.SEC_194C,
        "194O": TDSSection.SEC_194O,
        "194H": TDSSection.SEC_194H,
        "194J_TECH": TDSSection.SEC_194J_TECH,
        "194J_PROF": TDSSection.SEC_194J_PROF,
        "194J_DIRECTOR": TDSSection.SEC_194J_DIRECTOR,
        "194I": TDSSection.SEC_194I_LAND,
        "194Q": TDSSection.SEC_194Q,
        "195": TDSSection.SEC_195,
    }
    return mapping.get(bucket, TDSSection.SEC_194C)


def vendor_threshold_profile(
    bucket: str,
    *,
    entity_type: EntityType,
    prior_fy_turnover_inr: Decimal,
    on_date: date,
    deductee_type: TDSDeducteeType = TDSDeducteeType.COMPANY,
    pan_available: bool = True,
) -> tuple[Decimal, str, str, bool]:
    """Return (limit_inr, period_kind, basis_label, is_exempt) for a bucket on a date."""
    if bucket == "UNSORTED":
        return SEC_194C_SINGLE_LIMIT, "unsorted", "Choose what this payment is for", False
    if bucket == "194Q" and prior_fy_turnover_inr <= TEN_CRORE_INR:
        return SEC_194Q_LIMIT, "exempt", "Exempt (buyer turnover ≤ ₹10 Cr)", True
    if bucket in _BUCKET_EXEMPT_SECTIONS and entity_type == EntityType.PROPRIETORSHIP and prior_fy_turnover_inr <= ONE_CRORE_INR:
        return ZERO, "exempt", "Exempt (Sole Prop ≤ ₹1 Cr)", True
    if bucket == "194C":
        return SEC_194C_AGGREGATE_LIMIT, "single_or_fy", "₹30,000 single / ₹1,00,000 per FY", False
    if bucket == "194O":
        if deductee_type == TDSDeducteeType.INDIVIDUAL_HUF and pan_available:
            return SEC_194O_INDIVIDUAL_LIMIT, "fy", "₹5,00,000 per FY (Ind/HUF)", False
        return ZERO, "first_rupee", "From ₹1 (no threshold)", False
    if bucket == "194H":
        limit = SEC_194H_LIMIT_POST_2025 if on_date >= date(2025, 4, 1) else SEC_194H_LIMIT_PRE_2025
        return limit, "fy", f"{format_inr(limit)} per FY", False
    if bucket in {"194J_TECH", "194J_PROF"}:
        limit = SEC_194J_LIMIT_POST_2025 if on_date >= date(2025, 4, 1) else SEC_194J_LIMIT_PRE_2025
        return limit, "fy", f"{format_inr(limit)} per FY", False
    if bucket == "194J_DIRECTOR":
        return ZERO, "first_rupee", "From ₹1 (Director fees)", False
    if bucket == "194I":
        if on_date >= date(2025, 4, 1):
            return SEC_194I_MONTHLY_LIMIT_2025, "monthly", "₹50,000 per month", False
        return SEC_194I_FY_LIMIT_PRE_2025, "fy", "₹2,40,000 per FY", False
    if bucket == "194Q":
        return SEC_194Q_LIMIT, "fy", "₹50,00,000 per FY (>₹10 Cr buyer)", False
    return ZERO, "first_rupee", "Foreign vendor (CA / DTAA review from ₹1)", False


def summarize_vendor_threshold_row(
    summary: TDSVendorFYSummary,
    *,
    entity_type: EntityType,
    prior_fy_turnover_inr: Decimal,
    on_date: date,
    current_month_spend_inr: Decimal | None = None,
    largest_bill_inr: Decimal = ZERO,
    unlogged_bill_count: int = 0,
    unlogged_taxable_inr: Decimal = ZERO,
) -> TDSVendorOverviewRow:
    """Enrich a FY vendor summary with exact Decimal legal limits, headroom, and warnings.

    summary holds the whole year, saved bills included. unlogged_* says how much of it is
    not in the TDS register yet.
    """
    pan_missing = not bool(summary.vendor_pan.strip())
    pan_letter = summary.vendor_pan.strip().upper()[3:4]
    deductee = (
        TDSDeducteeType.FOREIGN_NON_RESIDENT
        if summary.threshold_bucket == "195"
        else TDSDeducteeType.INDIVIDUAL_HUF
        if pan_letter in {"P", "H"}
        else TDSDeducteeType.COMPANY
    )
    limit, period_kind, basis_label, is_exempt = vendor_threshold_profile(
        summary.threshold_bucket,
        entity_type=entity_type,
        prior_fy_turnover_inr=prior_fy_turnover_inr,
        on_date=on_date,
        deductee_type=deductee,
        pan_available=not pan_missing,
    )
    spend = (
        _q(current_month_spend_inr)
        if period_kind == "monthly" and current_month_spend_inr is not None
        else _q(summary.cumulative_taxable_inr)
    )
    if is_exempt:
        return TDSVendorOverviewRow(
            vendor_key=summary.vendor_key,
            vendor_name=summary.vendor_name,
            vendor_pan=summary.vendor_pan,
            pan_missing=pan_missing,
            threshold_bucket=summary.threshold_bucket,
            section_label=_BUCKET_LABELS.get(summary.threshold_bucket, f"Sec {summary.threshold_bucket}"),
            financial_year=summary.financial_year,
            cumulative_taxable_inr=_q(summary.cumulative_taxable_inr),
            cumulative_tds_deducted_inr=_q(summary.cumulative_tds_deducted_inr),
            entry_count=summary.entry_count,
            last_invoice_date=summary.last_invoice_date,
            threshold_limit_inr=limit,
            threshold_period=period_kind,
            threshold_basis_label=basis_label,
            headroom_inr=ZERO,
            utilization_pct=ZERO,
            warning_level="exempt",
            warning_message=basis_label,
            unlogged_bill_count=unlogged_bill_count,
            unlogged_taxable_inr=_q(unlogged_taxable_inr),
        )

    if limit > ZERO:
        headroom = max(ZERO, _q(limit - spend))
        util = min(Decimal("100.00"), _q((spend * HUNDRED) / limit))
    else:
        headroom = ZERO
        util = Decimal("100.00") if spend > ZERO else ZERO

    unsorted = summary.threshold_bucket == "UNSORTED"
    over_limit = limit > ZERO and spend > limit
    big_single_bill = (
        summary.threshold_bucket == "194C" and largest_bill_inr > SEC_194C_SINGLE_LIMIT
    )
    crossed = (not unsorted) and (
        summary.cumulative_tds_deducted_inr > ZERO
        or over_limit
        or big_single_bill
        or (limit == ZERO and spend > ZERO)
    )
    approaching = (not crossed) and (
        over_limit if unsorted else limit > ZERO and spend >= _q(limit * _APPROACHING_RATIO)
    )
    if unsorted:
        headroom = ZERO
        warning_level = "approaching" if approaching else "safe"
        msg = (
            "Tell Lemon what these payments are for. Contractors, fees and rent have TDS limits."
        )
    elif crossed:
        warning_level = "crossed"
        if summary.threshold_bucket == "195":
            msg = "Foreign payment: deduct/review under Sec 195 + Form 144/27Q before remitting."
        elif limit == ZERO:
            msg = "TDS applies from ₹1 on every bill."
        elif over_limit:
            per = "monthly" if period_kind == "monthly" else "yearly"
            msg = f"Crossed the {format_inr(limit)} {per} limit. Deduct TDS on every bill from this vendor."
        elif big_single_bill:
            msg = (
                f"One bill was above {format_inr(SEC_194C_SINGLE_LIMIT)}, so TDS applies to that bill. "
                f"{format_inr(headroom)} left before it applies to every bill."
            )
        else:
            msg = f"TDS was already deducted for this vendor. {format_inr(headroom)} left on the limit."
    elif approaching:
        warning_level = "approaching"
        msg = f"Close to the limit: only {format_inr(headroom)} left before TDS applies."
    else:
        warning_level = "safe"
        if summary.threshold_bucket == "194C":
            msg = (
                f"{format_inr(headroom)} left this year. "
                f"A single bill above {format_inr(SEC_194C_SINGLE_LIMIT)} also needs TDS."
            )
        else:
            msg = f"{format_inr(headroom)} left before the TDS limit."
    if unlogged_bill_count and crossed:
        bills_word = "bill is" if unlogged_bill_count == 1 else "bills are"
        msg = f"{msg} {unlogged_bill_count} saved {bills_word} not in the TDS register yet."

    if pan_missing and summary.threshold_bucket not in {"195", "UNSORTED"}:
        msg = f"{msg} No PAN saved: the TDS rate is much higher without it."

    return TDSVendorOverviewRow(
        vendor_key=summary.vendor_key,
        vendor_name=summary.vendor_name,
        vendor_pan=summary.vendor_pan,
        pan_missing=pan_missing,
        threshold_bucket=summary.threshold_bucket,
        section_label=_BUCKET_LABELS.get(summary.threshold_bucket, f"Sec {summary.threshold_bucket}"),
        financial_year=summary.financial_year,
        cumulative_taxable_inr=_q(summary.cumulative_taxable_inr),
        cumulative_tds_deducted_inr=_q(summary.cumulative_tds_deducted_inr),
        entry_count=summary.entry_count,
        last_invoice_date=summary.last_invoice_date,
        threshold_limit_inr=limit,
        threshold_period=period_kind,
        threshold_basis_label=basis_label,
        headroom_inr=headroom,
        utilization_pct=util,
        warning_level=warning_level,
        warning_message=msg,
        unlogged_bill_count=unlogged_bill_count,
        unlogged_taxable_inr=_q(unlogged_taxable_inr),
    )


def pre_pay_tds_calculation(
    request: TDSPrePayCheckRequest,
    *,
    entity_type: EntityType,
    prior_fy_turnover_inr: Decimal,
    prior_fy_spend_inr: Decimal,
    prior_tds_deducted_inr: Decimal,
    prior_month_spend_inr: Decimal,
    prior_month_tds_deducted_inr: Decimal,
    prior_194i_plant_spend_inr: Decimal,
    prior_194i_land_spend_inr: Decimal,
) -> TDSCheckResult:
    """TDS on one payment, given what the vendor was billed and what was deducted before it."""
    vendor_kind = request.vendor_kind
    if vendor_kind is None:
        vlow = request.vendor_name.strip().lower()
        if request.section == TDSSection.SEC_195:
            vendor_kind = MetaTDSVendorKind.FOREIGN_SAAS
        elif request.section == TDSSection.SEC_194C and (
            "meta india" in vlow or "facebook india" in vlow
        ):
            vendor_kind = MetaTDSVendorKind.META_INDIA
        else:
            vendor_kind = MetaTDSVendorKind.DOMESTIC_AGENCY
    calc_req = TDSCheckRequest(
        entity_type=entity_type,
        prior_fy_turnover_inr=prior_fy_turnover_inr,
        vendor_kind=vendor_kind,
        vendor_name=request.vendor_name,
        vendor_pan=request.vendor_pan,
        vendor_gstin=request.vendor_gstin,
        vendor_pan_available=request.vendor_pan_available,
        section=request.section,
        deductee_type=request.deductee_type,
        invoice_no="",
        invoice_date=request.invoice_date,
        invoice_taxable_inr=request.invoice_taxable_inr,
        fy_cumulative_spend_inr=prior_fy_spend_inr,
        prior_tds_deducted_inr=prior_tds_deducted_inr,
        month_cumulative_spend_inr=prior_month_spend_inr,
        prior_month_tds_deducted_inr=prior_month_tds_deducted_inr,
        prior_194i_plant_spend_inr=prior_194i_plant_spend_inr,
        prior_194i_land_spend_inr=prior_194i_land_spend_inr,
        gst_rate=request.gst_rate,
        sec_195_treaty_rate=request.sec_195_treaty_rate,
    )
    return calculate_tds(calc_req)


def build_tds_pre_pay_warning(
    request: TDSPrePayCheckRequest,
    *,
    entity_type: EntityType,
    prior_fy_turnover_inr: Decimal,
    prior_fy_spend_inr: Decimal,
    prior_tds_deducted_inr: Decimal,
    prior_month_spend_inr: Decimal,
    prior_month_tds_deducted_inr: Decimal,
    prior_194i_plant_spend_inr: Decimal,
    prior_194i_land_spend_inr: Decimal,
    saved_bill_count: int = 0,
    saved_bills_inr: Decimal = ZERO,
    missed_tds_inr: Decimal = ZERO,
) -> TDSPrePayWarningResponse:
    """Evaluate a prospective vendor payment against real prior spend and return pre-pay warnings."""
    calc = pre_pay_tds_calculation(
        request,
        entity_type=entity_type,
        prior_fy_turnover_inr=prior_fy_turnover_inr,
        prior_fy_spend_inr=prior_fy_spend_inr,
        prior_tds_deducted_inr=prior_tds_deducted_inr,
        prior_month_spend_inr=prior_month_spend_inr,
        prior_month_tds_deducted_inr=prior_month_tds_deducted_inr,
        prior_194i_plant_spend_inr=prior_194i_plant_spend_inr,
        prior_194i_land_spend_inr=prior_194i_land_spend_inr,
    )
    bucket = threshold_bucket_for_section(request.section)
    limit, period_kind, basis_label, is_exempt = vendor_threshold_profile(
        bucket,
        entity_type=entity_type,
        prior_fy_turnover_inr=prior_fy_turnover_inr,
        on_date=request.invoice_date,
        deductee_type=request.deductee_type,
        pan_available=request.vendor_pan_available,
    )
    spend_before = prior_month_spend_inr if period_kind == "monthly" else prior_fy_spend_inr
    spend_after = (
        calc.new_month_cumulative_spend_inr
        if period_kind == "monthly"
        else calc.new_fy_cumulative_spend_inr
    )
    headroom_before = max(ZERO, _q(limit - spend_before)) if (limit > ZERO and not is_exempt) else ZERO
    headroom_after = max(ZERO, _q(limit - spend_after)) if (limit > ZERO and not is_exempt) else ZERO
    already_above = (not is_exempt) and limit > ZERO and spend_before > limit
    crosses_now = bool(calc.tds_applicable or calc.sec_195_dtaa_review_required) and (not already_above)
    approaching = (
        (not is_exempt)
        and (not calc.tds_applicable)
        and (not calc.sec_195_dtaa_review_required)
        and limit > ZERO
        and spend_after >= _q(limit * _APPROACHING_RATIO)
    )

    if is_exempt:
        level = "exempt"
        headline = f"No TDS required ({basis_label})"
        detail = calc.plain_english_summary
    elif calc.sec_195_dtaa_review_required:
        level = "crossed"
        headline = "Check DTAA & Form 144 / 15CA before paying this foreign vendor"
        detail = calc.plain_english_summary
    elif calc.tds_applicable and already_above:
        level = "crossed"
        headline = f"Deduct {format_inr(calc.total_tds_payable)} TDS before paying {request.vendor_name}"
        detail = (
            f"{request.vendor_name} already passed the {basis_label} limit (earlier bills {format_inr(spend_before)}). "
            f"Pay {format_inr(calc.net_payable_to_vendor)} to the vendor and deposit {format_inr(calc.total_tds_payable)} TDS."
        )
    elif calc.tds_applicable:
        level = "crossed"
        catchup_note = (
            f" (includes {format_inr(calc.prior_spend_catchup_tds)} TDS missed on {format_inr(prior_fy_spend_inr)} of earlier bills)"
            if calc.prior_spend_catchup_tds > ZERO
            else ""
        )
        headline = f"This payment crosses the TDS limit: deduct {format_inr(calc.total_tds_payable)} before paying"
        detail = (
            f"This bill brings {request.vendor_name} to {format_inr(spend_after)} (limit: {basis_label}){catchup_note}. "
            f"Pay {format_inr(calc.net_payable_to_vendor)} to the vendor and keep {format_inr(calc.total_tds_payable)} for Challan 281."
        )
    elif approaching:
        level = "approaching"
        headline = f"Close to the limit: only {format_inr(headroom_after)} left after this payment"
        detail = (
            f"Total with {request.vendor_name} reaches {format_inr(spend_after)} (limit: {basis_label}). "
            "No TDS is due on this bill yet. The next bill that goes past the limit needs TDS, and the earlier bills may need it too."
        )
    else:
        level = "safe"
        headline = f"No TDS due on this payment ({basis_label})"
        detail = calc.plain_english_summary
    if saved_bill_count and not is_exempt:
        saved_word = "saved bill" if saved_bill_count == 1 else "saved bills"
        detail = (
            f"{detail} This counts {saved_bill_count} earlier {saved_word} "
            f"({format_inr(saved_bills_inr)}) not in the TDS register yet."
        )
        if missed_tds_inr > ZERO:
            level = "crossed"
            headline = f"{headline}. {format_inr(missed_tds_inr)} more was due on earlier bills"
            detail = (
                f"{detail} TDS of {format_inr(missed_tds_inr)} was due on them. "
                "Record this payment with the earlier bills, then deposit both amounts."
            )

    gst_on_top = calc.gst_forward_charge_18
    gst_is_a_guess = "gst_rate" not in request.model_fields_set and gst_on_top > ZERO
    if gst_is_a_guess:
        detail = (
            f"{detail} This counts {format_inr(gst_on_top)} GST on top. If the bill has no GST, "
            f"pay {format_inr(calc.net_payable_to_vendor - gst_on_top)}."
        )

    return TDSPrePayWarningResponse(
        vendor_name=request.vendor_name,
        section=request.section,
        financial_year=indian_fy_for_date(request.invoice_date),
        prior_fy_spend_inr=_q(prior_fy_spend_inr),
        prior_month_spend_inr=_q(prior_month_spend_inr),
        prior_tds_deducted_inr=_q(prior_tds_deducted_inr),
        new_fy_spend_inr=_q(calc.new_fy_cumulative_spend_inr),
        threshold_limit_inr=_q(limit),
        threshold_basis_label=basis_label,
        headroom_before_inr=headroom_before,
        headroom_after_inr=headroom_after,
        crosses_threshold_now=crosses_now,
        already_above_threshold=already_above,
        approaching_threshold=approaching,
        warning_level=level,
        warning_headline=headline,
        warning_detail=detail,
        saved_bill_count=saved_bill_count,
        saved_bills_inr=_q(saved_bills_inr),
        missed_tds_inr=_q(missed_tds_inr),
        calculation=calc,
    )
