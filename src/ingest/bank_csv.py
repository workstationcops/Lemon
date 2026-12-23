"""Deterministic Indian Bank Statement CSV parser (Top-6 Banks, exact Decimal)."""

from __future__ import annotations

import csv
import json
import re
from collections.abc import Sequence
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from io import StringIO
from src.paths import get_resource_root
from typing import Any

from src.ingest.sales_files import too_large_text
from src.schema import BankStatementRow, MAX_SAFE_MONEY

ROOT = get_resource_root()
SAMPLE_HDFC_CSV_PATH = ROOT / "datasets" / "sample_banking" / "hdfc_dec_2026_statement.csv"
SAMPLE_POD_JSON_PATH = ROOT / "datasets" / "sample_banking" / "gstp_pod_sample.json"

ZERO = Decimal("0.00")
MAX_BANK_CSV_BYTES = 5 * 1024 * 1024
ALLOWED_BANK_CSV_EXTS = frozenset({".csv"})

_DATE_FORMATS = (
    "%Y-%m-%d",
    "%d-%m-%Y",
    "%d/%m/%Y",
    "%d.%m.%Y",
    "%d-%b-%Y",
    "%d %b %Y",
    "%d/%b/%Y",
    "%d-%B-%Y",
    "%d %B %Y",
    "%d/%B/%Y",
    "%d-%B-%y",
    "%d %B %y",
    "%d/%B/%y",
    "%d/%m/%y",
    "%d-%m-%y",
    "%d.%m.%y",
    "%d-%b-%y",
    "%d %b %y",
    "%d/%b/%y",
)

_TIME_SUFFIX_RE = re.compile(
    r"\s+\d{1,2}:\d{2}(?::\d{2})?(?:\s*(?:AM|PM))?$",
    re.IGNORECASE,
)

_CURRENCY_UNIT_RE = re.compile(r"\(\s*(?:inr\.?|rs\.?|₹)\s*\)")
_CURRENCY_INLINE_RE = re.compile(r"(?:₹|(?i:inr\.?)|(?i:rs\.?))")
_MONEY_NUMBER_RE = re.compile(r"\d+(?:\.\d+)?|\.\d+")
_SEPARATOR_ROW_RE = re.compile(r"[*\-=_~]+")

_SUMMARY_MARKERS = (
    "opening balance",
    "opening bal",
    "balance b/f",
    "b/f",
    "brought forward",
    "closing balance",
    "closing bal",
    "balance c/f",
    "c/f",
    "carried forward",
)

_FOOTER_MARKERS = (
    "statement summary",
    "end of statement",
    "computer generated",
    "system generated",
    "this is a computer",
    "this is a system",
    "disclaimer",
    "legends",
    "abbreviations",
    "generated on",
    "dr count",
    "cr count",
    "total debit",
    "total credit",
    "total withdrawal",
    "total deposit",
    "transaction total",
    "grand total",
    "page ",
    "registered office",
    "please verify",
    "unless the constituent",
)


def _normalize_header(cell: str) -> str:
    s = (cell or "").replace("\u00a0", " ").lower()
    s = _CURRENCY_UNIT_RE.sub(" ", s)
    s = s.replace("₹", " ")
    s = re.sub(r"\s+", " ", s).strip()
    return s.strip(" .:*")


