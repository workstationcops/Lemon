"""Choose which expected payment each bank line is, looking at all the lines at once.

Pure deterministic Python + Decimal. Three passes, strongest evidence first: the bank's
reference number, the flow's own reference with an exact amount, then the payer's or
supplier's name with an exact amount and a fitting date. Each line and each flow is used
at most once, and a line that fits two different parties is left for the founder.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Literal

from src.engine.gst import _q
from src.schema import BankStatementRow, ExpectedBankFlow

ZERO = Decimal("0.00")
MIN_REFERENCE_IN_TEXT = 8  # a shorter bank reference must be the line's own reference
MIN_BILL_NUMBER = 4  # "12" or "INVOICE" alone says nothing about who was paid
PAYOUT_WINDOW = (-1, 7)  # days from the payout date to the bank line
BILL_WINDOW = (-30, 365)  # days from the bill date to the bank line
FX_DEBIT_MIN_RATIO = Decimal("0.97")  # up to 3% FX gain vs booked Rule 34(2) INR
FX_DEBIT_MAX_RATIO = Decimal("1.07")  # up to 7% FX loss / card forex markup
_NAME_FILLERS = frozenset(
    {"THE", "PVT", "PRIVATE", "LTD", "LIMITED", "LLP", "CO", "COMPANY", "INDIA", "AND"}
)
_M_S_RE = re.compile(r"(?<![A-Z0-9])M\s*/\s*S(?![A-Z0-9])")
_WORD_RE = re.compile(r"[A-Z0-9]+")


@dataclass(frozen=True)
class FlowMatch:
    flow: ExpectedBankFlow
    amount_exact: bool
    how: Literal["reference", "name", "fx_band"]
    fx_variance: Decimal = ZERO


@dataclass(frozen=True)
class _Line:
    index: int
    direction: str
    amount: Decimal
    on: date
    utr: str
    text: str
    words: frozenset[str]
    name_words: tuple[str, ...]


def _utr_key(value: str) -> str:
    """Bank references compare without case, spaces and leading zeros."""
    return "".join(value.split()).upper().lstrip("0")


def _squash(value: str) -> str:
    return " ".join(value.split()).upper()


def _stands_alone(needle: str, text: str, *, zeros: bool = False) -> bool:
    if needle not in text:
        return False
    padding = "0*" if zeros else ""
    return re.search(rf"(?<![A-Z0-9]){padding}{re.escape(needle)}(?![A-Z0-9])", text) is not None


def _name_words(value: str) -> tuple[str, ...]:
    words = _WORD_RE.findall(_M_S_RE.sub(" ", value.upper()))
    return tuple(word for word in words if word not in _NAME_FILLERS)


def _reference_text(flow: ExpectedBankFlow) -> str:
    """The flow's reference, if it is distinctive enough to look for in a narration."""
    reference = _squash(flow.reference)
    if flow.flow_kind == "vendor_bill":
        characters = "".join(_WORD_RE.findall(reference))
        if len(characters) < MIN_BILL_NUMBER or not any(c.isdigit() for c in characters):
            return ""
    return reference


@dataclass(frozen=True)
class _Expected:
    """One flow with its comparable texts worked out once, not once for every bank line."""

    flow: ExpectedBankFlow
    amount: Decimal
    utr: str
    reference: str
    party: str
    keywords: tuple[str, ...]
    supplier: tuple[str, ...]  # first two words of the supplier's name, bills only

    @property
    def is_bill(self) -> bool:
        return self.flow.flow_kind == "vendor_bill"

    @property
    def is_foreign_bill(self) -> bool:
        cur = (self.flow.currency or "INR").strip().upper()
        return self.is_bill and cur not in {"", "INR"} and self.amount > ZERO


