"""Facts of the founder's books for one named month, as Ask Lemon answers from them.

Every amount is a Decimal that a screen of the app also shows, or a plain sum of saved
entries. The API layer collects them; the answers and the AI data only read them.
"""

from datetime import date
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field

from src.schemas.common import SafeEndState

__all__ = [
    "ChatBill",
    "ChatCreditFigures",
    "ChatHeldCredit",
    "ChatMarketplaceFigures",
    "ChatMonthAmount",
    "ChatMonthFacts",
    "ChatMonthSummary",
    "ChatRefund",
    "ChatReturnFigures",
    "ChatSalesFigures",
    "ChatTdsLine",
    "ChatTodo",
]

_ZERO = Decimal("0.00")


class ChatMonthAmount(BaseModel):
    model_config = ConfigDict(frozen=True)

    period: str
    amount: Decimal


class ChatReturnFigures(BaseModel):
    """What the GST return of the month holds, as Monthly Filing shows it."""

    model_config = ConfigDict(frozen=True)

    state: SafeEndState
    has_sales: bool
    orders_total: int = 0
    orders_included: int = 0
    left_out_reasons: tuple[str, ...] = ()
    open_points: tuple[str, ...] = ()
    money_notes: tuple[str, ...] = ()
    gst_on_sales: Decimal = Field(default=_ZERO)
    credit_used: Decimal = Field(default=_ZERO)
    self_paid_gst: Decimal = Field(default=_ZERO)
    gst_to_pay: Decimal = Field(default=_ZERO)
    # GST to pay yourself on bills that still wait for a yes. gst_to_pay does not hold it yet.
    self_paid_waiting: Decimal = Field(default=_ZERO)
    # The cash of gst_to_pay by head, as the portal takes the payment.
    cash_igst: Decimal = Field(default=_ZERO)
    cash_cgst: Decimal = Field(default=_ZERO)
    cash_sgst: Decimal = Field(default=_ZERO)


class ChatSalesFigures(BaseModel):
    """The Shopify file of the month, as Money & Tax shows it."""

    model_config = ConfigDict(frozen=True)

    # The orders of the month less what came back in the month, as the GST return counts them.
    sales_after_returns: Decimal = Field(default=_ZERO)
    refunds_total: Decimal = Field(default=_ZERO)
    # The orders of the month before anything came back.
    ordered_total: Decimal | None = None
    orders: int | None = None
    bank_received: Decimal = Field(default=_ZERO)
    razorpay_net: Decimal | None = None
    cod_pending: Decimal = Field(default=_ZERO)
    weight_dispute: Decimal = Field(default=_ZERO)
    # What Razorpay took: its fees before GST, and the GST on them.
    gateway_fees: Decimal = Field(default=_ZERO)
    gateway_gst: Decimal = Field(default=_ZERO)


class ChatMarketplaceFigures(BaseModel):
    """The saved Amazon or Flipkart file of the month."""

    model_config = ConfigDict(frozen=True)

    channel: str
    name: str
    sales_incl_gst: Decimal = Field(default=_ZERO)
    invoices_total: int = 0
    invoices_included: int = 0
    payout: Decimal | None = None


class ChatRefund(BaseModel):
    model_config = ConfigDict(frozen=True)

    order_id: str
    amount: Decimal
    marketplace: str = ""
    date_is_estimated: bool = False
    # The month the refund is counted in, set where refunds of several months are listed.
    period: str = ""


class ChatHeldCredit(BaseModel):
    """GST credit of one invoice that the GSTR-2B check does not count, and why."""

    model_config = ConfigDict(frozen=True)

    supplier_name: str
    invoice_no: str
    amount: Decimal
    # not_reported, amounts_differ, tax_kind_differs, too_late, waiting, error,
    # reverse_charge or other.
    reason: str = "other"


class ChatCreditFigures(BaseModel):
    """The GSTR-2B check of the month."""

    model_config = ConfigDict(frozen=True)

    claimable_from_suppliers: Decimal = Field(default=_ZERO)
    claimable_self_paid_imports: Decimal = Field(default=_ZERO)
    claimable_self_paid_india: Decimal = Field(default=_ZERO)
    held_total: Decimal = Field(default=_ZERO)
    held: tuple[ChatHeldCredit, ...] = ()
    not_allowed: Decimal = Field(default=_ZERO)
    not_in_books: Decimal = Field(default=_ZERO)