_TXN_ID_ALIASES = frozenset(
    _normalize_header(x)
    for x in (
        "txn id",
        "txn_id",
        "transaction id",
        "sl no",
        "sl. no",
        "s no",
        "s. no",
        "sr no",
        "serial",
        "serial no",
        "id",
        "tran id",
    )
)
_TXN_DATE_ALIASES = frozenset(
    _normalize_header(x)
    for x in (
        "txn date",
        "txn_date",
        "transaction date",
        "trans date",
        "tran date",
        "date",
        "posting date",
        "post date",
    )
)
_VALUE_DATE_ALIASES = frozenset(
    _normalize_header(x)
    for x in (
        "value date",
        "value_date",
        "value dt",
        "val date",
        "val dt",
    )
)
_NARRATION_ALIASES = frozenset(
    _normalize_header(x)
    for x in (
        "narration",
        "description",
        "particulars",
        "transaction remarks",
        "remarks",
        "details",
        "transaction details",
        "transaction particulars",
    )
)
_UTR_ALIASES = frozenset(
    _normalize_header(x)
    for x in (
        "utr",
        "utr no",
        "chq/ref no",
        "chq./ref.no.",
        "chq ref no",
        "chq / ref no",
        "chq / ref number",
        "ref no",
        "ref no./cheque no",
        "ref no/cheque no",
        "cheque/ref no",
        "cheque no",
        "cheque number",
        "chqno",
        "chq no",
        "reference",
        "reference no",
        "instrument id",
    )
)
_DEBIT_ALIASES = frozenset(
    _normalize_header(x)
    for x in (
        "debit",
        "debit amt",
        "debit amount",
        "withdrawal",
        "withdrawal amt",
        "withdrawal amount",
        "dr",
        "dr amt",
        "dr amount",
    )
)
_CREDIT_ALIASES = frozenset(
    _normalize_header(x)
    for x in (
        "credit",
        "credit amt",
        "credit amount",
        "deposit",
        "deposit amt",
        "deposit amount",
        "cr",
        "cr amt",
        "cr amount",
    )
)
_AMOUNT_ALIASES = frozenset(
    _normalize_header(x)
    for x in (
        "amount",
        "txn amount",
        "transaction amount",
        "amt",
    )
)
_BALANCE_ALIASES = frozenset(
    _normalize_header(x)
    for x in (
        "balance",
        "closing balance",
        "running balance",
        "available balance",
        "bal",
        "closing bal",
    )
)
_DRCR_INDICATOR_ALIASES = frozenset(
    _normalize_header(x)
    for x in (
        "dr/cr",
        "cr/dr",
        "dr|cr",
        "cr|dr",
        "dr / cr",
        "cr / dr",
        "dr cr",
        "cr dr",
        "drcr",
        "crdr",
        "type",
        "txn type",
        "transaction type",
        "indicator",
    )
)


def _is_drcr_indicator(key: str) -> bool:
    if key in _DRCR_INDICATOR_ALIASES:
        return True
    compact = key.replace(" ", "").replace("|", "/")
    return compact in {"dr/cr", "cr/dr", "drcr", "crdr"}


def _parse_bank_date(raw: str) -> date | None:
    cleaned = re.sub(r"\s+", " ", (raw or "").strip())
    if not cleaned:
        return None
    cleaned = _TIME_SUFFIX_RE.sub("", cleaned).strip()
    if not cleaned:
        return None
    for fmt in _DATE_FORMATS:
        try:
            dt = datetime.strptime(cleaned, fmt).date()
        except ValueError:
            continue
        if date(2017, 7, 1) <= dt <= date(2100, 12, 31):
            return dt
    return None


_TOO_LARGE = "TOO_LARGE"


def _bad_cell(problem: str, raw: str, tag: str | None, header: list[str], index: int) -> str:
    if tag == _TOO_LARGE:
        # The row loop adds the full stop.
        return too_large_text(raw, header[index].strip()).removesuffix(".")
    return f"{problem} '{raw}'"


