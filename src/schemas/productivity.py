"""Core Pydantic v2 schemas: live sync, external invoices, vendor memory, reminders, and deadline nudges.

All monetary values, tax rates, and quantities use exact Decimal precision.
Floats are strictly forbidden in this module.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from enum import Enum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from src.schemas.bills import ExpenseCategory, ReverseChargeKind
from src.schemas.common import MAX_SAFE_MONEY, SafeEndState
from src.schemas.gst import ReconciliationException, SalesReconSummary
from src.schemas.tds import TDSDeducteeType, TDSSection

__all__ = [
    "LiveProviderName",
    "LiveProviderStatus",
    "LiveSyncStatusResponse",
    "LiveSyncCredentialRequest",
    "LiveSyncTestResponse",
    "LiveSyncMonthRequest",
    "LiveSyncProviderOutcome",
    "LiveSyncMonthResponse",
    "LiveShopifyCatalogPullRequest",
    "ExternalInvoiceApp",
    "ExternalInvoiceMapping",
    "ExternalInvoiceImportRequest",
    "ExternalInvoiceImportResult",
    "VendorMemoryRecord",
    "VendorMemoryUpsertRequest",
    "VendorMemoryMatchResponse",
    "VendorNudgeChannel",
    "VendorNudgeLogRecord",
    "VendorNudgeLogItemRequest",
    "VendorNudgeLogBatchRequest",
    "SupplierReminderInvoice",
    "SupplierReminderGroup",
    "BatchVendorRemindersResponse",
    "DeadlineNudgeKind",
    "DeadlineNudgeItem",
    "DeadlineNudgesResponse",
    "DeadlineNudgeDismissRequest",
]


class LiveProviderName(str, Enum):
    SHOPIFY = "shopify"
    RAZORPAY = "razorpay"
    SHIPROCKET = "shiprocket"


class LiveProviderStatus(BaseModel):
    model_config = ConfigDict(frozen=True)

    provider: LiveProviderName
    connected: bool = False
    label: str = ""
    account_hint: str = ""
    masked_secret: str = ""
    auth_mode: str = ""
    api_version: str = ""
    last_synced_at: str = ""
    offline_blocked: bool = False


class LiveSyncStatusResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    offline_mode: bool = False
    any_connected: bool = False
    all_connected: bool = False
    providers: tuple[LiveProviderStatus, ...] = ()
    last_sync_summary: str = ""


class LiveSyncCredentialRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    provider: LiveProviderName
    shop_domain: str = ""
    api_version: str = "2026-07"
    client_id: str = ""
    client_secret: str = ""
    access_token: str = ""
    key_id: str = ""
    key_secret: str = ""
    email: str = ""
    password: str = ""


class LiveSyncTestResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    safe_end_state: SafeEndState
    provider: LiveProviderName
    connected: bool = False
    account_label: str = ""
    plain_english_message: str = ""


class LiveSyncMonthRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    return_period: str = ""
    start_date: date | None = None
    end_date: date | None = None
    providers: list[LiveProviderName] = Field(default_factory=list)
    seller_state: str = ""
    company_id: str | None = None
    replace_old_months: bool = False


class LiveSyncProviderOutcome(BaseModel):
    model_config = ConfigDict(frozen=True)

    provider: LiveProviderName
    status: Literal["synced", "skipped_not_connected", "offline_blocked", "failed"]
    records_fetched: int = 0
    detail: str = ""


class LiveSyncMonthResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    safe_end_state: SafeEndState
    return_period: str = ""
    start_date: date | None = None
    end_date: date | None = None
    providers: tuple[LiveSyncProviderOutcome, ...] = ()
    orders_pulled: int = 0
    shipments_pulled: int = 0
    settlements_pulled: int = 0
    affected_periods: tuple[str, ...] = ()
    summary: SalesReconSummary | None = None
    warnings: tuple[str, ...] = ()
    plain_english_summary: str = ""


class LiveShopifyCatalogPullRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    shop_domain: str = ""
    api_version: str = "2026-07"
    tax_mode: str = "managed_mode"
    aato_inr: Decimal = Field(
        default=Decimal("15000000.00"), ge=-MAX_SAFE_MONEY, le=MAX_SAFE_MONEY
    )
    seller_state: str = ""
    buyer_state: str = "KA"


class ExternalInvoiceApp(str, Enum):
    UNICOMMERCE = "unicommerce"
    EASYECOM = "easyecom"
    SHOPIFY_INVOICE_APP = "shopify_invoice_app"
    GENERIC = "generic"


class ExternalInvoiceMapping(BaseModel):
    model_config = ConfigDict(frozen=True)

    order_id: str
    order_key: str
    source_app: ExternalInvoiceApp = ExternalInvoiceApp.GENERIC
    invoice_number: str
    raw_invoice_number: str = ""
    invoice_date: date | None = None
    credit_note_no: str = ""
    credit_note_date: date | None = None
    buyer_gstin: str = ""
    hsn_code: str = ""
    channel: str = ""
    invoice_total: Decimal | None = Field(
        default=None, ge=-MAX_SAFE_MONEY, le=MAX_SAFE_MONEY
    )
    row_number: int = 0
    updated_at: str = ""


class ExternalInvoiceImportRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    csv_text: str = Field(..., min_length=1)
    source_app: ExternalInvoiceApp | None = None
    filename: str = ""
    company_id: str | None = None
    save_to_workspace: bool = True


class ExternalInvoiceImportResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    safe_end_state: SafeEndState
    detected_app: ExternalInvoiceApp = ExternalInvoiceApp.GENERIC
    rows_parsed: int = 0
    mappings_saved: int = 0
    matched_orders_count: int = 0
    unmatched_orders_count: int = 0
    total_orders_in_affected_months: int = 0
    match_coverage_pct: Decimal = Field(default=Decimal("0.00"))
    affected_periods: tuple[str, ...] = ()
    mappings: tuple[ExternalInvoiceMapping, ...] = ()
    warnings: tuple[str, ...] = ()
    exceptions: tuple[ReconciliationException, ...] = ()
    plain_english_summary: str = ""


class VendorMemoryRecord(BaseModel):
    model_config = ConfigDict(frozen=True)

    memory_id: str
    company_id: str = "default"
    vendor_key: str
    vendor_gstin: str = ""
    vendor_name: str
    vendor_name_norm: str = ""
    friendly_label: str = ""
    expense_category: ExpenseCategory | None = None
    claim_credit: bool = True
    rcm_choice: ReverseChargeKind | None = None
    default_hsn_or_sac: str = ""
    tds_applicable: bool = False
    tds_section: TDSSection | None = None
    tds_deductee_type: TDSDeducteeType | None = None
    vendor_pan: str = ""
    auto_confirm: bool = False
    times_applied: int = 0
    last_bill_id: str = ""
    source: Literal["learned", "manual"] = "learned"
    created_at: str = ""
    updated_at: str = ""


class VendorMemoryUpsertRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    vendor_name: str = Field(..., min_length=1, max_length=200)
    vendor_gstin: str = ""
    friendly_label: str = ""
    expense_category: ExpenseCategory | None = None
    claim_credit: bool = True
    rcm_choice: ReverseChargeKind | None = None
    default_hsn_or_sac: str = ""
    tds_applicable: bool = False
    tds_section: TDSSection | None = None
    tds_deductee_type: TDSDeducteeType | None = None
    vendor_pan: str = ""
    auto_confirm: bool = False
    company_id: str | None = None


class VendorMemoryMatchResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    matched: bool = False
    match_reason: str = ""
    memory: VendorMemoryRecord | None = None


class VendorNudgeChannel(str, Enum):
    WHATSAPP = "whatsapp"
    EMAIL = "email"


class VendorNudgeLogRecord(BaseModel):
    model_config = ConfigDict(frozen=True)

    nudge_id: str
    company_id: str = "default"
    return_period: str = ""
    vendor_gstin: str = ""
    vendor_name: str
    invoice_no: str
    channel: VendorNudgeChannel
    recipient_contact: str = ""
    stuck_itc: Decimal = Field(default=Decimal("0.00"))
    status: str = "sent"
    note: str = ""
    nudged_at: str = ""


class VendorNudgeLogItemRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    return_period: str = ""
    vendor_gstin: str = ""
    vendor_name: str = Field(..., min_length=1, max_length=200)
    invoice_no: str = Field(..., min_length=1, max_length=80)
    channel: VendorNudgeChannel = VendorNudgeChannel.WHATSAPP
    recipient_contact: str = ""
    stuck_itc: Decimal = Field(default=Decimal("0.00"), ge=Decimal("0.00"), le=MAX_SAFE_MONEY)
    note: str = ""


class VendorNudgeLogBatchRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    items: list[VendorNudgeLogItemRequest] = Field(..., min_length=1, max_length=200)
    company_id: str | None = None


class SupplierReminderInvoice(BaseModel):
    model_config = ConfigDict(frozen=True)

    return_period: str = ""
    invoice_no: str
    invoice_date: date | None = None
    issue_status: str = "missing_in_2b"
    stuck_itc: Decimal = Field(default=Decimal("0.00"))
    nudge_count: int = 0
    last_nudged_at: str = ""
    last_channel: str = ""


class SupplierReminderGroup(BaseModel):
    model_config = ConfigDict(frozen=True)

    supplier_key: str
    vendor_name: str
    vendor_gstin: str = ""
    return_periods: tuple[str, ...] = ()
    invoices: tuple[SupplierReminderInvoice, ...] = ()
    invoice_count: int = 0
    total_stuck_itc: Decimal = Field(default=Decimal("0.00"))
    nudge_status: Literal["not_nudged", "nudged", "needs_followup"] = "not_nudged"
    nudge_count: int = 0
    last_nudged_at: str = ""
    last_channel: str = ""
    channels_used: tuple[str, ...] = ()
    whatsapp_message: str = ""
    wa_me_url: str = ""
    email_subject: str = ""
    email_body: str = ""
    mailto_url: str = ""
    recent_logs: tuple[VendorNudgeLogRecord, ...] = ()


class BatchVendorRemindersResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    total_suppliers: int = 0
    total_invoices: int = 0
    not_nudged_count: int = 0
    already_nudged_count: int = 0
    followup_due_count: int = 0
    total_stuck_itc_inr: Decimal = Field(default=Decimal("0.00"))
    suppliers: tuple[SupplierReminderGroup, ...] = ()
    combined_batch_copy_text: str = ""
    plain_english_summary: str = ""


class DeadlineNudgeKind(str, Enum):
    TDS_7TH = "tds_7th"
    GSTR1_11TH = "gstr1_11th"
    GSTR2B_14TH = "gstr2b_14th"
    GSTR3B_20TH = "gstr3b_20th"


class DeadlineNudgeItem(BaseModel):
    model_config = ConfigDict(frozen=True)

    nudge_key: str
    kind: DeadlineNudgeKind
    title: str
    description: str
    due_date: date
    days_remaining: int
    return_period: str
    severity: Literal["info", "warning"] = "info"
    action_nav: Literal["money", "todo"] = "money"
    action_tab: str = "filing"
    action_label: str = "Open Monthly Filing"
    is_dismissed: bool = False
    dismissed_until: str = ""
    ca_technical_details: str = ""


class DeadlineNudgesResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    as_of_date: date
    window_days: int = 5
    active_count: int = 0
    active_nudges: tuple[DeadlineNudgeItem, ...] = ()
    upcoming_schedule: tuple[DeadlineNudgeItem, ...] = ()
    plain_english_summary: str = ""


class DeadlineNudgeDismissRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    mode: Literal["snooze_1d", "done_for_month"] = "snooze_1d"
    as_of_date: date | None = None
    company_id: str | None = None
