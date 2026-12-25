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
from collections.abc import Callable
from datetime import date
from decimal import Decimal
from typing import Any

from src.engine.autopilot import (
    CREDIT_NOTE_CODE,
    HELD_CODE,
    is_tampered,
    number_note,
    plain_reason,
    settle_questions,
)
from src.engine.gst import (
    VALID_STATE_CODES,
    _is_safe_decimal,
    _q,
    _q_fx,
    compute_rcm_igst,
    format_fx_rate,
    format_inr,
    validate_gstin,
)
from src.engine.ledger import Ledger
from src.engine.reverse_charge import (
    ReverseChargeFinding,
    detect_reverse_charge,
    reverse_charge_tax,
)
from src.ingest.second_look import INVOICE_DATE, INVOICE_NO, TOTAL, VENDOR_GSTIN, VENDOR_NAME
from src.ingest.shopify_csv import normalize_state_code
from src.schemas.bills import (
    SELL_OR_USE_QUESTION,
    STANDARD_GST_SLABS_PCT,
    SUPPORTED_FOREIGN_CURRENCIES,
    is_credit_note_title,
)
from src.schema import (
    ExpenseCategory,
    MAX_SAFE_MONEY,
    PurchaseBillBatchResult,
    PurchaseBillDraft,
    PurchaseBillResult,
    ReconciliationException,
    ReverseChargeKind,
    SafeEndState,
    TriageBucket,
    default_today_ist,
)

ZERO = Decimal("0.00")
ONE = Decimal("1.00")
HUNDRED = Decimal("100")
RATE_18 = Decimal("0.18")
CONFIDENCE_AUTO_APPROVE_THRESHOLD = Decimal("0.90")
# The question for each detail of a photo that only one reader saw: its code, and how Lemon shows
# what it read.
_UNCONFIRMED: dict[str, tuple[str, Callable[[PurchaseBillDraft], str]]] = {
    INVOICE_DATE: (
        "DATE_NOT_CONFIRMED",
        lambda draft: f"the date {draft.invoice_date:%d-%m-%Y}" if draft.invoice_date else "no date",
    ),
    INVOICE_NO: ("BILL_NUMBER_NOT_CONFIRMED", lambda draft: f"the bill number {draft.invoice_no}"),
    VENDOR_NAME: (
        "SUPPLIER_NAME_NOT_CONFIRMED",
        lambda draft: f"the supplier's name {draft.vendor_name}",
    ),
    TOTAL: (
        "TOTAL_NOT_CONFIRMED",
        lambda draft: "a total of "
        + (
            f"{draft.currency} {draft.usd_amount}"
            if draft.usd_amount > ZERO
            else format_inr(draft.total_amount)
        ),
    ),
    VENDOR_GSTIN: (
        "GST_NUMBER_NOT_CONFIRMED",
        lambda draft: f"the supplier's GST number {draft.vendor_gstin}",
    ),
}
COMPARE_IT = "Compare it with the bill, correct it if it is wrong, and save."
UNCONFIRMED_CODES = frozenset(code for code, _ in _UNCONFIRMED.values())
ROUNDING_TOLERANCE = Decimal("0.05")
RUPEE_ROUNDING = Decimal("1.00")
MAX_PRINTED_ROUND_OFF = Decimal("10.00")
RATE_TOLERANCE_PCT = Decimal("1.50")
TDS_194C_SINGLE_THRESHOLD = Decimal("30000.00")
FX_DIFF_MAX_RATIO = Decimal("0.15")
MIN_PLAUSIBLE_FX_RATE = Decimal("10.00")
MAX_PLAUSIBLE_FX_RATE = Decimal("1000.00")

MIN_GST_DATE = date(2017, 7, 1)
MAX_GST_DATE = date(2100, 12, 31)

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
CONFIRMED_CATEGORIES = frozenset(
    {
        ExpenseCategory.INVENTORY_GOODS,
        ExpenseCategory.PACKAGING_GOODS,
        ExpenseCategory.META_ADS_SERVICE,
        ExpenseCategory.LOGISTICS_SERVICE,
        ExpenseCategory.PAYMENT_GATEWAY_SERVICE,
    }
)
RCM_SKIP_DETECTION_CATEGORIES = frozenset(
    {
        ExpenseCategory.INVENTORY_GOODS,
        ExpenseCategory.PACKAGING_GOODS,
        ExpenseCategory.META_ADS_SERVICE,
        ExpenseCategory.PAYMENT_GATEWAY_SERVICE,
    }
)
SELF_INVOICE_RCM_KINDS = frozenset(
    {
        ReverseChargeKind.LEGAL,
        ReverseChargeKind.COMMERCIAL_RENT,
        ReverseChargeKind.RESIDENTIAL_RENT,
        ReverseChargeKind.SECURITY,
    }
)
PACKAGING_HSN_PREFIXES = ("4819", "4808", "3923", "3919", "4821")
# Machines, computers, cameras and furniture: bought to use, not to sell or to pack with.
EQUIPMENT_HSN_PREFIXES = ("84", "85", "90", "94")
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
    extra_meta: dict[str, Any] | None = None,
) -> None:
    meta: dict[str, Any] = {"bill_id": bill_id}
    if extra_meta:
        meta.update(extra_meta)
    exceptions.append(
        ReconciliationException(
            source="purchase_bills",
            code=code,
            severity=severity,
            bucket=bucket,
            amount_diff=_q(amount_diff),
            narration=narration,
            metadata=meta,
        )
    )


def itc_claim_deadline(invoice_date: date) -> date:
    """Return the Section 16(4) ITC claim deadline (30 November after the invoice FY)."""
    if invoice_date.month >= 4:
        return date(invoice_date.year + 1, 11, 30)
    return date(invoice_date.year, 11, 30)


def _confirmed_category(draft: PurchaseBillDraft) -> ExpenseCategory | None:
    raw = (
        draft.founder_category
        if draft.founder_category is not None
        else (draft.category_hint if draft.founder_approved else None)
    )
    return raw if raw in CONFIRMED_CATEGORIES else None


