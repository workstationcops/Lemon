"""How the made-up bills look on paper: seventeen designs, drawn as a PDF or as a phone photo.

Every design prints the same Paper the way one kind of invoice software does. A line of a PDF is
read from left to right across all columns, so a seller's name can share a line with "Dated".
"""

from __future__ import annotations

import random
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal
from io import BytesIO

from PIL import Image, ImageDraw, ImageFilter, ImageFont

ZERO = Decimal("0.00")
STATES = {
    "27": "Maharashtra", "24": "Gujarat", "33": "Tamil Nadu", "08": "Rajasthan", "03": "Punjab",
    "29": "Karnataka", "06": "Haryana", "07": "Delhi",
}  # fmt: skip


@dataclass(frozen=True)
class Line:
    what: str
    code: str
    count: int
    each: Decimal
    taxable: Decimal
    rate: Decimal
    cgst: Decimal
    sgst: Decimal
    igst: Decimal


@dataclass(frozen=True)
class Paper:
    vendor: str
    vendor_gstin: str
    city: str
    buyer: str
    buyer_gstin: str
    number: str
    day: date
    lines: tuple[Line, ...]
    round_off: Decimal
    total: Decimal
    in_dollars: bool = False
    title: str = ""
    small_print: str = ""
    is_credit_note: bool = False
    against: str = ""

    def heading(self, usual: str = "TAX INVOICE") -> str:
        return self.title or ("CREDIT NOTE" if self.is_credit_note else usual)

    @property
    def taxable(self) -> Decimal:
        return sum((one.taxable for one in self.lines), ZERO)

    @property
    def tax(self) -> Decimal:
        return sum((one.cgst + one.sgst + one.igst for one in self.lines), ZERO)

    def taxes(self) -> list[tuple[str, Decimal, Decimal, Decimal]]:
        """(head, percent, value it is on, amount), one entry for every head and rate."""
        found: dict[tuple[str, Decimal], tuple[Decimal, Decimal]] = {}
        for one in self.lines:
            for head, amount, part in (("CGST", one.cgst, 2), ("SGST", one.sgst, 2), ("IGST", one.igst, 1)):
                if amount:
                    key = (head, (one.rate / part).normalize())
                    base, tax = found.get(key, (ZERO, ZERO))
                    found[key] = (base + one.taxable, tax + amount)
        return [(head, rate, base, tax) for (head, rate), (base, tax) in found.items()]


@dataclass
class Sheet:
    """Words at their places on an A4 page, 595 by 842 points."""

    words: list[tuple[float, float, str, float]] = field(default_factory=list)
    y: float = 800.0

    def row(self, *cells: tuple[float, str], size: float = 9, gap: float = 13) -> None:
        for x, text in cells:
            if text:
                self.words.append((x, self.y, text, size))
        self.y -= gap

    def text(self, text: str, x: float = 40, size: float = 9, gap: float = 13) -> None:
        self.row((x, text), size=size, gap=gap)

    def space(self, gap: float = 8) -> None:
        self.y -= gap


def inr(value: Decimal, sign: str = "") -> str:
    """12,34,567.80 the Indian way."""
    whole, paise = f"{abs(value):.2f}".split(".")
    head, tail = whole[:-3], whole[-3:]
    groups = []
    while head:
        groups.insert(0, head[-2:])
        head = head[:-2]
    minus = "-" if value < 0 else ""
    return f"{minus}{sign}{','.join([*groups, tail])}.{paise}"


def _rate(value: Decimal) -> str:
    return f"{value:f}"


def _state(number: str) -> str:
    return STATES.get(number[:2], "Maharashtra")


def _small_print(sheet: Sheet, paper: Paper) -> None:
    if paper.small_print:
        sheet.text(paper.small_print, size=7)


