"""Deterministic F12 Engine: Multi-Channel Recon, Sec 52 0.5% TCS, Mandatory ISD GSTR-6 & E-Invoicing.

Zero AI/HTTP calls and zero float math — pure statutory Indian GST rules:
- Notification No. 15/2024-CT (effective July 10, 2024): Sec 52 ECO TCS @ 0.5% (0.25% CGST+SGST / 0.5% IGST)
  on net taxable ECO supplies, zero TCS on outright B2B Quick-Commerce POs & Schedule I stock transfers
- Finance Act 2024 (effective April 1, 2025): Mandatory ISD registration & Form GSTR-6 pro-rata distribution
  (Rule 39(1) tax-head conversion + largest-remainder exact paisa conservation; blocks 3rd-party cross-charge)
- CGST Rule 48(4) & Notification 10/2023-CT: E-Invoicing (> Rs 5 Cr "Once In, Always In"), strict 6-digit HSN,
  B2C exclusion, and GSTN April 2025 Advisory 30-day IRP reporting window (>= Rs 10 Cr)
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Sequence
from datetime import date
from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal, InvalidOperation
from numbers import Real

from src.paths import get_resource_root
from typing import Any

from src.engine.gst import (
    FIVE_CRORE_INR,
    GST_STATE_PREFIX_MAP,
    VALID_STATE_CODES,
    validate_gstin,
    validate_hsn_digits,
)
from src.engine.ledger import Ledger
from src.engine.reconcile_sales import VALID_GST_RATE_SLABS
from src.ingest.shopify_csv import normalize_state_code
from src.schema import (
    ChannelLineAuditResult,
    ChannelOperatingModel,
    EInvoicePreFlightRequest,
    EInvoicePreFlightResult,
    EInvoiceSupplyCategory,
    GSPOutwardSupplyLine,
    ISDBranchAllocation,
    ISDDistributionMethod,
    ISDGstr6Request,
    ISDGstr6Result,
    MultiChannelOrderLine,
    MultiChannelReconRequest,
    MultiChannelReconResult,
    Posting,
    ReconciliationException,
    SafeEndState,
    TaxSupplyType,
    TriageBucket,
    Voucher,
)

PAISE = Decimal("0.01")
THOUSANDTH = Decimal("0.001")
ZERO = Decimal("0.00")
ONE = Decimal("1.00")
TWO = Decimal("2")
HUNDRED = Decimal("100")

TEN_CRORE_INR = Decimal("100000000.00")
TCS_RATE_INTER = Decimal("0.005")
TCS_RATE_INTRA_HALF = Decimal("0.0025")
TCS_RATE_PCT = Decimal("0.50")

MANDATORY_ISD_START_DATE = date(2025, 4, 1)
NIC_DOC_NO_RE = re.compile(r"^[A-Za-z1-9][A-Za-z0-9/-]{0,15}$")
NIC_PIN_RE = re.compile(r"^[1-9][0-9]{5}$")
NIC_ALLOWED_SUP_TYP = frozenset({"B2B", "SEZWP", "SEZWOP", "EXPWP", "EXPWOP", "DEXP"})

STATE_DEFAULT_ADDRESS_MAP: dict[str, tuple[str, str, int]] = {
    "AN": ("1st Floor, Haddo", "Port Blair", 744101),
    "AP": ("Plot 12, MG Road", "Vijayawada", 520001),
    "AR": ("Bank Tinali Main Road", "Itanagar", 791111),
    "AS": ("GS Road, Dispur", "Guwahati", 781006),
    "BR": ("Fraser Road", "Patna", 800001),
    "CH": ("Sector 17 Plaza", "Chandigarh", 160017),
    "CG": ("Marine Drive", "Raipur", 492001),
    "DN": ("Main Road, Daman", "Daman", 396210),
    "DL": ("Connaught Place", "New Delhi", 110001),
    "GA": ("18th June Road", "Panaji", 403001),
    "GJ": ("Ashram Road", "Ahmedabad", 380009),
    "HR": ("Sector 14 Market", "Gurugram", 122001),
    "HP": ("Mall Road", "Shimla", 171001),
    "JK": ("Residency Road", "Srinagar", 190001),
    "JH": ("Main Road, Ranchi", "Ranchi", 834001),
    "KA": ("MG Road", "Bengaluru", 560001),
    "KL": ("MG Road, Ernakulam", "Kochi", 682016),
    "LA": ("Leh Main Market", "Leh", 194101),
    "LD": ("Beach Road", "Kavaratti", 682555),
    "MP": ("AB Road", "Indore", 452001),
    "MH": ("Bandra Kurla Complex", "Mumbai", 400051),
    "MN": ("Kangla Fort Road", "Imphal", 795001),
    "ML": ("Police Bazar", "Shillong", 793001),
    "MZ": ("Zarkawt Main Road", "Aizawl", 796001),
    "NL": ("Dimapur Main Road", "Kohima", 797001),
    "OD": ("Saheed Nagar", "Bhubaneswar", 751007),
    "PY": ("Goubert Avenue", "Puducherry", 605001),
    "PB": ("Sector 17 Market", "Ludhiana", 141001),
    "RJ": ("MI Road", "Jaipur", 302001),
    "SK": ("MG Marg", "Gangtok", 737101),
    "TN": ("Anna Salai", "Chennai", 600002),
    "TS": ("Banjara Hills", "Hyderabad", 500034),
    "TR": ("Akhaura Road", "Agartala", 799001),
    "UP": ("Hazratganj", "Lucknow", 226001),
    "UK": ("Rajpur Road", "Dehradun", 248001),
    "WB": ("Park Street", "Kolkata", 700016),
    "OT": ("Main Road", "Other Territory", 110001),
    "CI": ("Foreign Trade Centre", "Other Country", 999999),
}

ROOT = get_resource_root()
SAMPLE_MULTICHANNEL_PATH = (
    ROOT / "datasets" / "sample_multichannel" / "dec_2026_channels_bundle.json"
)


def _q(amount: Decimal) -> Decimal:
    if not amount.is_finite():
        raise ValueError(f"Non-finite monetary value: {amount}")
    try:
        return amount.quantize(PAISE, rounding=ROUND_HALF_UP)
    except InvalidOperation as exc:
        raise ValueError(f"Monetary value out of range: {amount}") from exc


def _to_nic_json_number(value: Decimal, *, places: Decimal = PAISE) -> Any:
    """Emit an unquoted JSON number for NIC payloads without float() or float literals."""
    q = value.quantize(places, rounding=ROUND_HALF_UP)
    if q == q.to_integral_value():
        return int(q)
    return json.loads(format(q.normalize(), "f"))


def _is_json_number(val: Any) -> bool:
    return isinstance(val, Real) and not isinstance(val, bool)


def _parse_return_period(return_period: str) -> tuple[bool, int, int]:
    cleaned = return_period.strip()
    if len(cleaned) != 6 or not (cleaned.isascii() and cleaned.isdigit()):
        return False, 0, 0
    mm = int(cleaned[:2])
    yyyy = int(cleaned[2:])
    if not (1 <= mm <= 12) or not (2017 <= yyyy <= 2100):
        return False, 0, 0
    if (yyyy, mm) < (2017, 7):
        return False, 0, 0
    return True, mm, yyyy


def _compute_next_month_day(mm: int, yyyy: int, day_of_month: int) -> date:
    if mm == 12:
        return date(yyyy + 1, 1, day_of_month)
    return date(yyyy, mm + 1, day_of_month)


def _allocate_pro_rata(total_amount: Decimal, weights: list[Decimal]) -> list[Decimal]:
    """Allocate exact paisa pro-rata using floor + largest remainder (zero paisa lost)."""
    if not weights:
        return []
    total_q = _q(total_amount)
    if total_q == ZERO:
        return [ZERO for _ in weights]
    sum_w = sum(weights, ZERO)
    if sum_w <= ZERO:
        raise ValueError("Pro-rata allocation weights must sum to > 0.")

    exact_shares = [total_q * (w / sum_w) for w in weights]
    floored = [share.quantize(PAISE, rounding=ROUND_DOWN) for share in exact_shares]
    remainders = [share - fl for share, fl in zip(exact_shares, floored, strict=True)]

    paise_diff = int(((total_q - sum(floored, ZERO)) * HUNDRED).to_integral_value())
    order = sorted(range(len(weights)), key=lambda i: remainders[i], reverse=True)
    for step in range(max(0, paise_diff)):
        idx = order[step % len(order)]
        floored[idx] = _q(floored[idx] + PAISE)
    return floored


def load_sample_multichannel_bundle() -> dict[str, Any]:
    """Load the Dec 2026 Amazon/Flipkart/Blinkit/Zepto, ISD GSTR-6 & E-Invoice sample bundle."""
    return json.loads(SAMPLE_MULTICHANNEL_PATH.read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# Pillar 1: Multi-Channel & Quick-Commerce Reconciler + Sec 52 0.5% TCS
# ---------------------------------------------------------------------------


def reconcile_multichannel_and_tcs(
    req: MultiChannelReconRequest,
) -> MultiChannelReconResult:
    """Reconcile marketplace + quick-commerce settlements, Sec 52 0.5% TCS & APOB warehouses."""
    exceptions: list[ReconciliationException] = []
    warnings: list[str] = []

    period_ok, _, _ = _parse_return_period(req.return_period)
    if not period_ok:
        exceptions.append(
            ReconciliationException(
                source="multichannel_engine",
                code="INVALID_RETURN_PERIOD",
                severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                bucket=TriageBucket.A,
                amount_diff=ZERO,
                narration=f"Return period '{req.return_period}' must be valid MMYYYY (e.g. '122026').",
            )
        )

    if req.aato_inr < ZERO:
        exceptions.append(
            ReconciliationException(
                source="multichannel_engine",
                code="INVALID_AATO",
                severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                bucket=TriageBucket.A,
                amount_diff=ZERO,
                narration="Annual aggregate turnover (AATO) must be >= Rs 0.00.",
            )
        )

    # Validate registered state GSTIN map cleanly
    reg_gstins: dict[str, str] = {}
    reg_pans: set[str] = set()
    for raw_state, raw_gstin in req.registered_state_gstins.items():
        st = normalize_state_code(raw_state)
        gstin_chk = validate_gstin(raw_gstin)
        if st not in VALID_STATE_CODES or not gstin_chk.valid or gstin_chk.state_code != st:
            exceptions.append(
                ReconciliationException(
                    source="multichannel_engine",
                    code="INVALID_REGISTERED_STATE_GSTIN",
                    severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                    bucket=TriageBucket.A,
                    amount_diff=ZERO,
                    narration=(
                        f"Registered GSTIN '{raw_gstin}' for state '{raw_state}' failed Mod-36 "
                        "or state-prefix validation."
                    ),
                )
            )
        else:
            reg_gstins[st] = gstin_chk.gstin
            reg_pans.add(gstin_chk.pan)

    if not req.lines:
        exceptions.append(
            ReconciliationException(
                source="multichannel_engine",
                code="EMPTY_CHANNEL_LINES",
                severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                bucket=TriageBucket.A,
                amount_diff=ZERO,
                narration="At least one marketplace or quick-commerce settlement line is required.",
            )
        )
        return MultiChannelReconResult(
            safe_end_state=SafeEndState.HARD_INTEGRITY_BLOCK,
            brand_name=req.brand_name.strip(),
            return_period=req.return_period,
            books_balanced=True,
            exceptions=tuple(exceptions),
            plain_english_summary=exceptions[0].narration,
        )

    einvoice_required = req.aato_inr > FIVE_CRORE_INR or req.ever_crossed_5cr_since_2017
    ledger = Ledger()
    seen_line_ids: set[str] = set()
    unregistered_states: list[str] = []
    line_results: list[ChannelLineAuditResult] = []

    total_gross = ZERO
    total_returns = ZERO
    net_sales_rev = ZERO
    stock_transfer_val = ZERO
    total_output_gst = ZERO
    total_stat_tcs = ZERO
    total_tcs_cgst = ZERO
    total_tcs_sgst = ZERO
    total_tcs_igst = ZERO
    total_rep_tcs = ZERO
    total_rep_tds_194o = ZERO
    total_comm_fee = ZERO
    total_comm_gst = ZERO
    total_short_receipt = ZERO
    total_net_payout = ZERO

    for line in req.lines:
        lid = line.line_id.strip()
        if lid in seen_line_ids:
            exceptions.append(
                ReconciliationException(
                    source="multichannel_engine",
                    code="DUPLICATE_CHANNEL_LINE_ID",
                    severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                    bucket=TriageBucket.A,
                    amount_diff=ZERO,
                    narration=f"Duplicate channel settlement line ID '{lid}' detected.",
                )
            )
            continue
        seen_line_ids.add(lid)

        disp_state = normalize_state_code(line.dispatch_warehouse_state)
        buyer_state = normalize_state_code(line.buyer_state)
        line_hard_block = False
        line_needs_review = False
        notes: list[str] = []

        if disp_state not in VALID_STATE_CODES or buyer_state not in VALID_STATE_CODES:
            line_hard_block = True
            exceptions.append(
                ReconciliationException(
                    source="multichannel_engine",
                    code="INVALID_CHANNEL_STATE_CODE",
                    severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                    bucket=TriageBucket.A,
                    amount_diff=ZERO,
                    narration=(
                        f"Line '{lid}' has invalid dispatch ({line.dispatch_warehouse_state}) "
                        f"or buyer state ({line.buyer_state})."
                    ),
                )
            )

        if (
            line.gross_taxable_value < ZERO
            or line.returns_taxable_value < ZERO
            or line.commission_fee < ZERO
            or line.commission_gst < ZERO
            or line.reported_tcs_deducted < ZERO
            or line.reported_tds_194o_deducted < ZERO
            or line.po_short_receipt_deduction < ZERO
        ):
            line_hard_block = True
            exceptions.append(
                ReconciliationException(
                    source="multichannel_engine",
                    code="NEGATIVE_CHANNEL_LINE_VALUE",
                    severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                    bucket=TriageBucket.A,
                    amount_diff=ZERO,
                    narration=f"Line '{lid}' contains negative gross sales, fee, or deduction values.",
                )
            )

        net_taxable = _q(line.gross_taxable_value - line.returns_taxable_value)
        if (net_taxable < ZERO and line.net_gst_amount > ZERO) or (
            net_taxable > ZERO and line.net_gst_amount < ZERO
        ):
            line_hard_block = True
            exceptions.append(
                ReconciliationException(
                    source="multichannel_engine",
                    code="INVALID_RETURN_TAX_SIGN",
                    severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                    bucket=TriageBucket.A,
                    amount_diff=line.net_gst_amount,
                    narration=(
                        f"Line '{lid}': Net taxable value (Rs {net_taxable}) and net GST "
                        f"(Rs {line.net_gst_amount}) have conflicting signs."
                    ),
                )
            )

        supply_type = (
            TaxSupplyType.INTRA_STATE if disp_state == buyer_state else TaxSupplyType.INTER_STATE
        )

        # Warehouse APOB registration check (only meaningful when brand provided state GSTIN registry)
        warehouse_registered = True
        if reg_gstins and disp_state in VALID_STATE_CODES and disp_state not in reg_gstins:
            warehouse_registered = False
            line_needs_review = True
            if disp_state not in unregistered_states:
                unregistered_states.append(disp_state)
            msg = (
                f"APOB Warehouse Alert ({lid}): Inventory shipped from '{disp_state}' warehouse "
                f"(Amazon FBA/Flipkart FBF), but '{disp_state}' has NO active GSTIN in your "
                "brand registry. Register an Additional Place of Business / GSTIN in that state."
            )
            warnings.append(msg)
            notes.append(msg)
            exceptions.append(
                ReconciliationException(
                    source="multichannel_engine",
                    code="UNREGISTERED_WAREHOUSE_STATE_APOB",
                    severity=SafeEndState.NEEDS_REVIEW,
                    bucket=TriageBucket.C,
                    amount_diff=_q(line.gross_taxable_value),
                    narration=msg,
                    metadata={"line_id": lid, "warehouse_state": disp_state},
                )
            )

        # Compute statutory TCS (0.5% strictly on ECO positive net taxable, 0% on B2B PO / stock transfer)
        stat_tcs_rate = ZERO
        stat_tcs = ZERO
        line_tcs_cgst = ZERO
        line_tcs_sgst = ZERO
        line_tcs_igst = ZERO

        if line.is_stock_transfer:
            # Schedule I Distinct Persons Warehouse Transfer
            if (
                line.net_gst_amount < ZERO
                or line.returns_taxable_value > ZERO
                or line.net_payout_received != ZERO
            ):
                line_hard_block = True
                exceptions.append(
                    ReconciliationException(
                        source="multichannel_engine",
                        code="INVALID_STOCK_TRANSFER_LINE",
                        severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                        bucket=TriageBucket.A,
                        amount_diff=line.net_payout_received,
                        narration=(
                            f"Stock Transfer '{lid}' cannot carry negative tax, sales returns, "
                            "or cash bank payouts."
                        ),
                    )
                )
            if not line.buyer_gstin.strip():
                line_hard_block = True
                exceptions.append(
                    ReconciliationException(
                        source="multichannel_engine",
                        code="INVALID_STOCK_TRANSFER_DEST_GSTIN",
                        severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                        bucket=TriageBucket.A,
                        amount_diff=ZERO,
                        narration=f"Stock Transfer '{lid}' requires the destination warehouse GSTIN.",
                    )
                )
            else:
                dest_chk = validate_gstin(line.buyer_gstin)
                if not dest_chk.valid or (
                    buyer_state in VALID_STATE_CODES and dest_chk.state_code != buyer_state
                ) or (reg_pans and dest_chk.pan not in reg_pans):
                    line_hard_block = True
                    exceptions.append(
                        ReconciliationException(
                            source="multichannel_engine",
                            code="INVALID_STOCK_TRANSFER_DEST_GSTIN",
                            severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                            bucket=TriageBucket.A,
                            amount_diff=ZERO,
                            narration=(
                                f"Stock Transfer '{lid}' destination GSTIN '{line.buyer_gstin}' must be "
                                f"valid for '{buyer_state}' under the same brand PAN."
                            ),
                        )
                    )
            if disp_state == buyer_state and line.net_gst_amount > ZERO:
                line_needs_review = True
                msg = (
                    f"Stock Transfer '{lid}' is within the same state ({disp_state}); "
                    "intra-state branch moves use a Delivery Challan without IGST."
                )
                warnings.append(msg)
                notes.append(msg)
                exceptions.append(
                    ReconciliationException(
                        source="multichannel_engine",
                        code="INTRA_STATE_STOCK_TRANSFER_NOT_TAXABLE",
                        severity=SafeEndState.NEEDS_REVIEW,
                        bucket=TriageBucket.C,
                        amount_diff=line.net_gst_amount,
                        narration=msg,
                    )
                )
            if line.reported_tcs_deducted > ZERO:
                line_needs_review = True
                msg = f"Stock Transfer '{lid}' incorrectly reports Sec 52 TCS Rs {line.reported_tcs_deducted}."
                warnings.append(msg)
                notes.append(msg)
                exceptions.append(
                    ReconciliationException(
                        source="multichannel_engine",
                        code="UNEXPECTED_TCS_ON_STOCK_TRANSFER",
                        severity=SafeEndState.NEEDS_REVIEW,
                        bucket=TriageBucket.C,
                        amount_diff=line.reported_tcs_deducted,
                        narration=msg,
                    )
                )
            if einvoice_required and not line.irn_generated:
                line_needs_review = True
                msg = (
                    f"Stock Transfer '{lid}' (AATO > Rs 5 Cr) requires a Schedule I E-Invoice IRN "
                    "under CGST Rule 48(4)."
                )
                warnings.append(msg)
                notes.append(msg)
                exceptions.append(
                    ReconciliationException(
                        source="multichannel_engine",
                        code="MISSING_EINVOICE_IRN_ON_STOCK_TRANSFER",
                        severity=SafeEndState.NEEDS_REVIEW,
                        bucket=TriageBucket.C,
                        amount_diff=line.gross_taxable_value,
                        narration=msg,
                    )
                )

            expected_net = ZERO
            payout_diff = ZERO
            if not line_hard_block and (
                line.gross_taxable_value > ZERO or line.net_gst_amount > ZERO
            ):
                st_lines: list[Posting] = []
                if line.gross_taxable_value > ZERO:
                    st_lines.append(
                        Posting(
                            account="Interstate_Stock_Transfer_In_Clearing",
                            dr=_q(line.gross_taxable_value),
                        )
                    )
                    st_lines.append(
                        Posting(
                            account="Interstate_Stock_Transfer_Out_Clearing",
                            cr=_q(line.gross_taxable_value),
                        )
                    )
                if line.net_gst_amount > ZERO:
                    st_lines.append(
                        Posting(
                            account="Input_GST_ITC_Stock_Transfer_IGST",
                            dr=_q(line.net_gst_amount),
                        )
                    )
                    st_lines.append(
                        Posting(
                            account="Output_IGST",
                            cr=_q(line.net_gst_amount),
                        )
                    )
                if st_lines:
                    ledger.post(
                        Voucher(
                            posting_date=req.recon_date,
                            purpose=f"Schedule I Warehouse Stock Transfer {lid} ({disp_state} -> {buyer_state})",
                            lines=tuple(st_lines),
                        )
                    )
                stock_transfer_val = _q(stock_transfer_val + line.gross_taxable_value)
                total_output_gst = _q(total_output_gst + line.net_gst_amount)
                notes.append(
                    "Schedule I inter-state stock transfer: excluded from P&L sales revenue; "
                    "IGST output equals destination warehouse IGST credit."
                )

        elif line.operating_model == ChannelOperatingModel.B2B_OUTRIGHT_PO:
            # Outright B2B PO sale to Quick-Commerce distributor (Blinkit / Zepto)
            dest_chk = validate_gstin(line.buyer_gstin)
            if not line.buyer_gstin.strip() or not dest_chk.valid:
                line_hard_block = True
                exceptions.append(
                    ReconciliationException(
                        source="multichannel_engine",
                        code="INVALID_OR_MISSING_B2B_BUYER_GSTIN",
                        severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                        bucket=TriageBucket.A,
                        amount_diff=ZERO,
                        narration=(
                            f"B2B PO '{lid}' ({line.channel.value}) requires a valid 15-char "
                            "distributor GSTIN (Blinkit/Zepto buying entity)."
                        ),
                    )
                )
            elif buyer_state in VALID_STATE_CODES and dest_chk.state_code != buyer_state:
                line_needs_review = True
                msg = (
                    f"B2B PO '{lid}' buyer GSTIN state ({dest_chk.state_code}) differs from "
                    f"delivery state ({buyer_state}). Confirm Place of Supply."
                )
                warnings.append(msg)
                notes.append(msg)
                exceptions.append(
                    ReconciliationException(
                        source="multichannel_engine",
                        code="B2B_PO_BUYER_STATE_MISMATCH",
                        severity=SafeEndState.NEEDS_REVIEW,
                        bucket=TriageBucket.C,
                        amount_diff=net_taxable,
                        narration=msg,
                    )
                )

            if line.reported_tcs_deducted > ZERO:
                line_needs_review = True
                msg = (
                    f"B2B PO '{lid}': Quick-Commerce outright B2B purchase invoices are NOT subject "
                    f"to Sec 52 TCS, yet Rs {line.reported_tcs_deducted} was deducted."
                )
                warnings.append(msg)
                notes.append(msg)
                exceptions.append(
                    ReconciliationException(
                        source="multichannel_engine",
                        code="UNEXPECTED_TCS_ON_B2B_PO",
                        severity=SafeEndState.NEEDS_REVIEW,
                        bucket=TriageBucket.C,
                        amount_diff=line.reported_tcs_deducted,
                        narration=msg,
                    )
                )

            if line.po_short_receipt_deduction > ZERO:
                line_needs_review = True
                msg = (
                    f"Quick-Commerce PO Short-Receipt ({lid}): Dark-store GRN deducted "
                    f"Rs {line.po_short_receipt_deduction}. Issue a Sec 34 Credit Note OR raise "
                    "a PoD dispute so GST output & receivable match."
                )
                warnings.append(msg)
                notes.append(msg)
                exceptions.append(
                    ReconciliationException(
                        source="multichannel_engine",
                        code="QCOMM_PO_SHORT_RECEIPT_DEDUCTION",
                        severity=SafeEndState.NEEDS_REVIEW,
                        bucket=TriageBucket.C,
                        amount_diff=line.po_short_receipt_deduction,
                        narration=msg,
                        metadata={"line_id": lid, "channel": line.channel.value},
                    )
                )

            if einvoice_required and not line.irn_generated:
                line_needs_review = True
                msg = (
                    f"B2B PO '{lid}' (AATO > Rs 5 Cr) is missing a mandatory E-Invoice IRN "
                    "(without an IRN, Blinkit/Zepto cannot claim ITC and may hold your payout)."
                )
                warnings.append(msg)
                notes.append(msg)
                exceptions.append(
                    ReconciliationException(
                        source="multichannel_engine",
                        code="MISSING_EINVOICE_IRN_ON_B2B",
                        severity=SafeEndState.NEEDS_REVIEW,
                        bucket=TriageBucket.C,
                        amount_diff=net_taxable,
                        narration=msg,
                    )
                )

        else:
            # ECO Marketplace (Amazon / Flipkart / Myntra / Meesho / Q-Comm Consignment)
            stat_tcs_rate = TCS_RATE_PCT
            if net_taxable > ZERO:
                if supply_type == TaxSupplyType.INTRA_STATE:
                    line_tcs_cgst = _q(net_taxable * TCS_RATE_INTRA_HALF)
                    line_tcs_sgst = line_tcs_cgst
                    stat_tcs = _q(line_tcs_cgst + line_tcs_sgst)
                else:
                    line_tcs_igst = _q(net_taxable * TCS_RATE_INTER)
                    stat_tcs = line_tcs_igst
            tcs_var = _q(line.reported_tcs_deducted - stat_tcs)
            if abs(tcs_var) > ONE:
                line_needs_review = True
                msg = (
                    f"Sec 52 TCS Mismatch ({lid} — {line.channel.value}): Marketplace deducted "
                    f"Rs {line.reported_tcs_deducted} TCS, whereas Notification 15/2024-CT "
                    f"(0.5% on net taxable Rs {net_taxable}) requires Rs {stat_tcs} "
                    f"(variance Rs {tcs_var}). Check for stale 1% TCS or missing sales returns deduction."
                )
                warnings.append(msg)
                notes.append(msg)
                exceptions.append(
                    ReconciliationException(
                        source="multichannel_engine",
                        code="ECO_TCS_RATE_OR_AMOUNT_MISMATCH",
                        severity=SafeEndState.NEEDS_REVIEW,
                        bucket=TriageBucket.C,
                        amount_diff=abs(tcs_var),
                        narration=msg,
                        metadata={"line_id": lid, "statutory_tcs": str(stat_tcs)},
                    )
                )

        # Payout math check & ledger posting for non-stock-transfer lines
        if not line.is_stock_transfer:
            expected_net = _q(
                net_taxable
                + line.net_gst_amount
                - line.commission_fee
                - line.commission_gst
                - line.reported_tcs_deducted
                - line.reported_tds_194o_deducted
                - line.po_short_receipt_deduction
            )
            payout_diff = _q(expected_net - line.net_payout_received)
            if payout_diff < Decimal("-1.00"):
                line_hard_block = True
                exceptions.append(
                    ReconciliationException(
                        source="multichannel_engine",
                        code="CHANNEL_SETTLEMENT_OVERPAY_OR_MATH_ERROR",
                        severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                        bucket=TriageBucket.A,
                        amount_diff=abs(payout_diff),
                        narration=(
                            f"Settlement Math Block ({lid}): Payout received (Rs {line.net_payout_received}) "
                            f"exceeds expected net (Rs {expected_net}) by Rs {abs(payout_diff)}."
                        ),
                    )
                )
            elif payout_diff > ONE:
                line_needs_review = True
                msg = (
                    f"Channel Payout Shortfall ({lid}): Expected Rs {expected_net}, bank settled "
                    f"Rs {line.net_payout_received} — Rs {payout_diff} held in receivable clearing."
                )
                warnings.append(msg)
                notes.append(msg)
                exceptions.append(
                    ReconciliationException(
                        source="multichannel_engine",
                        code="CHANNEL_PAYOUT_SHORTFALL",
                        severity=SafeEndState.NEEDS_REVIEW,
                        bucket=TriageBucket.C,
                        amount_diff=payout_diff,
                        narration=msg,
                    )
                )

            if not line_hard_block:
                v_lines: list[Posting] = []
                # Credit side: Gross sales & output GST (and DR sales returns if separate)
                if line.gross_taxable_value > ZERO:
                    v_lines.append(
                        Posting(account="Sales_Revenue", cr=_q(line.gross_taxable_value))
                    )
                if line.returns_taxable_value > ZERO:
                    v_lines.append(
                        Posting(
                            account="Sales_Returns_RTO", dr=_q(line.returns_taxable_value)
                        )
                    )
                gst_amt = _q(line.net_gst_amount)
                if gst_amt > ZERO:
                    if supply_type == TaxSupplyType.INTRA_STATE:
                        cg = _q(gst_amt / TWO)
                        sg = _q(gst_amt - cg)
                        if cg > ZERO:
                            v_lines.append(Posting(account="Output_CGST", cr=cg))
                        if sg > ZERO:
                            v_lines.append(Posting(account="Output_SGST", cr=sg))
                    else:
                        v_lines.append(Posting(account="Output_IGST", cr=gst_amt))
                elif gst_amt < ZERO:
                    abs_gst = abs(gst_amt)
                    if supply_type == TaxSupplyType.INTRA_STATE:
                        cg = _q(abs_gst / TWO)
                        sg = _q(abs_gst - cg)
                        if cg > ZERO:
                            v_lines.append(Posting(account="Output_CGST", dr=cg))
                        if sg > ZERO:
                            v_lines.append(Posting(account="Output_SGST", dr=sg))
                    else:
                        v_lines.append(Posting(account="Output_IGST", dr=abs_gst))

                # Debit side: Cash received, fees, fee ITC, TCS credit asset, Q-Comm short receipt
                if line.net_payout_received > ZERO:
                    v_lines.append(
                        Posting(account="Bank_Account", dr=_q(line.net_payout_received))
                    )
                elif line.net_payout_received < ZERO:
                    v_lines.append(
                        Posting(
                            account="Bank_Account", cr=_q(abs(line.net_payout_received))
                        )
                    )
                if line.commission_fee > ZERO:
                    v_lines.append(
                        Posting(
                            account="Marketing_Marketplace_Commission_Expense",
                            dr=_q(line.commission_fee),
                        )
                    )
                if line.commission_gst > ZERO:
                    v_lines.append(
                        Posting(
                            account="Input_GST_ITC_Services", dr=_q(line.commission_gst)
                        )
                    )
                if line.reported_tcs_deducted > ZERO:
                    v_lines.append(
                        Posting(
                            account="TCS_Electronic_Cash_Ledger_Asset",
                            dr=_q(line.reported_tcs_deducted),
                        )
                    )
                if line.reported_tds_194o_deducted > ZERO:
                    v_lines.append(
                        Posting(
                            account="TDS_194O_Receivable_Asset",
                            dr=_q(line.reported_tds_194o_deducted),
                        )
                    )
                    total_rep_tds_194o = _q(
                        total_rep_tds_194o + line.reported_tds_194o_deducted
                    )
                if line.po_short_receipt_deduction > ZERO:
                    v_lines.append(
                        Posting(
                            account="QuickCommerce_PO_Short_Receipt_Receivable",
                            dr=_q(line.po_short_receipt_deduction),
                        )
                    )
                if payout_diff > ONE:
                    v_lines.append(
                        Posting(
                            account="Marketplace_Payout_Receivable_Clearing", dr=payout_diff
                        )
                    )
                elif ZERO < payout_diff <= ONE:
                    v_lines.append(Posting(account="Rounding_Off", dr=payout_diff))
                elif payout_diff < ZERO:
                    v_lines.append(Posting(account="Rounding_Off", cr=abs(payout_diff)))

                if v_lines:
                    ledger.post(
                        Voucher(
                            posting_date=req.recon_date,
                            purpose=f"Multi-Channel Settlement {lid} ({line.channel.value})",
                            lines=tuple(v_lines),
                        )
                    )

                total_gross = _q(total_gross + line.gross_taxable_value)
                total_returns = _q(total_returns + line.returns_taxable_value)
                net_sales_rev = _q(net_sales_rev + net_taxable)
                total_output_gst = _q(total_output_gst + line.net_gst_amount)
                total_comm_fee = _q(total_comm_fee + line.commission_fee)
                total_comm_gst = _q(total_comm_gst + line.commission_gst)
                total_short_receipt = _q(total_short_receipt + line.po_short_receipt_deduction)
                total_net_payout = _q(total_net_payout + line.net_payout_received)

        if not line_hard_block:
            total_stat_tcs = _q(total_stat_tcs + stat_tcs)
            total_tcs_cgst = _q(total_tcs_cgst + line_tcs_cgst)
            total_tcs_sgst = _q(total_tcs_sgst + line_tcs_sgst)
            total_tcs_igst = _q(total_tcs_igst + line_tcs_igst)
            total_rep_tcs = _q(total_rep_tcs + line.reported_tcs_deducted)

        l_state = (
            SafeEndState.HARD_INTEGRITY_BLOCK
            if line_hard_block
            else SafeEndState.NEEDS_REVIEW
            if line_needs_review
            else SafeEndState.AUTO_VERIFIED
        )
        if not notes:
            notes.append("Clean settlement, Sec 52 TCS & GST rules matched.")

        line_results.append(
            ChannelLineAuditResult(
                line_id=lid,
                channel=line.channel,
                operating_model=line.operating_model,
                is_stock_transfer=line.is_stock_transfer,
                dispatch_warehouse_state=disp_state,
                buyer_state=buyer_state,
                warehouse_gstin_registered=warehouse_registered,
                supply_type=supply_type,
                net_taxable_value=net_taxable,
                net_gst_amount=_q(line.net_gst_amount),
                statutory_tcs_rate_pct=stat_tcs_rate,
                statutory_tcs_amount=stat_tcs,
                reported_tcs_deducted=_q(line.reported_tcs_deducted),
                tcs_variance=_q(line.reported_tcs_deducted - stat_tcs),
                po_short_receipt_deduction=_q(line.po_short_receipt_deduction),
                expected_net_payout=expected_net,
                net_payout_received=_q(line.net_payout_received),
                payout_diff=payout_diff,
                line_state=l_state,
                plain_english_note=" ".join(notes),
            )
        )

    tb = ledger.trial_balance()
    sum_dr = sum((p.dr for p in tb), ZERO)
    sum_cr = sum((p.cr for p in tb), ZERO)
    books_balanced = sum_dr == sum_cr

    has_hard = any(ex.severity == SafeEndState.HARD_INTEGRITY_BLOCK for ex in exceptions)
    has_review = any(ex.severity == SafeEndState.NEEDS_REVIEW for ex in exceptions)
    final_state = (
        SafeEndState.HARD_INTEGRITY_BLOCK
        if has_hard or not books_balanced
        else SafeEndState.NEEDS_REVIEW
        if has_review
        else SafeEndState.AUTO_VERIFIED
    )
    tcs_variance = _q(total_rep_tcs - total_stat_tcs)

    if final_state == SafeEndState.AUTO_VERIFIED:
        summary = (
            f"All {len(line_results)} marketplace & quick-commerce lines verified: Rs {net_sales_rev} "
            f"net sales (stock transfers Rs {stock_transfer_val} kept separate), Rs {total_stat_tcs} "
            "exact 0.5% Sec 52 TCS, zero missing APOB GSTINs, and Debit == Credit books balanced."
        )
    elif final_state == SafeEndState.HARD_INTEGRITY_BLOCK:
        summary = exceptions[0].narration if exceptions else "Multi-channel integrity block."
    else:
        summary = (
            f"Reviewed {len(line_results)} multi-channel lines: Rs {net_sales_rev} net sales, "
            f"Rs {stock_transfer_val} stock transfers excluded from P&L, and {len(exceptions)} trap(s) "
            "flagged for review (TCS mismatch / Blinkit short-receipt / unregistered APOB warehouse)."
        )

    return MultiChannelReconResult(
        safe_end_state=final_state,
        brand_name=req.brand_name.strip(),
        return_period=req.return_period,
        lines_processed=len(line_results),
        total_gross_sales_inr=total_gross,
        total_returns_inr=total_returns,
        net_sales_revenue_inr=net_sales_rev,
        stock_transfer_value_inr=stock_transfer_val,
        total_output_gst_inr=total_output_gst,
        total_statutory_tcs_inr=total_stat_tcs,
        tcs_cgst_inr=total_tcs_cgst,
        tcs_sgst_inr=total_tcs_sgst,
        tcs_igst_inr=total_tcs_igst,
        total_reported_tcs_inr=total_rep_tcs,
        total_reported_tds_194o_inr=total_rep_tds_194o,
        tcs_variance_inr=tcs_variance,
        total_commission_expense_inr=total_comm_fee,
        total_commission_gst_itc_inr=total_comm_gst,
        total_po_short_receipt_inr=total_short_receipt,
        total_net_payout_received_inr=total_net_payout,
        unregistered_warehouse_states=tuple(unregistered_states),
        vouchers_posted=len(ledger.vouchers),
        books_balanced=books_balanced,
        line_results=tuple(line_results),
        trial_balance=tb,
        warnings=tuple(warnings),
        exceptions=tuple(exceptions),
        plain_english_summary=summary,
    )


_STATE_TO_GST_PREFIX: dict[str, str] = {
    code: prefix for prefix, (code, _name) in GST_STATE_PREFIX_MAP.items()
}


def build_marketplace_outward_supply_lines(
    lines: Sequence[MultiChannelOrderLine],
    *,
    return_period: str,
    recon_date: date,
) -> list[GSPOutwardSupplyLine]:
    """Generate legal GSTR-1 outward supply lines from reconciled marketplace buckets."""
    outward: list[GSPOutwardSupplyLine] = []
    output_idx = 0
    for line in lines:
        net_taxable = _q(line.gross_taxable_value - line.returns_taxable_value)
        if net_taxable <= ZERO:
            continue
        net_gst = _q(line.net_gst_amount)
        raw_pct = _q((net_gst * HUNDRED) / net_taxable)
        chosen_slab: Decimal | None = None
        best_diff: Decimal | None = None
        for slab in sorted(VALID_GST_RATE_SLABS):
            diff = abs(raw_pct - slab)
            if best_diff is None or diff < best_diff:
                best_diff = diff
                chosen_slab = slab
        if chosen_slab is None or best_diff is None or best_diff > Decimal("0.25"):
            continue
        output_idx += 1
        disp_state = normalize_state_code(line.dispatch_warehouse_state)
        buyer_state = normalize_state_code(line.buyer_state)
        intra = disp_state == buyer_state
        cgst = ZERO
        sgst = ZERO
        igst = ZERO
        if intra:
            cgst = _q(net_gst / TWO)
            sgst = cgst
            if _q(cgst + sgst) > net_gst and cgst >= PAISE:
                cgst = _q(cgst - PAISE)
                sgst = cgst
        else:
            igst = net_gst
        channel_code = {
            "amazon_in": "AMZ",
            "flipkart": "FLK",
        }.get(line.channel.value, line.channel.value[:3].upper() or "MKT")
        doc_no = f"{channel_code}-{return_period}-{output_idx:02d}"[:16]
        recipient_gstin = line.buyer_gstin.strip().upper()
        outward.append(
            GSPOutwardSupplyLine(
                doc_no=doc_no,
                invoice_number=doc_no,
                doc_date=recon_date,
                supply_kind="b2b" if recipient_gstin else "b2c",
                recipient_gstin=recipient_gstin,
                place_of_supply=_STATE_TO_GST_PREFIX.get(buyer_state, "27"),
                hsn_code="",
                uqc="PCS",
                quantity=ONE,
                taxable_value=net_taxable,
                cgst=cgst,
                sgst=sgst,
                igst=igst,
                cess=ZERO,
                reverse_charge=False,
                inv_typ="R",
                orig_doc_no="",
                cdnur_typ="",
                gst_rate_pct=_q(chosen_slab),
            )
        )
    return outward


# ---------------------------------------------------------------------------
# Pillar 2: Mandatory April 1, 2025 ISD (Form GSTR-6) Pro-Rata Engine
# ---------------------------------------------------------------------------


def compute_isd_gstr6_distribution(req: ISDGstr6Request) -> ISDGstr6Result:
    """Compute CGST Sec 20 & Rule 39(1) pro-rata ISD GSTR-6 ITC distribution across state GSTINs."""
    exceptions: list[ReconciliationException] = []
    warnings: list[str] = []

    period_ok, mm, yyyy = _parse_return_period(req.return_period)
    due_dt = _compute_next_month_day(mm, yyyy, 13) if period_ok else None
    if not period_ok:
        exceptions.append(
            ReconciliationException(
                source="isd_gstr6_engine",
                code="INVALID_RETURN_PERIOD",
                severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                bucket=TriageBucket.A,
                amount_diff=ZERO,
                narration=f"ISD return period '{req.return_period}' must be valid MMYYYY.",
            )
        )

    isd_chk = validate_gstin(req.isd_gstin)
    isd_state = isd_chk.state_code if isd_chk.valid else ""
    if not isd_chk.valid:
        exceptions.append(
            ReconciliationException(
                source="isd_gstr6_engine",
                code="INVALID_ISD_GSTIN",
                severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                bucket=TriageBucket.A,
                amount_diff=ZERO,
                narration=f"ISD GSTIN '{req.isd_gstin}' failed validation: {isd_chk.error}",
            )
        )

    if not req.recipient_branches:
        exceptions.append(
            ReconciliationException(
                source="isd_gstr6_engine",
                code="EMPTY_ISD_BRANCHES",
                severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                bucket=TriageBucket.A,
                amount_diff=ZERO,
                narration="At least one recipient state GSTIN is required for ISD distribution.",
            )
        )

    if not req.service_bills:
        exceptions.append(
            ReconciliationException(
                source="isd_gstr6_engine",
                code="EMPTY_ISD_BILLS",
                severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                bucket=TriageBucket.A,
                amount_diff=ZERO,
                narration="At least one common service input bill is required for ISD Form GSTR-6.",
            )
        )

    # Validate branches
    branch_map: dict[str, tuple[str, Decimal]] = {}
    branch_order: list[str] = []
    for br in req.recipient_branches:
        st = normalize_state_code(br.state_code)
        b_chk = validate_gstin(br.gstin)
        if not b_chk.valid or st not in VALID_STATE_CODES or b_chk.state_code != st:
            exceptions.append(
                ReconciliationException(
                    source="isd_gstr6_engine",
                    code="INVALID_BRANCH_GSTIN",
                    severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                    bucket=TriageBucket.A,
                    amount_diff=ZERO,
                    narration=f"Recipient branch '{br.gstin}' is invalid or mismatches state '{br.state_code}'.",
                )
            )
            continue
        if isd_chk.valid and b_chk.pan != isd_chk.pan:
            exceptions.append(
                ReconciliationException(
                    source="isd_gstr6_engine",
                    code="ISD_PAN_MISMATCH",
                    severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                    bucket=TriageBucket.A,
                    amount_diff=ZERO,
                    narration=(
                        f"Branch GSTIN '{b_chk.gstin}' (PAN {b_chk.pan}) does not match ISD GSTIN "
                        f"PAN {isd_chk.pan}."
                    ),
                )
            )
            continue
        if isd_chk.valid and b_chk.gstin == isd_chk.gstin:
            exceptions.append(
                ReconciliationException(
                    source="isd_gstr6_engine",
                    code="ISD_GSTIN_SAME_AS_REGULAR_BRANCH",
                    severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                    bucket=TriageBucket.A,
                    amount_diff=ZERO,
                    narration=(
                        f"Sec 24(viii) requires a SEPARATE ISD GSTIN; '{isd_chk.gstin}' cannot be the "
                        "same as a regular operating state GSTIN."
                    ),
                )
            )
            continue
        if b_chk.gstin in branch_map:
            exceptions.append(
                ReconciliationException(
                    source="isd_gstr6_engine",
                    code="DUPLICATE_BRANCH_GSTIN",
                    severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                    bucket=TriageBucket.A,
                    amount_diff=ZERO,
                    narration=f"Duplicate recipient branch GSTIN '{b_chk.gstin}'.",
                )
            )
            continue
        if br.prior_fy_turnover_inr < ZERO:
            exceptions.append(
                ReconciliationException(
                    source="isd_gstr6_engine",
                    code="NEGATIVE_BRANCH_TURNOVER",
                    severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                    bucket=TriageBucket.A,
                    amount_diff=ZERO,
                    narration=f"Branch '{b_chk.gstin}' prior-FY turnover cannot be negative.",
                )
            )
            continue
        branch_map[b_chk.gstin] = (st, _q(br.prior_fy_turnover_inr))
        branch_order.append(b_chk.gstin)

    # Validate service bills
    seen_bills: set[str] = set()
    has_common_third_party = False
    for bill in req.service_bills:
        bid = bill.bill_id.strip()
        if bid in seen_bills:
            exceptions.append(
                ReconciliationException(
                    source="isd_gstr6_engine",
                    code="DUPLICATE_ISD_BILL_ID",
                    severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                    bucket=TriageBucket.A,
                    amount_diff=ZERO,
                    narration=f"Duplicate ISD service bill ID '{bid}'.",
                )
            )
            continue
        seen_bills.add(bid)
        if bill.igst < ZERO or bill.cgst < ZERO or bill.sgst < ZERO:
            exceptions.append(
                ReconciliationException(
                    source="isd_gstr6_engine",
                    code="NEGATIVE_ISD_TAX_AMOUNT",
                    severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                    bucket=TriageBucket.A,
                    amount_diff=ZERO,
                    narration=f"ISD bill '{bid}' has negative IGST/CGST/SGST.",
                )
            )
            continue
        if bill.igst > ZERO and (bill.cgst > ZERO or bill.sgst > ZERO):
            exceptions.append(
                ReconciliationException(
                    source="isd_gstr6_engine",
                    code="MIXED_IGST_AND_CGST_BILL",
                    severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                    bucket=TriageBucket.A,
                    amount_diff=ZERO,
                    narration=f"ISD bill '{bid}' cannot contain both IGST and CGST/SGST.",
                )
            )
        if abs(bill.cgst - bill.sgst) > PAISE:
            exceptions.append(
                ReconciliationException(
                    source="isd_gstr6_engine",
                    code="ISD_CGST_SGST_MISMATCH",
                    severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                    bucket=TriageBucket.A,
                    amount_diff=abs(bill.cgst - bill.sgst),
                    narration=f"ISD bill '{bid}': CGST (Rs {bill.cgst}) must equal SGST (Rs {bill.sgst}).",
                )
            )
        attr = bill.attributable_branch_gstin.strip().upper()
        if attr and attr not in branch_map:
            exceptions.append(
                ReconciliationException(
                    source="isd_gstr6_engine",
                    code="UNKNOWN_ATTRIBUTABLE_BRANCH_GSTIN",
                    severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                    bucket=TriageBucket.A,
                    amount_diff=ZERO,
                    narration=f"ISD bill '{bid}' targets unknown branch GSTIN '{attr}'.",
                )
            )
        if bill.is_third_party_common_service and not attr:
            has_common_third_party = True

    # April 1, 2025 Finance Act Mandatory ISD check (either period >= 04/2025 OR as_of_date >= 2025-04-01)
    isd_mandatory_active = (
        req.as_of_date >= MANDATORY_ISD_START_DATE
        or (period_ok and (yyyy, mm) >= (2025, 4))
    )
    if (
        isd_mandatory_active
        and req.attempted_method == ISDDistributionMethod.REGULAR_CROSS_CHARGE_INVOICE
        and len(branch_order) >= 2
        and has_common_third_party
    ):
        exceptions.append(
            ReconciliationException(
                source="isd_gstr6_engine",
                code="ILLEGAL_THIRD_PARTY_CROSS_CHARGE",
                severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                bucket=TriageBucket.A,
                amount_diff=ZERO,
                narration=(
                    "Blocked under Finance Act 2024 (Mandatory ISD effective April 1, 2025): "
                    "Multi-GSTIN brands MUST distribute common 3rd-party input service ITC "
                    "(Meta ads, agencies, SaaS) via a separate ISD registration & Form GSTR-6 — "
                    "regular cross-charge invoices are illegal for 3rd-party common services."
                ),
            )
        )

    total_turnover = sum((branch_map[g][1] for g in branch_order), ZERO)
    needs_pro_rata = any(
        not b.attributable_branch_gstin.strip() for b in req.service_bills
    )
    if branch_order and needs_pro_rata and total_turnover <= ZERO:
        exceptions.append(
            ReconciliationException(
                source="isd_gstr6_engine",
                code="ZERO_TOTAL_TURNOVER_FOR_ISD_RATIO",
                severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                bucket=TriageBucket.A,
                amount_diff=ZERO,
                narration=(
                    "Total prior-FY turnover across branches must be > Rs 0.00 to compute "
                    "Rule 39(1) pro-rata ISD distribution ratios."
                ),
            )
        )

    if any(ex.severity == SafeEndState.HARD_INTEGRITY_BLOCK for ex in exceptions):
        return ISDGstr6Result(
            safe_end_state=SafeEndState.HARD_INTEGRITY_BLOCK,
            brand_name=req.brand_name.strip(),
            isd_gstin=req.isd_gstin.strip().upper(),
            isd_state=isd_state,
            return_period=req.return_period,
            gstr6_due_date=due_dt,
            attempted_method=req.attempted_method,
            allocation_balanced=True,
            exceptions=tuple(exceptions),
            plain_english_summary=exceptions[0].narration,
        )

    # Accumulate Rule 39(1) converted distributions per branch
    acc: dict[str, dict[str, Decimal]] = {
        gstin: {
            "el_igst": ZERO,
            "el_cgst": ZERO,
            "el_sgst": ZERO,
            "in_igst": ZERO,
            "in_cgst": ZERO,
            "in_sgst": ZERO,
        }
        for gstin in branch_order
    }
    weights_all = [branch_map[g][1] for g in branch_order]
    total_el_input = ZERO
    total_in_input = ZERO

    for bill in req.service_bills:
        b_igst = _q(bill.igst)
        b_cgst = _q(bill.cgst)
        b_sgst = _q(bill.sgst)
        bill_total = _q(b_igst + b_cgst + b_sgst)
        if bill.sec_17_5_ineligible:
            total_in_input = _q(total_in_input + bill_total)
            prefix = "in"
        else:
            total_el_input = _q(total_el_input + bill_total)
            prefix = "el"

        attr = bill.attributable_branch_gstin.strip().upper()
        if attr:
            targets = [attr]
            t_weights = [ONE]
        else:
            targets = branch_order
            t_weights = weights_all

        igst_shares = _allocate_pro_rata(b_igst, t_weights)
        cgst_shares = _allocate_pro_rata(b_cgst, t_weights)
        sgst_shares = _allocate_pro_rata(b_sgst, t_weights)

        for idx, g in enumerate(targets):
            b_state = branch_map[g][0]
            # Rule 39(1)(e): Input IGST always remains IGST for every recipient branch
            acc[g][f"{prefix}_igst"] = _q(acc[g][f"{prefix}_igst"] + igst_shares[idx])
            # Rule 39(1)(f): Input CGST/SGST -> CGST/SGST if same state as ISD, else IGST
            if b_state == isd_state:
                acc[g][f"{prefix}_cgst"] = _q(acc[g][f"{prefix}_cgst"] + cgst_shares[idx])
                acc[g][f"{prefix}_sgst"] = _q(acc[g][f"{prefix}_sgst"] + sgst_shares[idx])
            else:
                acc[g][f"{prefix}_igst"] = _q(
                    acc[g][f"{prefix}_igst"] + cgst_shares[idx] + sgst_shares[idx]
                )

    allocations: list[ISDBranchAllocation] = []
    dist_el_total = ZERO
    dist_in_total = ZERO

    for g in branch_order:
        b_state, b_turn = branch_map[g]
        share_pct = (
            _q((b_turn / total_turnover) * HUNDRED) if total_turnover > ZERO else ZERO
        )
        d = acc[g]
        el_tot = _q(d["el_igst"] + d["el_cgst"] + d["el_sgst"])
        in_tot = _q(d["in_igst"] + d["in_cgst"] + d["in_sgst"])
        dist_el_total = _q(dist_el_total + el_tot)
        dist_in_total = _q(dist_in_total + in_tot)
        allocations.append(
            ISDBranchAllocation(
                state_code=b_state,
                gstin=g,
                prior_fy_turnover_inr=b_turn,
                turnover_share_pct=share_pct,
                eligible_igst=d["el_igst"],
                eligible_cgst=d["el_cgst"],
                eligible_sgst=d["el_sgst"],
                eligible_total=el_tot,
                ineligible_igst=d["in_igst"],
                ineligible_cgst=d["in_cgst"],
                ineligible_sgst=d["in_sgst"],
                ineligible_total=in_tot,
            )
        )

    balanced = dist_el_total == total_el_input and dist_in_total == total_in_input
    if total_in_input > ZERO:
        warnings.append(
            f"Sec 17(5) Blocked Credit Rs {total_in_input} isolated cleanly in Ineligible ITC "
            "column of Form GSTR-6 so branch GSTINs never claim food/blocked credits by mistake."
        )

    due_lbl = due_dt.strftime("%d %b %Y") if due_dt else "13th of next month"
    summary = (
        f"Form GSTR-6 ready (Due {due_lbl}): Distributed Rs {dist_el_total} eligible ITC and "
        f"Rs {dist_in_total} Sec 17(5) ineligible ITC across {len(allocations)} state GSTINs "
        "with exact Rule 39(1) tax-head conversion and zero paisa loss."
    )

    return ISDGstr6Result(
        safe_end_state=SafeEndState.AUTO_VERIFIED if balanced else SafeEndState.HARD_INTEGRITY_BLOCK,
        brand_name=req.brand_name.strip(),
        isd_gstin=isd_chk.gstin,
        isd_state=isd_state,
        return_period=req.return_period,
        gstr6_due_date=due_dt,
        attempted_method=req.attempted_method,
        total_eligible_input_itc=total_el_input,
        total_ineligible_input_itc=total_in_input,
        total_distributed_eligible_itc=dist_el_total,
        total_distributed_ineligible_itc=dist_in_total,
        allocation_balanced=balanced,
        branch_allocations=tuple(allocations),
        warnings=tuple(warnings),
        exceptions=tuple(exceptions),
        plain_english_summary=summary,
    )


# ---------------------------------------------------------------------------
# Pillar 3: E-Invoicing IRN Pre-Flight & 30-Day IRP Window Guard
# ---------------------------------------------------------------------------


def validate_nic_einvoice_v1_1_payload(payload: dict[str, Any]) -> list[str]:
    """Validate an unsigned NIC IRP Schema v1.1 payload (pre-flight, exact Decimal checks)."""
    errors: list[str] = []
    if not isinstance(payload, dict):
        return ["NIC payload must be a JSON object."]

    if "Irn" in payload:
        errors.append("Top-level 'Irn' is forbidden in an unsigned NIC pre-flight payload.")
    if payload.get("Version") != "1.1":
        errors.append("Version must be '1.1'.")

    for key in ("TranDtls", "DocDtls", "SellerDtls", "BuyerDtls", "ItemList", "ValDtls"):
        if key not in payload:
            errors.append(f"Missing mandatory top-level key '{key}'.")

    def _require_numeric(obj: dict[str, Any], key: str, path: str) -> Decimal | None:
        if key not in obj:
            errors.append(f"{path}.{key} is missing.")
            return None
        val = obj[key]
        if not _is_json_number(val):
            errors.append(
                f"{path}.{key} must be an unquoted JSON number, got {type(val).__name__}."
            )
            return None
        dec = Decimal(str(val))
        if not dec.is_finite():
            errors.append(f"{path}.{key} must be finite.")
            return None
        return dec

    tran = payload.get("TranDtls")
    if not isinstance(tran, dict):
        errors.append("TranDtls must be an object.")
    else:
        if tran.get("TaxSch") != "GST":
            errors.append("TranDtls.TaxSch must be 'GST'.")
        if tran.get("SupTyp") not in NIC_ALLOWED_SUP_TYP:
            errors.append(
                f"TranDtls.SupTyp must be one of {sorted(NIC_ALLOWED_SUP_TYP)}, "
                f"got {tran.get('SupTyp')!r}."
            )
        if tran.get("RegRev") not in {"Y", "N"}:
            errors.append("TranDtls.RegRev must be 'Y' or 'N'.")
        if tran.get("IgstOnIntra") not in {"Y", "N"}:
            errors.append("TranDtls.IgstOnIntra must be 'Y' or 'N'.")

    doc = payload.get("DocDtls")
    if not isinstance(doc, dict):
        errors.append("DocDtls must be an object.")
    else:
        for key in ("Typ", "No", "Dt"):
            val = doc.get(key)
            if not isinstance(val, str) or not val.strip():
                errors.append(f"DocDtls.{key} must be a non-empty string.")
        if isinstance(doc.get("Typ"), str) and doc["Typ"] not in {"INV", "CRN", "DBN"}:
            errors.append("DocDtls.Typ must be one of INV, CRN, DBN.")
        if isinstance(doc.get("No"), str) and not NIC_DOC_NO_RE.match(doc["No"]):
            errors.append("DocDtls.No breaks NIC document-number rules.")
        if isinstance(doc.get("Dt"), str):
            match = re.fullmatch(r"(\d{2})/(\d{2})/(\d{4})", doc["Dt"])
            if not match:
                errors.append("DocDtls.Dt must be DD/MM/YYYY.")
            else:
                try:
                    date(int(match.group(3)), int(match.group(2)), int(match.group(1)))
                except ValueError:
                    errors.append("DocDtls.Dt is not a valid calendar date.")

    party_requirements: tuple[tuple[str, tuple[str, ...], tuple[str, ...]], ...] = (
        (
            "SellerDtls",
            ("Gstin", "LglNm", "Addr1", "Loc", "Pin", "Stcd"),
            ("Gstin", "LglNm", "Addr1", "Loc", "Stcd"),
        ),
        (
            "BuyerDtls",
            ("Gstin", "LglNm", "Addr1", "Loc", "Pin", "Pos", "Stcd"),
            ("Gstin", "LglNm", "Addr1", "Loc", "Pos", "Stcd"),
        ),
    )
    for party_name, required_keys, string_keys in party_requirements:
        dtls = payload.get(party_name)
        if not isinstance(dtls, dict):
            errors.append(f"{party_name} must be an object.")
            continue
        for key in required_keys:
            if key not in dtls:
                errors.append(f"{party_name}.{key} is required.")
        for key in string_keys:
            val = dtls.get(key)
            if not isinstance(val, str) or not val.strip():
                errors.append(f"{party_name}.{key} must be a non-empty string.")
        lgl_nm = dtls.get("LglNm")
        if isinstance(lgl_nm, str) and len(lgl_nm.strip()) < 3:
            errors.append(f"{party_name}.LglNm must be at least 3 characters.")
        loc = dtls.get("Loc")
        if isinstance(loc, str) and 0 < len(loc.strip()) < 3:
            errors.append(f"{party_name}.Loc must be at least 3 characters.")
        for opt in ("TrdNm", "Addr2"):
            if opt in dtls and not isinstance(dtls[opt], str):
                errors.append(f"{party_name}.{opt} must be a string.")
        pin = dtls.get("Pin")
        if not (isinstance(pin, int) and not isinstance(pin, bool)):
            errors.append(f"{party_name}.Pin must be an integer (not string/float/bool).")
        elif not (100000 <= pin <= 999999):
            errors.append(f"{party_name}.Pin must be a 6-digit PIN in 100000..999999.")
        elif pin == 999999:
            if party_name == "SellerDtls":
                errors.append("SellerDtls.Pin must be a real Indian PIN, not 999999.")
            else:
                tran_obj = payload.get("TranDtls")
                sup_typ_val = (
                    tran_obj.get("SupTyp") if isinstance(tran_obj, dict) else None
                )
                if sup_typ_val not in {"EXPWP", "EXPWOP", "DEXP"}:
                    errors.append(
                        "BuyerDtls.Pin must be a real Indian PIN for domestic invoices "
                        "(not 999999)."
                    )
        gstin = dtls.get("Gstin")
        stcd = dtls.get("Stcd")
        if isinstance(gstin, str):
            if party_name == "SellerDtls":
                if not validate_gstin(gstin).valid:
                    errors.append("SellerDtls.Gstin must be a valid 15-char GSTIN.")
                elif isinstance(stcd, str) and stcd.strip() != gstin.strip()[:2]:
                    errors.append(
                        "SellerDtls.Stcd must match the first 2 digits of SellerDtls.Gstin."
                    )
            elif gstin != "URP":
                if not validate_gstin(gstin).valid:
                    errors.append("BuyerDtls.Gstin must be 'URP' or a valid 15-char GSTIN.")
                elif isinstance(stcd, str) and stcd.strip() != gstin.strip()[:2]:
                    errors.append(
                        "BuyerDtls.Stcd must match the first 2 digits of BuyerDtls.Gstin."
                    )

    items = payload.get("ItemList")
    sum_ass = ZERO
    sum_discount = ZERO
    sum_cgst = ZERO
    sum_sgst = ZERO
    sum_igst = ZERO
    sum_ces = ZERO
    sum_item_val = ZERO
    item_sums_complete = isinstance(items, list) and len(items) > 0
    if not isinstance(items, list):
        errors.append("ItemList must be a list.")
    elif not items:
        errors.append("ItemList must contain at least one item.")
    else:
        for idx, item in enumerate(items):
            path = f"ItemList[{idx}]"
            if not isinstance(item, dict):
                errors.append(f"{path} must be an object.")
                item_sums_complete = False
                continue
            for key in ("SlNo", "PrdDesc", "IsServc", "HsnCd", "Unit"):
                val = item.get(key)
                if key == "SlNo":
                    if not (
                        (isinstance(val, str) and val.strip())
                        or (isinstance(val, int) and not isinstance(val, bool))
                    ):
                        errors.append(f"{path}.SlNo must be a non-empty string or integer.")
                elif not isinstance(val, str) or not val.strip():
                    errors.append(f"{path}.{key} must be a non-empty string.")
            if isinstance(item.get("IsServc"), str) and item["IsServc"] not in {"Y", "N"}:
                errors.append(f"{path}.IsServc must be 'Y' or 'N'.")
            hsn = item.get("HsnCd")
            if isinstance(hsn, str) and (
                not hsn.isascii() or not hsn.isdigit() or len(hsn) not in {4, 6, 8}
            ):
                errors.append(f"{path}.HsnCd must be 4, 6 or 8 ASCII digits.")

            qty = _require_numeric(item, "Qty", path)
            unit_price = _require_numeric(item, "UnitPrice", path)
            tot_amt = _require_numeric(item, "TotAmt", path)
            discount = _require_numeric(item, "Discount", path)
            ass_amt = _require_numeric(item, "AssAmt", path)
            gst_rt = _require_numeric(item, "GstRt", path)
            igst_amt = _require_numeric(item, "IgstAmt", path)
            cgst_amt = _require_numeric(item, "CgstAmt", path)
            sgst_amt = _require_numeric(item, "SgstAmt", path)
            ces_rt = _require_numeric(item, "CesRt", path)
            ces_amt = _require_numeric(item, "CesAmt", path)
            tot_item_val = _require_numeric(item, "TotItemVal", path)

            if qty is not None and qty <= Decimal("0"):
                errors.append(f"{path}.Qty must be greater than 0.")
            non_negative_fields = (
                ("UnitPrice", unit_price),
                ("TotAmt", tot_amt),
                ("Discount", discount),
                ("AssAmt", ass_amt),
                ("GstRt", gst_rt),
                ("IgstAmt", igst_amt),
                ("CgstAmt", cgst_amt),
                ("SgstAmt", sgst_amt),
                ("CesRt", ces_rt),
                ("CesAmt", ces_amt),
                ("TotItemVal", tot_item_val),
            )
            for fname, fval in non_negative_fields:
                if fval is not None and fval < ZERO:
                    errors.append(f"{path}.{fname} must be >= 0.")

            if (
                qty is not None
                and unit_price is not None
                and tot_amt is not None
                and discount is not None
                and ass_amt is not None
                and igst_amt is not None
                and cgst_amt is not None
                and sgst_amt is not None
                and ces_amt is not None
                and tot_item_val is not None
            ):
                if abs(tot_amt - (unit_price * qty)) > ONE:
                    errors.append(
                        f"{path}: UnitPrice * Qty must match TotAmt within Rs 1.00."
                    )
                if ass_amt != tot_amt - discount:
                    errors.append(f"{path}: AssAmt must equal TotAmt - Discount.")
                if tot_item_val != ass_amt + igst_amt + cgst_amt + sgst_amt + ces_amt:
                    errors.append(
                        f"{path}: TotItemVal must equal AssAmt + CGST + SGST + IGST + Cess."
                    )
                sum_ass += ass_amt
                sum_discount += discount
                sum_cgst += cgst_amt
                sum_sgst += sgst_amt
                sum_igst += igst_amt
                sum_ces += ces_amt
                sum_item_val += tot_item_val
            else:
                item_sums_complete = False

    val_dtls = payload.get("ValDtls")
    if not isinstance(val_dtls, dict):
        errors.append("ValDtls must be an object.")
    else:
        ass_val = _require_numeric(val_dtls, "AssVal", "ValDtls")
        cgst_val = _require_numeric(val_dtls, "CgstVal", "ValDtls")
        sgst_val = _require_numeric(val_dtls, "SgstVal", "ValDtls")
        igst_val = _require_numeric(val_dtls, "IgstVal", "ValDtls")
        ces_val = _require_numeric(val_dtls, "CesVal", "ValDtls")
        discount_val = _require_numeric(val_dtls, "Discount", "ValDtls")
        tot_inv_val = _require_numeric(val_dtls, "TotInvVal", "ValDtls")

        val_fields = (
            ("AssVal", ass_val),
            ("CgstVal", cgst_val),
            ("SgstVal", sgst_val),
            ("IgstVal", igst_val),
            ("CesVal", ces_val),
            ("Discount", discount_val),
            ("TotInvVal", tot_inv_val),
        )
        for fname, fval in val_fields:
            if fval is not None and fval < ZERO:
                errors.append(f"ValDtls.{fname} must be >= 0.")

        if (
            ass_val is not None
            and cgst_val is not None
            and sgst_val is not None
            and igst_val is not None
            and ces_val is not None
            and discount_val is not None
            and tot_inv_val is not None
        ):
            if tot_inv_val != ass_val + cgst_val + sgst_val + igst_val + ces_val:
                errors.append(
                    "ValDtls.TotInvVal must equal AssVal + CgstVal + SgstVal + IgstVal + CesVal."
                )
            if item_sums_complete:
                if ass_val != sum_ass:
                    errors.append("ValDtls.AssVal must equal the sum of ItemList AssAmt.")
                if cgst_val != sum_cgst:
                    errors.append("ValDtls.CgstVal must equal the sum of ItemList CgstAmt.")
                if sgst_val != sum_sgst:
                    errors.append("ValDtls.SgstVal must equal the sum of ItemList SgstAmt.")
                if igst_val != sum_igst:
                    errors.append("ValDtls.IgstVal must equal the sum of ItemList IgstAmt.")
                if ces_val != sum_ces:
                    errors.append("ValDtls.CesVal must equal the sum of ItemList CesAmt.")
                if discount_val != sum_discount:
                    errors.append(
                        "ValDtls.Discount must equal the sum of ItemList Discount."
                    )
                if tot_inv_val != sum_item_val:
                    errors.append(
                        "ValDtls.TotInvVal must equal the sum of ItemList TotItemVal."
                    )

    return errors


def generate_einvoice_irn_preflight(
    req: EInvoicePreFlightRequest,
) -> EInvoicePreFlightResult:
    """Validate Rule 48(4) E-Invoicing mandate, 6-digit HSN, NIC doc_no & 30-day IRP rule."""
    exceptions: list[ReconciliationException] = []
    warnings: list[str] = []

    if req.current_fy_aato_inr < ZERO or req.max_prior_fy_aato_since_2017_inr < ZERO:
        exceptions.append(
            ReconciliationException(
                source="einvoice_engine",
                code="INVALID_AATO",
                severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                bucket=TriageBucket.A,
                amount_diff=ZERO,
                narration="Current and prior-FY AATO figures must be >= Rs 0.00.",
            )
        )

    max_aato = max(_q(req.current_fy_aato_inr), _q(req.max_prior_fy_aato_since_2017_inr))
    einvoice_mandatory = max_aato > FIVE_CRORE_INR
    irp_30day_enforced = max_aato >= TEN_CRORE_INR

    fy_start = req.doc_date.year if req.doc_date.month >= 4 else req.doc_date.year - 1
    fin_year = f"{fy_start}-{str(fy_start + 1)[-2:]}"
    invoice_age_days = (req.as_of_date - req.doc_date).days

    if invoice_age_days < 0:
        exceptions.append(
            ReconciliationException(
                source="einvoice_engine",
                code="FUTURE_INVOICE_DATE_BLOCK",
                severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                bucket=TriageBucket.A,
                amount_diff=ZERO,
                narration=(
                    f"Invoice date ({req.doc_date.isoformat()}) cannot be in the future relative "
                    f"to IRP reporting date ({req.as_of_date.isoformat()})."
                ),
            )
        )

    sup_state = normalize_state_code(req.supplier_state)
    sup_chk = validate_gstin(req.supplier_gstin)
    if not sup_chk.valid or sup_state not in VALID_STATE_CODES or sup_chk.state_code != sup_state:
        exceptions.append(
            ReconciliationException(
                source="einvoice_engine",
                code="INVALID_SUPPLIER_GSTIN",
                severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                bucket=TriageBucket.A,
                amount_diff=ZERO,
                narration=f"Supplier GSTIN '{req.supplier_gstin}' failed validation for state '{req.supplier_state}'.",
            )
        )

    if req.is_b2c or req.supply_category == EInvoiceSupplyCategory.B2C:
        msg = (
            "E-Invoicing NOT applicable for B2C retail orders: CGST Rule 48(4) covers B2B, "
            "Quick-Commerce POs, Exports, and Stock Transfers — use a normal Rule 46 invoice "
            "with a Dynamic B2C QR Code (> Rs 500 Cr B2C limit) instead of NIC IRP."
        )
        exceptions.append(
            ReconciliationException(
                source="einvoice_engine",
                code="EINVOICE_NOT_APPLICABLE_B2C",
                severity=SafeEndState.NEEDS_REVIEW,
                bucket=TriageBucket.C,
                amount_diff=ZERO,
                narration=msg,
            )
        )
        return EInvoicePreFlightResult(
            safe_end_state=SafeEndState.NEEDS_REVIEW
            if not exceptions_has_hard(exceptions)
            else SafeEndState.HARD_INTEGRITY_BLOCK,
            einvoice_mandatory=einvoice_mandatory,
            applicable_for_this_doc=False,
            max_historical_aato_inr=max_aato,
            invoice_age_days=invoice_age_days,
            irp_30day_window_enforced=irp_30day_enforced,
            fin_year=fin_year,
            irn_status_label="Not Applicable",
            mode="not_applicable_b2c",
            warnings=(msg,),
            exceptions=tuple(exceptions),
            plain_english_summary=msg,
        )

    doc_no_clean = req.doc_no.strip().upper()
    if not NIC_DOC_NO_RE.match(doc_no_clean):
        exceptions.append(
            ReconciliationException(
                source="einvoice_engine",
                code="INVALID_EINVOICE_DOC_NO",
                severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                bucket=TriageBucket.A,
                amount_diff=ZERO,
                narration=(
                    f"Invoice number '{req.doc_no}' breaks NIC IRP Schema: max 16 chars, "
                    "alphanumeric with '/' or '-', and cannot start with '0', '/', or '-'."
                ),
            )
        )

    if len(req.brand_name.strip()) < 3 or len(req.buyer_name.strip()) < 3:
        exceptions.append(
            ReconciliationException(
                source="einvoice_engine",
                code="INVALID_EINVOICE_LEGAL_NAME",
                severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                bucket=TriageBucket.A,
                amount_diff=ZERO,
                narration=(
                    "Seller legal name and buyer legal name must each be at least 3 "
                    "characters for NIC IRP Schema v1.1."
                ),
            )
        )

    is_export = req.supply_category in {
        EInvoiceSupplyCategory.EXPORT_LUT,
        EInvoiceSupplyCategory.EXPORT_WITH_TAX,
    }
    buy_state = normalize_state_code(req.buyer_state)
    if is_export:
        buyer_gstin_clean = "URP"
        buy_state_disp = "96"
    else:
        buy_chk = validate_gstin(req.buyer_gstin)
        if (
            not req.buyer_gstin.strip()
            or not buy_chk.valid
            or buy_state not in VALID_STATE_CODES
            or buy_chk.state_code != buy_state
        ):
            exceptions.append(
                ReconciliationException(
                    source="einvoice_engine",
                    code="INVALID_BUYER_GSTIN",
                    severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                    bucket=TriageBucket.A,
                    amount_diff=ZERO,
                    narration=(
                        f"Buyer GSTIN '{req.buyer_gstin}' must be a valid 15-char GSTIN matching "
                        f"buyer state '{req.buyer_state}'."
                    ),
                )
            )
            buyer_gstin_clean = req.buyer_gstin.strip().upper()
        else:
            buyer_gstin_clean = buy_chk.gstin
            if sup_chk.valid and buyer_gstin_clean == sup_chk.gstin:
                exceptions.append(
                    ReconciliationException(
                        source="einvoice_engine",
                        code="SELF_GSTIN_EINVOICE_BLOCK",
                        severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                        bucket=TriageBucket.A,
                        amount_diff=ZERO,
                        narration="NIC IRP rejects self-invoices where Supplier GSTIN equals Buyer GSTIN.",
                    )
                )
            elif (
                req.supply_category == EInvoiceSupplyCategory.STOCK_TRANSFER
                and sup_chk.valid
                and buy_chk.pan != sup_chk.pan
            ):
                exceptions.append(
                    ReconciliationException(
                        source="einvoice_engine",
                        code="STOCK_TRANSFER_PAN_MISMATCH",
                        severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                        bucket=TriageBucket.A,
                        amount_diff=ZERO,
                        narration=(
                            "Schedule I Stock Transfer (STF) requires destination GSTIN under the "
                            f"same PAN ({sup_chk.pan}), got PAN {buy_chk.pan}."
                        ),
                    )
                )
        buy_state_disp = buyer_gstin_clean[:2] if len(buyer_gstin_clean) >= 2 else buy_state

    # Resolve NIC v1.1 SellerDtls / BuyerDtls addresses with state-default placeholders.
    used_placeholders = False
    sup_default_addr1, sup_default_loc, sup_default_pin = STATE_DEFAULT_ADDRESS_MAP.get(
        sup_state, ("Default Address", "India", 110001)
    )
    sup_addr1_raw = req.supplier_addr1.strip()
    sup_addr2_raw = req.supplier_addr2.strip()
    sup_loc_raw = req.supplier_loc.strip()
    sup_pin_raw = req.supplier_pin.strip()
    sup_trade_raw = req.supplier_trade_name.strip()
    if not sup_addr1_raw:
        used_placeholders = True
        sup_addr1 = sup_default_addr1
    else:
        sup_addr1 = sup_addr1_raw
    if not sup_loc_raw:
        used_placeholders = True
        sup_loc = sup_default_loc
    else:
        sup_loc = sup_loc_raw
        if len(sup_loc) < 3:
            exceptions.append(
                ReconciliationException(
                    source="einvoice_engine",
                    code="INVALID_EINVOICE_ADDRESS",
                    severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                    bucket=TriageBucket.A,
                    amount_diff=ZERO,
                    narration="Supplier address locality must be at least 3 characters.",
                )
            )
    if not sup_pin_raw:
        used_placeholders = True
        sup_pin = sup_default_pin
    else:
        sup_pin_valid = (
            bool(NIC_PIN_RE.fullmatch(sup_pin_raw)) and sup_pin_raw != "999999"
        )
        if not sup_pin_valid:
            exceptions.append(
                ReconciliationException(
                    source="einvoice_engine",
                    code="INVALID_EINVOICE_PIN_CODE",
                    severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                    bucket=TriageBucket.A,
                    amount_diff=ZERO,
                    narration=(
                        f"Supplier PIN '{sup_pin_raw}' must be a valid 6-digit Indian PIN "
                        "and cannot be 999999 (the exporter is located in India)."
                    ),
                )
            )
        sup_pin = int(sup_pin_raw) if sup_pin_valid else sup_default_pin

    if is_export:
        buyer_default_addr1, buyer_default_loc, buyer_default_pin = (
            "Foreign Buyer Address",
            "Foreign",
            999999,
        )
    else:
        buyer_default_addr1, buyer_default_loc, buyer_default_pin = (
            STATE_DEFAULT_ADDRESS_MAP.get(buy_state, ("Default Address", "India", 110001))
        )
    buy_addr1_raw = req.buyer_addr1.strip()
    buy_addr2_raw = req.buyer_addr2.strip()
    buy_loc_raw = req.buyer_loc.strip()
    buy_pin_raw = req.buyer_pin.strip()
    buy_trade_raw = req.buyer_trade_name.strip()
    if not buy_addr1_raw:
        used_placeholders = True
        buy_addr1 = buyer_default_addr1
    else:
        buy_addr1 = buy_addr1_raw
    if not buy_loc_raw:
        used_placeholders = True
        buy_loc = buyer_default_loc
    else:
        buy_loc = buy_loc_raw
        if len(buy_loc) < 3:
            exceptions.append(
                ReconciliationException(
                    source="einvoice_engine",
                    code="INVALID_EINVOICE_ADDRESS",
                    severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                    bucket=TriageBucket.A,
                    amount_diff=ZERO,
                    narration="Buyer address locality must be at least 3 characters.",
                )
            )
    if not buy_pin_raw:
        used_placeholders = True
        buy_pin = buyer_default_pin
    else:
        if is_export:
            buy_pin_valid = buy_pin_raw == "999999" or bool(NIC_PIN_RE.fullmatch(buy_pin_raw))
        else:
            buy_pin_valid = (
                bool(NIC_PIN_RE.fullmatch(buy_pin_raw)) and buy_pin_raw != "999999"
            )
        if not buy_pin_valid:
            exceptions.append(
                ReconciliationException(
                    source="einvoice_engine",
                    code="INVALID_EINVOICE_PIN_CODE",
                    severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                    bucket=TriageBucket.A,
                    amount_diff=ZERO,
                    narration=(
                        f"Buyer PIN '{buy_pin_raw}' must be a valid 6-digit Indian PIN "
                        "(or 999999 for exports)."
                    ),
                )
            )
        buy_pin = int(buy_pin_raw) if buy_pin_valid else buyer_default_pin

    if not req.items:
        exceptions.append(
            ReconciliationException(
                source="einvoice_engine",
                code="EMPTY_EINVOICE_ITEMS",
                severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                bucket=TriageBucket.A,
                amount_diff=ZERO,
                narration="At least one invoice line item is required for E-Invoice pre-flight.",
            )
        )

    is_intra = not is_export and sup_state == buy_state
    total_ass_val = ZERO
    total_cgst = ZERO
    total_sgst = ZERO
    total_igst = ZERO
    total_cess = ZERO
    total_discount = ZERO
    nic_items: list[dict[str, Any]] = []

    for idx, item in enumerate(req.items, start=1):
        if (
            item.quantity <= ZERO
            or item.taxable_value < ZERO
            or item.cgst < ZERO
            or item.sgst < ZERO
            or item.igst < ZERO
            or item.discount < ZERO
            or item.cess_amt < ZERO
            or item.cess_rate_pct < ZERO
            or (item.unit_price is not None and item.unit_price < ZERO)
        ):
            exceptions.append(
                ReconciliationException(
                    source="einvoice_engine",
                    code="INVALID_EINVOICE_LINE_AMOUNT",
                    severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                    bucket=TriageBucket.A,
                    amount_diff=ZERO,
                    narration=(
                        f"Item #{idx} ('{item.description}') has non-positive qty or negative "
                        "tax/value/discount/cess/unit price."
                    ),
                )
            )
            continue

        if req.supply_category == EInvoiceSupplyCategory.EXPORT_LUT and (
            item.cgst > ZERO or item.sgst > ZERO or item.igst > ZERO
        ):
            exceptions.append(
                ReconciliationException(
                    source="einvoice_engine",
                    code="EXPORT_LUT_CANNOT_CHARGE_TAX",
                    severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                    bucket=TriageBucket.A,
                    amount_diff=_q(item.cgst + item.sgst + item.igst),
                    narration=f"Export under LUT (EXPWOP) item '{item.description}' must carry Rs 0.00 GST.",
                )
            )
        elif is_intra and item.igst > ZERO:
            exceptions.append(
                ReconciliationException(
                    source="einvoice_engine",
                    code="EINVOICE_TAX_HEAD_STATE_MISMATCH",
                    severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                    bucket=TriageBucket.A,
                    amount_diff=item.igst,
                    narration=(
                        f"Item '{item.description}' is intra-state ({sup_state} -> {buy_state}) "
                        "but charges IGST instead of CGST + SGST."
                    ),
                )
            )
        elif not is_intra and (item.cgst > ZERO or item.sgst > ZERO):
            exceptions.append(
                ReconciliationException(
                    source="einvoice_engine",
                    code="EINVOICE_TAX_HEAD_STATE_MISMATCH",
                    severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                    bucket=TriageBucket.A,
                    amount_diff=_q(item.cgst + item.sgst),
                    narration=(
                        f"Item '{item.description}' is inter-state/export ({sup_state} -> {buy_state}) "
                        "but charges CGST/SGST instead of IGST."
                    ),
                )
            )
        if abs(item.cgst - item.sgst) > Decimal("0.02"):
            exceptions.append(
                ReconciliationException(
                    source="einvoice_engine",
                    code="EINVOICE_CGST_SGST_MISMATCH",
                    severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                    bucket=TriageBucket.A,
                    amount_diff=abs(item.cgst - item.sgst),
                    narration=f"Item '{item.description}': CGST (Rs {item.cgst}) must equal SGST (Rs {item.sgst}).",
                )
            )

        if req.supply_category != EInvoiceSupplyCategory.EXPORT_LUT:
            expected_item_tax = _q(item.taxable_value * (item.gst_rate_pct / HUNDRED))
            actual_item_tax = _q(item.cgst + item.sgst + item.igst)
            if abs(expected_item_tax - actual_item_tax) > ONE:
                exceptions.append(
                    ReconciliationException(
                        source="einvoice_engine",
                        code="EINVOICE_TAX_RATE_MISMATCH",
                        severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                        bucket=TriageBucket.A,
                        amount_diff=abs(expected_item_tax - actual_item_tax),
                        narration=(
                            f"Item '{item.description}': Charged GST Rs {actual_item_tax} does not match "
                            f"{item.gst_rate_pct}% on taxable value Rs {item.taxable_value} "
                            f"(expected Rs {expected_item_tax})."
                        ),
                    )
                )

        if einvoice_mandatory and not validate_hsn_digits(
            item.hsn_code, Decimal("50000001.00"), is_b2b=True
        ):
            exceptions.append(
                ReconciliationException(
                    source="einvoice_engine",
                    code="EINVOICE_HSN_INVALID_6DIGIT",
                    severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                    bucket=TriageBucket.A,
                    amount_diff=ZERO,
                    narration=(
                        f"NIC IRP rejects '{item.hsn_code}' on '{item.description}': E-Invoicing "
                        "(AATO > Rs 5 Cr) mandates strictly 6-digit or 8-digit HSN codes."
                    ),
                )
            )

        ass_amt = _q(item.taxable_value)
        discount = _q(item.discount)
        tot_amt = _q(ass_amt + discount)
        if item.unit_price is not None:
            unit_price = item.unit_price.quantize(THOUSANDTH, rounding=ROUND_HALF_UP)
            unit_price_delta = abs(_q(unit_price * item.quantity) - tot_amt)
            if unit_price_delta > ONE:
                exceptions.append(
                    ReconciliationException(
                        source="einvoice_engine",
                        code="EINVOICE_UNIT_PRICE_TOTAL_MISMATCH",
                        severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                        bucket=TriageBucket.A,
                        amount_diff=unit_price_delta,
                        narration=(
                            f"Item '{item.description}': UnitPrice Rs {unit_price} x Qty "
                            f"{item.quantity} does not match gross line total Rs {tot_amt} "
                            f"(difference Rs {unit_price_delta} exceeds Rs 1.00)."
                        ),
                    )
                )
        else:
            unit_price = (tot_amt / item.quantity).quantize(
                THOUSANDTH, rounding=ROUND_HALF_UP
            )

        cgst_q = _q(item.cgst)
        sgst_q = _q(item.sgst)
        igst_q = _q(item.igst)
        cess_q = _q(item.cess_amt)
        line_tot = _q(ass_amt + cgst_q + sgst_q + igst_q + cess_q)
        total_ass_val = _q(total_ass_val + ass_amt)
        total_cgst = _q(total_cgst + cgst_q)
        total_sgst = _q(total_sgst + sgst_q)
        total_igst = _q(total_igst + igst_q)
        total_cess = _q(total_cess + cess_q)
        total_discount = _q(total_discount + discount)
        nic_items.append(
            {
                "SlNo": str(idx),
                "PrdDesc": item.description[:300],
                "IsServc": "Y" if item.hsn_code.strip().startswith("99") else "N",
                "HsnCd": item.hsn_code.strip(),
                "Qty": _to_nic_json_number(item.quantity, places=THOUSANDTH),
                "Unit": item.unit.strip().upper(),
                "UnitPrice": _to_nic_json_number(unit_price, places=THOUSANDTH),
                "TotAmt": _to_nic_json_number(tot_amt),
                "Discount": _to_nic_json_number(discount),
                "AssAmt": _to_nic_json_number(ass_amt),
                "GstRt": _to_nic_json_number(item.gst_rate_pct),
                "IgstAmt": _to_nic_json_number(igst_q),
                "CgstAmt": _to_nic_json_number(cgst_q),
                "SgstAmt": _to_nic_json_number(sgst_q),
                "CesRt": _to_nic_json_number(item.cess_rate_pct),
                "CesAmt": _to_nic_json_number(cess_q),
                "TotItemVal": _to_nic_json_number(line_tot),
            }
        )

    if not einvoice_mandatory:
        has_hard = exceptions_has_hard(exceptions)
        if has_hard:
            return EInvoicePreFlightResult(
                safe_end_state=SafeEndState.HARD_INTEGRITY_BLOCK,
                einvoice_mandatory=False,
                applicable_for_this_doc=False,
                max_historical_aato_inr=max_aato,
                invoice_age_days=invoice_age_days,
                irp_30day_window_enforced=False,
                irn_status_label="Blocked",
                used_default_address_placeholders=used_placeholders,
                fin_year=fin_year,
                mode="blocked",
                exceptions=tuple(exceptions),
                plain_english_summary=exceptions[0].narration,
            )
        msg = (
            f"E-Invoicing is NOT mandatory yet (max AATO since FY 2017-18 is Rs {max_aato}, "
            "at or below the Rs 5 Cr threshold). Standard Rule 46 GST invoice is valid."
        )
        return EInvoicePreFlightResult(
            safe_end_state=SafeEndState.AUTO_VERIFIED,
            einvoice_mandatory=False,
            applicable_for_this_doc=False,
            max_historical_aato_inr=max_aato,
            invoice_age_days=invoice_age_days,
            irp_30day_window_enforced=False,
            irn_status_label="Not Applicable",
            used_default_address_placeholders=used_placeholders,
            fin_year=fin_year,
            mode="not_mandatory_under_5cr",
            warnings=(msg,),
            plain_english_summary=msg,
        )

    # Check 30-day IRP reporting window (hard-enforced >= Rs 10 Cr since April 1, 2025)
    if irp_30day_enforced and invoice_age_days > 30:
        exceptions.append(
            ReconciliationException(
                source="einvoice_engine",
                code="EINVOICE_30DAY_IRP_WINDOW_EXPIRED",
                severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                bucket=TriageBucket.A,
                amount_diff=ZERO,
                narration=(
                    f"Blocked by GSTN April 2025 IRP 30-Day Rule: With AATO >= Rs 10 Cr "
                    f"(Rs {max_aato}), invoice dated {req.doc_date.isoformat()} is {invoice_age_days} "
                    "days old (> 30-day limit). NIC IRP will reject IRN generation."
                ),
            )
        )
    elif invoice_age_days > 30:
        msg = (
            f"Aged Invoice Warning ({invoice_age_days} days old): File IRN promptly before AATO "
            "crosses Rs 10 Cr where IRP strictly blocks invoices older than 30 days."
        )
        warnings.append(msg)
        exceptions.append(
            ReconciliationException(
                source="einvoice_engine",
                code="EINVOICE_AGED_OVER_30_DAYS_WARNING",
                severity=SafeEndState.NEEDS_REVIEW,
                bucket=TriageBucket.C,
                amount_diff=ZERO,
                narration=msg,
            )
        )

    if exceptions_has_hard(exceptions):
        return EInvoicePreFlightResult(
            safe_end_state=SafeEndState.HARD_INTEGRITY_BLOCK,
            einvoice_mandatory=True,
            applicable_for_this_doc=True,
            max_historical_aato_inr=max_aato,
            invoice_age_days=invoice_age_days,
            irp_30day_window_enforced=irp_30day_enforced,
            irn_status_label="Blocked",
            used_default_address_placeholders=used_placeholders,
            fin_year=fin_year,
            mode="blocked",
            warnings=tuple(warnings),
            exceptions=tuple(exceptions),
            plain_english_summary=exceptions[0].narration,
        )

    grand_total = _q(
        total_ass_val + total_cgst + total_sgst + total_igst + total_cess
    )
    irn_seed = f"{sup_chk.gstin}|{req.doc_type.value}|{doc_no_clean}|{fin_year}"
    irn_preview = hashlib.sha256(irn_seed.encode("utf-8")).hexdigest()

    sup_typ_map = {
        EInvoiceSupplyCategory.STOCK_TRANSFER: "B2B",
        EInvoiceSupplyCategory.B2B: "B2B",
        EInvoiceSupplyCategory.EXPORT_LUT: "EXPWOP",
        EInvoiceSupplyCategory.EXPORT_WITH_TAX: "EXPWP",
    }
    sup_typ = sup_typ_map.get(req.supply_category, "B2B")

    seller_dtls: dict[str, Any] = {
        "Gstin": sup_chk.gstin,
        "LglNm": req.brand_name.strip()[:100],
        "Addr1": sup_addr1[:100],
        "Loc": sup_loc[:100],
        "Pin": int(sup_pin),
        "Stcd": sup_chk.gstin[:2],
    }
    if sup_addr2_raw:
        seller_dtls["Addr2"] = sup_addr2_raw[:100]
    if sup_trade_raw:
        seller_dtls["TrdNm"] = sup_trade_raw[:100]
    buyer_dtls: dict[str, Any] = {
        "Gstin": buyer_gstin_clean,
        "LglNm": req.buyer_name.strip()[:100],
        "Pos": buy_state_disp,
        "Addr1": buy_addr1[:100],
        "Loc": buy_loc[:100],
        "Pin": int(buy_pin),
        "Stcd": buy_state_disp,
    }
    if buy_addr2_raw:
        buyer_dtls["Addr2"] = buy_addr2_raw[:100]
    if buy_trade_raw:
        buyer_dtls["TrdNm"] = buy_trade_raw[:100]

    nic_payload: dict[str, Any] = {
        "Version": "1.1",
        "TranDtls": {
            "TaxSch": "GST",
            "SupTyp": sup_typ,
            "RegRev": "Y" if req.reverse_charge else "N",
            "IgstOnIntra": "N",
        },
        "DocDtls": {
            "Typ": req.doc_type.value,
            "No": doc_no_clean,
            "Dt": req.doc_date.strftime("%d/%m/%Y"),
        },
        "SellerDtls": seller_dtls,
        "BuyerDtls": buyer_dtls,
        "ItemList": nic_items,
        "ValDtls": {
            "AssVal": _to_nic_json_number(total_ass_val),
            "CgstVal": _to_nic_json_number(total_cgst),
            "SgstVal": _to_nic_json_number(total_sgst),
            "IgstVal": _to_nic_json_number(total_igst),
            "CesVal": _to_nic_json_number(total_cess),
            "Discount": _to_nic_json_number(total_discount),
            "TotInvVal": _to_nic_json_number(grand_total),
        },
    }
    nic_errors = validate_nic_einvoice_v1_1_payload(nic_payload)
    if nic_errors:
        exceptions.append(
            ReconciliationException(
                source="einvoice_engine",
                code="NIC_SCHEMA_VALIDATION_FAILED",
                severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                bucket=TriageBucket.A,
                amount_diff=ZERO,
                narration=(
                    "NIC IRP v1.1 schema validation failed: " + "; ".join(nic_errors)
                ),
                metadata={"errors": nic_errors},
            )
        )
        return EInvoicePreFlightResult(
            safe_end_state=SafeEndState.HARD_INTEGRITY_BLOCK,
            einvoice_mandatory=True,
            applicable_for_this_doc=True,
            max_historical_aato_inr=max_aato,
            invoice_age_days=invoice_age_days,
            irp_30day_window_enforced=irp_30day_enforced,
            irn_status_label="Blocked",
            used_default_address_placeholders=used_placeholders,
            irn_preview=irn_preview,
            fin_year=fin_year,
            nic_schema_payload=nic_payload,
            mode="blocked",
            warnings=tuple(warnings),
            exceptions=tuple(exceptions),
            plain_english_summary=(
                "Blocked: NIC IRP v1.1 schema validation failed — "
                + "; ".join(nic_errors)
            ),
        )

    qr_preview = json.dumps(
        {
            "Status": "Pre-Flight Preview — Upload to NIC IRP",
            "IsLiveIrpRegistered": False,
            "IrnPreviewHash": irn_preview,
            "SellerGstin": sup_chk.gstin,
            "BuyerGstin": buyer_gstin_clean,
            "DocNo": doc_no_clean,
            "DocTyp": req.doc_type.value,
            "DocDt": req.doc_date.strftime("%d/%m/%Y"),
            "TotInvVal": _to_nic_json_number(grand_total),
            "ItemCnt": len(nic_items),
            "MainHsnCode": nic_items[0]["HsnCd"] if nic_items else "",
            "Note": (
                "Pre-flight preview only — upload nic_schema_payload to NIC IRP / "
                "Bulk Generation Tool for a live signed IRN."
            ),
        }
    )

    final_state = SafeEndState.NEEDS_REVIEW if warnings else SafeEndState.AUTO_VERIFIED
    summary = (
        "Pre-Flight Preview — Upload to NIC IRP: "
        f"E-Invoice NIC v1.1 payload ready ({req.doc_type.value} {doc_no_clean}, "
        f"Rs {grand_total}, {invoice_age_days} days old, FY {fin_year}). "
        "Deterministic SHA-256 IRN preview generated; not registered with NIC IRP."
    )
    return EInvoicePreFlightResult(
        safe_end_state=final_state,
        einvoice_mandatory=True,
        applicable_for_this_doc=True,
        max_historical_aato_inr=max_aato,
        invoice_age_days=invoice_age_days,
        irp_30day_window_enforced=irp_30day_enforced,
        is_live_irp_registered=False,
        irn_status_label="Pre-Flight Preview — Upload to NIC IRP",
        used_default_address_placeholders=used_placeholders,
        irn_preview=irn_preview,
        fin_year=fin_year,
        nic_schema_payload=nic_payload,
        signed_qr_payload_preview=qr_preview,
        mode="preflight_preview_upload_to_nic_irp",
        warnings=tuple(warnings),
        exceptions=tuple(exceptions),
        plain_english_summary=summary,
    )


def exceptions_has_hard(exceptions: list[ReconciliationException]) -> bool:
    return any(ex.severity == SafeEndState.HARD_INTEGRITY_BLOCK for ex in exceptions)
