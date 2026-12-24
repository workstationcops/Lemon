"""Lemon D2C OS SQLite repository: Workspace state, seed/reset, and backup/restore repository.

Pure deterministic stdlib sqlite3 persistence: zero AI imports and exact Decimal only.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import tempfile
import zipfile

from collections.abc import Sequence
from datetime import date, datetime, timezone
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from typing import Any

from src.db.auto_backups import BackupFailedError, find_auto_backup
from src.db.base import MAX_BACKUP_ZIP_BYTES, ZERO, _new_id, _new_uuid_id, _now_iso, read_saved
from src.db.base import DatabaseCore
from src.db.gstr2b_check import bills_signature, gstr2b_snapshot, refresh_outdated_gstr2b_check
from src.db.migrations import DEFAULT_COMPANY_ID, LATEST_SCHEMA_VERSION, create_db_snapshot, date_to_indian_fy, date_to_return_period, get_schema_version, insert_blank_company, normalize_return_period, run_migrations
from src.db.sample_company import (
    SAMPLE_BRAND_NAME,
    SAMPLE_ENTITY_TYPE,
    SAMPLE_GSTIN,
    SAMPLE_STATE,
    SAMPLE_TURNOVER,
    assign_sample_bill_ids,
    find_sample_entries,
    has_any_books,
    has_founder_books,
    is_sample_company,
    sample_brand_profile,
)
from src.db.sales_rows import store_sales_order, store_sales_settlement, store_sales_shipment
from src.engine.gst import _q
from src.engine.gstr2b import reconcile_gstr2b
from src.engine.purchase_bills import reconcile_purchase_bill_batch
from src.ingest.gstr2b_json import parse_gstr2b_json
from src.ingest.shopify_csv import normalize_order_id
from src.schemas import AuditEventRecord, BrandProfile, ChatCitation, ChatMessageRecord, PurchaseBillDraft, RazorpaySettlement, SafeEndState, SalesReconSummary, ShiprocketShipment, ShopifyOrder, StoredPurchaseBill, WorkspaceGSTR2BSnapshot, WorkspaceSalesSnapshot, WorkspaceStateResponse, default_return_period, default_today_ist


class WorkspaceRepository:

    """Workspace state, seed/reset, and backup/restore repository."""



    def __init__(self, db: DatabaseCore) -> None:
        self._db = db



    def read_workspace_state_conn(
        self,
        conn: sqlite3.Connection,
        *,
        company_id: str,
        return_period: str = "",
        notice: str = "",
    ) -> WorkspaceStateResponse:
        profile = self._db._read_brand_profile(conn, company_id=company_id)
        active_is_sample = is_sample_company(conn, company_id)
        sample_entries_count = (
            0 if active_is_sample else find_sample_entries(conn, company_id).count
        )
        available_periods = self._db._list_return_periods_conn(conn, company_id)
        drafts_with_meta = self._db._load_drafts_with_meta(
            conn,
            company_id=company_id,
            return_period=return_period,
        )
        drafts = [d for _, d, _, _, _, _ in drafts_with_meta]
        doc_ids = {
            str(r["bill_id"])
            for r in conn.execute(
                "SELECT bill_id FROM bill_documents WHERE company_id = ?",
                (company_id,),
            ).fetchall()
        }

        batch = reconcile_purchase_bill_batch(
            drafts,
            brand_state=profile.brand_state,
            brand_gstin=profile.brand_gstin,
            booking_date=default_today_ist(),
        )
        pending_bills: list[StoredPurchaseBill] = []
        verified_bills: list[StoredPurchaseBill] = []
        for (_, draft, updated_at, bill_cid, bill_period, bill_fy), res in zip(
            drafts_with_meta, batch.bills, strict=True
        ):
            stored = StoredPurchaseBill(
                bill_id=res.bill_id,
                draft=draft,
                result=res,
                has_document=res.bill_id in doc_ids,
                updated_at=updated_at,
                company_id=bill_cid,
                return_period=bill_period,
                invoice_fy=bill_fy,
            )
            if res.safe_end_state == SafeEndState.AUTO_VERIFIED:
                verified_bills.append(stored)
            else:
                pending_bills.append(stored)

        dr_total = sum((p.dr for p in batch.trial_balance), ZERO)
        cr_total = sum((p.cr for p in batch.trial_balance), ZERO)
        books_balanced = dr_total == cr_total

        sales_snap: WorkspaceSalesSnapshot | None = None
        if return_period:
            s_row = conn.execute(
                "SELECT * FROM sales_recon_runs WHERE company_id = ? AND return_period = ? ORDER BY rowid DESC LIMIT 1",
                (company_id, return_period),
            ).fetchone()
        else:
            s_row = conn.execute(
                "SELECT * FROM sales_recon_runs WHERE company_id = ? ORDER BY rowid DESC LIMIT 1",
                (company_id,),
            ).fetchone()
        if s_row is not None:
            summary = read_saved(SalesReconSummary, str(s_row["summary_json"]), "sales month")
            sales_snap = WorkspaceSalesSnapshot(
                run_id=str(s_row["run_id"]),
                recon_date=date.fromisoformat(str(s_row["recon_date"])),
                seller_state=str(s_row["seller_state"]),
                safe_end_state=summary.safe_end_state,
                net_gst_sales_total=_q(summary.net_gst_sales_total),
                rto_credit_notes_total=_q(summary.rto_credit_notes_total),
                cod_pending_total=_q(summary.cod_pending_total),
                weight_discrepancy_total=_q(summary.weight_discrepancy_total),
                bank_received_total=_q(Decimal(str(s_row["bank_received_total"]))),
                exceptions_count=len(summary.exceptions),
                exceptions=summary.exceptions,
                created_at=str(s_row["created_at"]),
                company_id=str(s_row["company_id"]),
                return_period=str(s_row["return_period"]),
            )

        g2b_snap: WorkspaceGSTR2BSnapshot | None = None
        if return_period:
            g_row = conn.execute(
                "SELECT * FROM gstr2b_recon_runs WHERE company_id = ? AND return_period = ? ORDER BY rowid DESC LIMIT 1",
                (company_id, return_period),
            ).fetchone()
        else:
            g_row = conn.execute(
                "SELECT * FROM gstr2b_recon_runs WHERE company_id = ? ORDER BY rowid DESC LIMIT 1",
                (company_id,),
            ).fetchone()
        if g_row is not None:
            g2b_snap = gstr2b_snapshot(g_row)

        chat_rows = conn.execute(
            """
            SELECT * FROM (
                SELECT * FROM chat_messages WHERE company_id = ? ORDER BY seq_order DESC LIMIT 50
            ) sub ORDER BY seq_order ASC
            """,
            (company_id,),
        ).fetchall()
        chat_messages = tuple(
            ChatMessageRecord(
                msg_id=str(r["msg_id"]),
                role=str(r["role"]),
                content=str(r["content"]),
                mode=str(r["mode"]),
                citations=tuple(
                    ChatCitation.model_validate(item)
                    for item in json.loads(str(r["citations_json"]))
                ),
                ai_cost_inr=_q(Decimal(str(r["ai_cost_inr"]))),
                created_at=str(r["created_at"]),
            )
            for r in chat_rows
        )

        audit_rows = conn.execute(
            "SELECT * FROM audit_events WHERE company_id = ? ORDER BY seq_order DESC LIMIT 30",
            (company_id,),
        ).fetchall()
        audit_events = tuple(
            AuditEventRecord(
                event_id=str(r["event_id"]),
                entity_type=str(r["entity_type"]),
                entity_id=str(r["entity_id"]),
                action=str(r["action"]),
                actor=str(r["actor"]),
                detail=str(r["detail"]),
                created_at=str(r["created_at"]),
            )
            for r in audit_rows
        )

        seeded = self._db._is_sample_mode(conn, company_id=company_id)

        states_present = [batch.safe_end_state]
        if sales_snap is not None:
            states_present.append(sales_snap.safe_end_state)
        if g2b_snap is not None:
            states_present.append(g2b_snap.safe_end_state)

        if not books_balanced or SafeEndState.HARD_INTEGRITY_BLOCK in states_present:
            overall_state = SafeEndState.HARD_INTEGRITY_BLOCK
        elif SafeEndState.NEEDS_REVIEW in states_present:
            overall_state = SafeEndState.NEEDS_REVIEW
        else:
            overall_state = SafeEndState.AUTO_VERIFIED

        return WorkspaceStateResponse(
            safe_end_state=overall_state,
            db_engine="sqlite_local",
            seeded=seeded,
            is_sample_company=active_is_sample,
            sample_entries_count=sample_entries_count,
            notice=notice,
            active_company_id=company_id,
            active_return_period=return_period,
            available_return_periods=tuple(available_periods),
            schema_version=self._db.schema_version,
            brand_profile=profile,
            total_bills=batch.total_bills,
            auto_verified_bills_count=batch.auto_verified_count,
            pending_approval_count=batch.needs_review_count + batch.hard_blocked_count,
            hard_blocked_bills_count=batch.hard_blocked_count,
            verified_goods_itc=_q(batch.verified_goods_itc),
            verified_services_itc=_q(batch.verified_services_itc),
            verified_rcm_igst_payable=_q(batch.verified_rcm_igst_payable),
            pending_review_itc=_q(batch.pending_review_itc),
            blocked_sec_17_5_itc=_q(batch.blocked_sec_17_5_itc),
            books_balanced=books_balanced,
            trial_balance=batch.trial_balance,
            pending_bills=tuple(pending_bills),
            verified_bills=tuple(verified_bills),
            latest_sales_recon=sales_snap,
            latest_gstr2b_recon=g2b_snap,
            chat_messages=chat_messages,
            audit_events=audit_events,
        )



    def get_workspace_state(
        self,
        *,
        company_id: str | None = None,
        return_period: str | None = None,
    ) -> WorkspaceStateResponse:
        norm_period = normalize_return_period(return_period)
        refresh_outdated_gstr2b_check(
            self._db, company_id=company_id, return_period=norm_period
        )
        with self._db._connect() as conn:
            cid = self._db._resolve_company_id(conn, company_id)
            return self.read_workspace_state_conn(
                conn,
                company_id=cid,
                return_period=norm_period,
            )



    def _snapshot_or_fail(self, reason: str) -> Path:
        try:
            snapshot = create_db_snapshot(
                self._db.db_path,
                reason=reason,
                from_version=get_schema_version(self._db.db_path),
                to_version=LATEST_SCHEMA_VERSION,
            )
        except Exception as exc:
            raise BackupFailedError(
                "Could not save an automatic backup before changing your books. "
                "Nothing was changed."
            ) from exc
        if snapshot is None:
            raise BackupFailedError(
                "Could not save an automatic backup before changing your books. "
                "Nothing was changed."
            )
        return snapshot

    def reset_preview(self, *, company_id: str | None = None) -> dict[str, Any]:
        """Count what a reset would remove from the active company before asking to confirm."""
        with self._db._connect() as conn:
            cid = self._db._resolve_company_id(conn, company_id)
            profile = self._db._read_brand_profile(conn, company_id=cid)

            def _count(sql: str) -> int:
                row = conn.execute(sql, (cid,)).fetchone()
                return int(row[0]) if row is not None else 0

            return {
                "company_id": cid,
                "company_name": profile.brand_name,
                "bills": _count("SELECT COUNT(*) FROM purchase_bills WHERE company_id = ?"),
                "bill_files": _count("SELECT COUNT(*) FROM bill_documents WHERE company_id = ?"),
                "sales_months": _count(
                    "SELECT COUNT(*) FROM sales_recon_runs WHERE company_id = ?"
                ),
                "gstr2b_runs": _count(
                    "SELECT COUNT(*) FROM gstr2b_recon_runs WHERE company_id = ?"
                ),
                "chat_messages": _count(
                    "SELECT COUNT(*) FROM chat_messages WHERE company_id = ?"
                ),
                "tds_entries": _count(
                    "SELECT COUNT(*) FROM tds_register_entries WHERE company_id = ?"
                ),
            }

    def reset_workspace(
        self,
        *,
        company_id: str | None = None,
        actor: str = "founder",
    ) -> WorkspaceStateResponse:
        """Snapshot first, then clear only the active company's books while keeping its identity."""
        with self._db._connect() as conn:
            preview_cid = self._db._resolve_company_id(conn, company_id)
        snapshot = self._snapshot_or_fail("before_reset")
        now = _now_iso()
        resolved_cid = preview_cid
        with self._db._write_tx() as conn:
            cid = self._db._resolve_company_id(conn, company_id)
            resolved_cid = cid
            for sql in (
                "DELETE FROM purchase_bills WHERE company_id = ?",
                "DELETE FROM sales_recon_runs WHERE company_id = ?",
                "DELETE FROM gstr2b_recon_runs WHERE company_id = ?",
                "DELETE FROM chat_messages WHERE company_id = ?",
                "DELETE FROM gmail_synced_attachments WHERE company_id = ?",
                "DELETE FROM bill_documents WHERE company_id = ?",
                "DELETE FROM browser_sessions WHERE company_id = ?",
                "DELETE FROM sku_hsn_overrides WHERE company_id = ?",
                "DELETE FROM credit_note_sequences WHERE company_id = ?",
                "DELETE FROM electronic_credit_ledger_opening WHERE company_id = ?",
                "DELETE FROM tds_register_entries WHERE company_id = ?",
                "DELETE FROM tds_vendor_fy_totals WHERE company_id = ?",
                "DELETE FROM sales_order_fixes WHERE company_id = ?",
                "DELETE FROM sales_credit_note_numbers WHERE company_id = ?",
                "DELETE FROM sales_invoice_mappings WHERE company_id = ?",
                "DELETE FROM vendor_memory WHERE company_id = ?",
                "DELETE FROM vendor_nudge_log WHERE company_id = ?",
                "DELETE FROM deadline_nudge_dismissals WHERE company_id = ?",
                "DELETE FROM reading_cache WHERE company_id = ?",
                "DELETE FROM catalog_checks WHERE company_id = ?",
            ):
                conn.execute(sql, (cid,))
            self._db._set_sample_mode(conn, False, company_id=cid)
            self._db._insert_audit(
                conn,
                company_id=cid,
                entity_type="workspace",
                entity_id=cid,
                action="workspace_reset",
                actor=actor,
                detail=(
                    "Cleared saved books for this company only. Automatic backup saved as "
                    f"{snapshot.name}."
                ),
                created_at=now,
            )
        return self.get_workspace_state(company_id=resolved_cid)



    def erase_preview(self) -> dict[str, Any]:
        """Count the founder's own entries that erasing everything would remove.

        The sample brand goes too, but its rows are not the founder's, so they are not counted.
        """
        with self._db._connect() as conn:
            sample_ids = {
                str(row["company_id"])
                for row in conn.execute(
                    "SELECT company_id FROM companies WHERE is_sample = 1"
                ).fetchall()
            }

            def _count(sql: str) -> int:
                return sum(
                    int(row[1])
                    for row in conn.execute(sql).fetchall()
                    if str(row[0]) not in sample_ids
                )

            names = [
                str(row["brand_name"]).strip()
                for row in conn.execute(
                    "SELECT brand_name FROM companies WHERE is_sample = 0 "
                    "ORDER BY created_at, company_id"
                ).fetchall()
            ]
            return {
                "company_names": [name for name in names if name],
                "bills": _count(
                    "SELECT company_id, COUNT(*) FROM purchase_bills GROUP BY company_id"
                ),
                "sales_months": _count(
                    "SELECT company_id, COUNT(DISTINCT return_period) FROM sales_recon_runs "
                    "GROUP BY company_id"
                ),
                "bank_statements": _count(
                    "SELECT company_id, COUNT(*) FROM bank_recon_runs GROUP BY company_id"
                ),
                "marketplace_uploads": _count(
                    "SELECT company_id, COUNT(*) FROM marketplace_sales_runs GROUP BY company_id"
                ),
                "tds_entries": _count(
                    "SELECT company_id, COUNT(*) FROM tds_register_entries GROUP BY company_id"
                ),
                "chat_messages": _count(
                    "SELECT company_id, COUNT(*) FROM chat_messages GROUP BY company_id"
                ),
            }

    def erase_everything(self, *, actor: str = "founder") -> str:
        """Snapshot first, then empty every table, as on a new install. Returns the copy's name."""
        snapshot = self._snapshot_or_fail("before_erase")
        now = _now_iso()
        with self._db._write_tx() as conn:
            conn.execute("PRAGMA defer_foreign_keys=ON")
            # Read the table list from the database, so a table added later is erased too.
            tables = [
                str(row[0])
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table' "
                    "AND name NOT LIKE 'sqlite_%' AND name != 'schema_migrations'"
                ).fetchall()
            ]
            for table in tables:
                conn.execute(f'DELETE FROM "{table}"')  # noqa: S608 - the database's own names
            insert_blank_company(conn, now)
            self._activate_company_meta(conn, DEFAULT_COMPANY_ID)
            self._db._insert_audit(
                conn,
                company_id=DEFAULT_COMPANY_ID,
                entity_type="workspace",
                entity_id=DEFAULT_COMPANY_ID,
                action="workspace_erased",
                actor=actor,
                detail=f"Erased everything. Safety copy saved as {snapshot.name}.",
                created_at=now,
            )
        return snapshot.name



    def _set_meta(self, conn: sqlite3.Connection, key: str, value: str) -> None:
        conn.execute(
            """
            INSERT INTO workspace_meta (meta_key, meta_value) VALUES (?, ?)
            ON CONFLICT(meta_key) DO UPDATE SET meta_value = excluded.meta_value
            """,
            (key, value),
        )

    def _activate_company_meta(self, conn: sqlite3.Connection, cid: str) -> None:
        self._set_meta(conn, "active_company_id", cid)

    def _ensure_sample_company_row(self, conn: sqlite3.Connection, now: str) -> str:
        row = conn.execute(
            "SELECT company_id FROM companies WHERE is_sample = 1 "
            "ORDER BY created_at ASC, company_id ASC LIMIT 1"
        ).fetchone()
        if row is not None:
            return str(row["company_id"])
        cid = _new_uuid_id("sample")
        profile = sample_brand_profile()
        conn.execute(
            """
            INSERT INTO companies (
                company_id, brand_name, gstin, state_code, entity_type,
                prior_fy_turnover_inr, fy_start_month, is_active, is_sample,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, 4, 1, 1, ?, ?)
            """,
            (
                cid,
                profile.brand_name,
                profile.brand_gstin,
                profile.brand_state,
                profile.entity_type.value,
                str(profile.prior_fy_turnover_inr),
                now,
                now,
            ),
        )
        conn.execute(
            """
            INSERT INTO brand_profile (
                brand_id, brand_name, brand_gstin, brand_state,
                entity_type, prior_fy_turnover_inr, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(brand_id) DO UPDATE SET
                brand_name = excluded.brand_name,
                brand_gstin = excluded.brand_gstin,
                brand_state = excluded.brand_state,
                entity_type = excluded.entity_type,
                prior_fy_turnover_inr = excluded.prior_fy_turnover_inr,
                updated_at = excluded.updated_at
            """,
            (
                cid,
                profile.brand_name,
                profile.brand_gstin,
                profile.brand_state,
                profile.entity_type.value,
                str(profile.prior_fy_turnover_inr),
                now,
            ),
        )
        return cid

    def _apply_sample_identity(self, conn: sqlite3.Connection, cid: str, now: str) -> BrandProfile:
        conn.execute(
            """
            UPDATE companies
            SET brand_name = ?, gstin = ?, state_code = ?, entity_type = ?,
                prior_fy_turnover_inr = ?, is_sample = 1, updated_at = ?
            WHERE company_id = ?
            """,
            (
                SAMPLE_BRAND_NAME,
                SAMPLE_GSTIN,
                SAMPLE_STATE,
                SAMPLE_ENTITY_TYPE,
                SAMPLE_TURNOVER,
                now,
                cid,
            ),
        )
        conn.execute(
            """
            INSERT INTO brand_profile (
                brand_id, brand_name, brand_gstin, brand_state,
                entity_type, prior_fy_turnover_inr, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(brand_id) DO UPDATE SET
                brand_name = excluded.brand_name,
                brand_gstin = excluded.brand_gstin,
                brand_state = excluded.brand_state,
                entity_type = excluded.entity_type,
                prior_fy_turnover_inr = excluded.prior_fy_turnover_inr,
                updated_at = excluded.updated_at
            """,
            (
                cid,
                SAMPLE_BRAND_NAME,
                SAMPLE_GSTIN,
                SAMPLE_STATE,
                SAMPLE_ENTITY_TYPE,
                SAMPLE_TURNOVER,
                now,
            ),
        )
        conn.execute("DELETE FROM company_gstins WHERE company_id = ?", (cid,))
        conn.execute(
            """
            INSERT INTO company_gstins (
                gstin_id, company_id, gstin, state_code, label, is_primary, created_at
            ) VALUES (?, ?, ?, ?, 'Primary', 1, ?)
            """,
            (_new_uuid_id("gstin"), cid, SAMPLE_GSTIN, SAMPLE_STATE, now),
        )
        return sample_brand_profile().model_copy(
            update={"brand_id": cid, "updated_at": now}
        )

    def _seed_company_rows(
        self,
        conn: sqlite3.Connection,
        *,
        cid: str,
        brand_profile: BrandProfile,
        bills: list[PurchaseBillDraft],
        sales_summary: SalesReconSummary,
        sales_recon_date: date,
        gstr2b_json: str,
        booking_date: date,
        actor: str,
        now: str,
        orders: Sequence[ShopifyOrder] = (),
        shipments: Sequence[ShiprocketShipment] = (),
        settlements: Sequence[RazorpaySettlement] = (),
    ) -> None:
        for sql in (
            "DELETE FROM purchase_bills WHERE company_id = ?",
            "DELETE FROM sales_recon_runs WHERE company_id = ?",
            "DELETE FROM gstr2b_recon_runs WHERE company_id = ?",
            "DELETE FROM chat_messages WHERE company_id = ?",
            "DELETE FROM audit_events WHERE company_id = ?",
            "DELETE FROM gmail_synced_attachments WHERE company_id = ?",
            "DELETE FROM bill_documents WHERE company_id = ?",
            "DELETE FROM browser_sessions WHERE company_id = ?",
            "DELETE FROM sku_hsn_overrides WHERE company_id = ?",
            "DELETE FROM credit_note_sequences WHERE company_id = ?",
            "DELETE FROM electronic_credit_ledger_opening WHERE company_id = ?",
            "DELETE FROM tds_register_entries WHERE company_id = ?",
            "DELETE FROM tds_vendor_fy_totals WHERE company_id = ?",
            "DELETE FROM sales_order_fixes WHERE company_id = ?",
            "DELETE FROM sales_credit_note_numbers WHERE company_id = ?",
            "DELETE FROM sales_orders WHERE company_id = ?",
            "DELETE FROM sales_shipments WHERE company_id = ?",
            "DELETE FROM sales_settlements WHERE company_id = ?",
            "DELETE FROM bank_recon_runs WHERE company_id = ?",
            "DELETE FROM marketplace_sales_runs WHERE company_id = ?",
            "DELETE FROM sales_invoice_mappings WHERE company_id = ?",
            "DELETE FROM vendor_memory WHERE company_id = ?",
            "DELETE FROM vendor_nudge_log WHERE company_id = ?",
            "DELETE FROM deadline_nudge_dismissals WHERE company_id = ?",
            "DELETE FROM reading_cache WHERE company_id = ?",
            "DELETE FROM catalog_checks WHERE company_id = ?",
        ):
            conn.execute(sql, (cid,))

        profile = self._apply_sample_identity(conn, cid, now)
        fy_start = self._db._read_company_fy_start(conn, cid)
        sample_bills = assign_sample_bill_ids(conn, bills)
        batch = reconcile_purchase_bill_batch(
            sample_bills,
            brand_state=profile.brand_state,
            brand_gstin=profile.brand_gstin,
            booking_date=booking_date,
        )
        base_sort = self._db._next_seq(
            conn, "purchase_bills", "sort_order", company_id=cid
        ) - 1
        for idx, (draft, res) in enumerate(
            zip(sample_bills, batch.bills, strict=True), start=1
        ):
            ref_dt = draft.invoice_date or booking_date
            b_period = date_to_return_period(ref_dt)
            b_fy = date_to_indian_fy(ref_dt, fy_start_month=fy_start)
            conn.execute(
                """
                INSERT INTO purchase_bills (
                    bill_id, sort_order, company_id, return_period, vendor_gstin, invoice_fy,
                    draft_json, result_json, safe_end_state,
                    posted_to_ledger, founder_approved, vendor_name, invoice_no,
                    total_amount, taxable_value, cgst, sgst, igst,
                    eligible_goods_itc, eligible_services_itc, blocked_itc, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    res.bill_id,
                    base_sort + idx,
                    cid,
                    b_period,
                    draft.vendor_gstin.strip().upper(),
                    b_fy,
                    draft.model_copy(update={"bill_id": res.bill_id}).model_dump_json(),
                    res.model_dump_json(),
                    res.safe_end_state.value,
                    1 if res.posted_to_ledger else 0,
                    1 if draft.founder_approved else 0,
                    res.vendor_name,
                    res.invoice_no,
                    str(_q(res.total_amount)),
                    str(_q(res.taxable_value)),
                    str(_q(res.cgst)),
                    str(_q(res.sgst)),
                    str(_q(res.igst)),
                    str(_q(res.eligible_goods_itc)),
                    str(_q(res.eligible_services_itc)),
                    str(_q(res.blocked_itc)),
                    now,
                ),
            )

        bank_net = ZERO
        for posting in sales_summary.trial_balance:
            if posting.account == "Bank_Account":
                bank_net += posting.dr - posting.cr
        bank_received = _q(bank_net)
        sales_run_id = _new_id("SAL")
        sales_period = date_to_return_period(sales_recon_date)
        for order in orders:
            key = normalize_order_id(order.order_id)
            store_sales_order(conn, cid, sales_period, key, order, now)
        for shipment in shipments:
            key = normalize_order_id(shipment.order_id)
            store_sales_shipment(conn, cid, sales_period, key, shipment, now)
        for settlement in settlements:
            key = settlement.entity_id.strip().upper()
            store_sales_settlement(conn, cid, sales_period, key, settlement, now)
        conn.execute(
            """
            INSERT INTO sales_recon_runs (
                run_id, company_id, return_period, recon_date, seller_state, safe_end_state,
                net_gst_sales_total, cod_pending_total, bank_received_total,
                summary_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                sales_run_id,
                cid,
                sales_period,
                sales_recon_date.isoformat(),
                profile.brand_state,
                sales_summary.safe_end_state.value,
                str(_q(sales_summary.net_gst_sales_total)),
                str(_q(sales_summary.cod_pending_total)),
                str(bank_received),
                sales_summary.model_dump_json(),
                now,
            ),
        )

        doc = parse_gstr2b_json(gstr2b_json)
        recon = reconcile_gstr2b(
            doc,
            sample_bills,
            brand_state=profile.brand_state,
            brand_gstin=profile.brand_gstin,
            booking_date=booking_date,
            scope_to_return_period=True,
        )
        recon = recon.model_copy(update={"bills_signature": bills_signature(conn, cid)})
        g2b_run_id = _new_id("G2B")
        conn.execute(
            """
            INSERT INTO gstr2b_recon_runs (
                run_id, company_id, return_period, recipient_gstin, safe_end_state,
                safe_claimable_itc, at_risk_itc, gstr2b_json, recon_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                g2b_run_id,
                cid,
                recon.return_period or default_return_period(),
                recon.recipient_gstin or profile.brand_gstin,
                recon.safe_end_state.value,
                str(_q(recon.safe_claimable_itc_table_4a5)),
                str(_q(recon.at_risk_itc_missing_or_mismatch)),
                gstr2b_json,
                recon.model_dump_json(),
                now,
            ),
        )

        welcome_citations = (
            ChatCitation(
                label="Net GST Sales",
                value=f"Rs {sales_summary.net_gst_sales_total}",
                source="Sales Recon",
            ),
            ChatCitation(
                label="Safe GSTR-2B Credit",
                value=f"Rs {recon.safe_claimable_itc_table_4a5}",
                source="GSTR-2B",
            ),
            ChatCitation(
                label="Waiting in To-Do",
                value=f"{batch.needs_review_count} waiting",
                source="Bill Vault",
            ),
        )
        welcome_msg = (
            f"Saved Dec 2026 books for {profile.brand_name} ({profile.brand_state}). "
            f"You can claim Rs {recon.safe_claimable_itc_table_4a5} of GST credit from your suppliers. "
            f"Shiprocket still owes you Rs {sales_summary.cod_pending_total} of cash on delivery. "
            f"{batch.needs_review_count} bills wait for your yes in To-Do. "
            "Ask me anything about these books."
        )
        msg_seq = self._db._next_seq(conn, "chat_messages", "seq_order", company_id=cid)
        conn.execute(
            """
            INSERT INTO chat_messages (
                msg_id, seq_order, company_id, role, content, mode, citations_json, ai_cost_inr, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                _new_id("msg"),
                msg_seq,
                cid,
                "assistant",
                welcome_msg,
                "deterministic_grounded",
                json.dumps([c.model_dump(mode="json") for c in welcome_citations]),
                "0.00",
                now,
            ),
        )
        self._db._set_sample_mode(conn, True, company_id=cid)
        self._db._insert_audit(
            conn,
            company_id=cid,
            entity_type="workspace",
            entity_id=cid,
            action="workspace_seeded",
            actor=actor,
            detail=(
                f"Seeded {len(sample_bills)} purchase bills, Dec 2026 sales recon, and GSTR-2B recon into SQLite."
            ),
            created_at=now,
        )

    def seed_workspace(
        self,
        *,
        brand_profile: BrandProfile,
        bills: list[PurchaseBillDraft],
        sales_summary: SalesReconSummary,
        sales_recon_date: date,
        gstr2b_json: str,
        booking_date: date | None = None,
        company_id: str | None = None,
        actor: str = "founder",
    ) -> WorkspaceStateResponse:
        effective_booking_date = booking_date or default_today_ist()
        with self._db._connect() as conn:
            target_cid: str | None = None
            create_new = False
            mark_existing = False
            remember_prev: str | None = None
            if company_id is not None:
                explicit_cid = self._db._resolve_company_id(conn, company_id)
                if not is_sample_company(conn, explicit_cid):
                    raise ValueError(
                        "Sample books can only be loaded into the sample company, never over a real company."
                    )
                target_cid = explicit_cid
            else:
                active = self._db._resolve_company_id(conn, None)
                if is_sample_company(conn, active):
                    target_cid = active
                else:
                    row = conn.execute(
                        "SELECT brand_name, gstin FROM companies WHERE company_id = ?",
                        (active,),
                    ).fetchone()
                    g_count_row = conn.execute(
                        "SELECT COUNT(*) FROM company_gstins WHERE company_id = ?",
                        (active,),
                    ).fetchone()
                    is_empty = (
                        row is not None
                        and not str(row["brand_name"]).strip()
                        and not str(row["gstin"]).strip()
                        and (g_count_row is None or int(g_count_row[0]) == 0)
                        and not has_any_books(conn, active)
                    )
                    if is_empty:
                        target_cid = active
                        mark_existing = True
                    else:
                        create_new = True
                        remember_prev = active
            needs_backup = (
                target_cid is not None
                and is_sample_company(conn, target_cid)
                and has_founder_books(conn, target_cid)
            )
        if needs_backup:
            self._snapshot_or_fail("before_sample_refresh")

        now = _now_iso()
        resolved_cid = target_cid or ""
        with self._db._write_tx() as conn:
            if create_new:
                resolved_cid = self._ensure_sample_company_row(conn, now)
                if remember_prev:
                    self._set_meta(conn, "sample_previous_company_id", remember_prev)
                self._activate_company_meta(conn, resolved_cid)
            else:
                resolved_cid = self._db._resolve_company_id(conn, target_cid)
                if mark_existing:
                    conn.execute(
                        "UPDATE companies SET is_sample = 1, updated_at = ? WHERE company_id = ?",
                        (now, resolved_cid),
                    )
            self._seed_company_rows(
                conn,
                cid=resolved_cid,
                brand_profile=brand_profile,
                bills=bills,
                sales_summary=sales_summary,
                sales_recon_date=sales_recon_date,
                gstr2b_json=gstr2b_json,
                booking_date=effective_booking_date,
                actor=actor,
                now=now,
            )
        return self.get_workspace_state(company_id=resolved_cid)

    def seed_sample_workspace(
        self,
        *,
        brand_profile: BrandProfile,
        bills: list[PurchaseBillDraft],
        sales_summary: SalesReconSummary,
        sales_recon_date: date,
        gstr2b_json: str,
        orders: Sequence[ShopifyOrder] = (),
        shipments: Sequence[ShiprocketShipment] = (),
        settlements: Sequence[RazorpaySettlement] = (),
        booking_date: date | None = None,
        actor: str = "founder",
    ) -> WorkspaceStateResponse:
        """Create or refresh the one separate sample company, never touching real books."""
        effective_booking_date = booking_date or default_today_ist()
        with self._db._connect() as conn:
            active = self._db._resolve_company_id(conn, None)
            sample_row = conn.execute(
                "SELECT company_id FROM companies WHERE is_sample = 1 "
                "ORDER BY created_at ASC, company_id ASC LIMIT 1"
            ).fetchone()
            existing_sample = str(sample_row["company_id"]) if sample_row is not None else None
            remember_prev = active if not is_sample_company(conn, active) else None
            needs_backup = existing_sample is not None and has_founder_books(
                conn, existing_sample
            )
        if needs_backup:
            self._snapshot_or_fail("before_sample_refresh")

        now = _now_iso()
        resolved_cid = existing_sample or ""
        with self._db._write_tx() as conn:
            if existing_sample is None:
                resolved_cid = self._ensure_sample_company_row(conn, now)
            if remember_prev:
                self._set_meta(conn, "sample_previous_company_id", remember_prev)
            self._activate_company_meta(conn, resolved_cid)
            self._seed_company_rows(
                conn,
                cid=resolved_cid,
                brand_profile=brand_profile,
                bills=bills,
                sales_summary=sales_summary,
                sales_recon_date=sales_recon_date,
                gstr2b_json=gstr2b_json,
                booking_date=effective_booking_date,
                actor=actor,
                now=now,
                orders=orders,
                shipments=shipments,
                settlements=settlements,
            )
        return self.get_workspace_state(company_id=resolved_cid)

    def leave_sample_workspace(self, *, actor: str = "founder") -> WorkspaceStateResponse:
        """Switch back to the remembered real company (or a fresh empty one); delete nothing."""
        resolved_cid = DEFAULT_COMPANY_ID
        changed = False
        with self._db._write_tx() as conn:
            active = self._db._resolve_company_id(conn, None)
            resolved_cid = active
            if is_sample_company(conn, active):
                changed = True
                target: str | None = None
                prev_row = conn.execute(
                    "SELECT meta_value FROM workspace_meta WHERE meta_key = 'sample_previous_company_id'"
                ).fetchone()
                if prev_row is not None:
                    prev = str(prev_row["meta_value"]).strip()
                    comp = conn.execute(
                        "SELECT company_id FROM companies WHERE company_id = ? AND is_sample = 0",
                        (prev,),
                    ).fetchone()
                    if comp is not None:
                        target = str(comp["company_id"])
                if target is None:
                    rows = conn.execute(
                        "SELECT company_id FROM companies WHERE is_sample = 0 "
                        "ORDER BY created_at ASC, company_id ASC"
                    ).fetchall()
                    if rows:
                        target = str(rows[0]["company_id"])
                if target is None:
                    target = _new_uuid_id("company")
                    now = _now_iso()
                    conn.execute(
                        """
                        INSERT INTO companies (
                            company_id, brand_name, gstin, state_code, entity_type,
                            prior_fy_turnover_inr, fy_start_month, is_active, is_sample,
                            created_at, updated_at
                        ) VALUES (?, '', '', 'MH', 'private_limited', '15000000.00', 4, 1, 0, ?, ?)
                        """,
                        (target, now, now),
                    )
                    conn.execute(
                        """
                        INSERT INTO brand_profile (
                            brand_id, brand_name, brand_gstin, brand_state,
                            entity_type, prior_fy_turnover_inr, updated_at
                        ) VALUES (?, '', '', 'MH', 'private_limited', '15000000.00', ?)
                        """,
                        (target, now),
                    )
                self._activate_company_meta(conn, target)
                conn.execute(
                    "DELETE FROM workspace_meta WHERE meta_key = 'sample_previous_company_id'"
                )
                resolved_cid = target
        if not changed:
            return self.get_workspace_state(company_id=resolved_cid)
        return self.get_workspace_state(company_id=resolved_cid)

    def remove_sample_entries(
        self,
        *,
        company_id: str | None = None,
        actor: str = "founder",
    ) -> WorkspaceStateResponse:
        """Remove only known sample rows left inside a real company by older versions."""
        with self._db._connect() as conn:
            cid = self._db._resolve_company_id(conn, company_id)
            if is_sample_company(conn, cid):
                raise ValueError(
                    "Sample entries belong to the sample company; switch to your own business first."
                )
            entries = find_sample_entries(conn, cid)
            has_targets = bool(
                entries.bill_ids
                or entries.sales_run_ids
                or entries.gstr2b_run_ids
                or entries.chat_msg_ids
            )
        if not has_targets:
            return self.get_workspace_state(company_id=cid)
        snapshot = self._snapshot_or_fail("before_remove_sample")
        now = _now_iso()
        resolved_cid = cid
        with self._db._write_tx() as conn:
            cid = self._db._resolve_company_id(conn, company_id)
            resolved_cid = cid
            entries = find_sample_entries(conn, cid)
            for bid in entries.bill_ids:
                conn.execute(
                    "DELETE FROM purchase_bills WHERE company_id = ? AND bill_id = ?",
                    (cid, bid),
                )
                conn.execute(
                    "DELETE FROM bill_documents WHERE company_id = ? AND bill_id = ?",
                    (cid, bid),
                )
                conn.execute(
                    "DELETE FROM gmail_synced_attachments WHERE company_id = ? AND bill_id = ?",
                    (cid, bid),
                )
            for rid in entries.sales_run_ids:
                conn.execute(
                    "DELETE FROM sales_recon_runs WHERE company_id = ? AND run_id = ?",
                    (cid, rid),
                )
            for rid in entries.gstr2b_run_ids:
                conn.execute(
                    "DELETE FROM gstr2b_recon_runs WHERE company_id = ? AND run_id = ?",
                    (cid, rid),
                )
            for mid in entries.chat_msg_ids:
                conn.execute(
                    "DELETE FROM chat_messages WHERE company_id = ? AND msg_id = ?",
                    (cid, mid),
                )
            self._db._insert_audit(
                conn,
                company_id=cid,
                entity_type="workspace",
                entity_id=cid,
                action="sample_entries_removed",
                actor=actor,
                detail=(
                    f"Removed {len(entries.bill_ids)} sample bill(s), {len(entries.sales_run_ids)} "
                    f"sample sales month(s), and {len(entries.gstr2b_run_ids)} sample GSTR-2B run(s). "
                    f"Automatic backup saved as {snapshot.name}."
                ),
                created_at=now,
            )
        return self.get_workspace_state(company_id=resolved_cid)

    def restore_auto_backup(self, name: str, *, actor: str = "founder") -> WorkspaceStateResponse:
        """Validate and restore one listed automatic backup after saving a pre_restore snapshot."""
        backup = find_auto_backup(self._db.db_path, name)
        if backup is None:
            raise LookupError(f"Automatic backup '{name}' was not found.")
        try:
            check_conn = sqlite3.connect(str(backup.path), timeout=30)
            try:
                integrity_row = check_conn.execute("PRAGMA integrity_check").fetchone()
                integrity = str(integrity_row[0]) if integrity_row is not None else ""
                if integrity.lower() != "ok":
                    raise ValueError(
                        "That automatic backup is not a valid Lemon database. Nothing was changed."
                    )
                ver_row = check_conn.execute("PRAGMA user_version").fetchone()
                backup_ver = int(ver_row[0]) if ver_row is not None else 0
                if backup_ver > LATEST_SCHEMA_VERSION:
                    raise ValueError(
                        "That automatic backup comes from a newer Lemon version. "
                        "Nothing was changed."
                    )
                names = {
                    str(r[0])
                    for r in check_conn.execute(
                        "SELECT name FROM sqlite_master WHERE type = 'table'"
                    ).fetchall()
                }
                required = {
                    "companies",
                    "brand_profile",
                    "workspace_meta",
                    "purchase_bills",
                }
                if not required.issubset(names):
                    raise ValueError(
                        "That automatic backup is not a valid Lemon database. Nothing was changed."
                    )
            finally:
                check_conn.close()
        except sqlite3.Error as exc:
            raise ValueError(
                "That automatic backup is not a valid Lemon database. Nothing was changed."
            ) from exc

        db_bytes = backup.path.read_bytes()
        if not db_bytes.startswith(b"SQLite format 3\x00"):
            raise ValueError(
                "That automatic backup is not a valid Lemon database. Nothing was changed."
            )
        db_sha = hashlib.sha256(db_bytes).hexdigest()
        manifest = {
            "format": "lemon_workspace_backup_v1",
            "created_at": _now_iso(),
            "schema_version": get_schema_version(backup.path),
            "db_filename": "lemon.db",
            "db_size_bytes": len(db_bytes),
            "db_sha256": db_sha,
            "integrity_check": "ok",
        }
        buf = BytesIO()
        with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("lemon.db", db_bytes)
            zf.writestr("manifest.json", json.dumps(manifest, indent=2))
        self.restore_from_backup_zip(buf.getvalue(), actor=actor)
        return self.get_workspace_state()



    def _collect_db_counts(self, conn: sqlite3.Connection) -> dict[str, int]:
        count_queries: dict[str, str] = {
            "companies": "SELECT COUNT(*) FROM companies",
            "company_gstins": "SELECT COUNT(*) FROM company_gstins",
            "purchase_bills": "SELECT COUNT(*) FROM purchase_bills",
            "sales_recon_runs": "SELECT COUNT(*) FROM sales_recon_runs",
            "gstr2b_recon_runs": "SELECT COUNT(*) FROM gstr2b_recon_runs",
            "bill_documents": "SELECT COUNT(*) FROM bill_documents",
            "audit_events": "SELECT COUNT(*) FROM audit_events",
            "sku_hsn_overrides": "SELECT COUNT(*) FROM sku_hsn_overrides",
            "credit_note_sequences": "SELECT COUNT(*) FROM credit_note_sequences",
            "electronic_credit_ledger_opening": (
                "SELECT COUNT(*) FROM electronic_credit_ledger_opening"
            ),
            "tds_register_entries": "SELECT COUNT(*) FROM tds_register_entries",
            "tds_vendor_fy_totals": "SELECT COUNT(*) FROM tds_vendor_fy_totals",
            "sales_orders": "SELECT COUNT(*) FROM sales_orders",
            "sales_shipments": "SELECT COUNT(*) FROM sales_shipments",
            "sales_settlements": "SELECT COUNT(*) FROM sales_settlements",
            "bank_recon_runs": "SELECT COUNT(*) FROM bank_recon_runs",
            "marketplace_sales_runs": "SELECT COUNT(*) FROM marketplace_sales_runs",
            "sales_order_fixes": "SELECT COUNT(*) FROM sales_order_fixes",
            "sales_credit_note_numbers": "SELECT COUNT(*) FROM sales_credit_note_numbers",
            "sales_invoice_mappings": "SELECT COUNT(*) FROM sales_invoice_mappings",
            "vendor_memory": "SELECT COUNT(*) FROM vendor_memory",
            "vendor_nudge_log": "SELECT COUNT(*) FROM vendor_nudge_log",
            "deadline_nudge_dismissals": "SELECT COUNT(*) FROM deadline_nudge_dismissals",
            "company_rules": "SELECT COUNT(*) FROM company_rules",
            "reading_cache": "SELECT COUNT(*) FROM reading_cache",
            "catalog_checks": "SELECT COUNT(*) FROM catalog_checks",
        }
        counts: dict[str, int] = {}
        for table, sql in count_queries.items():
            row = conn.execute(sql).fetchone()
            counts[table] = int(row[0]) if row is not None else 0
        return counts



    def create_backup_zip(
        self,
        destination_zip: Path | None = None,
        *,
        actor: str = "founder",
    ) -> tuple[bytes, dict[str, Any]]:
        """Create a consistent SQLite online backup ZIP archive with SHA-256 verification."""
        now = _now_iso()
        ts_slug = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        with self._db._write_lock:
            with tempfile.TemporaryDirectory() as tmpdir:
                staged_db = Path(tmpdir) / "lemon.db"
                src_conn = sqlite3.connect(str(self._db.db_path), timeout=30)
                try:
                    dst_conn = sqlite3.connect(str(staged_db), timeout=30)
                    try:
                        src_conn.backup(dst_conn)
                        integrity_row = dst_conn.execute("PRAGMA integrity_check").fetchone()
                        integrity = str(integrity_row[0]) if integrity_row is not None else ""
                        if integrity.lower() != "ok":
                            raise RuntimeError(f"Backup integrity check failed: {integrity}")
                        ver_row = dst_conn.execute("PRAGMA user_version").fetchone()
                        schema_ver = int(ver_row[0]) if ver_row is not None else 0
                        counts = self._collect_db_counts(dst_conn)
                    finally:
                        dst_conn.close()
                finally:
                    src_conn.close()

                db_bytes = staged_db.read_bytes()

        db_sha256 = hashlib.sha256(db_bytes).hexdigest()
        manifest = {
            "format": "lemon_workspace_backup_v1",
            "created_at": now,
            "schema_version": schema_ver,
            "db_filename": "lemon.db",
            "db_size_bytes": len(db_bytes),
            "db_sha256": db_sha256,
            "integrity_check": "ok",
            "counts": counts,
        }
        buf = BytesIO()
        with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("lemon.db", db_bytes)
            zf.writestr("manifest.json", json.dumps(manifest, indent=2))
        zip_bytes = buf.getvalue()
        zip_sha256 = hashlib.sha256(zip_bytes).hexdigest()
        filename = f"lemon_backup_{ts_slug}.zip"

        if destination_zip is not None:
            destination_zip.parent.mkdir(parents=True, exist_ok=True)
            destination_zip.write_bytes(zip_bytes)

        self._db.record_audit_event(
            entity_type="workspace_backup",
            entity_id=filename,
            action="workspace_backed_up",
            actor=actor,
            detail=f"Created verified SQLite backup '{filename}' (SHA-256 {zip_sha256[:16]}...).",
        )
        metadata: dict[str, Any] = {
            "filename": filename,
            "zip_sha256": zip_sha256,
            "db_sha256": db_sha256,
            "schema_version": schema_ver,
            "db_size_bytes": len(db_bytes),
            "zip_size_bytes": len(zip_bytes),
            "created_at": now,
            "integrity_check": "ok",
            "counts": counts,
        }
        return zip_bytes, metadata



    def restore_from_backup_zip(
        self,
        zip_bytes: bytes,
        *,
        expected_sha256: str = "",
        actor: str = "founder",
    ) -> dict[str, Any]:
        """Validate a Lemon backup ZIP + SHA-256 and atomically restore into this SQLite store."""
        if not zip_bytes:
            raise ValueError("Backup ZIP file is empty.")
        if len(zip_bytes) > MAX_BACKUP_ZIP_BYTES:
            raise ValueError("Backup ZIP exceeds 200 MB maximum limit.")

        actual_zip_sha256 = hashlib.sha256(zip_bytes).hexdigest()
        expected = expected_sha256.strip().lower()
        if expected and expected != actual_zip_sha256:
            raise ValueError(
                f"Backup ZIP SHA-256 mismatch: expected {expected}, got {actual_zip_sha256}."
            )

        try:
            with zipfile.ZipFile(BytesIO(zip_bytes), mode="r") as zf:
                names = zf.namelist()
                for name in names:
                    if (
                        name.startswith("/")
                        or "\\" in name
                        or ":" in name
                        or ".." in Path(name).parts
                    ):
                        raise ValueError(f"Unsafe path entry '{name}' inside backup ZIP.")
                if "manifest.json" not in names or "lemon.db" not in names:
                    raise ValueError("Invalid backup ZIP: missing 'manifest.json' or 'lemon.db'.")
                manifest_raw = zf.read("manifest.json")
                db_bytes = zf.read("lemon.db")
        except zipfile.BadZipFile as exc:
            raise ValueError("Uploaded file is not a valid ZIP archive.") from exc

        try:
            manifest = json.loads(manifest_raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError("Backup manifest.json is corrupt or unreadable.") from exc

        if not isinstance(manifest, dict) or manifest.get("format") != "lemon_workspace_backup_v1":
            raise ValueError("Unsupported backup format in manifest.json.")

        actual_db_sha256 = hashlib.sha256(db_bytes).hexdigest()
        manifest_db_sha = str(manifest.get("db_sha256") or "").strip().lower()
        if not manifest_db_sha or manifest_db_sha != actual_db_sha256:
            raise ValueError(
                "Backup database SHA-256 mismatch — backup file may be corrupted or tampered."
            )

        if not db_bytes.startswith(b"SQLite format 3\x00"):
            raise ValueError("Backup 'lemon.db' is not a valid SQLite 3 database file.")

        with tempfile.TemporaryDirectory() as tmpdir:
            staged_db = Path(tmpdir) / "restore_staged.db"
            staged_db.write_bytes(db_bytes)

            check_conn = sqlite3.connect(str(staged_db), timeout=30)
            try:
                integrity_row = check_conn.execute("PRAGMA integrity_check").fetchone()
                integrity = str(integrity_row[0]) if integrity_row is not None else ""
                if integrity.lower() != "ok":
                    raise ValueError(f"Backup SQLite database failed integrity check: {integrity}")
                ver_row = check_conn.execute("PRAGMA user_version").fetchone()
                backup_ver = int(ver_row[0]) if ver_row is not None else 0
                if backup_ver > LATEST_SCHEMA_VERSION:
                    raise ValueError(
                        f"Backup schema version {backup_ver} is newer than supported version {LATEST_SCHEMA_VERSION}."
                    )
            finally:
                check_conn.close()

            run_migrations(staged_db)

            with self._db._write_lock:
                cur_ver = get_schema_version(self._db.db_path)
                try:
                    pre_restore_snap = create_db_snapshot(
                        self._db.db_path,
                        reason="pre_restore",
                        from_version=cur_ver,
                        to_version=LATEST_SCHEMA_VERSION,
                    )
                except Exception as exc:
                    raise BackupFailedError(
                        "Could not save an automatic backup before restoring. "
                        "Nothing was changed."
                    ) from exc
                if pre_restore_snap is None:
                    raise BackupFailedError(
                        "Could not save an automatic backup before restoring. "
                        "Nothing was changed."
                    )
                staged_conn = sqlite3.connect(str(staged_db), timeout=30)
                try:
                    target_conn = sqlite3.connect(str(self._db.db_path), timeout=30)
                    try:
                        staged_conn.backup(target_conn)
                        target_conn.execute("PRAGMA journal_mode=WAL")
                        target_conn.execute("PRAGMA foreign_keys=ON")
                        final_int_row = target_conn.execute("PRAGMA integrity_check").fetchone()
                        final_integrity = str(final_int_row[0]) if final_int_row is not None else ""
                        if final_integrity.lower() != "ok":
                            raise RuntimeError(
                                f"Restored SQLite database failed integrity check: {final_integrity}"
                            )
                        final_ver_row = target_conn.execute("PRAGMA user_version").fetchone()
                        final_ver = int(final_ver_row[0]) if final_ver_row is not None else LATEST_SCHEMA_VERSION
                        counts = self._collect_db_counts(target_conn)
                    finally:
                        target_conn.close()
                finally:
                    staged_conn.close()
                self._db.schema_version = final_ver

        self._db.record_audit_event(
            entity_type="workspace_restore",
            entity_id=actual_zip_sha256[:12],
            action="workspace_restored",
            actor=actor,
            detail=f"Restored workspace from verified backup (SHA-256 {actual_zip_sha256[:16]}...).",
        )
        return {
            "status": "restored",
            "integrity_check": "ok",
            "schema_version": self._db.schema_version,
            "db_sha256": actual_db_sha256,
            "zip_sha256": actual_zip_sha256,
            "pre_restore_snapshot": str(pre_restore_snap) if pre_restore_snap is not None else "",
            "counts": counts,
        }