def _tally(paper: Paper) -> Sheet:
    s = Sheet()
    s.row((240, paper.heading("Tax Invoice")), (420, "(ORIGINAL FOR RECIPIENT)"), size=10, gap=18)
    s.row((40, paper.vendor), (310, "Invoice No." if not paper.is_credit_note else "Credit Note No."), (450, "Dated"))
    s.row((40, f"Plot 14, Phase II, {paper.city}"), (310, paper.number), (450, f"{paper.day.day}-{paper.day:%b-%y}"))
    s.row((40, f"GSTIN/UIN: {paper.vendor_gstin}" if paper.vendor_gstin else ""), (310, "Delivery Note"), (450, "Mode/Terms of Payment"))
    s.row((40, f"State Name : {_state(paper.vendor_gstin)}, Code : {paper.vendor_gstin[:2]}"), (450, "30 Days"))
    if paper.against:
        s.row((40, "E-Mail : accounts@supplier.example"), (310, "Original Invoice No. & Date."), (450, "Other References"))
        s.row((310, f"{paper.against}"))
    else:
        s.row((40, "E-Mail : accounts@supplier.example"), (310, "Buyer's Order No."), (450, "Dated"))
    s.text("Buyer (Bill to)")
    s.row((40, paper.buyer), (310, "Dispatched through"), (450, "Destination"))
    s.text("4th Floor, Kamala Mills, Lower Parel, Mumbai 400013")
    s.text(f"GSTIN/UIN : {paper.buyer_gstin}" if paper.buyer_gstin else "")
    s.text("State Name : Maharashtra, Code : 27")
    s.space()
    s.row((40, "Sl"), (62, "Description of Goods"), (270, "HSN/SAC"), (330, "Quantity"), (400, "Rate"), (440, "per"), (490, "Amount"))
    for place, one in enumerate(paper.lines, start=1):
        s.row((40, str(place)), (62, one.what), (270, one.code), (330, f"{one.count} pcs"), (400, inr(one.each)), (440, "pcs"), (490, inr(one.taxable)))
    for head, _, _, amount in paper.taxes():
        s.row((200, {"IGST": "Output IGST", "CGST": "Output CGST", "SGST": "Output SGST"}[head]), (490, inr(amount)))
    if paper.round_off:
        shown = inr(abs(paper.round_off))
        s.row((200, "Less : Round Off" if paper.round_off < 0 else "Round Off"), (490, f"(-){shown}" if paper.round_off < 0 else shown))
    s.row((200, "Total"), (330, f"{sum(one.count for one in paper.lines)} pcs"), (480, inr(paper.total, "₹ ")))
    s.row((40, "Amount Chargeable (in words)"), (500, "E. & O.E"))
    s.text("INR Rupees as per total above Only")
    s.row((40, "HSN/SAC"), (260, "Taxable"), (330, "Rate"), (400, "Tax"), (480, "Total"))
    s.row((260, "Value"), (400, "Amount"), (480, "Tax Amount"))
    for one in paper.lines:
        tax = one.cgst + one.sgst + one.igst
        s.row((40, one.code), (260, inr(one.taxable)), (330, f"{_rate(one.rate)}%"), (400, inr(tax)), (480, inr(tax)))
    s.row((200, "Total"), (260, inr(paper.taxable)), (400, inr(paper.tax)), (480, inr(paper.tax)))
    s.text(f"Company's PAN : {paper.vendor_gstin[2:12]}" if paper.vendor_gstin else "")
    s.row((40, "Declaration"), (330, f"for {paper.vendor}"))
    s.text("We declare that this invoice shows the actual price of the goods described.")
    s.row((330, "Authorised Signatory"))
    _small_print(s, paper)
    s.text("This is a Computer Generated Invoice", x=200, size=7)
    return s


def _zoho(paper: Paper) -> Sheet:
    s = Sheet()
    s.row((40, paper.vendor), (400, paper.heading()), size=13, gap=18)
    s.text(f"Unit 7, Industrial Estate, {paper.city}")
    s.text("India")
    s.text(f"GSTIN {paper.vendor_gstin}" if paper.vendor_gstin else "")
    s.space()
    label = "Credit Note#" if paper.is_credit_note else "#"
    s.row((40, label), (140, f": {paper.number}"), (330, "Place Of Supply"), (430, ": Maharashtra (27)"))
    s.row((40, "Credit Date" if paper.is_credit_note else "Invoice Date"), (140, f": {paper.day:%d/%m/%Y}"))
    if paper.against:
        s.row((40, "Invoice#"), (140, f": {paper.against}"))
    else:
        s.row((40, "Terms"), (140, ": Net 15"))
        s.row((40, "Due Date"), (140, f": {paper.day + timedelta(days=15):%d/%m/%Y}"))
    s.space()
    s.text("Bill To")
    s.text(paper.buyer)
    s.text("Kamala Mills, Lower Parel, Mumbai 400013 Maharashtra")
    s.text(f"GSTIN {paper.buyer_gstin}" if paper.buyer_gstin else "")
    s.space()
    is_split = any(one.cgst for one in paper.lines)
    s.row((40, "#"), (56, "Item & Description"), (250, "HSN/SAC"), (310, "Qty"), (350, "Rate"), (410, "CGST" if is_split else "IGST"), (450, "SGST" if is_split else ""), (510, "Amount"))
    for place, one in enumerate(paper.lines, start=1):
        first, second = (one.cgst, one.sgst) if is_split else (one.igst, None)
        s.row((40, str(place)), (56, one.what), (250, one.code), (310, f"{one.count}.00"), (350, inr(one.each)), (410, inr(first)), (450, inr(second) if second is not None else ""), (510, inr(one.taxable)))
    s.space()
    s.row((40, f"Items in Total {sum(one.count for one in paper.lines)}.00"), (380, "Sub Total"), (500, inr(paper.taxable)))
    for head, rate, _, amount in paper.taxes():
        s.row((380, f"{head}{_rate(rate)} ({_rate(rate)}%)"), (500, inr(amount)))
    if paper.round_off:
        s.row((380, "Rounding"), (500, inr(paper.round_off)))
    s.row((40, "Total In Words"), (380, "Total"), (500, inr(paper.total, "₹")), size=10)
    if not paper.is_credit_note:
        s.row((40, "Indian Rupees as shown Only"), (380, "Balance Due"), (500, inr(paper.total, "₹")), size=10)
    s.text("Notes")
    s.text("Thanks for your business.")
    s.text("Bank: HDFC Bank, A/c 50200012345678, IFSC HDFC0000123")
    _small_print(s, paper)
    s.row((400, "Authorized Signature"))
    return s


