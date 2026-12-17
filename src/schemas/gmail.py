"""Core Pydantic v2 schemas: Gmail connector and sync response schemas.

All monetary values, tax rates, and quantities use exact Decimal precision.
Floats are strictly forbidden in this module.
"""

from decimal import Decimal
from pydantic import BaseModel, ConfigDict, Field

from src.schemas.common import SafeEndState
from src.schemas.bills import PurchaseBillBatchResult, PurchaseBillDraft

__all__ = [
    "GmailAccountInfo",
    "GmailConnectionStatus",
    "GmailConnectRequest",
    "GmailConnectResponse",
    "GmailDisconnectResponse",
    "GmailSyncRequest",
    "GmailSyncedItem",
    "GmailSyncResponse",
]


class GmailAccountInfo(BaseModel):
    model_config = ConfigDict(frozen=True)

    connected_account_id: str
    email_address: str = ""
    alias: str = ""
    status: str = "ACTIVE"


class GmailConnectionStatus(BaseModel):
    model_config = ConfigDict(frozen=True)

    configured: bool
    connected: bool
    mode: str
    provider: str = "composio"
    user_id: str
    connected_account_id: str = ""
    email_address: str = ""
    connected_accounts: tuple[GmailAccountInfo, ...] = ()
    connected_accounts_count: int = 0
    auth_config_id: str = ""
    synced_emails_count: int = 0
    last_sync_at: str = ""
    plain_english_status: str
    setup_steps: tuple[str, ...] = ()


class GmailConnectRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    user_id: str = Field(default="", max_length=120)
    callback_url: str = Field(default="", max_length=500)
    alias: str = Field(default="", max_length=64)


class GmailConnectResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    safe_end_state: SafeEndState
    mode: str
    redirect_url: str = ""
    connected_account_id: str = ""
    expires_at: str = ""
    auth_config_id: str = ""
    plain_english_message: str
    setup_steps: tuple[str, ...] = ()


class GmailDisconnectResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    safe_end_state: SafeEndState
    connected_account_id: str
    disconnected: bool
    plain_english_message: str


class GmailSyncRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    days_back: int = Field(default=30, ge=1, le=365)
    max_emails: int = Field(default=15, ge=1, le=25)
    custom_query: str = Field(default="", max_length=300)
    connected_account_ids: list[str] = Field(default_factory=list, max_length=10)
    demo_mode: bool = False
    save_to_workspace: bool = True
    brand_state: str = Field(default="", max_length=64)
    brand_gstin: str = Field(default="", max_length=20)


class GmailSyncedItem(BaseModel):
    model_config = ConfigDict(frozen=True)

    gmail_message_id: str
    gmail_attachment_id: str
    account_label: str = ""
    sender: str
    subject: str
    received_at: str = ""
    filename: str
    bill_id: str = ""
    status: str  # "imported" | "skipped_duplicate" | "skipped_unsupported" | "skipped_filtered" | "extraction_error"
    safe_end_state: SafeEndState
    vendor_name: str = ""
    invoice_no: str = ""
    total_amount: Decimal = Field(default=Decimal("0.00"))
    plain_english_note: str = ""


class GmailSyncResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    safe_end_state: SafeEndState
    mode: str
    query_used: str
    accounts_synced: int = 0
    emails_scanned: int
    imported_count: int
    duplicate_skipped_count: int
    cross_inbox_duplicate_count: int = 0
    unsupported_skipped_count: int
    filtered_out_count: int = 0
    needs_review_count: int
    auto_verified_count: int
    hard_blocked_count: int
    saved_to_workspace: bool
    items: tuple[GmailSyncedItem, ...] = ()
    drafts: tuple[PurchaseBillDraft, ...] = ()
    batch: PurchaseBillBatchResult | None = None
    plain_english_summary: str
