"""Say what a dropped file is from what is inside it, before anything is saved.

Free rules only: no AI and no network. A spreadsheet is first matched to a kind by its columns and
then confirmed with the same header rule the reader of that kind uses, so a file that is sorted
here can also be read. The name of the file only helps when two shops use the same columns.
"""

from __future__ import annotations

import csv
import io
import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import PurePath
from typing import Any

from src.ingest import marketplace_csv, quick_commerce_csv
from src.ingest.bank_csv import detect_bank_csv_format
from src.ingest.document_screen import (
    has_prompt_injection_pattern,
    screen_document_for_gst_relevance,
)
from src.ingest.excel_xlsx import ExcelParseError, spreadsheet_bytes_to_csv
from src.ingest.external_invoices_csv import _recognize_invoice_header
from src.ingest.gstr2b_excel import gstr2b_workbook_to_json, is_gstr2b_workbook
from src.ingest.purchase_bills import MAX_UPLOAD_BYTES, inspect_pdf_bytes
from src.ingest.razorpay_csv import RAZORPAY_KNOWN_COLUMNS, RAZORPAY_REQUIRED
from src.ingest.sales_files import SalesFileError, read_csv_rows
from src.ingest.shiprocket_csv import SHIPROCKET_KNOWN_COLUMNS, SHIPROCKET_REQUIRED
from src.ingest.shopify_csv import SHOPIFY_KNOWN_COLUMNS, SHOPIFY_REQUIRED

# What to do with the file.
ADD = "add"
CHECK = "check"
SKIP = "skip"

BILL = "bill"
GSTR2B = "gstr2b"
SHOPIFY_CATALOG = "shopify_catalog"
SHOPIFY_ORDERS = "shopify_orders"
COURIER = "courier"
GATEWAY_PAYOUT = "gateway_payout"
MARKETPLACE_SALES = "marketplace_sales"
MARKETPLACE_PAYOUT = "marketplace_payout"
INVOICE_NUMBERS = "invoice_numbers"
BANK = "bank"
OWN_SALES_INVOICE = "own_sales_invoice"
NOT_NEEDED = "not_needed"
UNKNOWN = "unknown"

CHANNEL_NAMES: dict[str, str] = {
    "amazon_in": "Amazon",
    "flipkart": "Flipkart",
    "blinkit_b2b_po": "Blinkit",
    "zepto_b2b_po": "Zepto",
    "meesho": "Meesho",
    "nykaa": "Nykaa",
}
OWN_SALES_REASON = (
    "Your own sales invoice. Sales are already counted from your store and marketplace files."
)
GSTR2B_EXCEL_REASON = (
    "This looks like GSTR-2B, but not as the GST portal makes it. Download it from the portal "
    "again, as Excel or JSON, and add that file."
)
STATEMENT_PDF_REASON = (
    "This is a statement as a PDF. Download it from your bank as Excel or CSV and add that file."
)
UNKNOWN_COLUMNS_REASON = (
    "Lemon does not know the columns in this file. Export it again from the app it came from, "
    "with all columns."
)
NO_MARKETPLACE_REASON = (
    "This file does not say which marketplace it is from. Put the marketplace's name in the "
    "file name and add it again."
)
DAMAGED_REASON = "This file is damaged or was cut short. Download it again and add the new copy."

_HEADER_LINES = 40
_CHANNEL_WORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("blinkit_b2b_po", ("blinkit", "hands on trades", "grofers")),
    ("zepto_b2b_po", ("zepto", "kiranakart")),
    ("meesho", ("meesho",)),
    ("nykaa", ("nykaa",)),
    ("flipkart", ("flipkart",)),
    ("amazon_in", ("amazon",)),
)
_SYSTEM_FILES = frozenset({".ds_store", "thumbs.db", "desktop.ini"})


@dataclass(frozen=True)
class SortedFile:
    kind: str
    group: str  # ADD, CHECK or SKIP
    reason: str = ""  # why it is skipped, or what the founder can do about it
    channel: str = ""  # one of CHANNEL_NAMES for marketplace files
    text: str = ""  # the table as CSV, the JSON, or the words of a PDF
    sheet_note: str = ""


