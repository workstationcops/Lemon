"""Deterministic Smart Vendor Memory engine (pure symbolic, zero AI/HTTP, zero floats).

Remembers how the founder handled a vendor last month (e.g. Swiggy = Team meal, no credit;
Landlord = Rent + TDS; BlueDart = Courier) and pre-fills new bills safely next month without
ever bypassing hard integrity checks (math errors, invalid GSTINs, missing invoice numbers,
duplicates, or missing exchange rates).
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from decimal import Decimal

from src.engine.gst import validate_gstin
from src.engine.purchase_bills import (
    BLOCKED_KEYWORD_RE,
    BLOCKED_SAC_CODES,
    CONFIDENCE_AUTO_APPROVE_THRESHOLD,
)
from src.schemas import (
    ExpenseCategory,
    PurchaseBillDraft,
    PurchaseBillResult,
    ReverseChargeKind,
    SafeEndState,
    TDSSection,
    VendorMemoryRecord,
)

# Only the legal form of a company. Words like Foods, Traders or Logistics stay, because
# "Raj Foods" and "Raj Traders" are two different businesses.
_LEGAL_SUFFIX_RE = re.compile(
    r"\b(?:private|pvt|limited|ltd|llp|inc|llc|corp|corporation|co|company|india)\b",
    re.IGNORECASE,
)
# A rule the founder typed as a short brand ("Swiggy") may match a longer legal name.
_MIN_BRAND_MATCH_CHARS = 5
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")

_CATEGORY_FRIENDLY: dict[ExpenseCategory, str] = {
    ExpenseCategory.INVENTORY_GOODS: "Inventory / stock",
    ExpenseCategory.PACKAGING_GOODS: "Packaging material",
    ExpenseCategory.META_ADS_SERVICE: "Meta / digital ads",
    ExpenseCategory.LOGISTICS_SERVICE: "Courier / logistics",
    ExpenseCategory.PAYMENT_GATEWAY_SERVICE: "Payment gateway fee",
    ExpenseCategory.FOREIGN_SAAS_RCM: "Foreign software (RCM)",
    ExpenseCategory.BLOCKED_SEC_17_5: "Team meal / blocked expense",
    ExpenseCategory.OTHER_OVERHEAD: "Business overhead",
}

_RCM_FRIENDLY: dict[ReverseChargeKind, str] = {
    ReverseChargeKind.COMMERCIAL_RENT: "Rent (RCM)",
    ReverseChargeKind.RESIDENTIAL_RENT: "Rent (RCM)",
    ReverseChargeKind.LEGAL: "Legal fees (RCM)",
    ReverseChargeKind.GOODS_TRANSPORT: "Goods transport (RCM)",
    ReverseChargeKind.SECURITY: "Security service (RCM)",
    ReverseChargeKind.IMPORT_OF_SERVICES: "Foreign software (RCM)",
    ReverseChargeKind.DIRECTOR: "Director fees (RCM)",
    ReverseChargeKind.SPONSORSHIP: "Sponsorship (RCM)",
}

_TDS_FRIENDLY: dict[TDSSection, str] = {
    TDSSection.SEC_194I_LAND: "TDS 194I (Rent)",
    TDSSection.SEC_194I_PLANT: "TDS 194I (Equipment)",
    TDSSection.SEC_194C: "TDS 194C",
    TDSSection.SEC_194J_TECH: "TDS 194J",
    TDSSection.SEC_194J_PROF: "TDS 194J",
    TDSSection.SEC_194J_DIRECTOR: "TDS 194J",
    TDSSection.SEC_194H: "TDS 194H",
    TDSSection.SEC_194O: "TDS 194O",
    TDSSection.SEC_194Q: "TDS 194Q",
    TDSSection.SEC_195: "TDS 195",
}


def normalize_vendor_name(raw: str) -> str:
    """Normalize a vendor name to a stable lowercase lookup token (e.g. 'Blue Dart Express Ltd' -> 'bluedart')."""
    text = (raw or "").strip().lower()
    if not text:
        return ""
    # Remove punctuation first so "Pvt. Ltd." strips cleanly
    cleaned = _NON_ALNUM_RE.sub(" ", text).strip()
    stripped = _LEGAL_SUFFIX_RE.sub(" ", cleaned)
    tokens = [tok for tok in stripped.split() if tok]
    if not tokens:
        tokens = [tok for tok in cleaned.split() if tok]
    return " ".join(tokens)


def compact_vendor_token(raw: str) -> str:
    """Return space-stripped alphanumeric vendor token ('Blue Dart' == 'BlueDart')."""
    return normalize_vendor_name(raw).replace(" ", "")


def vendor_memory_key(vendor_name: str, vendor_gstin: str = "") -> str:
    """Build deterministic unique vendor key: valid 15-char GSTIN first, else normalized name."""
    clean_gstin = (vendor_gstin or "").strip().upper()
    if len(clean_gstin) == 15 and validate_gstin(clean_gstin).valid:
        return f"gstin:{clean_gstin}"
    compact = compact_vendor_token(vendor_name)
    if compact:
        return f"name:{compact}"
    raw_fallback = _NON_ALNUM_RE.sub("", (vendor_name or "").strip().lower())
    return f"name:{raw_fallback or 'unknown'}"


def describe_vendor_handling(
    *,
    expense_category: ExpenseCategory | None = None,
    claim_credit: bool = True,
    rcm_choice: ReverseChargeKind | None = None,
    tds_applicable: bool = False,
    tds_section: TDSSection | None = None,
    custom_label: str = "",
) -> str:
    """Produce a calm, concise founder label like 'Team meal, no credit' or 'Rent + TDS'."""
    if custom_label.strip():
        return custom_label.strip()
    parts: list[str] = []
    if rcm_choice in {
        ReverseChargeKind.COMMERCIAL_RENT,
        ReverseChargeKind.RESIDENTIAL_RENT,
    }:
        parts.append("Rent")
    elif tds_section in {
        TDSSection.SEC_194I_LAND,
        TDSSection.SEC_194I_PLANT,
    }:
        parts.append("Rent")
    elif expense_category is not None:
        parts.append(_CATEGORY_FRIENDLY.get(expense_category, "Business expense"))
    elif rcm_choice is not None and rcm_choice != ReverseChargeKind.NONE:
        parts.append(_RCM_FRIENDLY.get(rcm_choice, "Reverse charge"))

    if tds_applicable and tds_section is not None:
        parts.append(_TDS_FRIENDLY.get(tds_section, "TDS"))
    elif tds_applicable:
        parts.append("TDS")

    if not claim_credit or expense_category == ExpenseCategory.BLOCKED_SEC_17_5:
        if "no credit" not in " ".join(parts).lower():
            parts.append("no credit")

    if not parts:
        return "Saved vendor rule"
    return ", ".join(parts)


def _valid_gstin(raw: str) -> str:
    clean = (raw or "").strip().upper()
    return clean if len(clean) == 15 and validate_gstin(clean).valid else ""


def _one_vendor(candidates: Sequence[VendorMemoryRecord]) -> VendorMemoryRecord | None:
    """The first record when all of them are the same business, else None."""
    if not candidates:
        return None
    pans = {gstin[2:12] for mem in candidates if (gstin := _valid_gstin(mem.vendor_gstin))}
    if len(candidates) == 1 or (len(pans) == 1 and all(_valid_gstin(m.vendor_gstin) for m in candidates)):
        return candidates[0]
    return None


def _is_brand_of(brand: str, full_name: str) -> bool:
    """True when full_name starts with the whole words of brand ('BlueDart' of 'Blue Dart Express')."""
    target = compact_vendor_token(brand)
    if len(target) < _MIN_BRAND_MATCH_CHARS:
        return False
    built = ""
    for word in normalize_vendor_name(full_name).split():
        built += word
        if built == target:
            return True
        if len(built) >= len(target):
            return False
    return False


def match_vendor_memory(
    vendor_name: str,
    vendor_gstin: str,
    memories: Sequence[VendorMemoryRecord],
) -> tuple[VendorMemoryRecord | None, str]:
    """Match a vendor to a saved rule, and only when it is the same business.

    The GST number decides when the bill has one: the same number, or the same company
    (PAN) in another state. A rule saved for a different GST number never matches by name.
    """
    if not memories:
        return None, ""
    bill_gstin = _valid_gstin(vendor_gstin)
    pool = list(memories)
    if bill_gstin:
        for mem in pool:
            if _valid_gstin(mem.vendor_gstin) == bill_gstin:
                return mem, "gstin_exact"
        same_company = [m for m in pool if _valid_gstin(m.vendor_gstin)[2:12] == bill_gstin[2:12]]
        if same_company:
            return same_company[0], "same_company"
        pool = [m for m in pool if not _valid_gstin(m.vendor_gstin)]

    compact = compact_vendor_token(vendor_name)
    if not compact:
        return None, ""

    exact = [m for m in pool if compact_vendor_token(m.vendor_name) == compact]
    if exact:
        found = _one_vendor(exact)
        return (found, "name_exact") if found is not None else (None, "")

    # Short brand names count only when the founder typed the rule and it has no GST number.
    brands = [
        m
        for m in pool
        if m.source == "manual"
        and not _valid_gstin(m.vendor_gstin)
        and _is_brand_of(m.vendor_name, vendor_name)
    ]
    if len(brands) == 1:
        return brands[0], "name_brand_match"
    return None, ""


def looks_like_blocked_expense(draft: PurchaseBillDraft) -> bool:
    """True when the bill itself names food, drinks or personal use (no GST credit by law)."""
    code = re.sub(r"[^0-9]", "", draft.hsn_or_sac or "")
    words = " ".join((draft.vendor_name, draft.description, draft.filename))
    return code in BLOCKED_SAC_CODES or bool(BLOCKED_KEYWORD_RE.search(words))


def apply_vendor_memory_to_draft(
    draft: PurchaseBillDraft,
    memory: VendorMemoryRecord,
) -> PurchaseBillDraft:
    """Pre-fill a bill draft from Smart Vendor Memory without bypassing safety guards.

    Returns the draft unchanged when the saved rule would claim GST credit on a bill that
    names food, drinks or personal use. That bill waits for the founder like any other.
    """
    if (
        memory.expense_category != ExpenseCategory.BLOCKED_SEC_17_5
        and looks_like_blocked_expense(draft)
    ):
        return draft
    updates: dict[str, object] = {}

    if draft.founder_category is None and memory.expense_category is not None:
        updates["founder_category"] = memory.expense_category
        if draft.category_hint is None:
            updates["category_hint"] = memory.expense_category
        if memory.expense_category == ExpenseCategory.BLOCKED_SEC_17_5:
            updates["sec_17_5_hint"] = True

    if memory.expense_category == ExpenseCategory.BLOCKED_SEC_17_5 or not memory.claim_credit:
        updates["claim_credit"] = False

    charges_gst = (draft.cgst + draft.sgst + draft.igst) != Decimal("0.00")
    if (
        draft.rcm_choice is None
        and memory.rcm_choice is not None
        # A supplier who now charges GST on the bill is paid that GST, so no reverse charge.
        and (memory.rcm_choice == ReverseChargeKind.NONE or not charges_gst)
    ):
        updates["rcm_choice"] = memory.rcm_choice
        if memory.rcm_choice != ReverseChargeKind.NONE:
            updates["is_rcm_hint"] = True

    if not draft.hsn_or_sac.strip() and memory.default_hsn_or_sac.strip():
        updates["hsn_or_sac"] = memory.default_hsn_or_sac.strip()

    # The supplier's GST number is never filled in: GST credit needs it printed on this bill.

    # Optional explicit opt-in auto-confirm ONLY for structurally clean bills; still never
    # bypasses hard integrity blocks (math, GSTIN, missing invoice number, future date, missing FX).
    if memory.auto_confirm and not draft.founder_approved:
        has_inv = bool(draft.invoice_no.strip())
        has_total = draft.total_amount > Decimal("0.00")
        is_inr = (draft.currency or "INR").strip().upper() == "INR"
        math_ok = (
            abs(
                (
                    draft.taxable_value
                    + draft.cgst
                    + draft.sgst
                    + draft.igst
                    + draft.other_charges
                    + draft.round_off
                )
                - draft.total_amount
            )
            <= Decimal("0.01")
            if is_inr
            else draft.usd_amount > Decimal("0.00") and draft.fx_rate > Decimal("0.00")
        )
        read_clearly = (
            draft.confidence >= CONFIDENCE_AUTO_APPROVE_THRESHOLD and not draft.unconfirmed
        )
        if has_inv and has_total and math_ok and read_clearly:
            updates["founder_approved"] = True

    label = memory.friendly_label.strip() or describe_vendor_handling(
        expense_category=memory.expense_category,
        claim_credit=memory.claim_credit,
        rcm_choice=memory.rcm_choice,
        tds_applicable=memory.tds_applicable,
        tds_section=memory.tds_section,
    )
    updates["vendor_memory_id"] = memory.memory_id
    updates["vendor_memory_label"] = label
    if memory.tds_applicable and memory.tds_section is not None:
        updates["vendor_memory_tds_section"] = memory.tds_section.value

    return draft.model_copy(update=updates)


def should_learn_from_bill(
    draft: PurchaseBillDraft,
    result: PurchaseBillResult,
) -> bool:
    """Return True when the founder approved a normal bill of a supplier worth remembering.

    A credit note, a stopped bill or a bill Lemon booked by itself never teaches it anything.
    """
    vendor = (draft.vendor_name or result.vendor_name or "").strip()
    if not vendor or len(compact_vendor_token(vendor)) < 2:
        return False
    return (
        draft.founder_approved
        and result.safe_end_state == SafeEndState.AUTO_VERIFIED
        and not result.is_credit_note
        and not draft.is_credit_note
    )


def derive_memory_fields_from_bill(
    draft: PurchaseBillDraft,
    result: PurchaseBillResult,
    existing: VendorMemoryRecord | None = None,
) -> dict[str, object]:
    """Extract durable vendor handling defaults from an approved/verified bill."""
    vendor_name = (draft.vendor_name or result.vendor_name or "").strip()
    vendor_gstin = (draft.vendor_gstin or result.vendor_gstin or "").strip().upper()
    if vendor_gstin and not validate_gstin(vendor_gstin).valid:
        vendor_gstin = existing.vendor_gstin if existing else ""

    category = draft.founder_category or result.category
    if (
        existing is not None
        and existing.expense_category is not None
        and category in {ExpenseCategory.OTHER_OVERHEAD, ExpenseCategory.BLOCKED_SEC_17_5}
        and draft.founder_category is None
    ):
        # One odd bill does not change what the supplier normally sells you.
        category = existing.expense_category
    claim_credit = bool(draft.claim_credit) and not result.sec_17_5_blocked and (
        category != ExpenseCategory.BLOCKED_SEC_17_5
    )
    # "No reverse charge" is remembered only when the founder said so. Otherwise a later bill
    # that does need it (rent, a lawyer, a truck) would never be asked about.
    rcm_choice = (
        draft.rcm_choice
        if draft.rcm_choice is not None
        else (result.rcm_kind if result.is_rcm else None)
    )
    default_hsn = (draft.hsn_or_sac or result.hsn_or_sac or "").strip()
    if not default_hsn and existing:
        default_hsn = existing.default_hsn_or_sac

    # Preserve previously learned TDS settings if already known on this vendor
    tds_applicable = existing.tds_applicable if existing else False
    tds_section = existing.tds_section if existing else None
    tds_deductee_type = existing.tds_deductee_type if existing else None
    vendor_pan = existing.vendor_pan if existing else ""
    if not vendor_pan and len(vendor_gstin) == 15:
        vendor_pan = vendor_gstin[2:12]

    # Infer Rent TDS hint automatically if the bill is rent under RCM and no TDS section yet
    if (
        not tds_applicable
        and rcm_choice
        in {ReverseChargeKind.COMMERCIAL_RENT, ReverseChargeKind.RESIDENTIAL_RENT}
    ):
        tds_applicable = True
        tds_section = TDSSection.SEC_194I_LAND

    keep_custom_label = (
        existing.friendly_label
        if (existing is not None and existing.source == "manual" and existing.friendly_label.strip())
        else ""
    )
    friendly_label = describe_vendor_handling(
        expense_category=category,
        claim_credit=claim_credit,
        rcm_choice=rcm_choice,
        tds_applicable=tds_applicable,
        tds_section=tds_section,
        custom_label=keep_custom_label,
    )
    return {
        "vendor_name": vendor_name,
        "vendor_gstin": vendor_gstin,
        "friendly_label": friendly_label,
        "expense_category": category,
        "claim_credit": claim_credit,
        "rcm_choice": rcm_choice,
        "default_hsn_or_sac": default_hsn,
        "tds_applicable": tds_applicable,
        "tds_section": tds_section,
        "tds_deductee_type": tds_deductee_type,
        "vendor_pan": vendor_pan,
        "auto_confirm": existing.auto_confirm if existing else False,
        "last_bill_id": draft.bill_id or result.bill_id,
    }