def _vyapar(paper: Paper) -> Sheet:
    s = Sheet()
    s.text(paper.vendor, size=14, gap=18)
    s.text(f"Shop 3, Main Bazaar, {paper.city}")
    s.text("Phone no.: 9820012345 Email: sales@supplier.example")
    if paper.vendor_gstin:
        s.text(f"GSTIN: {paper.vendor_gstin}, State: {paper.vendor_gstin[:2]}-{_state(paper.vendor_gstin)}")
    s.text(paper.heading("Tax Invoice"), x=250, size=12, gap=18)
    s.row((40, "Bill To"), (360, "Return Details" if paper.is_credit_note else "Invoice Details"))
    s.row((40, paper.buyer), (360, f"{'Return' if paper.is_credit_note else 'Invoice'} No.: {paper.number}"))
    s.row((40, "Lower Parel, Mumbai"), (360, f"Date: {paper.day:%d-%m-%Y}"))
    s.row((40, f"GSTIN Number: {paper.buyer_gstin}" if paper.buyer_gstin else ""), (360, "Place of Supply: 27-Maharashtra"))
    s.row((40, "State: 27-Maharashtra"), (360, f"Invoice No.: {paper.against}" if paper.against else ""))
    s.space()
    s.row((40, "#"), (56, "Item name"), (230, "HSN/ SAC"), (290, "Quantity"), (340, "Price/ Unit"), (410, "GST"), (500, "Amount"))
    for place, one in enumerate(paper.lines, start=1):
        tax = one.cgst + one.sgst + one.igst
        s.row((40, str(place)), (56, one.what), (230, one.code), (290, str(one.count)), (340, inr(one.each, "₹ ")), (410, f"{inr(tax, '₹ ')} ({_rate(one.rate)}%)"), (500, inr(one.taxable + tax, "₹ ")))
    s.row((56, "Total"), (290, str(sum(one.count for one in paper.lines))), (410, inr(paper.tax, "₹ ")), (500, inr(paper.taxable + paper.tax, "₹ ")))
    s.space()
    s.row((40, "Invoice Amount In Words"), (360, "Sub Total"), (500, inr(paper.taxable, "₹ ")))
    first = True
    for head, rate, _, amount in paper.taxes():
        s.row((40, "Rupees as shown only" if first else ""), (360, f"{head}@{_rate(rate)}%"), (500, inr(amount, "₹ ")))
        first = False
    if paper.round_off:
        s.row((360, "Round off"), (500, inr(paper.round_off, "₹ ")))
    s.row((40, "Terms and Conditions"), (360, "Total"), (500, inr(paper.total, "₹ ")))
    s.row((40, "Thanks for doing business with us!"), (360, "Received"), (500, "₹ 0.00"))
    s.row((360, "Balance"), (500, inr(paper.total, "₹ ")))
    s.text("Bank Name: ICICI Bank  Account No.: 001105012345  IFSC code: ICIC0000011")
    _small_print(s, paper)
    s.row((400, f"For: {paper.vendor}"))
    s.row((400, "Authorized Signatory"))
    return s


def _swipe(paper: Paper) -> Sheet:
    s = Sheet()
    s.row((40, paper.heading()), (420, "ORIGINAL FOR RECIPIENT"), size=10, gap=16)
    s.text(paper.vendor, size=12, gap=16)
    s.text(f"GSTIN {paper.vendor_gstin}   PAN {paper.vendor_gstin[2:12]}" if paper.vendor_gstin else "")
    s.text(f"2nd Floor, Sun Mill Compound, {paper.city}")
    s.text("Mobile +91 9820098200")
    s.row((40, f"{'Credit Note' if paper.is_credit_note else 'Invoice'} #: {paper.number}"), (240, f"{'Credit Note' if paper.is_credit_note else 'Invoice'} Date: {paper.day:%d %b %Y}"), (420, "" if paper.against else f"Due Date: {paper.day + timedelta(days=7):%d %b %Y}"))
    s.text(f"Against Invoice No: {paper.against}" if paper.against else "")
    s.row((40, "Customer Details:"), (300, "Billing Address:"))
    s.row((40, paper.buyer), (300, "Kamala Mills, Lower Parel"))
    s.row((40, f"GSTIN: {paper.buyer_gstin}" if paper.buyer_gstin else ""), (300, "Mumbai, MAHARASHTRA, 400013"))
    s.text("Place of Supply: 27-MAHARASHTRA")
    s.row((40, "#"), (56, "Item"), (220, "Rate / Item"), (290, "Qty"), (330, "Taxable Value"), (410, "Tax Amount"), (500, "Amount"))
    for place, one in enumerate(paper.lines, start=1):
        tax = one.cgst + one.sgst + one.igst
        s.row((40, str(place)), (56, one.what), (220, inr(one.each)), (290, f"{one.count} NOS"), (330, inr(one.taxable)), (410, f"{inr(tax)} ({_rate(one.rate)}%)"), (500, inr(one.taxable + tax)))
        s.text(f"HSN: {one.code}", x=56)
    s.space()
    s.row((380, "Taxable Amount"), (500, inr(paper.taxable, "₹")))
    for head, rate, _, amount in paper.taxes():
        s.row((380, f"{head} {rate:.1f}%"), (500, inr(amount, "₹")))
    if paper.round_off:
        s.row((380, "Round Off"), (500, inr(paper.round_off)))
    s.row((380, "Total"), (500, inr(paper.total, "₹")), size=11, gap=15)
    s.text(f"Total Items / Qty : {len(paper.lines)} / {sum(one.count for one in paper.lines)}")
    s.row((380, "Amount Payable:"), (500, inr(paper.total, "₹")))
    s.text("Bank Details: Bank: Kotak Mahindra Bank  Account #: 7412589630  IFSC: KKBK0001234")
    _small_print(s, paper)
    s.row((400, f"For {paper.vendor}"))
    return s


