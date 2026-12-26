"""Core Pydantic v2 schemas: GSTR-2B parsing, reconciliation, and CA pack schemas.

All monetary values, tax rates, and quantities use exact Decimal precision.
Floats are strictly forbidden in this module.
"""

from datetime import date
from decimal import Decimal
from enum import Enum
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, model_validator

from src.schemas.common import MAX_SAFE_MONEY, SafeEndState, default_return_period
from src.schemas.gst import ReconciliationException
from src.schemas.bills import PurchaseBillDraft

__all__ = [
    "GSTR2BSection",
    "GSTR2BMatchStatus",
    "GSTR2BInvoice",
    "GSTR2BTaxHeads",
    "GSTR2BSummaryMismatch",
    "GSTR2BSummaryAudit",
    "GSTR2BDocument",
    "VendorWhatsAppNudge",
    "GSTR2BMatchItem",
    "GSTR2BDateQuestion",
    "GSTR2BNearMatchSuggestion",
    "GSTR2BNearMatchActionRequest",
    "GSTR2BReconRequest",
    "GSTR2BReconResult",
    "CAPackFormat",
    "CAPackExportRequest",
]


class GSTR2BSection(str, Enum):
    B2B = "b2b"
    B2BA = "b2ba"
    CDNR = "cdnr"
    CDNRA = "cdnra"
    IMPG = "impg"
    IMPGSEZ = "impgsez"
    ISD = "isd"
    ISDA = "isda"
    ECOM = "ecom"
    ECOMA = "ecoma"


class GSTR2BMatchStatus(str, Enum):
    MATCHED = "matched"
    VALUE_MISMATCH = "value_mismatch"
    MISSING_IN_2B = "missing_in_2b"
    INELIGIBLE_SEC_17_5 = "ineligible_sec_17_5"
    ONLY_IN_2B = "only_in_2b"
    RCM_SELF_ASSESSED = "rcm_self_assessed"
    IMPORT_OF_GOODS = "import_of_goods"
    ISD_CREDIT = "isd_credit"


class GSTR2BInvoice(BaseModel):
    model_config = ConfigDict(frozen=True)

    supplier_gstin: str = ""
    supplier_name: str = ""
    doc_type: str = "INV"  # "INV", "CN", "DN", "BOE", "ISDI", "ISDC"
    invoice_no: str
    invoice_date: date | None = None
    place_of_supply: str = ""
    reverse_charge: bool = False
    itc_available: bool = True
    portal_reason: str = ""
    taxable_value: Decimal = Field(default=Decimal("0.00"), le=MAX_SAFE_MONEY)
    cgst: Decimal = Field(default=Decimal("0.00"), le=MAX_SAFE_MONEY)
    sgst: Decimal = Field(default=Decimal("0.00"), le=MAX_SAFE_MONEY)
    igst: Decimal = Field(default=Decimal("0.00"), le=MAX_SAFE_MONEY)
    cess: Decimal = Field(default=Decimal("0.00"), le=MAX_SAFE_MONEY)
    invoice_total: Decimal = Field(default=Decimal("0.00"), le=MAX_SAFE_MONEY)
    section: str = "b2b"
    is_amendment: bool = False
    original_doc_no: str = ""
    original_doc_date: date | None = None
    port_code: str = ""
    reference_date: date | None = None
    gstr3b_table: str = ""


class GSTR2BTaxHeads(BaseModel):
    model_config = ConfigDict(frozen=True)

    igst: Decimal = Field(default=Decimal("0.00"))
    cgst: Decimal = Field(default=Decimal("0.00"))
    sgst: Decimal = Field(default=Decimal("0.00"))
    cess: Decimal = Field(default=Decimal("0.00"))


class GSTR2BSummaryMismatch(BaseModel):
    model_config = ConfigDict(frozen=True)

    path: str
    reported: Decimal
    parsed: Decimal
    diff: Decimal


class GSTR2BSummaryAudit(BaseModel):
    model_config = ConfigDict(frozen=True)

    present: bool = False
    verified: bool = True
    parsed_available_totals: GSTR2BTaxHeads = Field(default_factory=GSTR2BTaxHeads)
    parsed_unavailable_totals: GSTR2BTaxHeads = Field(default_factory=GSTR2BTaxHeads)
    reported_available_totals: GSTR2BTaxHeads = Field(default_factory=GSTR2BTaxHeads)
    reported_unavailable_totals: GSTR2BTaxHeads = Field(default_factory=GSTR2BTaxHeads)
    mismatches: tuple[GSTR2BSummaryMismatch, ...] = ()