def _prepare(flow: ExpectedBankFlow) -> _Expected:
    bill = flow.flow_kind == "vendor_bill"
    words = _name_words(flow.party_name) if bill else ()
    if bill and not flow.party_keywords:
        party = "".join(words) or flow.flow_id
    else:
        party = flow.party_name.upper()
    return _Expected(
        flow=flow,
        amount=_q(flow.expected_amount),
        utr=_utr_key(flow.utr),
        reference=_reference_text(flow),
        party=party,
        keywords=tuple(word.upper() for word in flow.party_keywords),
        supplier=words[:2],
    )


def _supplier_named(names: tuple[str, ...], words: tuple[str, ...]) -> bool:
    """True when the line carries the supplier's first two words; banks cut the second."""
    if len("".join(names)) < 5:
        return False
    if len(names) == 1:
        return names[0] in words
    first, second = names
    if first + second in words:
        return True
    return any(
        word == first and (after == second or (len(after) >= 3 and second.startswith(after)))
        for word, after in zip(words, words[1:], strict=False)
    )


def _named(expected: _Expected, line: _Line) -> bool:
    if expected.keywords:
        return any(word in line.words for word in expected.keywords)
    return expected.is_bill and _supplier_named(expected.supplier, line.name_words)


def _date_fits(expected: _Expected, line: _Line) -> bool:
    on = expected.flow.expected_date
    if on is None:
        return False
    earliest, latest = BILL_WINDOW if expected.is_bill else PAYOUT_WINDOW
    return earliest <= (line.on - on).days <= latest


def _distance(expected: _Expected, line: _Line) -> tuple[int, date]:
    """Nearest date first; of two equally near, the earlier one."""
    on = expected.flow.expected_date
    if on is None:
        return (date.max - date.min).days, date.max
    return abs((line.on - on).days), on


def _lines(rows: Sequence[BankStatementRow]) -> list[_Line]:
    lines: list[_Line] = []
    for index, row in enumerate(rows):
        money_in = _q(row.credit)
        text = _squash(row.narration)
        lines.append(
            _Line(
                index=index,
                direction="credit" if money_in > ZERO else "debit",
                amount=money_in if money_in > ZERO else _q(row.debit),
                on=row.txn_date,
                utr=_utr_key(row.utr),
                text=text,
                words=frozenset(_WORD_RE.findall(text)),
                name_words=_name_words(text),
            )
        )
    return lines


class _Assignment:
    """The matches so far. A taken flow or line is never offered again."""

    def __init__(self) -> None:
        self.matches: dict[int, FlowMatch] = {}
        self.used: set[str] = set()

    def open(self, line: _Line, flows: Sequence[_Expected]) -> list[_Expected]:
        if line.index in self.matches:
            return []
        return [item for item in flows if item.flow.flow_id not in self.used]

    def take(
        self,
        line: _Line,
        expected: _Expected,
        how: Literal["reference", "name", "fx_band"],
        *,
        fx_variance: Decimal = ZERO,
    ) -> None:
        self.matches[line.index] = FlowMatch(
            expected.flow, expected.amount == line.amount, how, fx_variance=fx_variance
        )
        self.used.add(expected.flow.flow_id)


_ByAmount = dict[tuple[str, Decimal], list[_Expected]]


def _by_bank_reference(lines: list[_Line], flows: list[_Expected], done: _Assignment) -> None:
    own: dict[tuple[str, str], list[_Expected]] = {}
    long_ones: list[_Expected] = []
    for item in flows:
        if not item.utr:
            continue
        own.setdefault((item.flow.direction, item.utr), []).append(item)
        if len(item.utr) >= MIN_REFERENCE_IN_TEXT:
            long_ones.append(item)
    same = [own.get((line.direction, line.utr), []) for line in lines]
    inside = [
        [
            item
            for item in long_ones
            if item.flow.direction == line.direction
            and _stands_alone(item.utr, line.text, zeros=True)
        ]
        for line in lines
    ]
    # Lines with the right amount choose first, so a part payment cannot take their flow.
    for exact_only in (True, False):
        for found in (same, inside):
            for line, candidates in zip(lines, found, strict=True):
                for item in done.open(line, candidates):
                    if not exact_only or item.amount == line.amount:
                        done.take(line, item, "reference")
                        break


