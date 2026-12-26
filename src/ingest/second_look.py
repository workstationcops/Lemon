"""Does the page itself bear out what the AI read on a photo?

Amounts and GST numbers prove themselves: they must add up, and a GST number has a check digit. The
date, the bill number and the supplier's name prove nothing, so a wrong one used to pass. Here
each of them must also stand in the text that a second, unrelated reader saw on the same page
(see ``page_reader``). The total is looked up too, because a lost decimal point still adds up.

The second reader is not trusted to be right. It only says which details nobody has confirmed.

A date needs more than being on the page: a bill also prints due dates, order dates and older bills
that are not paid yet. Two AI readers can pick the same wrong one, so no AI settles that question.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any

from src.ingest.bill_layout import parse_printed_date

INVOICE_DATE = "invoice_date"
INVOICE_NO = "invoice_no"
VENDOR_NAME = "vendor_name"
TOTAL = "total_amount"
VENDOR_GSTIN = "vendor_gstin"

ZERO = Decimal("0.00")


@dataclass(frozen=True)
class Doubt:
    """A detail that the page does not bear out."""

    detail: str
    seen: str = ""  # what the page says instead, when that is clear
    # Another AI reading can clear up a digit that is hard to read. It cannot overrule a page that
    # clearly labels another date, or that prints this one as something else: the founder looks.
    is_for_founder: bool = False


@dataclass(frozen=True)
class SeenText:
    """One piece of text and where it stands on the page, in pixels."""

    text: str
    left: int
    top: int
    height: int


def page_lines(pieces: Sequence[SeenText]) -> list[str]:
    """The pieces joined into printed lines, each read from left to right."""
    lines: list[tuple[int, list[SeenText]]] = []
    for piece in sorted(pieces, key=lambda one: one.top + one.height // 2):
        middle = piece.top + piece.height // 2
        if lines and abs(lines[-1][0] - middle) * 2 < piece.height:
            lines[-1][1].append(piece)
        else:
            lines.append((middle, [piece]))
    return [" ".join(p.text for p in sorted(line, key=lambda one: one.left)) for _, line in lines]


# Characters that look alike in print. Two readers may differ on these without either being wrong
# about which bill it is, so they count as the same in names, but not in a bill number.
_LOOK_ALIKE = str.maketrans("OQDILZSGB", "000112568")


def _letters(text: str) -> str:
    """Letters and digits only, in any script: a name in Hindi has to be on the page as well."""
    return "".join(one for one in text.upper() if one.isalnum())


_MONTH = r"[A-Za-z]{3,9}"
_DATE_RE = re.compile(
    r"(?<![\d])(?=("
    r"\d{1,2}\s?(?P<sep>[-/.])\s?(?:\d{1,2}|" + _MONTH + r")\s?(?P=sep)\s?(?:\d{4}|\d{2})(?!\d)"
    r"|\d{1,2}(?:st|nd|rd|th)?[\s,]{0,2}" + _MONTH + r"\.?[\s,]{0,2}\d{4}(?!\d)"
    r"|\d{4}-\d{2}-\d{2}(?!\d)"
    r"))"
    r"|\b(?=(" + _MONTH + r"\.?\s?\d{1,2}(?:st|nd|rd|th)?,?\s\d{4}(?!\d)))"
)
# A date with one of these words before it is not the date of the bill.
_OTHER_DATE_RE = re.compile(
    r"\b(?:due|exp(?:iry|\.)?|valid|order|p\.?o\.?|delivery|dispatch|challan|e-?way|ack|period|from|to)\b"
    r"[^\d]{0,14}$",
    re.IGNORECASE,
)
# The words right before the date of the bill itself: first what can mean nothing else, then the
# plain "Date" that most bills use.
_NAMED_DATE_RE = re.compile(
    r"\b(?:inv(?:oice)?|bill|memo|doc(?:ument)?|note|voucher)\.?\s*(?:date|dt|dated)\b[\s.:\-]{0,4}$"
    r"|\bdate\s+of\s+issue\b[\s.:\-]{0,4}$",
    re.IGNORECASE,
)
_PLAIN_DATE_RE = re.compile(r"(?:date|\bdt|\bdated)[\s.:\-]{0,4}$", re.IGNORECASE)
# These dates have a label too, but it names another paper or another day.
_OTHER_PAPER_RE = re.compile(
    r"\b(?:original|against|ref(?:erence)?|payment|paid|receipt|print(?:ed)?|l\.?r|g\.?r|r\.?r|"
    r"ship(?:ped|ping|ment)?|transport|removal|supply|cheque|chq|mfg|booking|check-?(?:in|out)|"
    r"arrival|departure|statement|irn)\b[^:]{0,20}:?[^:]{0,24}$",
    re.IGNORECASE,
)


def _has_label(before: str) -> bool:
    labels = (_OTHER_DATE_RE, _OTHER_PAPER_RE, _NAMED_DATE_RE, _PLAIN_DATE_RE)
    return any(label.search(before) for label in labels)


@dataclass(frozen=True)
class _Dates:
    of_the_bill: set[date]
    is_labelled: bool
    all: set[date]


def _printed_dates(lines: Sequence[str]) -> _Dates:
    """The dates that can be the bill's own, by the clearest label on the page, and all of them."""
    named: set[date] = set()
    plain: set[date] = set()
    unnamed: set[date] = set()
    every: set[date] = set()
    above = ""
    for line in lines:
        dates = []
        for match in _DATE_RE.finditer(line):
            raw = re.sub(r"\s*([-/.])\s*", r"\1", match[1] or match[3])
            day, _ = parse_printed_date(raw)
            if day is not None:
                dates.append((day, line[: match.start()]))
        if dates and _PLAIN_DATE_RE.search(above) and not _has_label(dates[-1][1]):
            dates[-1] = (dates[-1][0], above)  # "Invoice No.  Dated" stands above its values
        above = "" if dates else line
        for day, before in dates:
            every.add(day)
            if _OTHER_DATE_RE.search(before):
                continue
            unnamed.add(day)
            if _OTHER_PAPER_RE.search(before):
                continue
            if _NAMED_DATE_RE.search(before):
                named.add(day)
            elif _PLAIN_DATE_RE.search(before):
                plain.add(day)
    return _Dates(named or plain or unnamed, bool(named or plain), every)


