"""Read a digital PDF bill by where its words stand on the page. Free, and without any AI.

Invoice software prints in columns: the seller's name can share a line with "Dated", and the date
stands below its label. So the words are first joined into cells, and each label looks for its
value beside or below it. A reading is only ``proven`` when nothing is missing, the amounts add
up to the paisa and the GST fits a rate printed on the page. An unproven one is never trusted.
"""

from __future__ import annotations

import io
import re
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime
from decimal import Decimal
from itertools import islice
from typing import Any

import pdfplumber

from src.ingest.document_screen import _normalize_brand_stem as brand_stem
from src.schemas.bills import STANDARD_GST_SLABS_PCT, is_credit_note_title

ZERO = Decimal("0.00")
PAISA = Decimal("0.01")
A_FEW_PAISE = Decimal("0.10")
HALF_A_RUPEE = Decimal("0.50")
MAX_PAGES = 10
FIRST_GST_DAY = date(2017, 7, 1)
LAST_DAY = date(2100, 12, 31)


@dataclass(frozen=True)
class Cell:
    """Words that stand together."""

    text: str
    x0: float
    x1: float
    row: int
    size: float


Row = list[Cell]


@dataclass(frozen=True)
class Amount:
    value: Decimal
    currency: str  # "" when no sign is printed


@dataclass(frozen=True)
class Priced:
    """An amount, the words before it on its line, and how many amounts follow those words."""

    label: str
    amount: Amount
    place: int  # 0 for the first amount after the label
    of: int
    before: str  # everything before it on the line
    row: int


@dataclass(frozen=True)
class PrintedBill:
    vendor_name: str = ""
    vendor_gstin: str = ""
    invoice_no: str = ""
    invoice_date: date | None = None
    hsn_or_sac: str = ""
    description: str = ""
    currency: str = "INR"
    foreign_amount: Decimal = ZERO
    taxable: Decimal = ZERO
    cgst: Decimal = ZERO
    sgst: Decimal = ZERO
    igst: Decimal = ZERO
    round_off: Decimal = ZERO
    total: Decimal = ZERO
    is_credit_note: bool = False
    against: str = ""
    rates_proven: bool = False  # the GST of every printed rate fits its part of the value
    buyer_is_us: bool = False
    other_buyer: str = ""  # the GST number of another company that is billed, when this one is not
    reverse_charge: bool | None = None  # what the page says about it, when it says anything
    doubts: tuple[str, ...] = field(default_factory=tuple)

    @property
    def proven(self) -> bool:
        return not self.doubts


# --- words to cells ------------------------------------------------------------------------------


def without_dot_leaders(page: Any) -> Any:
    """The page without the rows of dots between a label and its value.

    Some bills print the dots across the whole line and the words on top of them. The words then
    come out as ".In..v.o..ic..e". Three dots in a row are kept: people type those.
    """
    lines: dict[int, list[dict[str, Any]]] = {}
    for char in page.chars:
        if char["text"] == ".":
            lines.setdefault(round(char["bottom"]), []).append(char)
    leaders: set[int] = set()
    for dots in lines.values():
        run: list[dict[str, Any]] = []
        for dot in [*sorted(dots, key=lambda one: one["x0"]), None]:
            if run and (dot is None or dot["x0"] - run[-1]["x0"] > run[-1]["size"] * 6 / 10):
                if len(run) > 4:
                    leaders.update(id(one) for one in run)
                run = []
            if dot is not None:
                run.append(dot)
    return page.filter(lambda one: id(one) not in leaders) if leaders else page


def pdf_rows(pdf_bytes: bytes) -> list[Row]:
    """The cells of every line, from top to bottom. Empty for a scan or a damaged file."""
    rows: list[Row] = []
    try:
        with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
            for page in pdf.pages[:MAX_PAGES]:
                rows += page_rows(page, start=len(rows))
    except Exception:  # a broken PDF can fail anywhere inside the library; the caller has its text
        return []
    return rows


def page_rows(page: Any, *, start: int) -> list[Row]:
    words = without_dot_leaders(page).extract_words(extra_attrs=["size"])
    return _rows(words, start=start)


def _unwrap(lines: list[list[dict[str, Any]]]) -> list[list[dict[str, Any]]]:
    """Put a label that was printed on two lines back on the line of its value.

    A narrow table prints "Grand" half a line above the amount and "Total:" half a line below it.
    """
    joined: list[list[dict[str, Any]]] = []
    for line in lines:
        joined.append(line)
        if len(joined) < 3:
            continue
        upper, middle, lower = joined[-3:]
        is_near = all(
            two[0]["bottom"] - one[0]["bottom"] < two[0]["size"] * 9 / 10
            for one, two in ((upper, middle), (middle, lower))
        )
        left = min(word["x0"] for word in upper)
        right = max(word["x1"] for word in (*upper, *lower))
        is_one_label = abs(left - min(word["x0"] for word in lower)) <= 2 and all(
            word["x1"] < left or word["x0"] > right for word in middle
        )
        if is_near and is_one_label:
            words = (*upper, *lower)
            label = {**upper[0], "text": " ".join(str(word["text"]) for word in words), "x1": right}
            joined[-3:] = [[*middle, label]]
    return joined


def _rows(words: Sequence[dict[str, Any]], *, start: int) -> list[Row]:
    lines: list[list[dict[str, Any]]] = []
    for word in sorted(words, key=lambda one: (one["bottom"], one["x0"])):
        if lines and word["bottom"] - lines[-1][-1]["bottom"] <= word["size"] * 35 / 100:
            lines[-1].append(word)
        else:
            lines.append([word])
    rows = []
    for number, line in enumerate(_unwrap(lines), start=start):
        cells: Row = []
        for word in sorted(line, key=lambda one: one["x0"]):
            text = str(word["text"]).replace("\x00", "-")
            if cells and word["x0"] - cells[-1].x1 <= word["size"] * 7 / 10:
                last = cells.pop()
                text = f"{last.text} {text}"
                cells.append(Cell(text, last.x0, word["x1"], number, max(last.size, word["size"])))
            else:
                cells.append(Cell(text, word["x0"], word["x1"], number, word["size"]))
        rows.append(cells)
    return rows


# --- what a cell says ----------------------------------------------------------------------------

