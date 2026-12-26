"""Apply today's booking rules to bills that were saved by an older Lemon.

    uv run python -m checks.recheck_saved_bills --books COPY.db           # says what would change
    uv run python -m checks.recheck_saved_bills --books lemon.db --apply  # backs up, then changes

Without --apply the file you name is copied first and stays as it is. Your own approvals and
exchange rates are kept, and the history log is only added to.
"""

from __future__ import annotations

import argparse
import logging
import shutil
import sqlite3
import sys
import tempfile
from collections.abc import Sequence
from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path

from src.ai.bill_extractor import _names_company
from src.db.gstr2b_check import refresh_gstr2b_check
from src.db.migrations import create_db_snapshot
from src.db.store import WorkspaceStore
from src.engine.gst import format_inr
from src.engine.purchase_bills import is_supplier_credit_note
from src.engine.tds import indian_fy_for_date
from src.ingest.document_screen import has_orders_to_reader
from src.ingest.purchase_bills import extract_text_from_pdf_bytes
from src.schema import AutonomyMode, PurchaseBillDraft, PurchaseBillResult, SafeEndState

LIVE_TDS_VERSION = 11
UNBALANCED = "THE BOOKS DO NOT BALANCE"
STATE_WORDS = {
    SafeEndState.AUTO_VERIFIED: "booked",
    SafeEndState.NEEDS_REVIEW: "waiting for you",
    SafeEndState.HARD_INTEGRITY_BLOCK: "stopped",
}


@dataclass(frozen=True)
class Line:
    """One bill as the books show it."""

    name: str
    state: SafeEndState
    category: str
    total: Decimal
    goods_credit: Decimal
    services_credit: Decimal


@dataclass(frozen=True)
class Books:
    """The figures a founder would compare before and after."""

    bills: dict[str, Line]
    tds: Decimal | None  # None when Lemon already works TDS out from the bills

    def credit(self, kind: str) -> Decimal:
        booked = [one for one in self.bills.values() if one.state is SafeEndState.AUTO_VERIFIED]
        return sum((getattr(one, kind) for one in booked), Decimal("0.00"))


def _line(draft: PurchaseBillDraft, result: PurchaseBillResult) -> Line:
    return Line(
        name=f"{result.vendor_name} {draft.invoice_no}",
        state=result.safe_end_state,
        category=result.category.value,
        total=result.total_amount,
        goods_credit=result.eligible_goods_itc,
        services_credit=result.eligible_services_itc,
    )


def _as_saved(path: Path) -> Books:
    """What the older Lemon left in the file. Opening the books already applies newer rules."""
    with closing(sqlite3.connect(path)) as conn:
        bills = {
            str(bill_id): _line(
                PurchaseBillDraft.model_validate_json(draft),
                PurchaseBillResult.model_validate_json(result),
            )
            for bill_id, draft, result in conn.execute(
                "SELECT bill_id, draft_json, result_json FROM purchase_bills"
            )
        }
        logged = conn.execute("SELECT total_tds_payable_inr FROM tds_register_entries").fetchall()
        is_live = _version(conn) >= LIVE_TDS_VERSION
    only_logged = sum((Decimal(str(one[0])) for one in logged), Decimal("0.00"))
    return Books(bills=bills, tds=None if is_live else only_logged)


def _version(conn: sqlite3.Connection) -> int:
    return int(conn.execute("PRAGMA user_version").fetchone()[0])


def _now(store: WorkspaceStore) -> Books:
    ws = store.get_workspace_state()
    days = [bill.draft.invoice_date for bill in ws.verified_bills if bill.draft.invoice_date]
    years = {indian_fy_for_date(day) for day in days}
    return Books(
        bills={
            bill.bill_id: _line(bill.draft, bill.result)
            for bill in (*ws.pending_bills, *ws.verified_bills)
        },
        tds=sum(
            (
                line.total_tds_payable_inr
                for year in sorted(years)
                for line in store.tds.list_all_tds(financial_year=year)
            ),
            Decimal("0.00"),
        ),
    )


def _page_text(store: WorkspaceStore, draft: PurchaseBillDraft) -> str:
    """All words of the saved file. A photo has none, so what was kept of its reading is used."""
    found = store.get_bill_document(draft.bill_id)
    if found is not None and found[2].startswith(b"%PDF-"):
        return extract_text_from_pdf_bytes(found[2])[0] or draft.raw_excerpt
    return draft.raw_excerpt


