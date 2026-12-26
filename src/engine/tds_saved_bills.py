"""Saved purchase bills that count toward a vendor's yearly TDS limit but are not logged yet.

The TDS register only knows the bills the founder logged. The law counts every bill of the
year, so the yearly totals and the check before paying must see the saved ones too.
Pure symbolic Decimal code: zero AI/HTTP imports, zero floats.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from src.engine.tds import (
    ZERO,
    _q,
    derive_vendor_key,
    indian_fy_for_date,
    threshold_bucket_for_section,
    validate_pan,
)
from src.engine.vendor_memory import compact_vendor_token, match_vendor_memory
from src.schemas import (
    ExpenseCategory,
    PurchaseBillDraft,
    SafeEndState,
    StoredPurchaseBill,
    TDSDeducteeType,
    TDSRegisterEntryRecord,
    TDSSection,
    TDSVendorFYSummary,
    VendorMemoryRecord,
)
from src.schemas.tds import TDSPendBillCandidate

UNSORTED_BUCKET = "UNSORTED"
_GOODS_CATEGORIES = frozenset({ExpenseCategory.INVENTORY_GOODS, ExpenseCategory.PACKAGING_GOODS})


def _words(*words: str) -> re.Pattern[str]:
    """Whole words only: "rent" is not in "current", and "meta" is not in "metal"."""
    return re.compile(rf"\b(?:{'|'.join(words)})\b", re.IGNORECASE)


_FOREIGN_RE = _words("meta ireland", "facebook ireland", "aws", "shopify", "figma", "adobe", "notion")
_PROFESSIONAL_RE = _words(
    "chartered", "auditors?", "(?:statutory|tax|gst) audits?", "audit fees?", "legal",
    "advocates?", "lawyers?", "law firm", "company secretar(?:y|ies)",
)  # fmt: skip
_RENT_RE = _words("rent", "rents", "rentals?", "lease", "leased", "co-?work(?:ing)?")
_WAREHOUSE_RE = _words("warehous(?:e|es|ing)", "godown")
_UTILITY_RE = _words("electricity", "internet", "broadband", "water", "bescom")
_CARRIER_RE = _words(
    "meta", "facebook", "instagram", "google ads?", "couriers?", "delhivery", "blue ?dart",
    "shiprocket", "xpressbees", "ekart", "dtdc", "shadowfax", "freight", "advertis(?:ing|ement)s?",
)  # fmt: skip
_AGENCY_RE = _words("consultants?", "consult(?:ing|ancy)", "studios?", "agency", "agencies", "google")
_GATEWAY_RE = _words(
    "razorpay", "cashfree", "payu", "ccavenue", "stripe", "paytm payments?", "phonepe",
    "payment gateway",
)  # fmt: skip
# The first digits of the service code printed on the bill say what the payment is for.
_SECTION_BY_CODE: tuple[tuple[tuple[str, ...], TDSSection, str], ...] = (
    (("9982",), TDSSection.SEC_194J_PROF, "Professional fees: ₹50,000 yearly limit"),
    (("99721",), TDSSection.SEC_194I_LAND, "Rent: ₹50,000 monthly limit"),
    (
        ("99836", "9965", "9968"),
        TDSSection.SEC_194C,
        "Ads, courier or contractor: ₹30,000 single or ₹1,00,000 yearly limit",
    ),
)
_CARRIER_CATEGORIES = frozenset(
    {ExpenseCategory.META_ADS_SERVICE, ExpenseCategory.LOGISTICS_SERVICE}
)

# Why Lemon adds no TDS amount for a bill by itself.
FOREIGN, GATEWAY, UNSURE = "foreign", "gateway", "unsure"


@dataclass(frozen=True)
class UnloggedBill:
    """One saved bill that no TDS register entry covers yet."""

    bill_id: str
    vendor_name: str
    vendor_pan: str
    vendor_gstin: str
    invoice_no: str
    invoice_date: date
    taxable_inr: Decimal
    gst_rate: Decimal
    section: TDSSection | None  # None: Lemon cannot tell what the payment is for
    section_is_remembered: bool
    is_goods: bool
    reason: str
    doubt: str = ""  # FOREIGN, GATEWAY or UNSURE: no amount without an answer
    is_booked: bool = False

    @property
    def bucket(self) -> str:
        if self.section is not None:
            return threshold_bucket_for_section(self.section)
        return "194Q" if self.is_goods else UNSORTED_BUCKET


def deductee_type_from_pan(pan: str) -> TDSDeducteeType:
    """The fourth letter of a PAN says who holds it: P person, H family, F firm, C company."""
    clean = (pan or "").strip().upper()
    if not validate_pan(clean):
        return TDSDeducteeType.COMPANY
    if clean[3] in "PH":
        return TDSDeducteeType.INDIVIDUAL_HUF
    if clean[3] == "F":
        return TDSDeducteeType.FIRM_LLP
    return TDSDeducteeType.COMPANY


def same_tds_vendor(
    name_a: str, pan_a: str, gstin_a: str, name_b: str, pan_b: str, gstin_b: str
) -> bool:
    """Two bills are from one vendor when the PANs agree, or by name when one has no PAN."""
    _, known_a = derive_vendor_key(name_a, pan_a, gstin_a)
    _, known_b = derive_vendor_key(name_b, pan_b, gstin_b)
    if known_a and known_b:
        return known_a == known_b
    token = compact_vendor_token(name_a)
    return bool(token) and token == compact_vendor_token(name_b)


def _logged_bill_ids(
    bills: Sequence[StoredPurchaseBill], entries: Sequence[TDSRegisterEntryRecord]
) -> set[str]:
    """The bills the register already has. Every entry stands for one invoice of the vendor.

    The invoice number decides. An entry whose number fits no bill belongs to the bill of the
    same day and amount: the founder corrected the number after the TDS was recorded.
    """
    logged: set[str] = set()
    unplaced: list[TDSRegisterEntryRecord] = []

    def from_vendor(entry: TDSRegisterEntryRecord) -> list[StoredPurchaseBill]:
        return [
            bill
            for bill in bills
            if same_tds_vendor(
                bill.draft.vendor_name, "", bill.draft.vendor_gstin,
                entry.vendor_name, entry.vendor_pan, entry.vendor_gstin,
            )
        ]

    for entry in entries:
        invoice = entry.invoice_no.strip().upper()
        same = [
            bill.bill_id
            for bill in from_vendor(entry)
            if invoice and bill.draft.invoice_no.strip().upper() == invoice
        ]
        logged.update(same)
        if not same:
            unplaced.append(entry)
    for entry in unplaced:
        for bill in from_vendor(entry):
            if (
                bill.bill_id not in logged
                and entry.invoice_date == bill.draft.invoice_date
                and entry.invoice_taxable_inr == _q(bill.draft.taxable_value)
            ):
                logged.add(bill.bill_id)
                break
    return logged


def _guess_section(
    draft: PurchaseBillDraft, category: ExpenseCategory | None
) -> tuple[TDSSection | None, str, str]:
    """The TDS type of a bill, the reason, and the doubt that keeps its amount out of the total."""
    words = f"{draft.vendor_name} {draft.description}"
    code = re.sub(r"[^0-9]", "", draft.hsn_or_sac or "")
    foreign_currency = (draft.currency or "INR").strip().upper() not in {"", "INR"}
    if (
        foreign_currency
        or category == ExpenseCategory.FOREIGN_SAAS_RCM
        or (len(draft.vendor_gstin.strip()) != 15 and _FOREIGN_RE.search(words))
    ):
        return (
            TDSSection.SEC_195,
            "Foreign vendor: check the tax treaty before paying",
            FOREIGN,
        )
    if (
        code.startswith("9971")
        or category == ExpenseCategory.PAYMENT_GATEWAY_SERVICE
        or _GATEWAY_RE.search(words)
    ):
        return None, "", GATEWAY
    if category == ExpenseCategory.BLOCKED_SEC_17_5:
        return None, "", ""  # meals, hotels and gifts are not a contract, a fee or rent
    for prefixes, section, reason in _SECTION_BY_CODE:
        if code.startswith(prefixes):
            return section, reason, ""
    if _PROFESSIONAL_RE.search(words):
        return TDSSection.SEC_194J_PROF, "Professional fees: ₹50,000 yearly limit", ""
    carrier = "Ads, courier or contractor: ₹30,000 single or ₹1,00,000 yearly limit"
    if _CARRIER_RE.search(words):
        return TDSSection.SEC_194C, carrier, ""
    if _AGENCY_RE.search(words):
        return (
            TDSSection.SEC_194C,
            "Agency bill: ₹30,000 single or ₹1,00,000 yearly limit",
            UNSURE,
        )
    rent, warehouse = _RENT_RE.search(words), _WAREHOUSE_RE.search(words)
    if rent or warehouse:
        if _UTILITY_RE.search(words):
            return None, "", ""
        return TDSSection.SEC_194I_LAND, "Rent: ₹50,000 monthly limit", "" if rent else UNSURE
    if category in _CARRIER_CATEGORIES:
        return TDSSection.SEC_194C, carrier, ""
    return None, "", "" if _UTILITY_RE.search(words) else UNSURE


def unlogged_bills(
    bills: Sequence[StoredPurchaseBill],
    entries: Sequence[TDSRegisterEntryRecord],
    *,
    vendor_memories: Sequence[VendorMemoryRecord] = (),
    financial_year: str = "",
) -> tuple[UnloggedBill, ...]:
    """Every readable saved bill of the year that has no TDS register entry, oldest first."""
    found: list[UnloggedBill] = []
    logged = _logged_bill_ids(bills, entries)
    for bill in bills:
        d = bill.draft
        if d.invoice_date is None or d.total_amount <= ZERO or d.taxable_value <= ZERO:
            continue
        if bill.result.safe_end_state == SafeEndState.HARD_INTEGRITY_BLOCK:
            continue
        if bill.result.is_credit_note:
            continue
        if financial_year and indian_fy_for_date(d.invoice_date) != financial_year:
            continue
        if bill.bill_id in logged:
            continue
        category = d.founder_category or bill.result.category
        section: TDSSection | None = None
        reason = doubt = ""
        pan = ""
        memory, _ = match_vendor_memory(d.vendor_name, d.vendor_gstin, vendor_memories)
        if memory is not None and memory.tds_applicable and memory.tds_section is not None:
            section = memory.tds_section
            pan = memory.vendor_pan
            reason = f"Remembered from last month ({memory.friendly_label or section.value})"
        remembered = section is not None
        is_goods = category in _GOODS_CATEGORIES
        if section is None and not is_goods:
            section, reason, doubt = _guess_section(d, category)
        gstin = d.vendor_gstin.strip().upper()
        if not validate_pan(pan):
            _, pan = derive_vendor_key(d.vendor_name, "", gstin)
        gst = d.cgst + d.sgst + d.igst
        rate = (gst / d.taxable_value).quantize(Decimal("0.0001")) if gst > ZERO else ZERO
        found.append(
            UnloggedBill(
                bill_id=bill.bill_id,
                vendor_name=d.vendor_name.strip(),
                vendor_pan=pan,
                vendor_gstin=gstin,
                invoice_no=d.invoice_no.strip(),
                invoice_date=d.invoice_date,
                taxable_inr=_q(d.taxable_value),
                gst_rate=min(rate, Decimal("0.40")),
                section=section,
                section_is_remembered=remembered,
                is_goods=is_goods,
                reason=reason,
                doubt=FOREIGN if section == TDSSection.SEC_195 else doubt,
                is_booked=bill.result.posted_to_ledger,
            )
        )
    found.sort(key=lambda b: (b.invoice_date, b.bill_id))
    return tuple(found)


def earlier_bills_for_payment(
    bills: Sequence[UnloggedBill],
    *,
    vendor_name: str,
    vendor_pan: str,
    vendor_gstin: str,
    section: TDSSection,
    invoice_date: date,
    invoice_no: str,
    bill_id: str = "",
) -> tuple[UnloggedBill, ...]:
    """Saved bills that add to the limit of the payment being checked, not the bill itself."""
    bucket = threshold_bucket_for_section(section)
    fy = indian_fy_for_date(invoice_date)
    own_invoice = invoice_no.strip().upper()
    found: list[UnloggedBill] = []
    for bill in bills:
        if bill.invoice_date > invoice_date or indian_fy_for_date(bill.invoice_date) != fy:
            continue
        if bill_id and bill.bill_id == bill_id:
            continue
        if own_invoice and bill.invoice_no.upper() == own_invoice:
            continue
        if not same_tds_vendor(
            vendor_name, vendor_pan, vendor_gstin,
            bill.vendor_name, bill.vendor_pan, bill.vendor_gstin,
        ):
            continue
        # The founder's choice now beats Lemon's guess; only a remembered answer stands apart.
        if bill.section_is_remembered and bill.bucket != bucket:
            continue
        if not bill.section_is_remembered and bill.is_goods != (section == TDSSection.SEC_194Q):
            continue
        found.append(bill)
    return tuple(found)


def tds_check_candidates(bills: Sequence[UnloggedBill]) -> tuple[TDSPendBillCandidate, ...]:
    """The saved bills worth a TDS check, with what Lemon already knows filled in."""
    return tuple(
        TDSPendBillCandidate(
            bill_id=b.bill_id,
            vendor_name=b.vendor_name,
            vendor_pan=b.vendor_pan,
            vendor_gstin=b.vendor_gstin,
            invoice_no=b.invoice_no,
            invoice_date=b.invoice_date,
            taxable_value=b.taxable_inr,
            suggested_section=b.section,
            deductee_type=deductee_type_from_pan(b.vendor_pan),
            reason=b.reason,
        )
        for b in bills
        if b.section is not None
    )


@dataclass(frozen=True)
class VendorYear:
    """One vendor's year under one limit: what is logged plus what is only saved."""

    summary: TDSVendorFYSummary
    unlogged_count: int
    unlogged_inr: Decimal
    month_spend_inr: Decimal
    largest_bill_inr: Decimal