_SIGNS = {
    "₹": "INR", "RS.": "INR", "RS": "INR", "INR": "INR", "US$": "USD", "$": "USD", "USD": "USD",
    "€": "EUR", "EUR": "EUR", "£": "GBP", "GBP": "GBP", "AUD": "AUD", "SGD": "SGD", "CAD": "CAD",
    "AED": "AED",
}  # fmt: skip
_SIGN = r"(?:₹|Rs\.?|INR|US\$|USD|\$|€|EUR|£|GBP|AUD|SGD|CAD|AED)"
_MONEY = (
    rf"(?P<minus>\(-\)|[-−])?\s*(?P<sign>{_SIGN})?\s*(?P<minus2>[-−])?\s*"
    rf"(?P<number>\d[\d,]*\.\d{{2}}|\d{{1,3}}(?:,\d{{2,3}})+)(?!\d)\s*(?P<after>{_SIGN})?(?:/-)?"
)
_MONEY_RE = re.compile(rf"^{_MONEY}$", re.IGNORECASE)
_LABEL_THEN_MONEY_RE = re.compile(rf"^(?P<label>.*[^\d.,\s₹$€£(-])[\s:]+{_MONEY}$", re.IGNORECASE)
_COUNT_RE = re.compile(r"^\d+(?:\.\d+)?\s*[A-Za-z]{0,6}\.?$")  # "6 pcs" says nothing about the amount
_RATE_RE = re.compile(r"(\d{1,2}(?:\.\d{1,3})?)\s*%")
_GSTIN_RE = re.compile(r"\b\d{2}[A-Z]{5}\d{4}[A-Z][0-9A-Z]Z[0-9A-Z]\b")
_DATE_RE = re.compile(
    r"\b(?:\d{4}-\d{1,2}-\d{1,2}|\d{1,2}[./-]\d{1,2}[./-]\d{2,4}"
    r"|\d{1,2}(?:st|nd|rd|th)?[\s/-]*[A-Za-z]{3,9}\.?,?[\s/-]*\d{2,4}"
    r"|[A-Za-z]{3,9}\.?\s+\d{1,2}(?:st|nd|rd|th)?,?\s+\d{4})\b"
)
_DATE_FORMATS = (
    "%d-%m-%Y", "%d/%m/%Y", "%d.%m.%Y", "%d-%m-%y", "%d/%m/%y", "%d.%m.%y", "%d-%b-%Y",
    "%d-%B-%Y", "%d %b %Y", "%d %B %Y", "%b %d %Y", "%B %d %Y", "%d-%b-%y", "%d/%b/%Y",
    "%d/%b/%y", "%d %b %y", "%b %d %y", "%B %d %y",
)  # fmt: skip

