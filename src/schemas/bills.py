"""Core Pydantic v2 schemas: purchase bill extraction, verification, and batch result schemas.

All monetary values, tax rates, and quantities use exact Decimal precision.
Floats are strictly forbidden in this module.
"""

import re
from datetime import date
from decimal import Decimal
from enum import Enum
from pydantic import BaseModel, ConfigDict, Field

from src.schemas.common import MAX_SAFE_MONEY, SafeEndState
from src.schemas.gst import Posting, ReconciliationException, Voucher

__all__ = [
    "SUPPORTED_FOREIGN_CURRENCIES",
    "PRINTED_FX_RATE",
    "SELL_OR_USE_QUESTION",
    "STANDARD_GST_SLABS_PCT",
    "PurchaseBillSource",
    "ExpenseCategory",
    "ReverseChargeKind",
    "PurchaseBillDraft",
    "PurchaseBillExtractRequest",
    "PurchaseBillVerifyRequest",
    "PurchaseBillBatchRequest",
    "PurchaseBillResult",
    "PurchaseBillBatchResult",
    "ReadingRecord",
]

SUPPORTED_FOREIGN_CURRENCIES = ("USD", "EUR", "GBP", "AUD", "CAD", "SGD", "AED")
# Where the rate came from when the supplier printed it. Nobody has compared it with the real one.
PRINTED_FX_RATE = "Printed on invoice"
# Medicines, food or gifts: the bill says what was bought, and only the founder knows what for.
SELL_OR_USE_QUESTION = (
    "Did you buy this to sell or to make your products, or for your own use? For your own use, Lemon "
    "does not claim the GST. Choose it once, and Lemon remembers it for this supplier."
)
STANDARD_GST_SLABS_PCT = (
    Decimal("0"),
    Decimal("3"),
    Decimal("5"),
    Decimal("12"),
    Decimal("18"),
    Decimal("28"),
    Decimal("40"),
)


class PurchaseBillSource(str, Enum):
    PDF_DIGITAL = "pdf_digital"
    WHATSAPP_PHOTO = "whatsapp_photo"
    TEXT_PASTE = "text_paste"
    SAMPLE_PACK = "sample_pack"
    GMAIL_SYNC = "gmail_sync"
    MANUAL_ENTRY = "manual_entry"


class ExpenseCategory(str, Enum):
    INVENTORY_GOODS = "inventory_goods"
    PACKAGING_GOODS = "packaging_goods"
    META_ADS_SERVICE = "meta_ads_service"
    LOGISTICS_SERVICE = "logistics_service"
    PAYMENT_GATEWAY_SERVICE = "payment_gateway_service"
    FOREIGN_SAAS_RCM = "foreign_saas_rcm"
    BLOCKED_SEC_17_5 = "blocked_sec_17_5"
    OTHER_OVERHEAD = "other_overhead"


class ReverseChargeKind(str, Enum):
    NONE = "none"
    IMPORT_OF_SERVICES = "import_of_services"
    LEGAL = "legal_services"
    GOODS_TRANSPORT = "goods_transport"
    COMMERCIAL_RENT = "commercial_rent"
    RESIDENTIAL_RENT = "residential_rent"
    SECURITY = "security_services"
    SPONSORSHIP = "sponsorship"
    DIRECTOR = "director_fees"
    OTHER = "other_reverse_charge"


_CREDIT_NOTE_RE = re.compile(r"\bcredit\s+note\b", re.IGNORECASE)
_REFUND_TITLE_RE = re.compile(r"\W*refund(?:\s+(?:note|receipt|invoice))?\W*", re.IGNORECASE)


def is_credit_note_title(text: str) -> bool:
    """True when the heading of a document says it is a credit note or a refund."""
    lines = [line for line in (text or "").replace(" | ", "\n").splitlines() if line.strip()]
    if lines and _REFUND_TITLE_RE.fullmatch(lines[0]):
        return True
    return _CREDIT_NOTE_RE.search("\n".join(lines[:4])[:160]) is not None