def _too_big(label: str) -> SortedFile:
    return SortedFile(
        UNKNOWN, CHECK, f"This {label} is larger than 10 MB. Save a smaller copy and add that."
    )


def sort_file(
    filename: str, raw: bytes, *, brand_name: str = "", brand_gstin: str = ""
) -> SortedFile:
    """Return what the file is, and whether it is added, skipped or needs a check."""
    name = PurePath((filename or "").replace("\\", "/")).name
    low = name.lower()
    if low in _SYSTEM_FILES or low.startswith(("._", "~$")):
        return SortedFile(NOT_NEEDED, SKIP, "A hidden file your computer made. Nothing to add.")
    if not raw.strip():
        return SortedFile(UNKNOWN, CHECK, "This file is empty. Export it again and add the new copy.")

    if raw.lstrip()[:5] == b"%PDF-" or low.endswith(".pdf"):
        return _sort_pdf(name, raw, brand_name=brand_name, brand_gstin=brand_gstin)
    if _is_picture(raw):
        return _too_big("picture") if len(raw) > MAX_UPLOAD_BYTES else SortedFile(BILL, ADD)
    if low.endswith((".heic", ".heif")) or raw[4:12] in {b"ftypheic", b"ftypheix", b"ftypmif1"}:
        return SortedFile(
            UNKNOWN, CHECK, "Lemon cannot open this iPhone photo format. Save it as JPG and add that."
        )
    if low.endswith((".docx", ".doc")):
        return SortedFile(
            UNKNOWN, CHECK, "Lemon does not read Word files. Save it as a PDF and add that."
        )
    if low.endswith(".zip"):
        return SortedFile(UNKNOWN, CHECK, "Unzip it first, then drop the folder here.")

    is_workbook = raw.startswith((b"PK\x03\x04", b"\xd0\xcf\x11\xe0"))
    if is_workbook and is_gstr2b_workbook(raw):
        try:
            return SortedFile(GSTR2B, ADD, text=gstr2b_workbook_to_json(raw))
        except ExcelParseError as exc:
            return SortedFile(GSTR2B, CHECK, str(exc))
    if is_workbook or low.endswith((".xls", ".xlsx")):
        try:
            sheet = spreadsheet_bytes_to_csv(raw)
        except ExcelParseError as exc:
            return SortedFile(UNKNOWN, CHECK, str(exc))
        note = (
            f"Sheet: {sheet.sheet_name}"
            if sheet.sheet_name and len(sheet.sheet_names) > 1
            else ""
        )
        return _sort_table(name, sheet.csv_text, sheet_note=note)

    text = _decode(raw)
    if text is None:
        return SortedFile(NOT_NEEDED, SKIP, "Lemon does not read this kind of file.")
    if text.lstrip()[:1] in {"{", "["} or low.endswith(".json"):
        return _sort_json(text)
    if low.endswith((".csv", ".tsv")):
        return _sort_table(name, text)
    table = _sort_table(name, text)
    if table.group == ADD and (table.kind != BANK or _reads_like_a_statement(text)):
        return table
    return _sort_words(name, text, brand_name=brand_name, brand_gstin=brand_gstin)


def _is_picture(raw: bytes) -> bool:
    return raw.startswith((b"\xff\xd8\xff", b"\x89PNG\r\n")) or (
        raw[:4] == b"RIFF" and raw[8:12] == b"WEBP"
    )


def _decode(raw: bytes) -> str | None:
    """The file as text, or None for a program, a video or any other file without words."""
    if raw[:2] in {b"\xff\xfe", b"\xfe\xff"}:
        return raw.decode("utf-16", errors="replace")
    if b"\x00" in raw[:4096]:
        return None
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return raw.decode("cp1252", errors="replace")


# --- PDFs and typed text ---------------------------------------------------------------------