class ChatBill(BaseModel):
    model_config = ConfigDict(frozen=True)

    bill_id: str
    vendor_name: str
    invoice_no: str = ""
    invoice_date: date | None = None
    return_period: str = ""
    total_amount: Decimal = Field(default=_ZERO)
    taxable_value: Decimal = Field(default=_ZERO)
    gst: Decimal = Field(default=_ZERO)
    blocked_gst: Decimal = Field(default=_ZERO)
    blocked: bool = False
    reverse_charge: bool = False
    reverse_charge_gst: Decimal = Field(default=_ZERO)
    imported_service: bool = False
    currency: str = "INR"
    usd_amount: Decimal = Field(default=_ZERO)
    fx_rate: Decimal = Field(default=_ZERO)
    booked: bool = False
    waiting: bool = False
    # What Lemon sorted the bill into: stock, packaging, ads, courier, software, ...
    kind: str = "other"
    # What was bought, in the words of the bill.
    description: str = ""
    tax_code: str = ""  # the HSN or SAC printed on it
    is_credit_note: bool = False
    stopped: bool = False  # not only waiting: Lemon says not to book it as it is
    summary: str = ""
    tds_note: str = ""


class ChatTodo(BaseModel):
    """One open card of the To-Do page that is not a due date."""

    model_config = ConfigDict(frozen=True)

    title: str
    # Set for a saved bill that waits for the founder.
    bill_id: str = ""
    amount_label: str = ""
    reason: str = ""
    amount: Decimal | None = None
    code: str = ""
    order_ids: tuple[str, ...] = ()
    count: int = 0


class ChatTdsLine(BaseModel):
    model_config = ConfigDict(frozen=True)

    vendor_name: str
    amount: Decimal
    due_date: date | None = None


class ChatMonthSummary(BaseModel):
    """What is saved for one month. An amount is None when no such file is saved."""

    model_config = ConfigDict(frozen=True)

    period: str
    shopify_sales: Decimal | None = None
    marketplace_sales: Decimal | None = None
    marketplaces: tuple[str, ...] = ()
    has_bills: bool = False
    has_credit_file: bool = False
    # Worked out only for the months a question about them asks for.
    gst_on_sales: Decimal | None = None
    gst_to_pay: Decimal | None = None
    credit: Decimal | None = None


class ChatDueDate(BaseModel):
    """One filing or payment date, worked out from the filing day rules."""

    model_config = ConfigDict(frozen=True)

    # gstr1, gstr3b, gstr2b, tds or tds_return.
    form: str
    period: str
    due: date


class ChatMonthFacts(BaseModel):
    model_config = ConfigDict(frozen=True)

    brand_name: str
    today: date
    period: str = ""
    # One sentence when the month used is not the month the founder's words point to.
    month_note: str = ""
    # The month the founder named, "" when the question named none.
    named_period: str = ""
    state: SafeEndState = SafeEndState.NEEDS_REVIEW

    return_figures: ChatReturnFigures | None = None
    return_error: str = ""
    sales: ChatSalesFigures | None = None
    sales_gst_payable: Decimal | None = None
    marketplaces: tuple[ChatMarketplaceFigures, ...] = ()
    refunds: tuple[ChatRefund, ...] = ()
    # Refunds of every saved month, filled for a question about one order.
    order_refunds: tuple[ChatRefund, ...] = ()
    credit: ChatCreditFigures | None = None
    credit_file_unreadable: bool = False
    # Credit not counted in any saved month that no supplier reminder stands for.
    held_other: tuple[ChatHeldCredit, ...] = ()
    tds: tuple[ChatTdsLine, ...] = ()
    # Every month that has TDS saved.
    tds_months: tuple[str, ...] = ()
    # Filled for a question about a due date or a late fee.
    due_dates: tuple[ChatDueDate, ...] = ()

    # Saved bills of every month; each carries its own month.
    bills: tuple[ChatBill, ...] = ()
    # The To-Do page across all months. None when only a workspace is at hand.
    todo: tuple[ChatTodo, ...] | None = None
    next_due_title: str = ""
    next_due_date: date | None = None
    cod_by_month: tuple[ChatMonthAmount, ...] = ()
    # Saved months, newest first.
    months: tuple[ChatMonthSummary, ...] = ()
