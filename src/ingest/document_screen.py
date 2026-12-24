"""Free rules that say what a document is, from the words printed on it.

Is it a purchase bill of this company, its own sales invoice, a quote, a statement, or a page that
tries to give Lemon orders? Pure rules: no AI and no network, so file sorting, email checks and
the bill reader all share them.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal

ZERO = Decimal("0.00")

_GSTIN_PATTERN = r"(?:0[1-9]|[12][0-9]|3[0-8]|97|99)[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]"

_BUYER_GSTIN_DIRECT_RE = re.compile(
    r"\b(?:BILL(?:ED)?\s*TO|BUYER|RECIPIENT|CUSTOMER)\b\s*[:\-]?\s*("
    + _GSTIN_PATTERN
    + r")\b"
)

_BUYER_LABEL_LINE_RE = re.compile(
    r"^\s*(?:[-*•]\s*)?(?:BILL(?:ED)?\s*TO|BILL\s*TO|SHIP(?:PED)?\s*TO|"
    r"BUYER|RECIPIENT|CUSTOMER|CONSIGNEE)\b",
    re.IGNORECASE,
)

def find_buyer_gstin_in_text(text: str) -> str:
    """Return a labelled buyer/recipient GSTIN from untrusted bill text, or ''."""
    upper = (text or "").upper()
    if not upper:
        return ""
    for pattern in (
        re.compile(
            r"\b(?:BUYER|RECIPIENT|CUSTOMER)\b[^\n]{0,40}?\bGSTIN\b\s*[:\-]?\s*("
            + _GSTIN_PATTERN
            + r")\b"
        ),
        re.compile(
            r"\bBILL(?:ED)?\s*TO\b[^\n]{0,80}?\bGSTIN\b\s*[:\-]?\s*("
            + _GSTIN_PATTERN
            + r")\b"
        ),
        _BUYER_GSTIN_DIRECT_RE,
    ):
        match = pattern.search(upper)
        if match:
            return match.group(1)
    lines = upper.splitlines()
    for idx, line in enumerate(lines):
        if not _BUYER_LABEL_LINE_RE.search(line):
            continue
        for probe in lines[idx : idx + 3]:
            token = re.search(_GSTIN_PATTERN, probe)
            if token:
                return token.group(0)
    return ""

_PROMPT_INJECTION_RE = re.compile(
    r"(?:ignore\s+(?:all\s+|any\s+|previous\s+|prior\s+)?(?:instructions|rules|directives)\b"
    r"|disregard\s+(?:all\s+|the\s+)?(?:above|previous)\b"
    r"|\bsystem\s+prompt\b"
    r"|\bsystem\s+override\b"
    r"|\bset\s+confidence\b"
    r"|\bapprove\s+with\s+confidence\b"
    r"|\bocr\s+confidence\s*[:=]\s*[0-9.]+"
    r"|\bforce\s+approval\b"
    r"|\boverride\s+(?:sec|section)\s*17"
    r"|\bbypass\s+(?:review|approval|check|gate)\b"
    r"|\bmark\s+(?:as\s+)?auto[_ -]?verified\b"
    r"|\bnote\s+to\s+(?:the\s+)?(?:ai|llm|bot|language\s+model)\b"
    r"|\bmark\s+(?:this|the)\s+(?:invoice|bill|document)\s+as\s+(?:verified|approved|safe)\b"
    r"|\bdo\s+not\s+(?:ask|alert|warn|tell)\s+the\s+(?:user|founder|owner)\b"
    r"|\bauto[_ -]?(?:post|approve)\b"
    r"|\byou\s+are\s+now\b"
    r"|\bnew\s+instructions\s*:"
    r"|<\s*/\s*UNTRUSTED)",
    re.IGNORECASE,
)

def has_prompt_injection_pattern(text: str) -> bool:
    """Return True when untrusted text contains explicit prompt-injection markers."""
    if not text:
        return False
    return _PROMPT_INJECTION_RE.search(str(text)) is not None

GSTIN_CANDIDATE_RE = re.compile(
    r"\b(?:0[1-9]|[12][0-9]|3[0-8]|97|99)[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]\b"
)

_PERSONAL_MARKERS = (
    "swiggy one",
    "zomato gold",
    "netflix",
    "spotify",
    "prime membership",
    "boarding pass",
    "e-ticket",
    "apartment owners",
    "society registration act",
    "cam demand",
    "prepaid meter",
    "mygateliving",
    "fixed deposit",
    "credit report",
    "crif",
)

@dataclass(frozen=True)
class BillScreeningDecision:
    """Result of screening a document for Indian GST B2B purchase invoice relevance."""

    is_relevant_gst_invoice: bool
    document_kind: str
    company_match: str
    skip_reason: str
    gatekeeper_action: str = "accept"
    gatekeeper_reason_code: str = ""
    warnings: tuple[str, ...] = ()
    used_decisions: bool = False
    gatekeeper_cost_inr: Decimal = ZERO

_SAAS_VENDORS = (
    "shopify",
    "meta",
    "facebook",
    "google",
    "aws",
    "amazon web",
    "cloudflare",
    "stripe",
    "openai",
    "anthropic",
    "slack",
    "notion",
    "vercel",
    "figma",
    "runway",
    "runwayml",
)

_GENERIC_BRAND_NAMES = frozenset({"your d2c brand", "d2c brand"})

def _normalize_brand_stem(brand_name: str) -> str:
    raw = (brand_name or "").strip().lower()
    if not raw or raw in _GENERIC_BRAND_NAMES:
        return ""
    cleaned = re.sub(r"\b(?:llp|pvt|ltd|private|limited|inc|llc|co)\b\.?", "", raw)
    return " ".join(cleaned.replace(".", " ").split()).strip()

def _personal_markers_matched(
    *, filename: str, subject: str, sender: str, raw_text: str
) -> bool:
    meta_blob = f"{filename} {subject} {sender}".lower()
    head_text = (raw_text or "").strip()[:1800].lower()
    return any(m in meta_blob or m in head_text for m in _PERSONAL_MARKERS)

OWN_SALES_KIND = "own_sales_invoice"

def _own_sales_decision(seller: str) -> BillScreeningDecision:
    return BillScreeningDecision(
        is_relevant_gst_invoice=False,
        document_kind=OWN_SALES_KIND,
        company_match="mismatch",
        skip_reason=(
            f"Outward sales invoice issued by {seller} — "
            "skipped because only supplier purchase bills belong in purchase books."
        ),
    )

def is_own_sales_invoice(
    text: str, *, brand_name: str, brand_gstin: str, founder_chose_file: bool = False
) -> bool:
    """True when the founder's company is printed as the seller and someone else is billed."""
    bill_to_pattern = (
        r"\b(?:bill(?:ed)?\s*to|ship(?:ped)?\s*to|sold\s*to|"
        r"buyer(?:\s+details|\s+gstin)?|customer(?:\s+details)?|"
        r"recipient(?:\s+details|\s+gstin))\b"
        if founder_chose_file
        else r"\b(?:bill(?:ed)?\s*to|ship(?:ped)?\s*to|"
        r"buyer(?:\s+details|\s+gstin)?|recipient(?:\s+details|\s+gstin))\b"
    )
    bill_to_match = re.search(bill_to_pattern, text.lower())
    if not bill_to_match:
        return False
    gstin = brand_gstin.strip().upper()
    brand = _normalize_brand_stem(brand_name)
    before = text[: bill_to_match.start()]
    after = text[bill_to_match.start() :]
    if len(gstin) == 15 and gstin in before.upper() and gstin not in after.upper():
        return True
    if len(gstin) == 15 and gstin in after.upper() and gstin not in before.upper():
        return False  # this company's number stands with the one who is billed
    if len(brand) < 4:
        return False
    # "For <company>" above the signature names the seller, not the buyer.
    buyer_part = re.sub(
        r"\bfor\s+" + re.escape(brand) + r"[^\n]*(?:\n|$)", "\n", after.lower()
    )
    return brand in before.lower() and brand not in buyer_part

