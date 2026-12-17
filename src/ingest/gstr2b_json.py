"""Deterministic GSTN GSTR-2B JSON parser using exact Decimal parsing."""

from __future__ import annotations

import json
from datetime import date, datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any

from src.schema import (
    GSTR2BDocument,
    GSTR2BInvoice,
    GSTR2BSection,
    GSTR2BSummaryAudit,
    GSTR2BSummaryMismatch,
    GSTR2BTaxHeads,
    MAX_SAFE_MONEY,
)

ZERO = Decimal("0.00")
PAISE = Decimal("0.01")
MAX_GSTR2B_BYTES = 10 * 1024 * 1024
MIN_GST_DATE = date(2017, 7, 1)
MAX_GST_DATE = date(2100, 12, 31)

HEADS = ("igst", "cgst", "sgst", "cess")
CANONICAL_GROUPS = ("nonrevsup", "isdsup", "revsup", "imports", "othersup")
KNOWN_SECTIONS = tuple(section.value for section in GSTR2BSection)
KNOWN_SECTION_SET = frozenset(KNOWN_SECTIONS)
ISD_CREDIT_NOTE_TYPES = frozenset(
    {"ISDC", "ISDCN", "ISDCA", "CN", "C", "CR", "CREDIT"}
)

ROOT = Path(__file__).resolve().parents[2]
SAMPLE_GSTR2B_PATH = ROOT / "datasets" / "sample_gstr2b" / "gstr2b_dec_2026.json"


def _qmoney(value: Decimal) -> Decimal:
    return value.quantize(PAISE, rounding=ROUND_HALF_UP)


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


def _parse_signed_money(raw: Any, field: str, errors: list[str]) -> Decimal:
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
    if not val.is_finite() or abs(val) > MAX_SAFE_MONEY:
        errors.append(
            f"Out-of-range or non-finite value {raw!r} in GSTR-2B field '{field}'."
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
    has_top_tx = any(
        k in entry
        for k in ("txval", "igst", "cgst", "sgst", "cess", "iamt", "camt", "samt", "csamt")
    )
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


def _parse_invoice_section(
    docdata: dict[str, Any],
    *,
    section: str,
    is_amendment: bool,
    invoices: list[GSTR2BInvoice],
    errors: list[str],
    section_counts: dict[str, int],
) -> None:
    blocks = docdata.get(section) or []
    if not isinstance(blocks, list):
        errors.append(f"Invalid 'docdata.{section}' format (expected list).")
        return
    for supplier in blocks:
        if not isinstance(supplier, dict):
            errors.append(f"Malformed supplier entry inside 'docdata.{section}'.")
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
            original_doc_no = ""
            original_doc_date: date | None = None
            if is_amendment:
                original_doc_no = str(inv.get("oinum") or inv.get("o_inum") or "").strip()
                odt_raw = inv.get("odt") or inv.get("o_dt")
                if odt_raw:
                    original_doc_date = _parse_dt(odt_raw, errors, inum or ctin)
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
                    section=section,
                    is_amendment=is_amendment,
                    original_doc_no=original_doc_no,
                    original_doc_date=original_doc_date,
                )
            )
            section_counts[section] += 1


def _parse_note_section(
    docdata: dict[str, Any],
    *,
    section: str,
    is_amendment: bool,
    notes: list[GSTR2BInvoice],
    errors: list[str],
    section_counts: dict[str, int],
) -> None:
    blocks = docdata.get(section) or []
    if not isinstance(blocks, list):
        errors.append(f"Invalid 'docdata.{section}' format (expected list).")
        return
    for supplier in blocks:
        if not isinstance(supplier, dict):
            errors.append(f"Malformed supplier entry inside 'docdata.{section}'.")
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
            original_doc_no = ""
            original_doc_date: date | None = None
            if is_amendment:
                original_doc_no = str(
                    nt.get("ontnum") or nt.get("oinum") or nt.get("o_inum") or ""
                ).strip()
                odt_raw = nt.get("odt") or nt.get("o_dt")
                if odt_raw:
                    original_doc_date = _parse_dt(odt_raw, errors, ntnum or ctin)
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
                    section=section,
                    is_amendment=is_amendment,
                    original_doc_no=original_doc_no,
                    original_doc_date=original_doc_date,
                )
            )
            section_counts[section] += 1