def _parse_money_cell(raw: str) -> tuple[Decimal | None, str | None, bool, bool]:
    """Return (value, inline_dr_cr_tag, ok, explicit_negative)."""
    cleaned = (raw or "").replace("\u00a0", " ").strip()
    if not cleaned or cleaned.upper() in {"-", "--", "NA", "N/A", "NIL"}:
        return ZERO, None, True, False

    s = _CURRENCY_INLINE_RE.sub("", cleaned)
    s = s.replace(",", "")
    compact = re.sub(r"\s+", "", s).upper()
    if not compact:
        return ZERO, None, True, False

    tag: str | None = None
    prefix = re.match(r"^(DR|CR)(?=[0-9+\-.(])", compact)
    if prefix:
        tag = prefix.group(1)
        compact = compact[prefix.end() :]

    suffix = re.search(r"(?:\((DR|CR)\)|(DR|CR))$", compact)
    if suffix:
        suffix_tag = suffix.group(1) or suffix.group(2)
        if tag is not None and tag != suffix_tag:
            return None, None, False, False
        tag = suffix_tag
        compact = compact[: suffix.start()]

    explicit_neg = False
    if compact.startswith("(") and compact.endswith(")"):
        explicit_neg = True
        compact = compact[1:-1]
    if compact.startswith("-"):
        if explicit_neg:
            return None, None, False, False
        explicit_neg = True
        compact = compact[1:]
    elif compact.startswith("+"):
        compact = compact[1:]

    try:  # Also catches forms such as 1e400, which are not accepted as numbers at all.
        probe = Decimal(compact)
    except InvalidOperation:
        probe = ZERO
    if probe.is_finite() and probe.copy_abs() >= MAX_SAFE_MONEY:
        return None, _TOO_LARGE, False, False

    if not compact or not _MONEY_NUMBER_RE.fullmatch(compact):
        return None, None, False, False
    try:
        magnitude = Decimal(compact)
    except InvalidOperation:
        return None, None, False, False
    if not magnitude.is_finite():
        return None, None, False, False

    value = -magnitude if explicit_neg else magnitude
    if value == ZERO:
        value = ZERO
        explicit_neg = False
    return value, tag, True, explicit_neg


def _parse_direction(raw: str) -> tuple[str | None, bool]:
    cleaned = (raw or "").strip().upper().rstrip(".")
    if not cleaned or cleaned in {"-", "--"}:
        return None, True
    if cleaned in {"DR", "D", "DEBIT", "WD", "WITHDRAWAL"}:
        return "DR", True
    if cleaned in {"CR", "C", "CREDIT", "DEP", "DEPOSIT"}:
        return "CR", True
    return None, False


def _parse_header_row(row: list[str]) -> dict[str, Any] | None:
    txn_id_idx: int | None = None
    txn_date_idx: int | None = None
    value_date_idx: int | None = None
    narration_idx: int | None = None
    utr_idx: int | None = None
    debit_idx: int | None = None
    credit_idx: int | None = None
    amount_idx: int | None = None
    balance_idx: int | None = None
    drcr_indices: list[int] = []
    normalized_keys: list[str] = []

    for idx, cell in enumerate(row):
        key = _normalize_header(cell)
        normalized_keys.append(key)
        if not key:
            continue
        if _is_drcr_indicator(key):
            drcr_indices.append(idx)
            continue
        if txn_id_idx is None and key in _TXN_ID_ALIASES:
            txn_id_idx = idx
        elif txn_date_idx is None and key in _TXN_DATE_ALIASES:
            txn_date_idx = idx
        elif value_date_idx is None and key in _VALUE_DATE_ALIASES:
            value_date_idx = idx
        elif narration_idx is None and key in _NARRATION_ALIASES:
            narration_idx = idx
        elif utr_idx is None and key in _UTR_ALIASES:
            utr_idx = idx
        elif debit_idx is None and key in _DEBIT_ALIASES:
            debit_idx = idx
        elif credit_idx is None and key in _CREDIT_ALIASES:
            credit_idx = idx
        elif amount_idx is None and key in _AMOUNT_ALIASES:
            amount_idx = idx
        elif balance_idx is None and key in _BALANCE_ALIASES:
            balance_idx = idx

    if txn_date_idx is None and value_date_idx is None:
        return None
    if not ((debit_idx is not None and credit_idx is not None) or amount_idx is not None):
        return None
    if narration_idx is None and balance_idx is None and utr_idx is None:
        return None

    balance_drcr_idx: int | None = None
    if balance_idx is not None and (balance_idx + 1) in drcr_indices:
        balance_drcr_idx = balance_idx + 1

    amount_drcr_idx: int | None = None
    if amount_idx is not None:
        candidates = [i for i in drcr_indices if i != balance_drcr_idx]
        if candidates:
            amount_drcr_idx = min(candidates, key=lambda i: abs(i - amount_idx))

    return {
        "txn_id_idx": txn_id_idx,
        "txn_date_idx": txn_date_idx,
        "value_date_idx": value_date_idx,
        "narration_idx": narration_idx,
        "utr_idx": utr_idx,
        "debit_idx": debit_idx,
        "credit_idx": credit_idx,
        "amount_idx": amount_idx,
        "balance_idx": balance_idx,
        "amount_drcr_idx": amount_drcr_idx,
        "balance_drcr_idx": balance_drcr_idx,
        "normalized_keys": normalized_keys,
    }