def _with_new_facts(store: WorkspaceStore, draft: PurchaseBillDraft) -> PurchaseBillDraft:
    profile = store.get_brand_profile()
    text = _page_text(store, draft)
    is_named = _names_company(text, brand_name=profile.brand_name, brand_gstin=profile.brand_gstin)
    return draft.model_copy(
        update={
            "tampered": draft.tampered or has_orders_to_reader(text),
            "company_on_bill": True if is_named else draft.company_on_bill,
            "autopilot": profile.autonomy_mode is AutonomyMode.AUTOPILOT,
            "fx_rule": profile.fx_rule.value,
        }
    )


def recheck(path: Path) -> list[str]:
    """Change the books and return one plain line for each thing that is different."""
    before = _as_saved(path)
    store = WorkspaceStore(path)
    drafts = {draft.bill_id: _with_new_facts(store, draft) for draft in store.get_saved_drafts()}
    # A supplier's usual category must never come from a stopped bill or a credit note.
    learned_wrong = [
        memory
        for memory in store.list_vendor_memory()
        if memory.source == "learned"
        and (source := drafts.get(memory.last_bill_id)) is not None
        and (source.tampered or is_supplier_credit_note(source))
    ]
    company = store.get_workspace_state().active_company_id
    with store.bills._db._write_tx() as conn:
        for draft in drafts.values():
            conn.execute(
                "UPDATE purchase_bills SET draft_json = ? WHERE bill_id = ? AND company_id = ?",
                (draft.model_dump_json(), draft.bill_id, company),
            )
        profile = store.bills._db._read_brand_profile(conn, company_id=company)
        checked = store.bills.reconcile_and_sync_bills(conn, company_id=company, profile=profile)
        refresh_gstr2b_check(conn, company_id=company, profile=profile, drafts=checked)
    for memory in learned_wrong:
        store.delete_vendor_memory(memory.memory_id)
    after = _now(store)
    changes = _bill_changes(before, after)
    with store.bills._db._write_tx() as conn:
        for bill_id, change in changes.items():
            store.bills._db._insert_audit(
                conn,
                company_id=company,
                entity_type="purchase_bill",
                entity_id=bill_id,
                action="bill_rechecked",
                actor="founder",
                detail=change,
                created_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
            )
    lines = [
        *changes.values(),
        *(f"{memory.vendor_name}: forgot '{memory.friendly_label}'" for memory in learned_wrong),
        *_figure_changes(before, after),
    ]
    return lines if store.get_workspace_state().books_balanced else [*lines, UNBALANCED]


def _bill_changes(before: Books, after: Books) -> dict[str, str]:
    lines = {}
    for bill_id, new in after.bills.items():
        old = before.bills[bill_id]
        changes = []
        if old.state is not new.state:
            changes.append(f"{STATE_WORDS[old.state]} -> {STATE_WORDS[new.state]}")
        if old.category != new.category:
            changes.append(f"category {old.category} -> {new.category}")
        if abs(old.total) != abs(new.total):
            changes.append(f"total {format_inr(old.total)} -> {format_inr(new.total)}")
        if changes:
            lines[bill_id] = f"{new.name} ({format_inr(new.total)}): {', '.join(changes)}"
    return lines


def _figure_changes(before: Books, after: Books) -> list[str]:
    figures = (
        ("GST credit on goods", before.credit("goods_credit"), after.credit("goods_credit")),
        ("GST credit on services", before.credit("services_credit"), after.credit("services_credit")),
        ("TDS", before.tds, after.tds),
    )
    return [
        f"{name}: {format_inr(old)} -> {format_inr(new)}"
        for name, old, new in figures
        if old is not None and new is not None and old != new
    ]


def main(argv: Sequence[str] | None = None) -> int:
    logging.getLogger("pdfminer").setLevel(logging.ERROR)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--books", type=Path, required=True)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    if not args.books.is_file():
        print(f"No books at {args.books}.")
        return 1
    if args.apply:
        with closing(sqlite3.connect(args.books)) as conn:
            version = _version(conn)
        saved = create_db_snapshot(
            args.books, reason="before_recheck", from_version=version, to_version=version
        )
        if saved is None:
            print("No safety copy could be made, so nothing was changed.")
            return 1
        print(f"Safety copy: {saved}")
        lines = recheck(args.books)
    else:
        with tempfile.TemporaryDirectory() as folder:
            copy = Path(folder) / "books.db"
            shutil.copy2(args.books, copy)
            lines = recheck(copy)
    print(f"{date.today():%d %b %Y}: " + ("changed" if args.apply else "would change"))
    print("\n".join(f"- {line}" for line in lines) or "- nothing")
    return 1 if UNBALANCED in lines else 0


if __name__ == "__main__":
    sys.exit(main())