def vendor_years(
    totals: Sequence[TDSVendorFYSummary],
    entries: Sequence[TDSRegisterEntryRecord],
    bills: Sequence[UnloggedBill],
    *,
    company_id: str,
    financial_year: str,
    month_period: str,
    from_bills: Sequence[TDSRegisterEntryRecord] = (),
) -> tuple[VendorYear, ...]:
    """Yearly running total of every vendor. month_period 'MMYYYY', or '' for the latest month.

    from_bills is the TDS worked out for the saved bills of the whole year.
    """
    tds_of_bill = {one.from_bill_id: one.total_tds_payable_inr for one in from_bills}
    rows: list[TDSVendorFYSummary] = list(totals)
    extra: dict[int, list[UnloggedBill]] = {}
    for bill in bills:
        own = [
            i
            for i, row in enumerate(rows)
            if same_tds_vendor(
                row.vendor_name, row.vendor_pan, "",
                bill.vendor_name, bill.vendor_pan, bill.vendor_gstin,
            )
        ]
        index = next((i for i in own if rows[i].threshold_bucket == bill.bucket), None)
        if index is None and not bill.section_is_remembered and not bill.is_goods:
            # The founder already logged this vendor under one limit, so the bill follows it.
            logged = [i for i in own if rows[i].entry_count and rows[i].threshold_bucket != "194Q"]
            if len(logged) == 1:
                index = logged[0]
        if index is None:
            key, pan = derive_vendor_key(bill.vendor_name, bill.vendor_pan, bill.vendor_gstin)
            rows.append(
                TDSVendorFYSummary(
                    company_id=company_id,
                    financial_year=financial_year,
                    vendor_key=key,
                    threshold_bucket=bill.bucket,
                    vendor_name=bill.vendor_name,
                    vendor_pan=pan,
                )
            )
            index = len(rows) - 1
        extra.setdefault(index, []).append(bill)

    found: list[VendorYear] = []
    for i, row in enumerate(rows):
        saved = extra.get(i, [])
        saved_inr = _q(sum((b.taxable_inr for b in saved), ZERO))
        logged_entries = [
            e
            for e in entries
            if e.vendor_key == row.vendor_key and e.threshold_bucket == row.threshold_bucket
        ]
        by_month: dict[str, Decimal] = {}
        for entry in logged_entries:
            month = entry.invoice_date.strftime("%Y%m")
            by_month[month] = by_month.get(month, ZERO) + entry.invoice_taxable_inr
        for b in saved:
            month = b.invoice_date.strftime("%Y%m")
            by_month[month] = by_month.get(month, ZERO) + b.taxable_inr
        wanted = f"{month_period[2:]}{month_period[:2]}" if month_period else max(by_month, default="")
        last_dates = [row.last_invoice_date, *(b.invoice_date.isoformat() for b in saved)]
        found.append(
            VendorYear(
                summary=row.model_copy(
                    update={
                        "cumulative_taxable_inr": _q(row.cumulative_taxable_inr + saved_inr),
                        "cumulative_tds_deducted_inr": _q(
                            row.cumulative_tds_deducted_inr
                            + sum((tds_of_bill.get(b.bill_id, ZERO) for b in saved), ZERO)
                        ),
                        "last_invoice_date": max(last_dates),
                        "vendor_pan": row.vendor_pan
                        or next((b.vendor_pan for b in saved if b.vendor_pan), ""),
                    }
                ),
                unlogged_count=len(saved),
                unlogged_inr=saved_inr,
                month_spend_inr=_q(by_month.get(wanted, ZERO)),
                largest_bill_inr=max(
                    [e.invoice_taxable_inr for e in logged_entries]
                    + [b.taxable_inr for b in saved],
                    default=ZERO,
                ),
            )
        )
    return tuple(found)