def _collect_preview_rows(cleaned: str, delimiter: str, limit: int = 60) -> list[list[str]]:
    rows: list[list[str]] = []
    try:
        reader = csv.reader(StringIO(cleaned), delimiter=delimiter)
        for row in reader:
            rows.append(row)
            if len(rows) >= limit:
                break
    except csv.Error:
        return []
    return rows


def _find_header_in_preview(
    rows: list[list[str]],
) -> tuple[int, dict[str, Any]] | None:
    for idx, row in enumerate(rows):
        info = _parse_header_row(row)
        if info is not None:
            return idx, info
    return None


def _choose_delimiter(cleaned: str) -> str:
    tab_rows = _collect_preview_rows(cleaned, "\t")
    if _find_header_in_preview(tab_rows) is not None:
        comma_rows = _collect_preview_rows(cleaned, ",")
        if _find_header_in_preview(comma_rows) is None:
            return "\t"
    return ","


def detect_bank_csv_format(csv_text: str) -> str:
    """Detect Top-6 Indian bank CSV format from preamble text and header aliases."""
    cleaned = (csv_text or "").lstrip("\ufeff").replace("\u00a0", " ").strip()
    if not cleaned:
        return "unknown"
    delimiter = _choose_delimiter(cleaned)
    preview = _collect_preview_rows(cleaned, delimiter)
    found = _find_header_in_preview(preview)
    if found is None:
        return "unknown"
    header_idx, info = found
    preamble_text = " ".join(" ".join(row) for row in preview[: header_idx + 1]).lower()
    if "hdfc" in preamble_text:
        return "hdfc"
    if "icici" in preamble_text:
        return "icici"
    if "state bank of india" in preamble_text or re.search(r"\bsbi\b", preamble_text):
        return "sbi"
    if "axis" in preamble_text:
        return "axis"
    if "kotak" in preamble_text:
        return "kotak"
    if "idfc" in preamble_text:
        return "idfc_first"

    keys = {k for k in info["normalized_keys"] if k}
    drcr_count = sum(
        1 for k in info["normalized_keys"] if k and _is_drcr_indicator(k)
    )
    if "tran date" in keys and ("particulars" in keys or "chqno" in keys):
        return "axis"
    if "chq./ref.no" in keys and "value dt" in keys:
        return "hdfc"
    if drcr_count >= 2:
        return "kotak"
    if "withdrawal amount" in keys and "deposit amount" in keys:
        return "icici"
    if "transaction amount" in keys and ("cr/dr" in keys or "dr/cr" in keys):
        return "icici"
    if ("post date" in keys) or (
        "txn date" in keys and "value date" in keys and "description" in keys
    ):
        return "sbi"
    if "transaction date" in keys and "value date" in keys:
        return "idfc_first"
    return "generic"


def _cell(row: list[str], idx: int | None) -> str:
    if idx is None or idx >= len(row):
        return ""
    return (row[idx] or "").strip()


def _is_separator_row(row: list[str]) -> bool:
    non_empty = [c.strip() for c in row if c and c.strip()]
    if not non_empty:
        return False
    return all(_SEPARATOR_ROW_RE.fullmatch(c) is not None for c in non_empty)


def _is_empty_row(row: list[str]) -> bool:
    return not any((c or "").strip() for c in row)


