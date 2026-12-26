"""Core Pydantic v2 schemas: Gmail connector and sync response schemas.

All monetary values, tax rates, and quantities use exact Decimal precision.
Floats are strictly forbidden in this module.
"""

from calendar import monthrange
from datetime import date
from decimal import Decimal
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from src.schemas.common import SafeEndState
from src.schemas.bills import PurchaseBillBatchResult, PurchaseBillDraft

__all__ = [
    "DEFAULT_MAX_EMAILS",
    "MAX_EMAILS_LIMIT",
    "GmailAccountInfo",
    "GmailConnectionStatus",
    "GmailConnectRequest",
    "GmailConnectResponse",
    "GmailSignInCheckRequest",
    "GmailSignInState",
    "GmailDisconnectResponse",
    "GmailSyncRequest",
    "GmailSyncedItem",
    "GmailSyncResponse",
    "IMAPStatusResponse",
    "IMAPTestRequest",
    "IMAPTestResponse",
    "IMAPSyncRequest",
]


# Emails looked at in each inbox. When an inbox has more, Lemon says so.
DEFAULT_MAX_EMAILS = 100
MAX_EMAILS_LIMIT = 200

FIRST_GST_DAY = date(2017, 7, 1)
LAST_DAY = date(2100, 12, 31)

InvoiceKind = Literal["purchase", "sales", "any"]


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
    # Inboxes Google signed Lemon out of. They need a new sign-in.
    needs_sign_in: tuple[GmailAccountInfo, ...] = ()
    auth_config_id: str = ""
    synced_emails_count: int = 0
    last_sync_at: str = ""
    plain_english_status: str
    setup_steps: tuple[str, ...] = ()
    imap_configured: bool = False
    imap_host: str = ""
    imap_email: str = ""
    available_providers: tuple[str, ...] = ()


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


class GmailSignInCheckRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    signin_id: str = Field(min_length=8, max_length=80)


class GmailSignInState(BaseModel):
    """Where one press of "Connect Gmail" stands."""

    model_config = ConfigDict(frozen=True)

    signin_id: str = ""
    # approve: allow Lemon in Composio (first time only). google: choose the Gmail account.
    step: Literal["approve", "google", "done", "stopped"]
    url: str = ""
    code: str = ""
    email_address: str = ""
    safe_end_state: SafeEndState
    plain_english_message: str


class GmailDisconnectResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    safe_end_state: SafeEndState
    connected_account_id: str
    disconnected: bool
    plain_english_message: str


class MailFetchOptions(BaseModel):
    """What to bring in from an inbox. The same for Gmail and for IMAP."""

    model_config = ConfigDict(frozen=True)

    days_back: int = Field(default=30, ge=1, le=365)
    max_emails: int = Field(default=DEFAULT_MAX_EMAILS, ge=1, le=MAX_EMAILS_LIMIT)
    invoice_kind: InvoiceKind = "purchase"
    # Only bills dated in one month (MMYYYY), or from one day to another, both included.
    # The days win over the month, and either wins over days_back.
    return_period: str = Field(default="", pattern=r"^(?:(?:0[1-9]|1[0-2])20\d{2})?$")
    date_from: date | None = Field(default=None, ge=FIRST_GST_DAY, le=LAST_DAY)
    date_to: date | None = Field(default=None, ge=FIRST_GST_DAY, le=LAST_DAY)
    custom_query: str = Field(default="", max_length=300)
    save_to_workspace: bool = True
    brand_state: str = Field(default="", max_length=64)
    brand_gstin: str = Field(default="", max_length=20)

    @model_validator(mode="after")
    def _dates_make_sense(self) -> Self:
        if self.date_to is not None and self.date_from is None:
            raise ValueError("Give a start date together with the end date.")
        if self.date_from and self.date_to and self.date_from > self.date_to:
            raise ValueError("The start date is after the end date.")
        return self

    def bill_dates(self, today: date) -> tuple[date, date] | None:
        """The first and the last bill date asked for, or None when any date will do."""
        if self.date_from is not None:
            return self.date_from, self.date_to or max(today, self.date_from)
        if self.return_period:
            month, year = int(self.return_period[:2]), int(self.return_period[2:])
            return date(year, month, 1), date(year, month, monthrange(year, month)[1])
        return None


class GmailSyncRequest(MailFetchOptions):
    connected_account_ids: list[str] = Field(default_factory=list, max_length=10)
    demo_mode: bool = False
    provider: str = Field(default="auto", max_length=20)
    imap_email: str = Field(default="", max_length=254)
    imap_app_password: str = Field(default="", max_length=128)
    imap_host: str = Field(default="", max_length=120)
    imap_port: int = Field(default=0, ge=0, le=65535)
    imap_folder: str = Field(default="", max_length=80)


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
    # imported, skipped_duplicate, skipped_unsupported, skipped_filtered, skipped_other_month,
    # sales_found (your own invoice, shown but not added) or not_read (tried again next time)
    status: str
    safe_end_state: SafeEndState
    vendor_name: str = ""
    invoice_no: str = ""
    total_amount: Decimal = Field(default=Decimal("0.00"))
    plain_english_note: str = ""
    warnings: tuple[str, ...] = ()


class GmailSyncResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    safe_end_state: SafeEndState
    mode: str
    query_used: str
    accounts_synced: int = 0
    days_back: int = 0
    date_from: date | None = None  # the bill dates that were asked for, if any
    date_to: date | None = None
    emails_scanned: int
    imported_count: int
    duplicate_skipped_count: int
    cross_inbox_duplicate_count: int = 0
    unsupported_skipped_count: int
    filtered_out_count: int = 0
    other_month_count: int = 0
    sales_found_count: int = 0
    not_read_count: int = 0
    pictures_left_out_count: int = 0
    needs_review_count: int
    auto_verified_count: int
    hard_blocked_count: int
    saved_to_workspace: bool
    items: tuple[GmailSyncedItem, ...] = ()
    drafts: tuple[PurchaseBillDraft, ...] = ()
    batch: PurchaseBillBatchResult | None = None
    plain_english_summary: str
    warnings: tuple[str, ...] = ()


class IMAPStatusResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    configured: bool
    host: str
    port: int
    folder: str
    email_address: str = ""
    allowed_hosts: tuple[str, ...] = ()
    synced_emails_count: int = 0
    last_sync_at: str = ""
    plain_english_status: str
    setup_steps: tuple[str, ...] = ()


class IMAPTestRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    email_address: str = Field(default="", max_length=254)
    app_password: str = Field(default="", max_length=128)
    host: str = Field(default="", max_length=120)
    port: int = Field(default=0, ge=0, le=65535)
    folder: str = Field(default="", max_length=80)


class IMAPTestResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    safe_end_state: SafeEndState
    connected: bool = False
    host: str = ""
    port: int = 993
    folder: str = "INBOX"
    email_address: str = ""
    message_count: int = 0
    plain_english_message: str


class IMAPSyncRequest(MailFetchOptions):
    email_address: str = Field(default="", max_length=254)
    app_password: str = Field(default="", max_length=128)
    host: str = Field(default="", max_length=120)
    port: int = Field(default=0, ge=0, le=65535)
    folder: str = Field(default="", max_length=80)
