"""One PDF that holds several bills, taken apart into one PDF for each bill.

Supplier websites and accountants join bills into a single file. Read as one bill, such a file
gives the number of the first bill and the amount of the last, and the others are lost.
"""

from __future__ import annotations

import io
import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass

import pdfplumber

from src.ingest import page_reader
from src.ingest.bill_layout import Row, bill_number_on, page_rows, read_printed_bill
from src.ingest.invoice_qr import read_invoice_codes

log = logging.getLogger(__name__)

MAX_PAGES = 400
_NOT_IN_A_FILENAME_RE = re.compile(r"[^A-Za-z0-9_.\-]+")


@dataclass(frozen=True)
class SingleBill:
    invoice_no: str
    pdf_bytes: bytes

    def filename(self, joined: str) -> str:
        """The name of the joined file with this bill's number in it."""
        stem = re.sub(r"\.pdf$", "", joined, flags=re.IGNORECASE)
        return f"{stem} - {_NOT_IN_A_FILENAME_RE.sub('-', self.invoice_no)}.pdf"


@dataclass
class _Part:
    invoice_no: str
    pages: list[int]


def _amount_is_printed(rows: Sequence[Row]) -> bool:
    seen = read_printed_bill(rows, own_name="", own_gstin="")
    return seen is not None and bool(seen.total or seen.foreign_amount)


def _parts(numbers: Sequence[str], pages: Sequence[Sequence[Row]]) -> list[_Part]:
    """Which pages belong together. A new bill has its own number and its own amount.

    A page without a number, or with a number but no amount, goes on with the bill before it.
    """
    parts: list[_Part] = []
    for place, number in enumerate(numbers):
        is_new = bool(number) and (not parts or number != parts[-1].invoice_no)
        if is_new and parts and pages[place]:
            following = [place]
            while following[-1] + 1 < len(numbers) and numbers[following[-1] + 1] in {"", number}:
                following.append(following[-1] + 1)
            is_new = _amount_is_printed([row for one in following for row in pages[one]])
        if is_new and parts and not parts[0].invoice_no:
            parts[0] = _Part(number, [*parts[0].pages, place])  # a cover page before the first
        elif is_new or not parts:
            parts.append(_Part(number, [place]))
        else:
            parts[-1].pages.append(place)
    return parts


def split_joined_bills(pdf_bytes: bytes) -> list[SingleBill]:
    """One PDF for each bill in this file. Empty when it holds one bill, or cannot be opened."""
    try:
        with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
            if not 2 <= len(pdf.pages) <= MAX_PAGES:
                return []
            pages: list[list[Row]] = []
            for page in pdf.pages:
                pages.append(page_rows(page, start=0))
                page.close()  # a long file would otherwise fill the memory
        numbers = [bill_number_on(rows) if rows else "" for rows in pages]
        if not any(pages):
            numbers = _numbers_in_codes(pdf_bytes, len(pages))
        parts = _parts(numbers, pages)
        if len(parts) < 2 or len({one.invoice_no for one in parts}) != len(parts):
            return []
        files = page_reader.pick_pages(pdf_bytes, [one.pages for one in parts])
    except Exception as exc:  # a damaged or locked file: the reading itself says so
        log.warning("Could not look for joined bills: %s", type(exc).__name__)
        return []
    return [SingleBill(one.invoice_no, raw) for one, raw in zip(parts, files, strict=True)]


def _numbers_in_codes(pdf_bytes: bytes, count: int) -> list[str]:
    """For scans: the bill number in the government's QR code on each page."""
    numbers = []
    for page in page_reader.pick_pages(pdf_bytes, [[place] for place in range(count)]):
        codes = read_invoice_codes(page, "application/pdf")
        numbers.append(codes[0].invoice_no if len(codes) == 1 else "")
    return numbers