_BUYER_RE = re.compile(
    r"^(?:bill(?:ed|ing)?\s*(?:to|address)|invoice\s*to|invoiced\s*to|sold[\s-]*to|"
    r"ship(?:ped|ping)?[\s-]*(?:to|address)|account\s+billed|buyer|customer|consignee|recipient|client|company\b|"
    r"to\s*,?$|m/?s\b|(?:[a-z]+\s+){0,2}\(\s*(?:receiver|recipient|buyer|customer)\s*\))",
    re.IGNORECASE,
)
_SELLER_RE = re.compile(
    r"^(?:sold\s*by|seller|supplier|vendor|billed\s*by|issued\s*by|from|landlord)"
    r"(?:\s*name)?\s*(?::|$)\s*",
    re.IGNORECASE,
)
_SIGNATURE_RE = re.compile(r"^for\s*[:,]?\s+(?P<name>[A-Z].+?)\s*[:.,]*$")
_NUMBER_LABEL_RE = re.compile(
    r"^(?:tax\s+|gst\s+)?(?P<what>invoice|inv|bill|receipt|credit\s*note|debit\s*note|return|"
    r"document|doc|cash\s*memo|memo|voucher|folio)\b\s*(?:no|num|number|ref|reference|id|#)"
    r"(?![a-z])\.?\s*[#:.\-]*\s*",
    re.IGNORECASE,
)
_BARE_NUMBER_RE = re.compile(r"^(?:#|no\.?)\s*[:.]?\s*(?=$|\S*\d)", re.IGNORECASE)
_NUMBER_RE = re.compile(r"^[A-Z0-9][A-Z0-9/_.\-]{0,24}$", re.IGNORECASE)
_DATE_LABEL_RE = re.compile(
    r"^(?P<what>(?:tax\s+)?(?:invoice|bill|document|doc|receipt|credit\s*note|credit|return|issue|"
    r"folio)\s+)?(?:date|dated)\b(?P<issue>\s+of\s+issue)?\.?\s*[:.\-]*\s*"
    r"|^(?P<made>(?:invoice|bill)\s+(?:created|issued|raised|generated))\b(?:\s+on)?\s*[:.\-]*\s*",
    re.IGNORECASE,
)
_OTHER_NUMBER_RE = re.compile(
    r"\b(?:original|against|preceding|orig)\b|\bref(?:erence)?\.?\s+(?:invoice|bill|inv)\b",
    re.IGNORECASE,
)
_RATE_HEAD_RE = re.compile(
    r"^(?:(?:tax|gst|igst|cgst|sgst)\s*(?:rate|%)|rate\s*(?:of\s+(?:tax|gst)|%))", re.IGNORECASE
)
_TOTAL_RE = re.compile(
    r"^(?:grand\s+|net\s+|invoice\s+|bill\s+|gross\s+)?tot(?:al\b|\b\.?(?=\s*inv))(?!\s*(?:in\s+words|tax|items?|qty|"
    r"quantity|discount|savings|before))(?:\s+(?:amount|invoice|value|payable|due|inr|usd))*"
    r"|^(?:invoice|bill|gross)\s+(?:amount|value)",
    re.IGNORECASE,
)
_DUE_RE = re.compile(
    r"^(?:amount|balance|net|total)\s+(?:due|payable|paid|to\s+pay)|^payable\b", re.IGNORECASE
)
_AMOUNT_RE = re.compile(rf"^(?:{_SIGN}\s+)?amount(?:\s+{_SIGN})?$", re.IGNORECASE)
_BEFORE_TAX_RE = re.compile(
    r"^(?:sub[\s-]*total|(?:tot(?:al)?\.?\s+)?(?:taxable|tax'ble|assessable)(?:\s+(?:value|am(?:oun)?t))?|"
    r"net\s+value|"
    r"basic\s+(?:value|amount)|(?:total|amount)\s+before\s+tax)\b",
    re.IGNORECASE,
)
_ROUND_RE = re.compile(r"\b(?:round(?:ed|ing)?(?:\s*-?\s*off)?|adjustment)\b", re.IGNORECASE)
_CREDITED_RE = re.compile(r"^(?:credited|refunded)\s+(?=(?:sub[\s-]*)?total\b)", re.IGNORECASE)
_LESS_RE = re.compile(
    r"(?<![a-z])(?:discounts?|coupons?|promo(?:tion)?|rebate|savings|offer|less|off)(?![a-z])",
    re.IGNORECASE,
)
# Taken off what is paid now, but not off the price.
_PAID_ALREADY_RE = re.compile(
    r"\b(?:tds|tcs|tax|advance|deposit|paid|retention|balance|credit)\b", re.IGNORECASE
)
_PERCENT_HEAD_RE = re.compile(r"%|\brate\b", re.IGNORECASE)
_HEADS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("cgst", re.compile(r"\bcgst\d*(?:\.\d+)?\b|\bcentral\s+(?:gst|tax)\b", re.IGNORECASE)),
    ("sgst", re.compile(r"\b(?:sgst|utgst)\d*(?:\.\d+)?\b|\bstate\s+(?:gst|tax)\b", re.IGNORECASE)),
    ("igst", re.compile(r"\bigst\d*(?:\.\d+)?\b|\bintegrated\s+(?:gst|tax)\b", re.IGNORECASE)),
)
_RCM_RE = re.compile(
    r"\breverse\s+charge\b[^\n:\-?]{0,30}[:\-?]\s*(yes|no|y|n)\b", re.IGNORECASE
)
_CODE_LABEL_RE = re.compile(r"\b(?:hsn|sac)\b", re.IGNORECASE)
_CODE_RE = re.compile(r"\b(\d{4}|\d{6}|\d{8})\b")
_ITEM_LABEL_RE = re.compile(
    r"\b(?:description|particulars|item|product|service|details of)\b", re.IGNORECASE
)
_ITEM_WORDS_RE = re.compile(
    r"^(?:item\s+)?(?:description|particulars)\s*:\s*(.+)$", re.IGNORECASE
)
_FX_RATE_RE = re.compile(r"\b(?:fx|exchange|conversion)\s+rate\b", re.IGNORECASE)
_TITLE_RE = re.compile(
    r"^\W*(?:(?:tax|e|transaction|party|gst|retail|commercial|original|duplicate|triplicate|for|recipient|supplier|"
    r"transporter|of|invoice|bill|receipt|cash|credit|debit|note|memo|supply|fees|your|copy|page|"
    r"computer|generated|this|is|a|proforma|details|particulars|\d+)\b\W*)+$",
    re.IGNORECASE,
)
_NOT_A_NAME_RE = re.compile(
    r"@|www\.|https?:|\b(?:gstin|gst\s*(?:no|registration)|pan|cin|phone|mobile|email|e-mail|"
    r"address|state|place\s+of\s+supply|date|dated|plot|floor|road|street|nagar|marg|estate|"
    r"sector|building|bldg|tower|s\.?r\.?\s*no|shop\s+(?:no\.?\s*)?\d|unit\s+\d|near|opp|payment|status|account|"
    r"terms|order|formerly|original\s+for|registered\s+office|page)\b|\b[1-9]\d{5}\b|:",
    re.IGNORECASE,
)
_TITLE_FOR_RE = re.compile(
    r"^\W*(?:(?:tax|gst)\s+)?(?:invoice|bill|receipt|statement)\s+(?:for|to|of)\b", re.IGNORECASE
)
_OTHER_FIRM_RE = re.compile(  # "Authorised dealer of Bright Paints Ltd"
    r"\b(?:dealers?|distributors?|stockists?|agents?|franchisee?|authori[sz]ed|partners?|powered|"
    r"member|division|unit)\b",
    re.IGNORECASE,
)
_COLUMN_RE = re.compile(
    r"^(?:(?:item|service|product|goods)\s+)?(?:descriptions?|particulars|items?|details|qty|quantity|"
    r"rate|amount|hsn|sac|code|unit|uom|price)(?:\s*[/(&].*|\s+(?:code|of\s+.*))?$",
    re.IGNORECASE,
)
_LEGAL_NAME_RE = re.compile(
    r"\b(?:ltd|limited|llp|inc|llc|gmbh|corp|corporation|plc|b\.?v)\b", re.IGNORECASE
)
_FIRM_RE = re.compile(
    r"\b(?:ltd|limited|llp|inc|llc|gmbh|corp|corporation|company|co|associates|enterprises?|"
    r"traders?|industries|mills|works|services|solutions|stores?|studio|& sons|agency|agencies)\b"
    r"|&",
    re.IGNORECASE,
)


def parse_printed_date(raw: object) -> tuple[date | None, bool]:
    """A date as bills print it, day first. (None, True) when nothing was printed at all."""
    text = str(raw if raw is not None else "").strip()
    if not text or text.lower() in {"null", "none", "n/a", "-"}:
        return None, True
    token = text.split("T", 1)[0].replace(",", " ")
    token = re.sub(r"\b([A-Za-z]{3,9})\.", r"\1", token)
    token = re.sub(r"(?<=\d)(?:st|nd|rd|th)\b", "", token, flags=re.IGNORECASE)
    token = " ".join(token.split()).strip(" .")
    found: date | None = None
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", token):
        try:
            found = date.fromisoformat(token)
        except ValueError:
            return None, False
    for shape in _DATE_FORMATS if found is None else ():
        try:
            found = datetime.strptime(token, shape).date()
            break
        except ValueError:
            continue
    if found is None or not FIRST_GST_DAY <= found <= LAST_DAY:
        return None, False
    return found, True


def _amount(match: re.Match[str]) -> Amount:
    value = Decimal(match["number"].replace(",", ""))
    sign = (match["sign"] or match["after"] or "").upper()
    is_minus = bool(match["minus"] or match["minus2"])
    return Amount(-value if is_minus else value, _SIGNS.get(sign, ""))


def _strip(heads: Row, cells: Row) -> list[Priced]:
    """A line of amounts only, each one under its own label on the line above."""
    amounts = [_MONEY_RE.match(cell.text) for cell in cells]
    if len(cells) < 3 or not all(amounts) or any(_MONEY_RE.match(head.text) for head in heads):
        return []
    found = []
    for cell, match in zip(cells, amounts, strict=True):
        above = min(heads, key=lambda head: abs(head.x0 - cell.x0))
        if match is None or abs(above.x0 - cell.x0) > 20:
            return []
        found.append(Priced(above.text, _amount(match), 0, 1, "", cell.row))
    return found


