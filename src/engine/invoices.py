"""Deterministic CGST Rule 46 GST Tax Invoice generator (exact Decimal, zero floats).

Enforces statutory CGST Rule 46 compliance:
- Rule 46(a): Supplier legal name, address & Mod-36 validated GSTIN
- Rule 46(b): Invoice number <= 16 characters containing only letters, digits, '/' or '-'
- Rule 46(d): Registered buyer's name, address & Mod-36 validated GSTIN for B2B
- Rule 46(e): Buyer's full address & Place of Supply for B2C >= Rs 50,000
- Rule 46(i)/(n)/(q): Exact CGST == SGST split rates, State Name + 2-digit GST Code,
  Authorized Signatory block, Indian Rupees in words, and XSS-safe print-ready HTML preview.

An invoice is only drawn when every product has a known GST rate: Lemon never prints a guess.
"""

from __future__ import annotations

import html
import re
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from src.engine.gst import (
    GST_RATE_SLABS_PCT,
    VALID_STATE_CODES,
    compute_d2c_gst,
    format_inr,
    format_pct,
    get_gst_state_display,
    validate_gstin,
)
from src.ingest.shopify_csv import normalize_state_code
from src.schema import (
    MultiSlabCheckRequest,
    MultiSlabItemResult,
    ReconciliationException,
    Rule46InvoiceRequest,
    Rule46InvoiceResult,
    SafeEndState,
    SKUHsnOverrideRecord,
    TaxSupplyType,
)

ZERO = Decimal("0.00")
PAISE = Decimal("0.01")
HUNDRED = Decimal("100")
TWO = Decimal("2")
RULE46_INV_NO_RE = re.compile(r"^[A-Za-z0-9/-]{1,16}$")
ADDRESS_NEEDED_FROM = Decimal("50000.00")
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")

# Engine findings a founder reads on the invoice screen, in plain words.
_PLAIN_PROBLEMS = {
    "INVALID_AATO": "The yearly turnover saved in Setup is not a valid amount. Correct it in Setup.",
    "INVALID_SELLER_STATE": "Choose your business state in Setup.",
    "INVALID_BUYER_STATE": "Choose the customer's state.",
    "INVALID_BUYER_GSTIN": (
        "The customer's GST number is not valid. Check it, or leave it empty for a customer "
        "without GST."
    ),
    "GSTIN_STATE_MISMATCH": (
        "The customer's GST number is from another state than the one you chose. Check both "
        "before you send the invoice."
    ),
    "PRE_GST_SUPPLY_DATE": "The invoice date is before GST began on 1 July 2017. Choose a later date.",
    "EMPTY_ITEMS": "Add at least one product.",
}
# The unknown-rate block below says these better, once per product.
_COVERED_BY_RATE_BLOCK = frozenset({"GST_RATE_ASSUMED_UNVERIFIED", "TABLE12_HSN_UNLISTED"})

_ONES = (
    "",
    "One",
    "Two",
    "Three",
    "Four",
    "Five",
    "Six",
    "Seven",
    "Eight",
    "Nine",
    "Ten",
    "Eleven",
    "Twelve",
    "Thirteen",
    "Fourteen",
    "Fifteen",
    "Sixteen",
    "Seventeen",
    "Eighteen",
    "Nineteen",
)
_TENS = (
    "",
    "",
    "Twenty",
    "Thirty",
    "Forty",
    "Fifty",
    "Sixty",
    "Seventy",
    "Eighty",
    "Ninety",
)


def _two_digit_words(n: int) -> str:
    if n < 20:
        return _ONES[n]
    tens, ones = divmod(n, 10)
    return f"{_TENS[tens]} {_ONES[ones]}".strip()


def _indian_int_to_words(n: int) -> str:
    """Convert non-negative integer into Indian Numbering System words (Crore / Lakh / Thousand)."""
    if n == 0:
        return "Zero"
    parts: list[str] = []
    crores, rem = divmod(n, 10_000_000)
    if crores:
        parts.append(f"{_indian_int_to_words(crores)} Crore")
    lakhs, rem = divmod(rem, 100_000)
    if lakhs:
        parts.append(f"{_two_digit_words(lakhs)} Lakh")
    thousands, rem = divmod(rem, 1_000)
    if thousands:
        parts.append(f"{_two_digit_words(thousands)} Thousand")
    hundreds, rem = divmod(rem, 100)
    if hundreds:
        parts.append(f"{_ONES[hundreds]} Hundred")
    if rem:
        parts.append(_two_digit_words(rem))
    return " ".join(parts)