def _row_text(row: list[str]) -> str:
    return " ".join(c.strip().lower() for c in row if c and c.strip())


_TOTAL_LABELS = frozenset(
    {
        "total",
        "totals",
        "sub total",
        "subtotal",
        "grand total",
        "transaction total",
        "total debit",
        "total debits",
        "total credit",
        "total credits",
        "total withdrawal",
        "total withdrawals",
        "total deposit",
        "total deposits",
    }
)
_EXACT_TOTAL_SUMMARY_LABELS = frozenset(
    {"total", "totals", "transaction total", "grand total", "sub total", "subtotal"}
)


def _normalize_label(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip().lower())


def _is_total_label(text: str) -> bool:
    normalized = _normalize_label(text)
    if not normalized:
        return False
    if normalized in _TOTAL_LABELS:
        return True
    return bool(re.match(r"^total(?:\s*:|\s*-\s*)", normalized))


def _is_exact_total_summary_row(narration: str, first_non_empty: str) -> bool:
    return (
        _normalize_label(narration) in _EXACT_TOTAL_SUMMARY_LABELS
        or _normalize_label(first_non_empty) in _EXACT_TOTAL_SUMMARY_LABELS
    )


def _is_summary_row_text(row: list[str]) -> bool:
    joined = _row_text(row)
    for marker in _SUMMARY_MARKERS:
        if marker in {"b/f", "c/f"}:
            if re.search(rf"\b{re.escape(marker)}\b", joined):
                return True
        elif marker in joined:
            return True
    return False


def _is_footer_row(row: list[str], narration: str, first_non_empty: str) -> bool:
    joined = _row_text(row)
    if any(marker in joined for marker in _FOOTER_MARKERS):
        return True
    if re.search(r"\bpage\s+\d", joined):
        return True
    if _is_total_label(narration):
        return True
    if _is_total_label(first_non_empty):
        return True
    return False


def _balance_follows(previous: BankStatementRow, current: BankStatementRow) -> bool:
    if previous.balance is None or current.balance is None:
        return False
    return previous.balance + current.credit - current.debit == current.balance


def _count_following_balance_pairs(rows: Sequence[BankStatementRow]) -> int:
    return sum(
        1
        for previous, current in zip(rows, rows[1:], strict=False)
        if _balance_follows(previous, current)
    )


def order_bank_rows_oldest_first(
    rows: Sequence[BankStatementRow],
) -> list[BankStatementRow]:
    """Order parsed statement rows oldest-first from balance continuity or dates."""
    ordered = list(rows)
    if len(ordered) < 2:
        return ordered
    forward_count = _count_following_balance_pairs(ordered)
    reverse_count = _count_following_balance_pairs(list(reversed(ordered)))
    if reverse_count > forward_count:
        ordered.reverse()
    elif forward_count == 0 and reverse_count == 0:
        if ordered[0].txn_date > ordered[-1].txn_date:
            ordered.reverse()
    return ordered


