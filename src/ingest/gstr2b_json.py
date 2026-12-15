"""Deterministic GSTN GSTR-2B JSON parser using exact Decimal parsing."""

from __future__ import annotations

import json
from datetime import date, datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any

from src.schema import GSTR2BDocument, GSTR2BInvoice, MAX_SAFE_MONEY

ZERO = Decimal("0.00")
PAISE = Decimal("0.01")
MAX_GSTR2B_BYTES = 10 * 1024 * 1024
MIN_GST_DATE = date(2017, 7, 1)
MAX_GST_DATE = date(2100, 12, 31)

ROOT = Path(__file__).resolve().parents[2]
SAMPLE_GSTR2B_PATH = ROOT / "datasets" / "sample_gstr2b" / "gstr2b_dec_2026.json"


def _parse_money(raw: Any, field: str, errors: list[str]) -> Decimal:
    if raw is None or raw == "":
        return ZERO
    if isinstance(raw, bool):
        errors.append(f"Invalid boolean monetary value in GSTR-2B field '{field}'.")
        return ZERO
    try:
        val = Decimal(str(raw).strip().replace(",", ""))
    except InvalidOperation:
        errors.append(f"Invalid numeric value {raw!r} in GSTR-2B field '{field}'.")
        return ZERO
    if not val.is_finite() or val < ZERO or val > MAX_SAFE_MONEY:
        errors.append(
            f"Out-of-range or negative value {raw!r} in GSTR-2B field '{field}'."
        )
        return ZERO
    return val.quantize(PAISE, rounding=ROUND_HALF_UP)


def _parse_dt(raw: Any, errors: list[str], inv_label: str) -> date | None:
    if raw is None:
        return None
    token = str(raw).strip()
    if not token:
        return None
    parsed: date | None = None
    if len(token) == 10 and token[4] == "-" and token[7] == "-":
        try:
            parsed = date.fromisoformat(token)
        except ValueError:
            parsed = None
    if parsed is None:
        for fmt in ("%d-%m-%Y", "%d/%m/%Y", "%d-%b-%Y"):
            try:
                parsed = datetime.strptime(token, fmt).date()
                break
            except ValueError:
                continue
    if parsed is None or parsed < MIN_GST_DATE or parsed > MAX_GST_DATE:
        errors.append(f"Invalid invoice date {token!r} on GSTR-2B invoice '{inv_label}'.")
        return None
    return parsed


def _extract_amounts(
    entry: dict[str, Any], errors: list[str], inv_label: str = ""
) -> tuple[Decimal, Decimal, Decimal, Decimal, Decimal, Decimal]:
    """Read top-level GSTN invoice amounts OR sum nested inv['items'] tax lines."""
    items = entry.get("items")
    has_top_tx = any(k in entry for k in ("txval", "igst", "cgst", "sgst", "iamt", "camt", "samt"))
    if has_top_tx:
        txval = _parse_money(entry.get("txval"), "txval", errors)
        cgst = _parse_money(entry.get("cgst", entry.get("camt")), "cgst", errors)
        sgst = _parse_money(entry.get("sgst", entry.get("samt")), "sgst", errors)
        igst = _parse_money(entry.get("igst", entry.get("iamt")), "igst", errors)
        cess = _parse_money(entry.get("cess", entry.get("csamt")), "cess", errors)
    elif isinstance(items, list):
        txval = cgst = sgst = igst = cess = ZERO
        for item in items:
            if not isinstance(item, dict):
                errors.append(f"Malformed item row on GSTR-2B invoice '{inv_label}'.")
                continue
            txval += _parse_money(item.get("txval"), "items.txval", errors)
            cgst += _parse_money(item.get("cgst", item.get("camt")), "items.cgst", errors)
            sgst += _parse_money(item.get("sgst", item.get("samt")), "items.sgst", errors)
            igst += _parse_money(item.get("igst", item.get("iamt")), "items.igst", errors)
            cess += _parse_money(item.get("cess", item.get("csamt")), "items.cess", errors)
    else:
        if "items" in entry and items is not None:
            errors.append(f"Invalid 'items' structure on GSTR-2B invoice '{inv_label}'.")
        txval = cgst = sgst = igst = cess = ZERO

    val = _parse_money(entry.get("val"), "val", errors)
    if val == ZERO and txval > ZERO:
        val = txval + cgst + sgst + igst + cess
    return txval, cgst, sgst, igst, cess, val


