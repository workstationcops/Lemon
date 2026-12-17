"""Deterministic CGST Rule 46 GST Tax Invoice generator (exact Decimal, zero floats).

Enforces statutory CGST Rule 46 compliance:
- Rule 46(a): Supplier legal name, address & Mod-36 validated GSTIN
- Rule 46(b): Invoice number <= 16 characters containing only letters, digits, '/' or '-'
- Rule 46(d): Registered buyer's name, address & Mod-36 validated GSTIN for B2B
- Rule 46(e): Buyer's full address & Place of Supply for B2C >= Rs 50,000
- Rule 46(i)/(n)/(q): Exact CGST == SGST split rates, State Name + 2-digit GST Code,
  Authorized Signatory block, Indian Rupees in words, and XSS-safe print-ready HTML preview.
"""

from __future__ import annotations

import html
import re
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from src.engine.gst import (
    VALID_STATE_CODES,
    compute_d2c_gst,
    get_gst_state_display,
    validate_gstin,
)
from src.ingest.shopify_csv import normalize_state_code
from src.schema import (
    MultiSlabCheckRequest,
    Rule46InvoiceRequest,
    Rule46InvoiceResult,
    SafeEndState,
    TaxSupplyType,
)

ZERO = Decimal("0.00")
PAISE = Decimal("0.01")
HUNDRED = Decimal("100")
TWO = Decimal("2")
RULE46_INV_NO_RE = re.compile(r"^[A-Za-z0-9/-]{1,16}$")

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