def _courier(paper: Paper) -> Sheet:
    s = Sheet()
    s.text(paper.vendor.upper(), size=12, gap=16)
    s.text(f"Registered office: Tower B, Cyber Park, {paper.city}")
    s.text(paper.heading("TAX INVOICE"), x=250, size=11, gap=16)
    s.row((40, f"Invoice No : {paper.number}"), (330, f"Invoice Date : {paper.day:%d-%b-%Y}"))
    s.row((40, f"GSTIN : {paper.vendor_gstin}" if paper.vendor_gstin else ""), (330, f"PAN : {paper.vendor_gstin[2:12]}" if paper.vendor_gstin else ""))
    s.row((40, f"Billing Period : 01-{paper.day:%b-%Y} to {paper.day:%d-%b-%Y}"), (330, "Client Code : KT20917"))
    s.space()
    s.text("Invoice To :")
    s.text(paper.buyer)
    s.text("Kamala Mills, Lower Parel, Mumbai - 400013")
    s.row((40, f"GSTIN : {paper.buyer_gstin}"), (330, "Place of Supply : Maharashtra"))
    s.space()
    s.row((40, "Description of Service"), (300, "SAC"), (380, "Shipments"), (480, "Amount (INR)"))
    for one in paper.lines:
        s.row((40, one.what), (300, one.code), (380, str(one.count * 37)), (480, inr(one.taxable)))
    s.row((300, "Total Taxable Value"), (480, inr(paper.taxable)))
    for head, rate, _, amount in paper.taxes():
        s.row((300, f"{head} @ {_rate(rate)}%"), (480, inr(amount)))
    if paper.round_off:
        s.row((300, "Round Off"), (480, inr(paper.round_off)))
    s.row((300, "Total Invoice Value"), (480, inr(paper.total)))
    s.space()
    s.text("Whether tax is payable on reverse charge : No")
    s.text("Payment is due within 7 days. Interest at 18% p.a. applies after the due date.")
    _small_print(s, paper)
    s.text("This is a system generated invoice and needs no signature.", size=7)
    return s


def _saas(paper: Paper) -> Sheet:
    s = Sheet()
    s.row((40, paper.heading("Tax Invoice")), size=16, gap=24)
    s.row((40, "Invoice Number"), (200, paper.number))
    s.row((40, "Invoice Date"), (200, f"{paper.day:%d %B %Y}"))
    s.row((40, "Payment Status"), (200, "Paid"))
    s.space()
    s.row((40, "From"), (320, "Billed To"))
    s.row((40, paper.vendor), (320, paper.buyer))
    s.row((40, f"SJR Cyber, Hosur Road, {paper.city}"), (320, "Lower Parel, Mumbai 400013"))
    s.row((40, f"GSTIN: {paper.vendor_gstin}" if paper.vendor_gstin else ""), (320, f"GSTIN: {paper.buyer_gstin}"))
    s.row((320, "Place of supply: Maharashtra (27)"))
    s.space()
    s.row((40, "Description"), (280, "SAC"), (350, "Qty"), (400, "Unit price"), (490, "Amount"))
    for one in paper.lines:
        s.row((40, one.what), (280, one.code), (350, str(one.count)), (400, inr(one.each, "₹")), (490, inr(one.taxable, "₹")))
    s.space()
    s.row((350, "Subtotal"), (490, inr(paper.taxable, "₹")))
    for head, rate, _, amount in paper.taxes():
        s.row((350, f"{head} ({_rate(rate)}%)"), (490, inr(amount, "₹")))
    if paper.round_off:
        s.row((350, "Adjustment"), (490, inr(paper.round_off, "₹")))
    s.row((350, "Total"), (490, inr(paper.total, "₹")))
    s.row((350, "Amount paid"), (490, inr(paper.total, "₹")))
    s.row((350, "Balance due"), (490, "₹0.00"))
    _small_print(s, paper)
    s.text("This is a computer generated invoice. Support: billing@supplier.example", size=7)
    return s


def _stripe(paper: Paper) -> Sheet:
    s = Sheet()
    total = f"${paper.total:,.2f}"
    s.text(paper.heading("Invoice"), size=18, gap=26)
    s.row((40, "Invoice number"), (140, paper.number))
    s.row((40, "Date of issue"), (140, f"{paper.day:%B} {paper.day.day}, {paper.day.year}"))
    s.row((40, "Date due"), (140, f"{paper.day:%B} {paper.day.day}, {paper.day.year}"))
    s.space()
    s.row((40, paper.vendor), (300, "Bill to"))
    s.row((40, paper.city), (300, paper.buyer))
    s.row((40, "billing@supplier.example"), (300, "Lower Parel, Mumbai 400013"))
    s.row((300, "India"))
    s.row((300, f"IN GST {paper.buyer_gstin}"))
    s.space()
    s.text(f"{total} USD due {paper.day:%B} {paper.day.day}, {paper.day.year}", size=14, gap=22)
    s.row((40, "Description"), (330, "Qty"), (400, "Unit price"), (500, "Amount"))
    for one in paper.lines:
        s.row((40, one.what), (330, str(one.count)), (400, f"${one.each:,.2f}"), (500, f"${one.taxable:,.2f}"))
        s.text(f"{paper.day:%b} {paper.day.day} - {paper.day + timedelta(days=30):%b %d, %Y}")
    s.row((330, "Subtotal"), (500, total))
    s.row((330, "Total"), (500, total))
    s.row((330, "Amount due"), (500, f"{total} USD"))
    _small_print(s, paper)
    s.text("Page 1 of 1", size=7)
    return s


