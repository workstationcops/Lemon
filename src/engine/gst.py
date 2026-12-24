"""Deterministic GST 2.0, RCM, Multi-Slab, Table 12A/12B HSN, GSTIN & Inverted Duty engine.

Implements:
- Notification No. 09/2025-CT(R) (GST 2.0 effective Sept 22, 2025): 0% / 5% / 18% / 40%
- Section 8(b) CGST Act Mixed Supply combo-pack highest-rate & Rs 2,500 single-SKU rules
- Official GSTN Mod-36 checksum GSTIN validator with state-prefix verification
- May 2025 GSTN Phase 3 Table 12A (B2B) / Table 12B (B2C) ASCII 4/6/8-digit HSN validator
- CGST Section 54(3)(ii) & amended Rule 89(5) Inverted Duty trapped service-ITC detector
"""

from __future__ import annotations

import json
import re
from datetime import date
from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal, InvalidOperation
from functools import lru_cache
from pydantic import ConfigDict
from src.paths import get_resource_root

from src.ingest.shopify_csv import INDIAN_STATE_CODES, normalize_state_code
from src.engine.hsn_words import keyword_hit, triggered_rate_check
from src.schema import (
    GSTCheckResult,
    GSTINValidationResult,
    HSNEntry,
    InvertedDutyCheckRequest,
    InvertedDutyCheckResult,
    MAX_SAFE_MONEY,
    MAX_SAFE_QTY,
    MIN_SAFE_QTY,
    MultiSlabCheckRequest,
    MultiSlabCheckResult,
    MultiSlabItemResult,
    ReconciliationException,
    SKUHsnOverrideRecord,
    SafeEndState,
    Table12HSNRow,
    TaxSupplyType,
    TriageBucket,
)

PAISE = Decimal("0.01")
FX_SCALE = Decimal("0.0001")
ZERO = Decimal("0.00")
ONE = Decimal("1")
TWO = Decimal("2")
HUNDRED = Decimal("100")

RATE_5 = Decimal("0.05")
RATE_12 = Decimal("0.12")
RATE_18 = Decimal("0.18")
APPAREL_PRETAX_THRESHOLD = Decimal("2500.00")
MRP_DEAD_ZONE_LOW = Decimal("2625.01")
MRP_DEAD_ZONE_HIGH = Decimal("2950.00")
PRE_GST2_APPAREL_PRETAX_THRESHOLD = Decimal("1000.00")
PRE_GST2_DEAD_ZONE_LOW = Decimal("1050.01")
PRE_GST2_DEAD_ZONE_HIGH = Decimal("1120.00")
GST_INCEPTION_DATE = date(2017, 7, 1)
GST_2_0_EFFECTIVE_DATE = date(2025, 9, 22)
B2CL_INVOICE_THRESHOLD_INR = Decimal("100000.00")
GST_RATE_SLABS_PCT: frozenset[Decimal] = frozenset(
    Decimal(x) for x in ("0", "0.25", "1.5", "3", "5", "12", "18", "28", "40")
)
THRESHOLD_RATE_RULES = frozenset(
    {"value_threshold_2500", "value_threshold_1000", "value_threshold"}
)
FIVE_CRORE_INR = Decimal("50000000")

VALID_STATE_CODES = set(INDIAN_STATE_CODES.values())

# 4-digit headings whose GST 2.0 rate is uniform across subheadings (split-rate headings like
# 3304, 3401, 4819, 2202 MUST match at the exact 6-digit/8-digit level to avoid wrong tax slabs!)
UNIFORM_4DIGIT_HEADINGS = {
    "6109",
    "6110",
    "6203",
    "6204",
    "6205",
    "6402",
    "6403",
    "6404",
    "3303",
}
SPLIT_4DIGIT_HEADINGS = frozenset(
    {"3304", "1905", "2106", "6505", "9968", "9971", "9983", "4820", "9506"}
)

GSTIN_CHARSET = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"
GSTIN_STRUCT_RE = re.compile(r"^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]$")

GST_STATE_PREFIX_MAP: dict[str, tuple[str, str]] = {
    "01": ("JK", "Jammu and Kashmir"),
    "02": ("HP", "Himachal Pradesh"),
    "03": ("PB", "Punjab"),
    "04": ("CH", "Chandigarh"),
    "05": ("UK", "Uttarakhand"),
    "06": ("HR", "Haryana"),
    "07": ("DL", "Delhi"),
    "08": ("RJ", "Rajasthan"),
    "09": ("UP", "Uttar Pradesh"),
    "10": ("BR", "Bihar"),
    "11": ("SK", "Sikkim"),
    "12": ("AR", "Arunachal Pradesh"),
    "13": ("NL", "Nagaland"),
    "14": ("MN", "Manipur"),
    "15": ("MZ", "Mizoram"),
    "16": ("TR", "Tripura"),
    "17": ("ML", "Meghalaya"),
    "18": ("AS", "Assam"),
    "19": ("WB", "West Bengal"),
    "20": ("JH", "Jharkhand"),
    "21": ("OD", "Odisha"),
    "22": ("CG", "Chhattisgarh"),
    "23": ("MP", "Madhya Pradesh"),
    "24": ("GJ", "Gujarat"),
    "26": ("DN", "Dadra and Nagar Haveli and Daman and Diu"),
    "27": ("MH", "Maharashtra"),
    "28": ("AP", "Andhra Pradesh (Old)"),
    "29": ("KA", "Karnataka"),
    "30": ("GA", "Goa"),
    "31": ("LD", "Lakshadweep"),
    "32": ("KL", "Kerala"),
    "33": ("TN", "Tamil Nadu"),
    "34": ("PY", "Puducherry"),
    "35": ("AN", "Andaman and Nicobar Islands"),
    "36": ("TS", "Telangana"),
    "37": ("AP", "Andhra Pradesh"),
    "38": ("LA", "Ladakh"),
    "97": ("OT", "Other Territory"),
    "99": ("CI", "Centre Jurisdiction"),
}

STATE_CODE_TO_DISPLAY: dict[str, str] = {
    code: f"{name} ({prefix})"
    for prefix, (code, name) in GST_STATE_PREFIX_MAP.items()
    if prefix != "28"
}

ROOT = get_resource_root()
HSN_CATALOG_PATH = ROOT / "datasets" / "hsn_master_d2c.json"


def _is_safe_decimal(val: Decimal, limit: Decimal = MAX_SAFE_MONEY) -> bool:
    return val.is_finite() and abs(val) <= limit


def _q(amount: Decimal) -> Decimal:
    if not amount.is_finite():
        raise ValueError(f"Non-finite monetary value: {amount}")
    try:
        return amount.quantize(PAISE, rounding=ROUND_HALF_UP)
    except InvalidOperation as exc:
        raise ValueError(f"Monetary value out of supported precision range: {amount}") from exc


def _q_fx(amount: Decimal) -> Decimal:
    if not amount.is_finite():
        raise ValueError(f"Non-finite FX rate: {amount}")
    try:
        return amount.quantize(FX_SCALE, rounding=ROUND_HALF_UP)
    except InvalidOperation as exc:
        raise ValueError(f"FX rate out of supported precision range: {amount}") from exc


def format_fx_rate(rate: Decimal) -> str:
    """Format FX rate with 2 decimals for exact paise rates and 3-4 decimals when needed."""
    quantized = _q_fx(rate)
    whole, frac = format(quantized, "f").split(".")
    if frac[2:] == "00":
        return f"{whole}.{frac[:2]}"
    return f"{whole}.{frac.rstrip('0')}"