class GSTR2BDocument(BaseModel):
    model_config = ConfigDict(frozen=True)

    recipient_gstin: str = ""
    return_period: str = ""
    generated_date: str = ""
    invoices: tuple[GSTR2BInvoice, ...] = ()
    credit_debit_notes: tuple[GSTR2BInvoice, ...] = ()
    parse_errors: tuple[str, ...] = ()
    imports: tuple[GSTR2BInvoice, ...] = ()
    isd_credits: tuple[GSTR2BInvoice, ...] = ()
    itcsumm: GSTR2BSummaryAudit = Field(default_factory=GSTR2BSummaryAudit)
    section_counts: dict[str, int] = Field(default_factory=dict)
    unknown_sections: tuple[str, ...] = ()


class VendorWhatsAppNudge(BaseModel):
    model_config = ConfigDict(frozen=True)

    vendor_name: str
    vendor_gstin: str
    invoice_no: str
    invoice_date: date | None = None
    issue_status: GSTR2BMatchStatus
    stuck_itc: Decimal = Field(default=Decimal("0.00"))
    whatsapp_message: str
    wa_me_url: str


class GSTR2BMatchItem(BaseModel):
    model_config = ConfigDict(frozen=True)

    status: GSTR2BMatchStatus
    supplier_gstin: str
    supplier_name: str
    invoice_no: str
    invoice_date: date | None = None
    books_taxable: Decimal = Field(default=Decimal("0.00"))
    books_tax: Decimal = Field(default=Decimal("0.00"))
    gstr2b_taxable: Decimal = Field(default=Decimal("0.00"))
    gstr2b_tax: Decimal = Field(default=Decimal("0.00"))
    tax_variance: Decimal = Field(default=Decimal("0.00"))
    safe_claimable_itc: Decimal = Field(default=Decimal("0.00"))
    at_risk_itc: Decimal = Field(default=Decimal("0.00"))
    ineligible_itc: Decimal = Field(default=Decimal("0.00"))
    action_required: str
    notes: tuple[str, ...] = ()
    section: str = "b2b"
    gstr3b_table: str = ""


class GSTR2BDateQuestion(BaseModel):
    """A booked bill that the supplier filed with another date."""

    model_config = ConfigDict(frozen=True)

    bill_id: str
    vendor_name: str = ""
    invoice_no: str = ""
    books_date: date
    filed_date: date
    gst: Decimal = Field(default=Decimal("0.00"))

    @property
    def is_other_month(self) -> bool:
        return (self.books_date.year, self.books_date.month) != (
            self.filed_date.year,
            self.filed_date.month,
        )


class GSTR2BNearMatchSuggestion(BaseModel):
    model_config = ConfigDict(frozen=True)

    supplier_gstin: str
    supplier_name: str = ""
    books_invoice_no: str
    gstr2b_invoice_no: str
    books_invoice_date: date | None = None
    gstr2b_invoice_date: date | None = None
    date_diff_days: int = Field(default=0, ge=0, le=15)
    books_taxable: Decimal = Decimal("0.00")
    gstr2b_taxable: Decimal = Decimal("0.00")
    books_tax: Decimal = Decimal("0.00")
    gstr2b_tax: Decimal = Decimal("0.00")
    taxable_diff: Decimal = Decimal("0.00")
    total_diff: Decimal = Decimal("0.00")
    tax_diff: Decimal = Decimal("0.00")
    probability: Decimal = Field(ge=Decimal("0.85"), le=Decimal("1.00"))
    auto_claim_allowed: Literal[False] = False
    needs_founder_confirmation: Literal[True] = True
    reason: str = ""
    source_note: str = (
        "Suggestion only — verified GSTR-3B ITC totals remain unchanged until founder or CA confirms."
    )

    @model_validator(mode="after")
    def _validate_near_match_invariants(self) -> "GSTR2BNearMatchSuggestion":
        decimal_fields = (
            self.books_taxable,
            self.gstr2b_taxable,
            self.books_tax,
            self.gstr2b_tax,
            self.taxable_diff,
            self.total_diff,
            self.tax_diff,
            self.probability,
        )
        for value in decimal_fields:
            if not isinstance(value, Decimal) or not value.is_finite():
                raise ValueError("All Decimal fields must be finite Decimal values.")
        if not self.books_invoice_no.strip():
            raise ValueError("books_invoice_no must be non-empty.")
        if not self.gstr2b_invoice_no.strip():
            raise ValueError("gstr2b_invoice_no must be non-empty.")
        if not self.supplier_gstin.strip():
            raise ValueError("supplier_gstin must be non-empty.")
        if self.probability < Decimal("0.85"):
            raise ValueError("probability must be at least 0.85.")
        if self.auto_claim_allowed is not False:
            raise ValueError("auto_claim_allowed must always be False.")
        if self.needs_founder_confirmation is not True:
            raise ValueError("needs_founder_confirmation must always be True.")
        return self


