"""Pure deterministic domestic reverse-charge detector and tax calculator.

No AI/HTTP imports, exact Decimal money only (no floats).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from src.engine.gst import _q
from src.ingest.shopify_csv import normalize_state_code
from src.schema import ReverseChargeKind

ZERO = Decimal("0.00")

_LEGAL_QUESTION = (
    "This looks like a lawyer's fee without GST. You must pay this GST yourself "
    "and can claim it back. Lawyers' fees are exempt only if your sales last "
    "year were below the GST registration limit."
)
_GOODS_TRANSPORT_QUESTION = (
    "This looks like a truck transporter's bill without GST. If they gave you a "
    "consignment note (LR), you must pay the 5% GST yourself and can claim it back."
)
_COMMERCIAL_RENT_QUESTION = (
    "This looks like business rent from a landlord without a GST number. You "
    "must pay the 18% GST yourself and can claim it back."
)
_RESIDENTIAL_RENT_QUESTION = (
    "This looks like rent for a home or flat taken by the business. You must pay "
    "the 18% GST yourself. Ask your CA before claiming it back."
)
_SECURITY_QUESTION = (
    "This looks like a security agency bill without GST. You must pay the 18% GST "
    "yourself and can claim it back."
)
_SPONSORSHIP_QUESTION = (
    "This looks like a sponsorship bill without GST. You must pay the 18% GST "
    "yourself and can claim it back."
)
_DIRECTOR_QUESTION = (
    "This looks like a director's fee bill without GST. You must pay the 18% GST "
    "yourself and can claim it back."
)
_OTHER_QUESTION = (
    "This bill says reverse charge applies. You must pay the GST yourself and can "
    "claim it back."
)
_PROFESSIONAL_ANSWER_QUESTION = (
    "Is this bill from a lawyer (advocate)? Lawyers do not add GST; you pay it "
    "yourself. For a CA, designer or consultant choose 'No reverse charge'."
)

_WORD_START = r"(?<![A-Za-z0-9])"
_WORD_END = r"(?![A-Za-z0-9])"


def _kw(pattern: str) -> re.Pattern[str]:
    return re.compile(f"{_WORD_START}(?:{pattern}){_WORD_END}", re.IGNORECASE)


_COMPANY_RE = _kw(r"private\s+limited|pvt\.?\s+ltd\.?|limited|ltd")

_LEGAL_KW_RE = _kw(
    r"advocate|adv\.|lawyer|attorney|solicitor|vakil|law\s+firms?|"
    r"law\s+offices?|legal\s+fees?|legal\s+services?|legal\s+notice|"
    r"legal\s+opinion|legal\s+advice"
)
_GOODS_TRANSPORT_KW_RE = _kw(
    r"goods\s+transport\s+agency|gta|lorry\s+receipt|consignment\s+note|bilty|"
    r"roadlines|roadways|transporter|truck\s+freight|truck\s+hire"
)
_RENT_WORD_RE = _kw(r"rent|rental|lease")
_COMMERCIAL_PLACE_RE = _kw(
    r"warehouse|godown|office|shop|showroom|factory|commercial|premises|store|studio"
)
_RESIDENTIAL_PLACE_RE = _kw(r"flat|apartment|residential|guest\s+house")
_SECURITY_KW_RE = _kw(
    r"security\s+guards?|security\s+services?|security\s+agenc(?:y|ies)"
)
_SPONSORSHIP_KW_RE = _kw(r"sponsorship|sponsor")
_DIRECTOR_KW_RE = _kw(
    r"director\s+fees?|director['\u2019]s\s+fees?|sitting\s+fees?"
)

_RATES: dict[ReverseChargeKind, Decimal] = {
    ReverseChargeKind.IMPORT_OF_SERVICES: Decimal("18.00"),
    ReverseChargeKind.LEGAL: Decimal("18.00"),
    ReverseChargeKind.GOODS_TRANSPORT: Decimal("5.00"),
    ReverseChargeKind.COMMERCIAL_RENT: Decimal("18.00"),
    ReverseChargeKind.RESIDENTIAL_RENT: Decimal("18.00"),
    ReverseChargeKind.SECURITY: Decimal("18.00"),
    ReverseChargeKind.SPONSORSHIP: Decimal("18.00"),
    ReverseChargeKind.DIRECTOR: Decimal("18.00"),
}

_QUESTIONS: dict[ReverseChargeKind, str] = {
    ReverseChargeKind.LEGAL: _LEGAL_QUESTION,
    ReverseChargeKind.GOODS_TRANSPORT: _GOODS_TRANSPORT_QUESTION,
    ReverseChargeKind.COMMERCIAL_RENT: _COMMERCIAL_RENT_QUESTION,
    ReverseChargeKind.RESIDENTIAL_RENT: _RESIDENTIAL_RENT_QUESTION,
    ReverseChargeKind.SECURITY: _SECURITY_QUESTION,
    ReverseChargeKind.SPONSORSHIP: _SPONSORSHIP_QUESTION,
    ReverseChargeKind.DIRECTOR: _DIRECTOR_QUESTION,
    ReverseChargeKind.OTHER: _OTHER_QUESTION,
}


@dataclass(frozen=True)
class ReverseChargeFinding:
    kind: ReverseChargeKind
    needs_answer: bool
    question: str


@dataclass(frozen=True)
class ReverseChargeTax:
    rate_pct: Decimal
    cgst: Decimal
    sgst: Decimal
    igst: Decimal


def detect_reverse_charge(
    *,
    vendor_name: str,
    description: str,
    sac: str,
    vendor_registered: bool,
    gst_charged: Decimal,
    invoice_date: date | None,
    reverse_charge_printed: bool | None,
    expense_bucket_hint: str = "",
) -> ReverseChargeFinding | None:
    """Detect a domestic reverse-charge supply from deterministic bill facts."""
    if gst_charged > ZERO:
        return None

    haystack = f"{vendor_name or ''} {description or ''}"
    clean_sac = re.sub(r"[^0-9]", "", sac or "")
    is_company = bool(_COMPANY_RE.search(vendor_name or ""))


    def date_missing_or_after(cutoff: date) -> bool:
        return invoice_date is None or invoice_date >= cutoff

    if (
        clean_sac.startswith("99821") or _LEGAL_KW_RE.search(haystack)
    ) and not is_company:
        return ReverseChargeFinding(
            kind=ReverseChargeKind.LEGAL,
            needs_answer=False,
            question=_LEGAL_QUESTION,
        )

    if (
        clean_sac.startswith(("996791", "996511"))
        or _GOODS_TRANSPORT_KW_RE.search(haystack)
    ) and not clean_sac.startswith("9968"):
        return ReverseChargeFinding(
            kind=ReverseChargeKind.GOODS_TRANSPORT,
            needs_answer=False,
            question=_GOODS_TRANSPORT_QUESTION,
        )

    if (
        not vendor_registered
        and date_missing_or_after(date(2024, 10, 10))
        and (
            clean_sac.startswith("997212")
            or (
                bool(_RENT_WORD_RE.search(haystack))
                and bool(_COMMERCIAL_PLACE_RE.search(haystack))
            )
            or expense_bucket_hint == "warehouse_or_office_rent"
        )
    ):
        return ReverseChargeFinding(
            kind=ReverseChargeKind.COMMERCIAL_RENT,
            needs_answer=False,
            question=_COMMERCIAL_RENT_QUESTION,
        )

    if date_missing_or_after(date(2022, 7, 18)) and (
        clean_sac.startswith("997211")
        or (
            bool(_RENT_WORD_RE.search(haystack))
            and bool(_RESIDENTIAL_PLACE_RE.search(haystack))
        )
    ):
        return ReverseChargeFinding(
            kind=ReverseChargeKind.RESIDENTIAL_RENT,
            needs_answer=False,
            question=_RESIDENTIAL_RENT_QUESTION,
        )

    if (
        not is_company
        and date_missing_or_after(date(2019, 1, 1))
        and (
            clean_sac.startswith("998525")
            or bool(_SECURITY_KW_RE.search(haystack))
        )
    ):
        return ReverseChargeFinding(
            kind=ReverseChargeKind.SECURITY,
            needs_answer=False,
            question=_SECURITY_QUESTION,
        )

    if not is_company and (
        clean_sac.startswith("998397") or bool(_SPONSORSHIP_KW_RE.search(haystack))
    ):
        return ReverseChargeFinding(
            kind=ReverseChargeKind.SPONSORSHIP,
            needs_answer=False,
            question=_SPONSORSHIP_QUESTION,
        )

    if not is_company and bool(_DIRECTOR_KW_RE.search(haystack)):
        return ReverseChargeFinding(
            kind=ReverseChargeKind.DIRECTOR,
            needs_answer=False,
            question=_DIRECTOR_QUESTION,
        )

    if reverse_charge_printed is True:
        return ReverseChargeFinding(
            kind=ReverseChargeKind.OTHER,
            needs_answer=False,
            question=_OTHER_QUESTION,
        )

    if expense_bucket_hint == "professional_or_agency_fees" and not is_company:
        return ReverseChargeFinding(
            kind=ReverseChargeKind.LEGAL,
            needs_answer=True,
            question=_PROFESSIONAL_ANSWER_QUESTION,
        )

    return None


def reverse_charge_tax(
    kind: ReverseChargeKind,
    taxable_value: Decimal,
    *,
    supplier_state: str,
    brand_state: str,
) -> ReverseChargeTax | None:
    """Compute CGST/SGST (intra-state / unknown) or IGST (inter-state / imports)."""
    rate = _RATES.get(kind)
    if rate is None:
        return None
    value = _q(taxable_value)
    supplier_code = normalize_state_code(supplier_state)
    brand_code = normalize_state_code(brand_state)
    if kind == ReverseChargeKind.IMPORT_OF_SERVICES:
        return ReverseChargeTax(
            rate_pct=rate,
            cgst=ZERO,
            sgst=ZERO,
            igst=_q(value * rate / Decimal("100")),
        )
    if not supplier_code or supplier_code == brand_code:
        half_tax = _q(value * rate / Decimal("200"))
        return ReverseChargeTax(
            rate_pct=rate,
            cgst=half_tax,
            sgst=half_tax,
            igst=ZERO,
        )
    return ReverseChargeTax(
        rate_pct=rate,
        cgst=ZERO,
        sgst=ZERO,
        igst=_q(value * rate / Decimal("100")),
    )
