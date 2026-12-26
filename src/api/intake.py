"""Take a whole folder, look inside every file and save each one in the right order.

The order matters: bills first, then sales, then the bank, then GSTR-2B, so that each file finds
the figures it has to match. Every file ends in one of three groups: added, needs a check or
skipped. The saving itself is done by the same functions the single forms use.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import logging
import re
import shutil
import tempfile
import threading
import uuid
from collections import Counter
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from decimal import Decimal
from functools import partial
from pathlib import Path
from typing import Any

from fastapi.responses import JSONResponse

from src.api.deps import get_workspace_store
from src.api.routers.banking import save_bank_statement
from src.api.routers.bills import BillNotReadError, read_bill_file, uploaded_bill_id
from src.api.routers.productivity import import_external_invoices_endpoint
from src.api.routers.sales import multichannel_import_csv_endpoint, shopify_audit_endpoint
from src.api.routers.workspace import (
    save_workspace_gstr2b_endpoint,
    save_workspace_sales_endpoint,
)
from src.db.bills_repo import DuplicateBillError
from src.engine.gst import format_inr
from src.ingest import file_sorter as sorter
from src.ingest.joined_bills import split_joined_bills
from src.ingest.purchase_bills import infer_mime_type
from src.schema import (
    ExternalInvoiceImportRequest,
    GSTR2BMatchStatus,
    GSTR2BReconRequest,
    MarketplaceCSVImportRequest,
    PurchaseBillDraft,
    SafeEndState,
    SalesChannel,
    SalesReconRequest,
    ShopifyAuditRequest,
    default_today_ist,
)

logger = logging.getLogger("lemon.intake")

ADDED = "added"
CHECK = "check"
SKIPPED = "skipped"

MAX_FILES = 2000
MAX_BATCH_BYTES = 1024 * 1024 * 1024
KEPT_BATCHES = 5
READERS_AT_ONCE = 4
SAVE_AT_ONCE = 25
NOT_READ_REASON = "Lemon could not read this file. Add it again on its own."

_LABELS = {
    sorter.BILL: "Purchase bill",
    sorter.GSTR2B: "GST credit file",
    sorter.SHOPIFY_CATALOG: "Shopify products",
    sorter.SHOPIFY_ORDERS: "Shopify sales",
    sorter.COURIER: "Courier & payouts",
    sorter.GATEWAY_PAYOUT: "Courier & payouts",
    sorter.INVOICE_NUMBERS: "Invoice app file",
    sorter.BANK: "Bank statement",
    sorter.OWN_SALES_INVOICE: "Your sales invoice",
}


@dataclass
class IntakeFile:
    id: str
    filename: str
    path: Path
    label: str = ""
    state: str = "waiting"  # waiting, working or done
    group: str = ""  # ADDED, CHECK or SKIPPED, once done
    summary: str = "Waiting…"
    in_todo: bool = False
    bill_id: str = ""
    sheet_note: str = ""
    sorted_as: sorter.SortedFile | None = None

    def as_json(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "filename": self.filename,
            "label": self.label,
            "state": self.state,
            "group": self.group,
            "summary": self.summary,
            "in_todo": self.in_todo,
            "bill_id": self.bill_id,
            "sheet_note": self.sheet_note,
        }


@dataclass
class IntakeBatch:
    id: str
    folder: Path
    files: list[IntakeFile] = field(default_factory=list)
    status: str = "open"  # open, running or done
    total_bytes: int = 0

    def as_json(self) -> dict[str, Any]:
        done = [one for one in self.files if one.state == "done"]
        return {
            "batch_id": self.id,
            "status": self.status,
            "total": len(self.files),
            "done": len(done),
            "counts": {
                group: sum(1 for one in done if one.group == group)
                for group in (ADDED, CHECK, SKIPPED)
            },
            "todo_count": sum(1 for one in done if one.in_todo),
            "files": [one.as_json() for one in self.files],
        }


class IntakeError(ValueError):
    """str(exc) is a plain-English sentence for the founder."""


_batches: dict[str, IntakeBatch] = {}
_registry_lock = threading.Lock()
_one_at_a_time = threading.Lock()


def create_batch() -> IntakeBatch:
    batch = IntakeBatch(id=uuid.uuid4().hex, folder=Path(tempfile.mkdtemp(prefix="lemon-intake-")))
    with _registry_lock:
        _batches[batch.id] = batch
        finished = [key for key, one in _batches.items() if one.status == "done"]
        for key in finished[: max(0, len(_batches) - KEPT_BATCHES)]:
            _batches.pop(key)
    return batch


def get_batch(batch_id: str) -> IntakeBatch:
    with _registry_lock:
        batch = _batches.get(batch_id)
    if batch is None:
        raise IntakeError("Lemon was restarted, so this list is gone. What was saved is safe.")
    return batch


def add_file(batch: IntakeBatch, filename: str, raw: bytes) -> None:
    if batch.status != "open":
        raise IntakeError("Lemon is already sorting these files. Add the rest after it is done.")
    if len(batch.files) >= MAX_FILES:
        raise IntakeError(f"Lemon takes {MAX_FILES} files at a time. Add the rest next.")
    batch.total_bytes += len(raw)
    if batch.total_bytes > MAX_BATCH_BYTES:
        raise IntakeError("These files are larger than 1 GB together. Add them in smaller parts.")
    file_id = f"{len(batch.files) + 1}"
    path = batch.folder / file_id
    path.write_bytes(raw)
    batch.files.append(IntakeFile(id=file_id, filename=filename or "file", path=path))


def start_batch(batch: IntakeBatch) -> None:
    """Sort and save the files in the background. The screen asks for the progress."""
    with _registry_lock:
        if batch.status != "open":
            return
        batch.status = "running"
    threading.Thread(target=run_batch, args=(batch,), name="lemon-intake", daemon=True).start()


def run_batch(batch: IntakeBatch) -> None:
    batch.status = "running"
    try:
        with _one_at_a_time:
            _Run(batch).run()
    finally:
        for one in batch.files:
            if one.state != "done":
                _finish(one, CHECK, "Not finished. Add this file again.")
        batch.status = "done"
        shutil.rmtree(batch.folder, ignore_errors=True)


def _finish(
    one: IntakeFile, group: str, summary: str, *, in_todo: bool = False, bill_id: str = ""
) -> None:
    one.group = group
    one.summary = summary
    one.in_todo = in_todo
    one.bill_id = bill_id
    one.state = "done"


def _answer(response: JSONResponse) -> dict[str, Any]:
    """What a save step said. An answer that needs a check comes wrapped in "result"."""
    data: dict[str, Any] = json.loads(bytes(response.body))
    inner = data.get("result")
    return {**data, **inner} if isinstance(inner, dict) else data


def _is_ready(data: dict[str, Any]) -> bool:
    return data.get("safe_end_state") == SafeEndState.AUTO_VERIFIED.value


def _is_refused(data: dict[str, Any]) -> bool:
    return data.get("safe_end_state") == SafeEndState.HARD_INTEGRITY_BLOCK.value


@dataclass(frozen=True)
class _ReadBill:
    file: IntakeFile
    draft: PurchaseBillDraft
    mime_type: str


class _Run:
    def __init__(self, batch: IntakeBatch) -> None:
        self.batch = batch
        self.store = get_workspace_store()
        self.profile = self.store.get_brand_profile()

    def run(self) -> None:
        self._sort()
        self._match_unnamed_marketplace_files()
        self._read_bills(self._ready(sorter.BILL))
        self._save_store_sales()
        for one in self._ready(sorter.INVOICE_NUMBERS):
            self._guard([one], partial(self._save_invoice_numbers, one))
        for channel in sorter.CHANNEL_NAMES:
            self._save_marketplace(channel)
        for one in self._ready(sorter.SHOPIFY_CATALOG):
            self._guard([one], partial(self._check_products, one))
        for one in self._ready(sorter.BANK):
            self._guard([one], partial(self._save_bank, one))
        for one in self._ready(sorter.GSTR2B):
            self._guard([one], partial(self._save_gst_credit, one))

    # --- sorting -----------------------------------------------------------------------------

    def _take_apart(self, one: IntakeFile, raw: bytes) -> list[IntakeFile]:
        """One line for each bill in a PDF that holds several. Empty for any other file."""
        parts = []
        for number, bill in enumerate(split_joined_bills(raw), start=1):
            path = self.batch.folder / f"{one.id}-{number}"
            path.write_bytes(bill.pdf_bytes)
            parts.append(
                IntakeFile(id=path.name, filename=bill.filename(one.filename), path=path)
            )
        return parts

    def _sort(self) -> None:
        seen: dict[str, str] = {}
        waiting = list(self.batch.files)
        while waiting:
            one = waiting.pop(0)
            one.state = "working"
            one.summary = "Looking inside…"
            raw = one.path.read_bytes()
            digest = hashlib.sha256(raw).hexdigest()
            if digest in seen:
                _finish(one, SKIPPED, f"The same file as {seen[digest]}.")
                continue
            seen[digest] = one.filename
            try:
                found = sorter.sort_file(
                    one.filename,
                    raw,
                    brand_name=self.profile.brand_name,
                    brand_gstin=self.profile.brand_gstin,
                )
            except Exception:
                logger.exception("Could not sort an added file")
                _finish(one, CHECK, sorter.DAMAGED_REASON)
                continue
            parts = self._take_apart(one, raw) if found.kind == sorter.BILL else []
            if parts:
                place = self.batch.files.index(one)
                self.batch.files[place : place + 1] = parts
                waiting = parts + waiting
                continue
            one.sorted_as = found
            one.sheet_note = found.sheet_note
            one.label = _LABELS.get(found.kind) or (
                f"{sorter.CHANNEL_NAMES[found.channel]} sales" if found.channel else "Other file"
            )
            if found.group == sorter.SKIP:
                _finish(one, SKIPPED, found.reason)
            elif found.group == sorter.CHECK and not self._may_be_matched(found):
                _finish(one, CHECK, found.reason)
            else:
                one.state = "waiting"
                one.summary = "Sorted. Waiting its turn…"

    @staticmethod
    def _may_be_matched(found: sorter.SortedFile) -> bool:
        return (
            found.kind in {sorter.MARKETPLACE_SALES, sorter.MARKETPLACE_PAYOUT}
            and not found.channel
        )

    def _match_unnamed_marketplace_files(self) -> None:
        """A payout file that names no marketplace belongs to the sales file with its orders."""
        waiting = [one for one in self.batch.files if one.state != "done" and one.sorted_as]
        unnamed = [one for one in waiting if self._may_be_matched(_sorted(one))]
        named = [one for one in waiting if _sorted(one).channel]
        numbers = {one.id: _order_numbers(_sorted(one).text) for one in named}
        for one in unnamed:
            own = _order_numbers(_sorted(one).text)
            channels = {_sorted(other).channel for other in named if own & numbers[other.id]}
            if len(channels) == 1:
                channel = channels.pop()
                one.sorted_as = replace(_sorted(one), channel=channel, group=sorter.ADD)
                one.label = f"{sorter.CHANNEL_NAMES[channel]} sales"
            else:
                _finish(one, CHECK, _sorted(one).reason)

    def _ready(self, kind: str) -> list[IntakeFile]:
        return [
            one
            for one in self.batch.files
            if one.state != "done" and one.sorted_as is not None and one.sorted_as.kind == kind
        ]

    def _guard(self, files: list[IntakeFile], work: Callable[[], None]) -> None:
        """One file that goes wrong never stops the others."""
        for one in files:
            one.state = "working"
        try:
            work()
        except Exception:
            logger.exception("Could not save an added file")
            for one in files:
                if one.state != "done":
                    _finish(one, CHECK, NOT_READ_REASON)

    # --- bills -------------------------------------------------------------------------------

    def _read_bills(self, bills: list[IntakeFile]) -> None:
        """Read several at once, save them in groups. Digital bills first: they are free and
        quick, and their supplier names help with the photos that come after them. A payment
        receipt comes last, so that the bill it belongs to is the one that is kept."""
        bills = sorted(
            bills,
            key=lambda one: (
                not _sorted(one).text,
                _sorted(one).text.lstrip()[:7].lower() == "receipt",
            ),
        )
        waiting: list[_ReadBill] = []
        with ThreadPoolExecutor(max_workers=READERS_AT_ONCE) as pool:
            for job in [pool.submit(self._read_bill, one) for one in bills]:
                found = job.result()
                if found is not None:
                    waiting.append(found)
                if len(waiting) >= SAVE_AT_ONCE:
                    self._save_bills(waiting)
                    waiting = []
        if waiting:
            self._save_bills(waiting)

    def _read_bill(self, one: IntakeFile) -> _ReadBill | None:
        one.state = "working"
        one.summary = "Reading the bill…"
        try:
            raw = one.path.read_bytes()
            known = self.store.find_existing_bill_by_sha256(hashlib.sha256(raw).hexdigest())
            if known is not None:
                _finish(one, SKIPPED, "You already added this bill.", bill_id=known)
                return None
            mime_type = _bill_mime_type(one.filename, raw)
            draft, _screening = read_bill_file(
                raw,
                filename=one.filename,
                mime_type=mime_type,
                brand_name=self.profile.brand_name,
                brand_gstin=self.profile.brand_gstin,
                bill_id=uploaded_bill_id(raw),
            )
        except BillNotReadError as exc:
            _finish(one, SKIPPED, str(exc))
            return None
        except Exception:
            logger.exception("Could not read an added bill")
            _finish(one, CHECK, NOT_READ_REASON)
            return None
        return _ReadBill(one, draft, mime_type)

    def _save_bills(self, found: list[_ReadBill]) -> None:
        self._guard([bill.file for bill in found], partial(self._save_bill_group, found))

    def _save_bill_group(self, found: list[_ReadBill]) -> None:
        results = self.store.bills.save_purchase_bills(
            [bill.draft for bill in found], booking_date=default_today_ist()
        )
        for bill in found:
            one, draft = bill.file, bill.draft
            result = results[draft.bill_id]
            if isinstance(result, DuplicateBillError):
                _finish(
                    one,
                    SKIPPED,
                    f"You already have bill {draft.invoice_no} from {draft.vendor_name}.",
                    bill_id=result.bill_id,
                )
                continue
            if isinstance(result, ValueError):
                logger.error("Could not save an added bill: %s", result)
                _finish(one, CHECK, NOT_READ_REASON)
                continue
            self.store.save_bill_document(
                draft.bill_id,
                filename=one.filename,
                mime_type=bill.mime_type,
                file_bytes=one.path.read_bytes(),
            )
            who = f"{result.vendor_name or one.filename}, {format_inr(abs(result.total_amount))}"
            if result.safe_end_state == SafeEndState.AUTO_VERIFIED:
                _finish(one, ADDED, f"{who}. {result.auto_booked_reason}", bill_id=result.bill_id)
            else:
                why = result.exceptions[0].narration if result.exceptions else "Check this bill."
                if draft.ai_note:  # for example: this month's AI budget is used up
                    why = f"{draft.ai_note} {why}"
                _finish(one, CHECK, f"{who}. {why}", in_todo=True, bill_id=result.bill_id)

    # --- sales -------------------------------------------------------------------------------

    def _save_store_sales(self) -> None:
        orders = self._ready(sorter.SHOPIFY_ORDERS)
        couriers = self._ready(sorter.COURIER)
        payouts = self._ready(sorter.GATEWAY_PAYOUT)
        # Orders first. The last orders file goes together with the first courier and payout file.
        steps: list[list[IntakeFile | None]] = [[one, None, None] for one in orders[:-1]]
        steps.append(
            [
                orders[-1] if orders else None,
                couriers[0] if couriers else None,
                payouts[0] if payouts else None,
            ]
        )
        steps += [[None, one, None] for one in couriers[1:]]
        steps += [[None, None, one] for one in payouts[1:]]
        saved: list[tuple[list[IntakeFile], list[str]]] = []
        months: dict[str, dict[str, Any]] = {}
        for step in steps:
            files = [one for one in step if one is not None]
            if files:
                self._guard(
                    files, partial(self._save_sales_step, step, files, saved, months)
                )
        for files, periods in saved:
            open_months = [one for one in periods if not _is_ready(months[one])]
            shown = months[(open_months or periods)[-1]]
            for index, one in enumerate(files):
                if index > 0:
                    _finish(one, ADDED, f"Matched with {files[0].filename}.")
                elif open_months:
                    _finish(one, CHECK, _sales_summary(shown), in_todo=True)
                else:
                    _finish(one, ADDED, _sales_summary(shown))

    def _save_sales_step(
        self,
        step: list[IntakeFile | None],
        files: list[IntakeFile],
        saved: list[tuple[list[IntakeFile], list[str]]],
        months: dict[str, dict[str, Any]],
    ) -> None:
        for one in files:
            one.summary = "Saving sales…"
        orders, courier, payout = (_sorted(one).text if one else "" for one in step)
        data = _answer(
            save_workspace_sales_endpoint(
                SalesReconRequest(
                    seller_state=self.profile.brand_state,
                    shopify_csv=orders,
                    shiprocket_csv=courier,
                    razorpay_csv=payout,
                )
            )
        )
        if not data.get("summary"):
            reason = (
                str(data.get("error") or "Could not save this sales file.")
                if step[0]
                else "Add your Shopify orders too, then Lemon can match this file to them."
            )
            for one in files:
                _finish(one, CHECK, reason)
            return
        by_month = data.get("summaries_by_period") or {}
        months.update(by_month)
        saved.append((files, sorted(by_month, key=lambda period: (period[2:], period[:2]))))

    def _save_invoice_numbers(self, one: IntakeFile) -> None:
        one.summary = "Matching invoice numbers…"
        data = _answer(
            import_external_invoices_endpoint(
                ExternalInvoiceImportRequest(csv_text=_sorted(one).text, filename=one.filename)
            )
        )
        text = str(data.get("plain_english_summary") or data.get("error") or "Invoice numbers matched.")
        _finish(one, ADDED if _is_ready(data) else CHECK, text)

    def _save_marketplace(self, channel: str) -> None:
        sales = [one for one in self._ready(sorter.MARKETPLACE_SALES) if _sorted(one).channel == channel]
        payouts = [
            one for one in self._ready(sorter.MARKETPLACE_PAYOUT) if _sorted(one).channel == channel
        ]
        name = sorter.CHANNEL_NAMES[channel]
        if not sales:
            for one in payouts:
                _finish(one, CHECK, f"Not saved yet. Add it together with the {name} sales report.")
            return
        # A payout left over goes with the last report, which is saved again with the same orders.
        for index in range(max(len(sales), len(payouts))):
            report = sales[min(index, len(sales) - 1)]
            payout = payouts[index] if index < len(payouts) else None
            files = [report, *([payout] if payout else [])]
            self._guard(
                files, partial(self._save_marketplace_pair, channel, name, report, payout)
            )

    def _save_marketplace_pair(
        self, channel: str, name: str, report: IntakeFile, payout: IntakeFile | None
    ) -> None:
        report.summary = f"Saving {name} sales…"
        data = _answer(
            multichannel_import_csv_endpoint(
                MarketplaceCSVImportRequest(
                    channel=SalesChannel(channel),
                    tax_report_csv=_sorted(report).text,
                    settlement_csv=_sorted(payout).text if payout else "",
                    brand_name=self.profile.brand_name or "My Brand",
                )
            )
        )
        refused = _is_refused(data)
        text = _marketplace_text(name, data)
        _finish(
            report, ADDED if _is_ready(data) else CHECK, text, in_todo=not refused and not _is_ready(data)
        )
        if payout is not None:
            _finish(
                payout,
                CHECK if refused else ADDED,
                f"Waits for {report.filename}." if refused else f"Matched with {report.filename}.",
            )

    # --- products, bank and GST credit ---------------------------------------------------------

    def _check_products(self, one: IntakeFile) -> None:
        one.summary = "Checking GST rates of your products…"
        data = _answer(
            shopify_audit_endpoint(
                ShopifyAuditRequest(
                    catalog_json=_sorted(one).text,
                    seller_state=self.profile.brand_state,
                    aato_inr=self.profile.prior_fy_turnover_inr,
                )
            )
        )
        if _is_refused(data) and not data.get("products_scanned"):
            _finish(one, CHECK, str(data.get("plain_english_summary") or sorter.DAMAGED_REASON))
            return
        self.store.automation.save_catalog_check(
            one.filename, {**data, "catalog_json": _sorted(one).text}
        )
        _finish(
            one,
            ADDED if _is_ready(data) else CHECK,
            _products_text(data),
        )

    def _save_bank(self, one: IntakeFile) -> None:
        one.summary = "Matching payments…"
        data = _answer(save_bank_statement(_sorted(one).text, brand_name=self.profile.brand_name))
        text = str(data.get("plain_english_summary") or data.get("error") or "Bank statement saved.")
        ready = _is_ready(data)
        _finish(one, ADDED if ready else CHECK, text, in_todo=not ready and bool(data.get("rows_processed")))

    def _save_gst_credit(self, one: IntakeFile) -> None:
        one.summary = "Matching GST credit…"
        data = _answer(
            save_workspace_gstr2b_endpoint(
                GSTR2BReconRequest(
                    gstr2b_json=_sorted(one).text,
                    brand_state=self.profile.brand_state,
                    brand_gstin=self.profile.brand_gstin,
                    bills=[],
                )
            )
        )
        recon = data.get("recon")
        if data.get("error") or not recon:
            _finish(one, CHECK, str(data.get("error") or "Could not read this GST credit file."))
            return
        safe = format_inr(Decimal(str(recon.get("safe_claimable_itc_table_4a5") or "0")))
        waiting = _gst_credit_open_points(recon)
        _finish(
            one,
            CHECK if waiting else ADDED,
            f"{safe} is safe to claim. {waiting or 'All suppliers matched.'}",
            in_todo=bool(waiting),
        )


def _sorted(one: IntakeFile) -> sorter.SortedFile:
    if one.sorted_as is None:  # pragma: no cover - every file is sorted first
        raise ValueError("This file has not been sorted.")
    return one.sorted_as


def _bill_mime_type(filename: str, raw: bytes) -> str:
    """By content: phones and email apps often save a photo or a PDF under the wrong ending."""
    if raw.lstrip()[:5] == b"%PDF-":
        return "application/pdf"
    if raw.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if raw.startswith(b"\x89PNG"):
        return "image/png"
    if raw[:4] == b"RIFF":
        return "image/webp"
    return "text/plain" if not filename.lower().endswith(".pdf") else infer_mime_type(filename)


def _order_numbers(text: str) -> set[str]:
    """Cells that look like an order, purchase order or invoice number."""
    found: set[str] = set()
    for row in csv.reader(io.StringIO(text)):
        for cell in row:
            token = cell.strip().upper()
            if len(token) >= 6 and any(c.isdigit() for c in token) and any(c.isalpha() for c in token):
                found.add(token)
    return found


def _sales_summary(month: dict[str, Any]) -> str:
    if month.get("plain_english_summary"):
        return str(month["plain_english_summary"])
    parts = [f"Net sales {format_inr(Decimal(str(month.get('net_gst_sales_total') or '0')))}."]
    questions = month.get("exceptions") or []
    if questions:
        parts.append(str(questions[0].get("narration") or ""))
    if len(questions) > 1:
        parts.append(f"{len(questions) - 1} more in To-Do.")
    return _rupee_signs(" ".join(part for part in parts if part))


# What the marketplace checks find, in words a founder uses.
_MARKETPLACE_QUESTIONS = {
    "QCOMM_PO_SHORT_RECEIPT_DEDUCTION": "{name} kept {amount} for goods it says it did not get.",
    "MISSING_EINVOICE_IRN_ON_B2B": (
        "An invoice has no e-invoice number yet, so {name} may hold the payment."
    ),
}


def _marketplace_text(name: str, data: dict[str, Any]) -> str:
    summary = str(data.get("plain_english_summary") or data.get("error") or f"{name} sales saved.")
    questions = data.get("exceptions") or []
    known = _MARKETPLACE_QUESTIONS.get(str(questions[0].get("code"))) if questions else None
    if known is None:
        return _rupee_signs(summary)
    amount = format_inr(Decimal(str(questions[0].get("amount_diff") or "0")))
    more = f" {len(questions) - 1} more in To-Do." if len(questions) > 1 else ""
    return f"{summary.split('. ')[0]}. {known.format(name=name, amount=amount)}{more}"


def _products_text(data: dict[str, Any]) -> str:
    """The Shopify product check in one line."""
    total = int(data.get("products_scanned") or 0)
    changes = int(data.get("executable_diffs_count") or 0)
    holds = int(data.get("advisory_or_hold_count") or 0)
    parts = [f"{total} {'product' if total == 1 else 'products'} checked."]
    if changes:
        parts.append(f"{changes} {'fix is' if changes == 1 else 'fixes are'} ready for your OK.")
    if holds:
        parts.append(f"{holds} {'needs' if holds == 1 else 'need'} a price or product code from you.")
    if not changes and not holds:
        parts.append("The GST settings are right.")
    return " ".join(parts)


def _rupee_signs(text: str) -> str:
    return re.sub(r"\bRs\.? ?(?=[\d-])", "₹", text)


def _who_sent_them(recon: dict[str, Any]) -> str:
    """The suppliers of the bills that are only in the government's file, most bills first."""
    names: dict[str, str] = {}
    bills: Counter[str] = Counter()
    for item in recon.get("items") or []:
        if item["status"] == GSTR2BMatchStatus.ONLY_IN_2B.value:
            names[item["supplier_gstin"]] = item["supplier_name"].title() or item["supplier_gstin"]
            bills[item["supplier_gstin"]] += 1
    shown = [f"{names[who]} ({count})" for who, count in bills.most_common(4)]
    others = len(bills) - len(shown)
    if others:
        shown.append(f"{others} other {'supplier' if others == 1 else 'suppliers'}")
    return ", ".join(shown)