def _letter(paper: Paper) -> Sheet:
    s = Sheet()
    s.text(paper.vendor, size=13, gap=17)
    s.text(f"Office 21, Nariman Bhavan, {paper.city}")
    s.text(f"GSTIN : {paper.vendor_gstin}" if paper.vendor_gstin else "")
    s.text(paper.heading("TAX INVOICE" if paper.vendor_gstin else "BILL OF FEES"), x=250, size=11, gap=18)
    s.row((40, f"Bill No. {paper.number}"), (400, f"Date: {paper.day:%d.%m.%Y}"))
    s.space()
    s.text("To,")
    s.text(paper.buyer)
    s.text("Lower Parel, Mumbai 400013")
    s.text(f"GSTIN : {paper.buyer_gstin}")
    s.space()
    s.row((40, "Particulars"), (360, "SAC"), (480, "Amount (Rs.)"))
    for one in paper.lines:
        s.row((40, f"{one.what} for {paper.day:%B %Y}"), (360, one.code), (480, inr(one.taxable)))
    for head, rate, _, amount in paper.taxes():
        s.row((300, f"{head} @ {_rate(rate)}%"), (480, inr(amount)))
    if paper.round_off:
        s.row((300, "Round off"), (480, inr(paper.round_off)))
    s.row((300, "TOTAL"), (480, inr(paper.total)))
    s.text("Kindly pay by cheque or bank transfer.")
    s.text("Bank: State Bank of India, A/c No. 30211445566, IFSC SBIN0000300")
    _small_print(s, paper)
    s.row((400, f"For {paper.vendor}"))
    s.row((400, "Partner" if paper.vendor_gstin else "Advocate"))
    return s


def _amazon(paper: Paper) -> Sheet:
    s = Sheet()
    s.row((300, "Tax Invoice/Bill of Supply/Cash Memo" if not paper.title else paper.title), size=11)
    s.row((400, "(Original for Recipient)"), gap=18)
    s.row((40, "Sold By :"), (330, "Billing Address :"))
    s.row((40, paper.vendor), (330, paper.buyer))
    s.row((40, "* Warehouse 9, Logistics Park"), (330, "Kamala Mills, Lower Parel"))
    s.row((40, paper.city), (330, "MUMBAI, MAHARASHTRA, 400013"))
    s.row((40, "IN"), (330, "IN"))
    s.row((40, f"PAN No: {paper.vendor_gstin[2:12]}" if paper.vendor_gstin else ""), (330, "State/UT Code: 27"))
    s.row((40, f"GST Registration No: {paper.vendor_gstin}" if paper.vendor_gstin else ""), (330, f"GST Registration No: {paper.buyer_gstin}"))
    s.row((330, "Place of supply: MAHARASHTRA"))
    s.row((40, "Order Number: 408-7751234-9912345"), (330, f"Invoice Number : {paper.number}"))
    s.row((40, f"Order Date: {paper.day - timedelta(days=1):%d.%m.%Y}"), (330, f"Invoice Date : {paper.day:%d.%m.%Y}"))
    s.space()
    s.row((40, "Sl."), (62, "Description"), (270, "Unit Price"), (330, "Qty"), (355, "Net Amount"), (415, "Tax Rate"), (460, "Tax Type"), (500, "Tax Amount"), (550, "Total"), size=7)
    for place, one in enumerate(paper.lines, start=1):
        tax = one.cgst + one.sgst + one.igst
        heads = [("IGST", one.igst, one.rate)] if one.igst else [("CGST", one.cgst, one.rate / 2), ("SGST", one.sgst, one.rate / 2)]
        for index, (head, amount, rate) in enumerate(heads):
            is_first = index == 0
            s.row(
                (40, str(place) if is_first else ""),
                (62, one.what if is_first else f"HSN:{one.code}"),
                (270, inr(one.each, "₹") if is_first else ""),
                (330, str(one.count) if is_first else ""),
                (355, inr(one.taxable, "₹") if is_first else ""),
                (415, f"{_rate(rate.normalize())}%"),
                (460, head),
                (500, inr(amount, "₹")),
                (545, inr(one.taxable + tax, "₹") if is_first else ""),
                size=7,
            )
        if len(heads) == 1:
            s.text(f"HSN:{one.code}", x=62, size=7)
    if paper.round_off:
        s.row((62, "Rounding"), (545, inr(paper.round_off, "₹")), size=7)
    s.row((40, "TOTAL:"), (500, inr(paper.tax, "₹")), (545, inr(paper.total, "₹")), size=7)
    s.text("Amount in Words:")
    s.text("Rupees as shown only")
    s.row((330, f"For {paper.vendor}:"))
    s.row((330, "Authorized Signatory"))
    s.text("Whether tax is payable under reverse charge - No", size=7)
    _small_print(s, paper)
    return s


def _pos(paper: Paper) -> Sheet:
    s = Sheet()
    s.text(paper.vendor, x=200, size=12, gap=16)
    s.text(f"Shop 5, High Street Phoenix, {paper.city}", x=170)
    s.text(f"GSTIN: {paper.vendor_gstin}" if paper.vendor_gstin else "", x=200)
    s.text(paper.heading("TAX INVOICE"), x=230)
    s.row((160, f"Bill No: {paper.number}"), (330, f"Date: {paper.day:%d/%m/%y}"))
    s.row((160, "Table: 12"), (330, "Covers: 6"))
    s.text(f"Customer: {paper.buyer}", x=160)
    s.text(f"GSTIN: {paper.buyer_gstin}", x=160)
    s.row((160, "Item"), (310, "Qty"), (350, "Rate"), (400, "Amt"))
    for one in paper.lines:
        s.row((160, one.what), (310, str(one.count)), (350, f"{one.each:.2f}"), (400, f"{one.taxable:.2f}"))
    s.row((160, "Sub Total"), (400, f"{paper.taxable:.2f}"))
    for head, rate, _, amount in paper.taxes():
        s.row((160, f"{head} {_rate(rate)}%"), (400, f"{amount:.2f}"))
    if paper.round_off:
        s.row((160, "Round Off"), (400, f"{paper.round_off:.2f}"))
    s.row((160, "Grand Total"), (390, f"Rs.{paper.total:.2f}"), size=11)
    s.text("SAC: 996331", x=160)
    _small_print(s, paper)
    s.text("Thank you, visit again", x=200)
    return s


