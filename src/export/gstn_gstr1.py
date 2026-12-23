"""Deterministic official GSTN GSTR-1 Offline Utility JSON builder and validator.

Pure symbolic Decimal module (zero floats, zero AI/HTTP client imports, zero circular
imports from engine.gsp_bridge). Emits the GSTN GSTR-1 offline JSON structure
(version GST3.2.2) with Table 4 B2B, Table 5 B2CL (Rs 1 lakh threshold w.e.f. Aug 1,
2024), Table 7 B2CS, Table 9B CDNR/CDNUR, Table 6A Exports, May 2025 Table 12 HSN and
mandatory Table 13 document issue summary.
"""

from __future__ import annotations

import json
import re
from datetime import date
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

from src.engine.gst import (
    B2CL_INVOICE_THRESHOLD_INR,
    GST_STATE_PREFIX_MAP,
    lookup_hsn,
    validate_gstin,
)
from src.schema import GSPOutwardSupplyLine

ZERO = Decimal("0.00")
PAISE = Decimal("0.01")
HUNDRED = Decimal("100")
TWO_DECIMALS = Decimal("0.01")

GSTN_GSTR1_VERSION = "GST3.2.2"
VALID_GST_SLABS = (
    Decimal("0"),
    Decimal("0.25"),
    Decimal("1.5"),
    Decimal("3"),
    Decimal("5"),
    Decimal("7.5"),
    Decimal("12"),
    Decimal("18"),
    Decimal("28"),
    Decimal("40"),
)
VALID_UQCS = frozenset(
    {
        "BAG",
        "BAL",
        "BDL",
        "BKL",
        "BOU",
        "BOX",
        "BTL",
        "BUN",
        "CAN",
        "CBM",
        "CCM",
        "CMS",
        "CTN",
        "DOZ",
        "DRM",
        "GGK",
        "GMS",
        "GRS",
        "GYD",
        "KGS",
        "KLR",
        "KME",
        "LTR",
        "MLT",
        "MTR",
        "MTS",
        "NA",
        "NOS",
        "OTH",
        "PAC",
        "PCS",
        "PRS",
        "QTL",
        "ROL",
        "SET",
        "SQF",
        "SQM",
        "SQY",
        "TBS",
        "TGM",
        "THD",
        "TON",
        "TUB",
        "UGS",
        "UNT",
        "YDS",
    }
)

_FP_RE = re.compile(r"^(0[1-9]|1[0-2])(20[1-9][0-9])$")
_DDMMYYYY_RE = re.compile(r"^(0[1-9]|[12][0-9]|3[01])-(0[1-9]|1[0-2])-(19|20)[0-9]{2}$")
_GSTN_NUMERIC_KEYS = frozenset(
    {
        "val",
        "txval",
        "rt",
        "iamt",
        "camt",
        "samt",
        "csamt",
        "qty",
        "num",
        "totnum",
        "cancel",
        "net_issue",
        "nil_amt",
        "expt_amt",
        "ngsup_amt",
    }
)
_CREDIT_NOTE_KINDS = frozenset({"cdnr_credit_note", "cdnur_credit_note"})
_DEBIT_NOTE_KINDS = frozenset({"cdnr_debit_note", "cdnur_debit_note"})
_ALL_NOTE_KINDS = _CREDIT_NOTE_KINDS | _DEBIT_NOTE_KINDS


def _q(value: Decimal) -> Decimal:
    return value.quantize(PAISE, rounding=ROUND_HALF_UP)


def _fmt_money(value: Decimal) -> str:
    return format(_q(value), "f")


def _fmt_qty(value: Decimal) -> str:
    return format(_q(value), "f")


