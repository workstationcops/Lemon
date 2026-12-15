"""Strict Decimal double-entry ledger enforcing Dr == Cr on every voucher."""

from collections import defaultdict
from datetime import date
from decimal import Decimal

from src.schema import Posting, Voucher

ZERO = Decimal("0.00")


class UnbalancedVoucherError(ValueError):
    """Raised when a voucher fails the Dr == Cr invariant."""


class Ledger:
    """Exact Decimal double-entry ledger."""

    def __init__(self) -> None:
        self.balances_map: dict[str, Decimal] = defaultdict(lambda: ZERO)
        self.vouchers: list[Voucher] = []

    def post(self, voucher: Voucher) -> None:
        if not voucher.lines:
            raise UnbalancedVoucherError("Voucher must contain at least one posting line.")
        net_delta = sum((line.dr - line.cr for line in voucher.lines), ZERO)
        if net_delta != ZERO:
            raise UnbalancedVoucherError(
                f"Unbalanced voucher '{voucher.purpose}': Dr - Cr = {net_delta}"
            )
        for line in voucher.lines:
            if line.dr < ZERO or line.cr < ZERO:
                raise UnbalancedVoucherError("Negative debit or credit is not permitted.")
            self.balances_map[line.account] += line.dr - line.cr
        self.vouchers.append(voucher)

    def journal(self, posting_date: date, purpose: str, **amounts: Decimal) -> Voucher:
        lines = tuple(
            Posting(
                account=account,
                dr=val if val > ZERO else ZERO,
                cr=-val if val < ZERO else ZERO,
            )
            for account, val in amounts.items()
            if val != ZERO
        )
        voucher = Voucher(posting_date=posting_date, purpose=purpose, lines=lines)
        self.post(voucher)
        return voucher

    def trial_balance(self) -> tuple[Posting, ...]:
        return tuple(
            Posting(
                account=account,
                dr=val if val > ZERO else ZERO,
                cr=-val if val < ZERO else ZERO,
            )
            for account, val in sorted(self.balances_map.items())
            if val != ZERO
        )