def _sort_pdf(name: str, raw: bytes, *, brand_name: str, brand_gstin: str) -> SortedFile:
    if len(raw) > MAX_UPLOAD_BYTES:
        return _too_big("PDF")
    text, _pages, locked = inspect_pdf_bytes(raw)
    if locked:
        return SortedFile(
            UNKNOWN, CHECK, "This PDF has a password. Save a copy without the password and add that."
        )
    if not text.strip():
        return SortedFile(BILL, ADD)  # a scan: the bill reader looks at the picture
    return _sort_words(name, text, brand_name=brand_name, brand_gstin=brand_gstin)


def _sort_words(name: str, text: str, *, brand_name: str, brand_gstin: str) -> SortedFile:
    if has_prompt_injection_pattern(text):
        # Never skipped quietly: the bill rules stop it where the founder can see it.
        return SortedFile(BILL, ADD, text=text)
    seen = screen_document_for_gst_relevance(
        filename=name,
        raw_text=text,
        brand_name=brand_name,
        brand_gstin=brand_gstin,
        founder_chose_file=True,
    )
    if seen.is_relevant_gst_invoice:
        return SortedFile(BILL, ADD, text=text)
    if seen.document_kind == "own_sales_invoice":
        return SortedFile(OWN_SALES_INVOICE, SKIP, OWN_SALES_REASON, text=text)
    if seen.document_kind == "bank_or_card_statement":
        return SortedFile(BANK, CHECK, STATEMENT_PDF_REASON, text=text)
    if seen.document_kind == "proposal_or_quote":
        return SortedFile(NOT_NEEDED, SKIP, "A quote, not a bill. Nothing to book yet.", text=text)
    if seen.document_kind == "loan_document":
        return SortedFile(NOT_NEEDED, SKIP, "A loan paper, not a bill.", text=text)
    return SortedFile(NOT_NEEDED, SKIP, seen.skip_reason, text=text)


# --- JSON ------------------------------------------------------------------------------------


def _sort_json(text: str) -> SortedFile:
    try:
        parsed: Any = json.loads(text.lstrip("\ufeff"), parse_float=str, parse_int=str)
    except (json.JSONDecodeError, RecursionError):
        return SortedFile(UNKNOWN, CHECK, DAMAGED_REASON)
    root = parsed.get("data") if isinstance(parsed, dict) else None
    layers = [layer for layer in (parsed, root) if isinstance(layer, dict)]
    keys = {str(key).lower() for layer in layers for key in layer}
    if keys & {"docdata", "itcsumm", "cpsumm"}:
        return SortedFile(GSTR2B, ADD, text=text)
    if keys & {"products", "productvariants", "collection_registry"} or _is_product_list(parsed):
        return SortedFile(SHOPIFY_CATALOG, ADD, text=text)
    if {"gstin", "fp"} <= keys:
        return SortedFile(
            NOT_NEEDED, SKIP, "A GST return file made for filing. Lemon makes its own from your books."
        )
    return SortedFile(
        UNKNOWN,
        CHECK,
        "Lemon does not know this file. It reads GSTR-2B and the Shopify product list.",
    )


def _is_product_list(parsed: Any) -> bool:
    return (
        isinstance(parsed, list)
        and bool(parsed)
        and isinstance(parsed[0], dict)
        and "variants" in parsed[0]
    )


# --- Spreadsheets ----------------------------------------------------------------------------


def _located(recognizer: Callable[[list[str]], Any]) -> Callable[[str], bool]:
    def confirm(text: str) -> bool:
        try:
            marketplace_csv._locate_header(text, recognizer)
        except ValueError:
            return False
        return True

    return confirm


def _store_file(
    known: frozenset[str], required: tuple[tuple[str, ...], ...]
) -> Callable[[str], bool]:
    def confirm(text: str) -> bool:
        try:
            read_csv_rows(text, file_label="file", known_columns=known, required=required)
        except SalesFileError:
            return False
        return True

    return confirm


def _bank_file(text: str) -> bool:
    try:
        return bool(detect_bank_csv_format(text))
    except ValueError:
        return False


