"""Papers as a first real month brought them: joined PDFs, receipts, GSTR-2B in Excel.

They are laid out like the real ones. Every name, number and amount on them is invented.
"""

from __future__ import annotations

import io
import zipfile
from collections.abc import Sequence
from datetime import date
from decimal import Decimal
from typing import Any
from xml.sax.saxutils import escape

import pypdfium2

from checks.bill_pages import Sheet
from checks.made_up_month import BRAND, BRAND_GSTIN, gstin
from src.ai.fx_rates import FxRateQuote

PRINTER = gstin("27", "AABCM6101K")
ADS = gstin("06", "AABCA7702L")
PRINTER_NAME = "MORNING PRINT STUDIO PRIVATE LIMITED"


def joined(*files: bytes) -> bytes:
    """Several PDFs behind each other in one file, as supplier websites give them."""
    whole = pypdfium2.PdfDocument.new()
    for raw in files:
        with pypdfium2.PdfDocument(raw) as one:
            whole.import_pages(one)
    out = io.BytesIO()
    whole.save(out)
    return out.getvalue()


def print_bill(
    number: str = "MP/PRD/101",
    *,
    taxable: str = "1263.00",
    gst: str = "31.58",
    both: str = "63.15",
    total: str = "1326.15",
    rate: str = "2.5%",
    day: str = "2026-12-05",
) -> Sheet:
    """GST in columns, the amounts repeated below them, and the seller's own rounding."""
    sheet = Sheet()
    sheet.text("TAX INVOICE", x=235, size=12)
    sheet.row((28, PRINTER_NAME), (393, "Invoice Details"))
    sheet.row((28, "Maharashtra, India"), (397, f"Invoice Date: {day}"))
    sheet.row((28, f"GSTIN {PRINTER}"), (397, f"Invoice Number: {number}"))
    sheet.text("Bill To / Ship To", x=28)
    sheet.text(f"Brand Name: {BRAND}", x=28)
    sheet.text(f"GST Number: {BRAND_GSTIN}", x=28)
    sheet.row((54, "Item Description"), (303, "HSN"), (376, "Quantity"), (445, "Rate"), (503, "Amount"))
    sheet.row((54, "Oversized tee (240 GSM)"), (303, "610910"), (376, "1"), (445, taxable), (503, taxable))
    sheet.row(
        (45, "Description"), (176, "Taxable Value"), (259, "CGST %"), (315, "CGST Amt"),
        (382, "SGST %"), (437, "SGST Amt"), (503, "Total Tax"),
    )  # fmt: skip
    sheet.row(
        (45, "Products (HSN: 610910)"), (176, taxable), (259, rate), (315, gst), (382, rate),
        (437, gst), (503, both),
    )  # fmt: skip
    sheet.row((326, "Tax Amount:"), (485, both))
    sheet.row((326, "Amount before Tax:"), (474, taxable))
    sheet.row((326, "Total Amount:"), (467, total))
    sheet.row((28, "Thanks for your business."), (397, f"For {PRINTER_NAME}"))
    return sheet


def dollar_page(
    title: str = "Invoice", number: str = "QX7-0041", *, paid: str = "", total: str = "$6.00"
) -> Sheet:
    """A software company abroad: a coupon comes off between the subtotal and the total."""
    sheet = Sheet()
    sheet.text(title, x=30, size=16)
    sheet.row((30, "Invoice number"), (104, number))
    if paid:
        sheet.text(f"Receipt number {paid}", x=30)
        sheet.row((30, "Date paid"), (104, "December 4, 2026"))
    else:
        sheet.row((30, "Date of issue"), (104, "December 4, 2026"))
    sheet.row((30, "Pixelroom AI, Inc."), (251, "Bill to"))
    sheet.row((30, "12 Harbour Street"), (251, BRAND))
    sheet.row((30, "United States"), (251, f"IN GST {BRAND_GSTIN}"))
    sheet.row((30, "Description"), (376, "Qty"), (421, "Unit price"), (492, "Tax"), (547, "Amount"))
    sheet.row((30, "Credits"), (366, "1,200"), (432, "$0.01"), (485, "0%"), (553, "$12.00"))
    sheet.row((306, "Subtotal"), (553, "$12.00"))
    sheet.row((306, "HALF50 (50% off)"), (553, "-$6.00"))
    sheet.row((306, "Total"), (558, total))
    sheet.row((306, "Amount paid" if paid else "Amount due"), (535, f"{total} USD"))
    return sheet