def _by_flow_reference(lines: list[_Line], by_amount: _ByAmount, done: _Assignment) -> None:
    for line in lines:
        candidates: list[_Expected] = []
        for item in done.open(line, by_amount.get((line.direction, line.amount), [])):
            # Two different bank references mean two different transfers. Bills have none.
            other_transfer = (
                not item.is_bill and item.utr and line.utr and item.utr != line.utr
            )
            if item.reference and not other_transfer and _stands_alone(item.reference, line.text):
                candidates.append(item)
        if len({item.party for item in candidates}) > 1:
            candidates = [item for item in candidates if _named(item, line)]
        if len({item.party for item in candidates}) == 1:
            done.take(line, min(candidates, key=lambda item: _distance(item, line)), "reference")


def _by_name(lines: list[_Line], by_amount: _ByAmount, done: _Assignment) -> None:
    pairs: list[tuple[tuple[int, date], int, int, _Expected]] = []
    for line in lines:
        candidates = [
            item
            for item in done.open(line, by_amount.get((line.direction, line.amount), []))
            if _named(item, line) and _date_fits(item, line)
        ]
        if len({item.party for item in candidates}) == 1:
            pairs.extend(
                (_distance(item, line), line.index, order, item)
                for order, item in enumerate(candidates)
            )
    # Closest dates first, so one line does not take the payment that fits another better.
    for _, index, _, item in sorted(pairs, key=lambda pair: pair[:3]):
        if done.open(lines[index], [item]):
            done.take(lines[index], item, "name")


def _by_foreign_bill_band(
    lines: list[_Line], flows: list[_Expected], done: _Assignment
) -> None:
    """Match foreign-currency bills within a bank/card forex spread band (-3% to +7%)."""
    foreign_bills = [item for item in flows if item.is_foreign_bill]
    if not foreign_bills:
        return
    pairs: list[tuple[int, tuple[int, date], Decimal, int, int, _Expected]] = []
    for line in lines:
        if line.direction != "debit" or line.index in done.matches:
            continue
        open_bills = done.open(line, foreign_bills)
        if not open_bills:
            continue
        matched_line: list[tuple[int, _Expected]] = []
        for item in open_bills:
            min_amt = _q(item.amount * FX_DEBIT_MIN_RATIO)
            max_amt = _q(item.amount * FX_DEBIT_MAX_RATIO)
            if not (min_amt <= line.amount <= max_amt):
                continue
            if item.reference and _stands_alone(item.reference, line.text):
                matched_line.append((0, item))
            elif _named(item, line) and _date_fits(item, line):
                matched_line.append((1, item))
        if not matched_line:
            continue
        # Fail closed when one debit line fits two distinct suppliers.
        if len({item.party for _, item in matched_line}) > 1:
            matched_line = [(prio, item) for prio, item in matched_line if _named(item, line)]
        if len({item.party for _, item in matched_line}) != 1:
            continue
        for order, (prio, item) in enumerate(matched_line):
            pairs.append(
                (prio, _distance(item, line), abs(line.amount - item.amount), line.index, order, item)
            )
    for _, _, _, index, _, item in sorted(pairs, key=lambda pair: pair[:5]):
        line = lines[index]
        if done.open(line, [item]):
            done.take(line, item, "fx_band", fx_variance=_q(line.amount - item.amount))


def assign_flows(
    rows: Sequence[BankStatementRow], flows: Sequence[ExpectedBankFlow]
) -> dict[int, FlowMatch]:
    """Return {row position: match} for every line Lemon can place."""
    lines = _lines(rows)
    prepared = [_prepare(flow) for flow in flows]
    by_amount: _ByAmount = {}
    for item in prepared:
        by_amount.setdefault((item.flow.direction, item.amount), []).append(item)
    done = _Assignment()
    _by_bank_reference(lines, prepared, done)
    _by_flow_reference(lines, by_amount, done)
    _by_name(lines, by_amount, done)
    _by_foreign_bill_band(lines, prepared, done)
    return done.matches
