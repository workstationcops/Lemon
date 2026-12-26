"""The QR code that the government signs for an e-invoice, read on this computer.

Larger suppliers must print it. It holds the GST numbers of both sides, the bill number, the date
and the total as they were registered, so nobody can misread them. That makes it a free and exact
second reader for a scan, a photo or a PDF.

It does not prove that a bill is genuine: Lemon does not check the government's signature. So a
code never overrules what the page clearly says. When the two differ, the founder looks.
"""

from __future__ import annotations

import base64
import binascii
import json
import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from src.ingest import page_reader, second_look
from src.ingest.second_look import INVOICE_DATE, INVOICE_NO, TOTAL, VENDOR_GSTIN
from src.schemas.bills import PurchaseBillDraft

log = logging.getLogger(__name__)

ZERO = Decimal("0.00")
ONE = Decimal("1.00")
DAYS_APART = 3
_DOTS_PER_INCH = (200, 300)  # a small code on a clean page needs the finer picture


@dataclass(frozen=True)
class InvoiceCode:
    supplier_gstin: str
    buyer_gstin: str
    invoice_no: str
    invoice_date: date
    total: Decimal
    is_credit_note: bool

    @property
    def details(self) -> dict[str, Any]:
        return {
            INVOICE_NO: self.invoice_no,
            INVOICE_DATE: self.invoice_date,
            TOTAL: self.total,
            VENDOR_GSTIN: self.supplier_gstin,
        }


def parse_code(text: str) -> InvoiceCode | None:
    """The bill inside a signed code, or None for any other QR code, such as one for paying."""
    parts = text.strip().split(".")
    if len(parts) != 3:
        return None
    try:
        body = json.loads(
            base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4)), parse_float=Decimal
        )
        data = body["data"]
        if isinstance(data, str):
            data = json.loads(data, parse_float=Decimal)
        code = InvoiceCode(
            supplier_gstin=str(data["SellerGstin"]).strip().upper(),
            buyer_gstin=str(data.get("BuyerGstin") or "").strip().upper(),
            invoice_no=str(data["DocNo"]).strip(),
            invoice_date=datetime.strptime(str(data["DocDt"]).strip(), "%d/%m/%Y").date(),
            total=Decimal(str(data["TotInvVal"])).quantize(ZERO),
            is_credit_note=str(data.get("DocTyp") or "").strip().upper() == "CRN",
        )
    except (binascii.Error, ValueError, KeyError, TypeError, AttributeError, InvalidOperation):
        return None
    return code if code.invoice_no and code.total > ZERO else None


def read_invoice_codes(file_bytes: bytes, mime_type: str) -> tuple[InvoiceCode, ...]:
    """Every different bill among the codes on the first pages. Empty when there is none."""
    found: dict[InvoiceCode, None] = {}
    kind = (mime_type or "").strip().lower()
    try:
        import zxingcpp

        for dots in _DOTS_PER_INCH if kind == "application/pdf" else _DOTS_PER_INCH[:1]:
            for page in page_reader.pages(file_bytes, kind, dots_per_inch=dots):
                for seen in zxingcpp.read_barcodes(page.convert("L")):
                    code = parse_code(seen.text)
                    if code is not None:
                        found[code] = None
            if found:
                break
    except Exception as exc:  # a damaged file or a missing part must never stop a bill
        log.warning("The QR reader could not read a page: %s", type(exc).__name__)
    return tuple(found)


def _shown(value: Any) -> str:
    return f"{value:%d-%m-%Y}" if isinstance(value, date) else str(value or "")


def _is_same(detail: str, read: Any, coded: Any) -> bool:
    if detail == TOTAL:
        return bool(abs(read - coded) < ONE)  # one of the two may be before rounding off
    if detail == INVOICE_NO:
        # The government's site takes no number that starts with a zero, a dash or a slash.
        one, two = ("".join(c for c in text.upper() if c.isalnum()) for text in (read, coded))
        return one.lstrip("0") == two.lstrip("0")
    return bool(read == coded)