def _with_words_below(rows: Sequence[Row], label: str, x0: float) -> str:
    """A narrow column prints "(+)" beside the amount, and "CGST @" and "9%" on the lines below."""
    for row in rows:
        if any(_MONEY_RE.match(cell.text) for cell in row):
            break
        label = " ".join([label, *(cell.text for cell in row if abs(cell.x0 - x0) <= 2)])
    return label


def _priced(rows: Sequence[Row]) -> list[Priced]:
    found: list[Priced] = []
    for number, cells in enumerate(rows):
        starts = {cell.text.strip(" :"): cell.x0 for cell in reversed(cells)}
        strip = _strip(rows[number - 1], cells) if number else []
        if strip:
            found += strip
            continue
        label, before = "", ""
        groups: list[tuple[str, str, list[Amount]]] = []
        for cell in cells:
            whole = _MONEY_RE.match(cell.text)
            inside = None if whole else _LABEL_THEN_MONEY_RE.match(cell.text)
            if whole is None and inside is None and _COUNT_RE.match(cell.text) and label:
                continue
            if whole is None and inside is None:
                before = f"{before} {label}".strip()
                label = cell.text.strip(" :")
                continue
            if inside is not None:
                before = f"{before} {label}".strip()
                label = inside["label"].strip(" :")
            amount = _amount(whole or inside)  # type: ignore[arg-type]
            if inside is not None or not groups or groups[-1][0] != label:
                groups.append((label, before, [amount]))
            else:
                groups[-1][2].append(amount)
        for name, earlier, amounts in groups:
            if name in starts and not any(letter.isalpha() for letter in name):
                name = _with_words_below(rows[number + 1 : number + 5], name, starts[name])
            for place, amount in enumerate(amounts):
                found.append(Priced(name, amount, place, len(amounts), earlier, cells[0].row))
    return found


# --- finding a value beside or below its label ---------------------------------------------------


class _Page:
    def __init__(self, rows: Sequence[Row], *, own_name: str, own_gstin: str) -> None:
        self.rows = rows
        self.cells = [cell for row in rows for cell in row]
        self.own_stem = brand_stem(own_name)
        self.own_gstin = own_gstin.strip().upper()
        self.text = "\n".join(" ".join(cell.text for cell in row) for row in rows)

    def beside_or_below(self, cell: Cell, rest: str) -> Iterator[str]:
        """The rest of the label's own cell, the cell to its right, and the cells under it."""
        yield rest
        row = self.rows[self._place(cell)]
        right = [one for one in row if one.x0 > cell.x0]
        if right:
            yield right[0].text.lstrip(": ").strip()
        for below in self.rows[self._place(cell) + 1 : self._place(cell) + 3]:
            for one in below:
                if abs(one.x0 - cell.x0) <= 12:
                    yield one.text.lstrip(": ").strip()

    def _place(self, cell: Cell) -> int:
        return cell.row - self.rows[0][0].row

    def is_under_buyer(self, cell: Cell) -> bool:
        """True for a cell in the block of the one who is billed."""
        if _BUYER_RE.match(cell.text):
            return True
        for row in reversed(self.rows[max(0, self._place(cell) - 8) : self._place(cell)]):
            for one in row:
                if abs(one.x0 - cell.x0) > 40:
                    continue
                if _BUYER_RE.match(one.text):
                    return True
                if _SELLER_RE.match(one.text):
                    return False
        return False

    def rates_on(self, place: int) -> list[Decimal]:
        """The GST rates printed on one line: "18%", or a bare 18.00 in a column of rates."""
        row = self.rows[place]
        rates = [Decimal(rate) for rate in _RATE_RE.findall(" ".join(cell.text for cell in row))]
        for cell in row:
            if not re.fullmatch(r"\d{1,2}(?:\.\d{1,3})?", cell.text):
                continue
            for above in reversed(self.rows[max(0, place - 40) : place]):
                heads = [one for one in above if _RATE_HEAD_RE.match(one.text)]
                if heads:
                    if any(abs(one.x0 - cell.x0) <= 15 for one in heads):
                        rates.append(Decimal(cell.text))
                    break
        return rates

    def all_rates(self) -> set[Decimal]:
        return {rate.normalize() for place in range(len(self.rows)) for rate in self.rates_on(place)}

    def is_own(self, text: str) -> bool:
        return len(self.own_stem) >= 4 and self.own_stem in text.lower()


def _bill_number(page: _Page, *, is_credit_note: bool) -> tuple[str, str, bool]:
    """This document's number, the number of the bill a credit note corrects, and if it is sure."""
    found: list[tuple[int, str, str]] = []  # strength, kind of document, number
    against = ""
    for cell in page.cells:
        strong = _NUMBER_LABEL_RE.match(cell.text)
        weak = None if strong else _BARE_NUMBER_RE.match(cell.text)
        is_other = bool(_OTHER_NUMBER_RE.search(cell.text))
        label = strong or weak
        if label is None and not is_other:
            continue
        rest = cell.text[label.end() :] if label else re.split(r"[:\s]", cell.text)[-1]
        rest = re.split(r"\b(?:date|dated|due)\b", rest, maxsplit=1, flags=re.IGNORECASE)[0]
        places = page.beside_or_below(cell, rest.strip(" :,;"))
        # A bare "#" or "No." can head the column that counts the items, so look beside it only.
        for value in islice(places, 2) if weak else places:
            if _is_bill_number(value):
                if is_other:
                    against = against or value
                else:
                    what = " ".join(strong["what"].lower().split()) if strong else ""
                    found.append((2 if strong else 1, what, value))
                break
    if not found:
        return "", against, False
    is_sure = True
    if is_credit_note:
        own = [one for one in found if one[1] not in {"invoice", "inv", "bill"}]
        bills = [one[2] for one in found if one[1] in {"invoice", "inv", "bill"}]
        if own:
            found, against = own, against or (bills[0] if bills else "")
        elif against:
            found = [one for one in found if one[2] != against]
        else:
            is_sure = False  # "Invoice No" on a credit note can be the number of the first bill
    best = max((one[0] for one in found), default=0)
    numbers = [one[2] for one in found if one[0] == best]
    return (numbers[0] if numbers else ""), against, is_sure and bool(numbers)