def _format_pct(rate: Decimal) -> str:
    """Format Decimal tax rate (e.g. 0.05 -> '5%', 0.025 -> '2.5%') without integer truncation."""
    pct = (rate * HUNDRED).normalize()
    text = format(pct, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return f"{text}%"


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
    is_intra = supply_type == TaxSupplyType.INTRA_STATE
    rows_html = []
    for idx, it in enumerate(items, start=1):
        rate_label = (
            f"{_format_pct(it.gst_rate / TWO)} + {_format_pct(it.gst_rate / TWO)}"
            if is_intra
            else _format_pct(it.gst_rate)
        )
        tax_cells = (
            f"<td class='num'>Rs {it.cgst}</td><td class='num'>Rs {it.sgst}</td>"
            if is_intra
            else f"<td class='num'>Rs {it.igst}</td>"
        )
        rows_html.append(
            f"<tr>"
            f"<td>{idx}</td>"
            f"<td><strong>{esc(it.description)}</strong>"
            f"{f'<br><small>SKU: {esc(it.sku)}</small>' if it.sku else ''}</td>"
            f"<td>{esc(it.hsn_code or '—')}</td>"
            f"<td class='num'>{it.quantity} {esc(it.uqc)}</td>"
            f"<td class='num'>Rs {it.taxable_value}</td>"
            f"<td class='num'>{esc(rate_label)}</td>"
            f"{tax_cells}"
            f"<td class='num'><strong>Rs {it.paid_amount}</strong></td>"
            f"</tr>"
        )

    tax_headers = (
        "<th class='num'>CGST</th><th class='num'>SGST</th>"
        if is_intra
        else "<th class='num'>IGST</th>"
    )
    totals_tax_html = (
        f"<div><span>Total CGST:</span> <strong>Rs {total_cgst}</strong></div>"
        f"<div><span>Total SGST:</span> <strong>Rs {total_sgst}</strong></div>"
        if is_intra
        else f"<div><span>Total IGST:</span> <strong>Rs {total_igst}</strong></div>"
    )

    return (
        "<div class='r46-invoice'>"
        "<div class='r46-head'>"
        "<div>"
        "<div class='r46-badge'>TAX INVOICE (CGST RULE 46)</div>"
        f"<h3>{esc(req.supplier_name)}</h3>"
        f"<p>{esc(req.supplier_address)}</p>"
        f"<p><strong>GSTIN:</strong> {esc(req.supplier_gstin.strip().upper())} · "
        f"<strong>State:</strong> {esc(supplier_state_display)}</p>"
        "</div>"
        "<div class='r46-meta'>"
        f"<div><span>Invoice No:</span> <strong>{esc(inv_no)}</strong></div>"
        f"<div><span>Date:</span> <strong>{req.invoice_date.isoformat()}</strong></div>"
        f"<div><span>Type:</span> <strong>{'B2B Tax Invoice' if is_b2b else 'B2C Retail Invoice'}</strong></div>"
        f"<div><span>Place of Supply:</span> <strong>{esc(place_of_supply_display)}</strong></div>"
        f"<div><span>Reverse Charge:</span> <strong>{'Yes' if req.reverse_charge else 'No'}</strong></div>"
        "</div>"
        "</div>"
        "<div class='r46-buyer'>"
        f"<strong>Bill To:</strong> {esc(req.buyer_name)}"
        f"{f' · <strong>Buyer GSTIN:</strong> {esc(req.buyer_gstin.strip().upper())}' if is_b2b else ''}"
        f"{f'<br>{esc(req.buyer_address)}' if req.buyer_address else ''}"
        "</div>"
        "<table class='r46-table'>"
        "<thead><tr>"
        "<th>#</th><th>Item Description</th><th>HSN/SAC</th><th class='num'>Qty</th>"
        f"<th class='num'>Taxable</th><th class='num'>GST Rate</th>{tax_headers}<th class='num'>Total</th>"
        "</tr></thead>"
        f"<tbody>{''.join(rows_html)}</tbody>"
        "</table>"
        "<div class='r46-foot'>"
        "<div class='r46-words'>"
        f"<div><strong>Amount in Words:</strong> {esc(words)}</div>"
        f"<div style='margin-top:14px;font-size:12px;color:#64748b;'>"
        f"For <strong>{esc(req.supplier_name)}</strong> — Authorized Signatory (Computer-generated Rule 46 Invoice)"
        "</div>"
        "</div>"
        "<div class='r46-totals'>"
        f"<div><span>Taxable Value:</span> <strong>Rs {total_taxable}</strong></div>"
        f"{totals_tax_html}"
        f"<div class='r46-grand'><span>Grand Total:</span> <strong>Rs {grand_total}</strong></div>"
        "</div>"
        "</div>"
        "</div>"
    )


def generate_rule46_invoice(request: Rule46InvoiceRequest) -> Rule46InvoiceResult:
    """Validate all CGST Rule 46 requirements and build a compliant Tax Invoice + HTML preview."""
    errors: list[str] = []
    warnings: list[str] = []

    inv_no = request.invoice_no.strip()
    if not RULE46_INV_NO_RE.match(inv_no):
        errors.append(
            f"Invoice number '{inv_no}' breaks CGST Rule 46(b): must be 1 to 16 characters "
            "using only letters, numbers, '/' or '-'."
        )

    supplier_code = normalize_state_code(request.supplier_state)
    buyer_code = normalize_state_code(request.buyer_state)
    supply_type = (
        TaxSupplyType.INTRA_STATE if supplier_code == buyer_code else TaxSupplyType.INTER_STATE
    )

    sup_gstin_res = validate_gstin(request.supplier_gstin)
    if not sup_gstin_res.valid:
        errors.append(f"Supplier GSTIN invalid: {sup_gstin_res.error}")
    elif supplier_code in VALID_STATE_CODES and sup_gstin_res.state_code != supplier_code:
        errors.append(
            f"Supplier GSTIN state ({sup_gstin_res.state_code}) does not match supplier state ({supplier_code})."
        )

    if not request.supplier_name.strip() or not request.supplier_address.strip():
        errors.append("Supplier legal name and address are mandatory under CGST Rule 46(a).")

    if not request.buyer_name.strip():
        errors.append("Buyer name is mandatory on the invoice.")

    is_b2b = bool(request.buyer_gstin.strip())
    if is_b2b and not request.buyer_address.strip():
        warnings.append(
            "CGST Rule 46(d): Registered buyer's address is mandatory on B2B tax invoices."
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
        )
    )

    for ex in gst_res.exceptions:
        if ex.severity == SafeEndState.HARD_INTEGRITY_BLOCK:
            errors.append(ex.narration)
        else:
            warnings.append(ex.narration)

    # Rule 46(e): B2C invoice >= Rs 50,000 requires buyer's full address & Place of Supply!
    if not is_b2b and gst_res.total_paid >= Decimal("50000.00") and not request.buyer_address.strip():
        warnings.append(
            "CGST Rule 46(e): B2C invoices of Rs 50,000 or more require the customer's full address and Place of Supply."
        )

    dedup_errors = tuple(dict.fromkeys(errors))
    dedup_warnings = tuple(dict.fromkeys(warnings))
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
