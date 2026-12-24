"""Lemon D2C OS SQLite repository: External invoice mappings, Smart Vendor Memory, nudge logs & deadline dismissals.

Pure deterministic stdlib sqlite3 persistence: zero AI/HTTP imports and exact Decimal only.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Sequence
from datetime import date, timedelta
from decimal import Decimal

from src.db.base import DatabaseCore, _new_uuid_id, _now_iso
from src.db.migrations import normalize_return_period
from src.engine.gst import _q, validate_gstin
from src.engine.vendor_memory import (
    compact_vendor_token,
    describe_vendor_handling,
    match_vendor_memory,
    vendor_memory_key,
)
from src.schemas import (
    ExpenseCategory,
    ExternalInvoiceApp,
    ExternalInvoiceMapping,
    ReverseChargeKind,
    TDSDeducteeType,
    TDSSection,
    VendorMemoryRecord,
    VendorMemoryUpsertRequest,
    VendorNudgeChannel,
    VendorNudgeLogItemRequest,
    VendorNudgeLogRecord,
    default_today_ist,
)


def _row_to_invoice_mapping(row: sqlite3.Row) -> ExternalInvoiceMapping:
    raw_date = str(row["invoice_date"] or "").strip()
    raw_cn_date = str(row["credit_note_date"] or "").strip()
    raw_total = str(row["invoice_total"] or "").strip()
    raw_app = str(row["source_app"] or "generic").strip()
    try:
        app_enum = ExternalInvoiceApp(raw_app)
    except ValueError:
        app_enum = ExternalInvoiceApp.GENERIC
    return ExternalInvoiceMapping(
        order_id=str(row["order_id"] or row["order_key"]),
        order_key=str(row["order_key"]),
        source_app=app_enum,
        invoice_number=str(row["invoice_number"]),
        raw_invoice_number=str(row["raw_invoice_number"] or row["invoice_number"]),
        invoice_date=date.fromisoformat(raw_date[:10]) if raw_date else None,
        credit_note_no=str(row["credit_note_no"] or ""),
        credit_note_date=date.fromisoformat(raw_cn_date[:10]) if raw_cn_date else None,
        buyer_gstin=str(row["buyer_gstin"] or ""),
        hsn_code=str(row["hsn_code"] or ""),
        channel=str(row["channel"] or ""),
        invoice_total=Decimal(raw_total) if raw_total else None,
        updated_at=str(row["updated_at"] or ""),
    )


def _row_to_vendor_memory(row: sqlite3.Row) -> VendorMemoryRecord:
    raw_cat = str(row["expense_category"] or "").strip()
    raw_rcm = str(row["rcm_choice"] or "").strip()
    raw_tds = str(row["tds_section"] or "").strip()
    raw_ded = str(row["tds_deductee_type"] or "").strip()
    cat: ExpenseCategory | None = None
    if raw_cat:
        try:
            cat = ExpenseCategory(raw_cat)
        except ValueError:
            cat = None
    rcm: ReverseChargeKind | None = None
    if raw_rcm:
        try:
            rcm = ReverseChargeKind(raw_rcm)
        except ValueError:
            rcm = None
    tds_sec: TDSSection | None = None
    if raw_tds:
        try:
            tds_sec = TDSSection(raw_tds)
        except ValueError:
            tds_sec = None
    tds_ded: TDSDeducteeType | None = None
    if raw_ded:
        try:
            tds_ded = TDSDeducteeType(raw_ded)
        except ValueError:
            tds_ded = None
    raw_source = str(row["source"] or "learned").strip()
    source: str = "manual" if raw_source == "manual" else "learned"
    return VendorMemoryRecord(
        memory_id=str(row["memory_id"]),
        company_id=str(row["company_id"]),
        vendor_key=str(row["vendor_key"]),
        vendor_gstin=str(row["vendor_gstin"] or ""),
        vendor_name=str(row["vendor_name"]),
        vendor_name_norm=str(row["vendor_name_norm"] or ""),
        friendly_label=str(row["friendly_label"] or ""),
        expense_category=cat,
        claim_credit=bool(int(row["claim_credit"])),
        rcm_choice=rcm,
        default_hsn_or_sac=str(row["default_hsn_or_sac"] or ""),
        tds_applicable=bool(int(row["tds_applicable"])),
        tds_section=tds_sec,
        tds_deductee_type=tds_ded,
        vendor_pan=str(row["vendor_pan"] or ""),
        auto_confirm=bool(int(row["auto_confirm"])),
        times_applied=int(row["times_applied"] or 0),
        last_bill_id=str(row["last_bill_id"] or ""),
        source="manual" if source == "manual" else "learned",
        created_at=str(row["created_at"] or ""),
        updated_at=str(row["updated_at"] or ""),
    )


def _row_to_nudge_log(row: sqlite3.Row) -> VendorNudgeLogRecord:
    raw_channel = str(row["channel"] or "whatsapp").strip().lower()
    channel = (
        VendorNudgeChannel.EMAIL
        if raw_channel == "email"
        else VendorNudgeChannel.WHATSAPP
    )
    return VendorNudgeLogRecord(
        nudge_id=str(row["nudge_id"]),
        company_id=str(row["company_id"]),
        return_period=str(row["return_period"] or ""),
        vendor_gstin=str(row["vendor_gstin"] or ""),
        vendor_name=str(row["vendor_name"] or ""),
        invoice_no=str(row["invoice_no"] or ""),
        channel=channel,
        recipient_contact=str(row["recipient_contact"] or ""),
        stuck_itc=_q(Decimal(str(row["stuck_itc"] or "0.00"))),
        status=str(row["status"] or "sent"),
        note=str(row["note"] or ""),
        nudged_at=str(row["nudged_at"] or ""),
    )


class ProductivityRepository:
    """SQLite repository for external invoice mappings, Smart Vendor Memory, nudge logs & deadline dismissals."""

    def __init__(self, db: DatabaseCore) -> None:
        self._db = db

    # ------------------------------------------------------------------
    # External GST Invoice Mappings (Unicommerce / EasyEcom / Invoice Apps)
    # ------------------------------------------------------------------

    def saved_sales_order_keys(self, *, company_id: str | None = None) -> set[str]:
        """The key of every saved Shopify order."""
        with self._db._connect() as conn:
            cid = self._db._resolve_company_id(conn, company_id)
            rows = conn.execute(
                "SELECT DISTINCT order_key FROM sales_orders WHERE company_id = ?", (cid,)
            ).fetchall()
        return {str(row["order_key"]).strip().upper() for row in rows}

    def upsert_sales_invoice_mappings(
        self,
        mappings: Sequence[ExternalInvoiceMapping],
        *,
        company_id: str | None = None,
        actor: str = "founder",
    ) -> tuple[int, list[str]]:
        """Persist external order->invoice mappings and return (saved_count, affected_periods)."""
        if not mappings:
            return 0, []
        now = _now_iso()
        saved = 0
        affected_periods: set[str] = set()
        with self._db._write_tx() as conn:
            cid = self._db._resolve_company_id(conn, company_id)
            for m in mappings:
                order_key = m.order_key.strip().upper()
                inv_no = m.invoice_number.strip()
                if not order_key or not inv_no:
                    continue
                conn.execute(
                    """
                    INSERT INTO sales_invoice_mappings (
                        company_id, order_key, order_id, source_app,
                        invoice_number, raw_invoice_number, invoice_date,
                        credit_note_no, credit_note_date, buyer_gstin,
                        hsn_code, channel, invoice_total, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(company_id, order_key) DO UPDATE SET
                        order_id = excluded.order_id,
                        source_app = excluded.source_app,
                        invoice_number = excluded.invoice_number,
                        raw_invoice_number = excluded.raw_invoice_number,
                        invoice_date = CASE
                            WHEN excluded.invoice_date != '' THEN excluded.invoice_date
                            ELSE sales_invoice_mappings.invoice_date
                        END,
                        credit_note_no = CASE
                            WHEN excluded.credit_note_no != '' THEN excluded.credit_note_no
                            ELSE sales_invoice_mappings.credit_note_no
                        END,
                        credit_note_date = CASE
                            WHEN excluded.credit_note_date != '' THEN excluded.credit_note_date
                            ELSE sales_invoice_mappings.credit_note_date
                        END,
                        buyer_gstin = CASE
                            WHEN excluded.buyer_gstin != '' THEN excluded.buyer_gstin
                            ELSE sales_invoice_mappings.buyer_gstin
                        END,
                        hsn_code = CASE
                            WHEN excluded.hsn_code != '' THEN excluded.hsn_code
                            ELSE sales_invoice_mappings.hsn_code
                        END,
                        channel = CASE
                            WHEN excluded.channel != '' THEN excluded.channel
                            ELSE sales_invoice_mappings.channel
                        END,
                        invoice_total = CASE
                            WHEN excluded.invoice_total != '' THEN excluded.invoice_total
                            ELSE sales_invoice_mappings.invoice_total
                        END,
                        updated_at = excluded.updated_at
                    """,
                    (
                        cid,
                        order_key,
                        m.order_id.strip() or order_key,
                        m.source_app.value,
                        inv_no,
                        m.raw_invoice_number.strip() or inv_no,
                        m.invoice_date.isoformat() if m.invoice_date else "",
                        m.credit_note_no.strip(),
                        m.credit_note_date.isoformat() if m.credit_note_date else "",
                        m.buyer_gstin.strip().upper(),
                        m.hsn_code.strip(),
                        m.channel.strip(),
                        str(_q(m.invoice_total)) if m.invoice_total is not None else "",
                        now,
                    ),
                )
                saved += 1
                order_rows = conn.execute(
                    "SELECT DISTINCT return_period FROM sales_orders WHERE company_id = ? AND order_key = ?",
                    (cid, order_key),
                ).fetchall()
                for orow in order_rows:
                    affected_periods.add(str(orow["return_period"]))
            if saved > 0:
                app_name = mappings[0].source_app.value
                self._db._insert_audit(
                    conn,
                    company_id=cid,
                    entity_type="external_invoices",
                    entity_id=app_name,
                    action="external_invoices_imported",
                    actor=actor,
                    detail=f"Saved {saved} external GST invoice mapping(s) from {app_name}.",
                    created_at=now,
                )
        return saved, sorted(affected_periods)

    def list_sales_invoice_mappings(
        self,
        *,
        company_id: str | None = None,
        limit: int = 500,
    ) -> list[ExternalInvoiceMapping]:
        with self._db._connect() as conn:
            cid = self._db._resolve_company_id(conn, company_id)
            rows = conn.execute(
                """
                SELECT * FROM sales_invoice_mappings
                WHERE company_id = ?
                ORDER BY updated_at DESC, order_key ASC
                LIMIT ?
                """,
                (cid, max(1, min(int(limit), 5000))),
            ).fetchall()
        return [_row_to_invoice_mapping(r) for r in rows]

    def get_sales_invoice_mapping_map(
        self,
        *,
        company_id: str | None = None,
    ) -> dict[str, ExternalInvoiceMapping]:
        with self._db._connect() as conn:
            cid = self._db._resolve_company_id(conn, company_id)
            rows = conn.execute(
                "SELECT * FROM sales_invoice_mappings WHERE company_id = ?",
                (cid,),
            ).fetchall()
        return {str(r["order_key"]): _row_to_invoice_mapping(r) for r in rows}

    def delete_sales_invoice_mappings(
        self,
        *,
        source_app: str = "",
        company_id: str | None = None,
        actor: str = "founder",
    ) -> tuple[int, list[str]]:
        now = _now_iso()
        with self._db._write_tx() as conn:
            cid = self._db._resolve_company_id(conn, company_id)
            if source_app.strip():
                key_rows = conn.execute(
                    "SELECT order_key FROM sales_invoice_mappings WHERE company_id = ? AND source_app = ?",
                    (cid, source_app.strip().lower()),
                ).fetchall()
                cur = conn.execute(
                    "DELETE FROM sales_invoice_mappings WHERE company_id = ? AND source_app = ?",
                    (cid, source_app.strip().lower()),
                )
            else:
                key_rows = conn.execute(
                    "SELECT order_key FROM sales_invoice_mappings WHERE company_id = ?",
                    (cid,),
                ).fetchall()
                cur = conn.execute(
                    "DELETE FROM sales_invoice_mappings WHERE company_id = ?",
                    (cid,),
                )
            deleted = int(cur.rowcount or 0)
            keys = [str(r["order_key"]) for r in key_rows]
            affected: set[str] = set()
            for k in keys:
                for orow in conn.execute(
                    "SELECT DISTINCT return_period FROM sales_orders WHERE company_id = ? AND order_key = ?",
                    (cid, k),
                ).fetchall():
                    affected.add(str(orow["return_period"]))
            if deleted > 0:
                self._db._insert_audit(
                    conn,
                    company_id=cid,
                    entity_type="external_invoices",
                    entity_id=source_app.strip() or "all",
                    action="external_invoices_cleared",
                    actor=actor,
                    detail=f"Removed {deleted} external GST invoice mapping(s).",
                    created_at=now,
                )
        return deleted, sorted(affected)

    # ------------------------------------------------------------------
    # Smart Vendor Memory
    # ------------------------------------------------------------------

    def upsert_vendor_memory(
        self,
        req: VendorMemoryUpsertRequest,
        *,
        source: str = "manual",
        last_bill_id: str = "",
        actor: str = "founder",
    ) -> VendorMemoryRecord:
        now = _now_iso()
        clean_name = req.vendor_name.strip()
        if not clean_name:
            raise ValueError("Vendor name is required.")
        clean_gstin = req.vendor_gstin.strip().upper()
        if clean_gstin and not validate_gstin(clean_gstin).valid:
            raise ValueError(f"Vendor GSTIN '{clean_gstin}' is not a valid 15-character GSTIN.")
        clean_pan = req.vendor_pan.strip().upper()
        if not clean_pan and len(clean_gstin) == 15:
            clean_pan = clean_gstin[2:12]
        vkey = vendor_memory_key(clean_name, clean_gstin)
        norm_compact = compact_vendor_token(clean_name)
        friendly = describe_vendor_handling(
            expense_category=req.expense_category,
            claim_credit=req.claim_credit,
            rcm_choice=req.rcm_choice,
            tds_applicable=req.tds_applicable,
            tds_section=req.tds_section,
            custom_label=req.friendly_label,
        )
        src_val = "manual" if source == "manual" else "learned"
        with self._db._write_tx() as conn:
            cid = self._db._resolve_company_id(conn, req.company_id)
            existing = conn.execute(
                "SELECT * FROM vendor_memory WHERE company_id = ? AND vendor_key = ?",
                (cid, vkey),
            ).fetchone()
            # Also match by normalized name if a vendor previously had no GSTIN and now has one
            if existing is None and clean_gstin and norm_compact:
                existing = conn.execute(
                    """
                    SELECT * FROM vendor_memory
                    WHERE company_id = ? AND vendor_gstin = '' AND vendor_name_norm = ?
                    LIMIT 1
                    """,
                    (cid, norm_compact),
                ).fetchone()
            if existing is not None:
                mem_id = str(existing["memory_id"])
                created_at = str(existing["created_at"] or now)
                times_applied = int(existing["times_applied"] or 0)
                final_bill_id = last_bill_id.strip() or str(existing["last_bill_id"] or "")
                conn.execute(
                    """
                    UPDATE vendor_memory
                    SET vendor_key = ?,
                        vendor_gstin = ?,
                        vendor_name = ?,
                        vendor_name_norm = ?,
                        friendly_label = ?,
                        expense_category = ?,
                        claim_credit = ?,
                        rcm_choice = ?,
                        default_hsn_or_sac = ?,
                        tds_applicable = ?,
                        tds_section = ?,
                        tds_deductee_type = ?,
                        vendor_pan = ?,
                        auto_confirm = ?,
                        last_bill_id = ?,
                        source = ?,
                        updated_at = ?
                    WHERE memory_id = ? AND company_id = ?
                    """,
                    (
                        vkey,
                        clean_gstin or str(existing["vendor_gstin"] or ""),
                        clean_name,
                        norm_compact,
                        friendly,
                        req.expense_category.value if req.expense_category else "",
                        1 if req.claim_credit else 0,
                        req.rcm_choice.value if req.rcm_choice else "",
                        req.default_hsn_or_sac.strip(),
                        1 if req.tds_applicable else 0,
                        req.tds_section.value if req.tds_section else "",
                        req.tds_deductee_type.value if req.tds_deductee_type else "",
                        clean_pan or str(existing["vendor_pan"] or ""),
                        1 if req.auto_confirm else 0,
                        final_bill_id,
                        src_val,
                        now,
                        mem_id,
                        cid,
                    ),
                )
            else:
                mem_id = _new_uuid_id("vm")
                created_at = now
                times_applied = 0
                conn.execute(
                    """
                    INSERT INTO vendor_memory (
                        memory_id, company_id, vendor_key, vendor_gstin,
                        vendor_name, vendor_name_norm, friendly_label,
                        expense_category, claim_credit, rcm_choice,
                        default_hsn_or_sac, tds_applicable, tds_section,
                        tds_deductee_type, vendor_pan, auto_confirm,
                        times_applied, last_bill_id, source, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        mem_id,
                        cid,
                        vkey,
                        clean_gstin,
                        clean_name,
                        norm_compact,
                        friendly,
                        req.expense_category.value if req.expense_category else "",
                        1 if req.claim_credit else 0,
                        req.rcm_choice.value if req.rcm_choice else "",
                        req.default_hsn_or_sac.strip(),
                        1 if req.tds_applicable else 0,
                        req.tds_section.value if req.tds_section else "",
                        req.tds_deductee_type.value if req.tds_deductee_type else "",
                        clean_pan,
                        1 if req.auto_confirm else 0,
                        times_applied,
                        last_bill_id.strip(),
                        src_val,
                        created_at,
                        now,
                    ),
                )
            row = conn.execute(
                "SELECT * FROM vendor_memory WHERE memory_id = ?", (mem_id,)
            ).fetchone()
            self._db._insert_audit(
                conn,
                company_id=cid,
                entity_type="vendor_memory",
                entity_id=mem_id,
                action="vendor_memory_saved",
                actor=actor,
                detail=f"Remembered {clean_name} -> {friendly}.",
                created_at=now,
            )
            if row is None:
                raise RuntimeError("Saved vendor_memory row could not be read back.")
            return _row_to_vendor_memory(row)

    def learn_vendor_memory_conn(
        self,
        conn: sqlite3.Connection,
        *,
        company_id: str,
        vendor_name: str,
        vendor_gstin: str = "",
        friendly_label: str = "",
        expense_category: ExpenseCategory | None = None,
        claim_credit: bool = True,
        rcm_choice: ReverseChargeKind | None = None,
        default_hsn_or_sac: str = "",
        tds_applicable: bool | None = None,
        tds_section: TDSSection | None = None,
        tds_deductee_type: TDSDeducteeType | None = None,
        vendor_pan: str = "",
        last_bill_id: str = "",
        now: str | None = None,
    ) -> VendorMemoryRecord | None:
        """Upsert learned vendor memory inside an active write transaction."""
        clean_name = vendor_name.strip()
        if not clean_name or len(compact_vendor_token(clean_name)) < 2:
            return None
        ts = now or _now_iso()
        clean_gstin = vendor_gstin.strip().upper()
        if clean_gstin and not validate_gstin(clean_gstin).valid:
            clean_gstin = ""
        norm_compact = compact_vendor_token(clean_name)
        vkey = vendor_memory_key(clean_name, clean_gstin)

        existing = conn.execute(
            "SELECT * FROM vendor_memory WHERE company_id = ? AND vendor_key = ?",
            (company_id, vkey),
        ).fetchone()
        if existing is None and clean_gstin and norm_compact:
            existing = conn.execute(
                """
                SELECT * FROM vendor_memory
                WHERE company_id = ? AND vendor_gstin = '' AND vendor_name_norm = ?
                LIMIT 1
                """,
                (company_id, norm_compact),
            ).fetchone()
        if existing is None and not clean_gstin and norm_compact:
            existing = conn.execute(
                """
                SELECT * FROM vendor_memory
                WHERE company_id = ? AND vendor_name_norm = ?
                LIMIT 1
                """,
                (company_id, norm_compact),
            ).fetchone()

        prev = _row_to_vendor_memory(existing) if existing is not None else None
        if prev is not None and prev.source == "manual":
            # The founder typed this rule. One different bill must not quietly change it.
            expense_category = None
            rcm_choice = prev.rcm_choice if prev.rcm_choice is not None else rcm_choice
            default_hsn_or_sac = prev.default_hsn_or_sac or default_hsn_or_sac
        final_cat = expense_category if expense_category is not None else (prev.expense_category if prev else None)
        final_claim = claim_credit
        if expense_category is None and prev is not None:
            final_claim = prev.claim_credit
        final_rcm = rcm_choice if rcm_choice is not None else (prev.rcm_choice if prev else None)
        final_hsn = default_hsn_or_sac.strip() or (prev.default_hsn_or_sac if prev else "")
        final_tds_app = (
            tds_applicable
            if tds_applicable is not None
            else (prev.tds_applicable if prev else False)
        )
        final_tds_sec = tds_section if tds_section is not None else (prev.tds_section if prev else None)
        final_tds_ded = (
            tds_deductee_type
            if tds_deductee_type is not None
            else (prev.tds_deductee_type if prev else None)
        )
        final_gstin = clean_gstin or (prev.vendor_gstin if prev else "")
        final_pan = vendor_pan.strip().upper() or (prev.vendor_pan if prev else "")
        if not final_pan and len(final_gstin) == 15:
            final_pan = final_gstin[2:12]
        final_vkey = vendor_memory_key(clean_name, final_gstin)
        keep_custom = (
            prev.friendly_label
            if (prev is not None and prev.source == "manual" and prev.friendly_label.strip())
            else friendly_label
        )
        final_label = describe_vendor_handling(
            expense_category=final_cat,
            claim_credit=final_claim,
            rcm_choice=final_rcm,
            tds_applicable=final_tds_app,
            tds_section=final_tds_sec,
            custom_label=keep_custom,
        )

        if prev is not None:
            conn.execute(
                """
                UPDATE vendor_memory
                SET vendor_key = ?,
                    vendor_gstin = ?,
                    vendor_name = ?,
                    vendor_name_norm = ?,
                    friendly_label = ?,
                    expense_category = ?,
                    claim_credit = ?,
                    rcm_choice = ?,
                    default_hsn_or_sac = ?,
                    tds_applicable = ?,
                    tds_section = ?,
                    tds_deductee_type = ?,
                    vendor_pan = ?,
                    last_bill_id = ?,
                    updated_at = ?
                WHERE memory_id = ? AND company_id = ?
                """,
                (
                    final_vkey,
                    final_gstin,
                    clean_name,
                    norm_compact,
                    final_label,
                    final_cat.value if final_cat else "",
                    1 if final_claim else 0,
                    final_rcm.value if final_rcm else "",
                    final_hsn,
                    1 if final_tds_app else 0,
                    final_tds_sec.value if final_tds_sec else "",
                    final_tds_ded.value if final_tds_ded else "",
                    final_pan,
                    last_bill_id.strip() or prev.last_bill_id,
                    ts,
                    prev.memory_id,
                    company_id,
                ),
            )
            mem_id = prev.memory_id
        else:
            mem_id = _new_uuid_id("vm")
            conn.execute(
                """
                INSERT INTO vendor_memory (
                    memory_id, company_id, vendor_key, vendor_gstin,
                    vendor_name, vendor_name_norm, friendly_label,
                    expense_category, claim_credit, rcm_choice,
                    default_hsn_or_sac, tds_applicable, tds_section,
                    tds_deductee_type, vendor_pan, auto_confirm,
                    times_applied, last_bill_id, source, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, ?, 'learned', ?, ?)
                """,
                (
                    mem_id,
                    company_id,
                    final_vkey,
                    final_gstin,
                    clean_name,
                    norm_compact,
                    final_label,
                    final_cat.value if final_cat else "",
                    1 if final_claim else 0,
                    final_rcm.value if final_rcm else "",
                    final_hsn,
                    1 if final_tds_app else 0,
                    final_tds_sec.value if final_tds_sec else "",
                    final_tds_ded.value if final_tds_ded else "",
                    final_pan,
                    last_bill_id.strip(),
                    ts,
                    ts,
                ),
            )
        row = conn.execute(
            "SELECT * FROM vendor_memory WHERE memory_id = ?", (mem_id,)
        ).fetchone()
        return _row_to_vendor_memory(row) if row is not None else None

    def list_vendor_memory(
        self,
        *,
        company_id: str | None = None,
        query: str = "",
    ) -> list[VendorMemoryRecord]:
        clean_q = query.strip().lower()
        with self._db._connect() as conn:
            cid = self._db._resolve_company_id(conn, company_id)
            rows = conn.execute(
                """
                SELECT * FROM vendor_memory
                WHERE company_id = ?
                ORDER BY updated_at DESC, vendor_name ASC
                """,
                (cid,),
            ).fetchall()
        records = [_row_to_vendor_memory(r) for r in rows]
        if not clean_q:
            return records
        return [
            rec
            for rec in records
            if clean_q in rec.vendor_name.lower()
            or clean_q in rec.vendor_gstin.lower()
            or clean_q in rec.friendly_label.lower()
        ]

    def match_vendor_memory(
        self,
        *,
        vendor_name: str = "",
        vendor_gstin: str = "",
        company_id: str | None = None,
    ) -> tuple[VendorMemoryRecord | None, str]:
        records = self.list_vendor_memory(company_id=company_id)
        return match_vendor_memory(vendor_name, vendor_gstin, records)

    def increment_vendor_memory_applied(
        self,
        memory_id: str,
        *,
        company_id: str | None = None,
    ) -> None:
        clean_id = memory_id.strip()
        if not clean_id:
            return
        with self._db._write_tx() as conn:
            cid = self._db._resolve_company_id(conn, company_id)
            conn.execute(
                """
                UPDATE vendor_memory
                SET times_applied = times_applied + 1
                WHERE memory_id = ? AND company_id = ?
                """,
                (clean_id, cid),
            )

    def delete_vendor_memory(
        self,
        memory_id: str,
        *,
        company_id: str | None = None,
        actor: str = "founder",
    ) -> bool:
        clean_id = memory_id.strip()
        if not clean_id:
            return False
        now = _now_iso()
        with self._db._write_tx() as conn:
            cid = self._db._resolve_company_id(conn, company_id)
            row = conn.execute(
                "SELECT vendor_name FROM vendor_memory WHERE memory_id = ? AND company_id = ?",
                (clean_id, cid),
            ).fetchone()
            if row is None:
                return False
            conn.execute(
                "DELETE FROM vendor_memory WHERE memory_id = ? AND company_id = ?",
                (clean_id, cid),
            )
            self._db._insert_audit(
                conn,
                company_id=cid,
                entity_type="vendor_memory",
                entity_id=clean_id,
                action="vendor_memory_deleted",
                actor=actor,
                detail=f"Forgot vendor memory rule for {row['vendor_name']}.",
                created_at=now,
            )
            return True

    # ------------------------------------------------------------------
    # Batch Vendor Reminder Nudge Log
    # ------------------------------------------------------------------

    def record_vendor_nudges(
        self,
        items: Sequence[VendorNudgeLogItemRequest],
        *,
        company_id: str | None = None,
        actor: str = "founder",
    ) -> list[VendorNudgeLogRecord]:
        if not items:
            return []
        now = _now_iso()
        created: list[VendorNudgeLogRecord] = []
        with self._db._write_tx() as conn:
            cid = self._db._resolve_company_id(conn, company_id)
            for item in items:
                nudge_id = _new_uuid_id("nudge")
                period = normalize_return_period(item.return_period) if item.return_period.strip() else ""
                vendor_gstin = item.vendor_gstin.strip().upper()
                vendor_name = item.vendor_name.strip()
                invoice_no = item.invoice_no.strip()
                stuck = str(_q(item.stuck_itc))
                conn.execute(
                    """
                    INSERT INTO vendor_nudge_log (
                        nudge_id, company_id, return_period, vendor_gstin,
                        vendor_name, invoice_no, channel, recipient_contact,
                        stuck_itc, status, note, nudged_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'sent', ?, ?)
                    """,
                    (
                        nudge_id,
                        cid,
                        period,
                        vendor_gstin,
                        vendor_name,
                        invoice_no,
                        item.channel.value,
                        item.recipient_contact.strip(),
                        stuck,
                        item.note.strip(),
                        now,
                    ),
                )
                row = conn.execute(
                    "SELECT * FROM vendor_nudge_log WHERE nudge_id = ?", (nudge_id,)
                ).fetchone()
                if row is not None:
                    created.append(_row_to_nudge_log(row))
            self._db._insert_audit(
                conn,
                company_id=cid,
                entity_type="vendor_nudge",
                entity_id=created[0].nudge_id if created else "batch",
                action="vendor_nudges_logged",
                actor=actor,
                detail=f"Logged {len(created)} supplier reminder nudge(s).",
                created_at=now,
            )
        return created

    def list_vendor_nudge_logs(
        self,
        *,
        company_id: str | None = None,
        return_period: str = "",
        limit: int = 500,
    ) -> list[VendorNudgeLogRecord]:
        clean_period = normalize_return_period(return_period) if return_period.strip() else ""
        with self._db._connect() as conn:
            cid = self._db._resolve_company_id(conn, company_id)
            if clean_period:
                rows = conn.execute(
                    """
                    SELECT * FROM vendor_nudge_log
                    WHERE company_id = ? AND return_period = ?
                    ORDER BY nudged_at DESC, rowid DESC
                    LIMIT ?
                    """,
                    (cid, clean_period, max(1, min(int(limit), 2000))),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM vendor_nudge_log
                    WHERE company_id = ?
                    ORDER BY nudged_at DESC, rowid DESC
                    LIMIT ?
                    """,
                    (cid, max(1, min(int(limit), 2000))),
                ).fetchall()
        return [_row_to_nudge_log(r) for r in rows]

    def delete_vendor_nudge_log(
        self,
        nudge_id: str,
        *,
        company_id: str | None = None,
    ) -> bool:
        clean_id = nudge_id.strip()
        if not clean_id:
            return False
        with self._db._write_tx() as conn:
            cid = self._db._resolve_company_id(conn, company_id)
            cur = conn.execute(
                "DELETE FROM vendor_nudge_log WHERE nudge_id = ? AND company_id = ?",
                (clean_id, cid),
            )
            return int(cur.rowcount or 0) > 0

    # ------------------------------------------------------------------
    # Proactive 5-Day Deadline Nudge Dismissals / Snoozes
    # ------------------------------------------------------------------

    def dismiss_deadline_nudge(
        self,
        nudge_key: str,
        *,
        mode: str = "snooze_1d",
        as_of: date | None = None,
        company_id: str | None = None,
    ) -> str:
        clean_key = nudge_key.strip()
        if not clean_key:
            raise ValueError("nudge_key is required.")
        today = as_of or default_today_ist()
        if mode == "done_for_month":
            until_date = today + timedelta(days=45)
        else:
            until_date = today + timedelta(days=1)
        until_iso = until_date.isoformat()
        now = _now_iso()
        with self._db._write_tx() as conn:
            cid = self._db._resolve_company_id(conn, company_id)
            conn.execute(
                """
                INSERT INTO deadline_nudge_dismissals (
                    company_id, nudge_key, dismissed_until, dismissed_at
                ) VALUES (?, ?, ?, ?)
                ON CONFLICT(company_id, nudge_key) DO UPDATE SET
                    dismissed_until = excluded.dismissed_until,
                    dismissed_at = excluded.dismissed_at
                """,
                (cid, clean_key, until_iso, now),
            )
        return until_iso

    def list_deadline_nudge_dismissals(
        self,
        *,
        company_id: str | None = None,
    ) -> dict[str, str]:
        with self._db._connect() as conn:
            cid = self._db._resolve_company_id(conn, company_id)
            rows = conn.execute(
                "SELECT nudge_key, dismissed_until FROM deadline_nudge_dismissals WHERE company_id = ?",
                (cid,),
            ).fetchall()
        return {str(r["nudge_key"]): str(r["dismissed_until"]) for r in rows}