def bill_number_on(rows: Sequence[Row]) -> str:
    """The number of the bill on one page, or "" when the page prints none.

    The number of a payment receipt does not count: a receipt can be stapled to its bill.
    """
    page = _Page(rows, own_name="", own_gstin="")
    number, _, _ = _bill_number(page, is_credit_note=_is_credit_note(page))
    for cell in page.cells:
        label = _NUMBER_LABEL_RE.match(cell.text)
        if label is None or label["what"].lower() in {"receipt", "voucher"}:
            continue
        if number in islice(page.beside_or_below(cell, cell.text[label.end() :].strip(" :,;")), 6):
            return number
    return ""


def _is_bill_number(value: str) -> bool:
    return (
        bool(_NUMBER_RE.match(value))
        and any(letter.isdigit() for letter in value)
        and not _GSTIN_RE.search(value.upper())
        and not _DATE_RE.fullmatch(value)
        and not re.fullmatch(r"\d[\d,]*\.\d{1,2}", value)
    )


def _bill_date(page: _Page) -> date | None:
    best: tuple[int, date] | None = None
    for cell in page.cells:
        label = _DATE_LABEL_RE.match(cell.text)
        rest = cell.text[label.end() :] if label else ""
        is_strong = label and (label["what"] or label["issue"] or label["made"])
        strength = 2 if is_strong else 1
        if label is None:
            # "Invoice No: 12 Date: 01/02/2026" in one cell
            inside = re.search(r"\b(?:invoice|bill)?\s*date\s*[:.]\s*(.+)$", cell.text, re.IGNORECASE)
            if inside is None or re.search(r"\b(?:due|order|ack|delivery)\b", cell.text, re.IGNORECASE):
                continue
            rest = inside[1]
        for value in page.beside_or_below(cell, rest):
            token = _DATE_RE.search(value)
            day = parse_printed_date(token[0])[0] if token and token.start() < 3 else None
            if day is not None:
                if best is None or strength > best[0]:
                    best = (strength, day)
                break
    return best[1] if best else None


def _gst_numbers(page: _Page) -> tuple[str, bool, bool]:
    """The seller's GST number, whether that is certain, and whether this company is the buyer."""
    places: dict[str, list[Cell]] = {}
    for cell in page.cells:
        for match in _GSTIN_RE.finditer(cell.text.upper()):
            places.setdefault(match[0], []).append(cell)
    under_buyer = {
        number: any(page.is_under_buyer(cell) for cell in cells) for number, cells in places.items()
    }
    own = page.own_gstin
    names_us = any(page.is_own(cell.text) and page.is_under_buyer(cell) for cell in page.cells)
    buyer_is_us = names_us or under_buyer.get(own, False)
    others = [number for number in places if number != own]
    if own in places and not buyer_is_us and others and all(under_buyer[one] for one in others):
        return own, True, False  # this company sells, and the other one is billed
    if len(others) > 1:
        others = [number for number in others if not under_buyer[number]]
    if len(others) == 1:
        is_sellers = own in places or not under_buyer[others[0]]
        return others[0], is_sellers, buyer_is_us or own in places
    return "", not others, buyer_is_us


def _other_buyer(page: _Page) -> str:
    """Someone else's GST number in the block of the one who is billed."""
    if len(page.own_gstin) != 15 or page.own_gstin in page.text.upper() or page.is_own(page.text):
        return ""
    billed = {
        match[0]
        for cell in page.cells
        for match in _GSTIN_RE.finditer(cell.text.upper())
        if page.is_under_buyer(cell)
    }
    return billed.pop() if len(billed) == 1 else ""


def _is_company(text: str) -> bool:
    return bool(_LEGAL_NAME_RE.search(text)) and not _OTHER_FIRM_RE.search(text)


def _is_label(page: _Page, cell: Cell) -> bool:
    """True for "TDS/TAN" in "TDS/TAN  : ABCD01234E": its value starts with the colon."""
    right = [one for one in page.rows[page._place(cell)] if one.x0 > cell.x0]
    return bool(right) and right[0].text.startswith(":")


def _looks_like_name(page: _Page, text: str) -> bool:
    return (
        sum(letter.isalpha() for letter in text) >= 3
        and len(text) <= 80
        and not page.is_own(text)
        and not _TITLE_RE.match(text)
        and not _TITLE_FOR_RE.match(text)
        and not _COLUMN_RE.match(text)
        and not _NOT_A_NAME_RE.search(text)
        and not _BUYER_RE.match(text)
        and not _NUMBER_LABEL_RE.match(text)
        and not re.search(_MONEY, text, re.IGNORECASE)
        and not _DATE_RE.search(text)
        and not _is_bill_number(text)
    )