def _gst_credit_open_points(recon: dict[str, Any]) -> str:
    """What is still open after the GST credit file was matched. Empty when all is matched."""
    codes = [str(one.get("code") or "") for one in recon.get("exceptions") or []]

    def some(count: int, one: str, many: str) -> str:
        return f"{count} {one if count == 1 else many}" if count else ""

    risk = format_inr(Decimal(str(recon.get("at_risk_itc_missing_or_mismatch") or "0")))
    reminders = some(len(recon.get("whatsapp_nudges") or []), "supplier reminder", "supplier reminders")
    points = [
        some(
            len(recon.get("near_match_suggestions") or []),
            "possible invoice typo to confirm",
            "possible invoice typos to confirm",
        ),
        f"{reminders} ({risk} at risk)" if reminders else "",
        some(codes.count("BOOK_BILL_HARD_BLOCKED"), "bill to finish", "bills to finish"),
        some(len(recon.get("date_questions") or []), "bill date to check", "bill dates to check"),
        some(codes.count("LATE_SUPPLIER_CREDIT_CONFIRM"), "older bill to confirm", "older bills to confirm"),
        some(
            codes.count("RCM_BILL_PENDING_APPROVAL"),
            "bill from abroad to confirm",
            "bills from abroad to confirm",
        ),
    ]
    named = [point for point in points if point]
    sentences = [f"Waiting in To-Do: {', '.join(named)}."] if named else []
    missing = Decimal(str(recon.get("unbooked_only_in_2b_itc") or "0"))
    if missing > 0:
        sentences.append(
            f"{format_inr(missing)} more is for bills you have not added yet: "
            f"{_who_sent_them(recon)}. Download them from the supplier and add them here."
        )
    if not sentences and codes:
        sentences.append("A few entries need a check before filing.")
    return " ".join(sentences)