def _classify_bill(
    draft: PurchaseBillDraft,
    vendor_gstin_valid: bool,
    warnings: list[str],
) -> tuple[ExpenseCategory, bool]:
    """Deterministically classify expense bucket and Sec 17(5) ITC block."""
    _ = vendor_gstin_valid
    haystack = " ".join(
        [
            draft.vendor_name,
            draft.description,
            draft.filename,
        ]
    )
    hsn = re.sub(r"[^0-9]", "", draft.hsn_or_sac or "")
    if hsn in BLOCKED_SAC_CODES:
        return ExpenseCategory.BLOCKED_SEC_17_5, True

    founder_cat = draft.founder_category
    if founder_cat in CONFIRMED_CATEGORIES:
        if BLOCKED_KEYWORD_RE.search(haystack):
            warnings.append(
                "You marked this as a business cost. GST on food, drinks or personal use cannot be claimed."
            )
        return founder_cat, False
    if founder_cat == ExpenseCategory.BLOCKED_SEC_17_5:
        return ExpenseCategory.BLOCKED_SEC_17_5, True
    if (
        draft.sec_17_5_hint
        or draft.category_hint == ExpenseCategory.BLOCKED_SEC_17_5
    ):
        return ExpenseCategory.BLOCKED_SEC_17_5, True
    if founder_cat == ExpenseCategory.OTHER_OVERHEAD:
        if BLOCKED_KEYWORD_RE.search(haystack):
            return ExpenseCategory.BLOCKED_SEC_17_5, True
        return ExpenseCategory.OTHER_OVERHEAD, False

    approved_hint_confirmed = (
        draft.founder_approved
        and draft.founder_category is None
        and draft.category_hint in CONFIRMED_CATEGORIES
    )

    # Authoritative HSN / SAC codes win over free-text keywords (e.g. 481910 cartons)
    if hsn.startswith(("998365", "998361")):
        return ExpenseCategory.META_ADS_SERVICE, False
    if hsn.startswith(("9965", "9967", "9968")):
        return ExpenseCategory.LOGISTICS_SERVICE, False
    if hsn.startswith(("997159", "997158", "9971")):
        return ExpenseCategory.PAYMENT_GATEWAY_SERVICE, False
    if hsn.startswith(PACKAGING_HSN_PREFIXES):
        return ExpenseCategory.PACKAGING_GOODS, False
    if hsn.startswith("4820"):
        return ExpenseCategory.OTHER_OVERHEAD, False  # registers and notebooks, not stock
    if hsn.startswith(GOODS_HSN_PREFIXES):
        return ExpenseCategory.INVENTORY_GOODS, False

    # A courier's bill stays a courier's bill, even when it names the food in the parcel.
    if LOGISTICS_RE.search(draft.vendor_name) and not BLOCKED_KEYWORD_RE.search(draft.vendor_name):
        return ExpenseCategory.LOGISTICS_SERVICE, False

    # Sec 17(5) hospitality/personal keyword block beats weak hints/keywords
    if BLOCKED_KEYWORD_RE.search(haystack):
        if approved_hint_confirmed:
            warnings.append(
                "You marked this as a business cost. GST on food, drinks or personal use cannot be claimed."
            )
        else:
            return ExpenseCategory.BLOCKED_SEC_17_5, True

    # Respect explicit domestic category hint if provided (except weak OTHER_OVERHEAD)
    if draft.category_hint and draft.category_hint not in {
        ExpenseCategory.FOREIGN_SAAS_RCM,
        ExpenseCategory.BLOCKED_SEC_17_5,
        ExpenseCategory.OTHER_OVERHEAD,
    }:
        return draft.category_hint, False

    # Keyword fallbacks when no definitive Goods/Service HSN/SAC matched
    if META_INDIA_RE.search(haystack):
        return ExpenseCategory.META_ADS_SERVICE, False
    if LOGISTICS_RE.search(haystack):
        return ExpenseCategory.LOGISTICS_SERVICE, False
    if GATEWAY_RE.search(haystack):
        return ExpenseCategory.PAYMENT_GATEWAY_SERVICE, False
    if hsn.startswith(EQUIPMENT_HSN_PREFIXES):
        # A "label printer" is a machine, not packaging. The printed code beats the words.
        return ExpenseCategory.OTHER_OVERHEAD, False
    if PACKAGING_RE.search(haystack):
        return ExpenseCategory.PACKAGING_GOODS, False
    if INVENTORY_RE.search(haystack):
        return ExpenseCategory.INVENTORY_GOODS, False

    return draft.category_hint or ExpenseCategory.OTHER_OVERHEAD, False


def is_supplier_credit_note(draft: PurchaseBillDraft) -> bool:
    return draft.is_credit_note or is_credit_note_title(draft.raw_excerpt)


def verify_and_book_purchase_bill(
    draft: PurchaseBillDraft,
    *,
    brand_state: str = "MH",
    brand_gstin: str = "",
    booking_date: date | None = None,
    ledger: Ledger | None = None,
    today: date | None = None,
    _skip_ledger_post: bool = False,
) -> PurchaseBillResult:
    """Verify one bill or supplier credit note, and post it to the ledger if nothing is open."""
    active_ledger = ledger if ledger is not None else Ledger()
    if not is_supplier_credit_note(draft):
        return _verify_bill(
            draft,
            brand_state=brand_state,
            brand_gstin=brand_gstin,
            booking_date=booking_date,
            ledger=active_ledger,
            today=today,
            _skip_ledger_post=_skip_ledger_post,
        )
    # A credit note is a bill the other way round. It passes the same checks as the bill it
    # corrects, and then every amount and every ledger line changes sign.
    side_ledger = Ledger()
    printed = _verify_bill(
        draft.model_copy(
            update={
                **{name: abs(getattr(draft, name)) for name in _NOTE_AMOUNT_FIELDS},
                "round_off": -draft.round_off if draft.total_amount < ZERO else draft.round_off,
            }
        ),
        brand_state=brand_state,
        brand_gstin=brand_gstin,
        booking_date=booking_date,
        ledger=side_ledger,
        today=today,
        _skip_ledger_post=_skip_ledger_post,
        is_note=True,
    )
    for voucher in side_ledger.vouchers:
        active_ledger.journal(
            voucher.posting_date,
            f"Supplier credit note {printed.bill_id} ({printed.vendor_name})",
            **{line.account: line.cr - line.dr for line in voucher.lines},
        )
    credit = _q(printed.eligible_goods_itc + printed.eligible_services_itc)
    cost = _q(abs(printed.total_amount) - credit)
    summary = (
        f"Supplier credit note booked: your cost is {format_inr(cost)} lower and your GST credit "
        f"is {format_inr(credit)} lower."
        if printed.safe_end_state == SafeEndState.AUTO_VERIFIED
        else printed.plain_english_summary
    )
    return printed.model_copy(
        update={
            **{name: -getattr(printed, name) for name in _NOTE_RESULT_FIELDS},
            "is_credit_note": True,
            "tds_194c_advisory": "",
            "plain_english_summary": summary,
            "trial_balance": active_ledger.trial_balance(),
        }
    )


_NOTE_AMOUNT_FIELDS = (
    "taxable_value", "cgst", "sgst", "igst", "total_amount", "usd_amount", "other_charges",
)  # fmt: skip
_NOTE_RESULT_FIELDS = (
    "taxable_value", "cgst", "sgst", "igst", "total_amount", "usd_amount", "round_off",
    "other_charges", "rounding_diff", "rcm_igst_payable", "rcm_cgst_payable", "rcm_sgst_payable",
    "eligible_goods_itc", "eligible_services_itc", "blocked_itc",
)  # fmt: skip