def _code_of(draft: PurchaseBillDraft, codes: Sequence[InvoiceCode]) -> InvoiceCode | None:
    """The code of this bill. A file with several bills has one for each."""
    if len(codes) == 1:
        return codes[0]
    same = [one for one in codes if _is_same(INVOICE_NO, draft.invoice_no, one.invoice_no)]
    return same[0] if len(same) == 1 else None


def check_with_code(
    draft: PurchaseBillDraft,
    codes: Sequence[InvoiceCode],
    *,
    page_lines: Callable[[], Sequence[str]],
    is_valid_gstin: Callable[[str], bool],
    own_gstin: str = "",
) -> PurchaseBillDraft:
    """Compare a reading with the code on the same bill, and put right what was misread.

    A detail that differs is taken from the code when nothing was read, or when the page shows it
    too. So is a date a few days off, when the number, the total and the supplier are the same.
    Otherwise the page and the code say different things, and the detail stays open.
    """
    code = _code_of(draft, [one for one in codes if is_valid_gstin(one.supplier_gstin)])
    if code is None or draft.tampered or draft.usd_amount > ZERO:
        return draft
    read: Mapping[str, Any] = {detail: getattr(draft, detail) for detail in code.details}
    updates: dict[str, Any] = {}
    unconfirmed = dict(draft.unconfirmed)
    is_this_bill = all(
        _is_same(detail, read[detail], code.details[detail])
        for detail in (INVOICE_NO, TOTAL, VENDOR_GSTIN)
    )
    for detail, coded in code.details.items():
        if _is_same(detail, read[detail], coded):
            continue
        says_nothing = not read[detail] or (
            detail == VENDOR_GSTIN and not is_valid_gstin(read[detail])
        )
        # Some suppliers print the day after the one they registered. The GST portal goes by
        # the registered day, also for the month of the credit.
        is_near = (
            detail == INVOICE_DATE
            and is_this_bill
            and bool(read[detail])
            and abs((read[detail] - coded).days) <= DAYS_APART
        )
        if says_nothing or is_near or second_look.is_on_page(detail, coded, page_lines()):
            updates[detail] = coded
        else:
            unconfirmed[detail] = _shown(coded)
    corrected = {detail: _shown(read[detail]) for detail in updates}
    if VENDOR_GSTIN not in unconfirmed:
        updates["gstin_from_photo"] = False  # exact now, so it is not looked up elsewhere
    own = own_gstin.strip().upper()
    if own and code.buyer_gstin:
        updates["buyer_gstin_on_bill"] = code.buyer_gstin == own
        if code.buyer_gstin == own:
            updates["company_on_bill"] = True
    return draft.model_copy(
        update={
            **updates,
            "is_credit_note": draft.is_credit_note or code.is_credit_note,
            "unconfirmed": unconfirmed,
            "qr_details": {detail: _shown(coded) for detail, coded in code.details.items()},
            "qr_corrected": corrected,
        }
    )


def works() -> bool:
    """Make a code on the spot and read it. The packed app is tested with this."""
    import io

    import zxingcpp
    from PIL import Image

    bill = {
        "SellerGstin": "27AABCL1234C1Z4",
        "DocNo": "LEMON-1",
        "DocDt": "01/12/2026",
        "TotInvVal": 118,
    }
    signed = base64.urlsafe_b64encode(json.dumps({"data": json.dumps(bill)}).encode()).decode()
    drawn = zxingcpp.create_barcode(f"e30.{signed.rstrip('=')}.c2ln", zxingcpp.BarcodeFormat.QRCode)
    raw = io.BytesIO()
    Image.fromarray(drawn.to_image(scale=4)).save(raw, "PNG")
    return [one.invoice_no for one in read_invoice_codes(raw.getvalue(), "image/png")] == ["LEMON-1"]