class GSTR2BNearMatchActionRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    supplier_gstin: str = Field(..., min_length=15, max_length=15)
    books_invoice_no: str = Field(..., min_length=1, max_length=80)
    gstr2b_invoice_no: str = Field(..., min_length=1, max_length=80)
    decision: Literal["confirm", "dismiss"] = "confirm"
    return_period: str = ""
    company_id: str | None = None


class GSTR2BReconRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    brand_state: str = "MH"
    brand_gstin: str = ""
    gstr2b_json: str
    bills: list[PurchaseBillDraft] = Field(default_factory=list)
    booking_date: date | None = Field(
        default=None, ge=date(2017, 7, 1), le=date(2100, 12, 31)
    )
    company_id: str | None = None


class GSTR2BReconResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    safe_end_state: SafeEndState
    recipient_gstin: str = ""
    return_period: str = ""
    total_books_bills: int = 0
    total_2b_invoices: int = 0
    matched_count: int = 0
    value_mismatch_count: int = 0
    missing_in_2b_count: int = 0
    ineligible_count: int = 0
    only_in_2b_count: int = 0
    rcm_self_assessed_count: int = 0
    safe_claimable_itc_table_4a5: Decimal = Field(default=Decimal("0.00"))
    rcm_itc_table_4a3: Decimal = Field(default=Decimal("0.00"))
    rcm_itc_table_4a2: Decimal = Field(default=Decimal("0.00"))
    at_risk_itc_missing_or_mismatch: Decimal = Field(default=Decimal("0.00"))
    ineligible_itc_table_4d1: Decimal = Field(default=Decimal("0.00"))
    unbooked_only_in_2b_itc: Decimal = Field(default=Decimal("0.00"))
    cdnr_net_itc_adjustment: Decimal = Field(default=Decimal("0.00"))
    net_itc_reversal_table_4b: Decimal = Field(default=Decimal("0.00"))
    table_4b1_sec_17_5_reversal: Decimal = Field(default=Decimal("0.00"))
    items: tuple[GSTR2BMatchItem, ...] = ()
    whatsapp_nudges: tuple[VendorWhatsAppNudge, ...] = ()
    exceptions: tuple[ReconciliationException, ...] = ()
    plain_english_summary: str = ""
    import_goods_itc_table_4a1: Decimal = Field(default=Decimal("0.00"))
    isd_itc_table_4a4: Decimal = Field(default=Decimal("0.00"))
    import_goods_count: int = 0
    isd_credit_count: int = 0
    itcsumm_present: bool = False
    itcsumm_verified: bool = True
    section_counts: dict[str, int] = Field(default_factory=dict)
    gstr3b_table_totals: dict[str, Decimal] = Field(default_factory=dict)
    gstr3b_table_heads: dict[str, GSTR2BTaxHeads] = Field(default_factory=dict)
    near_match_suggestions: tuple[GSTR2BNearMatchSuggestion, ...] = ()
    dismissed_near_matches: tuple[str, ...] = ()
    date_questions: tuple[GSTR2BDateQuestion, ...] = ()
    credit_choice_notes: tuple[str, ...] = ()
    bills_signature: str = ""


class CAPackFormat(str, Enum):
    TALLY_XML = "tally_xml"
    ZOHO_CSV = "zoho_csv"
    GSTR2B_CSV = "gstr2b_csv"
    GSTR3B_JSON = "gstr3b_json"


class CAPackExportRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    export_format: CAPackFormat
    company_name: str = "Lemon Apparel Studio Pvt. Ltd."
    brand_state: str = "MH"
    brand_gstin: str = "27AABCL1234C1Z4"
    return_period: str = Field(default_factory=default_return_period)
    bills: list[PurchaseBillDraft] | None = None
    gstr2b_json: str = ""
    use_workspace_books: bool = False
    booking_date: date | None = Field(
        default=None, ge=date(2017, 7, 1), le=date(2100, 12, 31)
    )
