"""Pydantic v2 schemas for the interactive 5-Step Monthly Close Bar & Visual Cash Dashboard.

All monetary values use exact Decimal precision. Floats are strictly forbidden.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from src.schemas.common import SafeEndState

__all__ = [
    "MonthlyCloseStep",
    "MonthlyCloseBarState",
    "MonthlyCashMetricPoint",
    "MonthlyDashboardResponse",
]


class MonthlyCloseStep(BaseModel):
    model_config = ConfigDict(frozen=True)

    step_index: int
    step_number: int
    key: Literal["bills", "sales", "bank", "portal_match", "ready_for_ca"]
    label: str
    status: Literal["done", "warning", "pending", "error"]
    detail: str
    action_target: Literal[
        "money_bills",
        "todo",
        "setup_banking",
        "setup_marketplaces",
        "filing_step2",
        "filing_step3",
        "setup_ca",
    ]
    count_pending: int = 0


class MonthlyCloseBarState(BaseModel):
    model_config = ConfigDict(frozen=True)

    return_period: str
    period_label: str
    active_step_index: int = 0
    completed_steps: int = 0
    total_steps: int = 5
    percent_complete: int = 0
    ready_for_ca: bool = False
    summary_text: str = ""
    steps: tuple[MonthlyCloseStep, ...] = ()


class MonthlyCashMetricPoint(BaseModel):
    model_config = ConfigDict(frozen=True)

    return_period: str
    period_label: str
    short_label: str
    cash_received_inr: Decimal = Field(default=Decimal("0.00"))
    stuck_cod_inr: Decimal = Field(default=Decimal("0.00"))
    cash_gst_due_inr: Decimal = Field(default=Decimal("0.00"))
    credit_left_inr: Decimal = Field(default=Decimal("0.00"))
    # Credit of the month's bills that the GSTR-2B check does not count yet.
    credit_at_risk_inr: Decimal = Field(default=Decimal("0.00"))
    # The part of it that waits for a supplier to report the bill.
    credit_with_suppliers_inr: Decimal = Field(default=Decimal("0.00"))
    # GST to pay yourself on bills that still wait for a yes. It is not in cash_gst_due_inr.
    cash_gst_waiting_inr: Decimal = Field(default=Decimal("0.00"))
    safe_end_state: SafeEndState = SafeEndState.NEEDS_REVIEW
    has_sales_data: bool = False
    has_bank_recon: bool = False
    has_gstr2b: bool = False


class MonthlyDashboardResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    company_id: str
    brand_name: str
    active_return_period: str
    active_period_label: str
    available_periods: tuple[str, ...] = ()
    close_bar: MonthlyCloseBarState
    current_metrics: MonthlyCashMetricPoint
    monthly_series: tuple[MonthlyCashMetricPoint, ...] = ()
    # When GSTR-3B of the active month is due; empty without a GST number.
    gst_due_date: date | None = None
    gst_days_left: int | None = None
