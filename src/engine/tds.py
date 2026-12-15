"""Deterministic Indian Section 194C TDS & Foreign SaaS / Meta Ads RCM Engine.

Implements:
- Facebook India Online Services Pvt. Ltd. (18% forward-charge GST + 2% TDS u/s 194C, NOT RCM)
- Meta Platforms Ireland / Shopify USD / OpenAI / Klaviyo (18% IGST under RCM u/s 5(3), no 194C TDS)
- Finance Act 2020 decoupled Sole Proprietor/HUF > Rs 1 Cr prior-FY turnover TDS liability
- Section 194C Rs 30,000 single / Rs 1,00,000 FY aggregate threshold + prior-spend catch-up TDS
- CBDT Circular 23/2017 (TDS strictly on pre-GST taxable value)
- Section 206AA 20% higher TDS penalty when vendor PAN is missing
- Monthly TDS deposit due date (7th of next month; April 30 for March), Form 26Q due dates,
  and Meta India Form 16A ad-credit refund workflow.
"""

from __future__ import annotations

from datetime import date
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from src.schema import (
    MAX_SAFE_MONEY,
    EntityType,
    MetaTDSVendorKind,
    SafeEndState,
    TDSCheckRequest,
    TDSCheckResult,
)

ZERO = Decimal("0.00")
PAISE = Decimal("0.01")
RATE_1_PCT = Decimal("0.01")
RATE_2_PCT = Decimal("0.02")
RATE_18_PCT = Decimal("0.18")
RATE_20_PCT = Decimal("0.20")

ONE_CRORE_INR = Decimal("10000000.00")
SEC_194C_SINGLE_LIMIT = Decimal("30000.00")
SEC_194C_AGGREGATE_LIMIT = Decimal("100000.00")


def _is_safe(val: Decimal) -> bool:
    return val.is_finite() and abs(val) <= MAX_SAFE_MONEY


def _q(amount: Decimal) -> Decimal:
    if not amount.is_finite():
        raise ValueError(f"Non-finite monetary value: {amount}")
    try:
        return amount.quantize(PAISE, rounding=ROUND_HALF_UP)
    except InvalidOperation as exc:
        raise ValueError(f"Monetary value out of supported precision range: {amount}") from exc


def _tds_deposit_due_date(invoice_date: date) -> date:
    """TDS deducted in a month is due by the 7th of the next month (March -> April 30)."""
    if invoice_date.month == 3:
        return date(invoice_date.year, 4, 30)
    if invoice_date.month == 12:
        return date(invoice_date.year + 1, 1, 7)
    return date(invoice_date.year, invoice_date.month + 1, 7)


def _form_26q_schedule(invoice_date: date) -> tuple[str, date]:
    """Return Indian FY quarter label and Form 26Q quarterly TDS return due date."""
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