def _parse_boe(
    entry: dict[str, Any],
    *,
    section: str,
    supplier_gstin: str,
    base_supplier_name: str,
    errors: list[str],
) -> GSTR2BInvoice:
    port_code = str(entry.get("portcd") or "").strip().upper()
    boenum = str(entry.get("boenum") or "").strip()
    supplier_name = base_supplier_name
    if section == "impg":
        supplier_name = (
            f"Customs ICEGATE ({port_code})" if port_code else "Customs ICEGATE"
        )
    elif not supplier_name:
        supplier_name = (
            f"SEZ Supplier ({port_code})" if port_code else "SEZ Supplier"
        )
    ref_date = _parse_dt(entry.get("refdt"), errors, boenum or section)
    if entry.get("boedt"):
        inv_date = _parse_dt(entry.get("boedt"), errors, boenum or section)
    else:
        inv_date = ref_date
    txval, cgst, sgst, igst, cess, val = _extract_amounts(entry, errors, boenum or section)
    is_amd = str(entry.get("isamd") or "N").strip().upper() == "Y"
    itc_flag = str(entry.get("itcavl") or "Y").strip().upper() != "N"
    return GSTR2BInvoice(
        supplier_gstin=supplier_gstin,
        supplier_name=supplier_name,
        doc_type="BOE",
        invoice_no=boenum,
        invoice_date=inv_date,
        place_of_supply=str(entry.get("pos") or "").strip(),
        reverse_charge=False,
        itc_available=itc_flag,
        portal_reason=str(entry.get("rsn") or "").strip(),
        taxable_value=txval,
        cgst=cgst,
        sgst=sgst,
        igst=igst,
        cess=cess,
        invoice_total=val,
        section=section,
        is_amendment=is_amd,
        port_code=port_code,
        reference_date=ref_date,
    )


def _parse_import_sections(
    docdata: dict[str, Any],
    *,
    imports: list[GSTR2BInvoice],
    errors: list[str],
    section_counts: dict[str, int],
) -> None:
    impg_blocks = docdata.get("impg") or []
    if not isinstance(impg_blocks, list):
        errors.append("Invalid 'docdata.impg' format (expected list).")
        impg_blocks = []
    for entry in impg_blocks:
        if not isinstance(entry, dict):
            errors.append("Malformed entry inside 'docdata.impg'.")
            continue
        imports.append(
            _parse_boe(
                entry,
                section="impg",
                supplier_gstin="",
                base_supplier_name="",
                errors=errors,
            )
        )
        section_counts["impg"] += 1

    impgsez_blocks = docdata.get("impgsez") or []
    if not isinstance(impgsez_blocks, list):
        errors.append("Invalid 'docdata.impgsez' format (expected list).")
        impgsez_blocks = []
    for entry in impgsez_blocks:
        if not isinstance(entry, dict):
            errors.append("Malformed entry inside 'docdata.impgsez'.")
            continue
        boe_list = entry.get("boe")
        if isinstance(boe_list, list) or ("boe" in entry and boe_list is not None):
            if not isinstance(boe_list, list):
                errors.append("Invalid 'boe' list inside 'docdata.impgsez'.")
                continue
            ctin = str(entry.get("ctin") or "").strip().upper()
            trdnm = str(entry.get("trdnm") or "").strip()
            for boe in boe_list:
                if not isinstance(boe, dict):
                    errors.append(f"Malformed BOE entry inside 'docdata.impgsez' for '{ctin}'.")
                    continue
                imports.append(
                    _parse_boe(
                        boe,
                        section="impgsez",
                        supplier_gstin=ctin,
                        base_supplier_name=trdnm,
                        errors=errors,
                    )
                )
                section_counts["impgsez"] += 1
        elif "boenum" in entry:
            ctin = str(entry.get("ctin") or "").strip().upper()
            trdnm = str(entry.get("trdnm") or "").strip()
            imports.append(
                _parse_boe(
                    entry,
                    section="impgsez",
                    supplier_gstin=ctin,
                    base_supplier_name=trdnm,
                    errors=errors,
                )
            )
            section_counts["impgsez"] += 1
        else:
            errors.append("Malformed supplier entry inside 'docdata.impgsez'.")