def _seller(page: _Page, gst_number: str) -> tuple[str, bool]:
    """The seller's name, and True when two places on the page agree on it."""

    def same(one: str, other: str) -> bool:
        first, second = (re.sub(r"[^a-z0-9]", "", text.lower()) for text in (one, other))
        return bool(first) and first == second

    votes: list[tuple[str, Cell]] = []  # a name and the place it was read from
    told = ""  # "Vendor: ..." says it outright
    for cell in page.cells:
        signed = _SIGNATURE_RE.match(cell.text)
        if signed and _looks_like_name(page, signed["name"]):
            votes.append((signed["name"], cell))
        label = _SELLER_RE.match(cell.text)
        if label:
            is_outright = not label[0].lower().startswith("from")
            if is_outright and page.is_own(cell.text[label.end() :]):
                return "", False  # this company is the seller
            for value in page.beside_or_below(cell, cell.text[label.end() :]):
                if _looks_like_name(page, value):
                    votes.append((value, cell))
                    told = told or (value if is_outright else "")
                    break
    top = [cell for row in page.rows[: max(8, len(page.rows) // 3)] for cell in row]

    def may_be_seller(cell: Cell) -> bool:
        return (
            _looks_like_name(page, cell.text)
            and not page.is_under_buyer(cell)
            and not _is_label(page, cell)
        )

    named = [cell for cell in top if may_be_seller(cell)]
    is_heading = False
    if named:
        largest = max(cell.size for cell in named)
        heads = [cell for cell in named if 10 * cell.size >= 10 * largest - 1]
        votes.append((heads[0].text, heads[0]))
        usual = sorted(cell.size for cell in page.cells)[len(page.cells) // 2]
        is_heading = len(heads) == 1 and 10 * largest >= 12 * usual
    firms = [cell for cell in named if _is_company(cell.text)]
    if gst_number:
        for cell in page.cells:
            if gst_number not in cell.text.upper():
                continue
            # The seller's block can stand anywhere: name, address, then the GST number.
            firms += [
                one
                for one in page.cells
                if 0 < cell.row - one.row <= 8
                and abs(one.x0 - cell.x0) <= 12
                and _is_company(one.text)
                and may_be_seller(one)
            ]
            above = [
                one
                for one in named
                if one.row < cell.row and abs(one.x0 - cell.x0) <= 12
            ]
            votes += [(above[0].text, above[0])] if above else []
            break
    for name, _ in votes:
        if len({(place.row, place.x0) for other, place in votes if same(name, other)}) > 1:
            return name, True
    if told:
        return told, True
    is_firm = bool(votes) and bool(_FIRM_RE.search(votes[0][0]))
    if not is_firm and firms and all(same(firms[0].text, one.text) for one in firms):
        return firms[0].text, True  # the only company named there that is not this one
    if not votes:
        return "", False
    return votes[0][0], bool(_FIRM_RE.search(votes[0][0])) or is_heading


def with_letterhead(seen: PrintedBill, pieces: Sequence[str], *, own_name: str) -> PrintedBill:
    """The same bill with the supplier named in the picture at its top, when that is one company."""
    rows = [[Cell(piece.strip(), 0, 0, number, 1)] for number, piece in enumerate(pieces)]
    if not rows:
        return seen
    page = _Page(rows, own_name=own_name, own_gstin="")
    names = {
        cell.text
        for cell in page.cells
        if _is_company(cell.text) and _looks_like_name(page, cell.text)
    }
    if len(names) != 1:
        return seen
    return replace(
        seen, vendor_name=names.pop(), doubts=tuple(one for one in seen.doubts if one != "supplier")
    )


def _what_was_bought(page: _Page) -> tuple[str, str]:
    """The HSN or SAC code of the first item, and its words."""
    code, words = "", ""
    for cell in page.cells:
        if not _CODE_LABEL_RE.search(cell.text):
            continue
        inside = _CODE_RE.search(cell.text)
        if inside:
            if not code:
                code = inside[1]
                left = [one.text for one in page.rows[page._place(cell)] if one.x0 < cell.x0]
                before = re.split(r"\W*\b(?:hsn|sac)\b", cell.text, flags=re.IGNORECASE)[0]
                words = max([before, *left], key=len).strip()
            continue
        place = page._place(cell)
        for row in page.rows[place + 1 : place + 5]:
            for one in row:
                if code or one.x1 < cell.x0 - 5 or one.x0 > cell.x1 + 5:
                    continue
                match = _CODE_RE.fullmatch(one.text)
                if match:
                    code = match[1]
                    left = [other.text for other in row if other.x0 < one.x0]
                    words = max(left, key=len, default="")
        if code:
            break
    told = [match[1] for cell in page.cells if (match := _ITEM_WORDS_RE.match(cell.text))]
    if told:
        words = told[0]
    if not words:
        for cell in page.cells:
            if not _ITEM_LABEL_RE.search(cell.text) or re.search(r"^invoice|:$", cell.text, re.I):
                continue
            under = page.rows[page._place(cell) + 1 : page._place(cell) + 2]
            for one in (one for row in under for one in row):
                has_letters = sum(letter.isalpha() for letter in one.text) >= 4
                if not words and has_letters and abs(one.x0 - cell.x0) <= 30:
                    words = one.text
    words = _with_next_lines(page, words)
    return code, re.sub(r"^(?:\d{1,3}[.)]?\s+|0\d{4,5}(?=[A-Za-z]))", "", words)


def _with_next_lines(page: _Page, words: str) -> str:
    """A long item name goes on under itself, on lines that hold no amount."""
    first = next((cell for cell in page.cells if words and words in cell.text), None)
    if first is None:
        return words
    place = page._place(first)
    for row in page.rows[place + 1 : place + 4]:
        more = [cell.text for cell in row if abs(cell.x0 - first.x0) <= 2]
        is_priced = any(_MONEY_RE.match(cell.text) for cell in row)
        if is_priced or not more or ":" in more[0] or _TOTAL_RE.match(more[0]):
            break
        words = f"{words} {more[0]}"
    return words


# --- the amounts --------------------------------------------------------------------------------


@dataclass(frozen=True)
class _Sum:
    taxable: Decimal = ZERO
    cgst: Decimal = ZERO
    sgst: Decimal = ZERO
    igst: Decimal = ZERO
    round_off: Decimal = ZERO
    total: Decimal = ZERO
    currency: str = "INR"
    rates_proven: bool = False
    adds_up: bool = False


def _printed_total(priced: Sequence[Priced]) -> tuple[Amount | None, set[Decimal]]:
    """The total to pay, and the other amounts that are printed as a total."""

    def values(pattern: re.Pattern[str]) -> list[Amount]:
        return [
            one.amount
            for one in priced
            if one.amount.value > ZERO
            and one.of == 1
            and pattern.match(one.label)
            and not _BEFORE_TAX_RE.match(one.label)
            and not re.search(r"\bitems?\b|\bqty\b", one.label, re.IGNORECASE)
        ]

    for pattern in (_TOTAL_RE, _DUE_RE, _AMOUNT_RE):
        found = values(pattern)
        if found:
            last = found[-1]
            return last, {one.value for one in found if abs(one.value - last.value) >= 1}
    # A table can end in a line of totals: the last one is what has to be paid.
    ends = [one for one in priced if _TOTAL_RE.match(one.label) and one.place == one.of - 1]
    return (ends[-1].amount, set()) if ends else (None, set())


_TaxLine = tuple[Decimal, Decimal | None]  # the amount, and the printed percent
_Taxes = dict[str, list[_TaxLine]]


def _tax_readings(page: _Page, priced: Sequence[Priced]) -> list[_Taxes]:
    """The ways to read the GST lines. The one that adds up to the printed total is right."""
    found: _Taxes = {"cgst": [], "sgst": [], "igst": []}
    once: _Taxes = {"cgst": [], "sgst": [], "igst": []}
    seen: set[tuple[str, Decimal]] = set()
    for one in priced:
        if one.place > 0 or one.amount.value <= ZERO:
            continue
        for head, pattern in _HEADS:
            if pattern.search(one.label):
                rate = _RATE_RE.search(one.label) or _RATE_RE.search(one.before[-8:])
                line = (one.amount.value, Decimal(rate[1]) if rate else None)
                found[head].append(line)
                if (one.label, one.amount.value) not in seen:
                    once[head].append(line)
                seen.add((one.label, one.amount.value))
    readings = [found]
    if once != found:
        readings.append(once)  # a second page can print the same sums again
    table = _tax_table(page)
    if any(table.values()):
        readings.append(table)
    return readings


def _tax_table(page: _Page) -> _Taxes:
    """GST printed in columns: "CGST %", "CGST Amt", "SGST %", "SGST Amt" over a line of figures."""
    found: _Taxes = {"cgst": [], "sgst": [], "igst": []}
    for place, heads in enumerate(page.rows):
        columns = {
            number: (head, bool(_PERCENT_HEAD_RE.search(cell.text)))
            for number, cell in enumerate(heads)
            for head, pattern in _HEADS
            if pattern.search(cell.text) and not re.search(r"\d", cell.text)
        }
        if len(heads) < 3 or all(is_rate for _, is_rate in columns.values()):
            continue
        figures = 0  # how many amounts the lines of this table hold
        for row in page.rows[place + 1 :]:
            on_line = sum(1 for cell in row if _MONEY_RE.match(cell.text))
            if not on_line:
                continue  # words that go on from the line above
            figures = figures or on_line
            if on_line != figures:
                break
            amounts: dict[str, Decimal] = {}
            rates: dict[str, Decimal] = {}
            for cell in row:
                middle = cell.x0 + cell.x1
                nearest = min(
                    range(len(heads)),
                    key=lambda one: abs(heads[one].x0 + heads[one].x1 - middle),
                )
                if nearest not in columns or cell.x1 < heads[nearest].x0 or cell.x0 > heads[nearest].x1:
                    continue
                head, is_rate = columns[nearest]
                money = _MONEY_RE.match(cell.text)
                percent = re.fullmatch(r"(\d{1,2}(?:\.\d{1,3})?)\s*%?", cell.text)
                if is_rate and percent:
                    rates[head] = Decimal(percent[1])
                elif money and not is_rate:
                    amounts[head] = _amount(money).value
            for head, value in amounts.items():
                if value > ZERO:
                    found[head].append((value, rates.get(head)))
    return found


def _solve(page: _Page, *, has_gst_number: bool) -> _Sum:
    """The one set of printed amounts that adds up to the printed total."""
    priced = _priced(page.rows)
    credited = [
        replace(
            one,
            label=one.label[found.end() :],
            amount=replace(one.amount, value=abs(one.amount.value)),
        )
        for one in priced
        if (found := _CREDITED_RE.match(one.label))
    ]
    priced = credited or priced  # a refund repeats the bill, and then says how much came back
    results = [
        _sum_with(page, priced, taxes, has_gst_number=has_gst_number)
        for taxes in _tax_readings(page, priced)
    ]
    right = [one for one in results if one.adds_up]
    with_gst = [one for one in results if one.cgst or one.sgst or one.igst]
    return (right or with_gst or results)[0]


def _less(priced: Sequence[Priced]) -> Decimal:
    """The discount between the last subtotal and the total, such as a coupon."""
    after = [one for one in priced if _BEFORE_TAX_RE.match(one.label)]
    if not after:
        return ZERO
    found = ZERO
    for one in priced:
        if one.row <= after[-1].row or one.of > 1:
            continue
        if _TOTAL_RE.match(one.label) or _DUE_RE.match(one.label):
            break
        if _ROUND_RE.search(one.label) or _PAID_ALREADY_RE.search(one.label):
            continue
        if _LESS_RE.search(one.label):
            found += abs(one.amount.value)
    return found


def _sum_with(
    page: _Page, priced: Sequence[Priced], taxes: _Taxes, *, has_gst_number: bool
) -> _Sum:
    total, other_totals = _printed_total(priced)
    sums = {head: sum((amount for amount, _ in lines), ZERO) for head, lines in taxes.items()}
    tax = sum(sums.values(), ZERO)
    named = [one.amount.value for one in priced if _BEFORE_TAX_RE.match(one.label) and one.place == 0]
    if total is None and named and tax > ZERO:
        # Without the word "total": the amount that is the value and its GST together.
        both = [one.amount for one in priced if one.amount.value == named[-1] + tax]
        total = both[0] if both else None
    if total is None:
        return _Sum()
    currencies = {one.amount.currency for one in priced if one.amount.currency}
    currency = total.currency or (currencies.pop() if len(currencies) == 1 else "INR")
    rounds = [one.amount.value for one in priced if _ROUND_RE.search(one.label)]
    is_less = any(
        _ROUND_RE.search(one.label) and "less" in f"{one.before} {one.label}".lower()
        for one in priced
    )
    round_off = rounds[-1] if rounds else ZERO
    if is_less and round_off > ZERO:
        round_off = -round_off
    abroad = {
        (one.amount.value, one.amount.currency)
        for one in priced
        if one.amount.currency not in {"", "INR"}
        and any(rule.match(one.label) for rule in (_TOTAL_RE, _DUE_RE, _AMOUNT_RE))
    }
    if currency == "INR" and abroad:
        # The supplier bills in dollars and prints the rupee value next to it.
        value, sign = max(abroad)
        printed_rates = [one.amount.value for one in priced if _FX_RATE_RE.search(one.label)]
        fits_rate = all(abs(value * rate - total.value) <= 1 for rate in printed_rates)
        return _Sum(
            total=value, currency=sign, adds_up=len(abroad) == 1 and fits_rate and tax == ZERO
        )
    printed = {one.amount.value for one in priced}
    wanted = total.value - tax - round_off
    if named and wanted not in named and named[-1] - _less(priced) == wanted:
        named.append(wanted)
    elif named and wanted not in named and tax and abs(named[-1] - wanted) <= A_FEW_PAISE:
        wanted = named[-1]  # the supplier rounded each GST line, and the total separately
    result = _Sum(
        taxable=wanted, round_off=round_off, total=total.value, currency=currency,
        cgst=sums["cgst"], sgst=sums["sgst"], igst=sums["igst"],
    )  # fmt: skip
    if named and wanted not in named:
        # Say what the page says. The booking rules then stop a bill that does not add up.
        return _with(result, taxable=named[-1])
    # "Gross amount" is the value before GST on some bills, and the total on others.
    is_one_total = other_totals <= ({wanted} if tax else set())
    if currency != "INR":
        return _with(result, adds_up=is_one_total and tax == ZERO)
    if tax == ZERO:
        # No GST line. A page that still speaks of GST amounts was not understood.
        speaks_of_gst = has_gst_number or bool(page.all_rates())
        items = wanted in printed
        return _with(result, adds_up=is_one_total and items and not speaks_of_gst)
    rates_fit = _rates_fit(wanted, taxes, page, may_round_to_rupee=True)
    is_named = wanted in named or wanted in printed or rates_fit
    is_legal = rates_fit or (
        wanted in named and not page.all_rates() and _is_a_legal_rate(tax, wanted)
    )
    fits = sums["cgst"] == sums["sgst"] and not (sums["igst"] and sums["cgst"])
    return _with(
        result,
        adds_up=is_one_total and is_named and is_legal and fits and abs(round_off) < 1,
        rates_proven=rates_fit,
    )


def _with(result: _Sum, **changes: Any) -> _Sum:
    return _Sum(**{**result.__dict__, **changes})


def _is_a_legal_rate(tax: Decimal, taxable: Decimal) -> bool:
    """For a page without any printed rate: the GST has to be one of the legal rates, exactly."""
    return any(abs(tax - taxable * rate / 100) <= PAISA * 2 for rate in STANDARD_GST_SLABS_PCT)


def _rates_fit(
    taxable: Decimal, taxes: _Taxes, page: _Page, *, may_round_to_rupee: bool = False
) -> bool:
    """Every GST line, divided by its own rate, gives its part of the value. The parts add up.

    Some suppliers round each GST line to a whole rupee. That is only allowed for on a digital
    bill: on a photo it would hide a misread figure.
    """
    lines = taxes["igst"] or taxes["cgst"]
    parts = 1 if taxes["igst"] else 2
    if taxable <= ZERO or not lines:
        return False
    if all(rate for _, rate in lines):
        value = sum((amount * 100 / rate for amount, rate in lines if rate), ZERO)
        steps = [HALF_A_RUPEE if may_round_to_rupee and one % 1 == 0 else PAISA for one, _ in lines]
        far_off = sum(
            (step * 100 / rate for step, (_, rate) in zip(steps, lines, strict=True) if rate), PAISA
        )
        if abs(value - taxable) <= far_off:
            return True
    printed = page.all_rates()
    whole = sum((amount for amount, _ in lines), ZERO) * parts * 100 / taxable
    slack = PAISA * 100 * parts * max(1, len(lines)) * 3 / taxable
    if any(abs(whole - rate) <= slack for rate in printed):
        return True
    if len(printed) < 2:
        return False
    # Two rates in one GST line: each item row then prints its own value, rate and GST.
    value, found = ZERO, ZERO
    seen: set[int] = set()
    for one in _priced(page.rows):
        if one.row in seen:
            continue
        row = page.rows[one.row - page.rows[0][0].row]
        amounts = [_amount(match).value for cell in row if (match := _MONEY_RE.match(cell.text))]
        rates = page.rates_on(one.row - page.rows[0][0].row)
        if len(rates) != 1 or len(amounts) < 2:
            continue
        for base in amounts:
            gst = base * rates[0] / 100
            # The row prints its GST, or its value with the GST added.
            if any(min(abs(gst - other), abs(base + gst - other)) <= PAISA for other in amounts):
                value, found = value + base, found + gst
                seen.add(one.row)
                break
    return abs(value - taxable) <= PAISA and abs(found - whole * taxable / 100) <= PAISA * 5


def gst_fits_printed_rates(text: str, taxable: Decimal, *, cgst: Decimal, igst: Decimal) -> bool:
    """The same proof for a page that is only text, such as the words of a photo."""
    rows = [
        [Cell(line.strip(), 0, len(line), number, 1)]
        for number, line in enumerate(text.splitlines())
        if line.strip()
    ]
    if not rows:
        return False
    page = _Page(rows, own_name="", own_gstin="")
    taxes = _tax_readings(page, _priced(rows))[0]
    lines = taxes["igst"] if igst else taxes["cgst"]
    is_same_gst = sum((amount for amount, _ in lines), ZERO) == (igst or cgst)
    return bool(lines) and is_same_gst and _rates_fit(taxable, taxes, page)


# --- the whole bill ------------------------------------------------------------------------------


def _is_credit_note(page: _Page) -> bool:
    """The words stand alone as a heading, wherever the design puts its heading."""
    top = page.rows[: max(8, len(page.rows) // 2)]
    return is_credit_note_title(page.text) or any(
        re.fullmatch(
            r"\W*(?:document\s+type\W+)?(?:gst\s+|tax\s+)?credit\s+note\W*",
            cell.text,
            re.IGNORECASE,
        )
        for row in top
        for cell in row
    )


def read_printed_bill(rows: Sequence[Row], *, own_name: str, own_gstin: str) -> PrintedBill | None:
    """The bill on these lines, or None for an empty page. Look at ``proven`` before using it."""
    if not rows:
        return None
    page = _Page(rows, own_name=own_name, own_gstin=own_gstin)
    is_credit_note = _is_credit_note(page)
    gst_number, gst_is_sure, buyer_is_us = _gst_numbers(page)
    name, name_is_sure = _seller(page, gst_number)
    number, against, number_is_sure = _bill_number(page, is_credit_note=is_credit_note)
    day = _bill_date(page)
    code, words = _what_was_bought(page)
    amounts = _solve(page, has_gst_number=bool(gst_number))
    checks: tuple[tuple[str, bool], ...] = (
        ("supplier", name_is_sure),
        ("GST number", gst_is_sure and gst_number != page.own_gstin or not gst_number),
        ("bill number", number_is_sure),
        ("date", day is not None),
        ("amounts", amounts.adds_up),
    )
    is_foreign = amounts.currency != "INR"
    return PrintedBill(
        vendor_name=name,
        vendor_gstin=gst_number,
        invoice_no=number,
        invoice_date=day,
        hsn_or_sac=code,
        description=words,
        currency=amounts.currency,
        foreign_amount=amounts.total if is_foreign else ZERO,
        taxable=ZERO if is_foreign else amounts.taxable,
        cgst=amounts.cgst,
        sgst=amounts.sgst,
        igst=amounts.igst,
        round_off=amounts.round_off,
        total=ZERO if is_foreign else amounts.total,
        is_credit_note=is_credit_note,
        against=against,
        rates_proven=amounts.rates_proven,
        buyer_is_us=buyer_is_us,
        other_buyer=_other_buyer(page),
        reverse_charge=said[1].lower().startswith("y") if (said := _RCM_RE.search(page.text)) else None,
        doubts=tuple(what for what, is_right in checks if not is_right),
    )



def read_pdf_bill(pdf_bytes: bytes, *, own_name: str, own_gstin: str) -> PrintedBill | None:
    return read_printed_bill(pdf_rows(pdf_bytes), own_name=own_name, own_gstin=own_gstin)