def dollar_at_90(as_of: date | None, currency: str = "USD") -> FxRateQuote:
    day = as_of or date(2026, 12, 4)
    return FxRateQuote(
        rate=Decimal("90"), requested_date=day, effective_date=day, source_label="Made-up rate",
        is_live_reference=True,
    )  # fmt: skip


# --- GSTR-2B in Excel ----------------------------------------------------------------------------

_MAIN = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_LINKS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"


def workbook(sheets: Sequence[tuple[str, Sequence[Sequence[Any]]]]) -> bytes:
    """An Excel file with these sheets. A cell is None, a text, or ("n", "12.5") for a number."""

    def cell(place: str, value: Any) -> str:
        if value is None:
            return ""
        if isinstance(value, tuple):
            return f'<c r="{place}"><v>{value[1]}</v></c>'
        return f'<c r="{place}" t="inlineStr"><is><t>{escape(value)}</t></is></c>'

    def column(number: int) -> str:
        return (chr(64 + number // 26) if number >= 26 else "") + chr(65 + number % 26)

    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as file:
        names = "".join(
            f'<sheet name="{escape(name)}" sheetId="{place}" r:id="r{place}"/>'
            for place, (name, _) in enumerate(sheets, 1)
        )
        file.writestr(
            "xl/workbook.xml",
            f'<workbook xmlns="{_MAIN}" xmlns:r="{_LINKS}"><sheets>{names}</sheets></workbook>',
        )
        links = "".join(
            f'<Relationship Id="r{place}" Type="{_LINKS}/worksheet" Target="worksheets/s{place}.xml"/>'
            for place in range(1, len(sheets) + 1)
        )
        file.writestr(
            "xl/_rels/workbook.xml.rels",
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            f"{links}</Relationships>",
        )
        for place, (_, rows) in enumerate(sheets, 1):
            lines = "".join(
                f'<row r="{line}">'
                + "".join(cell(f"{column(at)}{line}", value) for at, value in enumerate(row))
                + "</row>"
                for line, row in enumerate(rows, 1)
            )
            file.writestr(
                f"xl/worksheets/s{place}.xml",
                f'<worksheet xmlns="{_MAIN}"><sheetData>{lines}</sheetData></worksheet>',
            )
    return out.getvalue()


_TAXES = ["Integrated Tax(₹)", "Central Tax(₹)", "State/UT Tax(₹)", "Cess(₹)"]
B2B_HEADINGS = [
    ["GSTIN of supplier", "Trade/Legal name", "Invoice Details", None, None, None, "Place of supply",
     "Supply Attract Reverse Charge", "Taxable Value (₹)", "Tax Amount", None, None, None,
     "GSTR-1/1A/IFF/GSTR-5 Period", "GSTR-1/1A/IFF/GSTR-5 Filing Date", "ITC Availability", "Reason"],
    [None, None, "Invoice number", "Invoice type", "Invoice Date", "Invoice Value(₹)", None, None,
     None, *_TAXES],
]  # fmt: skip
_B2BA = [
    ["Original Details", None, "Revised Details"],
    ["Invoice number", "Invoice Date", "GSTIN of supplier", "Trade/Legal name", "Invoice Details",
     None, None, None, "Place of supply", "Supply Attract Reverse Charge", "Taxable Value (₹)",
     "Tax Amount", None, None, None, "Whether ITC to be reduced (Taxpayer's Input)",
     "Amount declared by taxpayer for ITC reduction", None, None, None, "Period", "Filing Date",
     "ITC Availability", "Reason"],
    [None, None, None, None, "Invoice number", "Invoice type", "Invoice Date", "Invoice Value(₹)",
     None, None, None, *_TAXES, None, *_TAXES],
]  # fmt: skip
_NOTES = [
    ["GSTIN of supplier", "Trade/Legal name", "Credit note/Debit note details", None, None, None,
     None, "Place of supply", "Supply Attract Reverse Charge", "Taxable Value (₹)", "Tax Amount",
     None, None, None, "Period", "Filing Date", "ITC Availability", "Reason"],
    [None, None, "Note number", "Note type", "Note Supply type", "Note date", "Note Value (₹)",
     None, None, None, *_TAXES],
]  # fmt: skip
_ISDA = [
    ["Original Details", None, None, "Revised Details"],
    ["ISD Document type", "Document Number", "Document date", "GSTIN of ISD", "Trade/Legal name",
     "ISD Document type", "ISD Document number", "ISD Document date", "Original Invoice Number",
     "Original invoice date", "Input tax distribution by ISD", None, None, None, "Period",
     "Filing Date", "Eligibility of ITC"],
    [None] * 10 + _TAXES,
]  # fmt: skip


def number(value: str) -> tuple[str, str]:
    return ("n", value)


def portal_workbook(
    *,
    bills: Sequence[Sequence[Any]] | None = None,
    igst: str = "4018",
    reversed_bills: Sequence[Sequence[Any]] = (),
) -> bytes:
    """GSTR-2B as the portal makes it: a sheet for each kind, dates and paise as Excel keeps them."""
    bill = [
        ADS, "FRIENDFACE INDIA", "AD041-1068", "Regular", number("46364"), number("4720.0000000000009"),
        "Maharashtra", "No", number("4000"), number("719.99999999999989"), number("0"), number("0"),
        number("0"), "December,2026", number("46367"), "Yes", None,
    ]  # fmt: skip
    refused = [*bill[:2], "AD041-1069", *bill[3:15], "No", "POS and supplier state are same"]
    amended = [
        "OLD-1", "01/12/2026", PRINTER, "MORNING PRINT STUDIO", "NEW-1", "Regular", "02/12/2026",
        number("21618"), "Maharashtra", "No", number("18320"), number("3298"), number("0"),
        number("0"), number("0"), "No", None, None, None, None, "December,2026", "11/01/2027", "Yes",
    ]  # fmt: skip
    note = [
        ADS, "FRIENDFACE INDIA", "CN-9", "Credit note", "Regular", "05/12/2026", number("118"),
        "Maharashtra", "No", number("100"), number("18"), number("0"), number("0"), number("0"),
        "December,2026", "11/01/2027", "Yes",
    ]  # fmt: skip
    office = [
        "ISD Invoice", "HO-1", "01/12/2026", PRINTER, "HEAD OFFICE", "ISD Invoice", "HO-2",
        "03/12/2026", None, None, number("0"), number("50"), number("50"), number("0"),
        "December,2026", "13/01/2027", "Yes",
    ]  # fmt: skip

    def summary(credit: str, *, amended_tax: str, notes: str, office_tax: str) -> list[list[Any]]:
        def line(name: str, igst: str = "0", half: str = "0") -> list[Any]:
            return [None, name, None, number(igst), number(half), number(half), number("0")]

        return [
            ["FORM GSTR-2B"],
            ["S.no.", "Heading", "GSTR-3B table", "Integrated Tax  (₹)", "Central Tax (₹)",
             "State/UT Tax (₹)", "Cess  (₹)", "Advisory"],
            ["Part A", "ITC - Credit may be claimed"],
            ["I", "All other ITC", "4(A)(5)", number(igst)],
            ["Details", *line("B2B - Invoices (IMS)", credit)[1:]],
            line("B2B - Invoices (Amendment) (IMS)", amended_tax),
            ["II", "Inward Supplies from ISD", "4(A)(4)"],
            line("ISD - Invoices (Amendment)", "0", office_tax),
            ["Part B", "Credit notes should be net off"],
            ["I", "Others", "4(A)"],
            line("B2B - Credit notes (IMS)", notes),
        ]  # fmt: skip

    title = ["Goods and Services Tax  - GSTR-2B"]
    return workbook(
        [
            ("Read me", [
                title, ["Financial Year", None, "2026-2027"],
                ["Tax Period", None, "01/12/2026 to 31/12/2026"], ["GSTIN", None, BRAND_GSTIN],
                ["Legal Name", None, BRAND], ["Date of generation", None, "14-Jan-2027 04:26:44"],
            ]),
            ("ITC Available", summary("720", amended_tax="3298", notes="18", office_tax="50")),
            ("ITC not available", summary("720", amended_tax="0", notes="0", office_tax="0")),
            ("B2B", [title, *B2B_HEADINGS, *(bills if bills is not None else [bill, refused])]),
            ("B2BA", [title, *_B2BA, amended]),
            ("B2B-CDNR", [title, *_NOTES, note]),
            ("ISDA", [title, *_ISDA, office]),
            ("B2B (ITC Reversal)", [title, *B2B_HEADINGS, *reversed_bills]),
            ("B2B(Rejected)", [title, *B2B_HEADINGS, [*bill[:2], "NOT-OURS", *bill[3:]]]),
        ]
    )  # fmt: skip