def check_meta_ads_and_tds(request: TDSCheckRequest) -> TDSCheckResult:
    """Determine exact TDS 194C vs Reverse Charge IGST obligations on Meta Ads & D2C SaaS bills."""
    num_fields = (
        request.invoice_taxable_inr,
        request.fy_cumulative_spend_inr,
        request.prior_tds_deducted_inr,
        request.prior_fy_turnover_inr,
        request.usd_amount,
        request.fx_rate,
    )
    if (
        any(not _is_safe(v) for v in num_fields)
        or request.invoice_taxable_inr < ZERO
        or request.fy_cumulative_spend_inr < ZERO
        or request.prior_tds_deducted_inr < ZERO
        or request.prior_fy_turnover_inr < ZERO
        or request.usd_amount < ZERO
        or request.fx_rate <= ZERO
        or request.invoice_date.year < 2017
        or request.invoice_date.year > 2100
    ):
        return TDSCheckResult(
            safe_end_state=SafeEndState.HARD_INTEGRITY_BLOCK,
            vendor_kind=request.vendor_kind,
            vendor_name=request.vendor_name,
            tds_applicable=False,
            plain_english_summary="Invalid spend, turnover, date, or exchange rate provided.",
            warnings=("Monetary amounts must be finite and >= Rs 0; FX rate > 0; valid invoice date required.",),
        )

    # Branch 1: Foreign Vendors (Meta Platforms Ireland, Shopify USD, OpenAI, Klaviyo) -> 18% RCM IGST, NO 194C TDS!
    if request.vendor_kind in {MetaTDSVendorKind.META_IRELAND, MetaTDSVendorKind.FOREIGN_SAAS}:
        inr_base = (
            _q(request.usd_amount * request.fx_rate)
            if request.usd_amount > ZERO
            else _q(request.invoice_taxable_inr)
        )
        if inr_base <= ZERO or not _is_safe(inr_base):
            return TDSCheckResult(
                safe_end_state=SafeEndState.HARD_INTEGRITY_BLOCK,
                vendor_kind=request.vendor_kind,
                vendor_name=request.vendor_name,
                tds_applicable=False,
                plain_english_summary="Enter a valid positive USD amount or INR bill amount.",
                warnings=("Bill amount must be strictly greater than Rs 0.00.",),
            )

        rcm_igst = _q(inr_base * RATE_18_PCT)
        summary = (
            f"{request.vendor_name} is a foreign entity, so domestic Section 194C TDS does NOT apply. "
            f"Instead, pay Rs {rcm_igst} (18% IGST) under Reverse Charge (Sec 5(3) IGST Act) in "
            f"GSTR-3B Table 3.1(d) — and claim the exact same Rs {rcm_igst} back as GST credit in Table 4(A)(3)."
        )
        return TDSCheckResult(
            safe_end_state=SafeEndState.AUTO_VERIFIED,
            vendor_kind=request.vendor_kind,
            vendor_name=request.vendor_name,
            tds_applicable=False,
            tds_section="Not Applicable (Foreign Entity — Verify Sec 195 / DTAA if applicable)",
            tds_rate=ZERO,
            tds_amount=ZERO,
            gst_forward_charge_18=ZERO,
            rcm_applicable=True,
            rcm_igst_18=rcm_igst,
            gross_invoice_inr=inr_base,
            net_payable_to_vendor=inr_base,
            plain_english_summary=summary,
            warnings=(),
        )

    # Branch 2: Domestic Vendors (Facebook India Online Services Pvt. Ltd. / Indian Ad Agencies)
    taxable = _q(request.invoice_taxable_inr)
    if taxable <= ZERO:
        return TDSCheckResult(
            safe_end_state=SafeEndState.HARD_INTEGRITY_BLOCK,
            vendor_kind=request.vendor_kind,
            vendor_name=request.vendor_name,
            tds_applicable=False,
            plain_english_summary="Enter a positive domestic invoice taxable amount (before GST).",
            warnings=("Domestic invoice taxable amount must be strictly greater than Rs 0.00.",),
        )

    gst_18 = _q(taxable * RATE_18_PCT)
    gross_invoice = _q(taxable + gst_18)
    warnings: list[str] = []

    if request.entity_type == EntityType.PROPRIETORSHIP:
        if request.prior_fy_turnover_inr <= ONE_CRORE_INR:
            summary = (
                f"No TDS required! As a Sole Proprietorship with prior-year turnover of "
                f"Rs {request.prior_fy_turnover_inr} (<= Rs 1 Crore), you are exempt from Section 194C TDS. "
                f"Pay the full Rs {gross_invoice} (Rs {taxable} + Rs {gst_18} domestic 18% GST) "
                f"and claim Rs {gst_18} as normal GST Input Tax Credit (NOT Reverse Charge)."
            )
            return TDSCheckResult(
                safe_end_state=SafeEndState.AUTO_VERIFIED,
                vendor_kind=request.vendor_kind,
                vendor_name=request.vendor_name,
                tds_applicable=False,
                tds_section="Exempt u/s 194C (Sole Prop prior-FY turnover <= Rs 1 Cr)",
                gst_forward_charge_18=gst_18,
                rcm_applicable=False,
                gross_invoice_inr=gross_invoice,
                net_payable_to_vendor=gross_invoice,
                plain_english_summary=summary,
                warnings=(),
            )
        warnings.append(
            "Sole Proprietor > Rs 1 Cr Rule (Finance Act 2020): Even if you are exempt from "
            "the Rs 10 Cr digital tax audit, prior-FY turnover > Rs 1 Crore makes Section 194C TDS mandatory!"
        )

    new_cumulative = _q(request.fy_cumulative_spend_inr + taxable)
    crosses_threshold = (
        taxable > SEC_194C_SINGLE_LIMIT or new_cumulative > SEC_194C_AGGREGATE_LIMIT
    )

    if not crosses_threshold:
        summary = (
            f"Below Section 194C limit (this bill Rs {taxable} <= Rs 30,000 and yearly total "
            f"Rs {new_cumulative} <= Rs 1,00,000). No TDS due on this invoice yet — pay Rs {gross_invoice} "
            f"and claim Rs {gst_18} domestic GST credit."
        )
        return TDSCheckResult(
            safe_end_state=SafeEndState.AUTO_VERIFIED,
            vendor_kind=request.vendor_kind,
            vendor_name=request.vendor_name,
            tds_applicable=False,
            tds_section="Below Sec 194C threshold (<= Rs 30k single & <= Rs 1L FY)",
            gst_forward_charge_18=gst_18,
            rcm_applicable=False,
            gross_invoice_inr=gross_invoice,
            net_payable_to_vendor=gross_invoice,
            plain_english_summary=summary,
            warnings=tuple(warnings),
        )

    normal_rate = (
        RATE_1_PCT
        if (request.payee_is_individual and request.vendor_kind != MetaTDSVendorKind.META_INDIA)
        else RATE_2_PCT
    )
    normal_pct_label = "1%" if normal_rate == RATE_1_PCT else "2%"

    if not request.vendor_pan_available:
        tds_rate = RATE_20_PCT
        tds_section = "Sec 194C + Sec 206AA (20% — Missing Vendor PAN)"
        warnings.append(
            f"Vendor PAN is missing! Section 206AA forces a 20% TDS deduction instead of {normal_pct_label}. "
            "Collect vendor PAN immediately before paying."
        )
    elif normal_rate == RATE_1_PCT:
        tds_rate = RATE_1_PCT
        tds_section = "Sec 194C (1% — Individual/HUF Contractor)"
    else:
        tds_rate = RATE_2_PCT
        tds_section = "Sec 194C (2% — Company / Meta India)"

    tds_amount = _q(taxable * tds_rate)

    # Quantify prior-spend catch-up TDS whenever the Rs 1,00,000 FY aggregate limit is breached
    # (regardless of whether this individual invoice is <= Rs 30k or > Rs 30k!).
    prior_spend_catchup = ZERO
    if (
        request.fy_cumulative_spend_inr > ZERO
        and request.fy_cumulative_spend_inr <= SEC_194C_AGGREGATE_LIMIT
        and new_cumulative > SEC_194C_AGGREGATE_LIMIT
    ):
        prior_expected_tds = _q(request.fy_cumulative_spend_inr * tds_rate)
        prior_spend_catchup = max(ZERO, _q(prior_expected_tds - request.prior_tds_deducted_inr))
        if prior_spend_catchup > ZERO:
            warnings.append(
                f"Rs 1,00,000 FY Limit Crossed (Total Rs {new_cumulative}): Under Sec 194C, "
                f"TDS also applies retroactively to your earlier FY bills (Rs {request.fy_cumulative_spend_inr}). "
                f"Catch-up TDS due on prior untaxed bills: Rs {prior_spend_catchup} "
                f"(Total TDS to deposit now: Rs {_q(tds_amount + prior_spend_catchup)})."
            )

    deposit_due = _tds_deposit_due_date(request.invoice_date)
    q_label, q_due = _form_26q_schedule(request.invoice_date)
    oct_cutoff = _meta_form_16a_oct_deadline(request.invoice_date)
    total_tds_to_deposit = _q(tds_amount + prior_spend_catchup)

    if request.vendor_kind == MetaTDSVendorKind.META_INDIA:
        net_payable = gross_invoice
        meta_note = (
            f"Deposit Rs {total_tds_to_deposit} TDS to govt by {deposit_due.isoformat()} (Challan 281), "
            f"file Form 26Q ({q_label}) by {q_due.isoformat()}, download Form 16A from TRACES, "
            f"and submit it to Meta India (cutoff {oct_cutoff.isoformat()}) so Meta refunds "
            f"Rs {total_tds_to_deposit} right back into your ad account as ad credits!"
        )
        warnings.append(
            f"Meta India Action Required: Deposit Rs {total_tds_to_deposit} TDS by {deposit_due.isoformat()} "
            f"and upload Form 16A after {q_label} filing to recover Rs {total_tds_to_deposit} as Meta ad credits."
        )
    else:
        net_payable = _q(gross_invoice - total_tds_to_deposit)
        meta_note = (
            f"Deduct Rs {total_tds_to_deposit} TDS when paying vendor (pay Rs {net_payable} to vendor), "
            f"deposit Rs {total_tds_to_deposit} via Challan 281 by {deposit_due.isoformat()}, and file "
            f"Form 26Q ({q_label}) by {q_due.isoformat()}."
        )

    summary = (
        f"TDS Applies ({tds_section}): Rs {tds_amount} on this bill (pre-GST value Rs {taxable} "
        f"per CBDT Circular 23/2017; domestic 18% GST of Rs {gst_18} is claimable ITC)"
        f"{f' + Rs {prior_spend_catchup} catch-up TDS on prior untaxed FY bills' if prior_spend_catchup > ZERO else ''}. "
        f"Deposit by {deposit_due.isoformat()} and report in Form 26Q ({q_label}) by {q_due.isoformat()}."
    )

    return TDSCheckResult(
        safe_end_state=SafeEndState.NEEDS_REVIEW,
        vendor_kind=request.vendor_kind,
        vendor_name=request.vendor_name,
        tds_applicable=True,
        tds_section=tds_section,
        tds_rate=tds_rate,
        tds_amount=tds_amount,
        prior_spend_catchup_tds=prior_spend_catchup,
        gst_forward_charge_18=gst_18,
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
    )