def _handbook(paper: Paper) -> Sheet:
    s = Sheet()
    s.text(paper.heading("CASH MEMO"), x=250, size=11, gap=16)
    s.text(paper.vendor, size=13, gap=17)
    s.text(paper.city)
    s.row((40, f"No. {paper.number}"), (400, f"Date {paper.day:%d/%m/%Y}"))
    s.text(f"M/s. {paper.buyer}")
    s.row((40, "Particulars"), (440, "Amount"))
    for one in paper.lines:
        s.row((40, one.what), (440, f"{one.taxable:.2f}"))
    if paper.round_off:
        s.row((40, "Round off"), (440, f"{paper.round_off:.2f}"))
    s.row((360, "Total"), (440, f"{paper.total:.2f}"))
    _small_print(s, paper)
    s.row((400, "Signature"))
    return s


# --- kept apart -----------------------------------------------------------------------------------


def _erp(paper: Paper) -> Sheet:
    s = Sheet()
    s.row((40, paper.vendor), (400, paper.heading("GST INVOICE")), size=11, gap=16)
    s.row((40, f"Works: Survey No. 118, {paper.city}"), (400, "Page 1 / 1"))
    s.row((40, f"GSTIN No. {paper.vendor_gstin}" if paper.vendor_gstin else ""), (320, f"Document No. {paper.number}"))
    s.row((40, "CIN U17110TZ2009PLC015001"), (320, f"Document Date {paper.day:%d.%m.%Y}"))
    s.row((320, f"Ref. Invoice {paper.against}" if paper.against else "Customer PO 4500012873"))
    s.row((40, "Sold-to Party"), (320, "Ship-to Party"))
    s.row((40, paper.buyer), (320, paper.buyer))
    s.row((40, "Mumbai 400013, Maharashtra"), (320, "Bhiwandi 421302, Maharashtra"))
    s.row((40, f"GSTIN No. {paper.buyer_gstin}"), (320, f"GSTIN No. {paper.buyer_gstin}"))
    s.space()
    s.row((40, "Item"), (70, "Material Description"), (260, "HSN"), (320, "Qty UOM"), (400, "Rate"), (480, "Net Value"))
    for place, one in enumerate(paper.lines, start=1):
        s.row((40, f"{place * 10:06d}"), (70, one.what), (260, one.code), (320, f"{one.count} EA"), (400, inr(one.each)), (480, inr(one.taxable)))
    s.row((300, "Net Value"), (480, inr(paper.taxable)))
    names = {"IGST": "Integrated GST", "CGST": "Central GST", "SGST": "State GST"}
    for head, rate, _, amount in paper.taxes():
        s.row((300, f"{names[head]} {rate:.2f} %"), (480, inr(amount)))
    if paper.round_off:
        s.row((300, "Rounding Difference"), (480, inr(paper.round_off)))
    s.row((300, "Gross Amount INR"), (480, inr(paper.total)))
    s.text("Payment Terms: within 30 days without deduction")
    _small_print(s, paper)
    return s


def _einvoice(paper: Paper) -> Sheet:
    s = Sheet()
    s.text("1.e-Invoice Details", size=10)
    s.row((40, "IRN : 35054cc24d97033afc24f49ec4444dbab81f542c555f9d30359dc75794e06bbe"), size=7)
    s.row((40, "Ack. No : 182210021245678"), (330, f"Ack. Date : {paper.day:%d-%m-%Y} 14:35:00"))
    s.text("2.Transaction Details", size=10)
    s.row((40, "Supply type Code : B2B"), (230, f"Document No : {paper.number}"), (420, "Place of Supply : MAHARASHTRA"))
    kind = paper.title or ("Credit Note" if paper.is_credit_note else "Tax Invoice")
    s.row((40, f"Document Type : {kind}"), (230, f"Document Date : {paper.day:%d-%m-%Y}"))
    if paper.against:
        s.text(f"Preceding Document No : {paper.against}")
    s.text("3.Party Details", size=10)
    s.row((40, "Supplier :"), (320, "Recipient :"))
    s.row((40, f"GSTIN : {paper.vendor_gstin}" if paper.vendor_gstin else "GSTIN : URP"), (320, f"GSTIN : {paper.buyer_gstin}"))
    s.row((40, paper.vendor), (320, paper.buyer))
    s.row((40, f"Gala 4, Textile Compound, {paper.city}"), (320, "Lower Parel, Mumbai 400013 MAHARASHTRA"))
    s.text("4.Details of Goods / Services", size=10)
    s.row((40, "SlNo"), (65, "Item Description"), (205, "HSN Code"), (250, "Quantity Unit"), (310, "Unit Price(Rs)"), (375, "Taxable Amount(Rs)"), (460, "Tax Rate"), (510, "Total"), size=7)
    for place, one in enumerate(paper.lines, start=1):
        tax = one.cgst + one.sgst + one.igst
        s.row((40, str(place)), (65, one.what), (205, one.code), (250, f"{one.count} PCS"), (310, f"{one.each:.2f}"), (375, f"{one.taxable:.2f}"), (460, f"{one.rate:.2f}"), (510, f"{one.taxable + tax:.2f}"), size=7)
    heads = ("cgst", "sgst", "igst")
    amounts = [sum((getattr(one, head) for one in paper.lines), ZERO) for head in heads]
    s.space()
    s.row((40, "Tax'ble Amt"), (110, "CGST Amt"), (170, "SGST Amt"), (230, "IGST Amt"), (290, "CESS Amt"), (350, "Discount"), (410, "Round off Amt"), (490, "Tot Inv. Amt"), size=8)
    s.row((40, f"{paper.taxable:.2f}"), (110, f"{amounts[0]:.2f}"), (170, f"{amounts[1]:.2f}"), (230, f"{amounts[2]:.2f}"), (290, "0.00"), (350, "0.00"), (410, f"{paper.round_off:.2f}"), (490, f"{paper.total:.2f}"), size=8)
    s.text(f"Generated By : {paper.vendor_gstin}" if paper.vendor_gstin else "")
    _small_print(s, paper)
    s.text("Digitally Signed by NIC-IRP", x=400)
    return s