def _strip_rate_text(rate: Decimal) -> str:
    text = format(rate, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def _format_rate(rate: Decimal) -> str:
    quantized = rate.quantize(TWO_DECIMALS, rounding=ROUND_HALF_UP)
    return _strip_rate_text(quantized)


def infer_gst_rate_pct(
    taxable_value: Decimal,
    cgst: Decimal,
    sgst: Decimal,
    igst: Decimal,
    explicit_rate: Decimal | None = None,
) -> str:
    """Infer the GSTN rate string from explicit rate or exact tax / taxable ratio."""
    if explicit_rate is not None:
        return _format_rate(explicit_rate)
    tx = _q(taxable_value)
    if tx <= ZERO:
        return "0"
    raw_pct = ((_q(cgst) + _q(sgst) + _q(igst)) * HUNDRED) / tx
    best_slab: Decimal | None = None
    best_diff: Decimal | None = None
    for slab in VALID_GST_SLABS:
        diff = abs(raw_pct - slab)
        if best_diff is None or diff < best_diff:
            best_diff = diff
            best_slab = slab
    if best_slab is not None and best_diff is not None and best_diff <= Decimal("0.20"):
        return _format_rate(best_slab)
    return _format_rate(raw_pct)


def format_gstn_date(dt: date | None, fp: str) -> str:
    """Format a calendar date as DD-MM-YYYY, falling back to the 15th of the return period."""
    if dt is not None:
        return dt.strftime("%d-%m-%Y")
    cleaned = fp.strip()
    if len(cleaned) == 6 and cleaned.isdigit():
        return f"15-{cleaned[:2]}-{cleaned[2:]}"
    return "15-01-2026"


def _doc_series_prefix(doc_no: str) -> str:
    cleaned = doc_no.strip().upper()
    if not cleaned:
        return "DOC"
    if cleaned.isdigit():
        return ""
    if "-" in cleaned:
        parts = [p for p in cleaned.split("-") if p]
        if len(parts) >= 2:
            return "-".join(parts[:-1])
    alpha = re.match(r"^[A-Z]+", cleaned)
    if alpha:
        return alpha.group(0)
    return cleaned[:8]


def _hsn_uqc_and_desc(
    hsn_sc: str,
    line: GSPOutwardSupplyLine,
) -> tuple[str, str]:
    cleaned = hsn_sc.strip()
    is_service = cleaned.startswith("99")
    entry = lookup_hsn(cleaned) if cleaned else None
    if is_service:
        uqc = "NA"
        desc = (entry.description if entry is not None and entry.description else "Services")
    else:
        raw_uqc = line.uqc.strip().upper()
        if raw_uqc in VALID_UQCS:
            uqc = raw_uqc
        elif entry is not None and entry.uqc.strip().upper() in VALID_UQCS:
            uqc = entry.uqc.strip().upper()
        else:
            uqc = "PCS"
        desc = (entry.description if entry is not None and entry.description else "Goods")
    desc = desc.strip()[:30] or ("Services" if is_service else "Goods")
    return uqc, desc


def _item_det(
    line: GSPOutwardSupplyLine,
    *,
    seller_state_prefix: str,
    pos: str,
    igst: Decimal,
    cgst: Decimal,
    sgst: Decimal,
    cess: Decimal,
    taxable: Decimal,
    inter_override: bool | None = None,
) -> dict[str, str]:
    rate = infer_gst_rate_pct(
        taxable,
        cgst,
        sgst,
        igst,
        explicit_rate=line.gst_rate_pct,
    )
    is_inter = (
        inter_override
        if inter_override is not None
        else (pos != seller_state_prefix or igst > ZERO)
    )
    det: dict[str, str] = {
        "txval": _fmt_money(taxable),
        "rt": rate,
        "csamt": _fmt_money(cess),
    }
    if is_inter:
        det["iamt"] = _fmt_money(igst)
    else:
        det["camt"] = _fmt_money(cgst)
        det["samt"] = _fmt_money(sgst)
    return det


def build_gstn_gstr1_payload(
    *,
    gstin: str,
    fp: str,
    lines: list[GSPOutwardSupplyLine],
    seller_state_prefix: str = "",
    cancelled_doc_nos: list[str] | None = None,
    version: str = GSTN_GSTR1_VERSION,
) -> dict[str, Any]:
    """Build the official GSTN GSTR-1 Offline Utility JSON payload from validated lines."""
    gstin_clean = gstin.strip().upper()
    fp_clean = fp.strip()
    seller = seller_state_prefix.strip() or gstin_clean[:2]
    cancelled_set = {
        str(item).strip().upper() for item in (cancelled_doc_nos or []) if str(item).strip()
    }

    b2b_map: dict[str, dict[tuple[str, str, str, str, str], dict[str, Any]]] = {}
    b2cl_map: dict[str, dict[tuple[str, str, str], dict[str, Any]]] = {}
    b2cs_buckets: dict[tuple[str, str, str, str], dict[str, Decimal]] = {}
    cdnr_map: dict[str, dict[tuple[str, str, str, str, str, str, str], dict[str, Any]]] = {}
    cdnur_map: dict[tuple[str, str, str, str, str], dict[str, Any]] = {}
    exp_map: dict[str, dict[tuple[str, str], dict[str, Any]]] = {}
    hsn_b2b: dict[tuple[str, str, str], dict[str, Decimal]] = {}
    hsn_b2c: dict[tuple[str, str, str], dict[str, Decimal]] = {}
    hsn_desc: dict[str, str] = {}
    nil_totals: dict[str, dict[str, Decimal]] = {}
    saw_nil_kind = False
    doc_series: dict[int, dict[str, list[str]]] = {1: {}, 4: {}, 5: {}}
    seen_docs: set[tuple[int, str, str]] = set()

    def _record_doc(doc_num: int, doc_no: str) -> None:
        clean_doc = doc_no.strip()
        if not clean_doc:
            return
        prefix = _doc_series_prefix(clean_doc)
        seen = (doc_num, prefix, clean_doc.upper())
        if seen not in seen_docs:
            seen_docs.add(seen)
            doc_series[doc_num].setdefault(prefix, []).append(clean_doc)

    # Register cancelled-only document numbers (absent from taxable outward_lines) in Table 13.
    for cancelled_doc in cancelled_doc_nos or []:
        clean_cancelled = str(cancelled_doc).strip()
        if not clean_cancelled:
            continue
        cancelled_prefix = _doc_series_prefix(clean_cancelled)
        cancelled_upper = clean_cancelled.upper()
        if cancelled_prefix.startswith("CN") or cancelled_upper.startswith("CN"):
            cancelled_doc_num = 5
        elif cancelled_prefix.startswith("DN") or cancelled_upper.startswith("DN"):
            cancelled_doc_num = 4
        else:
            cancelled_doc_num = 1
        _record_doc(cancelled_doc_num, clean_cancelled)

    # Pre-compute multi-line B2C invoice totals per (doc_no, POS) for B2CL threshold routing.
    b2c_invoice_totals: dict[tuple[str, str], Decimal] = {}
    for line in lines:
        if line.supply_kind.strip().lower() != "b2c":
            continue
        line_pos = line.place_of_supply.strip()
        line_key = (line.doc_no.strip().upper(), line_pos)
        line_total = _q(
            _q(line.taxable_value)
            + _q(line.cgst)
            + _q(line.sgst)
            + _q(line.igst)
            + _q(line.cess)
        )
        b2c_invoice_totals[line_key] = _q(
            b2c_invoice_totals.get(line_key, ZERO) + line_total
        )

    def _rate_sort_key(rate: str) -> tuple[int, Decimal, str]:
        try:
            return (0, Decimal(rate), rate)
        except InvalidOperation:
            return (1, ZERO, rate)

    def _add_item(
        items_map: dict[str, dict[str, Decimal]],
        rate: str,
        taxable: Decimal,
        cgst: Decimal,
        sgst: Decimal,
        igst: Decimal,
        cess: Decimal,
    ) -> None:
        rec = items_map.get(rate)
        if rec is None:
            rec = {
                "txval": ZERO,
                "iamt": ZERO,
                "camt": ZERO,
                "samt": ZERO,
                "csamt": ZERO,
            }
            items_map[rate] = rec
        rec["txval"] = _q(rec["txval"] + taxable)
        rec["iamt"] = _q(rec["iamt"] + igst)
        rec["camt"] = _q(rec["camt"] + cgst)
        rec["samt"] = _q(rec["samt"] + sgst)
        rec["csamt"] = _q(rec["csamt"] + cess)

    def _render_items(
        items_map: dict[str, dict[str, Decimal]],
        *,
        force_inter: bool,
        pos: str,
    ) -> list[dict[str, Any]]:
        rendered: list[dict[str, Any]] = []
        sorted_items = sorted(items_map.items(), key=lambda kv: _rate_sort_key(kv[0]))
        for idx, (rate, rec) in enumerate(sorted_items, start=1):
            is_inter = force_inter or pos != seller or rec["iamt"] > ZERO
            det: dict[str, str] = {
                "txval": _fmt_money(rec["txval"]),
                "rt": rate,
                "csamt": _fmt_money(rec["csamt"]),
            }
            if is_inter:
                det["iamt"] = _fmt_money(rec["iamt"])
            else:
                det["camt"] = _fmt_money(rec["camt"])
                det["samt"] = _fmt_money(rec["samt"])
            rendered.append({"num": idx, "itm_det": det})
        return rendered

    def _render_exp_items(items_map: dict[str, dict[str, Decimal]]) -> list[dict[str, str]]:
        rendered: list[dict[str, str]] = []
        sorted_items = sorted(items_map.items(), key=lambda kv: _rate_sort_key(kv[0]))
        for rate, rec in sorted_items:
            rendered.append(
                {
                    "txval": _fmt_money(rec["txval"]),
                    "rt": rate,
                    "iamt": _fmt_money(rec["iamt"]),
                    "csamt": _fmt_money(rec["csamt"]),
                }
            )
        return rendered

    def _nil_sply_ty(pos: str, recipient: str) -> str:
        is_intra = pos == seller
        is_b2b = bool(recipient)
        if is_intra:
            return "INTRAB2B" if is_b2b else "INTRAB2C"
        return "INTRB2B" if is_b2b else "INTRB2C"

    def _accumulate_hsn(
        *,
        registered: bool,
        hsn_sc: str,
        line: GSPOutwardSupplyLine,
        rate: str,
        sign: Decimal,
        taxable: Decimal,
        igst: Decimal,
        cgst: Decimal,
        sgst: Decimal,
        cess: Decimal,
        quantity: Decimal,
    ) -> None:
        cleaned = hsn_sc.strip()
        if not cleaned:
            return
        uqc, desc = _hsn_uqc_and_desc(cleaned, line)
        hsn_desc[cleaned] = desc
        is_service = cleaned.startswith("99")
        qty_delta = ZERO if is_service else quantity
        key = (cleaned, uqc, rate)
        bucket = hsn_b2b if registered else hsn_b2c
        rec = bucket.get(key)
        if rec is None:
            rec = {
                "txval": ZERO,
                "iamt": ZERO,
                "camt": ZERO,
                "samt": ZERO,
                "csamt": ZERO,
                "qty": ZERO,
            }
            bucket[key] = rec
        rec["txval"] = _q(rec["txval"] + sign * taxable)
        rec["iamt"] = _q(rec["iamt"] + sign * igst)
        rec["camt"] = _q(rec["camt"] + sign * cgst)
        rec["samt"] = _q(rec["samt"] + sign * sgst)
        rec["csamt"] = _q(rec["csamt"] + sign * cess)
        rec["qty"] = _q(rec["qty"] + sign * qty_delta)

    for line in lines:
        kind = line.supply_kind.strip().lower()
        pos = line.place_of_supply.strip()
        if not pos and kind in {"exp_wp", "exp_wop"}:
            pos = "96"
        recipient = line.recipient_gstin.strip().upper()
        taxable = _q(line.taxable_value)
        cgst = _q(line.cgst)
        sgst = _q(line.sgst)
        igst = _q(line.igst)
        cess = _q(line.cess)
        quantity = line.quantity
        rate = infer_gst_rate_pct(
            taxable,
            cgst,
            sgst,
            igst,
            explicit_rate=line.gst_rate_pct,
        )
        doc_date_str = format_gstn_date(line.doc_date, fp_clean)

        if kind in {"exempt", "nil_rated", "nil_rated_return", "non_gst"}:
            saw_nil_kind = True
            if kind == "nil_rated_return":
                _record_doc(5, line.doc_no)
            else:
                _record_doc(1, line.doc_no)
            sign_nil = Decimal("-1") if kind == "nil_rated_return" else Decimal("1")
            _accumulate_hsn(
                registered=bool(recipient),
                hsn_sc=line.hsn_code,
                line=line,
                rate="0",
                sign=sign_nil,
                taxable=taxable,
                igst=ZERO,
                cgst=ZERO,
                sgst=ZERO,
                cess=ZERO,
                quantity=quantity,
            )
            sply_ty_nil = _nil_sply_ty(pos, recipient)
            vals = nil_totals.setdefault(
                sply_ty_nil,
                {"nil_amt": ZERO, "expt_amt": ZERO, "ngsup_amt": ZERO},
            )
            if kind == "nil_rated":
                vals["nil_amt"] = _q(vals["nil_amt"] + taxable)
            elif kind == "nil_rated_return":
                vals["nil_amt"] = _q(vals["nil_amt"] - taxable)
            elif kind == "exempt":
                vals["expt_amt"] = _q(vals["expt_amt"] + taxable)
            else:
                vals["ngsup_amt"] = _q(vals["ngsup_amt"] + taxable)
            continue

        if kind in {"exp_wp", "exp_wop"}:
            exp_typ = "WPAY" if kind == "exp_wp" else "WOPAY"
            inv_val = _q(taxable + cgst + sgst + igst + cess)
            exp_inv_key = (line.doc_no.strip(), doc_date_str)
            exp_bucket = exp_map.setdefault(exp_typ, {})
            exp_inv = exp_bucket.get(exp_inv_key)
            if exp_inv is None:
                exp_inv = {
                    "inum": line.doc_no.strip(),
                    "idt": doc_date_str,
                    "val": ZERO,
                    "items": {},
                }
                exp_bucket[exp_inv_key] = exp_inv
            exp_inv["val"] = _q(exp_inv["val"] + inv_val)
            _add_item(
                exp_inv["items"], rate, taxable, cgst, sgst, igst, cess
            )
            _record_doc(1, line.doc_no)
            _accumulate_hsn(
                registered=False,
                hsn_sc=line.hsn_code,
                line=line,
                rate=rate,
                sign=Decimal("1"),
                taxable=taxable,
                igst=igst,
                cgst=cgst,
                sgst=sgst,
                cess=cess,
                quantity=quantity,
            )
            continue

        if kind in _ALL_NOTE_KINDS:
            is_credit = kind in _CREDIT_NOTE_KINDS
            sign_note = Decimal("-1") if is_credit else Decimal("1")
            note_val = _q(taxable + cgst + sgst + igst + cess)
            doc_num = 5 if is_credit else 4
            _record_doc(doc_num, line.doc_no)
            cdnur_typ = line.cdnur_typ.strip().upper()
            route_cdnur = (
                kind in {"cdnur_credit_note", "cdnur_debit_note"}
                or cdnur_typ in {"EXPWP", "EXPWOP"}
                or (
                    not recipient
                    and (
                        cdnur_typ == "B2CL"
                        or (
                            pos != seller
                            and note_val > B2CL_INVOICE_THRESHOLD_INR
                        )
                    )
                )
            )
            if route_cdnur:
                typ = (
                    cdnur_typ
                    if cdnur_typ in {"B2CL", "EXPWP", "EXPWOP"}
                    else "B2CL"
                )
                ntty = "C" if is_credit else "D"
                cdnur_key = (
                    typ,
                    ntty,
                    line.doc_no.strip(),
                    doc_date_str,
                    pos if typ == "B2CL" else "",
                )
                note_rec = cdnur_map.get(cdnur_key)
                if note_rec is None:
                    note_rec = {
                        "typ": typ,
                        "ntty": ntty,
                        "nt_num": line.doc_no.strip(),
                        "nt_dt": doc_date_str,
                        "val": ZERO,
                        "items": {},
                    }
                    if typ == "B2CL":
                        note_rec["pos"] = pos or "27"
                    cdnur_map[cdnur_key] = note_rec
                note_rec["val"] = _q(note_rec["val"] + note_val)
                _add_item(
                    note_rec["items"], rate, taxable, cgst, sgst, igst, cess
                )
                _accumulate_hsn(
                    registered=False,
                    hsn_sc=line.hsn_code,
                    line=line,
                    rate=rate,
                    sign=sign_note,
                    taxable=taxable,
                    igst=igst,
                    cgst=cgst,
                    sgst=sgst,
                    cess=cess,
                    quantity=quantity,
                )
                continue
            if not recipient:
                sply_ty = "INTRA" if pos == seller else "INTER"
                key = (pos, rate, sply_ty, "OE")
                vals = b2cs_buckets.setdefault(
                    key,
                    {
                        "txval": ZERO,
                        "cgst": ZERO,
                        "sgst": ZERO,
                        "igst": ZERO,
                        "cess": ZERO,
                    },
                )
                vals["txval"] = _q(vals["txval"] + sign_note * taxable)
                vals["cgst"] = _q(vals["cgst"] + sign_note * cgst)
                vals["sgst"] = _q(vals["sgst"] + sign_note * sgst)
                vals["igst"] = _q(vals["igst"] + sign_note * igst)
                vals["cess"] = _q(vals["cess"] + sign_note * cess)
                _accumulate_hsn(
                    registered=False,
                    hsn_sc=line.hsn_code,
                    line=line,
                    rate=rate,
                    sign=sign_note,
                    taxable=taxable,
                    igst=igst,
                    cgst=cgst,
                    sgst=sgst,
                    cess=cess,
                    quantity=quantity,
                )
                continue
            # Registered credit / debit note -> Table 9B CDNR
            ntty = "C" if is_credit else "D"
            rchrg = "Y" if line.reverse_charge else "N"
            inv_typ = line.inv_typ.strip().upper() or "R"
            nt_key = (
                line.doc_no.strip(),
                doc_date_str,
                pos,
                ntty,
                "N",
                rchrg,
                inv_typ,
            )
            cdnr_bucket = cdnr_map.setdefault(recipient, {})
            nt_rec = cdnr_bucket.get(nt_key)
            if nt_rec is None:
                nt_rec = {
                    "ntty": ntty,
                    "nt_num": line.doc_no.strip(),
                    "nt_dt": doc_date_str,
                    "p_gst": "N",
                    "pos": pos,
                    "rchrg": rchrg,
                    "inv_typ": inv_typ,
                    "val": ZERO,
                    "items": {},
                }
                cdnr_bucket[nt_key] = nt_rec
            nt_rec["val"] = _q(nt_rec["val"] + note_val)
            _add_item(nt_rec["items"], rate, taxable, cgst, sgst, igst, cess)
            _accumulate_hsn(
                registered=True,
                hsn_sc=line.hsn_code,
                line=line,
                rate=rate,
                sign=sign_note,
                taxable=taxable,
                igst=igst,
                cgst=cgst,
                sgst=sgst,
                cess=cess,
                quantity=quantity,
            )
            continue

        if kind == "b2b":
            if recipient:
                inv_val = _q(taxable + cgst + sgst + igst + cess)
                inv_key = (
                    line.doc_no.strip(),
                    doc_date_str,
                    pos,
                    "Y" if line.reverse_charge else "N",
                    line.inv_typ.strip().upper() or "R",
                )
                ctin_bucket = b2b_map.setdefault(recipient, {})
                inv_rec = ctin_bucket.get(inv_key)
                if inv_rec is None:
                    inv_rec = {
                        "inum": line.doc_no.strip(),
                        "idt": doc_date_str,
                        "val": ZERO,
                        "pos": pos,
                        "rchrg": "Y" if line.reverse_charge else "N",
                        "inv_typ": line.inv_typ.strip().upper() or "R",
                        "items": {},
                    }
                    ctin_bucket[inv_key] = inv_rec
                inv_rec["val"] = _q(inv_rec["val"] + inv_val)
                _add_item(
                    inv_rec["items"], rate, taxable, cgst, sgst, igst, cess
                )
                _record_doc(1, line.doc_no)
                _accumulate_hsn(
                    registered=True,
                    hsn_sc=line.hsn_code,
                    line=line,
                    rate=rate,
                    sign=Decimal("1"),
                    taxable=taxable,
                    igst=igst,
                    cgst=cgst,
                    sgst=sgst,
                    cess=cess,
                    quantity=quantity,
                )
                continue
            # Fall through to B2C if GSTIN is missing (caller normally blocks this)

        if kind in {"b2c", "b2b"}:
            inv_val = _q(taxable + cgst + sgst + igst + cess)
            _record_doc(1, line.doc_no)
            route_invoice_value = (
                b2c_invoice_totals.get((line.doc_no.strip().upper(), pos), inv_val)
                if kind == "b2c"
                else inv_val
            )
            if pos != seller and route_invoice_value > B2CL_INVOICE_THRESHOLD_INR:
                b2cl_inv_key = (line.doc_no.strip(), doc_date_str, pos)
                pos_bucket = b2cl_map.setdefault(pos, {})
                inv_rec = pos_bucket.get(b2cl_inv_key)
                if inv_rec is None:
                    inv_rec = {
                        "inum": line.doc_no.strip(),
                        "idt": doc_date_str,
                        "val": ZERO,
                        "items": {},
                    }
                    pos_bucket[b2cl_inv_key] = inv_rec
                inv_rec["val"] = _q(inv_rec["val"] + inv_val)
                _add_item(
                    inv_rec["items"], rate, taxable, cgst, sgst, igst, cess
                )
            else:
                sply_ty = "INTRA" if pos == seller else "INTER"
                key = (pos, rate, sply_ty, "OE")
                vals = b2cs_buckets.setdefault(
                    key,
                    {
                        "txval": ZERO,
                        "cgst": ZERO,
                        "sgst": ZERO,
                        "igst": ZERO,
                        "cess": ZERO,
                    },
                )
                vals["txval"] = _q(vals["txval"] + taxable)
                vals["cgst"] = _q(vals["cgst"] + cgst)
                vals["sgst"] = _q(vals["sgst"] + sgst)
                vals["igst"] = _q(vals["igst"] + igst)
                vals["cess"] = _q(vals["cess"] + cess)
            _accumulate_hsn(
                registered=False,
                hsn_sc=line.hsn_code,
                line=line,
                rate=rate,
                sign=Decimal("1"),
                taxable=taxable,
                igst=igst,
                cgst=cgst,
                sgst=sgst,
                cess=cess,
                quantity=quantity,
            )

    b2b_out: list[dict[str, Any]] = []
    for ctin in sorted(b2b_map):
        invs = []
        for inv_rec in sorted(
            b2b_map[ctin].values(),
            key=lambda r: (str(r["inum"]), str(r["idt"]), str(r["pos"])),
        ):
            invs.append(
                {
                    "inum": inv_rec["inum"],
                    "idt": inv_rec["idt"],
                    "val": _fmt_money(inv_rec["val"]),
                    "pos": inv_rec["pos"],
                    "rchrg": inv_rec["rchrg"],
                    "inv_typ": inv_rec["inv_typ"],
                    "itms": _render_items(
                        inv_rec["items"],
                        force_inter=False,
                        pos=str(inv_rec["pos"]),
                    ),
                }
            )
        b2b_out.append({"ctin": ctin, "inv": invs})

    b2cl_out: list[dict[str, Any]] = []
    for pos in sorted(b2cl_map):
        invs = []
        for inv_rec in sorted(
            b2cl_map[pos].values(), key=lambda r: (str(r["inum"]), str(r["idt"]))
        ):
            invs.append(
                {
                    "inum": inv_rec["inum"],
                    "idt": inv_rec["idt"],
                    "val": _fmt_money(inv_rec["val"]),
                    "itms": _render_items(
                        inv_rec["items"], force_inter=True, pos=pos
                    ),
                }
            )
        b2cl_out.append({"pos": pos, "inv": invs})

    b2cs_out: list[dict[str, Any]] = []
    for (pos, rate, sply_ty, typ), vals in sorted(
        b2cs_buckets.items(), key=lambda kv: (kv[0][0], kv[0][1], kv[0][2], kv[0][3])
    ):
        if (
            vals["txval"] == ZERO
            and vals["cgst"] == ZERO
            and vals["sgst"] == ZERO
            and vals["igst"] == ZERO
            and vals["cess"] == ZERO
        ):
            continue
        row: dict[str, Any] = {
            "sply_ty": sply_ty,
            "pos": pos,
            "typ": typ,
            "rt": rate,
            "txval": _fmt_money(vals["txval"]),
            "csamt": _fmt_money(vals["cess"]),
        }
        if sply_ty == "INTRA":
            row["camt"] = _fmt_money(vals["cgst"])
            row["samt"] = _fmt_money(vals["sgst"])
        else:
            row["iamt"] = _fmt_money(vals["igst"])
        b2cs_out.append(row)

    cdnr_out: list[dict[str, Any]] = []
    for ctin in sorted(cdnr_map):
        notes_out: list[dict[str, Any]] = []
        for nt_rec in sorted(
            cdnr_map[ctin].values(),
            key=lambda n: (str(n["nt_num"]), str(n["nt_dt"])),
        ):
            notes_out.append(
                {
                    "ntty": nt_rec["ntty"],
                    "nt_num": nt_rec["nt_num"],
                    "nt_dt": nt_rec["nt_dt"],
                    "p_gst": nt_rec["p_gst"],
                    "pos": nt_rec["pos"],
                    "rchrg": nt_rec["rchrg"],
                    "inv_typ": nt_rec["inv_typ"],
                    "val": _fmt_money(nt_rec["val"]),
                    "itms": _render_items(
                        nt_rec["items"],
                        force_inter=False,
                        pos=str(nt_rec["pos"]),
                    ),
                }
            )
        cdnr_out.append({"ctin": ctin, "nt": notes_out})

    cdnur_out: list[dict[str, Any]] = []
    for note_rec in sorted(
        cdnur_map.values(),
        key=lambda n: (str(n.get("typ", "")), str(n.get("nt_num", ""))),
    ):
        note: dict[str, Any] = {
            "typ": note_rec["typ"],
            "ntty": note_rec["ntty"],
            "nt_num": note_rec["nt_num"],
            "nt_dt": note_rec["nt_dt"],
            "val": _fmt_money(note_rec["val"]),
            "itms": _render_items(
                note_rec["items"],
                force_inter=True,
                pos=str(note_rec.get("pos", "")),
            ),
        }
        if note_rec["typ"] == "B2CL":
            note["pos"] = note_rec.get("pos", "27")
        cdnur_out.append(note)

    exp_out: list[dict[str, Any]] = []
    for exp_typ in sorted(exp_map):
        exp_invs: list[dict[str, Any]] = []
        for inv_rec in sorted(
            exp_map[exp_typ].values(),
            key=lambda inv: (str(inv["inum"]), str(inv["idt"])),
        ):
            exp_invs.append(
                {
                    "inum": inv_rec["inum"],
                    "idt": inv_rec["idt"],
                    "val": _fmt_money(inv_rec["val"]),
                    "itms": _render_exp_items(inv_rec["items"]),
                }
            )
        exp_out.append({"exp_typ": exp_typ, "inv": exp_invs})

    def _hsn_rows(bucket: dict[tuple[str, str, str], dict[str, Decimal]]) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        idx = 1
        for (hsn_sc, uqc, rate), vals in sorted(bucket.items()):
            if (
                vals["txval"] == ZERO
                and vals["iamt"] == ZERO
                and vals["camt"] == ZERO
                and vals["samt"] == ZERO
                and vals["csamt"] == ZERO
            ):
                continue
            rows.append(
                {
                    "num": idx,
                    "hsn_sc": hsn_sc,
                    "desc": hsn_desc.get(hsn_sc, "Services" if hsn_sc.startswith("99") else "Goods"),
                    "uqc": uqc,
                    "qty": _fmt_qty(vals["qty"]),
                    "rt": rate,
                    "txval": _fmt_money(vals["txval"]),
                    "iamt": _fmt_money(vals["iamt"]),
                    "camt": _fmt_money(vals["camt"]),
                    "samt": _fmt_money(vals["samt"]),
                    "csamt": _fmt_money(vals["csamt"]),
                }
            )
            idx += 1
        return rows

    doc_typ_labels = {
        1: "Invoices for outward supply",
        4: "Debit Note",
        5: "Credit Note",
    }
    trailing_int_re = re.compile(r"^(.*?)(\d+)$")

    def _doc_range_rows(values: list[str]) -> list[dict[str, Any]]:
        numeric: list[tuple[int, str]] = []
        non_numeric: list[str] = []
        for doc in sorted(values):
            match = trailing_int_re.match(doc)
            if match is None:
                non_numeric.append(doc)
            else:
                numeric.append((int(match.group(2)), doc))
        numeric.sort(key=lambda pair: (pair[0], pair[1]))
        rows: list[dict[str, Any]] = []
        run: list[tuple[int, str]] = []

        def _flush_run() -> None:
            if not run:
                return
            run_docs = [doc for _, doc in run]
            totnum = len(run_docs)
            cancel = sum(1 for v in run_docs if v.strip().upper() in cancelled_set)
            rows.append(
                {
                    "from": run_docs[0],
                    "to": run_docs[-1],
                    "totnum": totnum,
                    "cancel": cancel,
                    "net_issue": totnum - cancel,
                }
            )
            run.clear()

        for suffix, doc in numeric:
            if run and suffix != run[-1][0] + 1:
                _flush_run()
            run.append((suffix, doc))
        _flush_run()
        for doc in non_numeric:
            cancel = 1 if doc.strip().upper() in cancelled_set else 0
            rows.append(
                {
                    "from": doc,
                    "to": doc,
                    "totnum": 1,
                    "cancel": cancel,
                    "net_issue": 1 - cancel,
                }
            )
        rows.sort(key=lambda row: (str(row["from"]), str(row["to"])))
        return rows

    doc_det: list[dict[str, Any]] = []
    for doc_num in (1, 4, 5):
        all_rows: list[dict[str, Any]] = []
        for prefix in sorted(doc_series[doc_num]):
            all_rows.extend(_doc_range_rows(doc_series[doc_num][prefix]))
        all_rows.sort(key=lambda row: (str(row["from"]), str(row["to"])))
        docs_rows: list[dict[str, Any]] = []
        for idx, row in enumerate(all_rows, start=1):
            docs_rows.append({"num": idx, **row})
        doc_det.append(
            {
                "doc_num": doc_num,
                "doc_typ": doc_typ_labels[doc_num],
                "docs": docs_rows,
            }
        )

    payload: dict[str, Any] = {
        "gstin": gstin_clean,
        "fp": fp_clean,
        "version": version,
        "hash": "hash",
        "b2b": b2b_out,
        "b2cl": b2cl_out,
        "b2cs": b2cs_out,
        "cdnr": cdnr_out,
        "cdnur": cdnur_out,
        "exp": exp_out,
        "hsn": {
            "hsn_b2b": _hsn_rows(hsn_b2b),
            "hsn_b2c": _hsn_rows(hsn_b2c),
        },
        "doc_issue": {"doc_det": doc_det},
    }
    if saw_nil_kind:
        nil_inv: list[dict[str, str]] = []
        for sply_ty in ("INTRB2B", "INTRAB2B", "INTRB2C", "INTRAB2C"):
            nil_vals = nil_totals.get(sply_ty)
            if nil_vals is None:
                continue
            if all(
                nil_vals[key] == ZERO
                for key in ("nil_amt", "expt_amt", "ngsup_amt")
            ):
                continue
            nil_inv.append(
                {
                    "sply_ty": sply_ty,
                    "nil_amt": _fmt_money(nil_vals["nil_amt"]),
                    "expt_amt": _fmt_money(nil_vals["expt_amt"]),
                    "ngsup_amt": _fmt_money(nil_vals["ngsup_amt"]),
                }
            )
        payload["nil"] = {"inv": nil_inv}
    return payload


def _to_decimal(value: Any) -> tuple[Decimal | None, str]:
    if isinstance(value, bool):
        return None, "boolean is not numeric"
    if isinstance(value, Decimal):
        if not value.is_finite():
            return None, "non-finite Decimal"
        return value, ""
    if isinstance(value, int):
        return Decimal(value), ""
    if isinstance(value, float):
        return None, "float values are forbidden; use Decimal/string"
    if isinstance(value, str):
        cleaned = value.strip()
        if not cleaned:
            return None, "empty numeric string"
        try:
            dec = Decimal(cleaned)
        except Exception:
            return None, f"invalid decimal '{value}'"
        if not dec.is_finite():
            return None, f"non-finite decimal '{value}'"
        return dec, ""
    return None, f"unsupported numeric type {type(value).__name__}"


def _is_valid_ddmmyyyy(value: Any) -> bool:
    if not isinstance(value, str) or not _DDMMYYYY_RE.match(value.strip()):
        return False
    try:
        day, month, year = value.strip().split("-")
        parsed = date(int(year), int(month), int(day))
    except ValueError:
        return False
    return parsed.year >= 2017


def _validate_itm_det(det: Any, where: str, errors: list[str]) -> tuple[Decimal, Decimal]:
    if not isinstance(det, dict):
        errors.append(f"{where}: itm_det must be an object.")
        return ZERO, ZERO
    for req_key in ("txval", "rt", "csamt"):
        if req_key not in det:
            errors.append(f"{where}: missing itm_det.{req_key}.")
    for key in ("txval", "rt", "csamt", "iamt", "camt", "samt"):
        if key in det:
            dec, err = _to_decimal(det[key])
            if dec is None:
                errors.append(f"{where}: itm_det.{key} invalid ({err}).")
    has_inter = "iamt" in det
    has_intra = "camt" in det or "samt" in det
    if has_inter and has_intra:
        errors.append(f"{where}: itm_det cannot mix iamt with camt/samt.")
    if not has_inter and not has_intra:
        errors.append(f"{where}: itm_det must contain iamt OR camt+samt.")
    if has_intra and ("camt" not in det or "samt" not in det):
        errors.append(f"{where}: intra-state itm_det requires both camt and samt.")
    tx_dec, _ = _to_decimal(det.get("txval", "0"))
    i_dec, _ = _to_decimal(det.get("iamt", "0"))
    c_dec, _ = _to_decimal(det.get("camt", "0"))
    s_dec, _ = _to_decimal(det.get("samt", "0"))
    cs_dec, _ = _to_decimal(det.get("csamt", "0"))
    tax_sum = (
        (i_dec or ZERO)
        + (c_dec or ZERO)
        + (s_dec or ZERO)
        + (cs_dec or ZERO)
    )
    return (tx_dec or ZERO) + tax_sum, tax_sum


def _validate_date(value: Any, where: str, errors: list[str]) -> None:
    if not _is_valid_ddmmyyyy(value):
        errors.append(f"{where}: date must be valid DD-MM-YYYY (>= 2017).")


def validate_gstn_gstr1_payload(payload: dict[str, Any]) -> list[str]:
    """Return a list of statutory schema errors for a GSTN GSTR-1 payload (empty = valid)."""
    errors: list[str] = []
    if not isinstance(payload, dict):
        return ["GSTR-1 payload must be a JSON object."]
    for key in (
        "gstin",
        "fp",
        "version",
        "b2b",
        "b2cl",
        "b2cs",
        "cdnr",
        "cdnur",
        "hsn",
        "doc_issue",
    ):
        if key not in payload:
            errors.append(f"Missing required top-level key '{key}'.")

    gstin = str(payload.get("gstin", "")).strip().upper()
    gstin_ok = False
    if not gstin:
        errors.append("gstin is required.")
    else:
        chk = validate_gstin(gstin)
        gstin_ok = chk.valid
        if not chk.valid:
            errors.append(f"Invalid gstin '{gstin}': {chk.error}")
    seller_prefix = gstin[:2] if len(gstin) >= 2 else ""

    fp = str(payload.get("fp", "")).strip()
    if not _FP_RE.match(fp):
        errors.append(f"Invalid fp '{fp}' (must be MMYYYY).")
    if not str(payload.get("version", "")).strip():
        errors.append("version is required.")

    b2b = payload.get("b2b")
    if not isinstance(b2b, list):
        errors.append("b2b must be a list.")
    else:
        for gi, grp in enumerate(b2b):
            where = f"b2b[{gi}]"
            if not isinstance(grp, dict):
                errors.append(f"{where} must be an object.")
                continue
            ctin = str(grp.get("ctin", "")).strip().upper()
            if not ctin or not validate_gstin(ctin).valid:
                errors.append(f"{where}.ctin invalid GSTIN '{ctin}'.")
            invs = grp.get("inv")
            if not isinstance(invs, list):
                errors.append(f"{where}.inv must be a list.")
                continue
            for ii, inv in enumerate(invs):
                iw = f"{where}.inv[{ii}]"
                if not isinstance(inv, dict):
                    errors.append(f"{iw} must be an object.")
                    continue
                for req in ("inum", "idt", "val", "pos", "rchrg", "inv_typ", "itms"):
                    if req not in inv:
                        errors.append(f"{iw}: missing {req}.")
                if not str(inv.get("inum", "")).strip():
                    errors.append(f"{iw}: inum is required.")
                _validate_date(inv.get("idt"), f"{iw}.idt", errors)
                pos = str(inv.get("pos", "")).strip()
                if pos not in GST_STATE_PREFIX_MAP:
                    errors.append(f"{iw}: invalid pos '{pos}'.")
                if str(inv.get("rchrg", "")) not in {"Y", "N"}:
                    errors.append(f"{iw}: rchrg must be Y or N.")
                val_dec, val_err = _to_decimal(inv.get("val"))
                if val_dec is None:
                    errors.append(f"{iw}.val invalid ({val_err}).")
                itms = inv.get("itms")
                if not isinstance(itms, list) or not itms:
                    errors.append(f"{iw}.itms must be a non-empty list.")
                    continue
                total = ZERO
                for k, item in enumerate(itms):
                    kw = f"{iw}.itms[{k}]"
                    if not isinstance(item, dict) or "itm_det" not in item:
                        errors.append(f"{kw}: must contain itm_det.")
                        continue
                    if not isinstance(item.get("num"), int):
                        errors.append(f"{kw}: num must be an integer.")
                    det_val, _ = _validate_itm_det(item.get("itm_det"), kw, errors)
                    total = _q(total + det_val)
                if val_dec is not None and _q(val_dec) != total:
                    errors.append(
                        f"{iw}: val {val_dec} != sum(itms) {total}."
                    )

    b2cl = payload.get("b2cl")
    if not isinstance(b2cl, list):
        errors.append("b2cl must be a list.")
    else:
        for gi, grp in enumerate(b2cl):
            where = f"b2cl[{gi}]"
            if not isinstance(grp, dict):
                errors.append(f"{where} must be an object.")
                continue
            pos = str(grp.get("pos", "")).strip()
            if pos not in GST_STATE_PREFIX_MAP:
                errors.append(f"{where}: invalid pos '{pos}'.")
            if gstin_ok and pos == seller_prefix:
                errors.append(f"{where}: intra-state B2C cannot be in b2cl (Table 5 is inter-state only).")
            invs = grp.get("inv")
            if not isinstance(invs, list):
                errors.append(f"{where}.inv must be a list.")
                continue
            for ii, inv in enumerate(invs):
                iw = f"{where}.inv[{ii}]"
                if not isinstance(inv, dict):
                    errors.append(f"{iw} must be an object.")
                    continue
                for req in ("inum", "idt", "val", "itms"):
                    if req not in inv:
                        errors.append(f"{iw}: missing {req}.")
                _validate_date(inv.get("idt"), f"{iw}.idt", errors)
                val_dec, val_err = _to_decimal(inv.get("val"))
                if val_dec is None:
                    errors.append(f"{iw}.val invalid ({val_err}).")
                elif val_dec <= B2CL_INVOICE_THRESHOLD_INR:
                    errors.append(
                        f"{iw}: B2CL invoice value {val_dec} must exceed Rs 100000.00."
                    )
                itms = inv.get("itms")
                if not isinstance(itms, list) or not itms:
                    errors.append(f"{iw}.itms must be a non-empty list.")
                    continue
                total = ZERO
                for k, item in enumerate(itms):
                    kw = f"{iw}.itms[{k}]"
                    if not isinstance(item, dict) or not isinstance(item.get("itm_det"), dict):
                        errors.append(f"{kw}: must contain itm_det.")
                        continue
                    det = item["itm_det"]
                    if "camt" in det or "samt" in det:
                        errors.append(f"{kw}: B2CL must not emit camt/samt.")
                    if "iamt" not in det:
                        errors.append(f"{kw}: B2CL must emit iamt.")
                    det_val, _ = _validate_itm_det(det, kw, errors)
                    total = _q(total + det_val)
                if val_dec is not None and _q(val_dec) != total:
                    errors.append(f"{iw}: val {val_dec} != sum(itms) {total}.")

    b2cs = payload.get("b2cs")
    if not isinstance(b2cs, list):
        errors.append("b2cs must be a list.")
    else:
        for ri, row in enumerate(b2cs):
            where = f"b2cs[{ri}]"
            if not isinstance(row, dict):
                errors.append(f"{where} must be an object.")
                continue
            for req in ("sply_ty", "pos", "typ", "rt", "txval"):
                if req not in row:
                    errors.append(f"{where}: missing {req}.")
            if "hsn_sc" in row:
                errors.append(f"{where}: b2cs must not be grouped by hsn_sc.")
            sply_ty = str(row.get("sply_ty", ""))
            if sply_ty not in {"INTRA", "INTER"}:
                errors.append(f"{where}: sply_ty must be INTRA or INTER.")
            pos = str(row.get("pos", "")).strip()
            if pos not in GST_STATE_PREFIX_MAP:
                errors.append(f"{where}: invalid pos '{pos}'.")
            if str(row.get("typ", "")) != "OE":
                errors.append(f"{where}: typ must be OE.")
            if sply_ty == "INTRA":
                if "camt" not in row or "samt" not in row:
                    errors.append(f"{where}: INTRA b2cs requires camt and samt.")
                if "iamt" in row:
                    errors.append(f"{where}: INTRA b2cs must not emit iamt.")
            elif sply_ty == "INTER":
                if "iamt" not in row:
                    errors.append(f"{where}: INTER b2cs requires iamt.")
                if "camt" in row or "samt" in row:
                    errors.append(f"{where}: INTER b2cs must not emit camt/samt.")
            for key in ("rt", "txval", "iamt", "camt", "samt", "csamt"):
                if key in row:
                    dec, err = _to_decimal(row[key])
                    if dec is None:
                        errors.append(f"{where}.{key} invalid ({err}).")

    if "nil" in payload:
        nil_section = payload.get("nil")
        if not isinstance(nil_section, dict):
            errors.append("nil must be an object.")
        else:
            nil_invs = nil_section.get("inv")
            if not isinstance(nil_invs, list):
                errors.append("nil.inv must be a list.")
            else:
                for ni, row in enumerate(nil_invs):
                    nw = f"nil.inv[{ni}]"
                    if not isinstance(row, dict):
                        errors.append(f"{nw} must be an object.")
                        continue
                    for req in ("sply_ty", "nil_amt", "expt_amt", "ngsup_amt"):
                        if req not in row:
                            errors.append(f"{nw}: missing {req}.")
                    if str(row.get("sply_ty", "")) not in {
                        "INTRB2B",
                        "INTRAB2B",
                        "INTRB2C",
                        "INTRAB2C",
                    }:
                        errors.append(
                            f"{nw}.sply_ty must be INTRB2B, INTRAB2B, INTRB2C or INTRAB2C."
                        )
                    for key in ("nil_amt", "expt_amt", "ngsup_amt"):
                        if key in row:
                            dec, err = _to_decimal(row[key])
                            if dec is None:
                                errors.append(f"{nw}.{key} invalid ({err}).")

    cdnr = payload.get("cdnr")
    if not isinstance(cdnr, list):
        errors.append("cdnr must be a list.")
    else:
        for gi, grp in enumerate(cdnr):
            where = f"cdnr[{gi}]"
            if not isinstance(grp, dict):
                errors.append(f"{where} must be an object.")
                continue
            ctin = str(grp.get("ctin", "")).strip().upper()
            if not ctin or not validate_gstin(ctin).valid:
                errors.append(f"{where}.ctin invalid GSTIN '{ctin}'.")
            notes = grp.get("nt")
            if not isinstance(notes, list):
                errors.append(f"{where}.nt must be a list.")
                continue
            for ni, nt in enumerate(notes):
                nw = f"{where}.nt[{ni}]"
                if not isinstance(nt, dict):
                    errors.append(f"{nw} must be an object.")
                    continue
                for req in ("ntty", "nt_num", "nt_dt", "p_gst", "pos", "rchrg", "inv_typ", "val", "itms"):
                    if req not in nt:
                        errors.append(f"{nw}: missing {req}.")
                if str(nt.get("ntty", "")) not in {"C", "D"}:
                    errors.append(f"{nw}: ntty must be C or D.")
                _validate_date(nt.get("nt_dt"), f"{nw}.nt_dt", errors)
                if str(nt.get("pos", "")) not in GST_STATE_PREFIX_MAP:
                    errors.append(f"{nw}: invalid pos '{nt.get('pos')}'.")
                val_dec, val_err = _to_decimal(nt.get("val"))
                if val_dec is None:
                    errors.append(f"{nw}.val invalid ({val_err}).")
                itms = nt.get("itms")
                if not isinstance(itms, list) or not itms:
                    errors.append(f"{nw}.itms must be a non-empty list.")
                    continue
                total = ZERO
                for k, item in enumerate(itms):
                    kw = f"{nw}.itms[{k}]"
                    if not isinstance(item, dict) or "itm_det" not in item:
                        errors.append(f"{kw}: must contain itm_det.")
                        continue
                    det_val, _ = _validate_itm_det(item.get("itm_det"), kw, errors)
                    total = _q(total + det_val)
                if val_dec is not None and _q(val_dec) != total:
                    errors.append(f"{nw}: val {val_dec} != sum(itms) {total}.")

    cdnur = payload.get("cdnur")
    if not isinstance(cdnur, list):
        errors.append("cdnur must be a list.")
    else:
        for ni, nt in enumerate(cdnur):
            nw = f"cdnur[{ni}]"
            if not isinstance(nt, dict):
                errors.append(f"{nw} must be an object.")
                continue
            typ = str(nt.get("typ", ""))
            if typ not in {"B2CL", "EXPWP", "EXPWOP"}:
                errors.append(f"{nw}: typ must be B2CL, EXPWP or EXPWOP.")
            if typ == "B2CL" and str(nt.get("pos", "")) not in GST_STATE_PREFIX_MAP:
                errors.append(f"{nw}: B2CL cdnur requires valid pos.")
            if str(nt.get("ntty", "")) not in {"C", "D"}:
                errors.append(f"{nw}: ntty must be C or D.")
            _validate_date(nt.get("nt_dt"), f"{nw}.nt_dt", errors)
            val_dec, val_err = _to_decimal(nt.get("val"))
            if val_dec is None:
                errors.append(f"{nw}.val invalid ({val_err}).")
            itms = nt.get("itms")
            if not isinstance(itms, list) or not itms:
                errors.append(f"{nw}.itms must be a non-empty list.")
                continue
            total = ZERO
            for k, item in enumerate(itms):
                kw = f"{nw}.itms[{k}]"
                if not isinstance(item, dict) or "itm_det" not in item:
                    errors.append(f"{kw}: must contain itm_det.")
                    continue
                det_val, _ = _validate_itm_det(item.get("itm_det"), kw, errors)
                total = _q(total + det_val)
            if val_dec is not None and _q(val_dec) != total:
                errors.append(f"{nw}: val {val_dec} != sum(itms) {total}.")

    exp = payload.get("exp", [])
    if not isinstance(exp, list):
        errors.append("exp must be a list.")
    else:
        for gi, grp in enumerate(exp):
            where = f"exp[{gi}]"
            if not isinstance(grp, dict):
                errors.append(f"{where} must be an object.")
                continue
            if str(grp.get("exp_typ", "")) not in {"WPAY", "WOPAY"}:
                errors.append(f"{where}: exp_typ must be WPAY or WOPAY.")
            invs = grp.get("inv")
            if not isinstance(invs, list):
                errors.append(f"{where}.inv must be a list.")
                continue
            for ii, inv in enumerate(invs):
                iw = f"{where}.inv[{ii}]"
                if not isinstance(inv, dict):
                    errors.append(f"{iw} must be an object.")
                    continue
                for req in ("inum", "idt", "val", "itms"):
                    if req not in inv:
                        errors.append(f"{iw}: missing {req}.")
                _validate_date(inv.get("idt"), f"{iw}.idt", errors)
                val_dec, val_err = _to_decimal(inv.get("val"))
                if val_dec is None:
                    errors.append(f"{iw}.val invalid ({val_err}).")
                itms = inv.get("itms")
                if not isinstance(itms, list) or not itms:
                    errors.append(f"{iw}.itms must be a non-empty list.")
                    continue
                total = ZERO
                for k, item in enumerate(itms):
                    kw = f"{iw}.itms[{k}]"
                    if not isinstance(item, dict):
                        errors.append(f"{kw} must be an object.")
                        continue
                    for req in ("txval", "rt", "iamt", "csamt"):
                        if req not in item:
                            errors.append(f"{kw}: missing {req}.")
                    tx_d, _ = _to_decimal(item.get("txval", "0"))
                    i_d, _ = _to_decimal(item.get("iamt", "0"))
                    cs_d, _ = _to_decimal(item.get("csamt", "0"))
                    total = _q(total + (tx_d or ZERO) + (i_d or ZERO) + (cs_d or ZERO))
                if val_dec is not None and _q(val_dec) != total:
                    errors.append(f"{iw}: val {val_dec} != sum(itms) {total}.")

    hsn = payload.get("hsn")
    if not isinstance(hsn, dict):
        errors.append("hsn must be an object.")
    else:
        for bucket_name in ("hsn_b2b", "hsn_b2c"):
            rows = hsn.get(bucket_name)
            if not isinstance(rows, list):
                errors.append(f"hsn.{bucket_name} must be a list.")
                continue
            for ri, row in enumerate(rows):
                where = f"hsn.{bucket_name}[{ri}]"
                if not isinstance(row, dict):
                    errors.append(f"{where} must be an object.")
                    continue
                for req in (
                    "num",
                    "hsn_sc",
                    "desc",
                    "uqc",
                    "qty",
                    "rt",
                    "txval",
                    "iamt",
                    "camt",
                    "samt",
                    "csamt",
                ):
                    if req not in row:
                        errors.append(f"{where}: missing {req}.")
                hsn_sc = str(row.get("hsn_sc", "")).strip()
                if not (
                    hsn_sc.isascii()
                    and hsn_sc.isdigit()
                    and len(hsn_sc) in {4, 6, 8}
                ):
                    errors.append(f"{where}: hsn_sc '{hsn_sc}' must be 4, 6 or 8 digits.")
                uqc = str(row.get("uqc", "")).strip().upper()
                if uqc not in VALID_UQCS:
                    errors.append(f"{where}: invalid uqc '{uqc}'.")
                if hsn_sc.startswith("99") and uqc != "NA":
                    errors.append(f"{where}: SAC 99xx must use uqc 'NA'.")
                if not isinstance(row.get("num"), int):
                    errors.append(f"{where}: num must be an integer.")
                for key in ("qty", "rt", "txval", "iamt", "camt", "samt", "csamt"):
                    dec, err = _to_decimal(row.get(key))
                    if dec is None:
                        errors.append(f"{where}.{key} invalid ({err}).")

    doc_issue = payload.get("doc_issue")
    if not isinstance(doc_issue, dict):
        errors.append("doc_issue must be an object with doc_det.")
    else:
        doc_det = doc_issue.get("doc_det")
        if not isinstance(doc_det, list) or not doc_det:
            errors.append("doc_issue.doc_det must be a non-empty list.")
        else:
            for di, entry in enumerate(doc_det):
                where = f"doc_issue.doc_det[{di}]"
                if not isinstance(entry, dict):
                    errors.append(f"{where} must be an object.")
                    continue
                if entry.get("doc_num") not in {1, 4, 5}:
                    errors.append(f"{where}.doc_num must be 1, 4 or 5 (got {entry.get('doc_num')!r}).")
                docs = entry.get("docs")
                if not isinstance(docs, list):
                    errors.append(f"{where}.docs must be a list.")
                    continue
                for k, doc in enumerate(docs):
                    dw = f"{where}.docs[{k}]"
                    if not isinstance(doc, dict):
                        errors.append(f"{dw} must be an object.")
                        continue
                    tot_dec, tot_err = _to_decimal(doc.get("totnum"))
                    can_dec, can_err = _to_decimal(doc.get("cancel"))
                    net_dec, net_err = _to_decimal(doc.get("net_issue"))
                    if tot_dec is None:
                        errors.append(f"{dw}.totnum invalid ({tot_err}).")
                    if can_dec is None:
                        errors.append(f"{dw}.cancel invalid ({can_err}).")
                    if net_dec is None:
                        errors.append(f"{dw}.net_issue invalid ({net_err}).")
                    if tot_dec is not None and can_dec is not None and net_dec is not None:
                        if _q(net_dec) != _q(tot_dec - can_dec):
                            errors.append(
                                f"{dw}: net_issue {net_dec} != totnum {tot_dec} - cancel {can_dec}."
                            )
                        if net_dec < ZERO:
                            errors.append(f"{dw}: net_issue must be >= 0.")
    return errors


def _json_number_token(value: Any) -> str | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return str(value)
    if isinstance(value, Decimal):
        if not value.is_finite():
            return None
        return format(value, "f")
    if isinstance(value, float):
        return None
    if isinstance(value, str):
        cleaned = value.strip()
        if re.match(r"^-?[0-9]+(\.[0-9]+)?$", cleaned):
            return cleaned
        return None
    return None


def _dump_gstn_value(value: Any, *, indent: int, level: int) -> str:
    pad = " " * (indent * level)
    child_pad = " " * (indent * (level + 1))
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, Decimal)):
        token = _json_number_token(value)
        if token is not None:
            return token
        return json.dumps(str(value), ensure_ascii=False)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, list):
        if not value:
            return "[]"
        items = [
            f"{child_pad}{_dump_gstn_value(item, indent=indent, level=level + 1)}"
            for item in value
        ]
        return "[\n" + ",\n".join(items) + f"\n{pad}]"
    if isinstance(value, dict):
        if not value:
            return "{}"
        parts: list[str] = []
        for key, val in value.items():
            key_token = json.dumps(str(key), ensure_ascii=False)
            if key in _GSTN_NUMERIC_KEYS:
                num_token = _json_number_token(val)
                if num_token is not None:
                    rendered = num_token
                else:
                    rendered = _dump_gstn_value(val, indent=indent, level=level + 1)
            else:
                rendered = _dump_gstn_value(val, indent=indent, level=level + 1)
            parts.append(f"{child_pad}{key_token}: {rendered}")
        return "{\n" + ",\n".join(parts) + f"\n{pad}}}"
    return json.dumps(str(value), ensure_ascii=False)


def dumps_gstn_gstr1_json(payload: dict[str, Any], *, indent: int = 2) -> str:
    """Serialize GSTR-1 payload with official unquoted numeric fields (zero floats)."""
    return _dump_gstn_value(payload, indent=indent, level=0)
