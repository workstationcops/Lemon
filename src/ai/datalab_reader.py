"""Reads the fields of a bill from a scan, photo or PDF with Datalab's structured extraction.

The reader only copies what is printed. It decides nothing: `bill_extractor` checks every reading
against the page and asks for the dearer mode only when the cheap one did not hold up.
API: https://docs.datalab.to/api-reference/extract-structured-data
"""

from __future__ import annotations

import json
import logging
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

import httpx

from src.ai import guard

logger = logging.getLogger(__name__)

EXTRACT_URL = "https://www.datalab.to/api/v1/extract"
RESULT_URL = "https://www.datalab.to/api/v1/results"
KEY_CHECK_URL = "https://www.datalab.to/api/v1/user_health"
FAST = "fast"
BALANCED = "balanced"
# https://www.datalab.to/pricing: $2 and $7.50 for 1,000 pages, reading the page included.
USD_PER_PAGE = {FAST: Decimal("0.002"), BALANCED: Decimal("0.0075")}
READABLE_MIMES = frozenset({"application/pdf", "image/jpeg", "image/png", "image/webp"})
MAX_PAGES = 10
POLL_EVERY_S = 2.0
MAX_POLLS = 60

_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9_-]{4,80}$")
_TABLE_RULE_RE = re.compile(r"^[\s|:\-]+$")
_MARKDOWN_MARK_RE = re.compile(r"(\*\*|__|`|^#{1,6}\s+|<br\s*/?>)", re.MULTILINE | re.IGNORECASE)
_IMAGE_LINK_RE = re.compile(r"!\[[^\]]*\]\([^)]*\)")


def _text(description: str) -> dict[str, str]:
    return {"type": "string", "description": description}


def _amount(description: str) -> dict[str, str]:
    return {"type": "number", "description": description}


BILL_FIELDS: dict[str, dict[str, str]] = {
    "vendor_name": _text("Legal name of the seller who issued the document"),
    "vendor_gstin": _text("15-character GSTIN of the seller. Empty for a foreign seller"),
    "buyer_name": _text("Name the document is billed to"),
    "buyer_gstin": _text("15-character GSTIN of the buyer"),
    "document_type": _text(
        "One of: gst_purchase_invoice, foreign_saas_invoice, credit_note, "
        "bank_or_card_statement, loan_document, proposal_or_quote, personal_consumer_receipt, "
        "other_non_invoice"
    ),
    "invoice_no": _text(
        "Invoice, bill or credit note number, exactly as printed. Put ? for each character that a "
        "punched hole, stamp or fold hides, and never guess it"
    ),
    "invoice_date": _text("Date of the document as YYYY-MM-DD. Indian dates are day first"),
    "place_of_supply": _text("Place of supply: the state name or code"),
    "hsn_or_sac": _text("HSN or SAC code of the main item, digits only"),
    "description": _text("What was bought, in a few words"),
    "currency": _text("ISO code of the currency the total is in, such as INR or USD"),
    "foreign_amount": _amount("Total in the foreign currency. Empty for a bill in rupees"),
    "fx_rate": _amount("Exchange rate to rupees, only when it is printed"),
    "taxable_value": _amount("Total taxable value before GST"),
    "cgst": _amount("Total CGST amount, not the percentage"),
    "sgst": _amount("Total SGST or UTGST amount, not the percentage"),
    "igst": _amount("Total IGST amount, not the percentage"),
    "other_charges": _amount("Charges outside the taxable value, such as TCS or cess"),
    "round_off": _amount("Printed round-off. Negative when it lowers the total"),
    "total_amount": _amount("Grand total of the document"),
    "reverse_charge_printed": {
        "type": "boolean",
        "description": "True only when the page says that GST is payable on reverse charge. False when it "
        "answers No or N, or leaves a printed Y/N choice unmarked",
    },
}
PAGE_SCHEMA = json.dumps({"type": "object", "properties": BILL_FIELDS})


@dataclass(frozen=True)
class BillReading:
    fields: dict[str, Any]  # only the names in BILL_FIELDS; empty when nothing was read
    text: str
    pages: int
    quality: Decimal | None  # Datalab's own score, 0 to 5


def reader_name(mode: str) -> str:
    return f"datalab-extract-{mode}"