_CHANNEL_SALES = _located(quick_commerce_csv._recognize_sales_header)
_CHANNEL_PAYOUT = _located(quick_commerce_csv._recognize_settlement_header)
_SALES_READERS: dict[str, Callable[[str], bool]] = {
    "amazon_in": _located(marketplace_csv._amazon_mtr_header),
    "flipkart": _located(marketplace_csv._flipkart_sales_header),
}
_PAYOUT_READERS: dict[str, Callable[[str], bool]] = {
    "amazon_in": _located(marketplace_csv._amazon_settlement_header),
    "flipkart": _located(marketplace_csv._flipkart_settlement_header),
}
_READERS: dict[str, Callable[[str], bool]] = {
    SHOPIFY_ORDERS: _store_file(SHOPIFY_KNOWN_COLUMNS, SHOPIFY_REQUIRED),
    COURIER: _store_file(SHIPROCKET_KNOWN_COLUMNS, SHIPROCKET_REQUIRED),
    GATEWAY_PAYOUT: _store_file(RAZORPAY_KNOWN_COLUMNS, RAZORPAY_REQUIRED),
    INVOICE_NUMBERS: _located(_recognize_invoice_header),
    BANK: _bank_file,
}


def _can_read(kind: str, channel: str, text: str) -> bool:
    if kind == MARKETPLACE_SALES:
        return _SALES_READERS.get(channel, _CHANNEL_SALES)(text)
    if kind == MARKETPLACE_PAYOUT:
        return _PAYOUT_READERS.get(channel, _CHANNEL_PAYOUT)(text)
    return _READERS[kind](text)


def _sort_table(name: str, text: str, *, sheet_note: str = "") -> SortedFile:
    guesses: list[tuple[str, str]] = []
    for keys in _header_candidates(text):
        for guess in _guesses(keys, name, text):
            if guess not in guesses:
                guesses.append(guess)
    if ("bank", "") != (guesses[0] if guesses else None) and _is_gstr2b_sheet(name, text):
        return SortedFile(GSTR2B, CHECK, GSTR2B_EXCEL_REASON, sheet_note=sheet_note)
    for kind, channel in guesses:
        if _can_read(kind, channel, text):
            if kind == MARKETPLACE_PAYOUT and not channel:
                # The other files dropped with it can still tell, by order number.
                return SortedFile(
                    kind, CHECK, NO_MARKETPLACE_REASON, text=text, sheet_note=sheet_note
                )
            return SortedFile(kind, ADD, channel=channel, text=text, sheet_note=sheet_note)

    channel = _named_channel(name, text)
    for kind in (MARKETPLACE_SALES, MARKETPLACE_PAYOUT):
        if channel and _can_read(kind, channel, text):
            return SortedFile(kind, ADD, channel=channel, text=text, sheet_note=sheet_note)
    if _CHANNEL_SALES(text):
        return SortedFile(
            MARKETPLACE_SALES,
            CHECK,
            NO_MARKETPLACE_REASON,
            text=text,
            sheet_note=sheet_note,
        )
    return SortedFile(UNKNOWN, CHECK, UNKNOWN_COLUMNS_REASON, text=text, sheet_note=sheet_note)


def _header_candidates(text: str) -> list[set[str]]:
    """The cells of each of the first lines. Bank and shop files often start with a title."""
    head = "\n".join(text.lstrip("\ufeff").splitlines()[:_HEADER_LINES])
    rows: list[set[str]] = []
    for delimiter in (",", "\t", ";"):
        try:
            for row in csv.reader(io.StringIO(head), delimiter=delimiter):
                keys = {marketplace_csv._normalize_header(cell) for cell in row} - {""}
                if len(keys) >= 2:
                    rows.append(keys)
        except csv.Error:
            continue
    return rows


def _named_channel(name: str, text: str) -> str:
    """The marketplace named in the file name, or else in the first lines of the file."""
    for place in (name.lower(), text[:1500].lower()):
        for channel, words in _CHANNEL_WORDS:
            if any(word in place for word in words):
                return channel
    return ""


def _payout_channel(keys: set[str], name: str, text: str) -> str:
    """The marketplace that paid, or "" when the file does not say."""
    named = _named_channel(name, text)
    if named:
        return named
    if keys & {"sub order no", "sub order num", "sub order number"}:
        return "meesho"
    if keys & {"amount type", "amount description", "product sales", "fba fees"}:
        return "amazon_in"
    if keys & {"order item id", "marketplace fee", "order item value", "neft id"}:
        return "flipkart"
    return ""


