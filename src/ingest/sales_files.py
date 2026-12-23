"""Strict CSV file validation with plain-English founder errors."""

from __future__ import annotations

import csv
from collections.abc import Iterable, Mapping
from io import StringIO

_DELIMITERS = (",", ";", "\t")


class SalesFileError(ValueError):
    """A sales file that Lemon cannot use.

    ``str(exc)`` is a plain-English sentence for the founder.
    """

    def __init__(
        self,
        message: str,
        *,
        code: str,
        row: int | None = None,
        column: str = "",
    ) -> None:
        super().__init__(message)
        self.code = code
        self.row = row
        self.column = column


class AmountTooLargeError(ValueError):
    """An amount or quantity no business has; the arithmetic cannot hold it either."""

    def __init__(self, value: str) -> None:
        super().__init__(f"Amount is too large: {value!r}")
        self.value = value


def too_large_text(value: str, column: str) -> str:
    return f"'{value}' in the column '{column}' is too large. Fix it or export the file again."


def _header_cells(line: str, delimiter: str) -> list[str]:
    try:
        return next(csv.reader([line], delimiter=delimiter))
    except StopIteration:  # pragma: no cover - csv.reader always yields a list
        return []


def _known_header_count(cells: Iterable[str], known_lower: set[str]) -> int:
    return len(
        {cell.strip().lower() for cell in cells if cell.strip().lower() in known_lower}
    )


def canonical_lookup(known_columns: frozenset[str]) -> dict[str, str]:
    """Map trimmed lowercase header spellings to their canonical known-column name."""
    lookup: dict[str, str] = {}
    for column in sorted(known_columns):
        lookup.setdefault(column.strip().lower(), column)
    return lookup


def canonicalize_row(
    row: Mapping[str | None, str | None],
    canonical_by_lower: Mapping[str, str],
) -> dict[str, str]:
    """Trim keys and restore canonical known-column spellings for lenient CSV readers."""
    result: dict[str, str] = {}
    for key, value in row.items():
        if not isinstance(key, str):
            continue
        name = key.strip()
        canonical = canonical_by_lower.get(name.lower(), name)
        if canonical not in result:
            result[canonical] = value if value is not None else ""
    return result


def read_csv_rows(
    csv_text: str,
    *,
    file_label: str,
    known_columns: frozenset[str],
    required: tuple[tuple[str, ...], ...],
    min_known: int = 3,
) -> list[tuple[int, dict[str, str]]]:
    """Read and validate a sales CSV, returning (physical_line_number, row) pairs."""
    text = csv_text.removeprefix("\ufeff")
    if not text.strip():
        raise SalesFileError(
            f"The {file_label} is empty. Export it again and upload the new file.",
            code="EMPTY_FILE",
        )
    if text.startswith("PK\x03\x04") or "\x00" in text:
        raise SalesFileError(
            "This looks like an Excel or zip file, not a CSV. In Shopify choose "
            "'Plain CSV file' (or save the sheet as CSV) and upload that.",
            code="NOT_A_CSV",
        )

    known_lower = {column.strip().lower() for column in known_columns}
    first_line = text.splitlines()[0] if text.splitlines() else ""
    delimiter = _DELIMITERS[0]
    best_count = -1
    for candidate in _DELIMITERS:
        count = _known_header_count(_header_cells(first_line, candidate), known_lower)
        if count > best_count:
            best_count = count
            delimiter = candidate

    canonical_by_lower = canonical_lookup(known_columns)

    reader = csv.reader(StringIO(text), delimiter=delimiter)
    header_row = next(reader, [])
    columns: list[tuple[str, int]] = []
    seen_names: set[str] = set()
    for cell_index, cell in enumerate(header_row):
        raw_name = cell.strip()
        if not raw_name:
            continue
        canonical = canonical_by_lower.get(raw_name.lower(), raw_name)
        if canonical in seen_names:
            continue
        seen_names.add(canonical)
        columns.append((canonical, cell_index))

    known_set = {name for name in known_columns}
    matched_known = {name for name, _ in columns if name in known_set}
    if len(matched_known) < min_known:
        raise SalesFileError(
            f"This does not look like a {file_label}. Check that you picked the right file.",
            code="WRONG_FILE",
        )

    missing_groups = [
        group
        for group in required
        if group and not any(alternative in matched_known for alternative in group)
    ]
    if missing_groups:
        missing_names = ", ".join(f"'{group[0]}'" for group in missing_groups)
        raise SalesFileError(
            f"The {file_label} has no {missing_names} column. "
            "Export it again with all columns.",
            code="MISSING_COLUMNS",
        )

    rows: list[tuple[int, dict[str, str]]] = []
    for cells in reader:
        line_number = reader.line_num
        if not any(cell.strip() for cell in cells):
            continue
        row: dict[str, str] = {
            name: (cells[index] if index < len(cells) else "")
            for name, index in columns
        }
        rows.append((line_number, row))
    return rows


def first_present_with_key(
    row: Mapping[str, str | None],
    *keys: str,
) -> tuple[str, str]:
    """Return (actual_column_key, stripped_value) for the first non-blank alias."""
    for key in keys:
        value = row.get(key)
        if value is not None and value.strip():
            return key, value.strip()
    return "", ""
