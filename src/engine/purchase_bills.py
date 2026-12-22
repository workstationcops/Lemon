"""Deterministic Purchase Bill Verifier, Sec 17(5)/RCM Classifier & Dr==Cr Booker.

Pure symbolic Decimal accounting engine (zero AI/HTTP imports, zero floats).
Enforces:
- Mandatory Mod-36 GSTIN verification and self-GSTIN collision blocking
- Exact arithmetic validation (taxable + taxes == total within <= Rs 0.05 rounding)
- Strict CGST == SGST and no mixed CGST+IGST heads
- Section 17(5) blocked ITC protection (food/beverages/club/personal travel)
- Foreign SaaS Reverse Charge IGST (18%) vs Meta India domestic forward charge (Sec 194C)
- Other-state CGST+SGST ITC ineligibility guard
- Mandatory < 0.90 confidence & Rule 36(2) missing-field founder approval queue
- Non-bypassable hard_integrity_block for broken math/checksums/dates
"""

from __future__ import annotations

import re
from datetime import date
from decimal import Decimal

from src.engine.gst import (
    VALID_STATE_CODES,
    _is_safe_decimal,
    _q,
    compute_rcm_igst,
    validate_gstin,
)
from src.engine.ledger import Ledger
from src.ingest.shopify_csv import normalize_state_code
from src.schema import (
    ExpenseCategory,
    MAX_SAFE_MONEY,
    PurchaseBillBatchResult,
    PurchaseBillDraft,
    PurchaseBillResult,
    ReconciliationException,
    SafeEndState,
    TriageBucket,
    default_today_ist,
)

ZERO = Decimal("0.00")
ONE = Decimal("1.00")
HUNDRED = Decimal("100")
RATE_18 = Decimal("0.18")
CONFIDENCE_AUTO_APPROVE_THRESHOLD = Decimal("0.90")
ROUNDING_TOLERANCE = Decimal("0.05")
RATE_TOLERANCE_PCT = Decimal("1.50")
TDS_194C_SINGLE_THRESHOLD = Decimal("30000.00")

MIN_GST_DATE = date(2017, 7, 1)
MAX_GST_DATE = date(2100, 12, 31)

STANDARD_GST_SLABS_PCT = (
    Decimal("0"),
    Decimal("3"),
    Decimal("5"),
    Decimal("12"),
    Decimal("18"),
    Decimal("28"),
    Decimal("40"),
)

BLOCKED_SAC_CODES = frozenset(
    {"996331", "996332", "996333", "996334", "996339", "999722"}
)
BLOCKED_KEYWORD_RE = re.compile(
    r"\b(?:restaurant|cafe|food|lunch|dinner|breakfast|zomato|swiggy|catering|"
    r"beverages|club membership|gym|health club|personal travel|motor car|"
    r"beauty treatment|dine[- ]?in)\b",
    re.IGNORECASE,
)
FOREIGN_SAAS_VENDOR_RE = re.compile(
    r"\b(?:shopify international|shopify inc|meta platforms ireland|"
    r"facebook ireland|openai|anthropic|klaviyo|notion labs|figma|aws emea|stripe inc)\b",
    re.IGNORECASE,
)
META_INDIA_RE = re.compile(
    r"\b(?:facebook india|meta india|google india)\b", re.IGNORECASE
)
LOGISTICS_RE = re.compile(
    r"\b(?:shiprocket|bigfoot retail|delhivery|bluedart|blue dart|xpressbees|"
    r"courier|freight|logistics|docket)\b",
    re.IGNORECASE,
)
GATEWAY_RE = re.compile(
    r"\b(?:razorpay|cashfree|payu|gokwik|shopflo|payment gateway|settlement fee)\b",
    re.IGNORECASE,
)
PACKAGING_RE = re.compile(
    r"\b(?:carton|corrugated|polybag|mailer|packaging|bubble wrap|box|tape|label)\b",
    re.IGNORECASE,
)
INVENTORY_RE = re.compile(
    r"\b(?:fabric|textile|cotton|yarn|looms|garment|apparel|knit|fleece|"
    r"footwear|leather|raw material|interlock|inventory)\b",
    re.IGNORECASE,
)

EXPENSE_ACCOUNT_MAP: dict[ExpenseCategory, str] = {
    ExpenseCategory.INVENTORY_GOODS: "Inventory_Purchases_Expense",
    ExpenseCategory.PACKAGING_GOODS: "Packaging_Material_Expense",
    ExpenseCategory.META_ADS_SERVICE: "Marketing_Meta_Ads_Expense",
    ExpenseCategory.LOGISTICS_SERVICE: "Logistics_Freight_Expense",
    ExpenseCategory.PAYMENT_GATEWAY_SERVICE: "Payment_Gateway_Fee_Expense",
    ExpenseCategory.FOREIGN_SAAS_RCM: "Foreign_SaaS_Software_Expense",
    ExpenseCategory.BLOCKED_SEC_17_5: "Expense_Blocked_Sec_17_5",
    ExpenseCategory.OTHER_OVERHEAD: "General_Business_Expense",
}

GOODS_CATEGORIES = frozenset(
    {ExpenseCategory.INVENTORY_GOODS, ExpenseCategory.PACKAGING_GOODS}
)
GOODS_HSN_PREFIXES = (
    "19",
    "21",
    "33",
    "34",
    "39",
    "48",
    "50",
    "51",
    "52",
    "54",
    "55",
    "58",
    "60",
    "61",
    "62",
    "63",
    "64",
    "65",
)