def _guesses(keys: set[str], name: str, text: str) -> list[tuple[str, str]]:
    """What this header row can be, best guess first."""

    def has(*names: str) -> bool:
        return any(one in keys for one in names)

    found: list[tuple[str, str]] = []
    sub_order = has("sub order no", "sub order num", "sub order number")
    taxable = has("taxable value", "total taxable sale value", "tax exclusive gross")
    if has("final settlement amount") and sub_order and not taxable:
        found.append((MARKETPLACE_PAYOUT, "meesho"))
    elif has("end customer state new", "end customer state", "total taxable sale value") or (
        sub_order and taxable
    ):
        found.append((MARKETPLACE_SALES, "meesho"))
    invoice = has(
        "invoice code", "invoice number", "invoice no", "tax invoice no", "gst invoice no"
    )
    if invoice and not taxable and not has("financial status", "lineitem name"):
        if has(
            "display order code", "sale order code", "reference code", "marketplace order id",
            "order name", "shopify order id", "shopify order name",
        ):
            found.append((INVOICE_NUMBERS, ""))
    if has("entity id", "settlement utr") or (
        has("payment id") and has("amount", "gross amount") and has("fee", "gateway fee")
    ):
        found.append((GATEWAY_PAYOUT, ""))
    if has("awb code", "awb", "waybill", "channel order id", "remitted amount"):
        found.append((COURIER, ""))
    if has("name", "order id", "id") and (
        has("financial status", "shipping province", "lineitem name")
        or (has("taxes") and has("total") and has("created at", "paid at", "order date"))
    ):
        found.append((SHOPIFY_ORDERS, ""))
    if has("blinkit gstin", "hands on trades gstin", "blinkit po"):
        found.append((MARKETPLACE_SALES, "blinkit_b2b_po"))
    if has("zepto gstin", "kiranakart gstin", "zepto po", "dark store state"):
        found.append((MARKETPLACE_SALES, "zepto_b2b_po"))
    if has("nykaa gstin", "nykaa order no"):
        found.append((MARKETPLACE_SALES, "nykaa"))
    if has("invoice date", "buyer invoice date") and (
        taxable or has("principal amount basis", "tax exclusive gross amount")
    ):
        named = _named_channel(name, text)
        if named not in {"", "amazon_in", "flipkart"}:
            found.append((MARKETPLACE_SALES, named))
        elif has("fsn", "event type", "order item id", "buyer invoice date", "buyer invoice id"):
            found.append((MARKETPLACE_SALES, "flipkart"))
        elif has(
            "tax exclusive gross", "transaction type", "shipment id", "ship from state",
            "ship to state", "warehouse id",
        ):
            found.append((MARKETPLACE_SALES, "amazon_in"))
    if (
        (has("amount type", "amount description") and has("amount"))
        or (has("settlement id") and has("transaction type") and has("amount"))
        or (has("product sales") and has("selling fees", "fba fees", "total"))
        or (has("order id") and has("bank settlement value", "settlement value"))
        or (has("net payout", "net settlement", "net paid") and not taxable)
    ):
        found.append((MARKETPLACE_PAYOUT, _payout_channel(keys, name, text)))
    if has(
        "date", "txn date", "transaction date", "trans date", "tran date", "posting date",
        "post date", "value date", "value dt", "val date", "val dt",
    ):
        found.append((BANK, ""))
    return found


def _is_gstr2b_sheet(name: str, text: str) -> bool:
    """One sheet of GSTR-2B, or a copy made by another program. The portal's own is read before."""
    head = text[:3000].lower()
    return bool(re.search(r"gstr-?\s?2b", f"{name.lower()} {head}")) and bool(
        re.search(r"itc|supplier", head)
    )


def _reads_like_a_statement(text: str) -> bool:
    """A typed bill can have a date and an amount too. A statement also has a balance."""
    head = text[:6000].lower()
    return "balance" in head and any(
        word in head for word in ("narration", "description", "particulars", "remarks")
    )
