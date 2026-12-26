"""The GST portal's Excel copy of GSTR-2B, turned into the JSON the portal gives.

A CA mostly sends the Excel copy. It holds the same bills as the JSON, one sheet for each kind, so
it goes through the same reader afterwards. The government's own summary sheets go along: when a
bill was lost on the way, the sums differ and the reader says so.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator, Sequence
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

from src.engine.gst import GST_STATE_PREFIX_MAP
from src.ingest.excel_xlsx import ExcelParseError, read_xlsx_sheets, xlsx_sheet_names
from src.ingest.shopify_csv import normalize_state_code

_PAISA = Decimal("0.01")
_HEADS = {"integrated tax": "igst", "central tax": "cgst", "state/ut tax": "sgst", "cess": "cess"}
_SHEETS = {
    "b2b": "b2b", "b2ba": "b2ba", "b2b-cdnr": "cdnr", "b2b-cdnra": "cdnra", "eco": "ecom",
    "ecoa": "ecoma", "isd": "isd", "isda": "isda", "impg": "impg", "impgsez": "impgsez",
}  # fmt: skip
_SUPPLIER_LISTS = {
    "b2b": "inv", "b2ba": "inv", "ecom": "inv", "ecoma": "inv", "cdnr": "nt", "cdnra": "nt",
    "isd": "doclist", "isda": "doclist", "impgsez": "boe",
}  # fmt: skip
# What the portal calls a column, and what the JSON calls it. The first match counts.
_COLUMNS: tuple[tuple[str, str], ...] = (
    (r"gstin of (?:supplier|eco|isd)$", "ctin"),
    (r"trade/legal name$", "trdnm"),
    (r"(?:invoice|document) number$", "inum"),
    (r"(?:invoice|document) date$", "dt"),
    (r"(?:invoice|document|note) value$", "val"),
    (r"note number$", "ntnum"),
    (r"note type$", "typ"),
    (r"note date$", "dt"),
    (r"isd document type$", "doctyp"),
    (r"isd document number$", "docnum"),
    (r"isd document date$", "docdt"),
    (r"eligibility of itc$", "itcelg"),
    (r"icegate reference date$", "refdt"),
    (r"port code$", "portcd"),
    (r"number$", "boenum"),
    (r"date$", "boedt"),
    (r"amended$", "isamd"),
    (r"place of supply$", "pos"),
    (r"supply attract reverse charge$", "rev"),
    (r"taxable value$", "txval"),
    (r"itc availability$", "itcavl"),
    (r"reason$", "rsn"),
)
_ORIGINAL = {"inum": "oinum", "ntnum": "ontnum", "dt": "odt"}
_ORIGINAL_ISD = {"inum": "odocnum", "dt": "odocdt"}
_DAYS = {"dt", "odt", "docdt", "odocdt", "refdt", "boedt"}
_MONEY = {"val", "txval", *_HEADS.values()}
_YES_NO = {"rev", "itcavl", "itcelg", "isamd"}
_NOT_READ = "Lemon could not read this GSTR-2B. Download it from the GST portal again and add that."


def is_gstr2b_workbook(raw: bytes) -> bool:
    names = {name.strip().lower() for name in xlsx_sheet_names(raw)}
    return {"b2b", "itc available"} <= names


def _plain(cell: str) -> str:
    """A heading without its rupee sign and its remarks in brackets."""
    return " ".join(re.sub(r"\([^)]*\)|₹", " ", cell.lower()).split())


def _money(text: str) -> str:
    """Excel keeps 63.15 as 63.149999999999999."""
    try:
        return str(Decimal(text.replace(",", "") or "0").quantize(_PAISA, rounding=ROUND_HALF_UP))
    except InvalidOperation:
        return text  # the reader reports it


def _day(text: str) -> str:
    if re.fullmatch(r"\d{5}", text):
        return (date(1899, 12, 30) + timedelta(days=int(text))).strftime("%d-%m-%Y")
    return text[:10] if re.match(r"\d{4}-\d\d-\d\d ", text) else text


def _state(text: str) -> str:
    code = normalize_state_code(text)
    return next(
        (number for number, (short, _) in GST_STATE_PREFIX_MAP.items() if short == code), text
    )


def _value(name: str, text: str) -> str:
    text = text.strip()
    if name in _MONEY:
        return _money(text)
    if name in _DAYS:
        return _day(text)
    if name in _YES_NO:
        return text[:1].upper()
    if name == "pos":
        return _state(text)
    if name == "doctyp":
        return "ISDC" if "credit" in text.lower() else "ISDI"
    return text


def _headings(rows: Sequence[Sequence[str]]) -> tuple[int, list[str]]:
    """The first row of bills, and what each column holds, "" for one that is not needed."""
    top = next(
        (
            place
            for place, row in enumerate(rows[:12])
            if any(re.match(r"gstin of |icegate reference", _plain(cell)) for cell in row)
        ),
        None,
    )
    if top is None or top + 1 >= len(rows):
        raise ExcelParseError(_NOT_READ, code="NO_DATA_SHEET")
    names: list[str] = []
    width = max(len(row) for row in rows)
    is_amendment = any("original details" in _plain(cell) for row in rows[:top] for cell in row)
    revised = next(
        (
            place
            for place, cell in enumerate(rows[top])
            if is_amendment and re.match(r"gstin of ", _plain(cell))
        ),
        0,
    )
    for place in range(width):
        under, over = (
            _plain(rows[line][place]) if place < len(rows[line]) else "" for line in (top + 1, top)
        )
        name = _HEADS.get(under, "")
        for pattern, found in _COLUMNS if not name else ():
            if re.match(pattern, under or over):
                name = found
                break
        if place < revised:
            name = (_ORIGINAL_ISD if "isd" in _plain(rows[top][revised]) else _ORIGINAL).get(name, "")
        # "Amount declared by taxpayer" repeats the four taxes. The first four are the bill's.
        names.append("" if name in names else name)
    return top + 2, names


def _bills(rows: Sequence[Sequence[str]]) -> Iterator[dict[str, str]]:
    first, names = _headings(rows)
    for row in rows[first:]:
        bill = {
            name: _value(name, cell) for name, cell in zip(names, row, strict=False) if name
        }
        if any(cell.strip() for cell in row):
            yield bill


def _section(section: str, rows: Sequence[Sequence[str]]) -> list[dict[str, Any]]:
    """The bills of one sheet, under their supplier, as the JSON has them."""
    if section == "impg":
        return list(_bills(rows))
    suppliers: dict[tuple[str, str], list[dict[str, str]]] = {}
    for bill in _bills(rows):
        who = (bill.pop("ctin", ""), bill.pop("trdnm", ""))
        suppliers.setdefault(who, []).append(bill)
    inside = _SUPPLIER_LISTS[section]
    return [{"ctin": ctin, "trdnm": name, inside: bills} for (ctin, name), bills in suppliers.items()]


_SUMMARY_LINES: tuple[tuple[str, str], ...] = (
    (r"b2b - invoices", "b2b"),
    (r"b2b - debit notes", "cdnr"),
    (r"eco - documents", "ecom"),
    (r"isd - invoices", "isd"),
    (r"impgsez", "impgsez"),
    (r"impg", "impg"),
    (r"b2b - credit notes", "cdnr"),
    (r"isd - credit notes", "isd"),
)


def _summary(rows: Sequence[Sequence[str]]) -> dict[str, dict[str, dict[str, str]]]:
    """The government's own sums: for each group and each kind of document the four taxes."""
    groups = {"I": "nonrevsup", "II": "isdsup", "III": "revsup", "IV": "imports"}
    found: dict[str, dict[str, dict[str, Decimal]]] = {}
    columns: dict[int, str] = {}
    group = ""
    is_part_b = False
    for row in rows:
        cells = [_plain(cell) for cell in row]
        if "heading" in cells:
            columns = {place: _HEADS[cell] for place, cell in enumerate(cells) if cell in _HEADS}
            continue
        first, line = row[0].strip(), row[1].strip().lower() if len(row) > 1 else ""
        is_part_b = is_part_b or first == "Part B"
        if first in groups:
            group = "othersup" if is_part_b else groups[first]
            continue
        kind = next((name for pattern, name in _SUMMARY_LINES if re.match(pattern, line)), "")
        if not kind or not group:
            continue
        if "amendment" in line and not kind.startswith("impg"):
            kind = {"ecom": "ecoma"}.get(kind, f"{kind}a")
        if "reverse charge" in line:
            kind = f"{kind}rev"
        sums = found.setdefault(group, {}).setdefault(kind, dict.fromkeys(_HEADS.values(), Decimal(0)))
        for place, head in columns.items():
            sums[head] += Decimal(_money(row[place]) if place < len(row) else "0")
    return {
        group: {kind: {head: str(tax) for head, tax in sums.items()} for kind, sums in kinds.items()}
        for group, kinds in found.items()
    }