def _parse_isd_sections(
    docdata: dict[str, Any],
    *,
    isd_credits: list[GSTR2BInvoice],
    errors: list[str],
    section_counts: dict[str, int],
) -> None:
    for section, is_amendment in (("isd", False), ("isda", True)):
        blocks = docdata.get(section) or []
        if not isinstance(blocks, list):
            errors.append(f"Invalid 'docdata.{section}' format (expected list).")
            continue
        for supplier in blocks:
            if not isinstance(supplier, dict):
                errors.append(f"Malformed supplier entry inside 'docdata.{section}'.")
                continue
            ctin = str(supplier.get("ctin") or "").strip().upper()
            trdnm = str(supplier.get("trdnm") or "").strip()
            doc_list = supplier.get("doclist") or []
            if not isinstance(doc_list, list):
                errors.append(f"Invalid 'doclist' list for ISD supplier '{ctin}'.")
                continue
            for doc in doc_list:
                if not isinstance(doc, dict):
                    errors.append(f"Malformed ISD document for supplier '{ctin}'.")
                    continue
                doctyp_raw = str(doc.get("doctyp") or "").strip().upper()
                doc_type = "ISDC" if doctyp_raw in ISD_CREDIT_NOTE_TYPES else "ISDI"
                docnum = str(doc.get("docnum") or doc.get("inum") or "").strip()
                dt_raw = doc.get("docdt") or doc.get("dt")
                dt_val = _parse_dt(dt_raw, errors, docnum or ctin)
                itcelg_raw = doc.get("itcelg")
                if itcelg_raw is not None and str(itcelg_raw).strip() != "":
                    itc_flag_raw: Any = itcelg_raw
                else:
                    itc_flag_raw = doc.get("itcavl")
                    if itc_flag_raw is None or str(itc_flag_raw).strip() == "":
                        itc_flag_raw = "Y"
                itc_flag = str(itc_flag_raw).strip().upper() != "N"
                txval, cgst, sgst, igst, cess, val = _extract_amounts(
                    doc, errors, docnum or ctin
                )
                original_doc_no = ""
                original_doc_date: date | None = None
                if is_amendment:
                    original_doc_no = str(
                        doc.get("odocnum") or doc.get("oinum") or ""
                    ).strip()
                    odocdt_raw = doc.get("odocdt")
                    if odocdt_raw:
                        original_doc_date = _parse_dt(odocdt_raw, errors, docnum or ctin)
                isd_credits.append(
                    GSTR2BInvoice(
                        supplier_gstin=ctin,
                        supplier_name=trdnm,
                        doc_type=doc_type,
                        invoice_no=docnum,
                        invoice_date=dt_val,
                        place_of_supply=str(doc.get("pos") or "").strip(),
                        reverse_charge=False,
                        itc_available=itc_flag,
                        portal_reason=str(doc.get("rsn") or "").strip(),
                        taxable_value=txval,
                        cgst=cgst,
                        sgst=sgst,
                        igst=igst,
                        cess=cess,
                        invoice_total=val,
                        section=section,
                        is_amendment=is_amendment,
                        original_doc_no=original_doc_no,
                        original_doc_date=original_doc_date,
                    )
                )
                section_counts[section] += 1