def format_inr(amount: Decimal, *, always_paise: bool = False) -> str:
    """Indian rupee text: ₹1,23,456.50; paise are left out when zero unless asked for."""
    whole, paise = f"{abs(_q(amount)):.2f}".split(".")
    head, tail = whole[:-3], whole[-3:]
    groups: list[str] = []
    while head:
        groups.insert(0, head[-2:])
        head = head[:-2]
    text = ",".join([*groups, tail]) + ("" if paise == "00" and not always_paise else f".{paise}")
    return f"{'-' if amount < ZERO else ''}₹{text}"


def format_pct(rate: Decimal) -> str:
    """A rate as text (0.05 -> '5%', 0.025 -> '2.5%') without integer truncation."""
    text = format((rate * HUNDRED).normalize(), "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return f"{text}%"


def _coupon_cliff_hint(
    unit_paid: Decimal,
    low_rate: Decimal,
    high_rate: Decimal,
    over_tax: Decimal,
    quantity: Decimal = ONE,
) -> str:
    pieces = "" if quantity == ONE else f" on {format(quantity.normalize(), 'f')} pieces"
    return (
        "With this discount the price before GST falls to "
        f"{format_inr(_q(unit_paid / (ONE + low_rate)))}, so GST is {format_pct(low_rate)}, "
        f"not {format_pct(high_rate)}. If Shopify still charges {format_pct(high_rate)}, "
        f"you collect {format_inr(over_tax)} too much{pieces}."
    )


def _dead_zone_hint(
    unit_paid: Decimal,
    low_rate: Decimal,
    high_rate: Decimal,
    max_low_inclusive: Decimal,
    dead_zone_high: Decimal,
) -> str:
    return (
        f"At {format_inr(unit_paid)} a piece neither GST rate fits cleanly. Charge "
        f"{format_inr(max_low_inclusive)} or less ({format_pct(low_rate)} GST), or "
        f"{format_inr(dead_zone_high + PAISE)} or more ({format_pct(high_rate)} GST)."
    )


def _normalize_gst_state(raw_state: str) -> str:
    """Normalize state name, 2-letter code, or 2-digit GST state prefix into canonical code."""
    cleaned = raw_state.strip().upper()
    if cleaned in GST_STATE_PREFIX_MAP:
        return GST_STATE_PREFIX_MAP[cleaned][0]
    return normalize_state_code(raw_state)


def get_gst_state_display(raw_state: str) -> str:
    """Return Rule 46 compliant 'State Name (2-digit GST Code)' label (e.g. 'Maharashtra (27)')."""
    code = _normalize_gst_state(raw_state)
    return STATE_CODE_TO_DISPLAY.get(code, code)


def _split_equal_tax_and_taxable(
    paid_amount: Decimal,
    gst_rate: Decimal,
    seller_code: str,
    buyer_code: str,
) -> tuple[TaxSupplyType, Decimal, Decimal, Decimal, Decimal, Decimal]:
    """Compute (supply_type, taxable, cgst, sgst, igst, total_tax) enforcing CGST == SGST."""
    raw_taxable = _q(paid_amount / (ONE + gst_rate))
    raw_tax = _q(paid_amount - raw_taxable)
    if seller_code == buyer_code:
        cgst = _q(raw_tax / TWO)
        sgst = cgst
        if _q(cgst + sgst) > paid_amount and cgst >= PAISE:
            cgst = _q(cgst - PAISE)
            sgst = cgst
        total_tax = _q(cgst + sgst)
        taxable = _q(paid_amount - total_tax)
        return TaxSupplyType.INTRA_STATE, taxable, cgst, sgst, ZERO, total_tax
    return TaxSupplyType.INTER_STATE, raw_taxable, ZERO, ZERO, raw_tax, raw_tax


def _allocate_combo_amounts(total_combo: Decimal, weights: list[Decimal]) -> list[Decimal]:
    """Allocate combo total across items using floor + largest-remainder (never produces negatives)."""
    if not weights:
        return []
    sum_w = sum(weights, ZERO)
    if sum_w <= ZERO:
        weights = [ONE for _ in weights]
        sum_w = Decimal(len(weights))

    exact_shares = [total_combo * (w / sum_w) for w in weights]
    floored = [share.quantize(PAISE, rounding=ROUND_DOWN) for share in exact_shares]
    remainders = [share - fl for share, fl in zip(exact_shares, floored, strict=True)]

    total_paise_diff = int((total_combo - sum(floored, ZERO)) * HUNDRED)
    order = sorted(range(len(weights)), key=lambda i: remainders[i], reverse=True)
    for step in range(max(0, total_paise_diff)):
        idx = order[step % len(order)]
        floored[idx] = _q(floored[idx] + PAISE)
    return floored


@lru_cache(maxsize=1)
def load_hsn_catalog() -> tuple[HSNEntry, ...]:
    """Load the official D2C GST 2.0 HSN/SAC catalog from datasets/hsn_master_d2c.json."""
    raw = json.loads(HSN_CATALOG_PATH.read_text(encoding="utf-8"))
    return tuple(HSNEntry.model_validate(item) for item in raw.get("entries", []))


def resolve_hsn_for_date(entry: HSNEntry, supply_date: date | None = None) -> HSNEntry | None:
    """Resolve an HSN entry's effective-date schedule for a supply date (None = current GST 2.0)."""
    if supply_date is not None and supply_date < GST_INCEPTION_DATE:
        return None

    if entry.rate_schedules:
        chosen = None
        if supply_date is None:
            for schedule in entry.rate_schedules:
                if schedule.effective_to is None:
                    chosen = schedule
                    break
            if chosen is None:
                chosen = max(entry.rate_schedules, key=lambda s: s.effective_from)
        else:
            for schedule in entry.rate_schedules:
                if schedule.effective_from <= supply_date and (
                    schedule.effective_to is None or supply_date <= schedule.effective_to
                ):
                    chosen = schedule
                    break
        if chosen is None:
            return None
        return entry.model_copy(
            update={
                "rate_rule": chosen.rate_rule,
                "flat_rate": chosen.flat_rate,
                "low_rate": chosen.low_rate,
                "high_rate": chosen.high_rate,
                "threshold_pretax": chosen.threshold_pretax,
                "effective_from": chosen.effective_from,
                "effective_to": chosen.effective_to,
                "notification_ref": chosen.notification_ref,
            }
        )

    if supply_date is not None:
        if supply_date < entry.effective_from:
            return None
        if entry.effective_to is not None and supply_date > entry.effective_to:
            return None
    return entry


def _entry_rate_signature(entry: HSNEntry) -> tuple[tuple[object, ...], ...]:
    if entry.rate_schedules:
        return tuple(
            (
                schedule.effective_from,
                schedule.effective_to,
                schedule.rate_rule,
                schedule.flat_rate,
                schedule.low_rate,
                schedule.high_rate,
                schedule.threshold_pretax,
            )
            for schedule in entry.rate_schedules
        )
    return (
        (
            entry.effective_from,
            entry.effective_to,
            entry.rate_rule,
            entry.flat_rate,
            entry.low_rate,
            entry.high_rate,
            entry.threshold_pretax,
        ),
    )


def lookup_hsn(query: str, supply_date: date | None = None) -> HSNEntry | None:
    """Resolve an HSN/SAC entry strictly without dangerous 6-digit sibling collisions.

    - Exact 6-digit/8-digit code match -> returns entry
    - 8-digit child of an exact 6-digit catalog entry -> returns entry
    - Exact 4-digit heading ONLY when the heading is uniform across all entries,
      has no split-rate warnings, and is not a known split heading
    - Unlisted 6-digit codes (e.g. 340130 body wash vs 340111 soap bar) return None so they
      NEVER silently inherit a sibling's 5% or 40% GST rate!
    - Civil dates before GST inception (2017-07-01) are rejected; None defaults to the
      currently active GST 2.0 schedule.
    """
    cleaned = query.strip()
    if not cleaned or not (cleaned.isascii() and cleaned.isdigit()):
        return None
    if supply_date is not None and supply_date < GST_INCEPTION_DATE:
        return None
    entries = load_hsn_catalog()
    for entry in entries:
        if entry.code == cleaned:
            return resolve_hsn_for_date(entry, supply_date=supply_date)
    if len(cleaned) == 8:
        prefix6 = cleaned[:6]
        for entry in entries:
            if entry.code == prefix6:
                return resolve_hsn_for_date(entry, supply_date=supply_date)
        return None
    if len(cleaned) == 4:
        if cleaned in SPLIT_4DIGIT_HEADINGS or cleaned not in UNIFORM_4DIGIT_HEADINGS:
            return None
        group = [entry for entry in entries if entry.code.startswith(cleaned)]
        if not group or any(entry.rate_checks for entry in group):
            return None
        if len({_entry_rate_signature(entry) for entry in group}) != 1:
            return None
        return resolve_hsn_for_date(group[0], supply_date=supply_date)
    return None


def search_hsn_catalog(query: str = "", supply_date: date | None = None) -> list[HSNEntry]:
    """Search D2C HSN/SAC master entries by code, category, description, or everyday words."""
    resolved: list[HSNEntry] = []
    for entry in load_hsn_catalog():
        eff = resolve_hsn_for_date(entry, supply_date=supply_date)
        if eff is not None:
            resolved.append(eff)
    q = query.strip().lower()
    if not q:
        return resolved
    return [
        e
        for e in resolved
        if q in e.code.lower()
        or q in e.category.lower()
        or q in e.description.lower()
        or keyword_hit(query, e)
    ]


def compute_gstin_checksum_char(first_14: str) -> str:
    """Compute the 15th GSTN Mod-36 checksum character for the first 14 characters."""
    total = 0
    for idx, ch in enumerate(first_14):
        val = GSTIN_CHARSET.index(ch)
        factor = 1 if idx % 2 == 0 else 2
        prod = val * factor
        total += (prod // 36) + (prod % 36)
    check_idx = (36 - (total % 36)) % 36
    return GSTIN_CHARSET[check_idx]


class _HonestGSTINValidationResult(GSTINValidationResult):
    """GSTIN format/checksum result with honest portal-verification wording."""

    model_config = ConfigDict(frozen=True)

    verification_status: str = "format_only"
    verification_note: str = ""


def gstin_format_verification_note(
    *,
    valid: bool,
    state_name: str = "",
    error: str = "",
) -> str:
    if valid:
        place = state_name or "India"
        return (
            f"GSTIN format looks right ({place}) — verify active status on gst.gov.in"
        )
    detail = error or "One of its letters or digits is wrong."
    return f"GSTIN format is not valid: {detail}"


def validate_gstin(gstin: str) -> GSTINValidationResult:
    """Validate GSTIN structure + Mod-36 checksum only (never claims portal-active status)."""
    code = gstin.strip().upper()
    if len(code) != 15:
        error = f"A GST number has 15 characters, this one has {len(code)}."
        return _HonestGSTINValidationResult(
            gstin=code,
            valid=False,
            error=error,
            verification_status="format_invalid",
            verification_note=gstin_format_verification_note(valid=False, error=error),
        )
    if not GSTIN_STRUCT_RE.match(code):
        error = (
            "This does not look like a GST number. It starts with 2 digits for the state, then "
            "comes the PAN with 10 characters."
        )
        return _HonestGSTINValidationResult(
            gstin=code,
            valid=False,
            error=error,
            verification_status="format_invalid",
            verification_note=gstin_format_verification_note(valid=False, error=error),
        )
    state_prefix = code[:2]
    if state_prefix not in GST_STATE_PREFIX_MAP:
        error = f"No state has the number {state_prefix}, the first two digits of this GST number."
        return _HonestGSTINValidationResult(
            gstin=code,
            valid=False,
            error=error,
            verification_status="format_invalid",
            verification_note=gstin_format_verification_note(valid=False, error=error),
        )
    expected_check = compute_gstin_checksum_char(code[:14])
    if code[14] != expected_check:
        error = "One of its letters or digits is wrong. Compare it with the bill or the certificate."
        return _HonestGSTINValidationResult(
            gstin=code,
            valid=False,
            error=error,
            verification_status="format_invalid",
            verification_note=gstin_format_verification_note(valid=False, error=error),
        )
    state_code, state_name = GST_STATE_PREFIX_MAP[state_prefix]
    return _HonestGSTINValidationResult(
        gstin=code,
        valid=True,
        state_code=state_code,
        state_name=state_name,
        pan=code[2:12],
        verification_status="format_only",
        verification_note=gstin_format_verification_note(
            valid=True, state_name=state_name
        ),
    )


def compute_apparel_gst(
    mrp: Decimal,
    discount: Decimal,
    seller_state: str,
    buyer_state: str,
    supply_date: date | None = None,
) -> GSTCheckResult:
    """Compute GST liability on apparel/footwear with effective-date rates and exact CGST == SGST."""
    seller_code = _normalize_gst_state(seller_state)
    buyer_code = _normalize_gst_state(buyer_state)
    supply_type = (
        TaxSupplyType.INTRA_STATE if seller_code == buyer_code else TaxSupplyType.INTER_STATE
    )

    if seller_code not in VALID_STATE_CODES or buyer_code not in VALID_STATE_CODES:
        return GSTCheckResult(
            safe_end_state=SafeEndState.HARD_INTEGRITY_BLOCK,
            supply_type=supply_type,
            paid_amount=ZERO,
            taxable_value=ZERO,
            gst_rate=ZERO,
            triage_bucket=TriageBucket.A,
            warnings=(
                f"Invalid Indian GST state: seller '{seller_state}', buyer '{buyer_state}'. "
                "Use a valid state name, 2-letter code, or 2-digit GST state prefix.",
            ),
        )

    if supply_date is not None and supply_date < GST_INCEPTION_DATE:
        return GSTCheckResult(
            safe_end_state=SafeEndState.HARD_INTEGRITY_BLOCK,
            supply_type=supply_type,
            paid_amount=ZERO,
            taxable_value=ZERO,
            gst_rate=ZERO,
            triage_bucket=TriageBucket.A,
            warnings=("Supply date precedes India GST inception (2017-07-01).",),
        )

    if (
        not _is_safe_decimal(mrp)
        or not _is_safe_decimal(discount)
        or mrp <= ZERO
        or discount < ZERO
        or discount >= mrp
    ):
        return GSTCheckResult(
            safe_end_state=SafeEndState.HARD_INTEGRITY_BLOCK,
            supply_type=supply_type,
            paid_amount=ZERO,
            taxable_value=ZERO,
            gst_rate=ZERO,
            triage_bucket=TriageBucket.A,
            warnings=("Invalid MRP or discount amount: must satisfy 0 <= discount < mrp.",),
        )

    if supply_date is not None and supply_date < GST_2_0_EFFECTIVE_DATE:
        regime = "pre_gst_2_0"
        low_rate = RATE_5
        high_rate = RATE_12
        threshold_pretax = PRE_GST2_APPAREL_PRETAX_THRESHOLD
        max_low_inclusive = Decimal("1050.00")
        dead_zone_low = PRE_GST2_DEAD_ZONE_LOW
        dead_zone_high = PRE_GST2_DEAD_ZONE_HIGH
    else:
        regime = "gst_2_0"
        low_rate = RATE_5
        high_rate = RATE_18
        threshold_pretax = APPAREL_PRETAX_THRESHOLD
        max_low_inclusive = Decimal("2625.00")
        dead_zone_low = MRP_DEAD_ZONE_LOW
        dead_zone_high = MRP_DEAD_ZONE_HIGH

    paid_amount = _q(mrp - discount)
    meta_base: dict[str, object] = {"regime": regime}
    if supply_date is not None:
        meta_base["supply_date"] = supply_date.isoformat()

    if dead_zone_low <= paid_amount <= dead_zone_high:
        supply_type, taxable_high, cgst, sgst, igst, total_tax = _split_equal_tax_and_taxable(
            paid_amount, high_rate, seller_code, buyer_code
        )
        return GSTCheckResult(
            safe_end_state=SafeEndState.NEEDS_REVIEW,
            supply_type=supply_type,
            paid_amount=paid_amount,
            taxable_value=taxable_high,
            gst_rate=high_rate,
            cgst=cgst,
            sgst=sgst,
            igst=igst,
            total_tax=total_tax,
            triage_bucket=TriageBucket.C,
            warnings=(
                _dead_zone_hint(
                    paid_amount, low_rate, high_rate, max_low_inclusive, dead_zone_high
                ),
            ),
            metadata={**meta_base, "dead_zone": True},
        )

    mrp_pre_tax_high = _q(mrp / (ONE + high_rate))
    static_mrp_is_high = mrp_pre_tax_high > threshold_pretax

    statutory_rate = low_rate if paid_amount <= max_low_inclusive else high_rate
    supply_type, taxable_value, cgst, sgst, igst, total_tax = _split_equal_tax_and_taxable(
        paid_amount, statutory_rate, seller_code, buyer_code
    )

    if static_mrp_is_high and statutory_rate == low_rate and discount > ZERO:
        _, _, _, _, _, shopify_tax = _split_equal_tax_and_taxable(
            paid_amount, high_rate, seller_code, buyer_code
        )
        over_tax_risk = max(ZERO, _q(shopify_tax - total_tax))
        return GSTCheckResult(
            safe_end_state=SafeEndState.NEEDS_REVIEW,
            supply_type=supply_type,
            paid_amount=paid_amount,
            taxable_value=taxable_value,
            gst_rate=statutory_rate,
            cgst=cgst,
            sgst=sgst,
            igst=igst,
            total_tax=total_tax,
            over_tax_risk=over_tax_risk,
            triage_bucket=TriageBucket.C,
            warnings=(_coupon_cliff_hint(paid_amount, statutory_rate, high_rate, over_tax_risk),),
            metadata={
                **meta_base,
                "coupon_cliff": True,
                "shopify_static_tax": str(shopify_tax),
            },
        )

    return GSTCheckResult(
        safe_end_state=SafeEndState.AUTO_VERIFIED,
        supply_type=supply_type,
        paid_amount=paid_amount,
        taxable_value=taxable_value,
        gst_rate=statutory_rate,
        cgst=cgst,
        sgst=sgst,
        igst=igst,
        total_tax=total_tax,
        metadata=meta_base,
    )


def compute_rcm_igst(usd_amount: Decimal, fx_rate: Decimal) -> Decimal:
    """Compute 18% IGST under Reverse Charge Mechanism (Sec 5(3) IGST Act) on foreign SaaS."""
    if (
        not _is_safe_decimal(usd_amount)
        or not _is_safe_decimal(fx_rate)
        or usd_amount < ZERO
        or fx_rate <= ZERO
    ):
        raise ValueError("USD amount must be non-negative and FX rate must be positive.")
    inr_value = _q(usd_amount * fx_rate)
    return _q(inr_value * RATE_18)


def validate_hsn_digits(hsn: str, aato_inr: Decimal, is_b2b: bool) -> bool:
    """Validate ASCII HSN/SAC digit length under Notification 78/2020-CT & May 2025 Table 12.

    - AATO > Rs 5 Cr: strictly 6 or 8 ASCII digits mandatory for both B2B and B2C.
    - AATO <= Rs 5 Cr: strictly 4, 6, or 8 ASCII digits mandatory for B2B; optional (blank or 4/6/8) for B2C.
    """
    code = hsn.strip()
    is_ascii_digits = code.isascii() and code.isdigit()
    if aato_inr > FIVE_CRORE_INR:
        return is_ascii_digits and len(code) in {6, 8}
    if is_b2b:
        return is_ascii_digits and len(code) in {4, 6, 8}
    if code == "":
        return True
    return is_ascii_digits and len(code) in {4, 6, 8}


def _resolve_item_rate(
    entry: HSNEntry | None,
    unit_mrp: Decimal,
    unit_discount: Decimal,
    quantity: Decimal,
    suppress_cliff: bool = False,
) -> tuple[Decimal, Decimal, list[str], list[ReconciliationException]]:
    """Return (statutory_rate, total_over_tax_risk, warnings, exceptions) for one line."""
    warnings: list[str] = []
    exceptions: list[ReconciliationException] = []
    unit_paid = _q(unit_mrp - unit_discount)

    if entry is None:
        msg = (
            "HSN/SAC code is blank or unlisted in Lemon's verified GST 2.0 catalog — "
            "defaulted to conservative 18% GST pending CA confirmation."
        )
        warnings.append(msg)
        exceptions.append(
            ReconciliationException(
                source="gst2_engine",
                code="GST_RATE_ASSUMED_UNVERIFIED",
                severity=SafeEndState.NEEDS_REVIEW,
                bucket=TriageBucket.C,
                amount_diff=_q(unit_paid * quantity),
                narration=msg,
            )
        )
        return RATE_18, ZERO, warnings, exceptions

    if entry.rate_rule not in THRESHOLD_RATE_RULES:
        return entry.flat_rate, ZERO, warnings, exceptions

    max_low_inclusive = _q(entry.threshold_pretax * (ONE + entry.low_rate))
    dead_zone_low = _q(max_low_inclusive + PAISE)
    dead_zone_high = _q(entry.threshold_pretax * (ONE + entry.high_rate))

    if dead_zone_low <= unit_paid <= dead_zone_high:
        msg = _dead_zone_hint(
            unit_paid, entry.low_rate, entry.high_rate, max_low_inclusive, dead_zone_high
        )
        warnings.append(msg)
        exceptions.append(
            ReconciliationException(
                source="gst2_engine",
                code="MRP_DEAD_ZONE",
                severity=SafeEndState.NEEDS_REVIEW,
                bucket=TriageBucket.C,
                amount_diff=unit_paid,
                narration=msg,
                metadata={"hsn_code": entry.code},
            )
        )
        return entry.high_rate, ZERO, warnings, exceptions

    statutory_rate = entry.low_rate if unit_paid <= max_low_inclusive else entry.high_rate
    mrp_pre_tax_high = _q(unit_mrp / (ONE + entry.high_rate))
    over_tax_risk = ZERO
    if (
        not suppress_cliff
        and mrp_pre_tax_high > entry.threshold_pretax
        and statutory_rate == entry.low_rate
        and unit_discount > ZERO
        and entry.high_rate > entry.low_rate
    ):
        unit_legal_tax = _q(unit_paid - _q(unit_paid / (ONE + statutory_rate)))
        unit_static_high_tax = _q(unit_paid - _q(unit_paid / (ONE + entry.high_rate)))
        over_tax_risk = max(ZERO, _q((unit_static_high_tax - unit_legal_tax) * quantity))
        msg = _coupon_cliff_hint(
            unit_paid, statutory_rate, entry.high_rate, over_tax_risk, quantity
        )
        warnings.append(msg)
        exceptions.append(
            ReconciliationException(
                source="gst2_engine",
                code="COUPON_CLIFF_OVER_TAX",
                severity=SafeEndState.NEEDS_REVIEW,
                bucket=TriageBucket.C,
                amount_diff=over_tax_risk,
                narration=msg,
                metadata={"hsn_code": entry.code},
            )
        )
    return statutory_rate, over_tax_risk, warnings, exceptions


def _is_override_active(override: SKUHsnOverrideRecord, supply_date: date | None) -> bool:
    """Return True when a SKU-to-HSN override applies for the given supply date."""
    if supply_date is None:
        return override.effective_to is None
    return (override.effective_from is None or override.effective_from <= supply_date) and (
        override.effective_to is None or supply_date <= override.effective_to
    )


def compute_d2c_gst(
    request: MultiSlabCheckRequest,
    sku_hsn_overrides: dict[str, SKUHsnOverrideRecord] | None = None,
) -> MultiSlabCheckResult:
    """Compute multi-slab GST, Mixed Supply combos (Sec 8(b)), and Table 12A/12B HSN rows."""
    seller_code = _normalize_gst_state(request.seller_state)
    buyer_code = _normalize_gst_state(request.buyer_state)
    supply_type = (
        TaxSupplyType.INTRA_STATE if seller_code == buyer_code else TaxSupplyType.INTER_STATE
    )

    exceptions: list[ReconciliationException] = []
    top_warnings: list[str] = []

    if not _is_safe_decimal(request.aato_inr) or request.aato_inr < ZERO:
        exceptions.append(
            ReconciliationException(
                source="gst2_engine",
                code="INVALID_AATO",
                severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                bucket=TriageBucket.A,
                amount_diff=ZERO,
                narration="Annual turnover (AATO) must be >= Rs 0.00 and within supported bounds.",
            )
        )

    if seller_code not in VALID_STATE_CODES:
        exceptions.append(
            ReconciliationException(
                source="gst2_engine",
                code="INVALID_SELLER_STATE",
                severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                bucket=TriageBucket.A,
                amount_diff=ZERO,
                narration=f"Invalid seller state '{request.seller_state}'. Use a valid Indian state.",
            )
        )
    if buyer_code not in VALID_STATE_CODES:
        exceptions.append(
            ReconciliationException(
                source="gst2_engine",
                code="INVALID_BUYER_STATE",
                severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                bucket=TriageBucket.A,
                amount_diff=ZERO,
                narration=f"Invalid buyer state '{request.buyer_state}'. Use a valid Indian state.",
            )
        )

    is_b2b = bool(request.buyer_gstin.strip())
    buyer_gstin_valid = True
    if is_b2b:
        gstin_check = validate_gstin(request.buyer_gstin)
        buyer_gstin_valid = gstin_check.valid
        if not gstin_check.valid:
            exceptions.append(
                ReconciliationException(
                    source="gst2_engine",
                    code="INVALID_BUYER_GSTIN",
                    severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                    bucket=TriageBucket.A,
                    amount_diff=ZERO,
                    narration=f"Buyer GSTIN '{request.buyer_gstin}' failed validation: {gstin_check.error}",
                )
            )
        elif buyer_code in VALID_STATE_CODES and gstin_check.state_code != buyer_code:
            msg = (
                f"Buyer GSTIN state ({gstin_check.state_code} - {gstin_check.state_name}) "
                f"does not match delivery state ({buyer_code}). Confirm Place of Supply before filing B2B."
            )
            top_warnings.append(msg)
            exceptions.append(
                ReconciliationException(
                    source="gst2_engine",
                    code="GSTIN_STATE_MISMATCH",
                    severity=SafeEndState.NEEDS_REVIEW,
                    bucket=TriageBucket.C,
                    amount_diff=ZERO,
                    narration=msg,
                )
            )

    if request.supply_date is not None and request.supply_date < GST_INCEPTION_DATE:
        exceptions.append(
            ReconciliationException(
                source="gst2_engine",
                code="PRE_GST_SUPPLY_DATE",
                severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                bucket=TriageBucket.A,
                amount_diff=ZERO,
                narration="Supply date precedes India GST inception (2017-07-01).",
            )
        )
        return MultiSlabCheckResult(
            safe_end_state=SafeEndState.HARD_INTEGRITY_BLOCK,
            supply_type=supply_type,
            is_b2b=is_b2b,
            buyer_gstin_valid=buyer_gstin_valid,
            supply_date=request.supply_date,
            exceptions=tuple(exceptions),
            warnings=tuple(top_warnings),
        )

    if not request.items:
        exceptions.append(
            ReconciliationException(
                source="gst2_engine",
                code="EMPTY_ITEMS",
                severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                bucket=TriageBucket.A,
                amount_diff=ZERO,
                narration="At least one product or service item is required.",
            )
        )
        return MultiSlabCheckResult(
            safe_end_state=SafeEndState.HARD_INTEGRITY_BLOCK,
            supply_type=supply_type,
            is_b2b=is_b2b,
            buyer_gstin_valid=buyer_gstin_valid,
            supply_date=request.supply_date,
            exceptions=tuple(exceptions),
            warnings=tuple(top_warnings),
        )

    if request.is_combo_pack and request.combo_price_inclusive is not None:
        if (
            not _is_safe_decimal(request.combo_price_inclusive)
            or request.combo_price_inclusive <= ZERO
        ):
            exceptions.append(
                ReconciliationException(
                    source="gst2_engine",
                    code="INVALID_COMBO_PRICE",
                    severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                    bucket=TriageBucket.A,
                    amount_diff=ZERO,
                    narration="Combo pack price must be strictly greater than Rs 0.00 and finite.",
                )
            )

    override_map: dict[str, SKUHsnOverrideRecord] = {
        k.strip().upper(): v for k, v in (sku_hsn_overrides or {}).items()
    }

    # First pass: validate line items, HSN digits, catalog entries, and standalone rates.
    prepared: list[
        tuple[
            int,
            HSNEntry | None,
            Decimal,
            Decimal,
            Decimal,
            list[str],
            list[ReconciliationException],
            str,
            str,
        ]
    ] = []
    for idx, item in enumerate(request.items):
        if (
            not _is_safe_decimal(item.quantity, MAX_SAFE_QTY)
            or not _is_safe_decimal(item.mrp_inclusive)
            or not _is_safe_decimal(item.discount_amount)
            or item.quantity < MIN_SAFE_QTY
            or item.mrp_inclusive <= ZERO
            or item.discount_amount < ZERO
            or item.discount_amount >= item.mrp_inclusive
        ):
            exceptions.append(
                ReconciliationException(
                    source="gst2_engine",
                    code="INVALID_LINE_ITEM",
                    severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                    bucket=TriageBucket.A,
                    amount_diff=ZERO,
                    narration=(
                        f"Item '{item.description}' has invalid quantity ({item.quantity}), "
                        f"MRP (Rs {item.mrp_inclusive}), or discount (Rs {item.discount_amount})."
                    ),
                    metadata={"description": item.description},
                )
            )
            continue

        line_paid = _q((item.mrp_inclusive - item.discount_amount) * item.quantity)
        if not _is_safe_decimal(line_paid):
            exceptions.append(
                ReconciliationException(
                    source="gst2_engine",
                    code="INVALID_LINE_ITEM",
                    severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                    bucket=TriageBucket.A,
                    amount_diff=ZERO,
                    narration=f"Line total for '{item.description}' exceeds maximum supported value.",
                    metadata={"description": item.description},
                )
            )
            continue

        sku_key = item.sku.strip().upper()
        override = override_map.get(sku_key) if sku_key else None
        if override is not None and not _is_override_active(override, request.supply_date):
            override = None

        if override is not None:
            hsn_clean = override.hsn_code.strip()
            override_uqc = override.uqc.strip().upper()
            if override.custom_gst_rate is not None:
                entry: HSNEntry | None = HSNEntry(
                    code=hsn_clean,
                    chapter=hsn_clean[:2],
                    category="custom_override",
                    description=override.description or item.description,
                    rate_rule="flat",
                    flat_rate=override.custom_gst_rate,
                    low_rate=override.custom_gst_rate,
                    high_rate=override.custom_gst_rate,
                    threshold_pretax=ZERO,
                    uqc=override.uqc.strip().upper()
                    or item.uqc.strip().upper()
                    or ("NA" if hsn_clean.startswith("99") else "PCS"),
                    is_service=hsn_clean.startswith("99"),
                    effective_from=override.effective_from or GST_INCEPTION_DATE,
                    effective_to=override.effective_to,
                    notification_ref="User SKU-HSN Override",
                )
            else:
                entry = lookup_hsn(hsn_clean, supply_date=request.supply_date)
        else:
            hsn_clean = item.hsn_code.strip()
            override_uqc = ""
            entry = lookup_hsn(hsn_clean, supply_date=request.supply_date)

        if not validate_hsn_digits(hsn_clean, request.aato_inr, is_b2b=is_b2b):
            min_req = 6 if request.aato_inr > FIVE_CRORE_INR else 4
            msg = (
                f"May 2025 Table 12 HSN rule failed for '{item.description}': "
                f"HSN '{hsn_clean or 'BLANK'}' must be 4/6/8 ASCII digits (min {min_req} digits "
                f"for {'AATO > Rs 5 Cr' if min_req == 6 else 'B2B invoice'})."
            )
            top_warnings.append(msg)
            exceptions.append(
                ReconciliationException(
                    source="gst2_engine",
                    code="TABLE12_HSN_INVALID",
                    severity=SafeEndState.NEEDS_REVIEW,
                    bucket=TriageBucket.C,
                    amount_diff=line_paid,
                    narration=msg,
                    metadata={"sku": item.sku, "hsn_code": hsn_clean},
                )
            )

        if hsn_clean and entry is None:
            msg = (
                f"HSN '{hsn_clean}' for '{item.description}' is not in Lemon's verified "
                "GST 2.0 D2C catalog (6-digit subheading must match explicitly). Confirm rate against GSTN Table 12 dropdown."
            )
            top_warnings.append(msg)
            exceptions.append(
                ReconciliationException(
                    source="gst2_engine",
                    code="TABLE12_HSN_UNLISTED",
                    severity=SafeEndState.NEEDS_REVIEW,
                    bucket=TriageBucket.C,
                    amount_diff=line_paid,
                    narration=msg,
                    metadata={"sku": item.sku, "hsn_code": hsn_clean},
                )
            )

        rate, over_tax, item_warns, item_excs = _resolve_item_rate(
            entry=entry,
            unit_mrp=item.mrp_inclusive,
            unit_discount=item.discount_amount,
            quantity=item.quantity,
        )
        if entry is not None:
            rate_check = triggered_rate_check(item.description, entry)
            if rate_check is not None:
                check_msg = rate_check.question
                item_warns = [*item_warns, check_msg]
                item_excs = [
                    *item_excs,
                    ReconciliationException(
                        source="gst2_engine",
                        code="HSN_RATE_CHECK",
                        severity=SafeEndState.NEEDS_REVIEW,
                        bucket=TriageBucket.C,
                        amount_diff=line_paid,
                        narration=check_msg,
                        metadata={"hsn_code": entry.code},
                    ),
                ]
                rate = max(rate, rate_check.rate)
        prepared.append(
            (idx, entry, rate, over_tax, line_paid, item_warns, item_excs, hsn_clean, override_uqc)
        )

    # Determine Mixed Supply (Sec 8(b)) and single-price apparel/footwear threshold combo rules.
    distinct_rates = {row[2] for row in prepared}
    is_mixed_combo = bool(request.is_combo_pack and len(prepared) >= 2 and len(distinct_rates) > 1)
    applied_combo_rate: Decimal | None = None

    combo_override = (
        _q(request.combo_price_inclusive)
        if (
            request.is_combo_pack
            and request.combo_price_inclusive is not None
            and _is_safe_decimal(request.combo_price_inclusive)
            and request.combo_price_inclusive > ZERO
        )
        else None
    )
    total_combo_price = combo_override if combo_override is not None else sum((r[4] for r in prepared), ZERO)

    threshold_combo_entries: list[HSNEntry] = []
    if (
        request.is_combo_pack
        and len(prepared) >= 2
        and all(
            row[1] is not None and row[1].rate_rule in THRESHOLD_RATE_RULES for row in prepared
        )
    ):
        threshold_combo_entries = [row[1] for row in prepared if row[1] is not None]

    if is_mixed_combo:
        applied_combo_rate = max(distinct_rates)
        pct_high = int(applied_combo_rate * HUNDRED)
        pct_low = int(min(distinct_rates) * HUNDRED)
        combo_msg = (
            f"Mixed Supply Alert (CGST Section 8(b)): Bundling a {pct_low}% item with a "
            f"{pct_high}% item for one combined combo price forces {pct_high}% GST on the ENTIRE "
            "combo pack. Tip: Show separate itemized prices on the invoice to keep the lower 5% rate on eligible items."
        )
        top_warnings.append(combo_msg)
        exceptions.append(
            ReconciliationException(
                source="gst2_engine",
                code="MIXED_SUPPLY_HIGHEST_RATE",
                severity=SafeEndState.NEEDS_REVIEW,
                bucket=TriageBucket.C,
                amount_diff=ZERO,
                narration=combo_msg,
                metadata={"applied_rate": str(applied_combo_rate)},
            )
        )
    elif threshold_combo_entries and total_combo_price > min(
        _q(e.threshold_pretax * (ONE + e.low_rate)) for e in threshold_combo_entries
    ):
        # Single-SKU indivisible threshold combo crossing the strictest low-rate ceiling.
        combo_high_rate = max(e.high_rate for e in threshold_combo_entries)
        combo_threshold = min(e.threshold_pretax for e in threshold_combo_entries)
        applied_combo_rate = combo_high_rate
        is_mixed_combo = True
        combo_thresh_msg = (
            f"Apparel/Footwear Combo Threshold Alert: Selling these garments as a single indivisible "
            f"combo SKU at Rs {total_combo_price} pushes the single-SKU value above Rs {combo_threshold} "
            f"pre-tax ({int(combo_high_rate * HUNDRED)}% GST). Bill each garment as a separate priced "
            "line item to retain the 5% GST slab!"
        )
        top_warnings.append(combo_thresh_msg)
        exceptions.append(
            ReconciliationException(
                source="gst2_engine",
                code="COMBO_THRESHOLD_18_SLAB",
                severity=SafeEndState.NEEDS_REVIEW,
                bucket=TriageBucket.C,
                amount_diff=total_combo_price,
                narration=combo_thresh_msg,
                metadata={"applied_rate": str(combo_high_rate)},
            )
        )

    # Suppress moot standalone coupon-cliff risk when combo override already forces the high slab.
    for row in prepared:
        row_entry = row[1]
        cliff_moot = (
            applied_combo_rate is not None
            and row_entry is not None
            and applied_combo_rate >= row_entry.high_rate
        )
        for ex in row[6]:
            if cliff_moot and ex.code == "COUPON_CLIFF_OVER_TAX":
                continue
            exceptions.append(ex)

    # Safe largest-remainder combo allocation (guaranteed non-negative on every line!).
    if combo_override is not None and prepared:
        allocated_paid = _allocate_combo_amounts(combo_override, [row[4] for row in prepared])
    else:
        allocated_paid = [row[4] for row in prepared]

    item_results: list[MultiSlabItemResult] = []
    resolved_group_desc: dict[tuple[str, str, Decimal], str] = {}
    eff_seller = seller_code if seller_code in VALID_STATE_CODES else "MH"
    eff_buyer = buyer_code if buyer_code in VALID_STATE_CODES else eff_seller

    for pos, (
        orig_idx,
        entry,
        standalone_rate,
        over_tax,
        _line_paid,
        item_warns,
        _item_excs,
        hsn_clean,
        override_uqc,
    ) in enumerate(prepared):
        item = request.items[orig_idx]
        alloc_paid = allocated_paid[pos]
        effective_rate = applied_combo_rate if applied_combo_rate is not None else standalone_rate
        if (
            applied_combo_rate is not None
            and entry is not None
            and applied_combo_rate >= entry.high_rate
        ):
            effective_over_tax = ZERO
        else:
            effective_over_tax = over_tax

        unit_alloc = _q(alloc_paid / item.quantity)
        # Re-evaluate threshold entries if combo allocation pushes a unit above the low-rate ceiling.
        if (
            applied_combo_rate is None
            and entry is not None
            and entry.rate_rule in THRESHOLD_RATE_RULES
            and effective_rate == entry.low_rate
        ):
            max_low_inc = _q(entry.threshold_pretax * (ONE + entry.low_rate))
            if unit_alloc > max_low_inc:
                effective_rate = entry.high_rate

        _, taxable, cgst, sgst, igst, total_tax = _split_equal_tax_and_taxable(
            paid_amount=alloc_paid,
            gst_rate=effective_rate,
            seller_code=eff_seller,
            buyer_code=eff_buyer,
        )
        uqc = (
            item.uqc.strip().upper()
            or override_uqc
            or (entry.uqc if entry else "PCS")
        )
        hsn_display = hsn_clean or (entry.code if entry else "")
        category = entry.category if entry else "unlisted"
        resolved_group_desc.setdefault(
            (hsn_display or "UNSPECIFIED", uqc, effective_rate),
            entry.description if entry else item.description,
        )

        item_results.append(
            MultiSlabItemResult(
                sku=item.sku,
                description=item.description,
                hsn_code=hsn_display,
                category=category,
                uqc=uqc,
                quantity=item.quantity,
                unit_paid=unit_alloc,
                paid_amount=alloc_paid,
                taxable_value=taxable,
                gst_rate=effective_rate,
                cgst=cgst,
                sgst=sgst,
                igst=igst,
                total_tax=total_tax,
                over_tax_risk=effective_over_tax,
                warnings=tuple(item_warns),
            )
        )

    # Aggregate May 2025 Table 12A (B2B) vs Table 12B (B2C).
    # For single-price Sec 8(b) mixed supply combos, file under the single highest-rate HSN!
    table_tag = "12A_B2B" if is_b2b else "12B_B2C"
    if is_mixed_combo and applied_combo_rate is not None and item_results:
        principal_idx = max(
            range(len(prepared)),
            key=lambda i: (prepared[i][2], prepared[i][4]),
        )
        p_item = item_results[principal_idx]
        p_entry = prepared[principal_idx][1]
        combo_total_val = sum((r.paid_amount for r in item_results), ZERO)
        combo_taxable = sum((r.taxable_value for r in item_results), ZERO)
        combo_cgst = sum((r.cgst for r in item_results), ZERO)
        combo_sgst = sum((r.sgst for r in item_results), ZERO)
        combo_igst = sum((r.igst for r in item_results), ZERO)
        table_rows: tuple[Table12HSNRow, ...] = (
            Table12HSNRow(
                table=table_tag,
                hsn_code=p_item.hsn_code or "UNSPECIFIED",
                description=(
                    f"Mixed Supply Combo Pack (Sec 8(b) principal HSN: "
                    f"{p_entry.description if p_entry else p_item.description})"
                ),
                uqc="SET",
                total_quantity=Decimal("1.00"),
                total_value=_q(combo_total_val),
                taxable_value=_q(combo_taxable),
                gst_rate=applied_combo_rate,
                cgst=_q(combo_cgst),
                sgst=_q(combo_sgst),
                igst=_q(combo_igst),
            ),
        )
    else:
        grouped: dict[tuple[str, str, Decimal], dict[str, object]] = {}
        for res in item_results:
            gkey = (res.hsn_code or "UNSPECIFIED", res.uqc, res.gst_rate)
            if gkey not in grouped:
                grouped[gkey] = {
                    "description": resolved_group_desc.get(gkey, res.description),
                    "qty": ZERO,
                    "total": ZERO,
                    "taxable": ZERO,
                    "cgst": ZERO,
                    "sgst": ZERO,
                    "igst": ZERO,
                }
            bucket = grouped[gkey]
            bucket["qty"] = _q(bucket["qty"] + res.quantity)  # type: ignore[operator]
            bucket["total"] = _q(bucket["total"] + res.paid_amount)  # type: ignore[operator]
            bucket["taxable"] = _q(bucket["taxable"] + res.taxable_value)  # type: ignore[operator]
            bucket["cgst"] = _q(bucket["cgst"] + res.cgst)  # type: ignore[operator]
            bucket["sgst"] = _q(bucket["sgst"] + res.sgst)  # type: ignore[operator]
            bucket["igst"] = _q(bucket["igst"] + res.igst)  # type: ignore[operator]

        table_rows = tuple(
            Table12HSNRow(
                table=table_tag,
                hsn_code=hsn,
                description=str(vals["description"]),
                uqc=uqc,
                total_quantity=vals["qty"],  # type: ignore[arg-type]
                total_value=vals["total"],  # type: ignore[arg-type]
                taxable_value=vals["taxable"],  # type: ignore[arg-type]
                gst_rate=rate,
                cgst=vals["cgst"],  # type: ignore[arg-type]
                sgst=vals["sgst"],  # type: ignore[arg-type]
                igst=vals["igst"],  # type: ignore[arg-type]
            )
            for (hsn, uqc, rate), vals in sorted(grouped.items())
        )

    total_paid = sum((r.paid_amount for r in item_results), ZERO)
    total_taxable = sum((r.taxable_value for r in item_results), ZERO)
    total_cgst = sum((r.cgst for r in item_results), ZERO)
    total_sgst = sum((r.sgst for r in item_results), ZERO)
    total_igst = sum((r.igst for r in item_results), ZERO)
    total_tax = sum((r.total_tax for r in item_results), ZERO)
    total_over_tax = sum((r.over_tax_risk for r in item_results), ZERO)

    if any(ex.severity == SafeEndState.HARD_INTEGRITY_BLOCK for ex in exceptions):
        state = SafeEndState.HARD_INTEGRITY_BLOCK
    elif exceptions:
        state = SafeEndState.NEEDS_REVIEW
    else:
        state = SafeEndState.AUTO_VERIFIED

    return MultiSlabCheckResult(
        safe_end_state=state,
        supply_type=supply_type,
        is_b2b=is_b2b,
        buyer_gstin_valid=buyer_gstin_valid,
        is_mixed_supply_combo=is_mixed_combo,
        applied_combo_rate=applied_combo_rate,
        total_paid=_q(total_paid),
        total_taxable=_q(total_taxable),
        total_cgst=_q(total_cgst),
        total_sgst=_q(total_sgst),
        total_igst=_q(total_igst),
        total_tax=_q(total_tax),
        total_over_tax_risk=_q(total_over_tax),
        items=tuple(item_results),
        table_12a_b2b=table_rows if is_b2b else (),
        table_12b_b2c=table_rows if not is_b2b else (),
        warnings=tuple(top_warnings),
        exceptions=tuple(exceptions),
        supply_date=request.supply_date,
    )


def check_inverted_duty_trapped_itc(
    request: InvertedDutyCheckRequest,
) -> InvertedDutyCheckResult:
    """Calculate refundable Input-Goods ITC vs non-refundable trapped Input-Services ITC.

    Implements CGST Section 54(3)(ii) & amended Rule 89(5) (Notification 14/2022-CT).
    """
    all_fields = (
        request.output_gst_payable,
        request.input_goods_itc,
        request.input_services_itc,
        request.inverted_turnover,
        request.total_adjusted_turnover,
    )
    if any((not _is_safe_decimal(v)) or v < ZERO for v in all_fields):
        return InvertedDutyCheckResult(
            safe_end_state=SafeEndState.HARD_INTEGRITY_BLOCK,
            output_gst_payable=ZERO,
            input_goods_itc=ZERO,
            input_services_itc=ZERO,
            total_input_itc=ZERO,
            max_refundable_goods_itc=ZERO,
            trapped_services_itc=ZERO,
            net_itc_carried_forward=ZERO,
            plain_english_summary="Invalid negative or out-of-range GST or turnover figure supplied.",
            warnings=("All GST and turnover values must be finite and >= Rs 0.00.",),
        )

    # Inverted-rated turnover is mathematically a subset of total adjusted turnover!
    if (request.inverted_turnover > ZERO and request.total_adjusted_turnover == ZERO) or (
        request.total_adjusted_turnover > ZERO
        and request.inverted_turnover > request.total_adjusted_turnover
    ):
        return InvertedDutyCheckResult(
            safe_end_state=SafeEndState.HARD_INTEGRITY_BLOCK,
            output_gst_payable=_q(request.output_gst_payable),
            input_goods_itc=_q(request.input_goods_itc),
            input_services_itc=_q(request.input_services_itc),
            total_input_itc=_q(request.input_goods_itc + request.input_services_itc),
            max_refundable_goods_itc=ZERO,
            trapped_services_itc=ZERO,
            net_itc_carried_forward=ZERO,
            plain_english_summary=(
                "Inverted-rated turnover cannot exceed total adjusted turnover. "
                "Fix the turnover numbers before computing Rule 89(5) refund."
            ),
            warnings=(
                f"Invalid turnover inputs: inverted_turnover (Rs {request.inverted_turnover}) "
                f"> total_adjusted_turnover (Rs {request.total_adjusted_turnover}).",
            ),
        )

    total_itc = _q(request.input_goods_itc + request.input_services_itc)

    # Under CGST Sec 54(3)(ii) proviso, zero/exempt outward supply cannot claim an inverted-duty cash refund!
    if request.output_gst_payable == ZERO:
        trapped_svc = _q(request.input_services_itc)
        msg = (
            "No Inverted Duty cash refund is claimable when Output GST payable is Rs 0.00 "
            "(zero/exempt outward supply under CGST Sec 54(3)(ii) proviso). All Rs "
            f"{total_itc} Input Tax Credit stays carried forward in your GST Credit Ledger."
        )
        return InvertedDutyCheckResult(
            safe_end_state=SafeEndState.NEEDS_REVIEW if total_itc > ZERO else SafeEndState.AUTO_VERIFIED,
            output_gst_payable=ZERO,
            input_goods_itc=_q(request.input_goods_itc),
            input_services_itc=_q(request.input_services_itc),
            total_input_itc=total_itc,
            max_refundable_goods_itc=ZERO,
            trapped_services_itc=trapped_svc,
            net_itc_carried_forward=total_itc,
            plain_english_summary=msg,
            warnings=(msg,) if total_itc > ZERO else (),
        )

    # Determine inverted turnover ratio strictly:
    # - Both turnovers omitted (0 and 0) => assume 100% inverted-rated brand (ratio = 1)
    # - Total turnover provided with inverted_turnover == 0 => ratio = 0 (no inverted sales!)
    if request.total_adjusted_turnover > ZERO:
        ratio = request.inverted_turnover / request.total_adjusted_turnover
    else:
        ratio = ONE

    goods_share = (request.input_goods_itc / total_itc) if total_itc > ZERO else ZERO
    tax_attributable_to_goods = _q(request.output_gst_payable * goods_share)
    tax_attributable_to_services = _q(request.output_gst_payable - tax_attributable_to_goods)

    raw_goods_refund = _q((request.input_goods_itc * ratio) - tax_attributable_to_goods)
    max_refundable_goods = max(ZERO, raw_goods_refund)

    trapped_services = max(ZERO, _q(request.input_services_itc - tax_attributable_to_services))
    net_carry_forward = max(ZERO, _q(total_itc - request.output_gst_payable - max_refundable_goods))

    warnings: list[str] = []
    if trapped_services > ZERO:
        warnings.append(
            f"Trapped Service ITC Warning (CGST Sec 54(3) + Rule 89(5)): Rs {trapped_services} "
            "of your 18% Input Services GST credit (Meta Ads, Shiprocket, Razorpay, SaaS) CANNOT "
            "be claimed as a cash refund. It stays locked in your GST Credit Ledger unless offset "
            "against higher-rate (18%) future sales."
        )
        state = SafeEndState.NEEDS_REVIEW
    else:
        state = SafeEndState.AUTO_VERIFIED

    summary = (
        f"Out of Rs {total_itc} total Input Tax Credit vs Rs {request.output_gst_payable} Output GST: "
        f"up to Rs {max_refundable_goods} (from Input Goods) is eligible for Inverted Duty cash refund, "
        f"while Rs {trapped_services} (from 18% Input Services like Meta Ads & Courier) is trapped "
        "non-refundable credit under Rule 89(5)."
    )

    return InvertedDutyCheckResult(
        safe_end_state=state,
        output_gst_payable=_q(request.output_gst_payable),
        input_goods_itc=_q(request.input_goods_itc),
        input_services_itc=_q(request.input_services_itc),
        total_input_itc=total_itc,
        max_refundable_goods_itc=max_refundable_goods,
        trapped_services_itc=trapped_services,
        net_itc_carried_forward=net_carry_forward,
        plain_english_summary=summary,
        warnings=tuple(warnings),
    )