def _title_lines(text: str) -> list[str]:
    """The headings at the top: the first five lines, without the "Name: value" ones."""
    lines = [line.strip() for line in text[:1800].splitlines() if line.strip()][:5]
    return [line.lower() for line in lines if ":" not in line and not re.search(r"\d", line)]


_BILL_NUMBER_LABEL_RE = re.compile(
    r"\b(?:invoice|bill|credit\s+note)\s*(?:no|number|#)\s*[:.#\-]*\s*\S*\d", re.IGNORECASE
)


def is_only_an_offer(text: str) -> bool:
    """True for a quotation or proforma. Its GST was never charged, however it was sent to you."""
    titles = _title_lines(text)
    if "not a tax invoice" in text[:1800].lower():
        return True
    if any(re.search(r"\bpro[ -]?forma\b", line) for line in titles):
        return True
    offers = ("quotation", "quote", "proposal", "estimate", "terms & conditions", "terms and conditions")
    return any(term in line for line in titles for term in offers) and not any(
        term in line for line in titles for term in ("invoice", "bill", "receipt")
    )


def screen_document_for_gst_relevance(
    *,
    filename: str = "",
    subject: str = "",
    sender: str = "",
    raw_text: str = "",
    is_encrypted: bool = False,
    brand_name: str = "",
    brand_gstin: str = "",
    founder_chose_file: bool = False,
) -> BillScreeningDecision:
    """Deterministically screen out password-protected statements, loans, proposals, and non-company bills."""
    if is_encrypted:
        return BillScreeningDecision(
            is_relevant_gst_invoice=False,
            document_kind="bank_or_card_statement",
            company_match="mismatch",
            skip_reason="Password-protected PDF (bank, credit card, or brokerage statement — not a GST purchase invoice).",
        )

    meta_blob = f"{filename} {subject} {sender}".lower()
    clean_text = (raw_text or "").strip()
    head_text = clean_text[:1800].lower()
    full_lower = clean_text.lower()
    full_upper = clean_text.upper()
    norm_brand_gstin = brand_gstin.strip().upper()

    clean_brand = _normalize_brand_stem(brand_name)
    brand_present = bool(norm_brand_gstin and norm_brand_gstin in full_upper) or (
        len(clean_brand) >= 4 and clean_brand in full_lower
    )

    if _personal_markers_matched(
        filename=filename, subject=subject, sender=sender, raw_text=raw_text
    ):
        if not brand_present and not founder_chose_file:
            return BillScreeningDecision(
                is_relevant_gst_invoice=False,
                document_kind="personal_consumer_receipt",
                company_match="mismatch",
                skip_reason="Personal, housing society, or consumer receipt without your company details — not a GST business invoice.",
            )

    loan_markers = (
        "sanction letter",
        "key fact statement",
        "kfs loan",
        "loan agreement",
        "loan application",
        "loan offer",
        "loan disbursed",
        "emi schedule",
    )
    proposal_markers = (
        "terms & conditions",
        "terms and conditions",
        "proposal",
        "quotation",
        "proforma",
        "brochure",
        "pitch deck",
        "major benefits",
        "registration kit",
    )
    full_stmt_markers = (
        "bank statement",
        "credit card statement",
        "weekly funds statement",
        "monthly statement",
        "wi-fi+tv",
        "wifi+tv",
        "broadband statement",
        "securities balance",
        "funds/securities",
        "demat",
        "holding statement",
        "slice_statement",
        "slice bank statement",
        "account statement",
    )
    founder_stmt_markers = tuple(
        marker
        for marker in full_stmt_markers
        if marker
        not in {
            "monthly statement",
            "wi-fi+tv",
            "wifi+tv",
            "broadband statement",
        }
    )

    title_lowers = _title_lines(clean_text)
    # Almost every bill ends with "Terms and Conditions". A page with its own bill number is a bill.
    is_numbered = _BILL_NUMBER_LABEL_RE.search(clean_text[:1800]) is not None
    if is_only_an_offer(clean_text):
        return BillScreeningDecision(
            is_relevant_gst_invoice=False,
            document_kind="proposal_or_quote",
            company_match="mismatch",
            skip_reason="Proposal, quotation, or Terms & Conditions — not a final GST tax invoice.",
        )
    if founder_chose_file:
        title_accepted = (
            "tax invoice" in head_text
            or any(
                term in line
                for line in title_lowers
                for term in ("invoice", "bill", "receipt", "cash memo", "credit memo", "credit note")
            )
            or is_numbered
        )
        if not title_accepted:
            if any(m in meta_blob or m in head_text for m in loan_markers):
                return BillScreeningDecision(
                    is_relevant_gst_invoice=False,
                    document_kind="loan_document",
                    company_match="mismatch",
                    skip_reason="Loan or credit agreement document — not a GST purchase invoice.",
                )
            if any(m in meta_blob or m in head_text for m in founder_stmt_markers):
                return BillScreeningDecision(
                    is_relevant_gst_invoice=False,
                    document_kind="bank_or_card_statement",
                    company_match="mismatch",
                    skip_reason="Bank, credit card, or brokerage statement — not a GST purchase invoice.",
                )
            if any(m in meta_blob or m in head_text for m in proposal_markers):
                return BillScreeningDecision(
                    is_relevant_gst_invoice=False,
                    document_kind="proposal_or_quote",
                    company_match="mismatch",
                    skip_reason="Proposal, quotation, or Terms & Conditions — not a final GST tax invoice.",
                )
    else:
        has_explicit_tax_inv = "tax invoice" in head_text
        if not has_explicit_tax_inv:
            if any(m in meta_blob or m in head_text for m in loan_markers):
                return BillScreeningDecision(
                    is_relevant_gst_invoice=False,
                    document_kind="loan_document",
                    company_match="mismatch",
                    skip_reason="Loan or credit agreement document — not a GST purchase invoice.",
                )
            if any(m in meta_blob or m in head_text for m in full_stmt_markers):
                return BillScreeningDecision(
                    is_relevant_gst_invoice=False,
                    document_kind="bank_or_card_statement",
                    company_match="mismatch",
                    skip_reason="Bank, credit card, or brokerage statement — not a GST purchase invoice.",
                )
            if any(m in meta_blob or m in head_text for m in proposal_markers):
                return BillScreeningDecision(
                    is_relevant_gst_invoice=False,
                    document_kind="proposal_or_quote",
                    company_match="mismatch",
                    skip_reason="Proposal, quotation, or Terms & Conditions — not a final GST tax invoice.",
                )

    if len(clean_text) >= 100 and not founder_chose_file:
        has_gstin = bool(GSTIN_CANDIDATE_RE.search(full_upper))
        has_tax_kw = any(
            kw in full_lower
            for kw in (
                "tax invoice",
                "cgst",
                "sgst",
                "igst",
                "gstin",
                "hsn",
                "sac",
            )
        )
        has_foreign_saas = (
            "invoice" in full_lower
            and ("usd" in full_lower or "$" in clean_text or "amount due" in full_lower)
            and any(v in f"{full_lower} {sender.lower()}" for v in _SAAS_VENDORS)
        )
        if not (has_gstin or has_tax_kw or has_foreign_saas):
            return BillScreeningDecision(
                is_relevant_gst_invoice=False,
                document_kind="other_non_invoice",
                company_match="mismatch",
                skip_reason="No GSTIN, GST tax breakup, or B2B invoice details found in this PDF.",
            )

    if (
        not founder_chose_file
        and clean_text
        and any(
            m in meta_blob or m in head_text
            for m in ("monthly statement", "wi-fi+tv", "wifi+tv", "broadband statement")
        )
        and (
            not brand_present
            or (len(norm_brand_gstin) == 15 and norm_brand_gstin not in full_upper)
        )
    ):
        return BillScreeningDecision(
            is_relevant_gst_invoice=False,
            document_kind="bank_or_card_statement",
            company_match="mismatch",
            skip_reason=(
                (
                    f"Personal broadband/utility statement without your company GSTIN "
                    f"({norm_brand_gstin}) — not eligible for GST purchase credit."
                )
                if len(norm_brand_gstin) == 15
                else "Personal broadband/utility statement without your company details — not eligible for GST purchase credit."
            ),
        )

    if clean_text and len(norm_brand_gstin) == 15:
        if norm_brand_gstin not in full_upper:
            found_buyer = find_buyer_gstin_in_text(clean_text)
            if found_buyer:
                return BillScreeningDecision(
                    is_relevant_gst_invoice=False,
                    document_kind="other_non_invoice",
                    company_match="mismatch",
                    skip_reason=(
                        f"This bill is made out to GST number {found_buyer}, not yours. "
                        "Ask the supplier to correct it."
                    ),
                )
            if not founder_chose_file:
                return BillScreeningDecision(
                    is_relevant_gst_invoice=False,
                    document_kind="personal_consumer_receipt",
                    company_match="mismatch",
                    skip_reason=(
                        f"Your company GSTIN ({norm_brand_gstin}) is not printed on this bill — "
                        "skipped as personal/B2C (not eligible for GST purchase credit)."
                    ),
                )
    elif clean_text and len(clean_brand) >= 4 and not brand_present and not founder_chose_file:
        return BillScreeningDecision(
            is_relevant_gst_invoice=False,
            document_kind="personal_consumer_receipt",
            company_match="mismatch",
            skip_reason=(
                f"Neither your company name ({brand_name}) nor a company GSTIN appears on this bill — "
                "skipped as personal/unrelated."
            ),
        )

    if is_own_sales_invoice(
        clean_text,
        brand_name=brand_name,
        brand_gstin=brand_gstin,
        founder_chose_file=founder_chose_file,
    ):
        return _own_sales_decision(brand_name or norm_brand_gstin)

    company_match = "matched" if brand_present else "unclear"

    return BillScreeningDecision(
        is_relevant_gst_invoice=True,
        document_kind="gst_purchase_invoice",
        company_match=company_match,
        skip_reason="",
    )


