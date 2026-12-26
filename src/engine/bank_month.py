"""What a month's bank statements say together: what matched, what is wrong, what is left to sort.

Pure deterministic engine: no AI or HTTP imports and no floats.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from src.schemas import SafeEndState
from src.schemas.banking import BankMatchLine, BankMatchStatus, BankReconRunRecord


@dataclass(frozen=True)
class MonthBankStatus:
    has_statement: bool = False
    totals_agree: bool = True
    lines_read: int = 0
    lines_matched: int = 0
    wrong_amount_count: int = 0
    missing_payout_count: int = 0
    lines_to_sort: tuple[BankMatchLine, ...] = ()
    """Lines with nothing to match them to, such as salary or rent. The CA places these."""


def _line_key(line: BankMatchLine) -> tuple[object, ...]:
    return (line.txn_date, line.utr, line.narration, line.debit, line.credit, line.balance)


def read_month_bank_status(runs: Sequence[BankReconRunRecord]) -> MonthBankStatus:
    """Combine the month's saved checks, newest first.

    A brand can have more than one account, and can upload the same statement again. A line
    therefore counts once, as its newest check saw it. A payout is missing only when no
    statement of the month has it.
    """
    results = [run.result for run in runs if run.result is not None]
    if not runs:
        return MonthBankStatus()
    if not results:
        return MonthBankStatus(
            has_statement=True,
            totals_agree=runs[0].books_balanced,
            lines_read=runs[0].rows_processed,
            lines_matched=runs[0].matched_count,
        )
    lines: dict[tuple[object, ...], BankMatchLine] = {}
    for result in results:
        for line in result.lines:
            lines.setdefault(_line_key(line), line)
    wrong = {BankMatchStatus.UTR_AMOUNT_MISMATCH}
    to_sort = tuple(
        sorted(
            (ln for ln in lines.values() if ln.status == BankMatchStatus.UNMATCHED_SUSPENSE),
            key=lambda ln: ln.txn_date,
        )
    )
    wrong_count = sum(1 for ln in lines.values() if ln.status in wrong)
    missing = set.intersection(
        *({flow.flow_id for flow in result.missing_flows} for result in results)
    )
    newest = results[0]
    return MonthBankStatus(
        has_statement=True,
        totals_agree=newest.books_balanced
        and newest.safe_end_state != SafeEndState.HARD_INTEGRITY_BLOCK,
        lines_read=len(lines),
        lines_matched=len(lines) - len(to_sort) - wrong_count,
        wrong_amount_count=wrong_count,
        missing_payout_count=len(missing),
        lines_to_sort=to_sort,
    )