def _itcsumm_bucket(row: GSTR2BInvoice) -> tuple[str, str, str] | None:
    avail = "itcavl" if row.itc_available else "itcunavl"
    section = row.section
    if section in {"b2b", "b2ba", "ecom", "ecoma"}:
        group = "revsup" if row.reverse_charge else "nonrevsup"
        return avail, group, section
    if section in {"cdnr", "cdnra"}:
        if row.doc_type == "DN":
            group = "revsup" if row.reverse_charge else "nonrevsup"
            return avail, group, section
        group = "othersup"
        sub = f"{section}rev" if row.reverse_charge else section
        return avail, group, sub
    if section in {"impg", "impgsez"}:
        return avail, "imports", section
    if section in {"isd", "isda"}:
        if row.doc_type == "ISDC":
            return avail, "othersup", section
        return avail, "isdsup", section
    return None


def _q_list(values: list[Decimal]) -> list[Decimal]:
    return [_qmoney(v) for v in values]


def _group_total_from_subs(subs: dict[str, list[Decimal]]) -> list[Decimal]:
    totals = [ZERO, ZERO, ZERO, ZERO]
    for bucket in subs.values():
        for i in range(4):
            totals[i] += bucket[i]
    return _q_list(totals)


def _partition_total(parsed_avail: dict[str, dict[str, list[Decimal]]]) -> list[Decimal]:
    totals = [ZERO, ZERO, ZERO, ZERO]
    for subs in parsed_avail.values():
        group_totals = _group_total_from_subs(subs)
        for i in range(4):
            totals[i] += group_totals[i]
    return _q_list(totals)


def _net_available_total(
    parsed_avail: dict[str, dict[str, list[Decimal]]]
) -> list[Decimal]:
    totals = [ZERO, ZERO, ZERO, ZERO]
    for group in ("nonrevsup", "isdsup", "revsup", "imports"):
        group_totals = _group_total_from_subs(parsed_avail.get(group, {}))
        for i in range(4):
            totals[i] += group_totals[i]
    other_totals = _group_total_from_subs(parsed_avail.get("othersup", {}))
    for i in range(4):
        totals[i] -= other_totals[i]
    return _q_list(totals)


def _heads_from_list(values: list[Decimal]) -> GSTR2BTaxHeads:
    quantized = _q_list(values)
    return GSTR2BTaxHeads(
        igst=quantized[0],
        cgst=quantized[1],
        sgst=quantized[2],
        cess=quantized[3],
    )


def _parse_heads_from_mapping(
    mapping: dict[str, Any], prefix: str, errors: list[str]
) -> list[Decimal]:
    return [
        _parse_signed_money(mapping.get(head), f"{prefix}.{head}", errors)
        for head in HEADS
    ]


def _compare_heads(
    mismatches: list[GSTR2BSummaryMismatch],
    prefix: str,
    reported: list[Decimal],
    parsed: list[Decimal],
) -> None:
    for i, head in enumerate(HEADS):
        rep = _qmoney(reported[i])
        par = _qmoney(parsed[i])
        if rep != par:
            mismatches.append(
                GSTR2BSummaryMismatch(
                    path=f"{prefix}.{head}",
                    reported=rep,
                    parsed=par,
                    diff=_qmoney(rep - par),
                )
            )


