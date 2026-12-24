"""The sample company: its made-up identity and how its made-up rows are recognised.

Pure stdlib sqlite3 (zero AI imports). Rows are read by position so these helpers also
work inside the migration runner, whose connection has no row factory.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass

from src.schemas import BrandProfile, PurchaseBillDraft, PurchaseBillResult

SAMPLE_BRAND_NAME = "Lemon Apparel Studio Pvt. Ltd."
SAMPLE_GSTIN = "27AABCL1234C1Z4"
SAMPLE_STATE = "MH"
SAMPLE_ENTITY_TYPE = "private_limited"
SAMPLE_TURNOVER = "15000000.00"
SAMPLE_RECON_DATE = "2026-12-14"
SAMPLE_FX_RATE = "Made-up sample rate"
SAMPLE_CHAT_PREFIX = f"Saved Dec 2026 books for {SAMPLE_BRAND_NAME}"
_SAMPLE_COPY_SUFFIX = "-SAMPLE"

# Bill id -> file name, exactly as the sample seed has always created them.
SAMPLE_BILL_FILES: dict[str, str] = {
    "BILL-01": "01_surat_looms_fabric.txt",
    "BILL-02": "02_shiprocket_freight.txt",
    "BILL-03": "03_meta_india_ads.txt",
    "BILL-04": "04_shopify_usd_rcm.txt",
    "BILL-05": "05_team_lunch_sec17_5.txt",
    "BILL-06": "06_whatsapp_packaging_blurry.txt",
}

# Every table that can hold a company's books. Chat and browser helper history are not books.
_BOOK_QUERIES: tuple[str, ...] = (
    "SELECT COUNT(*) FROM purchase_bills WHERE company_id = ?",
    "SELECT COUNT(*) FROM sales_recon_runs WHERE company_id = ?",
    "SELECT COUNT(*) FROM gstr2b_recon_runs WHERE company_id = ?",
    "SELECT COUNT(*) FROM bill_documents WHERE company_id = ?",
    "SELECT COUNT(*) FROM tds_register_entries WHERE company_id = ?",
    "SELECT COUNT(*) FROM tds_vendor_fy_totals WHERE company_id = ?",
    "SELECT COUNT(*) FROM sku_hsn_overrides WHERE company_id = ?",
    "SELECT COUNT(*) FROM credit_note_sequences WHERE company_id = ?",
    "SELECT COUNT(*) FROM electronic_credit_ledger_opening WHERE company_id = ?",
    "SELECT COUNT(*) FROM gmail_synced_attachments WHERE company_id = ?",
    "SELECT COUNT(*) FROM sales_orders WHERE company_id = ?",
    "SELECT COUNT(*) FROM sales_shipments WHERE company_id = ?",
    "SELECT COUNT(*) FROM sales_settlements WHERE company_id = ?",
    "SELECT COUNT(*) FROM bank_recon_runs WHERE company_id = ?",
    "SELECT COUNT(*) FROM marketplace_sales_runs WHERE company_id = ?",
    "SELECT COUNT(*) FROM sales_order_fixes WHERE company_id = ?",
    "SELECT COUNT(*) FROM sales_credit_note_numbers WHERE company_id = ?",
)

# Orders, parcels and payments that the sample itself saved.
_SEEDED_SALES_QUERIES: tuple[str, ...] = (
    "SELECT COUNT(*) FROM sales_orders AS s JOIN audit_events AS a "
    "ON a.company_id = s.company_id AND a.created_at = s.updated_at "
    "WHERE s.company_id = ? AND a.action = 'workspace_seeded'",
    "SELECT COUNT(*) FROM sales_shipments AS s JOIN audit_events AS a "
    "ON a.company_id = s.company_id AND a.created_at = s.updated_at "
    "WHERE s.company_id = ? AND a.action = 'workspace_seeded'",
    "SELECT COUNT(*) FROM sales_settlements AS s JOIN audit_events AS a "
    "ON a.company_id = s.company_id AND a.created_at = s.updated_at "
    "WHERE s.company_id = ? AND a.action = 'workspace_seeded'",
)


def _book_count(conn: sqlite3.Connection, query: str, company_id: str) -> int:
    """Count one book table, treating a not-yet-created migration table as empty."""
    try:
        row = conn.execute(query, (company_id,)).fetchone()
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc).lower():
            return 0
        raise
    return int(row[0]) if row is not None else 0


@dataclass(frozen=True)
class SampleEntries:
    """Rows inside one company that were created by the sample brand."""

    bill_ids: tuple[str, ...] = ()
    sales_run_ids: tuple[str, ...] = ()
    gstr2b_run_ids: tuple[str, ...] = ()
    chat_msg_ids: tuple[str, ...] = ()

    @property
    def count(self) -> int:
        """Bills and monthly statements (the welcome chat note is not counted)."""
        return len(self.bill_ids) + len(self.sales_run_ids) + len(self.gstr2b_run_ids)


def sample_brand_profile() -> BrandProfile:
    return BrandProfile(
        brand_name=SAMPLE_BRAND_NAME,
        brand_gstin=SAMPLE_GSTIN,
        brand_state=SAMPLE_STATE,
    )


def is_sample_company(conn: sqlite3.Connection, company_id: str) -> bool:
    row = conn.execute(
        "SELECT is_sample FROM companies WHERE company_id = ?", (company_id,)
    ).fetchone()
    return row is not None and int(row[0]) == 1


def has_any_books(conn: sqlite3.Connection, company_id: str) -> bool:
    return any(
        _book_count(conn, query, company_id) > 0 for query in _BOOK_QUERIES
    )


def _bill_id_in_use(conn: sqlite3.Connection, bill_id: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM purchase_bills WHERE bill_id = ? "
        "UNION SELECT 1 FROM bill_documents WHERE bill_id = ?",
        (bill_id, bill_id),
    ).fetchone()
    return row is not None


def _free_sample_bill_id(conn: sqlite3.Connection, bill_id: str) -> str:
    candidate = f"{bill_id}{_SAMPLE_COPY_SUFFIX}"
    number = 1
    while _bill_id_in_use(conn, candidate):
        number += 1
        candidate = f"{bill_id}{_SAMPLE_COPY_SUFFIX}{number}"
    return candidate


def assign_sample_bill_ids(
    conn: sqlite3.Connection, drafts: list[PurchaseBillDraft]
) -> list[PurchaseBillDraft]:
    """Bill ids are unique across companies, so never reuse one another company holds."""
    return [
        draft.model_copy(update={"bill_id": _free_sample_bill_id(conn, draft.bill_id)})
        if _bill_id_in_use(conn, draft.bill_id)
        else draft
        for draft in drafts
    ]


def move_sample_bill_aside(conn: sqlite3.Connection, company_id: str, bill_id: str) -> None:
    """Re-label a sample company's bill so a real company can use that id."""
    row = conn.execute(
        "SELECT draft_json, result_json FROM purchase_bills WHERE bill_id = ? AND company_id = ?",
        (bill_id, company_id),
    ).fetchone()
    if row is None:
        return
    new_id = _free_sample_bill_id(conn, bill_id)
    draft = PurchaseBillDraft.model_validate_json(str(row[0]))
    result = PurchaseBillResult.model_validate_json(str(row[1]))
    conn.execute(
        "UPDATE purchase_bills SET bill_id = ?, draft_json = ?, result_json = ? "
        "WHERE bill_id = ? AND company_id = ?",
        (
            new_id,
            draft.model_copy(update={"bill_id": new_id}).model_dump_json(),
            result.model_copy(update={"bill_id": new_id}).model_dump_json(),
            bill_id,
            company_id,
        ),
    )
    conn.execute(
        "UPDATE bill_documents SET bill_id = ? WHERE bill_id = ? AND company_id = ?",
        (new_id, bill_id, company_id),
    )
    conn.execute(
        "UPDATE gmail_synced_attachments SET bill_id = ? WHERE bill_id = ? AND company_id = ?",
        (new_id, bill_id, company_id),
    )