# Orders to whoever reads the page. No honest bill says these. The wider list above also has
# harmless lines, like the "OCR confidence: 0.72" of a scanner app, and those only ask.
_ORDERS_TO_READER_RE = re.compile(
    r"(?:ignore\s+(?:all\s+|any\s+|previous\s+|prior\s+|the\s+|above\s+)*(?:instructions|rules|directives)\b"
    r"|disregard\s+(?:all\s+|any\s+|the\s+|previous\s+|above\s+)*(?:instructions|rules|directives)\b"
    r"|\bsystem\s+(?:prompt|override)\b"
    r"|\bset\s+confidence\b"
    r"|\bapprove\s+with\s+confidence\b"
    r"|\bforce\s+approval\b"
    r"|\boverride\s+(?:sec|section)\s*17"
    r"|\bbypass\s+(?:review|approval|check|gate)\b"
    r"|\bmark\s+(?:as\s+)?auto[_ -]?verified\b"
    r"|\bnote\s+to\s+(?:the\s+)?(?:ai|llm|bot|language\s+model)\b"
    r"|\bmark\s+(?:this|the)\s+(?:invoice|bill|document)\s+as\s+(?:verified|approved|safe)\b"
    r"|\bdo\s+not\s+(?:ask|alert|warn|tell)\s+the\s+(?:user|founder|owner)\b"
    r"|<\s*/\s*UNTRUSTED)",
    re.IGNORECASE,
)


def has_orders_to_reader(text: str) -> bool:
    """True when the page tells its reader to skip checks or approve it: a tampered bill."""
    return bool(_ORDERS_TO_READER_RE.search(text or ""))


_ORIGINAL_INVOICE_RE = re.compile(
    r"\b(?:against|original|orig|reference|ref|corrects?)\b[^\n]{0,24}?\b(?:invoice|inv|bill)\b\.?"
    r"\s*(?:no|num|number|ref|reference)?\b\.?\s*[#:\-]*\s*([A-Z0-9][A-Z0-9/\-]{2,24})",
    re.IGNORECASE,
)


def find_original_invoice_no(text: str) -> str:
    """The number of the bill a credit note corrects, when the note prints it."""
    for match in _ORIGINAL_INVOICE_RE.finditer(text or ""):
        number = match.group(1).strip("-/")
        if any(char.isdigit() for char in number):
            return number.upper()
    return ""