class PurchaseBillDraft(BaseModel):
    model_config = ConfigDict(frozen=True)

    bill_id: str = ""
    source: PurchaseBillSource = PurchaseBillSource.TEXT_PASTE
    filename: str = ""
    vendor_name: str = ""
    vendor_gstin: str = ""
    invoice_no: str = ""
    invoice_date: date | None = None
    place_of_supply: str = ""
    hsn_or_sac: str = ""
    description: str = ""
    currency: str = "INR"
    usd_amount: Decimal = Field(default=Decimal("0.00"), ge=-MAX_SAFE_MONEY, le=MAX_SAFE_MONEY)
    fx_rate: Decimal = Field(default=Decimal("0.00"), ge=Decimal("0.00"), le=Decimal("100000.00"))
    fx_rate_source: str = ""
    fx_rate_date: date | None = None
    taxable_value: Decimal = Field(default=Decimal("0.00"), ge=-MAX_SAFE_MONEY, le=MAX_SAFE_MONEY)
    cgst: Decimal = Field(default=Decimal("0.00"), ge=-MAX_SAFE_MONEY, le=MAX_SAFE_MONEY)
    sgst: Decimal = Field(default=Decimal("0.00"), ge=-MAX_SAFE_MONEY, le=MAX_SAFE_MONEY)
    igst: Decimal = Field(default=Decimal("0.00"), ge=-MAX_SAFE_MONEY, le=MAX_SAFE_MONEY)
    total_amount: Decimal = Field(default=Decimal("0.00"), ge=-MAX_SAFE_MONEY, le=MAX_SAFE_MONEY)
    round_off: Decimal = Field(default=Decimal("0.00"), ge=-MAX_SAFE_MONEY, le=MAX_SAFE_MONEY)
    other_charges: Decimal = Field(default=Decimal("0.00"), ge=-MAX_SAFE_MONEY, le=MAX_SAFE_MONEY)
    reverse_charge_printed: bool | None = None
    buyer_gstin_on_bill: bool | None = None
    category_hint: ExpenseCategory | None = None
    founder_category: ExpenseCategory | None = None
    rcm_choice: ReverseChargeKind | None = None
    claim_credit: bool = True
    received_on: date | None = None
    is_rcm_hint: bool = False
    sec_17_5_hint: bool = False
    is_credit_note: bool = False  # amounts stay as printed here; the books take them off
    confidence: Decimal = Field(
        default=Decimal("1.00"), ge=Decimal("0.00"), le=Decimal("1.00")
    )
    extractor_mode: str = "deterministic_text"
    ai_cost_inr: Decimal = Field(
        default=Decimal("0.00"), ge=Decimal("0.00"), le=MAX_SAFE_MONEY
    )
    raw_excerpt: str = ""
    founder_approved: bool = False
    expense_bucket_hint: str = ""
    tax_classifier_needs_review: bool = False
    tax_classifier_reason: str = ""
    ai_note: str = ""  # plain words when AI reading could not run for this bill
    vendor_memory_id: str = ""
    vendor_memory_label: str = ""
    vendor_memory_tds_section: str = ""
    rates_proven: bool = False  # each GST line fits the rate printed next to it
    credit_choice: dict[str, str] = Field(default_factory=dict)
    against_invoice_no: str = ""  # the bill a credit note corrects, as printed on the note
    # Whether your company's name or GST number is printed on the bill. None: nobody looked.
    company_on_bill: bool | None = None
    second_reading: str = ""  # "agreed" or "differed", when a photo was read twice
    # Details of a photo that no second reader confirmed (see src/ingest/second_look.py), each with
    # what another reader saw instead, or "" when it saw nothing.
    unconfirmed: dict[str, str] = Field(default_factory=dict)
    details_confirmed: bool = False  # a second reader confirmed the date, number, name and total
    # What the government's QR code on the bill says (see src/ingest/invoice_qr.py), and what had
    # been read where Lemon used the code instead.
    qr_details: dict[str, str] = Field(default_factory=dict)
    qr_corrected: dict[str, str] = Field(default_factory=dict)
    # The supplier's GST number (see src/engine/supplier_numbers.py).
    gstin_from_photo: bool = False  # read on a photo or a scan, so a character can be misread
    gstin_as_read: str = ""  # what was read, when Lemon put the known number in its place
    known_gstin: str = ""  # the number on the supplier's other bills, for the founder to compare
    # How well this bill was read (see src/engine/reading_record.py).
    corrected: dict[str, str] = Field(default_factory=dict)  # what Lemon had read, per detail
    compared: str = ""  # your answer to "Is this bill right?": "right", "wrong" or "skipped"
    compared_on: date | None = None
    # The date in the GST records (GSTR-2B) that the founder compared with this bill already.
    gst_record_date: date | None = None
    # Saved on each bill, so every report books it the same way as the screen does.
    autopilot: bool = False
    fx_rule: str = "official"  # "official", or "bill" for the rate printed on the bill
    tampered: bool = False  # the page has hidden orders for whoever reads it
    held_by_founder: bool = False  # you pressed Undo: Lemon does not book it again by itself


class ReadingRecord(BaseModel):
    """How well Lemon read the saved bills."""

    model_config = ConfigDict(frozen=True)

    bills_read: int = 0
    bills_corrected: int = 0
    corrected: dict[str, int] = Field(default_factory=dict)  # bills, per corrected detail
    bills_compared: int = 0  # bills the founder compared because Lemon asked
    compared_right: int = 0


class PurchaseBillExtractRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    raw_text: str = ""
    filename: str = ""
    mime_type: str = ""
    file_base64: str = ""
    source: PurchaseBillSource = PurchaseBillSource.TEXT_PASTE
    brand_state: str = "MH"
    brand_gstin: str = ""
    booking_date: date | None = Field(
        default=None, ge=date(2017, 7, 1), le=date(2100, 12, 31)
    )


class PurchaseBillVerifyRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    draft: PurchaseBillDraft
    brand_state: str = "MH"
    brand_gstin: str = ""
    booking_date: date | None = Field(
        default=None, ge=date(2017, 7, 1), le=date(2100, 12, 31)
    )


class PurchaseBillBatchRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    bills: list[PurchaseBillDraft]
    brand_state: str = "MH"
    brand_gstin: str = ""
    booking_date: date | None = Field(
        default=None, ge=date(2017, 7, 1), le=date(2100, 12, 31)
    )


class PurchaseBillResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    bill_id: str
    safe_end_state: SafeEndState
    posted_to_ledger: bool
    founder_approved: bool
    source: PurchaseBillSource
    filename: str
    extractor_mode: str
    confidence: Decimal
    ai_cost_inr: Decimal = Field(default=Decimal("0.00"))
    vendor_name: str
    vendor_gstin: str
    vendor_gstin_valid: bool
    vendor_state: str = ""
    invoice_no: str
    invoice_date: date | None = None
    hsn_or_sac: str = ""
    description: str = ""
    category: ExpenseCategory
    currency: str = "INR"
    usd_amount: Decimal = Field(default=Decimal("0.00"))
    fx_rate: Decimal = Field(default=Decimal("0.00"))
    fx_rate_source: str = ""
    fx_rate_date: date | None = None
    taxable_value: Decimal = Field(default=Decimal("0.00"))
    cgst: Decimal = Field(default=Decimal("0.00"))
    sgst: Decimal = Field(default=Decimal("0.00"))
    igst: Decimal = Field(default=Decimal("0.00"))
    total_amount: Decimal = Field(default=Decimal("0.00"))
    round_off: Decimal = Field(default=Decimal("0.00"))
    other_charges: Decimal = Field(default=Decimal("0.00"))
    rounding_diff: Decimal = Field(default=Decimal("0.00"))
    is_rcm: bool = False
    rcm_kind: ReverseChargeKind = ReverseChargeKind.NONE
    rcm_rate_pct: Decimal = Field(default=Decimal("0.00"))
    rcm_igst_payable: Decimal = Field(default=Decimal("0.00"))
    rcm_cgst_payable: Decimal = Field(default=Decimal("0.00"))
    rcm_sgst_payable: Decimal = Field(default=Decimal("0.00"))
    itc_block_reason: str = ""
    itc_claim_deadline: date | None = None
    sec_17_5_blocked: bool = False
    eligible_goods_itc: Decimal = Field(default=Decimal("0.00"))
    eligible_services_itc: Decimal = Field(default=Decimal("0.00"))
    blocked_itc: Decimal = Field(default=Decimal("0.00"))
    tds_194c_advisory: str = ""
    plain_english_summary: str = ""
    exceptions: tuple[ReconciliationException, ...] = ()
    warnings: tuple[str, ...] = ()
    vouchers_posted: int = 0
    trial_balance: tuple[Posting, ...] = ()
    auto_booked_reason: str = ""  # one line, when Lemon booked the bill without asking
    held_by_founder: bool = False
    is_credit_note: bool = False  # its amounts are negative: they come off your books
    against_invoice_no: str = ""  # the supplier's bill a credit note corrects, when it says so


class PurchaseBillBatchResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    safe_end_state: SafeEndState
    total_bills: int
    auto_verified_count: int
    needs_review_count: int
    hard_blocked_count: int
    posted_bills_count: int
    total_posted_expense: Decimal = Field(default=Decimal("0.00"))
    verified_goods_itc: Decimal = Field(default=Decimal("0.00"))
    verified_services_itc: Decimal = Field(default=Decimal("0.00"))
    verified_rcm_igst_payable: Decimal = Field(default=Decimal("0.00"))
    verified_rcm_cgst_payable: Decimal = Field(default=Decimal("0.00"))
    verified_rcm_sgst_payable: Decimal = Field(default=Decimal("0.00"))
    pending_review_itc: Decimal = Field(default=Decimal("0.00"))
    blocked_sec_17_5_itc: Decimal = Field(default=Decimal("0.00"))
    total_ai_cost_inr: Decimal = Field(default=Decimal("0.00"))
    bills: tuple[PurchaseBillResult, ...] = ()
    exceptions: tuple[ReconciliationException, ...] = ()
    vouchers_posted: int = 0
    vouchers: tuple[Voucher, ...] = ()
    trial_balance: tuple[Posting, ...] = ()