def _adplatform(paper: Paper) -> Sheet:
    s = Sheet()
    s.text(paper.heading("Tax Invoice"), size=18, gap=24)
    s.row((40, "Invoice number:"), (150, paper.number), (330, paper.vendor))
    s.row((330, f"Block B, {paper.city}"))
    s.row((330, "India"))
    s.row((40, "Bill to"), (330, f"GSTIN: {paper.vendor_gstin}" if paper.vendor_gstin else ""))
    s.text(paper.buyer)
    s.text("Lower Parel, Mumbai 400013")
    s.text(f"GSTIN: {paper.buyer_gstin}")
    s.space()
    s.text("Details", size=11)
    s.row((40, "Invoice date"), (420, f"{paper.day.day} {paper.day:%b %Y}"))
    s.row((40, "Billing ID"), (420, "3811-2207-9914"))
    s.row((40, "Account ID"), (420, "551-208-1177"))
    s.space()
    first = paper.day.replace(day=1)
    s.text(f"Summary for {first.day} {first:%b %Y} - {paper.day.day} {paper.day:%b %Y}")
    for one in paper.lines:
        s.row((40, f"{one.what} (HSN/SAC {one.code})"), (420, inr(one.taxable, "₹")))
    s.row((40, "Subtotal in INR"), (420, inr(paper.taxable, "₹")))
    names = {"IGST": "Integrated GST", "CGST": "Central GST", "SGST": "State GST"}
    for head, rate, _, amount in paper.taxes():
        s.row((40, f"{names[head]} ({_rate(rate)}%)"), (420, inr(amount, "₹")))
    if paper.round_off:
        s.row((40, "Rounding"), (420, inr(paper.round_off, "₹")))
    s.row((40, "Total in INR"), (420, inr(paper.total, "₹")), size=11)
    s.text("You will be automatically charged for any amount due.")
    _small_print(s, paper)
    return s


def _telecom(paper: Paper) -> Sheet:
    s = Sheet()
    s.row((40, paper.vendor), (380, "Your bill" if not paper.title else paper.title), size=13, gap=18)
    s.row((40, "Tax Invoice" if not paper.title else ""), (380, f"Account No. 7{int(paper.taxable):09d}"))
    s.row((40, paper.buyer), (380, f"Bill number {paper.number}"))
    s.row((40, "Lower Parel, Mumbai 400013"), (380, f"Bill date {paper.day:%d-%b-%Y}"))
    s.row((40, f"Customer GSTIN {paper.buyer_gstin}"), (380, f"Pay by {paper.day + timedelta(days=18):%d-%b-%Y}"))
    s.space()
    s.row((40, "Previous balance"), (160, "Payments"), (260, "This month"), (380, "Amount to pay"))
    s.row((40, inr(paper.total, "₹ ")), (160, inr(-paper.total, "₹ ")), (260, inr(paper.total, "₹ ")), (380, inr(paper.total, "₹ ")))
    s.space()
    s.text("Your charges this month")
    for one in paper.lines:
        s.row((40, f"{one.what} x {one.count}"), (300, f"SAC {one.code}"), (460, inr(one.taxable)))
    s.row((40, "Total taxable charges"), (460, inr(paper.taxable)))
    names = {"IGST": "Integrated Tax", "CGST": "Central Tax", "SGST": "State Tax"}
    for head, rate, _, amount in paper.taxes():
        s.row((40, f"{names[head]} @ {_rate(rate)}% ({head})"), (460, inr(amount)))
    if paper.round_off:
        s.row((40, "Rounding"), (460, inr(paper.round_off)))
    s.row((40, "Total charges for this month"), (460, inr(paper.total)))
    s.text(f"Our GSTIN {paper.vendor_gstin}  PAN {paper.vendor_gstin[2:12]}  Place of supply Maharashtra" if paper.vendor_gstin else "")
    _small_print(s, paper)
    return s


