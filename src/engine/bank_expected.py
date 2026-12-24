"""Which bank lines Lemon expects, built from the saved payouts and bills.

Pure deterministic Python + Decimal: no database, no AI, no HTTP, no floats.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable, Sequence
from datetime import date
from decimal import Decimal

from src.engine.gst import _is_safe_decimal, _q
from src.schema import (
    MAX_SAFE_MONEY,
    ExpectedBankFlow,
    MarketplacePayout,
    PurchaseBillResult,
    RazorpaySettlement,
    SafeEndState,
    ShiprocketShipment,
    StoredPurchaseBill,
)

ZERO = Decimal("0.00")
MAX_FLOWS = 2000  # the limit of BankReconRequest.expected_flows
MAX_FLOW_ID = 64
PAYOUT_DAYS_BEFORE = 10  # a payout sent just before the statement can land inside it
PAYOUT_SETTLING_DAYS = 3  # a newer payout may not have reached the bank yet
BILL_DAYS_BEFORE = 365
BILL_DAYS_AFTER = 30  # paid in advance of the bill date
RUPEE_TOLERANCE = Decimal("1.00")
_MARKETPLACES = {"amazon_in": ("Amazon", "AMAZON"), "flipkart": ("Flipkart", "FLIPKART")}
_BANK_REFERENCE_RE = re.compile(r"(?=[A-Z]*[0-9])[A-Z0-9]{8,}")


def _usable(amount: Decimal) -> bool:
    return _is_safe_decimal(amount, MAX_SAFE_MONEY) and amount > ZERO


def _total_is_in_rupees(result: PurchaseBillResult) -> bool:
    """A foreign bill counts only when its total is the rupee value of the foreign amount."""
    if result.currency.strip().upper() == "INR":
        return True
    if not (_usable(result.usd_amount) and _usable(result.fx_rate)):
        return False
    return abs(result.total_amount - _q(result.usd_amount * result.fx_rate)) <= RUPEE_TOLERANCE


def _flow_id(prefix: str, key: str, used: set[str]) -> str:
    """A unique id of at most 64 characters that stays the same from one upload to the next."""
    text = f"{prefix}:{key}"
    flow_id = text
    attempt = 1
    while len(flow_id) > MAX_FLOW_ID or flow_id in used:
        digest = hashlib.sha256(f"{attempt}:{text}".encode("utf-8", "surrogatepass")).hexdigest()
        flow_id = f"{text[: MAX_FLOW_ID - 17]}~{digest[:16]}"
        attempt += 1
    used.add(flow_id)
    return flow_id


def _payout_groups(
    entries: Iterable[tuple[str, Decimal, date | None]],
) -> dict[str, tuple[Decimal, date | None]]:
    """Add up the rows of each transfer: reference -> (amount, latest date)."""
    totals: dict[str, Decimal] = {}
    latest: dict[str, date] = {}
    for reference, amount, on in entries:
        key = reference.strip().upper()
        if not key:
            continue
        totals[key] = totals.get(key, ZERO) + amount
        if on is not None and (key not in latest or on > latest[key]):
            latest[key] = on
    return {key: (total, latest.get(key)) for key, total in totals.items()}


def _newest_first(flow: ExpectedBankFlow) -> tuple[int, str]:
    on = flow.expected_date
    return (-on.toordinal() if on is not None else 0, flow.flow_id)


def expected_bank_flows(
    *,
    first_day: date,
    last_day: date,
    settlements: Sequence[RazorpaySettlement] = (),
    shipments: Sequence[ShiprocketShipment] = (),
    marketplace_payouts: Sequence[MarketplacePayout] = (),
    bills: Sequence[StoredPurchaseBill] = (),
) -> tuple[ExpectedBankFlow, ...]:
    """Payouts and bill payments that a statement from first_day to last_day may show."""
    used: set[str] = set()
    payouts: list[ExpectedBankFlow] = []

    def add_payout(
        *,
        prefix: str,
        kind: str,
        party: str,
        keywords: tuple[str, ...],
        reference: str,
        utr: str,
        amount: Decimal,
        on: date | None,
    ) -> None:
        if on is None or not _usable(amount):
            return
        if on > last_day or (first_day - on).days > PAYOUT_DAYS_BEFORE:
            return
        payouts.append(
            ExpectedBankFlow(
                flow_id=_flow_id(prefix, reference, used),
                flow_kind=kind,
                direction="credit",
                utr=utr,
                reference=reference,
                party_name=party,
                party_keywords=keywords,
                expected_amount=amount,
                expected_date=on,
                must_appear=on >= first_day and (last_day - on).days >= PAYOUT_SETTLING_DAYS,
            )
        )

    razorpay = _payout_groups(
        (row.settlement_utr, row.net_credit, row.settlement_date) for row in settlements
    )
    for utr, (amount, on) in razorpay.items():
        add_payout(
            prefix="razorpay", kind="razorpay_payout", party="Razorpay",
            keywords=("RAZORPAY",), reference=utr, utr=utr, amount=amount, on=on,
        )
    cod = _payout_groups(
        (row.remittance_utr, row.cod_remitted_amount, row.remittance_date) for row in shipments
    )
    for utr, (amount, on) in cod.items():
        # Bigfoot Retail Solutions is Shiprocket's company name on bank lines.
        add_payout(
            prefix="cod", kind="cod_remittance", party="Shiprocket COD",
            keywords=("SHIPROCKET", "BIGFOOT"), reference=utr, utr=utr, amount=amount, on=on,
        )
    for payout in marketplace_payouts:
        reference = payout.reference.strip()
        party, keyword = _MARKETPLACES.get(payout.channel, (payout.channel, ""))
        bank_like = _BANK_REFERENCE_RE.fullmatch(reference.upper()) is not None
        add_payout(
            prefix=payout.channel, kind="marketplace_payout", party=party,
            keywords=(keyword,) if keyword else (), reference=reference,
            utr=reference.upper() if bank_like else "", amount=payout.amount, on=payout.paid_on,
        )

    payments: list[ExpectedBankFlow] = []
    for bill in bills:
        result = bill.result
        on = result.invoice_date
        if (
            result.safe_end_state == SafeEndState.HARD_INTEGRITY_BLOCK
            or not _usable(result.total_amount)
            or not _total_is_in_rupees(result)
            or (on is not None and not -BILL_DAYS_BEFORE <= (on - last_day).days <= BILL_DAYS_AFTER)
        ):
            continue
        bill_cur = (result.currency or "INR").strip().upper() or "INR"
        payments.append(
            ExpectedBankFlow(
                flow_id=_flow_id("bill", bill.bill_id, used),
                flow_kind="vendor_bill",
                direction="debit",
                reference=result.invoice_no.strip(),
                party_name=result.vendor_name.strip(),
                expected_amount=result.total_amount,
                expected_date=on,
                currency=bill_cur,
                foreign_amount=_q(result.usd_amount) if bill_cur != "INR" else ZERO,
                must_appear=False,
            )
        )

    ordered = [*sorted(payouts, key=_newest_first), *sorted(payments, key=_newest_first)]
    return tuple(ordered[:MAX_FLOWS])
