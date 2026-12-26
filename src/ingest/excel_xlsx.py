"""Pure stdlib + defusedxml + Decimal Excel (.xlsx) reader.

Converts Excel .xlsx workbooks into clean UTF-8 CSV text with:
- Zero float() calls or float literals (all serial date & number math uses Decimal).
- defusedxml.ElementTree only (safe against XXE / entity-expansion attacks).
- Zip-bomb protection (bounded compressed size, total uncompressed size, row/col caps).
- Clear plain-English errors for legacy .xls, password-protected, or corrupt files.
- Automatic best-sheet scoring for multi-sheet Shopify / courier / marketplace / bank files.
"""

from __future__ import annotations

import csv
import posixpath
import re
import zipfile
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation, ROUND_FLOOR, ROUND_HALF_UP
from html.parser import HTMLParser
from io import BytesIO, StringIO
from typing import Any

from defusedxml import ElementTree as ET

MAX_XLSX_BYTES = 15 * 1024 * 1024
MAX_XLSX_UNCOMPRESSED_BYTES = 60 * 1024 * 1024
MAX_XLSX_ROWS = 100_000
MAX_XLSX_COLS = 200

_OLE2_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
_ZIP_MAGIC = b"PK\x03\x04"

_BUILTIN_DATE_FMT_IDS: frozenset[int] = frozenset(
    {14, 15, 16, 17, 18, 19, 20, 21, 22, 45, 46, 47}
)

_MIN_EXCEL_SERIAL = Decimal("1")
_MAX_EXCEL_SERIAL = Decimal("2958465")
_SECONDS_PER_DAY = Decimal("86400")
_ONE_DECIMAL = Decimal("1")
_ZERO_DECIMAL = Decimal("0")
_NOISE_QUANT = Decimal("0.000001")
_NOISE_TOLERANCE = Decimal("0.000000001")

_CELL_REF_RE = re.compile(r"^([A-Za-z]+)")
_QUOTED_OR_BRACKETED_RE = re.compile(r'"[^"]*"|\[[^\]]*\]|\\.')
_DATE_TOKEN_RE = re.compile(r"[yd]|(?:h.*m|m.*s|m.*d|d.*m|m.*y|y.*m|s)")

_KNOWN_HEADER_TOKENS: frozenset[str] = frozenset(
    {
        # Shopify
        "name",
        "financial status",
        "paid at",
        "created at",
        "lineitem name",
        "lineitem price",
        "shipping province",
        "subtotal",
        "taxes",
        "total",
        # Shiprocket
        "awb code",
        "awb",
        "waybill",
        "channel order id",
        "remitted amount",
        "courier company",
        # Razorpay
        "entity id",
        "settlement utr",
        "payment id",
        "gross amount",
        "gateway fee",
        # Amazon / Flipkart
        "invoice date",
        "buyer invoice date",
        "taxable value",
        "tax exclusive gross",
        "principal amount basis",
        "tax exclusive gross amount",
        "fsn",
        "event type",
        "order item id",
        "buyer invoice id",
        "transaction type",
        "shipment id",
        "ship from state",
        "ship to state",
        "warehouse id",
        "amount type",
        "amount description",
        "settlement id",
        "bank settlement value",
        "settlement value",
        "product sales",
        "selling fees",
        "fba fees",
        # Bank statements
        "date",
        "txn date",
        "transaction date",
        "trans date",
        "tran date",
        "posting date",
        "value date",
        "value dt",
        "val date",
        "narration",
        "description",
        "particulars",
        "debit",
        "debit amt",
        "debit amount",
        "withdrawal",
        "withdrawal amt",
        "dr",
        "credit",
        "credit amt",
        "credit amount",
        "deposit",
        "deposit amt",
        "cr",
        "amount",
        "balance",
        "closing balance",
        "running balance",
        "available balance",
    }
)