def parse_bank_statement_csv(csv_text: str) -> tuple[list[BankStatementRow], list[str]]:
    """Parse Top-6 Indian bank statements with preamble/footer auto-detection."""
    cleaned = (csv_text or "").lstrip("\ufeff").replace("\u00a0", " ").strip()
    if not cleaned:
        return [], ["Bank statement CSV is empty."]
    if len(cleaned.encode("utf-8", errors="replace")) > MAX_BANK_CSV_BYTES:
        return [], ["Bank statement CSV exceeds 5 MB maximum upload size."]

    delimiter = _choose_delimiter(cleaned)
    no_header_error = (
        "Could not detect a valid bank statement header row "
        "(expected Date, Narration/Particulars, and Debit/Credit or Amount columns)."
    )

    try:
        reader = csv.reader(StringIO(cleaned), delimiter=delimiter)
        header_info: dict[str, Any] | None = None
        header_cells: list[str] = []
        for row_number, row in enumerate(reader):
            if row_number >= 60:
                break
            info = _parse_header_row(row)
            if info is not None:
                header_info = info
                header_cells = row
                break
        if header_info is None:
            return [], [no_header_error]

        rows: list[BankStatementRow] = []
        errors: list[str] = []
        txn_seq = 0

        txn_id_idx = header_info["txn_id_idx"]
        txn_date_idx = header_info["txn_date_idx"]
        value_date_idx = header_info["value_date_idx"]
        narration_idx = header_info["narration_idx"]
        utr_idx = header_info["utr_idx"]
        debit_idx = header_info["debit_idx"]
        credit_idx = header_info["credit_idx"]
        amount_idx = header_info["amount_idx"]
        balance_idx = header_info["balance_idx"]
        amount_drcr_idx = header_info["amount_drcr_idx"]
        balance_drcr_idx = header_info["balance_drcr_idx"]

        for row in reader:
            if _is_empty_row(row) or _is_separator_row(row):
                continue

            first_non_empty = next((c.strip() for c in row if c and c.strip()), "")
            date_raw = _cell(row, txn_date_idx)
            if not date_raw:
                date_raw = _cell(row, value_date_idx)
            narration = _cell(row, narration_idx)
            dt = _parse_bank_date(date_raw)

            if _is_exact_total_summary_row(narration, first_non_empty):
                break
            if dt is None and _is_footer_row(row, narration, first_non_empty):
                break

            row_errors: list[str] = []
            debit_val = ZERO
            credit_val = ZERO
            bal_val: Decimal | None = None

            if debit_idx is not None and credit_idx is not None:
                debit_raw = _cell(row, debit_idx)
                credit_raw = _cell(row, credit_idx)
                d_val, d_tag, d_ok, _ = _parse_money_cell(debit_raw)
                if not d_ok or d_val is None or d_tag == "CR" or d_val < ZERO:
                    row_errors.append(
                        _bad_cell(
                            "invalid Debit amount", debit_raw, d_tag, header_cells, debit_idx
                        )
                    )
                else:
                    debit_val = d_val

                c_val, c_tag, c_ok, _ = _parse_money_cell(credit_raw)
                if not c_ok or c_val is None or c_tag == "DR" or c_val < ZERO:
                    row_errors.append(
                        _bad_cell(
                            "invalid Credit amount", credit_raw, c_tag, header_cells, credit_idx
                        )
                    )
                else:
                    credit_val = c_val
            elif amount_idx is not None:
                amount_raw = _cell(row, amount_idx)
                a_val, a_tag, a_ok, _ = _parse_money_cell(amount_raw)
                if not a_ok or a_val is None:
                    row_errors.append(
                        _bad_cell("invalid Amount", amount_raw, a_tag, header_cells, amount_idx)
                    )
                else:
                    ind_dir: str | None = None
                    ind_ok = True
                    if amount_drcr_idx is not None:
                        indicator_raw = _cell(row, amount_drcr_idx)
                        ind_dir, ind_ok = _parse_direction(indicator_raw)
                        if not ind_ok:
                            row_errors.append(
                                f"invalid Dr/Cr direction '{indicator_raw}' for Amount '{amount_raw}'"
                            )
                    if a_tag is not None and ind_dir is not None and a_tag != ind_dir:
                        row_errors.append(
                            f"conflicting Dr/Cr direction for Amount '{amount_raw}'"
                        )
                    direction = ind_dir or a_tag
                    if not row_errors:
                        if direction == "DR":
                            if a_val < ZERO:
                                row_errors.append(f"negative Amount '{amount_raw}' with DR tag")
                            else:
                                debit_val = a_val
                        elif direction == "CR":
                            if a_val < ZERO:
                                row_errors.append(f"negative Amount '{amount_raw}' with CR tag")
                            else:
                                credit_val = a_val
                        elif amount_drcr_idx is not None:
                            if a_val != ZERO:
                                row_errors.append(
                                    f"missing Dr/Cr direction for Amount '{amount_raw}'"
                                )
                        elif a_val < ZERO:
                            debit_val = abs(a_val)
                        else:
                            credit_val = a_val
            else:
                row_errors.append("header has neither Debit/Credit nor Amount columns")

            if not row_errors and balance_idx is not None:
                balance_raw = _cell(row, balance_idx)
                if balance_raw:
                    b_val, b_tag, b_ok, b_neg = _parse_money_cell(balance_raw)
                    if not b_ok or b_val is None:
                        row_errors.append(
                            _bad_cell(
                                "invalid Balance amount",
                                balance_raw,
                                b_tag,
                                header_cells,
                                balance_idx,
                            )
                        )
                    else:
                        ind_dir = None
                        if balance_drcr_idx is not None:
                            balance_indicator = _cell(row, balance_drcr_idx)
                            ind_dir, ind_ok = _parse_direction(balance_indicator)
                            if not ind_ok:
                                row_errors.append(
                                    f"invalid Dr/Cr direction '{balance_indicator}' for Balance '{balance_raw}'"
                                )
                        if not row_errors and b_tag is not None and ind_dir is not None and b_tag != ind_dir:
                            row_errors.append(
                                f"conflicting Dr/Cr direction for Balance '{balance_raw}'"
                            )
                        if not row_errors:
                            drcr = ind_dir or b_tag
                            if drcr == "DR":
                                bal_val = -abs(b_val)
                            elif drcr == "CR":
                                if b_neg:
                                    row_errors.append(
                                        f"contradictory negative Balance '{balance_raw}' with CR tag"
                                    )
                                else:
                                    bal_val = abs(b_val)
                            else:
                                bal_val = b_val

            if row_errors:
                txn_seq += 1
                txn_id_raw = _cell(row, txn_id_idx)
                txn_id = txn_id_raw or f"ROW-{txn_seq:03d}"
                for msg in row_errors:
                    errors.append(f"Row {txn_seq} ({txn_id}): {msg}.")
                continue

            if debit_val == ZERO and credit_val == ZERO and _is_summary_row_text(row):
                continue

            txn_seq += 1
            txn_id_raw = _cell(row, txn_id_idx)
            txn_id = txn_id_raw or f"ROW-{txn_seq:03d}"

            if dt is None:
                errors.append(
                    f"Row {txn_seq} ({txn_id}): invalid or missing transaction date '{date_raw}'."
                )
                continue

            utr = _cell(row, utr_idx)
            rows.append(
                BankStatementRow(
                    txn_id=txn_id,
                    txn_date=dt,
                    narration=narration,
                    utr=utr,
                    debit=debit_val,
                    credit=credit_val,
                    balance=bal_val,
                )
            )
    except csv.Error as exc:
        return [], [f"Bank statement CSV could not be parsed: {str(exc)[:180]}"]

    if not rows and not errors:
        errors.append("Bank statement CSV contained zero transaction rows.")
    return order_bank_rows_oldest_first(rows), errors


def infer_opening_balance(rows: Sequence[BankStatementRow]) -> Decimal | None:
    """Infer the statement opening balance from the first row carrying a running balance."""
    for row in rows:
        if row.balance is None:
            continue
        opening = row.balance - row.credit + row.debit
        if not opening.is_finite():
            return None
        return opening.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return None


def load_sample_bank_bundle() -> dict[str, Any]:
    """Load the Dec 2026 HDFC sample CSV + expected flows + 2-GSTP Pod config cleanly."""
    csv_text = SAMPLE_HDFC_CSV_PATH.read_text(encoding="utf-8")
    pod_data = json.loads(
        SAMPLE_POD_JSON_PATH.read_text(encoding="utf-8"),
        parse_float=str,
        parse_int=str,
    )
    return {
        "brand_name": "Lemon Apparel Studio Pvt. Ltd.",
        "bank_meta": pod_data["bank_meta"],
        "statement_csv": csv_text,
        "expected_flows": pod_data["expected_flows"],
        "pod_default": pod_data["pod_default"],
    }
