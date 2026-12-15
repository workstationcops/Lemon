"""Deterministic Indian Bank Statement CSV parser (Top-8 Banks, exact Decimal)."""

from __future__ import annotations

import csv
import json
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from io import StringIO
from pathlib import Path
from typing import Any

from src.schema import BankStatementRow, MAX_SAFE_MONEY

ROOT = Path(__file__).resolve().parents[2]
SAMPLE_HDFC_CSV_PATH = ROOT / "datasets" / "sample_banking" / "hdfc_dec_2026_statement.csv"
SAMPLE_POD_JSON_PATH = ROOT / "datasets" / "sample_banking" / "gstp_pod_sample.json"

ZERO = Decimal("0.00")
MAX_BANK_CSV_BYTES = 5 * 1024 * 1024
ALLOWED_BANK_CSV_EXTS = frozenset({".csv"})

_DATE_FORMATS = (
    "%Y-%m-%d",
    "%d-%m-%Y",
    "%d/%m/%Y",
    "%d-%b-%Y",
    "%d/%m/%y",
)


def _first_present(row: dict[str, str | None], *keys: str) -> str:
    lowered = {
        str(k).strip().lower(): (v.strip() if v is not None else "")
        for k, v in row.items()
        if k is not None
    }
    for key in keys:
        val = lowered.get(key.strip().lower(), "")
        if val:
            return val
    return ""


def _parse_bank_date(raw: str) -> date | None:
    cleaned = raw.strip()
    if not cleaned:
        return None
    for fmt in _DATE_FORMATS:
        try:
            dt = datetime.strptime(cleaned, fmt).date()
            if date(2017, 7, 1) <= dt <= date(2100, 12, 31):
                return dt
        except ValueError:
            continue
    return None


def _parse_money_cell(raw: str) -> tuple[Decimal | None, bool]:
    cleaned = raw.strip()
    if not cleaned or cleaned in {"-", "--", "NA", "N/A"}:
        return ZERO, True
    cleaned = (
        cleaned.replace("₹", "")
        .replace("Rs.", "")
        .replace("Rs", "")
        .replace("INR", "")
        .replace(",", "")
        .strip()
    )
    try:
        val = Decimal(cleaned)
    except InvalidOperation:
        return None, False
    if not val.is_finite() or abs(val) > MAX_SAFE_MONEY:
        return None, False
    return val, True


def parse_bank_statement_csv(csv_text: str) -> tuple[list[BankStatementRow], list[str]]:
    """Parse Top-8 Indian bank statement CSV aliases cleanly using exact Decimal strings."""
    cleaned = (csv_text or "").lstrip("\ufeff").strip()
    if not cleaned:
        return [], ["Bank statement CSV is empty."]
    if len(cleaned.encode("utf-8", errors="replace")) > MAX_BANK_CSV_BYTES:
        return [], ["Bank statement CSV exceeds 5 MB maximum upload size."]

    reader = csv.DictReader(StringIO(cleaned))
    if not reader.fieldnames:
        return [], ["Bank statement CSV header row is missing."]

    rows: list[BankStatementRow] = []
    errors: list[str] = []

    for idx, raw in enumerate(reader, start=1):
        # Skip blank trailing rows
        if all((v is None or not str(v).strip()) for v in raw.values()):
            continue

        txn_id = _first_present(raw, "txn id", "txn_id", "sl no", "serial", "id") or f"ROW-{idx:03d}"
        date_raw = _first_present(raw, "txn date", "txn_date", "date", "value date", "value_date")
        dt = _parse_bank_date(date_raw)
        if dt is None:
            errors.append(f"Row {idx} ({txn_id}): invalid or missing transaction date '{date_raw}'.")
            continue

        narration = _first_present(
            raw, "narration", "description", "particulars", "remarks", "details"
        )
        utr = _first_present(
            raw, "utr", "chq/ref no", "ref no", "reference", "cheque no", "utr no"
        )
        debit_raw = _first_present(raw, "debit", "withdrawal", "withdrawal amt", "dr")
        credit_raw = _first_present(raw, "credit", "deposit", "deposit amt", "cr")
        bal_raw = _first_present(raw, "balance", "closing balance", "running balance")

        debit_val, d_ok = _parse_money_cell(debit_raw)
        credit_val, c_ok = _parse_money_cell(credit_raw)
        if not d_ok or debit_val is None:
            errors.append(f"Row {idx} ({txn_id}): invalid Debit amount '{debit_raw}'.")
            continue
        if not c_ok or credit_val is None:
            errors.append(f"Row {idx} ({txn_id}): invalid Credit amount '{credit_raw}'.")
            continue

        bal_val: Decimal | None = None
        if bal_raw:
            parsed_bal, b_ok = _parse_money_cell(bal_raw)
            if not b_ok or parsed_bal is None:
                errors.append(f"Row {idx} ({txn_id}): invalid Balance amount '{bal_raw}'.")
                continue
            bal_val = parsed_bal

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

    if not rows and not errors:
        errors.append("Bank statement CSV contained zero transaction rows.")
    return rows, errors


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