def _add_ex(
    exceptions: list[ReconciliationException],
    *,
    code: str,
    severity: SafeEndState,
    bucket: TriageBucket,
    amount_diff: Decimal,
    narration: str,
    bill_id: str,
) -> None:
    exceptions.append(
        ReconciliationException(
            source="purchase_bills",
            code=code,
            severity=severity,
            bucket=bucket,
            amount_diff=_q(amount_diff),
            narration=narration,
            metadata={"bill_id": bill_id},
        )
    )


def _classify_bill(
    draft: PurchaseBillDraft,
    vendor_gstin_valid: bool,
) -> tuple[ExpenseCategory, bool, bool]:
    """Deterministically classify expense bucket, RCM status, and Sec 17(5) ITC block."""
    haystack = " ".join(
        [
            draft.vendor_name,
            draft.description,
            draft.filename,
        ]
    )
    hsn = re.sub(r"[^0-9]", "", draft.hsn_or_sac or "")
    currency = (draft.currency or "INR").strip().upper()

    # 1. Explicit Sec 17(5) hint or blocked SAC code takes highest compliance priority
    if (
        draft.sec_17_5_hint
        or draft.category_hint == ExpenseCategory.BLOCKED_SEC_17_5
        or hsn in BLOCKED_SAC_CODES
    ):
        return ExpenseCategory.BLOCKED_SEC_17_5, False, True

    # 2. Foreign SaaS Reverse Charge (only when vendor has no valid Indian GSTIN)
    is_foreign_vendor = bool(FOREIGN_SAAS_VENDOR_RE.search(haystack))
    if not vendor_gstin_valid and (
        draft.is_rcm_hint
        or draft.category_hint == ExpenseCategory.FOREIGN_SAAS_RCM
        or currency == "USD"
        or draft.usd_amount > ZERO
        or is_foreign_vendor
    ):
        return ExpenseCategory.FOREIGN_SAAS_RCM, True, False

    # 3. Authoritative HSN / SAC codes win over free-text keywords (e.g. 481910 food-grade cartons)
    if hsn.startswith(("998365", "998361")):
        return ExpenseCategory.META_ADS_SERVICE, False, False
    if hsn.startswith(("996812", "996511", "9968")):
        return ExpenseCategory.LOGISTICS_SERVICE, False, False
    if hsn.startswith(("997159", "997158", "9971")):
        return ExpenseCategory.PAYMENT_GATEWAY_SERVICE, False, False
    if hsn.startswith(("4819", "3923", "4821")):
        return ExpenseCategory.PACKAGING_GOODS, False, False
    if hsn.startswith(GOODS_HSN_PREFIXES):
        return ExpenseCategory.INVENTORY_GOODS, False, False

    # 4. Sec 17(5) hospitality/personal keyword block MUST beat weak category hints (e.g. OTHER_OVERHEAD)
    if BLOCKED_KEYWORD_RE.search(haystack):
        return ExpenseCategory.BLOCKED_SEC_17_5, False, True

    # 5. Respect explicit domestic category hint if provided (except weak OTHER_OVERHEAD before keywords)
    if draft.category_hint and draft.category_hint not in {
        ExpenseCategory.FOREIGN_SAAS_RCM,
        ExpenseCategory.BLOCKED_SEC_17_5,
        ExpenseCategory.OTHER_OVERHEAD,
    }:
        return draft.category_hint, False, False

    # 6. Keyword fallbacks when no definitive Goods/Service HSN/SAC matched
    if META_INDIA_RE.search(haystack):
        return ExpenseCategory.META_ADS_SERVICE, False, False
    if LOGISTICS_RE.search(haystack):
        return ExpenseCategory.LOGISTICS_SERVICE, False, False
    if GATEWAY_RE.search(haystack):
        return ExpenseCategory.PAYMENT_GATEWAY_SERVICE, False, False
    if PACKAGING_RE.search(haystack):
        return ExpenseCategory.PACKAGING_GOODS, False, False
    if INVENTORY_RE.search(haystack):
        return ExpenseCategory.INVENTORY_GOODS, False, False

    return draft.category_hint or ExpenseCategory.OTHER_OVERHEAD, False, False