def _about(rows: Sequence[Sequence[str]]) -> dict[str, str]:
    """Whose file it is and for which month, from the first sheet."""
    told = {
        _plain(row[0]): next((cell.strip() for cell in row[1:] if cell.strip()), "")
        for row in rows[:20]
        if row
    }
    days = re.findall(r"\d{2}/\d{2}/\d{4}", told.get("tax period", ""))
    if not days or not told.get("gstin"):
        raise ExcelParseError(_NOT_READ, code="NO_DATA_SHEET")
    return {
        "gstin": told["gstin"],
        "rtnprd": datetime.strptime(days[-1], "%d/%m/%Y").strftime("%m%Y"),
        "gendt": told.get("date of generation", "").split(" ")[0],
    }


def gstr2b_workbook_to_json(raw: bytes) -> str:
    """The same content as the portal's JSON. Raises ExcelParseError when it cannot be read."""
    sheets = {name.strip().lower(): rows for name, rows in read_xlsx_sheets(raw)[1]}
    documents: dict[str, Any] = {}
    for name, rows in sheets.items():
        if name in _SHEETS:
            documents[_SHEETS[name]] = _section(_SHEETS[name], rows)
        elif "reversal" in name and name != "itc reversal" or name in {"b2b-dnr", "b2b-dnra"}:
            # Credit to give back. Lemon does not book that yet, so the reader says it is there.
            given_back = list(_bills(rows))
            if given_back:
                documents[f"{name} to give back"] = given_back
    try:
        about = _about(sheets["read me"])
        summary = {
            key: _summary(sheets[name])
            for key, name in (("itcavl", "itc available"), ("itcunavl", "itc not available"))
            if name in sheets
        }
    except (KeyError, InvalidOperation) as exc:
        raise ExcelParseError(_NOT_READ, code="NO_DATA_SHEET") from exc
    return json.dumps({"data": {**about, "docdata": documents, "itcsumm": summary}})
