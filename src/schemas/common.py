"""Core Pydantic v2 schemas: common constants, helpers, and foundational enums for Lemon D2C OS schemas.

All monetary values, tax rates, and quantities use exact Decimal precision.
Floats are strictly forbidden in this module.
"""

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from enum import Enum

__all__ = [
    "IST_TIMEZONE",
    "default_today_ist",
    "default_return_period",
    "MAX_SAFE_MONEY",
    "MAX_SAFE_QTY",
    "MIN_SAFE_QTY",
    "SafeEndState",
    "TriageBucket",
    "TaxSupplyType",
    "EntityType",
    "PaymentMode",
    "ShipmentStatus",
]


IST_TIMEZONE = timezone(timedelta(hours=5, minutes=30))


def default_today_ist() -> date:
    """Return today's calendar date in India Standard Time (UTC+05:30)."""
    return datetime.now(IST_TIMEZONE).date()


def default_return_period(ref_date: date | None = None) -> str:
    """Return active MMYYYY GST return period for today (IST) or ref_date."""
    target = ref_date or default_today_ist()
    return f"{target.month:02d}{target.year:04d}"


MAX_SAFE_MONEY = Decimal("1000000000000.00")


MAX_SAFE_QTY = Decimal("1000000000")


MIN_SAFE_QTY = Decimal("0.0001")


class SafeEndState(str, Enum):
    """Every workflow and evaluation case must terminate in one of three safe end-states."""

    AUTO_VERIFIED = "auto_verified"
    HARD_INTEGRITY_BLOCK = "hard_integrity_block"
    NEEDS_REVIEW = "needs_review"


class TriageBucket(str, Enum):
    """Priority order for resolving failures: A -> B -> C."""

    A = "A"  # Deterministic / runtime / routing / crash bug
    B = "B"  # Extraction / rule / integration miss
    C = "C"  # Genuine source discrepancy requiring CA or founder review


class TaxSupplyType(str, Enum):
    INTRA_STATE = "intra_state"
    INTER_STATE = "inter_state"


class EntityType(str, Enum):
    PROPRIETORSHIP = "proprietorship"
    PARTNERSHIP = "partnership"
    LLP = "llp"
    PRIVATE_LIMITED = "private_limited"
    OPC = "opc"


class PaymentMode(str, Enum):
    PREPAID = "prepaid"
    COD = "cod"
    PARTIAL_COD = "partial_cod"


class ShipmentStatus(str, Enum):
    DISPATCHED = "dispatched"
    IN_TRANSIT = "in_transit"
    DELIVERED = "delivered"
    RTO_IN_TRANSIT = "rto_in_transit"
    RTO_DELIVERED = "rto_delivered"
    CANCELLED = "cancelled"
    LOST = "lost"