def verify_and_book_purchase_bill(
    draft: PurchaseBillDraft,
    *,
    brand_state: str = "MH",
    brand_gstin: str = "",
    booking_date: date | None = None,
    ledger: Ledger | None = None,
    _skip_ledger_post: bool = False,
) -> PurchaseBillResult:
    """Verify one extracted purchase bill deterministically and post to Ledger if auto-verified."""
    active_ledger = ledger if ledger is not None else Ledger()
    vouchers_before = len(active_ledger.vouchers)
    bill_id = (draft.bill_id or draft.invoice_no or "BILL-01").strip()
    norm_brand_state = normalize_state_code(brand_state)
    norm_brand_gstin = brand_gstin.strip().upper()
    norm_vendor_gstin = draft.vendor_gstin.strip().upper()
    norm_invoice_no = draft.invoice_no.strip()
    clean_hsn = re.sub(r"[^0-9]", "", draft.hsn_or_sac or "")

    exceptions: list[ReconciliationException] = []
    warnings: list[str] = []

    # Step 1: Numeric finiteness & range validation before any arithmetic
    numeric_fields = (
        draft.taxable_value,
        draft.cgst,
        draft.sgst,
        draft.igst,
        draft.total_amount,
        draft.usd_amount,
        draft.fx_rate,
        draft.confidence,
        draft.ai_cost_inr,
    )
    has_bad_number = any(
        (not _is_safe_decimal(val, MAX_SAFE_MONEY) or val < ZERO) for val in numeric_fields
    )
    if draft.confidence > ONE:
        has_bad_number = True

    if has_bad_number:
        _add_ex(
            exceptions,
            code="NEGATIVE_OR_INVALID_AMOUNT",
            severity=SafeEndState.HARD_INTEGRITY_BLOCK,
            bucket=TriageBucket.A,
            amount_diff=ZERO,
            narration=f"Bill '{bill_id}' contains negative, NaN, or oversized amounts.",
            bill_id=bill_id,
        )
        return PurchaseBillResult(
            bill_id=bill_id,
            safe_end_state=SafeEndState.HARD_INTEGRITY_BLOCK,
            posted_to_ledger=False,
            founder_approved=draft.founder_approved,
            source=draft.source,
            filename=draft.filename,
            extractor_mode=draft.extractor_mode,
            confidence=ZERO,
            ai_cost_inr=ZERO,
            vendor_name=draft.vendor_name.strip(),
            vendor_gstin=norm_vendor_gstin,
            vendor_gstin_valid=False,
            invoice_no=norm_invoice_no,
            invoice_date=draft.invoice_date,
            hsn_or_sac=clean_hsn,
            description=draft.description.strip(),
            category=ExpenseCategory.OTHER_OVERHEAD,
            plain_english_summary=(
                "Blocked: bill amounts or confidence are invalid. Enter valid positive numbers."
            ),
            exceptions=tuple(exceptions),
            vouchers_posted=0,
            trial_balance=active_ledger.trial_balance(),
        )

    if norm_brand_state not in VALID_STATE_CODES:
        _add_ex(
            exceptions,
            code="INVALID_BRAND_STATE",
            severity=SafeEndState.HARD_INTEGRITY_BLOCK,
            bucket=TriageBucket.A,
            amount_diff=ZERO,
            narration=f"Your brand GST state '{brand_state}' is not a valid Indian state code.",
            bill_id=bill_id,
        )

    if draft.invoice_date is not None and (
        draft.invoice_date < MIN_GST_DATE or draft.invoice_date > MAX_GST_DATE
    ):
        _add_ex(
            exceptions,
            code="INVALID_INVOICE_DATE",
            severity=SafeEndState.HARD_INTEGRITY_BLOCK,
            bucket=TriageBucket.A,
            amount_diff=ZERO,
            narration=f"Invoice date {draft.invoice_date} is outside valid GST filing dates.",
            bill_id=bill_id,
        )

    # Step 2: GSTIN Mod-36 checksum & self-GSTIN check
    vendor_gstin_valid = False
    vendor_state = ""
    if norm_vendor_gstin:
        gstin_res = validate_gstin(norm_vendor_gstin)
        vendor_gstin_valid = gstin_res.valid
        if not gstin_res.valid:
            _add_ex(
                exceptions,
                code="INVALID_VENDOR_GSTIN",
                severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                bucket=TriageBucket.C,
                amount_diff=draft.total_amount,
                narration=(
                    f"Vendor GSTIN '{norm_vendor_gstin}' failed the official 15-digit Mod-36 "
                    f"checksum ({gstin_res.error}). Correct the typo before claiming credit."
                ),
                bill_id=bill_id,
            )
        else:
            vendor_state = gstin_res.state_code
            if norm_brand_gstin and norm_vendor_gstin == norm_brand_gstin:
                _add_ex(
                    exceptions,
                    code="SELF_INVOICE_GSTIN_MATCH",
                    severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                    bucket=TriageBucket.C,
                    amount_diff=draft.total_amount,
                    narration=(
                        f"Vendor GSTIN {norm_vendor_gstin} is your brand's own GSTIN! "
                        "You cannot claim ITC on a bill issued to yourself."
                    ),
                    bill_id=bill_id,
                )
    if not vendor_state and draft.place_of_supply.strip():
        pos_norm = normalize_state_code(draft.place_of_supply)
        if pos_norm in VALID_STATE_CODES:
            vendor_state = pos_norm

    # Step 3: Deterministic classification (Sec 17(5), Foreign SaaS RCM, Goods/Services)
    category, is_rcm, sec_17_5_blocked = _classify_bill(draft, vendor_gstin_valid)

    taxable_value = _q(draft.taxable_value)
    cgst = _q(draft.cgst)
    sgst = _q(draft.sgst)
    igst = _q(draft.igst)
    total_amount = _q(draft.total_amount)
    usd_amount = _q(draft.usd_amount)
    fx_rate = _q(draft.fx_rate)
    rcm_igst_payable = ZERO
    rounding_diff = ZERO

    # Step 4: Tax head integrity & exact arithmetic checks
    if igst > ZERO and (cgst > ZERO or sgst > ZERO):
        _add_ex(
            exceptions,
            code="MIXED_CGST_IGST_ILLEGAL",
            severity=SafeEndState.HARD_INTEGRITY_BLOCK,
            bucket=TriageBucket.C,
            amount_diff=cgst + sgst + igst,
            narration="A single GST bill cannot charge both IGST and CGST/SGST together.",
            bill_id=bill_id,
        )

    if cgst != sgst:
        _add_ex(
            exceptions,
            code="CGST_SGST_MISMATCH",
            severity=SafeEndState.HARD_INTEGRITY_BLOCK,
            bucket=TriageBucket.C,
            amount_diff=abs(cgst - sgst),
            narration=(
                f"CGST (Rs {cgst}) and SGST (Rs {sgst}) must be equal to the exact paisa."
            ),
            bill_id=bill_id,
        )

    if is_rcm:
        if cgst > ZERO or sgst > ZERO:
            _add_ex(
                exceptions,
                code="RCM_DOMESTIC_TAX_HEAD_INVALID",
                severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                bucket=TriageBucket.C,
                amount_diff=cgst + sgst,
                narration="Foreign SaaS Reverse Charge bills cannot carry domestic CGST/SGST.",
                bill_id=bill_id,
            )
        if usd_amount > ZERO:
            if fx_rate <= ZERO:
                _add_ex(
                    exceptions,
                    code="INVALID_FX_RATE",
                    severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                    bucket=TriageBucket.A,
                    amount_diff=usd_amount,
                    narration="Foreign USD bill needs a positive USD-to-INR exchange rate.",
                    bill_id=bill_id,
                )
            else:
                expected_inr = _q(usd_amount * fx_rate)
                if not _is_safe_decimal(expected_inr, MAX_SAFE_MONEY):
                    _add_ex(
                        exceptions,
                        code="NEGATIVE_OR_INVALID_AMOUNT",
                        severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                        bucket=TriageBucket.A,
                        amount_diff=ZERO,
                        narration="USD x FX rate exceeds supported maximum Rupee amount.",
                        bill_id=bill_id,
                    )
                elif expected_inr <= ZERO:
                    _add_ex(
                        exceptions,
                        code="ZERO_OR_NEGATIVE_TOTAL",
                        severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                        bucket=TriageBucket.C,
                        amount_diff=ZERO,
                        narration="Foreign USD bill converts to Rs 0.00 and cannot be booked.",
                        bill_id=bill_id,
                    )
                else:
                    if taxable_value > ZERO and abs(taxable_value - expected_inr) > ROUNDING_TOLERANCE:
                        _add_ex(
                            exceptions,
                            code="BILL_ARITHMETIC_MISMATCH",
                            severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                            bucket=TriageBucket.C,
                            amount_diff=abs(taxable_value - expected_inr),
                            narration=(
                                f"USD {usd_amount} x Rs {fx_rate} = Rs {expected_inr}, which does not "
                                f"match stated INR taxable value Rs {taxable_value}."
                            ),
                            bill_id=bill_id,
                        )
                    if total_amount > ZERO and abs(total_amount - expected_inr) > ROUNDING_TOLERANCE:
                        _add_ex(
                            exceptions,
                            code="BILL_ARITHMETIC_MISMATCH",
                            severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                            bucket=TriageBucket.C,
                            amount_diff=abs(total_amount - expected_inr),
                            narration=(
                                f"USD {usd_amount} x Rs {fx_rate} = Rs {expected_inr}, which does not "
                                f"match stated total Rs {total_amount}."
                            ),
                            bill_id=bill_id,
                        )
                    taxable_value = expected_inr
                    if total_amount == ZERO:
                        total_amount = expected_inr
                    rcm_igst_payable = compute_rcm_igst(usd_amount, fx_rate)
                    igst = rcm_igst_payable
        else:
            if taxable_value <= ZERO and total_amount > ZERO:
                taxable_value = total_amount
            if taxable_value <= ZERO:
                _add_ex(
                    exceptions,
                    code="ZERO_OR_NEGATIVE_TOTAL",
                    severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                    bucket=TriageBucket.C,
                    amount_diff=ZERO,
                    narration="Foreign SaaS RCM bill total must be greater than Rs 0.00.",
                    bill_id=bill_id,
                )
            else:
                expected_rcm_igst = _q(taxable_value * RATE_18)
                if igst > ZERO and abs(igst - expected_rcm_igst) > ROUNDING_TOLERANCE:
                    _add_ex(
                        exceptions,
                        code="BILL_ARITHMETIC_MISMATCH",
                        severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                        bucket=TriageBucket.C,
                        amount_diff=abs(igst - expected_rcm_igst),
                        narration=(
                            f"18% Reverse Charge IGST on Rs {taxable_value} must be "
                            f"Rs {expected_rcm_igst}, not stated IGST Rs {igst}."
                        ),
                        bill_id=bill_id,
                    )
                if total_amount > ZERO:
                    matches_vendor_net = abs(total_amount - taxable_value) <= ROUNDING_TOLERANCE
                    matches_gross = igst > ZERO and abs(total_amount - (taxable_value + igst)) <= ROUNDING_TOLERANCE
                    if not (matches_vendor_net or matches_gross):
                        _add_ex(
                            exceptions,
                            code="BILL_ARITHMETIC_MISMATCH",
                            severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                            bucket=TriageBucket.C,
                            amount_diff=abs(total_amount - taxable_value),
                            narration=(
                                f"Foreign SaaS bill total Rs {total_amount} does not match "
                                f"taxable value Rs {taxable_value}."
                            ),
                            bill_id=bill_id,
                        )
                rcm_igst_payable = expected_rcm_igst
                igst = rcm_igst_payable
                if total_amount == ZERO:
                    total_amount = taxable_value
    else:
        # Domestic bill
        tax_sum = cgst + sgst + igst
        if not norm_vendor_gstin and tax_sum > ZERO:
            _add_ex(
                exceptions,
                code="GST_CHARGED_WITHOUT_VENDOR_GSTIN",
                severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                bucket=TriageBucket.C,
                amount_diff=tax_sum,
                narration=(
                    f"Bill charges Rs {tax_sum} GST without a vendor GSTIN. "
                    "You cannot claim ITC without the supplier's valid 15-digit GSTIN."
                ),
                bill_id=bill_id,
            )

        if taxable_value == ZERO and tax_sum == ZERO and total_amount > ZERO:
            taxable_value = total_amount

        if total_amount <= ZERO:
            _add_ex(
                exceptions,
                code="ZERO_OR_NEGATIVE_TOTAL",
                severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                bucket=TriageBucket.C,
                amount_diff=ZERO,
                narration=f"Bill '{bill_id}' has zero total amount and cannot be booked.",
                bill_id=bill_id,
            )
        else:
            computed_total = taxable_value + tax_sum
            rounding_diff = total_amount - computed_total
            if abs(rounding_diff) > ROUNDING_TOLERANCE:
                _add_ex(
                    exceptions,
                    code="BILL_ARITHMETIC_MISMATCH",
                    severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                    bucket=TriageBucket.C,
                    amount_diff=abs(rounding_diff),
                    narration=(
                        f"Bill math is broken: Taxable Rs {taxable_value} + GST Rs {tax_sum} = "
                        f"Rs {computed_total}, which differs from Total Rs {total_amount} by "
                        f"Rs {abs(rounding_diff)}."
                    ),
                    bill_id=bill_id,
                )
                rounding_diff = ZERO

    tax_total = cgst + sgst + igst

    # Step 5: ITC eligibility (Goods vs Services vs Sec 17(5) Blocked vs Other-State CGST/SGST)
    eligible_goods_itc = ZERO
    eligible_services_itc = ZERO
    blocked_itc = ZERO

    if sec_17_5_blocked:
        blocked_itc = tax_total
        if not draft.founder_approved and tax_total > ZERO:
            _add_ex(
                exceptions,
                code="SEC_17_5_BLOCKED_CREDIT",
                severity=SafeEndState.NEEDS_REVIEW,
                bucket=TriageBucket.C,
                amount_diff=tax_total,
                narration=(
                    f"Food/hospitality/personal expense ({draft.vendor_name or bill_id}): "
                    f"Rs {tax_total} GST is BLOCKED under Section 17(5). Lemon will book the "
                    "expense cleanly without falsely claiming this GST credit — approve to confirm."
                ),
                bill_id=bill_id,
            )
        elif not draft.founder_approved and tax_total == ZERO:
            _add_ex(
                exceptions,
                code="SEC_17_5_BLOCKED_CREDIT",
                severity=SafeEndState.NEEDS_REVIEW,
                bucket=TriageBucket.C,
                amount_diff=ZERO,
                narration=(
                    f"Food/hospitality bill ({draft.vendor_name or bill_id}) flagged under Section 17(5). "
                    "Approve to record as a zero-ITC business expense."
                ),
                bill_id=bill_id,
            )
    elif is_rcm:
        eligible_services_itc = rcm_igst_payable
        if not draft.founder_approved:
            _add_ex(
                exceptions,
                code="FOREIGN_SAAS_RCM_REQUIRED",
                severity=SafeEndState.NEEDS_REVIEW,
                bucket=TriageBucket.C,
                amount_diff=rcm_igst_payable,
                narration=(
                    f"Foreign USD bill ({draft.vendor_name or 'Foreign SaaS'}): confirm FX rate "
                    f"Rs {fx_rate}/USD so Lemon can pay Rs {rcm_igst_payable} 18% Reverse Charge IGST "
                    "in Table 3.1(d) and claim Rs "
                    f"{rcm_igst_payable} back in Table 4(A)(3)."
                ),
                bill_id=bill_id,
            )
    else:
        # Domestic non-blocked ITC check: other-state CGST+SGST is NEVER claimable in brand_state!
        other_state_cgst = (
            bool(vendor_state)
            and norm_brand_state in VALID_STATE_CODES
            and vendor_state != norm_brand_state
            and (cgst + sgst) > ZERO
        )
        if other_state_cgst:
            blocked_itc = cgst + sgst
            _add_ex(
                exceptions,
                code="OTHER_STATE_CGST_SGST_INELIGIBLE",
                severity=SafeEndState.NEEDS_REVIEW,
                bucket=TriageBucket.C,
                amount_diff=blocked_itc,
                narration=(
                    f"Vendor GSTIN state is {vendor_state} while your brand is in {norm_brand_state}, "
                    f"but the vendor charged CGST+SGST (Rs {blocked_itc}). Under Indian GST law, "
                    "another state's CGST/SGST cannot be claimed as ITC unless they reissue with IGST."
                ),
                bill_id=bill_id,
            )
        else:
            if (
                bool(vendor_state)
                and norm_brand_state in VALID_STATE_CODES
                and vendor_state == norm_brand_state
                and igst > ZERO
                and not draft.founder_approved
            ):
                _add_ex(
                    exceptions,
                    code="SAME_STATE_IGST_REVIEW",
                    severity=SafeEndState.NEEDS_REVIEW,
                    bucket=TriageBucket.C,
                    amount_diff=igst,
                    narration=(
                        f"Same-state vendor ({vendor_state}) charged IGST instead of CGST+SGST. "
                        "Verify Place of Supply before claiming."
                    ),
                    bill_id=bill_id,
                )

            if category in GOODS_CATEGORIES:
                eligible_goods_itc = tax_total
            elif category == ExpenseCategory.OTHER_OVERHEAD and clean_hsn and not clean_hsn.startswith("99"):
                eligible_goods_itc = tax_total
            else:
                eligible_services_itc = tax_total
                if category == ExpenseCategory.OTHER_OVERHEAD and not clean_hsn and tax_total > ZERO:
                    warnings.append(
                        "HSN/SAC missing on overhead bill; parked conservatively under Services ITC."
                    )

    # Step 6: Rule 36(2) mandatory documentary checks (NOT bypassable if blank/corrupt!)
    if not draft.vendor_name.strip():
        _add_ex(
            exceptions,
            code="MISSING_VENDOR_NAME",
            severity=SafeEndState.NEEDS_REVIEW,
            bucket=TriageBucket.C,
            amount_diff=total_amount,
            narration="Vendor name is missing. Enter the supplier name before booking.",
            bill_id=bill_id,
        )

    if not norm_invoice_no or "?" in norm_invoice_no or "UNCLEAR" in norm_invoice_no.upper():
        _add_ex(
            exceptions,
            code="UNCLEAR_INVOICE_NO",
            severity=SafeEndState.NEEDS_REVIEW,
            bucket=TriageBucket.C,
            amount_diff=tax_total,
            narration=(
                f"Invoice number '{norm_invoice_no or 'MISSING'}' is smudged or missing. "
                "Fix the exact invoice number so GSTR-2B matching works cleanly."
            ),
            bill_id=bill_id,
        )

    if draft.invoice_date is None:
        _add_ex(
            exceptions,
            code="MISSING_INVOICE_DATE",
            severity=SafeEndState.NEEDS_REVIEW,
            bucket=TriageBucket.C,
            amount_diff=tax_total,
            narration="Invoice date is missing. Enter the date printed on the bill.",
            bill_id=bill_id,
        )

    if draft.confidence < CONFIDENCE_AUTO_APPROVE_THRESHOLD and not draft.founder_approved:
        conf_pct = _q(draft.confidence * HUNDRED)
        _add_ex(
            exceptions,
            code="LOW_EXTRACTION_CONFIDENCE",
            severity=SafeEndState.NEEDS_REVIEW,
            bucket=TriageBucket.C,
            amount_diff=total_amount,
            narration=(
                f"Scan confidence is {conf_pct}% (below Lemon's 90% auto-book threshold). "
                "Verify the numbers against the original photo and click Approve."
            ),
            bill_id=bill_id,
        )

    if not is_rcm and not norm_vendor_gstin and tax_total == ZERO and not draft.founder_approved:
        _add_ex(
            exceptions,
            code="UNREGISTERED_VENDOR_NO_ITC",
            severity=SafeEndState.NEEDS_REVIEW,
            bucket=TriageBucket.C,
            amount_diff=ZERO,
            narration=(
                "No vendor GSTIN on this bill (Rs 0.00 GST credit). Approve to book as an "
                "unregistered vendor expense."
            ),
            bill_id=bill_id,
        )

    if draft.tax_classifier_needs_review and not draft.founder_approved:
        _add_ex(
            exceptions,
            code="TAX_CLASSIFICATION_NEEDS_REVIEW",
            severity=SafeEndState.NEEDS_REVIEW,
            bucket=TriageBucket.C,
            amount_diff=tax_total,
            narration=(
                draft.tax_classifier_reason
                or "Expense category or tax treatment needs CA/founder confirmation before claiming ITC."
            ),
            bill_id=bill_id,
        )

    # Effective GST slab sanity check on non-RCM taxed bills
    if not is_rcm and taxable_value > ZERO and tax_total > ZERO and not draft.founder_approved:
        eff_pct = (tax_total * HUNDRED) / taxable_value
        min_diff = min(abs(eff_pct - slab) for slab in STANDARD_GST_SLABS_PCT)
        if min_diff > RATE_TOLERANCE_PCT:
            _add_ex(
                exceptions,
                code="UNUSUAL_EFFECTIVE_GST_RATE",
                severity=SafeEndState.NEEDS_REVIEW,
                bucket=TriageBucket.C,
                amount_diff=tax_total,
                narration=(
                    f"Effective GST rate is {_q(eff_pct)}%, which does not match a standard "
                    "GST 2.0 slab (5%, 18%, 40%). Double-check the tax breakup."
                ),
                bill_id=bill_id,
            )

    # Step 7: Sec 194C advisory on Meta India / Domestic Agencies / Freight
    tds_194c_advisory = ""
    if category == ExpenseCategory.META_ADS_SERVICE and not is_rcm:
        if taxable_value > TDS_194C_SINGLE_THRESHOLD:
            tds_194c_advisory = (
                f"Domestic Meta/Ad invoice (Rs {taxable_value} > Rs 30,000): check Sec 194C 2% TDS "
                "(1% if individual/HUF) on taxable value before GST — NO Reverse Charge GST."
            )
        else:
            tds_194c_advisory = (
                "Domestic Meta India forward-charge GST (NOT Reverse Charge). "
                "Track FY cumulative ad spend: once > Rs 1,00,000, deduct 2% Sec 194C TDS."
            )

    # Step 8: Resolve safe end-state & book to strict Dr == Cr Ledger ONLY if AUTO_VERIFIED
    has_block = any(e.severity == SafeEndState.HARD_INTEGRITY_BLOCK for e in exceptions)
    has_review = any(e.severity == SafeEndState.NEEDS_REVIEW for e in exceptions)
    if has_block:
        safe_end_state = SafeEndState.HARD_INTEGRITY_BLOCK
    elif has_review:
        safe_end_state = SafeEndState.NEEDS_REVIEW
    else:
        safe_end_state = SafeEndState.AUTO_VERIFIED

    posted_to_ledger = False
    if safe_end_state == SafeEndState.AUTO_VERIFIED and not _skip_ledger_post:
        post_dt = booking_date or draft.invoice_date or default_today_ist()
        exp_acct = EXPENSE_ACCOUNT_MAP[category]
        if is_rcm:
            if taxable_value > ZERO:
                active_ledger.journal(
                    post_dt,
                    f"Foreign SaaS bill {bill_id} ({draft.vendor_name.strip()})",
                    **{
                        exp_acct: taxable_value,
                        "Vendor_Accounts_Payable": -taxable_value,
                    },
                )
            if rcm_igst_payable > ZERO:
                active_ledger.journal(
                    post_dt,
                    f"Foreign SaaS 18% RCM IGST & ITC {bill_id}",
                    Input_GST_ITC_Services_RCM=rcm_igst_payable,
                    Output_RCM_IGST_Payable=-rcm_igst_payable,
                )
        elif sec_17_5_blocked:
            active_ledger.journal(
                post_dt,
                f"Sec 17(5) blocked bill {bill_id} ({draft.vendor_name.strip()})",
                **{
                    exp_acct: total_amount,
                    "Vendor_Accounts_Payable": -total_amount,
                },
            )
        elif blocked_itc > ZERO:
            entries: dict[str, Decimal] = {
                exp_acct: taxable_value,
                "Expense_Ineligible_Other_State_GST": blocked_itc,
                "Vendor_Accounts_Payable": -total_amount,
            }
            if rounding_diff != ZERO:
                entries["Rounding_Off"] = rounding_diff
            active_ledger.journal(
                post_dt,
                f"Other-state GST bill (ineligible ITC) {bill_id}",
                **entries,
            )
        else:
            entries = {
                exp_acct: taxable_value,
                "Vendor_Accounts_Payable": -total_amount,
            }
            if eligible_goods_itc > ZERO:
                entries["Input_GST_ITC_Goods"] = eligible_goods_itc
            elif eligible_services_itc > ZERO:
                entries["Input_GST_ITC_Services"] = eligible_services_itc
            if rounding_diff != ZERO:
                entries["Rounding_Off"] = rounding_diff
            active_ledger.journal(
                post_dt,
                f"Purchase bill {bill_id} ({draft.vendor_name.strip()})",
                **entries,
            )
        posted_to_ledger = True

    if safe_end_state == SafeEndState.HARD_INTEGRITY_BLOCK:
        summary = (
            f"Blocked: {exceptions[0].narration}"
            if exceptions
            else "Blocked due to integrity check failure."
        )
    elif safe_end_state == SafeEndState.NEEDS_REVIEW:
        summary = (
            f"Needs your check: {exceptions[0].narration}"
            if exceptions
            else "Queued for founder review."
        )
    elif sec_17_5_blocked:
        summary = (
            f"Verified & booked as Sec 17(5) expense (Rs {total_amount}); "
            f"Rs {blocked_itc} GST credit safely blocked."
        )
    elif is_rcm:
        summary = (
            f"Verified Foreign SaaS RCM bill: Rs {taxable_value} expense, "
            f"Rs {rcm_igst_payable} Reverse Charge IGST payable & claimable back as Services ITC."
        )
    elif eligible_goods_itc > ZERO:
        summary = (
            f"Verified & booked: Rs {taxable_value} expense + Rs {eligible_goods_itc} "
            "claimable Goods GST credit."
        )
    elif eligible_services_itc > ZERO:
        summary = (
            f"Verified & booked: Rs {taxable_value} expense + Rs {eligible_services_itc} "
            "claimable Services GST credit."
        )
    else:
        summary = f"Verified & booked Rs {total_amount} expense (Rs 0.00 GST credit)."

    if draft.ai_note and safe_end_state != SafeEndState.AUTO_VERIFIED:
        summary = f"{draft.ai_note} {summary}"

    return PurchaseBillResult(
        bill_id=bill_id,
        safe_end_state=safe_end_state,
        posted_to_ledger=posted_to_ledger,
        founder_approved=draft.founder_approved,
        source=draft.source,
        filename=draft.filename,
        extractor_mode=draft.extractor_mode,
        confidence=_q(draft.confidence),
        ai_cost_inr=draft.ai_cost_inr,
        vendor_name=draft.vendor_name.strip(),
        vendor_gstin=norm_vendor_gstin,
        vendor_gstin_valid=vendor_gstin_valid,
        vendor_state=vendor_state,
        invoice_no=norm_invoice_no,
        invoice_date=draft.invoice_date,
        hsn_or_sac=clean_hsn,
        description=draft.description.strip(),
        category=category,
        currency=(draft.currency or "INR").strip().upper(),
        usd_amount=usd_amount,
        fx_rate=fx_rate,
        fx_rate_source=draft.fx_rate_source,
        fx_rate_date=draft.fx_rate_date,
        taxable_value=taxable_value,
        cgst=cgst,
        sgst=sgst,
        igst=igst,
        total_amount=total_amount,
        rounding_diff=rounding_diff,
        is_rcm=is_rcm,
        rcm_igst_payable=rcm_igst_payable,
        sec_17_5_blocked=sec_17_5_blocked,
        eligible_goods_itc=eligible_goods_itc,
        eligible_services_itc=eligible_services_itc,
        blocked_itc=blocked_itc,
        tds_194c_advisory=tds_194c_advisory,
        plain_english_summary=summary,
        exceptions=tuple(exceptions),
        warnings=tuple(warnings),
        vouchers_posted=len(active_ledger.vouchers) - vouchers_before,
        trial_balance=active_ledger.trial_balance(),
    )