def plain_text(markdown: str) -> str:
    """Markdown as the "Label: value" lines the bill rules read. Table cells keep their order."""
    lines: list[str] = []
    for raw in _MARKDOWN_MARK_RE.sub("", _IMAGE_LINK_RE.sub("", markdown)).splitlines():
        line = raw.strip()
        if line.startswith("|"):
            if _TABLE_RULE_RE.match(line):
                continue
            cells = [cell.strip() for cell in line.strip("|").split("|") if cell.strip()]
            if len(cells) == 2 and not cells[0].endswith(":"):
                line = f"{cells[0]}: {cells[1]}"
            else:
                line = " ".join(cells)
        if line:
            lines.append(line)
    return "\n".join(lines)


def _json(response: httpx.Response) -> Mapping[str, Any]:
    try:
        body = response.json()
    except ValueError as exc:
        raise guard.AIError(guard.FAILED) from exc
    return body if isinstance(body, Mapping) else {}


def _quality(raw: object) -> Decimal | None:
    try:
        score = Decimal(str(raw))
    except InvalidOperation:
        return None
    return score if score.is_finite() else None


def _fields(raw: object) -> dict[str, Any]:
    """The bill fields of the answer. Money becomes Decimal, straight from the printed digits."""
    try:
        found = json.loads(raw, parse_float=Decimal) if isinstance(raw, str) else raw
    except ValueError:
        return {}
    if not isinstance(found, Mapping):
        return {}
    return {name: found[name] for name in BILL_FIELDS if found.get(name) not in (None, "")}


def read_bill(
    file_bytes: bytes,
    *,
    mode: str,
    filename: str,
    mime_type: str,
    api_key: str,
    transport: httpx.BaseTransport | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> BillReading:
    """One reading of one file. Raises ``guard.AIError`` when Datalab gives no answer at all."""
    headers = {"X-API-Key": api_key}
    with httpx.Client(transport=transport) as client:
        sent = _json(
            guard.send_with_retries(
                lambda timeout: client.post(
                    EXTRACT_URL,
                    headers=headers,
                    files={"file": (filename or "bill", file_bytes, mime_type)},
                    data={
                        "page_schema": PAGE_SCHEMA,
                        "extraction_mode": mode,
                        "output_format": "markdown",
                        "max_pages": str(MAX_PAGES),
                    },
                    timeout=timeout,
                ),
                timeout_s=60.0,
                sleep_fn=sleep_fn,
            )
        )
        request_id = str(sent.get("request_id") or "")
        if sent.get("success") is False or not _REQUEST_ID_RE.match(request_id):
            raise guard.AIError(guard.FAILED)
        for _ in range(MAX_POLLS):
            sleep_fn(POLL_EVERY_S)
            # The address is built here: the one in the answer is never followed with the key.
            result = _json(
                guard.send_with_retries(
                    lambda timeout: client.get(
                        f"{EXTRACT_URL}/{request_id}", headers=headers, timeout=timeout
                    ),
                    timeout_s=30.0,
                    sleep_fn=sleep_fn,
                )
            )
            if str(result.get("status") or "") == "processing":
                continue
            _forget(client, request_id, headers)
            worked = result.get("status") == "complete" and result.get("success") is not False
            pages = result.get("page_count")
            return BillReading(
                fields=_fields(result.get("extraction_schema_json")) if worked else {},
                text=plain_text(str(result.get("markdown") or "")) if worked else "",
                pages=max(1, pages) if isinstance(pages, int) else 1,
                quality=_quality(result.get("parse_quality_score")),
            )
    raise guard.AIError(guard.BUSY)


def check_key(api_key: str, transport: httpx.BaseTransport | None = None) -> None:
    """One free request. Raises ``guard.AIError`` when Datalab does not accept the key."""
    with httpx.Client(transport=transport) as client:
        guard.send_with_retries(
            lambda timeout: client.get(
                KEY_CHECK_URL, headers={"X-API-Key": api_key}, timeout=timeout
            ),
            timeout_s=15.0,
        )


def _forget(client: httpx.Client, request_id: str, headers: dict[str, str]) -> None:
    """Ask Datalab to delete its copy now, not after a day."""
    try:
        client.delete(f"{RESULT_URL}/{request_id}", headers=headers, timeout=10.0)
    except httpx.HTTPError as exc:
        logger.debug("Datalab copy is deleted later: %s", type(exc).__name__)
