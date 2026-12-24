"""Free checks on a file that came by email.

Before the download: can this email hold a bill? After it: is the file a page, and was a bill
read in it? Pure rules. No AI and no network, so they work the same with AI on or off.
"""

from __future__ import annotations

import re
from io import BytesIO

from PIL import Image

from src.schema import PurchaseBillDraft

# A photo or scan of a bill is far larger than this. Logos, icons and footers are smaller.
MIN_PAGE_LONG_SIDE_PX = 600
MIN_PAGE_SHORT_SIDE_PX = 250
# Banners are wide strips: more than 2.2 times as wide as they are high.
BANNER_WIDTH_TENTHS = 22
# A picture placed inside the text of an email, and this small, is never worth a download.
# Larger ones may be photos of bills: phones put those inside the text as well.
SMALL_EMBEDDED_PICTURE_BYTES = 20_000

# Words that Gmail is asked to leave out, and that no bill has in its subject.
NOT_A_BILL_TERMS: tuple[str, ...] = (
    "credit card statement",
    "bank statement",
    "weekly funds statement",
    "securities balance",
    "sanction letter",
    "loan offer",
    "loan agreement",
    "fixed deposit",
    "credit report",
    "cam demand",
    "prepaid meter",
)
_STATEMENT_RE = re.compile(
    r"\b(?:e statement|(?:card|account|demat|portfolio|holding|mutual fund) statement|"
    r"statement of (?:account|holdings?)|contract note)\b"
)
_DELIVERY_RE = re.compile(
    r"\bout for delivery\b|\barriving (?:today|tomorrow)\b|\btrack your\b|"
    r"\byour (?:order|package|parcel|shipment)\b.*\b(?:shipped|dispatched|delivered|on (?:its|the) way)\b"
)
_NEWSLETTER_RE = re.compile(
    r"\bnewsletter\b|\bwebinar\b|\b\d{1,2} ?% off\b|\bsale (?:ends|is live)\b|\bcoupon\b|"
    r"\blimited time\b|\bnew arrivals\b"
)
_NEWSLETTER_SENDER_RE = re.compile(r"\b(?:newsletters?|promos?|promotions?|offers|marketing)[\w.+-]*@")
_CONSUMER_SENDER_RE = re.compile(
    r"@(?:[\w-]+\.)*(?:swiggy|instamart|zomato|blinkit|zepto|zeptonow|bigbasket|bookmyshow|netflix|spotify|"
    r"uber|olacabs|rapido)\."
)
_PICTURE_NAME_RE = re.compile(r"\b(?:logo|icon|banner|signature|footer|spacer|facebook|instagram|linkedin)\b")
_BILL_WORD_RE = re.compile(r"invoice|bill|receipt|gst|(?:credit|debit) note|\binv\b")

# Lemon opened the file but got nothing out of it, so there is no bill to save yet.
NOT_READ_MODES = frozenset({"offline_vision_stub", "gemini_error_fallback", "empty_input"})


def _words(text: str) -> str:
    """Lower case, with "Tax_Invoice-12.pdf" as separate words."""
    return " ".join(re.sub(r"[^a-z0-9%]+", " ", text.lower()).split())


def names_a_bill(*texts: str) -> bool:
    return _BILL_WORD_RE.search(_words(" ".join(texts))) is not None


def why_not_a_bill(*, sender: str, subject: str, snippet: str, filename: str) -> str:
    """Why this email surely holds no bill for the books, or "" when it may.

    Statements are refused by their name alone. For the rest, one word such as "invoice" in the
    subject, the file name or the first lines is enough to look at the file. The first lines do
    not count for food and grocery apps: those always mention a bill.
    """
    title = _words(f"{subject} {filename}")
    if "invoice" not in title and (
        any(term in title for term in NOT_A_BILL_TERMS) or _STATEMENT_RE.search(title)
    ):
        return "Bank, card and loan statements are not bills"
    if names_a_bill(subject, filename):
        return ""
    address = sender.lower()
    if _CONSUMER_SENDER_RE.search(address):
        return "A personal order, not a bill of your company"
    if names_a_bill(snippet):
        return ""
    if _DELIVERY_RE.search(title):
        return "A delivery message, not a bill"
    if _NEWSLETTER_RE.search(title) or _NEWSLETTER_SENDER_RE.search(address):
        return "A newsletter or offer, not a bill"
    return ""


def is_small_picture(*, filename: str, mime_type: str, embedded: bool, size: int | None) -> bool:
    """True for a logo, icon or signature picture, judged without downloading it."""
    if not mime_type.startswith("image/"):
        return False
    if _PICTURE_NAME_RE.search(_words(filename)) and not names_a_bill(filename):
        return True
    return embedded and size is not None and 0 < size < SMALL_EMBEDDED_PICTURE_BYTES


def is_email_decoration(file_bytes: bytes, mime_type: str) -> bool:
    """True for a logo, icon or banner: a page of a bill never has that size or shape."""
    if not mime_type.startswith("image/"):
        return False
    try:
        with Image.open(BytesIO(file_bytes)) as picture:
            width, height = picture.size
    except Exception:  # a damaged picture is not proof of a logo; the reader decides
        return False
    return (
        max(width, height) < MIN_PAGE_LONG_SIDE_PX
        or min(width, height) < MIN_PAGE_SHORT_SIDE_PX
        or width * 10 > height * BANNER_WIDTH_TENTHS
    )


def was_not_read(draft: PurchaseBillDraft) -> bool:
    return draft.extractor_mode in NOT_READ_MODES


def holds_no_bill(draft: PurchaseBillDraft) -> bool:
    """True when the file was read, but it has neither a bill number nor an amount."""
    has_amount = any(
        amount > 0 for amount in (draft.total_amount, draft.taxable_value, draft.usd_amount)
    )
    return not draft.invoice_no.strip() and not has_amount
