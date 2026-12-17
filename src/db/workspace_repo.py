"""Lemon D2C OS SQLite repository: Workspace state, seed/reset, and backup/restore repository.

Pure deterministic stdlib sqlite3 persistence: zero AI imports and exact Decimal only.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import tempfile
import zipfile

from datetime import date, datetime, timezone
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from typing import Any

from src.db.base import MAX_BACKUP_ZIP_BYTES, ZERO, _new_id, _now_iso
from src.db.base import DatabaseCore
from src.db.migrations import DEFAULT_COMPANY_ID, LATEST_SCHEMA_VERSION, create_db_snapshot, date_to_indian_fy, date_to_return_period, get_schema_version, normalize_return_period, run_migrations
from src.engine.gst import _q
from src.engine.gstr2b import reconcile_gstr2b
from src.engine.purchase_bills import reconcile_purchase_bill_batch
from src.ingest.gstr2b_json import parse_gstr2b_json
from src.ingest.shopify_csv import normalize_state_code
from src.schemas import AuditEventRecord, BrandProfile, ChatCitation, ChatMessageRecord, EntityType, GSTR2BReconResult, PurchaseBillDraft, SafeEndState, SalesReconSummary, StoredPurchaseBill, WorkspaceGSTR2BSnapshot, WorkspaceSalesSnapshot, WorkspaceStateResponse, default_return_period, default_today_ist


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
    ) -> WorkspaceStateResponse:
        profile = self._db._read_brand_profile(conn, company_id=company_id)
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
            summary = SalesReconSummary.model_validate_json(str(s_row["summary_json"]))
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
            recon = GSTR2BReconResult.model_validate_json(str(g_row["recon_json"]))
            g2b_snap = WorkspaceGSTR2BSnapshot(
                run_id=str(g_row["run_id"]),
                return_period=recon.return_period or str(g_row["return_period"]),
                recipient_gstin=recon.recipient_gstin,
                safe_end_state=recon.safe_end_state,
                safe_claimable_itc_table_4a5=_q(recon.safe_claimable_itc_table_4a5),
                rcm_itc_table_4a3=_q(recon.rcm_itc_table_4a3),
                at_risk_itc_missing_or_mismatch=_q(recon.at_risk_itc_missing_or_mismatch),
                ineligible_itc_table_4d1=_q(recon.ineligible_itc_table_4d1),
                unbooked_only_in_2b_itc=_q(recon.unbooked_only_in_2b_itc),
                whatsapp_nudges=recon.whatsapp_nudges,
                plain_english_summary=recon.plain_english_summary,
                created_at=str(g_row["created_at"]),
                company_id=str(g_row["company_id"]),
            )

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
        with self._db._connect() as conn:
            cid = self._db._resolve_company_id(conn, company_id)
            return self.read_workspace_state_conn(
                conn,
                company_id=cid,
                return_period=norm_period,
            )



    def reset_workspace(
        self,
        *,
        company_id: str | None = None,
        actor: str = "founder",
    ) -> WorkspaceStateResponse:
        now = _now_iso()
        resolved_cid = DEFAULT_COMPANY_ID
        with self._db._write_tx() as conn:
            cid = self._db._resolve_company_id(conn, company_id)
            resolved_cid = cid
            conn.execute("DELETE FROM purchase_bills WHERE company_id = ?", (cid,))
            conn.execute("DELETE FROM sales_recon_runs WHERE company_id = ?", (cid,))
            conn.execute("DELETE FROM gstr2b_recon_runs WHERE company_id = ?", (cid,))
            conn.execute("DELETE FROM chat_messages WHERE company_id = ?", (cid,))
            conn.execute("DELETE FROM audit_events WHERE company_id = ?", (cid,))
            conn.execute("DELETE FROM gmail_synced_attachments WHERE company_id = ?", (cid,))
            conn.execute("DELETE FROM bill_documents WHERE company_id = ?", (cid,))
            conn.execute("DELETE FROM browser_sessions WHERE company_id = ?", (cid,))
            conn.execute("DELETE FROM sku_hsn_overrides WHERE company_id = ?", (cid,))
            conn.execute("DELETE FROM credit_note_sequences WHERE company_id = ?", (cid,))
            conn.execute("DELETE FROM electronic_credit_ledger_opening WHERE company_id = ?", (cid,))
            conn.execute("DELETE FROM tds_register_entries WHERE company_id = ?", (cid,))
            conn.execute("DELETE FROM tds_vendor_fy_totals WHERE company_id = ?", (cid,))

            if cid == DEFAULT_COMPANY_ID:
                conn.execute(
                    """
                    UPDATE companies
                    SET brand_name = ?, gstin = ?, state_code = ?,
                        entity_type = ?, prior_fy_turnover_inr = ?, updated_at = ?
                    WHERE company_id = ?
                    """,
                    (
                        "Lemon Apparel Studio Pvt. Ltd.",
                        "27AABCL1234C1Z4",
                        "MH",
                        EntityType.PRIVATE_LIMITED.value,
                        "15000000.00",
                        now,
                        cid,
                    ),
                )
                conn.execute(
                    """
                    UPDATE brand_profile
                    SET brand_name = ?, brand_gstin = ?, brand_state = ?,
                        entity_type = ?, prior_fy_turnover_inr = ?, updated_at = ?
                    WHERE brand_id = ?
                    """,
                    (
                        "Lemon Apparel Studio Pvt. Ltd.",
                        "27AABCL1234C1Z4",
                        "MH",
                        EntityType.PRIVATE_LIMITED.value,
                        "15000000.00",
                        now,
                        cid,
                    ),
                )
            self._db._set_sample_mode(conn, False, company_id=cid)
            self._db._insert_audit(
                conn,
                company_id=cid,
                entity_type="workspace",
                entity_id=cid,
                action="workspace_reset",
                actor=actor,
                detail="Cleared saved sample books and started a fresh workspace.",
                created_at=now,
            )
        return self.get_workspace_state(company_id=resolved_cid)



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
        now = _now_iso()
        effective_booking_date = booking_date or default_today_ist()
        resolved_cid = DEFAULT_COMPANY_ID
        with self._db._write_tx() as conn:
            cid = self._db._resolve_company_id(conn, company_id)
            resolved_cid = cid
            fy_start = self._db._read_company_fy_start(conn, cid)
            conn.execute("DELETE FROM purchase_bills WHERE company_id = ?", (cid,))
            conn.execute("DELETE FROM sales_recon_runs WHERE company_id = ?", (cid,))
            conn.execute("DELETE FROM gstr2b_recon_runs WHERE company_id = ?", (cid,))
            conn.execute("DELETE FROM chat_messages WHERE company_id = ?", (cid,))
            conn.execute("DELETE FROM audit_events WHERE company_id = ?", (cid,))
            conn.execute("DELETE FROM gmail_synced_attachments WHERE company_id = ?", (cid,))
            conn.execute("DELETE FROM bill_documents WHERE company_id = ?", (cid,))
            conn.execute("DELETE FROM browser_sessions WHERE company_id = ?", (cid,))
            conn.execute("DELETE FROM sku_hsn_overrides WHERE company_id = ?", (cid,))
            conn.execute("DELETE FROM credit_note_sequences WHERE company_id = ?", (cid,))
            conn.execute("DELETE FROM electronic_credit_ledger_opening WHERE company_id = ?", (cid,))
            conn.execute("DELETE FROM tds_register_entries WHERE company_id = ?", (cid,))
            conn.execute("DELETE FROM tds_vendor_fy_totals WHERE company_id = ?", (cid,))

            norm_gstin = brand_profile.brand_gstin.strip().upper()
            norm_state = normalize_state_code(brand_profile.brand_state)
            turnover_str = str(_q(brand_profile.prior_fy_turnover_inr))

            conn.execute(
                """
                UPDATE companies
                SET brand_name = ?, gstin = ?, state_code = ?,
                    entity_type = ?, prior_fy_turnover_inr = ?, updated_at = ?
                WHERE company_id = ?
                """,
                (
                    brand_profile.brand_name,
                    norm_gstin,
                    norm_state,
                    brand_profile.entity_type.value,
                    turnover_str,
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
                    brand_profile.brand_name,
                    norm_gstin,
                    norm_state,
                    brand_profile.entity_type.value,
                    turnover_str,
                    now,
                ),
            )

            profile = self._db._read_brand_profile(conn, company_id=cid)
            batch = reconcile_purchase_bill_batch(
                bills,
                brand_state=profile.brand_state,
                brand_gstin=profile.brand_gstin,
                booking_date=effective_booking_date,
            )
            base_sort = self._db._next_seq(conn, "purchase_bills", "sort_order") - 1
            for idx, (draft, res) in enumerate(zip(bills, batch.bills, strict=True), start=1):
                ref_dt = draft.invoice_date or effective_booking_date
                b_period = date_to_return_period(ref_dt)
                b_fy = date_to_indian_fy(ref_dt, fy_start_month=fy_start)
                conn.execute(
                    """
                    INSERT INTO purchase_bills (
                        bill_id, sort_order, company_id, return_period, vendor_gstin, invoice_fy,
                        draft_json, result_json, safe_end_state,
                        posted_to_ledger, founder_approved, vendor_name, invoice_no,
                        total_amount, eligible_goods_itc, eligible_services_itc, blocked_itc, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                bills,
                brand_state=profile.brand_state,
                brand_gstin=profile.brand_gstin,
                booking_date=effective_booking_date,
                scope_to_return_period=True,
            )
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
                    label="Approval Queue",
                    value=f"{batch.needs_review_count} waiting",
                    source="Bill Vault",
                ),
            )
            welcome_msg = (
                f"Saved Dec 2026 books for {profile.brand_name} ({profile.brand_state}). "
                f"You have Rs {batch.verified_goods_itc + batch.verified_services_itc} in booked GST credit, "
                f"Rs {recon.safe_claimable_itc_table_4a5} safely matched in GSTR-2B, "
                f"Rs {sales_summary.cod_pending_total} COD pending with Shiprocket, and "
                f"{batch.needs_review_count} bill(s) waiting for your approval on the right. "
                "Ask me any plain-English question below!"
            )
            msg_seq = self._db._next_seq(conn, "chat_messages", "seq_order")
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
                    f"Seeded {len(bills)} purchase bills, Dec 2026 sales recon, and GSTR-2B recon into SQLite."
                ),
                created_at=now,
            )
        return self.get_workspace_state(company_id=resolved_cid)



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
                pre_restore_snap = create_db_snapshot(
                    self._db.db_path,
                    reason="pre_restore",
                    from_version=cur_ver,
                    to_version=LATEST_SCHEMA_VERSION,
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