def _paddle(paper: Paper) -> Sheet:
    s = Sheet()
    total = f"US${paper.total:,.2f}"
    s.row((40, paper.vendor), (420, paper.heading("Receipt")), size=14, gap=22)
    s.text(paper.city)
    s.row((40, "Invoice to:"), (330, f"Invoice reference: {paper.number}"))
    s.row((40, paper.buyer), (330, f"Payment date: {paper.day:%d %b %Y}"))
    s.row((40, "Mumbai 400013, India"), (330, "Payment method: Visa ending 4417"))
    s.row((40, f"Tax ID: {paper.buyer_gstin}"))
    s.space()
    s.row((40, "Product"), (300, "Quantity"), (380, "VAT"), (460, "Amount"))
    for one in paper.lines:
        s.row((40, one.what), (300, str(one.count)), (380, "0%"), (460, f"US${one.taxable:,.2f}"))
    s.row((380, "Net"), (460, total))
    s.row((380, "VAT"), (460, "US$0.00"))
    s.row((380, "Amount paid"), (460, total))
    _small_print(s, paper)
    return s


def _hotel(paper: Paper) -> Sheet:
    s = Sheet()
    s.text(paper.vendor, x=200, size=13, gap=17)
    s.text(f"12 Janpath, {paper.city}", x=210)
    s.row((40, f"GSTIN {paper.vendor_gstin}" if paper.vendor_gstin else ""), (400, paper.heading("GUEST FOLIO / TAX INVOICE")))
    s.row((40, f"Company : {paper.buyer}"), (380, f"Folio No : {paper.number}"))
    s.row((40, f"Company GSTIN : {paper.buyer_gstin}"), (380, f"Departure : {paper.day:%d/%m/%Y}"))
    s.row((40, "Guest : Mr. A. Rane"), (380, f"Bill Date : {paper.day:%d/%m/%Y}"))
    s.space()
    s.row((40, "Date"), (110, "Description"), (300, "SAC"), (440, "Charges"), (510, "Credits"))
    for one in paper.lines:
        s.row((40, f"{paper.day:%d/%m/%Y}"), (110, one.what), (300, one.code), (440, inr(one.taxable)))
    for head, rate, _, amount in paper.taxes():
        s.row((40, f"{paper.day:%d/%m/%Y}"), (110, f"{head} {_rate(rate)}%"), (440, inr(amount)))
    if paper.round_off:
        s.row((110, "Round Off"), (440, inr(paper.round_off)))
    s.row((110, "Total"), (440, inr(paper.total)), (510, inr(paper.total)))
    s.row((110, "Balance"), (440, "0.00"))
    _small_print(s, paper)
    s.text("I agree that I am personally liable for this bill.", size=7)
    return s


DESIGNS: dict[str, Callable[[Paper], Sheet]] = {
    "tally": _tally, "zoho": _zoho, "vyapar": _vyapar, "swipe": _swipe, "courier": _courier,
    "saas": _saas, "stripe": _stripe, "letter": _letter, "amazon": _amazon, "pos": _pos,
    "handbook": _handbook, "erp": _erp, "einvoice": _einvoice, "adplatform": _adplatform,
    "telecom": _telecom, "paddle": _paddle, "hotel": _hotel,
}  # fmt: skip


# --- from words at places to a file ------------------------------------------------------------


def as_pdf(sheet: Sheet) -> bytes:
    """A digital PDF with real text, like invoice software makes."""
    drawn = []
    for x, y, text, size in sheet.words:
        code = text.replace("₹", "\x80").encode("latin1")
        code = code.replace(b"\\", b"\\\\").replace(b"(", b"\\(").replace(b")", b"\\)")
        drawn.append(b"/F1 %.1f Tf 1 0 0 1 %.1f %.1f Tm (%s) Tj" % (size, x, y, code))
    stream = b"BT\n" + b"\n".join(drawn) + b"\nET\n"
    parts = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Contents 4 0 R "
        b"/Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"endstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding "
        b"<< /Type /Encoding /BaseEncoding /WinAnsiEncoding /Differences [128 /uni20B9] >> >>",
    ]
    out = bytearray(b"%PDF-1.4\n")
    places = []
    for number, part in enumerate(parts, start=1):
        places.append(len(out))
        out += b"%d 0 obj\n" % number + part + b"\nendobj\n"
    table = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(parts) + 1)
    out += b"".join(b"%010d 00000 n \n" % place for place in places)
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(parts) + 1, table)
    return bytes(out)


def as_photo(sheet: Sheet, *, font_file: str, seed: int, blur: float) -> bytes:
    """The page as a phone photo: tilted, unevenly lit, a little noisy and out of focus."""
    dice = random.Random(seed)  # noqa: S311 - made-up test data, not a secret
    scale = 2.6
    page = Image.new("L", (int(595 * scale), int(842 * scale)), 250)
    draw = ImageDraw.Draw(page)
    for x, y, text, size in sheet.words:
        font = ImageFont.truetype(font_file, int(size * scale))
        draw.text((x * scale, (842 - y - size) * scale), text, fill=dice.randint(15, 60), font=font)
    page = page.rotate(dice.uniform(-2.2, 2.2), expand=True, fillcolor=120, resample=Image.Resampling.BICUBIC)
    # Darker toward one corner, as under a desk lamp.
    light = Image.linear_gradient("L").resize(page.size).rotate(dice.choice((0, 90, 180, 270)))
    light = light.resize(page.size).point(lambda value: 165 + value * 90 // 255)
    page = Image.composite(page, Image.new("L", page.size, 60), light)
    noise = Image.effect_noise(page.size, 28)
    page = Image.blend(page, noise, 0.10).filter(ImageFilter.GaussianBlur(blur))
    out = BytesIO()
    page.convert("RGB").save(out, "JPEG", quality=dice.randint(45, 72))
    return out.getvalue()