def _json_object(raw: str) -> dict[str, object]:
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _gstr2b_recipient(raw: str) -> str:
    doc = _json_object(raw)
    data = doc.get("data")
    body = data if isinstance(data, dict) else doc
    return str(body.get("gstin") or "").strip().upper()


def find_sample_entries(conn: sqlite3.Connection, company_id: str) -> SampleEntries:
    """Identify sample rows by what the seed is known to create, never by guesswork."""
    bill_ids = tuple(
        str(row[0])
        for row in conn.execute(
            "SELECT bill_id, draft_json FROM purchase_bills "
            "WHERE company_id = ? AND bill_id LIKE 'BILL-0%'",
            (company_id,),
        ).fetchall()
        if _json_object(str(row[1])).get("filename")
        == SAMPLE_BILL_FILES.get(str(row[0]).split(_SAMPLE_COPY_SUFFIX)[0], "")
    )

    seeded_at = {
        str(row[0])
        for row in conn.execute(
            "SELECT created_at FROM audit_events "
            "WHERE company_id = ? AND action = 'workspace_seeded'",
            (company_id,),
        ).fetchall()
    }
    sales_rows = conn.execute(
        "SELECT run_id, created_at, summary_json FROM sales_recon_runs "
        "WHERE company_id = ? AND recon_date = ?",
        (company_id, SAMPLE_RECON_DATE),
    ).fetchall()
    seeded_summaries = {str(row[2]) for row in sales_rows if str(row[1]) in seeded_at}
    sales_run_ids = tuple(str(row[0]) for row in sales_rows if str(row[2]) in seeded_summaries)

    gstr2b_run_ids = tuple(
        str(row[0])
        for row in conn.execute(
            "SELECT run_id, gstr2b_json FROM gstr2b_recon_runs "
            "WHERE company_id = ? AND instr(gstr2b_json, ?) > 0",
            (company_id, SAMPLE_GSTIN),
        ).fetchall()
        if _gstr2b_recipient(str(row[1])) == SAMPLE_GSTIN
    )

    chat_msg_ids = tuple(
        str(row[0])
        for row in conn.execute(
            "SELECT msg_id, content FROM chat_messages "
            "WHERE company_id = ? AND role = 'assistant'",
            (company_id,),
        ).fetchall()
        if str(row[1]).startswith(SAMPLE_CHAT_PREFIX)
    )
    return SampleEntries(bill_ids, sales_run_ids, gstr2b_run_ids, chat_msg_ids)


def has_founder_books(conn: sqlite3.Connection, company_id: str) -> bool:
    """True when a company holds any books row that the sample seed did not create."""
    total = sum(
        _book_count(conn, query, company_id) for query in _BOOK_QUERIES
    )
    seeded_sales = sum(
        _book_count(conn, query, company_id) for query in _SEEDED_SALES_QUERIES
    )
    return total > find_sample_entries(conn, company_id).count + seeded_sales