class ExcelParseError(ValueError):
    """Raised when an Excel file cannot be safely parsed into tabular CSV data."""

    def __init__(self, message: str, *, code: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class ExcelConversionResult:
    csv_text: str
    sheet_name: str
    sheet_names: tuple[str, ...]
    row_count: int
    col_count: int


def _local_name(tag: str) -> str:
    if "}" in tag:
        return tag.rsplit("}", 1)[1]
    return tag


def _read_zip_member_bounded(
    zf: zipfile.ZipFile, info: zipfile.ZipInfo, remaining_budget: int
) -> tuple[bytes, int]:
    """Read a zip entry enforcing the remaining uncompressed byte budget."""
    if remaining_budget <= 0:
        raise ExcelParseError(
            "This Excel file is too large when unpacked. Export only the needed sheet as CSV and try again.",
            code="ZIP_BOMB",
        )
    chunks: list[bytes] = []
    read_total = 0
    with zf.open(info, "r") as stream:
        while True:
            chunk = stream.read(65536)
            if not chunk:
                break
            read_total += len(chunk)
            if read_total > remaining_budget:
                raise ExcelParseError(
                    "This Excel file is too large when unpacked. Export only the needed sheet as CSV and try again.",
                    code="ZIP_BOMB",
                )
            chunks.append(chunk)
    return b"".join(chunks), remaining_budget - read_total


def _col_letters_to_index(cell_ref: str) -> int | None:
    match = _CELL_REF_RE.match(cell_ref.strip())
    if not match:
        return None
    idx = 0
    for ch in match.group(1).upper():
        idx = idx * 26 + (ord(ch) - ord("A") + 1)
    return idx - 1


def _resolve_target_path(raw_target: str) -> str:
    target = raw_target.strip().replace("\\", "/")
    if target.startswith("/"):
        return posixpath.normpath(target.lstrip("/"))
    return posixpath.normpath(posixpath.join("xl", target))


def _is_date_format_code(code: str) -> bool:
    cleaned = _QUOTED_OR_BRACKETED_RE.sub("", code).lower().strip()
    if not cleaned:
        return False
    # Ignore pure number/currency patterns containing literal letters like 'm' only if no date tokens.
    cleaned_no_ampm = cleaned.replace("am/pm", "").replace("a/p", "")
    return bool(_DATE_TOKEN_RE.search(cleaned_no_ampm))


def _parse_styles_date_flags(styles_xml: bytes) -> list[bool]:
    """Return a list indexed by cellXf style ID: True when the format is a date/time."""
    root = ET.fromstring(styles_xml)
    custom_formats: dict[int, str] = {}
    for elem in root.iter():
        if _local_name(elem.tag) == "numFmt":
            fmt_id_raw = elem.attrib.get("numFmtId", "").strip()
            fmt_code = elem.attrib.get("formatCode", "")
            if fmt_id_raw.isdigit():
                custom_formats[int(fmt_id_raw)] = fmt_code

    flags: list[bool] = []
    for elem in root.iter():
        if _local_name(elem.tag) == "cellXfs":
            for xf in elem:
                if _local_name(xf.tag) != "xf":
                    continue
                fmt_id_raw = xf.attrib.get("numFmtId", "0").strip()
                fmt_id = int(fmt_id_raw) if fmt_id_raw.isdigit() else 0
                if fmt_id in _BUILTIN_DATE_FMT_IDS:
                    flags.append(True)
                elif fmt_id in custom_formats:
                    flags.append(_is_date_format_code(custom_formats[fmt_id]))
                else:
                    flags.append(False)
            break
    return flags


def _parse_shared_strings(shared_xml: bytes) -> list[str]:
    root = ET.fromstring(shared_xml)
    values: list[str] = []
    for si in root:
        if _local_name(si.tag) != "si":
            continue
        parts: list[str] = []
        for child in si.iter():
            if _local_name(child.tag) == "t" and child.text:
                parts.append(child.text)
        values.append("".join(parts))
    return values


def _format_excel_serial_date(serial: Decimal, *, date1904: bool) -> str:
    days = int(serial.to_integral_value(rounding=ROUND_FLOOR))
    frac = serial - Decimal(days)
    epoch = date(1904, 1, 1) if date1904 else date(1899, 12, 30)
    if frac == _ZERO_DECIMAL:
        return (epoch + timedelta(days=days)).isoformat()
    secs = int((frac * _SECONDS_PER_DAY).quantize(_ONE_DECIMAL, rounding=ROUND_HALF_UP))
    if secs >= 86400:
        days += 1
        secs -= 86400
    day_val = epoch + timedelta(days=days)
    if secs == 0:
        return day_val.isoformat()
    hours, rem = divmod(secs, 3600)
    minutes, seconds = divmod(rem, 60)
    return f"{day_val.isoformat()} {hours:02d}:{minutes:02d}:{seconds:02d}"


def _format_numeric_value(raw_text: str) -> str:
    text = raw_text.strip()
    if not text:
        return ""
    try:
        dec = Decimal(text)
    except InvalidOperation:
        return text
    if not dec.is_finite():
        return text

    # Keep exact integer-like strings (e.g. UTRs/AWBs/IDs) without scientific notation or .0.
    plain = format(dec.normalize(), "f")
    if "." in plain:
        frac = plain.split(".", 1)[1]
        if len(frac) > 8:
            rounded = dec.quantize(_NOISE_QUANT, rounding=ROUND_HALF_UP)
            if abs(dec - rounded) < _NOISE_TOLERANCE:
                plain = format(rounded.normalize(), "f")
        if "." in plain:
            plain = plain.rstrip("0").rstrip(".")
    if plain == "-0":
        return "0"
    return plain


def _parse_sheet_rows(
    sheet_xml: bytes,
    *,
    shared_strings: list[str],
    date_style_flags: list[bool],
    date1904: bool,
) -> list[list[str]]:
    root = ET.fromstring(sheet_xml)
    rows_out: list[list[str]] = []
    max_col_seen = 0

    for row_elem in root.iter():
        if _local_name(row_elem.tag) != "row":
            continue
        if len(rows_out) >= MAX_XLSX_ROWS:
            raise ExcelParseError(
                f"This Excel sheet has more than {MAX_XLSX_ROWS:,} rows. "
                "Export one month at a time as CSV and try again.",
                code="FILE_TOO_LARGE",
            )
        row_cells: dict[int, str] = {}
        fallback_col = 0
        for cell in row_elem:
            if _local_name(cell.tag) != "c":
                continue
            ref = cell.attrib.get("r", "")
            col_idx = _col_letters_to_index(ref) if ref else None
            if col_idx is None:
                col_idx = fallback_col
            if col_idx >= MAX_XLSX_COLS:
                continue
            fallback_col = col_idx + 1

            cell_type = cell.attrib.get("t", "")
            style_raw = cell.attrib.get("s", "")
            style_idx = int(style_raw) if style_raw.isdigit() else -1

            val_text = ""
            inline_parts: list[str] = []
            has_inline = False
            for child in cell:
                cname = _local_name(child.tag)
                if cname == "v" and child.text is not None:
                    val_text = child.text
                elif cname == "is":
                    has_inline = True
                    for sub in child.iter():
                        if _local_name(sub.tag) == "t" and sub.text:
                            inline_parts.append(sub.text)

            if cell_type == "s":
                ss_idx = int(val_text) if val_text.strip().isdigit() else -1
                value = shared_strings[ss_idx] if 0 <= ss_idx < len(shared_strings) else ""
            elif cell_type == "inlineStr" or (has_inline and not val_text):
                value = "".join(inline_parts)
            elif cell_type == "str":
                value = val_text
            elif cell_type == "b":
                value = "TRUE" if val_text.strip() == "1" else "FALSE"
            elif cell_type == "e":
                value = ""
            else:
                raw_num = val_text.strip()
                if not raw_num:
                    value = ""
                elif 0 <= style_idx < len(date_style_flags) and date_style_flags[style_idx]:
                    try:
                        serial = Decimal(raw_num)
                    except InvalidOperation:
                        value = raw_num
                    else:
                        if (
                            serial.is_finite()
                            and _MIN_EXCEL_SERIAL <= serial <= _MAX_EXCEL_SERIAL
                        ):
                            value = _format_excel_serial_date(serial, date1904=date1904)
                        else:
                            value = _format_numeric_value(raw_num)
                else:
                    value = _format_numeric_value(raw_num)

            row_cells[col_idx] = value
            if value.strip() and col_idx + 1 > max_col_seen:
                max_col_seen = col_idx + 1

        if row_cells:
            width = max(row_cells.keys()) + 1
            row_list = [row_cells.get(i, "") for i in range(width)]
        else:
            row_list = []
        rows_out.append(row_list)

    # Trim trailing blank rows and trailing blank columns cleanly.
    while rows_out and not any(cell.strip() for cell in rows_out[-1]):
        rows_out.pop()
    if not rows_out or max_col_seen == 0:
        return []
    normalized: list[list[str]] = []
    for row in rows_out:
        trimmed = row[:max_col_seen]
        if len(trimmed) < max_col_seen:
            trimmed.extend([""] * (max_col_seen - len(trimmed)))
        normalized.append(trimmed)
    return normalized


def _normalize_header_token(cell: str) -> str:
    cleaned = re.sub(r"\([^)]*\)", " ", cell.lower())
    cleaned = re.sub(r"[₹'’\ufeff]", " ", cleaned)
    cleaned = re.sub(r"[_/\-.:*]", " ", cleaned)
    return " ".join(cleaned.split())


def _score_sheet_headers(rows: list[list[str]]) -> int:
    best = 0
    for row in rows[:40]:
        hits = {
            tok
            for cell in row
            if (tok := _normalize_header_token(cell)) in _KNOWN_HEADER_TOKENS
        }
        if len(hits) > best:
            best = len(hits)
    return best


def _parse_workbook_sheets(
    workbook_xml: bytes, rels_xml: bytes
) -> tuple[list[tuple[str, str, bool]], bool]:
    """Return ([(sheet_name, zip_path, is_visible)], date1904)."""
    wb_root = ET.fromstring(workbook_xml)
    date1904 = False
    for elem in wb_root.iter():
        if _local_name(elem.tag) == "workbookPr":
            flag = elem.attrib.get("date1904", "").strip().lower()
            date1904 = flag in {"1", "true"}
            break

    rels_root = ET.fromstring(rels_xml)
    rid_to_target: dict[str, str] = {}
    for rel in rels_root.iter():
        if _local_name(rel.tag) == "Relationship":
            rid = rel.attrib.get("Id", "").strip()
            target = rel.attrib.get("Target", "").strip()
            if rid and target:
                rid_to_target[rid] = _resolve_target_path(target)

    sheets: list[tuple[str, str, bool]] = []
    for elem in wb_root.iter():
        if _local_name(elem.tag) != "sheet":
            continue
        name = elem.attrib.get("name", "").strip() or f"Sheet{len(sheets) + 1}"
        state = elem.attrib.get("state", "visible").strip().lower()
        is_visible = state not in {"hidden", "veryhidden"}
        rid = ""
        for attr_k, attr_v in elem.attrib.items():
            if _local_name(attr_k) == "id":
                rid = attr_v.strip()
                break
        target_path = rid_to_target.get(rid, "")
        if target_path:
            sheets.append((name, target_path, is_visible))
    return sheets, date1904


def _rows_to_csv_text(rows: list[list[str]]) -> str:
    buf = StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    for row in rows:
        writer.writerow(row)
    return buf.getvalue()


def xlsx_sheet_names(raw_bytes: bytes) -> tuple[str, ...]:
    """The names of the sheets, without reading them. Empty when this is no readable workbook."""
    try:
        with zipfile.ZipFile(BytesIO(raw_bytes), "r") as zf:
            parts = [
                _read_zip_member_bounded(zf, zf.getinfo(name), MAX_XLSX_UNCOMPRESSED_BYTES)[0]
                for name in ("xl/workbook.xml", "xl/_rels/workbook.xml.rels")
            ]
        return tuple(name for name, _, _ in _parse_workbook_sheets(*parts)[0])
    except (zipfile.BadZipFile, KeyError, ExcelParseError, ET.ParseError):
        return ()


def xlsx_bytes_to_csv_text(
    raw_bytes: bytes, *, sheet_name: str | None = None
) -> ExcelConversionResult:
    """Convert raw Excel .xlsx bytes into clean UTF-8 CSV text using exact Decimal math."""
    all_sheet_names, sheets = read_xlsx_sheets(raw_bytes, sheet_name=sheet_name)
    best_name, best_rows = max(
        sheets, key=lambda one: (_score_sheet_headers(one[1]), len(one[1]))
    )  # max() keeps the first of two equal sheets
    return ExcelConversionResult(
        csv_text=_rows_to_csv_text(best_rows),
        sheet_name=best_name,
        sheet_names=all_sheet_names,
        row_count=len(best_rows),
        col_count=len(best_rows[0]) if best_rows else 0,
    )


def read_xlsx_sheets(
    raw_bytes: bytes, *, sheet_name: str | None = None
) -> tuple[tuple[str, ...], list[tuple[str, list[list[str]]]]]:
    """The names of the visible sheets, and every sheet with rows in it: (name, rows)."""
    if not raw_bytes:
        raise ExcelParseError(
            "This Excel file is empty. Export it again and upload the new file.",
            code="EMPTY_FILE",
        )
    if len(raw_bytes) > MAX_XLSX_BYTES:
        raise ExcelParseError(
            "This Excel file is larger than 15 MB. Export one month at a time as CSV and upload that.",
            code="FILE_TOO_LARGE",
        )
    if raw_bytes.startswith(_OLE2_MAGIC):
        raise ExcelParseError(
            "This looks like an older .xls Excel file or a password-protected workbook. "
            "Open it in Excel, save it as a standard .xlsx (or CSV) without a password, and upload again.",
            code="LEGACY_XLS_UNSUPPORTED",
        )
    if not raw_bytes.startswith(_ZIP_MAGIC):
        raise ExcelParseError(
            "This file is not a valid .xlsx Excel workbook. "
            "Re-save it in Excel as .xlsx or CSV and upload again.",
            code="CORRUPT_XLSX",
        )

    try:
        zf = zipfile.ZipFile(BytesIO(raw_bytes), "r")
    except zipfile.BadZipFile as exc:
        raise ExcelParseError(
            "This Excel file appears corrupted and could not be opened. Export it again and try once more.",
            code="CORRUPT_XLSX",
        ) from exc

    with zf:
        infos = {info.filename: info for info in zf.infolist()}
        if "EncryptedPackage" in infos or "EncryptionInfo" in infos:
            raise ExcelParseError(
                "This Excel file is password-protected. Remove the password in Excel and upload again.",
                code="PASSWORD_PROTECTED_XLSX",
            )
        declared_uncompressed = sum(max(0, info.file_size) for info in infos.values())
        if declared_uncompressed > MAX_XLSX_UNCOMPRESSED_BYTES:
            raise ExcelParseError(
                "This Excel file is too large when unpacked. Export only the needed sheet as CSV and try again.",
                code="ZIP_BOMB",
            )
        if "xl/workbook.xml" not in infos or "xl/_rels/workbook.xml.rels" not in infos:
            raise ExcelParseError(
                "This file is missing Excel workbook sheets. Re-save it as .xlsx or CSV and upload again.",
                code="CORRUPT_XLSX",
            )

        remaining_budget = MAX_XLSX_UNCOMPRESSED_BYTES
        try:
            wb_xml, remaining_budget = _read_zip_member_bounded(
                zf, infos["xl/workbook.xml"], remaining_budget
            )
            rels_xml, remaining_budget = _read_zip_member_bounded(
                zf, infos["xl/_rels/workbook.xml.rels"], remaining_budget
            )
            sheets, date1904 = _parse_workbook_sheets(wb_xml, rels_xml)
        except ET.ParseError as exc:
            raise ExcelParseError(
                "This Excel workbook could not be read cleanly. Re-save it as .xlsx or CSV and upload again.",
                code="CORRUPT_XLSX",
            ) from exc

        if not sheets:
            raise ExcelParseError(
                "This Excel workbook contains no readable sheets.",
                code="NO_DATA_SHEET",
            )

        shared_strings: list[str] = []
        if "xl/sharedStrings.xml" in infos:
            ss_xml, remaining_budget = _read_zip_member_bounded(
                zf, infos["xl/sharedStrings.xml"], remaining_budget
            )
            try:
                shared_strings = _parse_shared_strings(ss_xml)
            except ET.ParseError as exc:
                raise ExcelParseError(
                    "Text strings in this Excel file could not be read. Save it as CSV and upload again.",
                    code="CORRUPT_XLSX",
                ) from exc

        date_style_flags: list[bool] = []
        if "xl/styles.xml" in infos:
            styles_xml, remaining_budget = _read_zip_member_bounded(
                zf, infos["xl/styles.xml"], remaining_budget
            )
            try:
                date_style_flags = _parse_styles_date_flags(styles_xml)
            except ET.ParseError:
                date_style_flags = []

        visible_sheets = [s for s in sheets if s[2]] or list(sheets)
        all_sheet_names = tuple(name for name, _, _ in visible_sheets)

        requested = (sheet_name or "").strip()
        if requested:
            target_candidates = [s for s in sheets if s[0] == requested]
            if not target_candidates:
                raise ExcelParseError(
                    f"Sheet '{requested}' was not found in this Excel workbook.",
                    code="NO_DATA_SHEET",
                )
        else:
            target_candidates = visible_sheets

        parsed_sheets: list[tuple[str, list[list[str]]]] = []
        for s_name, s_path, _ in target_candidates:
            info = infos.get(s_path)
            if info is None:
                continue
            sheet_xml, remaining_budget = _read_zip_member_bounded(
                zf, info, remaining_budget
            )
            try:
                rows = _parse_sheet_rows(
                    sheet_xml,
                    shared_strings=shared_strings,
                    date_style_flags=date_style_flags,
                    date1904=date1904,
                )
            except ET.ParseError as exc:
                raise ExcelParseError(
                    f"Sheet '{s_name}' in this Excel file could not be read. Save it as CSV and upload again.",
                    code="CORRUPT_XLSX",
                ) from exc
            if rows:
                parsed_sheets.append((s_name, rows))

        if not parsed_sheets:
            raise ExcelParseError(
                "All sheets in this Excel file are empty. Export the sheet with data and upload again.",
                code="NO_DATA_SHEET",
            )
        return all_sheet_names, parsed_sheets


def is_xlsx_filename(filename: str) -> bool:
    return filename.strip().lower().endswith(".xlsx")


def is_legacy_xls_filename(filename: str) -> bool:
    return filename.strip().lower().endswith(".xls")


class _HtmlTableRows(HTMLParser):
    """Rows of the tables in a web page. Some banks save one with an .xls name."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.rows: list[list[str]] = []
        self._cell: list[str] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "tr" and len(self.rows) < MAX_XLSX_ROWS:
            self.rows.append([])
        elif tag in {"td", "th"} and self.rows:
            self._cell = []

    def handle_endtag(self, tag: str) -> None:
        if tag in {"td", "th"} and self._cell is not None:
            if len(self.rows[-1]) < MAX_XLSX_COLS:
                self.rows[-1].append(" ".join("".join(self._cell).split()))
            self._cell = None

    def handle_data(self, data: str) -> None:
        if self._cell is not None:
            self._cell.append(data)


def spreadsheet_bytes_to_csv(
    raw_bytes: bytes, *, sheet_name: str | None = None
) -> ExcelConversionResult:
    """Read an .xlsx or .xls upload by what is in it, not by its name.

    Several Indian banks give plain text or a web table the name .xls. Those are read as they
    are. A real old-format .xls still raises LEGACY_XLS_UNSUPPORTED.
    """
    if not raw_bytes or raw_bytes.startswith((_OLE2_MAGIC, _ZIP_MAGIC)):
        return xlsx_bytes_to_csv_text(raw_bytes, sheet_name=sheet_name)
    if len(raw_bytes) > MAX_XLSX_BYTES:
        raise ExcelParseError(
            "This file is larger than 15 MB. Export one month at a time and upload that.",
            code="FILE_TOO_LARGE",
        )
    encoding = "utf-16" if raw_bytes[:2] in {b"\xff\xfe", b"\xfe\xff"} else "utf-8-sig"
    text = raw_bytes.decode(encoding, errors="replace")
    if "\x00" in text or not any(mark in text for mark in ("\t", ",", "<t")):
        return xlsx_bytes_to_csv_text(raw_bytes, sheet_name=sheet_name)  # says it is not Excel
    if re.search(r"<(?:table|tr)\b", text[:20000], re.IGNORECASE):
        reader = _HtmlTableRows()
        reader.feed(text)
        rows = [row for row in reader.rows if any(row)]
        text = _rows_to_csv_text(rows)
    else:
        rows = [line.split("\t") for line in text.splitlines() if line.strip()]
    if not rows:
        raise ExcelParseError(
            "This file has no rows in it. Export it again and upload the new file.",
            code="NO_DATA_SHEET",
        )
    return ExcelConversionResult(
        csv_text=text,
        sheet_name="",
        sheet_names=(),
        row_count=len(rows),
        col_count=max(len(row) for row in rows),
    )


def coerce_spreadsheet_to_csv_text(
    raw_bytes: bytes, *, filename: str = ""
) -> tuple[str, Any]:
    """Decode a .csv, .xls or .xlsx upload into UTF-8 CSV text, or raise ExcelParseError."""
    lower = filename.strip().lower()
    if lower.endswith((".xls", ".xlsx")) or raw_bytes.startswith(_OLE2_MAGIC):
        converted = spreadsheet_bytes_to_csv(raw_bytes)
        return converted.csv_text, converted
    return raw_bytes.decode("utf-8-sig", errors="replace"), None
