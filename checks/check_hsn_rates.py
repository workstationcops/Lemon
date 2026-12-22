"""Audit the local HSN/GST catalog against the official GST rate reference file."""

from __future__ import annotations

import json
import sys
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CATALOG_PATH = ROOT / "datasets" / "hsn_master_d2c.json"
REFERENCE_PATH = ROOT / "datasets" / "gst_rate_reference.json"
RATE_FIELDS = ("flat_rate", "low_rate", "high_rate", "threshold_pretax")
MAX_REFERENCE_AGE_DAYS = 100


def _decimal_or_none(value: object) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    if not parsed.is_finite():
        return None
    return parsed


def _rate_mismatch_problems(
    code: str,
    expected: dict[str, object],
    actual: dict[str, object],
    label: str,
) -> list[str]:
    problems: list[str] = []
    if str(expected.get("rate_rule", "")).strip() != str(
        actual.get("rate_rule", "")
    ).strip():
        problems.append(
            f"{code}: {label} rate_rule is "
            f"'{expected.get('rate_rule', '')}', expected '{actual.get('rate_rule', '')}'."
        )
    for field in RATE_FIELDS:
        expected_val = _decimal_or_none(expected.get(field))
        actual_val = _decimal_or_none(actual.get(field))
        if expected_val is None or actual_val is None or expected_val != actual_val:
            problems.append(
                f"{code}: {label} {field} is "
                f"{expected.get(field)!r}, expected {actual.get(field)!r}."
            )
    return problems


def check_hsn_rates(
    catalog_path: Path = CATALOG_PATH,
    reference_path: Path = REFERENCE_PATH,
    today: date | None = None,
) -> tuple[list[str], str | None]:
    """Compare every catalog entry against the official rate reference."""
    problems: list[str] = []
    try:
        catalog = json.loads(Path(catalog_path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return [f"Could not read HSN catalog {catalog_path}: {exc}"], None
    try:
        reference = json.loads(Path(reference_path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return [f"Could not read rate reference {reference_path}: {exc}"], None

    catalog_entries = catalog.get("entries", []) if isinstance(catalog, dict) else []
    reference_entries = reference.get("entries", []) if isinstance(reference, dict) else []
    if not isinstance(catalog_entries, list) or not isinstance(reference_entries, list):
        return ["HSN catalog and rate reference must both contain an 'entries' list."], None

    catalog_by_code: dict[str, dict[str, object]] = {}
    for entry in catalog_entries:
        if isinstance(entry, dict) and str(entry.get("code", "")).strip():
            catalog_by_code[str(entry["code"]).strip()] = entry
    reference_by_code: dict[str, dict[str, object]] = {}
    for entry in reference_entries:
        if isinstance(entry, dict) and str(entry.get("code", "")).strip():
            code = str(entry["code"]).strip()
            if code in reference_by_code:
                problems.append(f"{code}: duplicate entry in official rate reference.")
            reference_by_code[code] = entry

    for code in sorted(set(catalog_by_code) - set(reference_by_code)):
        problems.append(f"{code}: catalog entry is missing from the official rate reference.")
    for code in sorted(set(reference_by_code) - set(catalog_by_code)):
        problems.append(f"{code}: official rate reference entry is not in the catalog.")

    for code in sorted(set(catalog_by_code) & set(reference_by_code)):
        catalog_entry = catalog_by_code[code]
        reference_entry = reference_by_code[code]
        problems.extend(
            _rate_mismatch_problems(code, catalog_entry, reference_entry, "catalog")
        )
        schedules = catalog_entry.get("rate_schedules", [])
        if isinstance(schedules, list) and schedules:
            latest = max(
                (s for s in schedules if isinstance(s, dict)),
                key=lambda s: str(s.get("effective_from", "")),
                default=None,
            )
            if latest is not None:
                problems.extend(
                    _rate_mismatch_problems(
                        code, latest, catalog_entry, "latest rate_schedules"
                    )
                )

    reminder: str | None = None
    checked_raw = reference.get("checked_on") if isinstance(reference, dict) else None
    try:
        checked_on = date.fromisoformat(str(checked_raw))
    except ValueError:
        problems.append(
            "Official rate reference is missing a valid ISO checked_on date."
        )
        return problems, None
    age_days = ((today or date.today()) - checked_on).days
    if age_days > MAX_REFERENCE_AGE_DAYS:
        reminder = (
            f"The official GST HSN rate reference was last checked {age_days} days ago "
            f"on {checked_on.isoformat()}; please re-verify it against the latest GST rate chart."
        )
    return problems, reminder


def main() -> int:
    problems, reminder = check_hsn_rates(CATALOG_PATH, REFERENCE_PATH)
    if reminder:
        print(reminder)
    if problems:
        print("Official GST HSN rate reference check FAILED:")
        for problem in problems:
            print(f"  - {problem}")
        return 1
    print("Official GST HSN rate reference check PASSED.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