def _verify_bill(
    draft: PurchaseBillDraft,
    *,
    brand_state: str,
    brand_gstin: str,
    booking_date: date | None,
    ledger: Ledger,
    today: date | None,
    _skip_ledger_post: bool,
    is_note: bool = False,
) -> PurchaseBillResult:
    """All checks on one document with positive amounts, and its ledger lines."""
    active_ledger = ledger
    vouchers_before = len(active_ledger.vouchers)
    bill_id = (draft.bill_id or draft.invoice_no or "BILL-01").strip()
    norm_brand_state = normalize_state_code(brand_state)
    norm_brand_gstin = brand_gstin.strip().upper()
    norm_vendor_gstin = draft.vendor_gstin.strip().upper()
    norm_invoice_no = draft.invoice_no.strip()
    clean_hsn = re.sub(r"[^0-9]", "", draft.hsn_or_sac or "")
    resolved_today = today or default_today_ist()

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
    if any(
        not _is_safe_decimal(val, MAX_SAFE_MONEY)
        for val in (draft.round_off, draft.other_charges)
    ):
        has_bad_number = True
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

    if is_tampered(draft):
        # Approving never gets past this one: the page itself tries to steer whoever reads it.
        _add_ex(
            exceptions,
            code="TAMPERED_DOCUMENT",
            severity=SafeEndState.HARD_INTEGRITY_BLOCK,
            bucket=TriageBucket.C,
            amount_diff=draft.total_amount,
            narration=(
                "This file has hidden text that tries to make Lemon approve it. Do not pay it. "
                "Remove it, and ask the supplier for the bill again on a number you know. If the "
                "bill is real, type it in by hand."
            ),
            bill_id=bill_id,
        )
    if draft.held_by_founder and not draft.founder_approved:
        _add_ex(
            exceptions,
            code=HELD_CODE,
            severity=SafeEndState.NEEDS_REVIEW,
            bucket=TriageBucket.C,
            amount_diff=draft.total_amount,
            narration="You took this bill out of your books. Approve it to put it back.",
            bill_id=bill_id,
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

    if draft.invoice_date is not None and draft.invoice_date > resolved_today:
        _add_ex(
            exceptions,
            code="FUTURE_INVOICE_DATE",
            severity=SafeEndState.HARD_INTEGRITY_BLOCK,
            bucket=TriageBucket.C,
            amount_diff=ZERO,
            narration=(
                f"The bill date {draft.invoice_date.isoformat()} is in the future. "
                "Check the date on the bill."
            ),
            bill_id=bill_id,
        )

    # Step 2: GSTIN Mod-36 checksum & self-GSTIN check
    vendor_gstin_valid = False
    vendor_state = ""
    if norm_vendor_gstin:
        gstin_res = validate_gstin(norm_vendor_gstin)
        vendor_gstin_valid = gstin_res.valid
        advice = f"{gstin_res.error} Correct it, so that you can claim the credit."
        if draft.known_gstin:
            advice = (
                f"This supplier's other bills show {draft.known_gstin}. Compare that with this bill."
            )
        if not gstin_res.valid:
            if draft.claim_credit:
                _add_ex(
                    exceptions,
                    code="INVALID_VENDOR_GSTIN",
                    severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                    bucket=TriageBucket.C,
                    amount_diff=draft.total_amount,
                    narration=(
                        f"The supplier's GST number {norm_vendor_gstin} is not right. {advice}"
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
                        f"The supplier's GST number on this bill is your own ({norm_vendor_gstin}). "
                        "Enter the supplier's number. A bill you wrote yourself gives no credit."
                    ),
                    bill_id=bill_id,
                )
    if not vendor_state and draft.place_of_supply.strip():
        pos_norm = normalize_state_code(draft.place_of_supply)
        if pos_norm in VALID_STATE_CODES:
            vendor_state = pos_norm

    taxable_value = _q(draft.taxable_value)
    cgst = _q(draft.cgst)
    sgst = _q(draft.sgst)
    igst = _q(draft.igst)
    printed_cgst = cgst
    printed_sgst = sgst
    printed_igst = igst
    total_amount = _q(draft.total_amount)
    currency = (draft.currency or "INR").strip().upper() or "INR"
    usd_amount = _q(draft.usd_amount) if currency != "INR" else ZERO
    unsupported_currency = (
        currency != "INR" and currency not in SUPPORTED_FOREIGN_CURRENCIES
    )
    fx_rate = _q_fx(draft.fx_rate)
    round_off = _q(draft.round_off)
    other_charges = _q(draft.other_charges)
    printed_tax = _q(cgst + sgst + igst)
    base_without_gst = _q(taxable_value + other_charges + round_off)
    if base_without_gst > ZERO and abs(_q(total_amount - base_without_gst)) <= RUPEE_ROUNDING:
        gst_charged = ZERO
    else:
        gst_charged = printed_tax

    # Step 3: Deterministic classification and reverse-charge decision
    confirmed_category = _confirmed_category(draft)
    category, sec_17_5_blocked = _classify_bill(draft, vendor_gstin_valid, warnings)

    rcm_kind = ReverseChargeKind.NONE
    is_rcm = False
    foreign_rcm = False
    domestic_rcm_applied = False
    rcm_pending_answer = False
    rcm_finding: ReverseChargeFinding | None = None
    rcm_cgst_payable = ZERO
    rcm_sgst_payable = ZERO
    rcm_igst_payable = ZERO
    rcm_rate_pct = ZERO
    rcm_tax_total = ZERO
    printed_reverse_charge = draft.reverse_charge_printed

    if unsupported_currency:
        foreign_rcm = True
        rcm_kind = ReverseChargeKind.IMPORT_OF_SERVICES
    elif not sec_17_5_blocked:
        if draft.rcm_choice is not None:
            if draft.rcm_choice == ReverseChargeKind.NONE:
                rcm_kind = ReverseChargeKind.NONE
            elif draft.rcm_choice == ReverseChargeKind.IMPORT_OF_SERVICES:
                foreign_rcm = True
                rcm_kind = ReverseChargeKind.IMPORT_OF_SERVICES
            else:
                rcm_kind = draft.rcm_choice
        else:
            foreign_haystack = " ".join(
                [draft.vendor_name, draft.description, draft.filename]
            )
            foreign_path = (not vendor_gstin_valid) and (
                currency != "INR"
                or bool(FOREIGN_SAAS_VENDOR_RE.search(foreign_haystack))
                or draft.category_hint == ExpenseCategory.FOREIGN_SAAS_RCM
                or draft.founder_category == ExpenseCategory.FOREIGN_SAAS_RCM
            )
            if foreign_path:
                foreign_rcm = True
                rcm_kind = ReverseChargeKind.IMPORT_OF_SERVICES
            else:
                if confirmed_category not in RCM_SKIP_DETECTION_CATEGORIES:
                    rcm_finding = detect_reverse_charge(
                        vendor_name=draft.vendor_name,
                        description=draft.description,
                        sac=clean_hsn,
                        vendor_registered=vendor_gstin_valid,
                        gst_charged=gst_charged,
                        invoice_date=draft.invoice_date,
                        reverse_charge_printed=printed_reverse_charge,
                        expense_bucket_hint=draft.expense_bucket_hint,
                    )
                    if rcm_finding is not None:
                        rcm_kind = rcm_finding.kind
                if (
                    rcm_kind == ReverseChargeKind.NONE
                    and draft.is_rcm_hint
                    and not vendor_gstin_valid
                ):
                    foreign_rcm = True
                    rcm_kind = ReverseChargeKind.IMPORT_OF_SERVICES

    if rcm_kind not in {ReverseChargeKind.NONE, ReverseChargeKind.IMPORT_OF_SERVICES}:
        if rcm_finding is not None and rcm_finding.needs_answer and draft.rcm_choice is None:
            rcm_pending_answer = True
            _add_ex(
                exceptions,
                code="REVERSE_CHARGE_ANSWER_NEEDED",
                severity=SafeEndState.NEEDS_REVIEW,
                bucket=TriageBucket.C,
                amount_diff=ZERO,
                narration=rcm_finding.question,
                bill_id=bill_id,
            )
        elif not foreign_rcm:
            domestic_rcm_applied = True
            is_rcm = True
            if taxable_value == ZERO and gst_charged == ZERO and total_amount > ZERO:
                taxable_value = total_amount
            if rcm_kind == ReverseChargeKind.OTHER:
                rcm_rate_pct = ZERO
                rcm_cgst_payable = cgst
                rcm_sgst_payable = sgst
                rcm_igst_payable = igst
                if _q(cgst + sgst + igst) == ZERO:
                    _add_ex(
                        exceptions,
                        code="RCM_RATE_UNKNOWN",
                        severity=SafeEndState.NEEDS_REVIEW,
                        bucket=TriageBucket.C,
                        amount_diff=ZERO,
                        narration=(
                            "This bill says reverse charge applies. Enter the GST amounts "
                            "so Lemon can report them."
                        ),
                        bill_id=bill_id,
                    )
            else:
                tax_info = reverse_charge_tax(
                    rcm_kind,
                    taxable_value,
                    supplier_state=vendor_state,
                    brand_state=norm_brand_state,
                )
                if tax_info is not None:
                    rcm_rate_pct = tax_info.rate_pct
                    rcm_cgst_payable = tax_info.cgst
                    rcm_sgst_payable = tax_info.sgst
                    rcm_igst_payable = tax_info.igst
            rcm_tax_total = _q(rcm_cgst_payable + rcm_sgst_payable + rcm_igst_payable)
            cgst = rcm_cgst_payable
            sgst = rcm_sgst_payable
            igst = rcm_igst_payable
            category = (
                confirmed_category
                if confirmed_category is not None
                else (
                    ExpenseCategory.LOGISTICS_SERVICE
                    if rcm_kind == ReverseChargeKind.GOODS_TRANSPORT
                    else ExpenseCategory.OTHER_OVERHEAD
                )
            )
            if rcm_finding is not None and draft.rcm_choice is None and not draft.founder_approved:
                _add_ex(
                    exceptions,
                    code="REVERSE_CHARGE_CHECK",
                    severity=SafeEndState.NEEDS_REVIEW,
                    bucket=TriageBucket.C,
                    amount_diff=rcm_tax_total,
                    narration=(
                        f"{rcm_finding.question} GST to pay: Rs {rcm_tax_total} "
                        f"on Rs {taxable_value}."
                    ),
                    bill_id=bill_id,
                )
            eligible_services_itc = rcm_tax_total
        if not norm_vendor_gstin and rcm_kind in SELF_INVOICE_RCM_KINDS:
            warnings.append(
                "Make a self-invoice for this bill within 30 days (your CA can help)."
            )

    # Step 4: Tax head integrity & domestic amount checks
    if printed_igst > ZERO and (printed_cgst > ZERO or printed_sgst > ZERO):
        _add_ex(
            exceptions,
            code="MIXED_CGST_IGST_ILLEGAL",
            severity=SafeEndState.HARD_INTEGRITY_BLOCK,
            bucket=TriageBucket.C,
            amount_diff=printed_cgst + printed_sgst + printed_igst,
            narration="A single GST bill cannot charge both IGST and CGST/SGST together.",
            bill_id=bill_id,
        )
    if printed_cgst != printed_sgst:
        _add_ex(
            exceptions,
            code="CGST_SGST_MISMATCH",
            severity=SafeEndState.HARD_INTEGRITY_BLOCK,
            bucket=TriageBucket.C,
            amount_diff=abs(printed_cgst - printed_sgst),
            narration=(
                f"CGST (Rs {printed_cgst}) and SGST (Rs {printed_sgst}) must be equal to the exact paisa."
            ),
            bill_id=bill_id,
        )

    rounding_diff = ZERO
    eligible_goods_itc = ZERO
    eligible_services_itc = ZERO
    blocked_itc = ZERO
    itc_block_reason = ""
    claim_deadline: date | None = None

    def _check_domestic_amounts() -> Decimal:
        if total_amount <= ZERO:
            _add_ex(
                exceptions,
                code="ZERO_OR_NEGATIVE_TOTAL",
                severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                bucket=TriageBucket.C,
                amount_diff=ZERO,
                narration="Lemon could not find the total on this bill. Type it in.",
                bill_id=bill_id,
            )
            return ZERO
        total_excl_gst = _q(
            taxable_value
            + (gst_charged if domestic_rcm_applied else printed_tax)
            + other_charges
        )
        diff = _q(total_amount - total_excl_gst)
        if round_off != ZERO:
            if abs(_q(diff - round_off)) <= ROUNDING_TOLERANCE:
                if abs(round_off) > MAX_PRINTED_ROUND_OFF and not draft.founder_approved:
                    _add_ex(
                        exceptions,
                        code="LARGE_ROUND_OFF",
                        severity=SafeEndState.NEEDS_REVIEW,
                        bucket=TriageBucket.C,
                        amount_diff=abs(round_off),
                        narration=(
                            f"Printed round-off Rs {round_off} is more than Rs 10.00. "
                            "Check the bill total."
                        ),
                        bill_id=bill_id,
                    )
                return diff
        else:
            if abs(diff) <= RUPEE_ROUNDING:
                if abs(diff) > ROUNDING_TOLERANCE:
                    warnings.append(f"Total rounded by Rs {abs(diff)}.")
                return diff
        gap = abs(diff)
        advice = (
            "If the bill has charges without GST (insurance, TCS), enter them as other charges."
            if total_amount > total_excl_gst
            else "Check that the total was read correctly, and that the taxable amount is the one "
            "after any discount."
        )
        _add_ex(
            exceptions,
            code="BILL_ARITHMETIC_MISMATCH",
            severity=SafeEndState.HARD_INTEGRITY_BLOCK,
            bucket=TriageBucket.C,
            amount_diff=gap,
            narration=(
                f"Taxable Rs {taxable_value} + GST Rs "
                f"{gst_charged if domestic_rcm_applied else printed_tax} + other charges Rs "
                f"{other_charges} = Rs {total_excl_gst}, but the bill total is Rs "
                f"{total_amount}. Rs {gap} is unexplained. {advice}"
            ),
            bill_id=bill_id,
        )
        return ZERO

    converted_inr = ZERO
    foreign_rate_missing = False
    fx_rate_diff_emitted = False
    used_bill_rate = False  # the company's rule is to trust the rate printed on the bill
    if foreign_rcm:
        is_rcm = True
        category = ExpenseCategory.FOREIGN_SAAS_RCM
        rcm_rate_pct = Decimal("18.00")
        if unsupported_currency:
            _add_ex(
                exceptions,
                code="UNSUPPORTED_CURRENCY",
                severity=SafeEndState.NEEDS_REVIEW,
                bucket=TriageBucket.C,
                amount_diff=usd_amount,
                narration=(
                    f"This bill is in {currency}. Lemon cannot convert it. "
                    "Type the rupee amount you paid."
                ),
                bill_id=bill_id,
            )
        else:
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
                    foreign_rate_missing = True
                    _add_ex(
                        exceptions,
                        code="FX_RATE_NEEDED",
                        severity=SafeEndState.NEEDS_REVIEW,
                        bucket=TriageBucket.C,
                        amount_diff=usd_amount,
                        narration=(
                            f"Type the invoice date first. Lemon then looks up the {currency} rate."
                            if draft.invoice_date is None
                            else (
                                f"Lemon could not look up the {currency} rate. "
                                "Type the rupee rate from your card statement."
                            )
                        ),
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
                            narration=(
                                f"{currency} {usd_amount} x Rs {format_fx_rate(fx_rate)} exceeds supported "
                                "maximum Rupee amount."
                            ),
                            bill_id=bill_id,
                        )
                    elif expected_inr <= ZERO:
                        _add_ex(
                            exceptions,
                            code="ZERO_OR_NEGATIVE_TOTAL",
                            severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                            bucket=TriageBucket.C,
                            amount_diff=ZERO,
                            narration=(
                                f"Foreign {currency} bill converts to Rs 0.00 and cannot be booked."
                            ),
                            bill_id=bill_id,
                        )
                    else:
                        converted_inr = expected_inr
                        both_stated = taxable_value > ZERO and total_amount > ZERO
                        internally_consistent = (
                            (not both_stated)
                            or abs(taxable_value - total_amount) <= RUPEE_ROUNDING
                            or abs(taxable_value - expected_inr) <= RUPEE_ROUNDING
                            or abs(total_amount - expected_inr) <= RUPEE_ROUNDING
                        )
                        if (
                            total_amount > ZERO
                            and abs(total_amount - expected_inr) > ROUNDING_TOLERANCE
                        ):
                            stated_inr = total_amount
                        elif (
                            taxable_value > ZERO
                            and abs(taxable_value - expected_inr) > ROUNDING_TOLERANCE
                        ):
                            stated_inr = taxable_value
                        else:
                            stated_inr = ZERO

                        if stated_inr > ZERO:
                            gap = abs(stated_inr - expected_inr)
                            if gap <= RUPEE_ROUNDING and internally_consistent:
                                rounding_diff = _q(stated_inr - expected_inr)
                                warnings.append(
                                    f"Converted rupee total rounded by Rs {gap}."
                                )
                            else:
                                implied_rate = _q_fx(stated_inr / usd_amount)
                                rate_gap_ratio = abs(implied_rate - fx_rate) / fx_rate
                                if (
                                    internally_consistent
                                    and MIN_PLAUSIBLE_FX_RATE
                                    <= implied_rate
                                    <= MAX_PLAUSIBLE_FX_RATE
                                    and rate_gap_ratio <= FX_DIFF_MAX_RATIO
                                ):
                                    fx_rate_diff_emitted = True
                                    if draft.autopilot and draft.fx_rule == "bill":
                                        fx_rate = implied_rate
                                        expected_inr = converted_inr = stated_inr
                                        used_bill_rate = True
                                    else:
                                        _add_ex(
                                            exceptions,
                                            code="FX_RATE_DIFFERENCE",
                                            severity=SafeEndState.NEEDS_REVIEW,
                                            bucket=TriageBucket.C,
                                            amount_diff=gap,
                                            narration=(
                                                f"This bill shows {currency} {usd_amount} as Rs {stated_inr} "
                                                f"(Rs {format_fx_rate(implied_rate)}/{currency}), while Lemon's "
                                                f"rate is Rs {format_fx_rate(fx_rate)}/{currency} "
                                                f"(Rs {expected_inr}). Choose which rate to use."
                                            ),
                                            bill_id=bill_id,
                                            extra_meta={
                                                "currency": currency,
                                                "usd_amount": str(usd_amount),
                                                "stated_inr": str(stated_inr),
                                                "implied_rate": str(implied_rate),
                                                "system_rate": str(fx_rate),
                                                "system_inr": str(expected_inr),
                                            },
                                        )
                                else:
                                    if (
                                        taxable_value > ZERO
                                        and abs(taxable_value - expected_inr)
                                        > ROUNDING_TOLERANCE
                                    ):
                                        _add_ex(
                                            exceptions,
                                            code="BILL_ARITHMETIC_MISMATCH",
                                            severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                                            bucket=TriageBucket.C,
                                            amount_diff=abs(taxable_value - expected_inr),
                                            narration=(
                                                f"{currency} {usd_amount} x Rs {format_fx_rate(fx_rate)} "
                                                f"= Rs {expected_inr}, which does not match stated INR "
                                                f"taxable value Rs {taxable_value}."
                                            ),
                                            bill_id=bill_id,
                                        )
                                    if (
                                        total_amount > ZERO
                                        and abs(total_amount - expected_inr)
                                        > ROUNDING_TOLERANCE
                                    ):
                                        _add_ex(
                                            exceptions,
                                            code="BILL_ARITHMETIC_MISMATCH",
                                            severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                                            bucket=TriageBucket.C,
                                            amount_diff=abs(total_amount - expected_inr),
                                            narration=(
                                                f"{currency} {usd_amount} x Rs {format_fx_rate(fx_rate)} "
                                                f"= Rs {expected_inr}, which does not match stated total "
                                                f"Rs {total_amount}."
                                            ),
                                            bill_id=bill_id,
                                        )
                        taxable_value = expected_inr
                        if total_amount == ZERO or not any(
                            ex.code == "BILL_ARITHMETIC_MISMATCH" for ex in exceptions
                        ):
                            total_amount = expected_inr
                        rcm_igst_payable = (
                            _q(expected_inr * RATE_18)
                            if used_bill_rate
                            else compute_rcm_igst(usd_amount, fx_rate)
                        )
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
                        matches_vendor_net = (
                            abs(total_amount - taxable_value) <= ROUNDING_TOLERANCE
                        )
                        matches_gross = (
                            igst > ZERO
                            and abs(total_amount - (taxable_value + igst))
                            <= ROUNDING_TOLERANCE
                        )
                        if not (matches_vendor_net or matches_gross):
                            _add_ex(
                                exceptions,
                                code="BILL_ARITHMETIC_MISMATCH",
                                severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                                bucket=TriageBucket.C,
                                amount_diff=abs(total_amount - taxable_value),
                                narration=(
                                    f"Foreign {currency} bill total Rs {total_amount} does not match "
                                    f"taxable value Rs {taxable_value}."
                                ),
                                bill_id=bill_id,
                            )
                    rcm_igst_payable = expected_rcm_igst
                    igst = rcm_igst_payable
                    if total_amount == ZERO:
                        total_amount = taxable_value
            rcm_tax_total = _q(rcm_igst_payable)
            eligible_services_itc = rcm_igst_payable
            if (
                not draft.founder_approved
                and not foreign_rate_missing
                and (used_bill_rate or not fx_rate_diff_emitted)
            ):
                if usd_amount > ZERO:
                    amount_note = (
                        f"{currency} {usd_amount} at Rs {format_fx_rate(fx_rate)} = Rs {converted_inr}"
                    )
                    required_narration = (
                        f"This bill is from outside India ({amount_note}). You pay "
                        f"Rs {rcm_igst_payable} GST on it yourself and claim the same amount back. "
                        "Confirm the exchange rate."
                    )
                else:
                    required_narration = (
                        f"This bill is from outside India (Rs {taxable_value}). You pay "
                        f"Rs {rcm_igst_payable} GST on it yourself and claim the same amount back. "
                        "Confirm that this is right."
                    )
                _add_ex(
                    exceptions,
                    code="FOREIGN_SAAS_RCM_REQUIRED",
                    severity=SafeEndState.NEEDS_REVIEW,
                    bucket=TriageBucket.C,
                    amount_diff=rcm_igst_payable,
                    narration=required_narration,
                    bill_id=bill_id,
                )
    elif domestic_rcm_applied:
        rounding_diff = _check_domestic_amounts()
        eligible_services_itc = rcm_tax_total
    else:
        is_rcm = False
        itc_tax = gst_charged
        if taxable_value == ZERO and itc_tax == ZERO and total_amount > ZERO:
            taxable_value = total_amount
        if (
            draft.claim_credit
            and not norm_vendor_gstin
            and itc_tax > ZERO
        ):
            _add_ex(
                exceptions,
                code="GST_CHARGED_WITHOUT_VENDOR_GSTIN",
                severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                bucket=TriageBucket.C,
                amount_diff=itc_tax,
                narration=(
                    f"The bill charges Rs {itc_tax} GST, but Lemon found no supplier GST number "
                    f"on it. This supplier's other bills show {draft.known_gstin}. Is it on this one?"
                    if draft.known_gstin
                    else f"The bill charges Rs {itc_tax} GST but has no supplier GST number. "
                    "Type the number, or save the bill without GST credit."
                ),
                bill_id=bill_id,
            )
        rounding_diff = _check_domestic_amounts()
        if printed_reverse_charge is True and gst_charged > ZERO and not draft.founder_approved:
            _add_ex(
                exceptions,
                code="REVERSE_CHARGE_AND_GST_BOTH",
                severity=SafeEndState.NEEDS_REVIEW,
                bucket=TriageBucket.C,
                amount_diff=gst_charged,
                narration=(
                    "The bill says reverse charge applies but also charges GST. Check "
                    "with your CA whether the supplier should charge GST."
                ),
                bill_id=bill_id,
            )
        time_barred = False
        if draft.invoice_date is not None:
            claim_deadline = itc_claim_deadline(draft.invoice_date)
            reference_date = draft.received_on or booking_date or resolved_today
            # A late credit note still takes back credit you claimed before.
            time_barred = reference_date > claim_deadline and not is_note
        other_state_cgst = (
            bool(vendor_state)
            and norm_brand_state in VALID_STATE_CODES
            and vendor_state != norm_brand_state
            and (cgst + sgst) > ZERO
        )
        if sec_17_5_blocked:
            itc_block_reason = "sec_17_5"
        elif not draft.claim_credit:
            itc_block_reason = "founder_choice"
        elif draft.buyer_gstin_on_bill is False and itc_tax > ZERO:
            itc_block_reason = "buyer_gstin_missing"
        elif other_state_cgst:
            itc_block_reason = "other_state"
        elif time_barred:
            itc_block_reason = "time_barred"
        else:
            itc_block_reason = ""

        if itc_block_reason:
            blocked_itc = itc_tax
            if not draft.founder_approved:
                if itc_block_reason == "sec_17_5":
                    if itc_tax > ZERO:
                        _add_ex(
                            exceptions,
                            code="SEC_17_5_BLOCKED_CREDIT",
                            severity=SafeEndState.NEEDS_REVIEW,
                            bucket=TriageBucket.C,
                            amount_diff=itc_tax,
                            narration=(
                                f"This looks like food, drinks or personal use ({draft.vendor_name or bill_id}). "
                                "The law does not allow GST credit on that (Section 17(5)), so Lemon does "
                                f"not claim its Rs {itc_tax} GST. If it was stock or another business "
                                "cost, choose the expense category first. Otherwise approve it."
                            ),
                            bill_id=bill_id,
                        )
                    else:
                        _add_ex(
                            exceptions,
                            code="SEC_17_5_BLOCKED_CREDIT",
                            severity=SafeEndState.NEEDS_REVIEW,
                            bucket=TriageBucket.C,
                            amount_diff=ZERO,
                            narration=(
                                f"This looks like food, drinks or personal use ({draft.vendor_name or bill_id}). "
                                "There is no GST credit on it (Section 17(5)). Approve it to save it as an expense."
                            ),
                            bill_id=bill_id,
                        )
                elif itc_block_reason == "other_state":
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
                elif itc_block_reason == "buyer_gstin_missing":
                    _add_ex(
                        exceptions,
                        code="BUYER_GSTIN_MISSING",
                        severity=SafeEndState.NEEDS_REVIEW,
                        bucket=TriageBucket.C,
                        amount_diff=itc_tax,
                        narration=(
                            f"Your GST number is not printed on this bill, so its Rs {itc_tax} GST "
                            "cannot be claimed. Save it as a normal expense, or ask the supplier "
                            "for a bill with your GST number."
                        ),
                        bill_id=bill_id,
                    )
                elif itc_block_reason == "time_barred":
                    _add_ex(
                        exceptions,
                        code="ITC_TIME_BARRED",
                        severity=SafeEndState.NEEDS_REVIEW,
                        bucket=TriageBucket.C,
                        amount_diff=itc_tax,
                        narration=(
                            f"The last day to claim GST on this bill was {claim_deadline}. "
                            "It can only be saved as a normal expense."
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
                eligible_goods_itc = itc_tax
            elif (
                category == ExpenseCategory.OTHER_OVERHEAD
                and clean_hsn
                and not clean_hsn.startswith("99")
            ):
                eligible_goods_itc = itc_tax
            else:
                eligible_services_itc = itc_tax
                if (
                    category == ExpenseCategory.OTHER_OVERHEAD
                    and not clean_hsn
                    and itc_tax > ZERO
                ):
                    warnings.append(
                        "HSN/SAC missing on overhead bill; parked conservatively under Services ITC."
                    )

    tax_total = _q(cgst + sgst + igst)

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
            narration="The invoice number is missing or hard to read. Type it exactly as printed on the bill.",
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

    # Approving another question on this bill does not answer these: only saving the detail does.
    for detail, other in draft.unconfirmed.items():
        code, shown = _UNCONFIRMED[detail]
        is_from_code = bool(other) and draft.qr_details.get(detail) == other
        seen = format_inr(Decimal(other)) if is_from_code and detail == TOTAL else other
        saw = f"{'the e-invoice QR code on it says' if is_from_code else 'another reader saw'} {seen}"
        _add_ex(
            exceptions,
            code=code,
            severity=SafeEndState.NEEDS_REVIEW,
            bucket=TriageBucket.C,
            amount_diff=total_amount,
            narration=(
                f"Lemon read {shown(draft)}, but {saw}. "
                if other
                else f"Lemon read {shown(draft)}, but a second look at the bill could not confirm it. "
            )
            + COMPARE_IT,
            bill_id=bill_id,
        )

    has_missing_date_rate_pair = any(
        exception.code == "FX_RATE_NEEDED" for exception in exceptions
    ) and any(exception.code == "MISSING_INVOICE_DATE" for exception in exceptions)
    if (
        draft.confidence < CONFIDENCE_AUTO_APPROVE_THRESHOLD
        and not draft.founder_approved
        and not has_missing_date_rate_pair
    ):
        _add_ex(
            exceptions,
            code="LOW_EXTRACTION_CONFIDENCE",
            severity=SafeEndState.NEEDS_REVIEW,
            bucket=TriageBucket.C,
            amount_diff=total_amount,
            narration=(
                "Lemon read this photo twice and got two different answers. Compare the amounts "
                "with the bill, then approve it."
                if draft.second_reading == "differed"
                else "Lemon is not sure it read this bill correctly. Compare the amounts "
                "with the bill, then approve it."
            ),
            bill_id=bill_id,
        )

    if (
        not is_rcm
        and not rcm_pending_answer
        and not norm_vendor_gstin
        and tax_total == ZERO
        and not draft.founder_approved
    ):
        _add_ex(
            exceptions,
            code="UNREGISTERED_VENDOR_NO_ITC",
            severity=SafeEndState.NEEDS_REVIEW,
            bucket=TriageBucket.C,
            amount_diff=ZERO,
            narration=(
                "This supplier has no GST number, so there is no GST credit. "
                "Approve it to save it as an expense. For rent, a lawyer, a truck transporter, "
                "security or a sponsorship, first choose it under 'Who pays the GST?', "
                "because you must pay that GST yourself."
            ),
            bill_id=bill_id,
        )

    # A plain "approve" does not say what it was bought for, and the GST credit hangs on that.
    is_unanswered = (
        draft.tax_classifier_reason == SELL_OR_USE_QUESTION and draft.founder_category is None
    )
    if draft.tax_classifier_needs_review and (is_unanswered or not draft.founder_approved):
        existing_codes = {exception.code for exception in exceptions}
        company_name_reason = draft.tax_classifier_reason.strip().startswith(
            "Your company's name"
        )
        already_asked = bool(
            existing_codes
            & {
                "FOREIGN_SAAS_RCM_REQUIRED",
                "FX_RATE_DIFFERENCE",
                "FX_RATE_NEEDED",
                "UNSUPPORTED_CURRENCY",
            }
        ) or (
            "SEC_17_5_BLOCKED_CREDIT" in existing_codes
            and "injection" not in draft.tax_classifier_reason.lower()
        )
        if company_name_reason or not already_asked:
            _add_ex(
                exceptions,
                code="TAX_CLASSIFICATION_NEEDS_REVIEW",
                severity=SafeEndState.NEEDS_REVIEW,
                bucket=TriageBucket.C,
                amount_diff=tax_total,
                narration=(
                    draft.tax_classifier_reason
                    or "Lemon cannot tell what this bill is for. Choose it once, and Lemon remembers it "
                    "for this supplier."
                ),
                bill_id=bill_id,
            )

    # Effective GST slab sanity check on non-RCM taxed bills
    if (
        not is_rcm
        and taxable_value > ZERO
        and tax_total > ZERO
        and not draft.founder_approved
        and not draft.rates_proven
    ):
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

    # Step 7: when TDS starts on ad bills from an Indian company (Section 393, earlier 194C)
    tds_194c_advisory = ""
    if category == ExpenseCategory.META_ADS_SERVICE and not is_rcm:
        tds_section = (
            "Section 393 (earlier Section 194C)"
            if draft.invoice_date is not None and draft.invoice_date >= date(2026, 4, 1)
            else "Section 194C"
        )
        if taxable_value > TDS_194C_SINGLE_THRESHOLD:
            tds_194c_advisory = (
                "This ad bill is above Rs 30,000 before GST, so you may have to keep back 2% TDS "
                "from what you pay (1% if the supplier is an individual or a HUF). "
                f"See {tds_section}."
            )
        else:
            tds_194c_advisory = (
                "No TDS on this bill alone. Once your ad bills from this supplier pass "
                "Rs 1,00,000 in a financial year, you may have to keep back 2% TDS. "
                f"See {tds_section}."
            )

    if is_note and not draft.founder_approved:
        credit = _q(eligible_goods_itc + eligible_services_itc)
        _add_ex(
            exceptions,
            code=CREDIT_NOTE_CODE,
            severity=SafeEndState.NEEDS_REVIEW,
            bucket=TriageBucket.C,
            amount_diff=credit,
            narration=(
                f"This is a credit note from your supplier. It lowers your cost by "
                f"{format_inr(total_amount - credit)} and your GST credit by {format_inr(credit)}. "
                "Approve it to book it."
            ),
            bill_id=bill_id,
        )

    exceptions, auto_reason = settle_questions(
        draft,
        exceptions,
        category=category,
        blocked_itc=blocked_itc,
        claims_credit=(eligible_goods_itc + eligible_services_itc) > ZERO,
        is_foreign_software=foreign_rcm
        and (
            draft.category_hint == ExpenseCategory.FOREIGN_SAAS_RCM
            or bool(FOREIGN_SAAS_VENDOR_RE.search(f"{draft.vendor_name} {draft.description}"))
        ),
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
        if foreign_rcm:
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
        elif domestic_rcm_applied:
            entries = {
                exp_acct: _q(taxable_value + other_charges),
                "Vendor_Accounts_Payable": -total_amount,
            }
            if rounding_diff != ZERO:
                entries["Rounding_Off"] = rounding_diff
            active_ledger.journal(
                post_dt,
                f"Reverse charge bill {bill_id} ({draft.vendor_name.strip()})",
                **entries,
            )
            if rcm_tax_total > ZERO:
                rcm_entries: dict[str, Decimal] = {
                    "Input_GST_ITC_Services_RCM": rcm_tax_total,
                }
                if rcm_cgst_payable > ZERO:
                    rcm_entries["Output_RCM_CGST_Payable"] = -rcm_cgst_payable
                if rcm_sgst_payable > ZERO:
                    rcm_entries["Output_RCM_SGST_Payable"] = -rcm_sgst_payable
                if rcm_igst_payable > ZERO:
                    rcm_entries["Output_RCM_IGST_Payable"] = -rcm_igst_payable
                active_ledger.journal(
                    post_dt,
                    f"Reverse charge GST {bill_id}",
                    **rcm_entries,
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
        elif itc_block_reason:
            entries = {
                exp_acct: _q(taxable_value + gst_charged + other_charges),
                "Vendor_Accounts_Payable": -total_amount,
            }
            if rounding_diff != ZERO:
                entries["Rounding_Off"] = rounding_diff
            active_ledger.journal(
                post_dt,
                f"Purchase bill (no GST credit) {bill_id} ({draft.vendor_name.strip()})",
                **entries,
            )
        else:
            entries = {
                exp_acct: _q(taxable_value + other_charges),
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
        if rcm_kind in {ReverseChargeKind.IMPORT_OF_SERVICES, ReverseChargeKind.NONE}:
            summary = (
                f"Verified Foreign SaaS RCM bill: Rs {taxable_value} expense, "
                f"Rs {rcm_igst_payable} Reverse Charge IGST payable & claimable back as Services ITC."
            )
        else:
            summary = (
                f"Verified & booked: Rs {_q(taxable_value + other_charges)} expense + "
                f"Rs {rcm_tax_total} self-paid reverse charge GST credit."
            )
    elif eligible_goods_itc > ZERO:
        summary = (
            f"Verified & booked: Rs {_q(taxable_value + other_charges)} expense + Rs {eligible_goods_itc} "
            "claimable Goods GST credit."
        )
    elif eligible_services_itc > ZERO:
        summary = (
            f"Verified & booked: Rs {_q(taxable_value + other_charges)} expense + Rs {eligible_services_itc} "
            "claimable Services GST credit."
        )
    else:
        summary = f"Verified & booked Rs {total_amount} expense (Rs 0.00 GST credit)."

    if safe_end_state != SafeEndState.AUTO_VERIFIED or draft.founder_approved:
        auto_reason = ""
    elif not auto_reason:
        auto_reason = plain_reason(
            draft, gst_credit=_q(eligible_goods_itc + eligible_services_itc)
        )
    if auto_reason and draft.gstin_as_read:
        auto_reason = f"{auto_reason} {number_note(draft)}"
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
        fx_rate=Decimal(format_fx_rate(fx_rate)),
        fx_rate_source=draft.fx_rate_source,
        fx_rate_date=draft.fx_rate_date,
        taxable_value=taxable_value,
        cgst=cgst,
        sgst=sgst,
        igst=igst,
        total_amount=total_amount,
        round_off=round_off,
        other_charges=other_charges,
        rounding_diff=rounding_diff,
        is_rcm=is_rcm,
        rcm_kind=rcm_kind,
        rcm_rate_pct=rcm_rate_pct,
        rcm_igst_payable=_q(rcm_igst_payable),
        rcm_cgst_payable=_q(rcm_cgst_payable),
        rcm_sgst_payable=_q(rcm_sgst_payable),
        itc_block_reason=itc_block_reason,
        itc_claim_deadline=claim_deadline,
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
        auto_booked_reason=auto_reason,
        held_by_founder=draft.held_by_founder and not draft.founder_approved,
    )


def _names_invoice(note: PurchaseBillDraft, bill: PurchaseBillResult) -> bool:
    """True when the credit note prints the number of this bill."""
    number = re.sub(r"[^A-Z0-9]", "", bill.invoice_no.upper())
    printed = re.sub(
        r"[^A-Z0-9]",
        "",
        (note.against_invoice_no or f"{note.raw_excerpt} {note.description}").upper(),
    )
    return len(number) >= 3 and number in printed


def _bill_the_note_corrects(
    note: PurchaseBillDraft, bills: list[PurchaseBillResult]
) -> PurchaseBillResult | None:
    """The bill whose number the note prints, or else the supplier's last bill before it."""
    named = [bill for bill in bills if _names_invoice(note, bill)]
    if named:
        return max(named, key=lambda bill: len(bill.invoice_no))
    earlier = [
        bill
        for bill in bills
        if note.invoice_date is None
        or bill.invoice_date is None
        or bill.invoice_date <= note.invoice_date
    ]
    return max(
        earlier or bills, key=lambda bill: bill.invoice_date or MIN_GST_DATE, default=None
    )


def _with_category_of(
    note: PurchaseBillDraft, bill: PurchaseBillResult
) -> PurchaseBillDraft:
    if bill.category == ExpenseCategory.FOREIGN_SAAS_RCM:
        return note
    return note.model_copy(
        update={
            "founder_category": bill.category,
            "sec_17_5_hint": note.sec_17_5_hint or bill.sec_17_5_blocked,
        }
    )


def _same_number_other_amount(
    res: PurchaseBillResult, first_total: Decimal, ledger: Ledger
) -> PurchaseBillResult:
    """Stop a second bill with a known number but another amount: one of the two is wrong."""
    narration = (
        f"{res.vendor_name or 'This supplier'} already has bill {res.invoice_no} in Lemon for "
        f"{format_inr(first_total)}, and this one says {format_inr(abs(res.total_amount))}. Ask "
        "the supplier which one is right, then remove the other."
    )
    return res.model_copy(
        update={
            "safe_end_state": SafeEndState.HARD_INTEGRITY_BLOCK,
            "posted_to_ledger": False,
            "auto_booked_reason": "",
            "vouchers_posted": 0,
            "exceptions": (
                ReconciliationException(
                    source="purchase_bills",
                    code="SAME_INVOICE_DIFFERENT_AMOUNT",
                    severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                    bucket=TriageBucket.C,
                    amount_diff=abs(abs(res.total_amount) - first_total),
                    narration=narration,
                    metadata={"bill_id": res.bill_id},
                ),
                *res.exceptions,
            ),
            "plain_english_summary": f"Blocked: {narration}",
            "trial_balance": ledger.trial_balance(),
        }
    )


def reconcile_purchase_bill_batch(
    drafts: list[PurchaseBillDraft],
    *,
    brand_state: str = "MH",
    brand_gstin: str = "",
    booking_date: date | None = None,
    today: date | None = None,
) -> PurchaseBillBatchResult:
    """Verify a batch of scattered purchase bills, prevent duplicates, and build Dr==Cr books."""
    ledger = Ledger()
    seen_invoice_keys: set[tuple[bool, str, str, str]] = set()
    first_totals: dict[tuple[bool, str, str, str], Decimal] = {}
    bills_by_vendor: dict[str, list[PurchaseBillResult]] = {}
    resolved_today = today or default_today_ist()

    auto_cnt = 0
    review_cnt = 0
    block_cnt = 0
    posted_cnt = 0
    total_posted_expense = ZERO
    verified_goods_itc = ZERO
    verified_services_itc = ZERO
    verified_rcm_igst = ZERO
    verified_rcm_cgst = ZERO
    verified_rcm_sgst = ZERO
    pending_review_itc = ZERO
    blocked_sec_17_5_itc = ZERO
    total_ai_cost = ZERO

    # Credit notes come after the bills, because each takes its category from the bill it corrects.
    order = sorted(range(len(drafts)), key=lambda i: is_supplier_credit_note(drafts[i]))
    by_position: dict[int, PurchaseBillResult] = {}
    for position in order:
        draft = drafts[position]
        is_note = is_supplier_credit_note(draft)
        work_draft = (
            draft
            if draft.bill_id.strip()
            else draft.model_copy(update={"bill_id": f"BILL-{position + 1:02d}"})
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
        full_key = (is_note, vendor_key, inv_key, fy_key)
        has_key = bool(
            vendor_key and inv_key and "?" not in inv_key and "UNCLEAR" not in inv_key
        )
        is_dup = has_key and full_key in seen_invoice_keys
        original = (
            _bill_the_note_corrects(work_draft, bills_by_vendor.get(vendor_key, []))
            if is_note
            else None
        )
        if original is not None:
            work_draft = _with_category_of(work_draft, original)

        if (
            has_key
            and full_key in first_totals
            and abs(abs(work_draft.total_amount) - first_totals[full_key]) > RUPEE_ROUNDING
        ):
            is_dup = True
            res = _same_number_other_amount(
                verify_and_book_purchase_bill(
                    work_draft,
                    brand_state=brand_state,
                    brand_gstin=brand_gstin,
                    booking_date=booking_date,
                    ledger=ledger,
                    today=resolved_today,
                    _skip_ledger_post=True,
                ),
                first_totals[full_key],
                ledger,
            )
        elif is_dup:
            # Evaluate without posting so we preserve metadata but block duplicate booking
            res = verify_and_book_purchase_bill(
                work_draft,
                brand_state=brand_state,
                brand_gstin=brand_gstin,
                booking_date=booking_date,
                ledger=ledger,
                today=resolved_today,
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
                    "auto_booked_reason": "",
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
                today=resolved_today,
            )
            if original is not None and _names_invoice(work_draft, original):
                res = res.model_copy(update={"against_invoice_no": original.invoice_no})
            if has_key and res.posted_to_ledger:
                seen_invoice_keys.add(full_key)
            if has_key and res.safe_end_state != SafeEndState.HARD_INTEGRITY_BLOCK:
                first_totals.setdefault(full_key, abs(work_draft.total_amount))
            if not is_note and vendor_key and res.safe_end_state != SafeEndState.HARD_INTEGRITY_BLOCK:
                bills_by_vendor.setdefault(vendor_key, []).append(res)

        by_position[position] = res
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
                verified_rcm_cgst += res.rcm_cgst_payable
                verified_rcm_sgst += res.rcm_sgst_payable
            elif res.safe_end_state == SafeEndState.NEEDS_REVIEW and not is_note:
                pending_review_itc += res.eligible_goods_itc + res.eligible_services_itc

    results = [by_position[position] for position in range(len(drafts))]
    all_exceptions = [one for res in results for one in res.exceptions]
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
        verified_rcm_cgst_payable=_q(verified_rcm_cgst),
        verified_rcm_sgst_payable=_q(verified_rcm_sgst),
        pending_review_itc=_q(pending_review_itc),
        blocked_sec_17_5_itc=_q(blocked_sec_17_5_itc),
        total_ai_cost_inr=total_ai_cost,
        bills=compact_bills,
        exceptions=tuple(all_exceptions),
        vouchers_posted=len(ledger.vouchers),
        vouchers=tuple(ledger.vouchers),
        trial_balance=ledger.trial_balance(),
    )


SAFE_BULK_CONFIRM_CODES: frozenset[str] = frozenset(
    {"UNREGISTERED_VENDOR_NO_ITC", "LOW_EXTRACTION_CONFIDENCE"}
)
MIN_BULK_APPROVE_CONFIDENCE = Decimal("0.70")


def is_clean_bill_for_bulk_approval(
    draft: PurchaseBillDraft,
    result: PurchaseBillResult,
    *,
    brand_state: str,
    brand_gstin: str,
    booking_date: date | None = None,
) -> tuple[bool, str]:
    """Return (True, '') only when a held bill is safe to approve in a confirmed bulk batch.

    Strictly rejects blocked bills, broken math, invalid/missing GSTIN when tax is charged,
    RCM bills, Sec 17(5) meal/personal blocks, missing/smudged fields, foreign bills without
    a confirmed rate, unusual GST slabs, prompt-injection cues, very low confidence (<0.70),
    and any bill whose approved dry-run does not reach AUTO_VERIFIED.
    """
    if result.safe_end_state != SafeEndState.NEEDS_REVIEW:
        return False, "Bill is not waiting for a simple approval."
    if draft.held_by_founder:
        return False, "You took this bill out yourself, so only you put it back."
    if result.total_amount <= ZERO:
        return False, "Bill total must be greater than zero."
    if not draft.vendor_name.strip():
        return False, "Supplier name is missing."
    inv = draft.invoice_no.strip()
    if not inv or "?" in inv or "UNCLEAR" in inv.upper():
        return False, "Invoice number is missing or unclear."
    if draft.invoice_date is None:
        return False, "Invoice date is missing."
    if draft.ai_note.strip():
        return False, "Lemon had a note while reading this bill; please review it individually."
    if draft.extractor_mode in {"gemini_error_fallback", "offline_vision_stub", "empty_input"}:
        return False, "This bill was not read cleanly by AI and needs individual review."
    if result.sec_17_5_blocked:
        return False, "Blocked meal or personal expense needs individual review."
    if result.is_rcm:
        return False, "Reverse-charge bills need individual review."
    if draft.tax_classifier_needs_review:
        return False, "Tax category needs individual confirmation."
    if "injection" in draft.tax_classifier_reason.lower():
        return False, "Suspicious document text needs individual review."
    cur = (draft.currency or "INR").strip().upper()
    if cur not in {"", "INR"} and (draft.fx_rate <= ZERO or not draft.fx_rate_source.strip()):
        return False, "Foreign currency bill needs a confirmed exchange rate."
    if draft.confidence < MIN_BULK_APPROVE_CONFIDENCE:
        return False, "Scan confidence is too low for bulk approval."

    for exc in result.exceptions:
        if exc.code not in SAFE_BULK_CONFIRM_CODES:
            return False, f"Needs individual review ({exc.code})."

    approved_draft = draft.model_copy(update={"founder_approved": True})
    dry_run = verify_and_book_purchase_bill(
        approved_draft,
        brand_state=brand_state,
        brand_gstin=brand_gstin,
        booking_date=booking_date,
        _skip_ledger_post=True,
    )
    if dry_run.safe_end_state != SafeEndState.AUTO_VERIFIED:
        return False, "Bill still needs manual edits before it can be saved cleanly."
    return True, ""