def amount_to_indian_words(amount: Decimal) -> str:
    """Convert exact Decimal Rupee amount to Indian invoice words."""
    if not amount.is_finite():
        return "Rupees Zero Only"
    try:
        q_amt = amount.quantize(PAISE, rounding=ROUND_HALF_UP)
    except InvalidOperation:
        return "Rupees Zero Only"
    prefix = "Minus " if q_amt < ZERO else ""
    total_paise = int(abs(q_amt) * HUNDRED)
    rupees, paise = divmod(total_paise, 100)
    rupee_words = _indian_int_to_words(rupees)
    if paise:
        paise_words = _two_digit_words(paise)
        unit = "Paisa" if paise == 1 else "Paise"
        return f"{prefix}Rupees {rupee_words} and {paise_words} {unit} Only"
    return f"{prefix}Rupees {rupee_words} Only"


def _render_rule46_html(
    req: Rule46InvoiceRequest,
    inv_no: str,
    supplier_state_display: str,
    place_of_supply_display: str,
    is_b2b: bool,
    supply_type: TaxSupplyType,
    items,
    total_taxable: Decimal,
    total_cgst: Decimal,
    total_sgst: Decimal,
    total_igst: Decimal,
    grand_total: Decimal,
    words: str,
) -> str:
    esc = html.escape
    date_text = (
        f"{req.invoice_date.day} {_MONTHS[req.invoice_date.month - 1]} {req.invoice_date.year}"
    )

    def money(amount: Decimal) -> str:
        return format_inr(amount, always_paise=True)

    def cell(label: str, value: str) -> str:
        return f"<td class='num' data-label='{label}'>{value}</td>"

    is_intra = supply_type == TaxSupplyType.INTRA_STATE
    rows_html = []
    for idx, it in enumerate(items, start=1):
        rate_label = (
            f"{format_pct(it.gst_rate / TWO)} + {format_pct(it.gst_rate / TWO)}"
            if is_intra
            else format_pct(it.gst_rate)
        )
        tax_cells = (
            cell("CGST", money(it.cgst)) + cell("SGST", money(it.sgst))
            if is_intra
            else cell("IGST", money(it.igst))
        )
        unit = "" if it.uqc == "NA" else f" {esc(it.uqc)}"
        rows_html.append(
            f"<tr>"
            f"<td data-label='#'>{idx}</td>"
            f"<td data-label='Item'><strong>{esc(it.description)}</strong>"
            f"{f'<br><small>Code: {esc(it.sku)}</small>' if it.sku else ''}</td>"
            f"<td data-label='HSN/SAC'>{esc(it.hsn_code or '—')}</td>"
            f"{cell('Qty', format(it.quantity.normalize(), 'f') + unit)}"
            f"{cell('Taxable value', money(it.taxable_value))}"
            f"{cell('GST rate', esc(rate_label))}"
            f"{tax_cells}"
            f"{cell('Total', f'<strong>{money(it.paid_amount)}</strong>')}"
            f"</tr>"
        )

    tax_headers = (
        "<th class='num'>CGST</th><th class='num'>SGST</th>"
        if is_intra
        else "<th class='num'>IGST</th>"
    )
    totals_tax_html = (
        f"<div><span>Total CGST:</span> <strong>{money(total_cgst)}</strong></div>"
        f"<div><span>Total SGST:</span> <strong>{money(total_sgst)}</strong></div>"
        if is_intra
        else f"<div><span>Total IGST:</span> <strong>{money(total_igst)}</strong></div>"
    )

    return (
        "<div class='r46-invoice'>"
        "<div class='r46-head'>"
        "<div>"
        "<div class='r46-badge'>Tax invoice</div>"
        f"<h3>{esc(req.supplier_name)}</h3>"
        f"<p>{esc(req.supplier_address)}</p>"
        f"<p><strong>GSTIN:</strong> {esc(req.supplier_gstin.strip().upper())} · "
        f"<strong>State:</strong> {esc(supplier_state_display)}</p>"
        "</div>"
        "<div class='r46-meta'>"
        f"<div><span>Invoice no:</span> <strong>{esc(inv_no)}</strong></div>"
        f"<div><span>Date:</span> <strong>{date_text}</strong></div>"
        f"<div><span>Place of supply:</span> <strong>{esc(place_of_supply_display)}</strong></div>"
        f"<div><span>Reverse charge:</span> <strong>{'Yes' if req.reverse_charge else 'No'}</strong></div>"
        "</div>"
        "</div>"
        "<div class='r46-buyer'>"
        f"<strong>Bill to:</strong> {esc(req.buyer_name)}"
        f"{f' · <strong>Buyer GSTIN:</strong> {esc(req.buyer_gstin.strip().upper())}' if is_b2b else ''}"
        f"{f'<br>{esc(req.buyer_address)}' if req.buyer_address else ''}"
        "</div>"
        "<table class='r46-table'>"
        "<thead><tr>"
        "<th>#</th><th>Item</th><th>HSN/SAC</th><th class='num'>Qty</th>"
        f"<th class='num'>Taxable value</th><th class='num'>GST rate</th>{tax_headers}<th class='num'>Total</th>"
        "</tr></thead>"
        f"<tbody>{''.join(rows_html)}</tbody>"
        "</table>"
        "<div class='r46-foot'>"
        "<div class='r46-words'>"
        f"<div><strong>Amount in words:</strong> {esc(words)}</div>"
        f"<div style='margin-top:14px;font-size:12px;color:#64748b;'>"
        f"For {esc(req.supplier_name)} · Authorised signatory"
        "</div>"
        "</div>"
        "<div class='r46-totals'>"
        f"<div><span>Taxable value:</span> <strong>{money(total_taxable)}</strong></div>"
        f"{totals_tax_html}"
        f"<div class='r46-grand'><span>Grand total:</span> <strong>{money(grand_total)}</strong></div>"
        "</div>"
        "</div>"
        "</div>"
    )