def reconcile_purchase_bill_batch(
    drafts: list[PurchaseBillDraft],
    *,
    brand_state: str = "MH",
    brand_gstin: str = "",
    booking_date: date | None = None,
) -> PurchaseBillBatchResult:
    """Verify a batch of scattered purchase bills, prevent duplicates, and build Dr==Cr books."""
    ledger = Ledger()
    results: list[PurchaseBillResult] = []
    all_exceptions: list[ReconciliationException] = []
    seen_invoice_keys: set[tuple[str, str, str]] = set()

    auto_cnt = 0
    review_cnt = 0
    block_cnt = 0
    posted_cnt = 0
    total_posted_expense = ZERO
    verified_goods_itc = ZERO
    verified_services_itc = ZERO
    verified_rcm_igst = ZERO
    pending_review_itc = ZERO
    blocked_sec_17_5_itc = ZERO
    total_ai_cost = ZERO

    for idx, draft in enumerate(drafts, start=1):
        work_draft = (
            draft
            if draft.bill_id.strip()
            else draft.model_copy(update={"bill_id": f"BILL-{idx:02d}"})
        )
        vendor_key = (
            work_draft.vendor_gstin.strip().upper()
            or " ".join(work_draft.vendor_name.strip().upper().split())
        )
        inv_key = work_draft.invoice_no.strip().upper()
        if work_draft.invoice_date is not None:
            dt = work_draft.invoice_date
            start_yr = dt.year if dt.month >= 4 else dt.year - 1
            fy_key = f"{start_yr:04d}-{(start_yr + 1) % 100:02d}"
        else:
            fy_key = ""
        is_dup = bool(
            vendor_key
            and inv_key
            and "?" not in inv_key
            and "UNCLEAR" not in inv_key
            and (vendor_key, inv_key, fy_key) in seen_invoice_keys
        )

        if is_dup:
            # Evaluate without posting so we preserve metadata but block duplicate booking
            res = verify_and_book_purchase_bill(
                work_draft,
                brand_state=brand_state,
                brand_gstin=brand_gstin,
                booking_date=booking_date,
                ledger=ledger,
                _skip_ledger_post=True,
            )
            dup_ex = ReconciliationException(
                source="purchase_bills",
                code="DUPLICATE_PURCHASE_BILL",
                severity=SafeEndState.NEEDS_REVIEW,
                bucket=TriageBucket.C,
                amount_diff=res.total_amount,
                narration=(
                    f"Duplicate bill skipped: '{res.invoice_no}' from '{res.vendor_name}' "
                    "already exists in this batch. Lemon prevented double-claiming ITC."
                ),
                metadata={"bill_id": res.bill_id},
            )
            res_state = (
                SafeEndState.HARD_INTEGRITY_BLOCK
                if res.safe_end_state == SafeEndState.HARD_INTEGRITY_BLOCK
                else SafeEndState.NEEDS_REVIEW
            )
            res = res.model_copy(
                update={
                    "safe_end_state": res_state,
                    "posted_to_ledger": False,
                    "vouchers_posted": 0,
                    "exceptions": (dup_ex,) + res.exceptions,
                    "plain_english_summary": f"Skipped duplicate bill: {dup_ex.narration}",
                    "trial_balance": ledger.trial_balance(),
                }
            )
        else:
            res = verify_and_book_purchase_bill(
                work_draft,
                brand_state=brand_state,
                brand_gstin=brand_gstin,
                booking_date=booking_date,
                ledger=ledger,
            )
            if (
                res.posted_to_ledger
                and vendor_key
                and inv_key
                and "?" not in inv_key
                and "UNCLEAR" not in inv_key
            ):
                seen_invoice_keys.add((vendor_key, inv_key, fy_key))

        results.append(res)
        all_exceptions.extend(res.exceptions)
        total_ai_cost += res.ai_cost_inr

        if res.safe_end_state == SafeEndState.AUTO_VERIFIED:
            auto_cnt += 1
        elif res.safe_end_state == SafeEndState.HARD_INTEGRITY_BLOCK:
            block_cnt += 1
        else:
            review_cnt += 1

        if not is_dup:
            if res.sec_17_5_blocked and res.safe_end_state != SafeEndState.HARD_INTEGRITY_BLOCK:
                blocked_sec_17_5_itc += res.blocked_itc
            if res.posted_to_ledger:
                posted_cnt += 1
                total_posted_expense += res.taxable_value if not res.sec_17_5_blocked else res.total_amount
                verified_goods_itc += res.eligible_goods_itc
                verified_services_itc += res.eligible_services_itc
                verified_rcm_igst += res.rcm_igst_payable
            elif res.safe_end_state == SafeEndState.NEEDS_REVIEW:
                pending_review_itc += res.eligible_goods_itc + res.eligible_services_itc

    if block_cnt > 0:
        batch_state = SafeEndState.HARD_INTEGRITY_BLOCK
    elif review_cnt > 0 or len(results) == 0:
        batch_state = SafeEndState.NEEDS_REVIEW
    else:
        batch_state = SafeEndState.AUTO_VERIFIED

    # Strip per-bill cumulative trial_balance payloads from batch wrapper to keep JSON concise
    compact_bills = tuple(r.model_copy(update={"trial_balance": ()}) for r in results)

    return PurchaseBillBatchResult(
        safe_end_state=batch_state,
        total_bills=len(compact_bills),
        auto_verified_count=auto_cnt,
        needs_review_count=review_cnt,
        hard_blocked_count=block_cnt,
        posted_bills_count=posted_cnt,
        total_posted_expense=_q(total_posted_expense),
        verified_goods_itc=_q(verified_goods_itc),
        verified_services_itc=_q(verified_services_itc),
        verified_rcm_igst_payable=_q(verified_rcm_igst),
        pending_review_itc=_q(pending_review_itc),
        blocked_sec_17_5_itc=_q(blocked_sec_17_5_itc),
        total_ai_cost_inr=total_ai_cost,
        bills=compact_bills,
        exceptions=tuple(all_exceptions),
        vouchers_posted=len(ledger.vouchers),
        vouchers=tuple(ledger.vouchers),
        trial_balance=ledger.trial_balance(),
    )