def parse_gstr2b_json(raw_json: str) -> GSTR2BDocument:
    """Parse an official GSTN GSTR-2B JSON export using zero-float Decimal strings."""
    cleaned_json = (raw_json or "").lstrip("\ufeff")
    if not cleaned_json.strip():
        return GSTR2BDocument(parse_errors=("GSTR-2B JSON input is empty.",))
    if len(cleaned_json.encode("utf-8", errors="replace")) > MAX_GSTR2B_BYTES:
        return GSTR2BDocument(parse_errors=("GSTR-2B JSON exceeds maximum 10 MB limit.",))

    try:
        parsed_raw = json.loads(cleaned_json, parse_float=str, parse_int=str)
    except json.JSONDecodeError as exc:
        return GSTR2BDocument(parse_errors=(f"Invalid GSTR-2B JSON syntax: {exc.msg}",))

    if not isinstance(parsed_raw, dict):
        return GSTR2BDocument(parse_errors=("GSTR-2B JSON root must be a JSON object.",))

    root = parsed_raw.get("data") if isinstance(parsed_raw.get("data"), dict) else parsed_raw
    errors: list[str] = []

    recipient_gstin = str(root.get("gstin") or "").strip().upper()
    return_period = str(root.get("rtnprd") or "").strip()
    generated_date = str(root.get("gendt") or "").strip()

    docdata = root.get("docdata")
    if docdata is None or not isinstance(docdata, dict):
        errors.append("Missing 'docdata' section in GSTR-2B JSON.")
        return GSTR2BDocument(
            recipient_gstin=recipient_gstin,
            return_period=return_period,
            generated_date=generated_date,
            parse_errors=tuple(errors),
        )

    invoices: list[GSTR2BInvoice] = []
    b2b_blocks = docdata.get("b2b") or []
    if not isinstance(b2b_blocks, list):
        errors.append("Invalid 'docdata.b2b' format (expected list).")
        b2b_blocks = []

    for supplier in b2b_blocks:
        if not isinstance(supplier, dict):
            errors.append("Malformed supplier entry inside 'docdata.b2b'.")
            continue
        ctin = str(supplier.get("ctin") or "").strip().upper()
        trdnm = str(supplier.get("trdnm") or "").strip()
        inv_list = supplier.get("inv") or []
        if not isinstance(inv_list, list):
            errors.append(f"Invalid 'inv' list for supplier '{ctin}'.")
            continue
        for inv in inv_list:
            if not isinstance(inv, dict):
                errors.append(f"Malformed invoice entry for supplier '{ctin}'.")
                continue
            inum = str(inv.get("inum") or "").strip()
            dt_val = _parse_dt(inv.get("dt"), errors, inum or ctin)
            txval, cgst, sgst, igst, cess, val = _extract_amounts(inv, errors, inum or ctin)
            rev_flag = str(inv.get("rev") or "N").strip().upper() == "Y"
            itc_flag = str(inv.get("itcavl") or "Y").strip().upper() != "N"
            invoices.append(
                GSTR2BInvoice(
                    supplier_gstin=ctin,
                    supplier_name=trdnm,
                    doc_type="INV",
                    invoice_no=inum,
                    invoice_date=dt_val,
                    place_of_supply=str(inv.get("pos") or "").strip(),
                    reverse_charge=rev_flag,
                    itc_available=itc_flag,
                    portal_reason=str(inv.get("rsn") or "").strip(),
                    taxable_value=txval,
                    cgst=cgst,
                    sgst=sgst,
                    igst=igst,
                    cess=cess,
                    invoice_total=val,
                )
            )

    notes: list[GSTR2BInvoice] = []
    cdnr_blocks = docdata.get("cdnr") or []
    if not isinstance(cdnr_blocks, list):
        errors.append("Invalid 'docdata.cdnr' format (expected list).")
        cdnr_blocks = []

    for supplier in cdnr_blocks:
        if not isinstance(supplier, dict):
            errors.append("Malformed supplier entry inside 'docdata.cdnr'.")
            continue
        ctin = str(supplier.get("ctin") or "").strip().upper()
        trdnm = str(supplier.get("trdnm") or "").strip()
        nt_list = supplier.get("nt") or []
        if not isinstance(nt_list, list):
            errors.append(f"Invalid 'nt' list for CDNR supplier '{ctin}'.")
            continue
        for nt in nt_list:
            if not isinstance(nt, dict):
                errors.append(f"Malformed CDNR note entry for supplier '{ctin}'.")
                continue
            ntnum = str(nt.get("ntnum") or nt.get("inum") or "").strip()
            typ_raw = str(nt.get("typ") or "C").strip().upper()
            doc_type = "DN" if typ_raw.startswith("D") else "CN"
            dt_val = _parse_dt(nt.get("dt"), errors, ntnum or ctin)
            txval, cgst, sgst, igst, cess, val = _extract_amounts(nt, errors, ntnum or ctin)
            rev_flag = str(nt.get("rev") or "N").strip().upper() == "Y"
            itc_flag = str(nt.get("itcavl") or "Y").strip().upper() != "N"
            notes.append(
                GSTR2BInvoice(
                    supplier_gstin=ctin,
                    supplier_name=trdnm,
                    doc_type=doc_type,
                    invoice_no=ntnum,
                    invoice_date=dt_val,
                    place_of_supply=str(nt.get("pos") or "").strip(),
                    reverse_charge=rev_flag,
                    itc_available=itc_flag,
                    portal_reason=str(nt.get("rsn") or "").strip(),
                    taxable_value=txval,
                    cgst=cgst,
                    sgst=sgst,
                    igst=igst,
                    cess=cess,
                    invoice_total=val,
                )
            )

    return GSTR2BDocument(
        recipient_gstin=recipient_gstin,
        return_period=return_period,
        generated_date=generated_date,
        invoices=tuple(invoices),
        credit_debit_notes=tuple(notes),
        parse_errors=tuple(errors),
    )


def load_sample_gstr2b_json() -> str:
    """Return built-in December 2026 sample GSTN GSTR-2B JSON for 1-click UI testing."""
    return SAMPLE_GSTR2B_PATH.read_text(encoding="utf-8")