def _plain_problem(finding: ReconciliationException) -> str:
    """One engine finding as a sentence for the founder; empty when another sentence covers it."""
    if finding.code in _COVERED_BY_RATE_BLOCK:
        return ""
    if finding.code == "INVALID_LINE_ITEM":
        return (
            f'Check the quantity and price of "{finding.metadata.get("description", "")}". '
            "Both must be more than zero and not too large."
        )
    if finding.code == "TABLE12_HSN_INVALID":
        code = str(finding.metadata.get("hsn_code", ""))
        if not code:
            return ""
        return (
            f"The tax code {code} is too short for your business. Save the longer code under "
            "Product tax codes."
        )
    if finding.code == "HSN_RATE_CHECK":
        return f"Check the GST rate: {finding.narration}"
    return _PLAIN_PROBLEMS.get(finding.code, finding.narration)


def _rate_problems(items: tuple[MultiSlabItemResult, ...]) -> list[str]:
    """Products whose rate would be a guess, or was saved as something that is not a GST rate."""
    problems: list[str] = []
    for item in items:
        if item.category == "unlisted":
            problems.append(
                f'Lemon does not know the GST rate for "{item.description}". Pick the product '
                "type, or save its tax code and rate first."
            )
        elif item.category == "custom_override" and item.gst_rate * HUNDRED not in GST_RATE_SLABS_PCT:
            problems.append(
                f'The GST rate saved for "{item.description}" is {format_pct(item.gst_rate)}, '
                "which is not a GST rate. Correct it under Product tax codes."
            )
    return problems