def _audit_itcsumm(
    raw_itcsumm: Any,
    rows: list[GSTR2BInvoice],
    errors: list[str],
) -> GSTR2BSummaryAudit:
    parsed: dict[str, dict[str, dict[str, list[Decimal]]]] = {
        "itcavl": {},
        "itcunavl": {},
    }
    for row in rows:
        mapped = _itcsumm_bucket(row)
        if mapped is None:
            continue
        avail, group, sub = mapped
        subs = parsed[avail].setdefault(group, {})
        bucket = subs.setdefault(sub, [ZERO, ZERO, ZERO, ZERO])
        bucket[0] += row.igst
        bucket[1] += row.cgst
        bucket[2] += row.sgst
        bucket[3] += row.cess

    parsed_available = _partition_total(parsed["itcavl"])
    parsed_unavailable = _partition_total(parsed["itcunavl"])

    if raw_itcsumm is None:
        return GSTR2BSummaryAudit(
            present=False,
            verified=True,
            parsed_available_totals=_heads_from_list(parsed_available),
            parsed_unavailable_totals=_heads_from_list(parsed_unavailable),
        )

    if not isinstance(raw_itcsumm, dict):
        errors.append("Invalid 'itcsumm' format in GSTR-2B JSON (expected object).")
        return GSTR2BSummaryAudit(
            present=True,
            verified=False,
            parsed_available_totals=_heads_from_list(parsed_available),
            parsed_unavailable_totals=_heads_from_list(parsed_unavailable),
        )

    mismatches: list[GSTR2BSummaryMismatch] = []
    structural_error = False
    reported_totals: dict[str, list[Decimal]] = {
        "itcavl": [ZERO, ZERO, ZERO, ZERO],
        "itcunavl": [ZERO, ZERO, ZERO, ZERO],
    }

    is_nested = ("itcavl" in raw_itcsumm) or ("itcunavl" in raw_itcsumm)
    if is_nested:
        for avail_key in ("itcavl", "itcunavl"):
            avail_raw = raw_itcsumm.get(avail_key)
            if avail_raw is None:
                avail_dict: dict[str, Any] = {}
            elif isinstance(avail_raw, dict):
                avail_dict = avail_raw
            else:
                errors.append(
                    f"Invalid 'itcsumm.{avail_key}' format in GSTR-2B JSON (expected object)."
                )
                structural_error = True
                avail_dict = {}

            extra_group_keys = [
                str(k) for k in avail_dict.keys() if str(k) not in CANONICAL_GROUPS
            ]
            group_names = list(CANONICAL_GROUPS) + extra_group_keys
            for group_name in group_names:
                group_raw = avail_dict.get(group_name)
                parsed_subs = parsed[avail_key].get(group_name, {})
                parsed_group_heads = _group_total_from_subs(parsed_subs)
                group_prefix = f"itcsumm.{avail_key}.{group_name}"

                if group_raw is None:
                    _compare_heads(
                        mismatches, group_prefix, [ZERO, ZERO, ZERO, ZERO], parsed_group_heads
                    )
                    continue

                if not isinstance(group_raw, dict):
                    errors.append(
                        f"Invalid 'itcsumm.{avail_key}.{group_name}' format in GSTR-2B JSON "
                        "(expected object)."
                    )
                    structural_error = True
                    group_dict: dict[str, Any] = {}
                else:
                    group_dict = group_raw

                present_tax_keys = any(head in group_dict for head in HEADS)
                sub_keys = [str(k) for k in group_dict.keys() if str(k) not in HEADS]
                if not present_tax_keys and not sub_keys:
                    _compare_heads(
                        mismatches, group_prefix, [ZERO, ZERO, ZERO, ZERO], parsed_group_heads
                    )
                    continue

                group_top_reported = [ZERO, ZERO, ZERO, ZERO]
                if present_tax_keys:
                    group_top_reported = _parse_heads_from_mapping(
                        group_dict, group_prefix, errors
                    )
                    _compare_heads(
                        mismatches, group_prefix, group_top_reported, parsed_group_heads
                    )

                if sub_keys:
                    sub_reported_sum = [ZERO, ZERO, ZERO, ZERO]
                    parsed_sub_names = list(parsed_subs.keys())
                    all_sub_names = list(sub_keys) + [
                        name for name in parsed_sub_names if name not in sub_keys
                    ]
                    for sub_name in all_sub_names:
                        sub_raw = group_dict.get(sub_name)
                        sub_prefix = f"{group_prefix}.{sub_name}"
                        if sub_raw is None:
                            rep_sub = [ZERO, ZERO, ZERO, ZERO]
                        elif isinstance(sub_raw, dict):
                            rep_sub = _parse_heads_from_mapping(sub_raw, sub_prefix, errors)
                        else:
                            errors.append(
                                f"Invalid 'itcsumm.{avail_key}.{group_name}.{sub_name}' "
                                "format in GSTR-2B JSON (expected object)."
                            )
                            structural_error = True
                            rep_sub = [ZERO, ZERO, ZERO, ZERO]
                        parsed_leaf = _q_list(
                            parsed_subs.get(sub_name, [ZERO, ZERO, ZERO, ZERO])
                        )
                        _compare_heads(mismatches, sub_prefix, rep_sub, parsed_leaf)
                        for i in range(4):
                            sub_reported_sum[i] += _qmoney(rep_sub[i])
                    for i in range(4):
                        reported_totals[avail_key][i] += _qmoney(sub_reported_sum[i])
                else:
                    for i in range(4):
                        reported_totals[avail_key][i] += _qmoney(group_top_reported[i])
    else:
        reported_heads = _parse_heads_from_mapping(raw_itcsumm, "itcsumm", errors)
        net_available = _net_available_total(parsed["itcavl"])
        _compare_heads(mismatches, "itcsumm", reported_heads, net_available)
        reported_totals["itcavl"] = [_qmoney(v) for v in reported_heads]

    verified = (len(mismatches) == 0) and not structural_error
    return GSTR2BSummaryAudit(
        present=True,
        verified=verified,
        parsed_available_totals=_heads_from_list(parsed_available),
        parsed_unavailable_totals=_heads_from_list(parsed_unavailable),
        reported_available_totals=_heads_from_list(reported_totals["itcavl"]),
        reported_unavailable_totals=_heads_from_list(reported_totals["itcunavl"]),
        mismatches=tuple(mismatches),
    )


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

    raw_data = parsed_raw.get("data")
    if isinstance(raw_data, dict):
        root: dict[str, Any] = raw_data
    else:
        root = parsed_raw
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

    section_counts: dict[str, int] = {section: 0 for section in KNOWN_SECTIONS}
    invoices: list[GSTR2BInvoice] = []
    notes: list[GSTR2BInvoice] = []
    imports: list[GSTR2BInvoice] = []
    isd_credits: list[GSTR2BInvoice] = []

    _parse_invoice_section(
        docdata,
        section="b2b",
        is_amendment=False,
        invoices=invoices,
        errors=errors,
        section_counts=section_counts,
    )
    _parse_invoice_section(
        docdata,
        section="b2ba",
        is_amendment=True,
        invoices=invoices,
        errors=errors,
        section_counts=section_counts,
    )
    _parse_invoice_section(
        docdata,
        section="ecom",
        is_amendment=False,
        invoices=invoices,
        errors=errors,
        section_counts=section_counts,
    )
    _parse_invoice_section(
        docdata,
        section="ecoma",
        is_amendment=True,
        invoices=invoices,
        errors=errors,
        section_counts=section_counts,
    )
    _parse_note_section(
        docdata,
        section="cdnr",
        is_amendment=False,
        notes=notes,
        errors=errors,
        section_counts=section_counts,
    )
    _parse_note_section(
        docdata,
        section="cdnra",
        is_amendment=True,
        notes=notes,
        errors=errors,
        section_counts=section_counts,
    )
    _parse_import_sections(
        docdata,
        imports=imports,
        errors=errors,
        section_counts=section_counts,
    )
    _parse_isd_sections(
        docdata,
        isd_credits=isd_credits,
        errors=errors,
        section_counts=section_counts,
    )

    unknown_sections: list[str] = []
    for key, value in docdata.items():
        if str(key) in KNOWN_SECTION_SET:
            continue
        if value not in (None, "", [], {}):
            unknown_sections.append(str(key))

    all_rows = [*invoices, *notes, *imports, *isd_credits]
    itcsumm_audit = _audit_itcsumm(root.get("itcsumm"), all_rows, errors)

    return GSTR2BDocument(
        recipient_gstin=recipient_gstin,
        return_period=return_period,
        generated_date=generated_date,
        invoices=tuple(invoices),
        credit_debit_notes=tuple(notes),
        parse_errors=tuple(errors),
        imports=tuple(imports),
        isd_credits=tuple(isd_credits),
        itcsumm=itcsumm_audit,
        section_counts=section_counts,
        unknown_sections=tuple(unknown_sections),
    )


def load_sample_gstr2b_json() -> str:
    """Return built-in December 2026 sample GSTN GSTR-2B JSON for 1-click UI testing."""
    return SAMPLE_GSTR2B_PATH.read_text(encoding="utf-8")