def _has_name(name: str, lines: Sequence[str]) -> bool:
    """True when the name stands on one line, or runs on to the next one."""
    wanted = _letters(name).translate(_LOOK_ALIKE)
    if not wanted:
        return not name.strip()  # Lemon already asks for a missing name
    joined = (" ".join(lines[number : number + 2]) for number in range(len(lines)))
    return any(wanted in _letters(line).translate(_LOOK_ALIKE) for line in joined)


# A number with one of these words right before it belongs to another paper or is a phone number.
_OTHER_NUMBER_RE = re.compile(
    r"\b(?:order|p\.?\s?o|ch(?:a?ln|all?an)|delivery\s+note|e-?way\s*bill|ack|"
    r"ph(?:one)?|tel(?:ephone)?|mob(?:ile)?|batch|hsn|a/?c)\b\.?\s*(?:no|number|num)?[\s.:#\-]*$",
    re.IGNORECASE,
)


def _bill_number_doubt(number: str, lines: Sequence[str]) -> Doubt | None:
    """The whole number has to be on the page: not a part of a longer one, nor another paper's."""
    wanted = _letters(number)
    if not wanted:  # Lemon already asks for a missing number
        return Doubt(INVOICE_NO) if number.strip() else None
    # "T12" is easily found inside other words, so a short number has to stand alone. A long one
    # may touch its label ("No1001"), but never another digit.
    edge = "[A-Z0-9]" if len(wanted) < 5 else r"\d"
    start = rf"(?<!{edge})" if len(wanted) < 5 or wanted[0].isdigit() else ""
    end = rf"(?!{edge})" if len(wanted) < 5 or wanted[-1].isdigit() else ""
    pattern = re.compile(start + "[^A-Z0-9]{0,3}".join(wanted) + end)
    before = [line[: m.start()] for line in lines for m in pattern.finditer(line.upper())]
    if any(not _OTHER_NUMBER_RE.search(words) for words in before):
        return None
    return Doubt(INVOICE_NO, is_for_founder=bool(before))


_NUMBER_RE = re.compile(r"\d[\d,]*(?:\.\d{1,2})?(?!\d)")


def _has_amount(amount: Decimal, lines: Sequence[str]) -> bool:
    printed = [raw for line in lines for raw in _NUMBER_RE.findall(line)]
    same = [raw for raw in printed if Decimal(raw.replace(",", "")) == amount]
    if any("." in raw for raw in same):
        return True
    # "432100" on a page whose amounts all have paise is 4321.00 with its point lost.
    with_paise = sum(1 for raw in printed if re.search(r"\.\d\d$", raw))
    return bool(same) and not (amount % 100 == ZERO and with_paise >= 3)


def is_on_page(detail: str, value: Any, lines: Sequence[str]) -> bool:
    """True when the page shows this value as the date, the number, the total or the GST number."""
    if detail == INVOICE_DATE:
        return value in _printed_dates(lines).of_the_bill
    if detail == INVOICE_NO:
        return _bill_number_doubt(value, lines) is None
    if detail == TOTAL:
        return _has_amount(value, lines)
    return any(value in _letters(line) for line in lines)


def doubts(
    lines: Sequence[str],
    *,
    vendor_name: str,
    invoice_no: str,
    invoice_date: date | None,
    total: Decimal,
) -> tuple[Doubt, ...]:
    """The details that the page does not bear out, in the order to ask them."""
    found: list[Doubt] = []
    if invoice_date is not None:
        printed = _printed_dates(lines)
        # Two dates with an equally clear label, such as two bills on one photo, prove neither.
        if printed.of_the_bill != {invoice_date}:
            only = next(iter(printed.of_the_bill)) if len(printed.of_the_bill) == 1 else None
            found.append(
                Doubt(
                    INVOICE_DATE,
                    seen=f"{only:%d-%m-%Y}" if only else "",
                    is_for_founder=printed.is_labelled or invoice_date in printed.all,
                )
            )
    number = _bill_number_doubt(invoice_no, lines)
    if number is not None:
        found.append(number)
    if not _has_name(vendor_name, lines):
        found.append(Doubt(VENDOR_NAME))
    if total > ZERO and not _has_amount(total, lines):
        found.append(Doubt(TOTAL))
    return tuple(found)