def generate_rule46_invoice(
    request: Rule46InvoiceRequest,
    sku_hsn_overrides: dict[str, SKUHsnOverrideRecord] | None = None,
) -> Rule46InvoiceResult:
    """Validate all CGST Rule 46 requirements and build a compliant Tax Invoice + HTML preview."""
    errors: list[str] = []
    warnings: list[str] = []

    inv_no = request.invoice_no.strip()
    if not inv_no:
        errors.append("Write an invoice number, for example INV/001.")
    elif not RULE46_INV_NO_RE.match(inv_no):
        errors.append(
            f'Invoice number "{inv_no}" cannot be used. Use at most 16 characters: letters, '
            "numbers, / and - only."
        )

    supplier_code = normalize_state_code(request.supplier_state)
    buyer_code = normalize_state_code(request.buyer_state)
    supply_type = (
        TaxSupplyType.INTRA_STATE if supplier_code == buyer_code else TaxSupplyType.INTER_STATE
    )

    sup_gstin_res = validate_gstin(request.supplier_gstin)
    if not sup_gstin_res.valid:
        errors.append("Your GST number is not valid. Check it in Setup.")
    elif supplier_code in VALID_STATE_CODES and sup_gstin_res.state_code != supplier_code:
        errors.append(
            "Your GST number is from another state than your business state. Check both in Setup."
        )

    if not request.supplier_name.strip() or not request.supplier_address.strip():
        errors.append("Add your business name and business address.")

    if not request.buyer_name.strip():
        errors.append("Add the customer's name.")

    if any(not item.description.strip() for item in request.items):
        errors.append("Write the name of each product.")

    is_b2b = bool(request.buyer_gstin.strip())
    if is_b2b and not request.buyer_address.strip():
        warnings.append(
            "Add the customer's address. A bill to a business with a GST number needs it."
        )

    gst_res = compute_d2c_gst(
        MultiSlabCheckRequest(
            seller_state=request.supplier_state,
            buyer_state=request.buyer_state,
            buyer_gstin=request.buyer_gstin,
            aato_inr=request.aato_inr,
            is_combo_pack=False,
            items=request.items,
            supply_date=request.invoice_date,
        ),
        sku_hsn_overrides=sku_hsn_overrides,
    )

    for ex in gst_res.exceptions:
        message = _plain_problem(ex)
        if not message:
            continue
        if ex.severity == SafeEndState.HARD_INTEGRITY_BLOCK:
            errors.append(message)
        else:
            warnings.append(message)

    # Rule 46(e): a B2C invoice of Rs 50,000 or more needs the buyer's address and place of supply.
    if (
        not is_b2b
        and gst_res.total_paid >= ADDRESS_NEEDED_FROM
        and not request.buyer_address.strip()
    ):
        warnings.append(
            f"Add the customer's full address. A bill of {format_inr(ADDRESS_NEEDED_FROM)} "
            "or more needs it."
        )

    rate_problems = _rate_problems(gst_res.items)
    dedup_errors = tuple(dict.fromkeys([*errors, *rate_problems]))
    dedup_warnings = tuple(dict.fromkeys(warnings))
    if rate_problems:
        # One unknown rate makes the totals a guess, so no figure is returned.
        return Rule46InvoiceResult(
            safe_end_state=SafeEndState.HARD_INTEGRITY_BLOCK,
            invoice_no=inv_no,
            invoice_date=request.invoice_date,
            is_b2b=is_b2b,
            place_of_supply=buyer_code,
            supply_type=supply_type,
            validation_errors=dedup_errors,
            warnings=dedup_warnings,
        )
    words = amount_to_indian_words(gst_res.total_paid)
    table_rows = gst_res.table_12a_b2b if is_b2b else gst_res.table_12b_b2c

    if dedup_errors:
        return Rule46InvoiceResult(
            safe_end_state=SafeEndState.HARD_INTEGRITY_BLOCK,
            invoice_no=inv_no,
            invoice_date=request.invoice_date,
            is_b2b=is_b2b,
            place_of_supply=buyer_code,
            supply_type=supply_type,
            total_taxable=gst_res.total_taxable,
            total_cgst=gst_res.total_cgst,
            total_sgst=gst_res.total_sgst,
            total_igst=gst_res.total_igst,
            grand_total=gst_res.total_paid,
            amount_in_words=words,
            items=gst_res.items,
            table_12_rows=table_rows,
            validation_errors=dedup_errors,
            warnings=dedup_warnings,
            html_preview="",
        )

    html_preview = _render_rule46_html(
        req=request,
        inv_no=inv_no,
        supplier_state_display=get_gst_state_display(supplier_code),
        place_of_supply_display=get_gst_state_display(buyer_code),
        is_b2b=is_b2b,
        supply_type=gst_res.supply_type,
        items=gst_res.items,
        total_taxable=gst_res.total_taxable,
        total_cgst=gst_res.total_cgst,
        total_sgst=gst_res.total_sgst,
        total_igst=gst_res.total_igst,
        grand_total=gst_res.total_paid,
        words=words,
    )

    state = SafeEndState.NEEDS_REVIEW if dedup_warnings else SafeEndState.AUTO_VERIFIED
    return Rule46InvoiceResult(
        safe_end_state=state,
        invoice_no=inv_no,
        invoice_date=request.invoice_date,
        is_b2b=is_b2b,
        place_of_supply=buyer_code,
        supply_type=gst_res.supply_type,
        total_taxable=gst_res.total_taxable,
        total_cgst=gst_res.total_cgst,
        total_sgst=gst_res.total_sgst,
        total_igst=gst_res.total_igst,
        grand_total=gst_res.total_paid,
        amount_in_words=words,
        items=gst_res.items,
        table_12_rows=table_rows,
        validation_errors=(),
        warnings=dedup_warnings,
        html_preview=html_preview,
    )
