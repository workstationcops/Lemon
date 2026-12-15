"""Local SQLite persistence store for Lemon D2C OS (Stage 01 MVP).

Pure deterministic stdlib sqlite3 persistence:
- Zero AI or HTTP client imports (enforced by checks/lint_ai_boundary.py).
- Zero float() calls or float literals (enforced by checks/lint_decimal_money.py).
- All Rupee figures stored as exact TEXT Decimal strings.
- Parameterized SQL queries only, WAL concurrency, explicit connection close.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path

from src.engine.gst import VALID_STATE_CODES, _q, validate_gstin
from src.engine.gstr2b import reconcile_gstr2b
from src.engine.purchase_bills import reconcile_purchase_bill_batch
from src.ingest.gstr2b_json import parse_gstr2b_json
from src.ingest.shopify_csv import normalize_state_code
from src.schema import (
    AuditEventRecord,
    BrandProfile,
    BrandProfileUpdateRequest,
    BrowserSessionState,
    ChatCitation,
    ChatMessageRecord,
    EntityType,
    ExpenseCategory,
    GSTR2BReconResult,
    PurchaseBillDraft,
    PurchaseBillResult,
    SafeEndState,
    SalesReconSummary,
    StoredPurchaseBill,
    WorkspaceBillApproveRequest,
    WorkspaceGSTR2BSnapshot,
    WorkspaceSalesSnapshot,
    WorkspaceStateResponse,
)

ZERO = Decimal("0.00")
DEFAULT_BOOKING_DATE = date(2026, 12, 14)


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


class WorkspaceStore:
    """Thread-safe local SQLite workspace persisting books, approvals, reconciliations, chat, and audit logs."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=10)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA busy_timeout=5000")
            yield conn
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._connect() as conn:
            with conn:
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS brand_profile (
                        brand_id TEXT PRIMARY KEY,
                        brand_name TEXT NOT NULL,
                        brand_gstin TEXT NOT NULL,
                        brand_state TEXT NOT NULL,
                        entity_type TEXT NOT NULL,
                        prior_fy_turnover_inr TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS purchase_bills (
                        bill_id TEXT PRIMARY KEY,
                        sort_order INTEGER NOT NULL,
                        draft_json TEXT NOT NULL,
                        result_json TEXT NOT NULL,
                        safe_end_state TEXT NOT NULL,
                        posted_to_ledger INTEGER NOT NULL,
                        founder_approved INTEGER NOT NULL,
                        vendor_name TEXT NOT NULL,
                        invoice_no TEXT NOT NULL,
                        total_amount TEXT NOT NULL,
                        eligible_goods_itc TEXT NOT NULL,
                        eligible_services_itc TEXT NOT NULL,
                        blocked_itc TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS sales_recon_runs (
                        run_id TEXT PRIMARY KEY,
                        recon_date TEXT NOT NULL,
                        seller_state TEXT NOT NULL,
                        safe_end_state TEXT NOT NULL,
                        net_gst_sales_total TEXT NOT NULL,
                        cod_pending_total TEXT NOT NULL,
                        bank_received_total TEXT NOT NULL,
                        summary_json TEXT NOT NULL,
                        created_at TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS gstr2b_recon_runs (
                        run_id TEXT PRIMARY KEY,
                        return_period TEXT NOT NULL,
                        recipient_gstin TEXT NOT NULL,
                        safe_end_state TEXT NOT NULL,
                        safe_claimable_itc TEXT NOT NULL,
                        at_risk_itc TEXT NOT NULL,
                        gstr2b_json TEXT NOT NULL,
                        recon_json TEXT NOT NULL,
                        created_at TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS chat_messages (
                        msg_id TEXT PRIMARY KEY,
                        seq_order INTEGER NOT NULL,
                        role TEXT NOT NULL,
                        content TEXT NOT NULL,
                        mode TEXT NOT NULL,
                        citations_json TEXT NOT NULL,
                        ai_cost_inr TEXT NOT NULL,
                        created_at TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS audit_events (
                        event_id TEXT PRIMARY KEY,
                        seq_order INTEGER NOT NULL,
                        entity_type TEXT NOT NULL,
                        entity_id TEXT NOT NULL,
                        action TEXT NOT NULL,
                        actor TEXT NOT NULL,
                        detail TEXT NOT NULL,
                        created_at TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS gmail_synced_attachments (
                        sync_key TEXT PRIMARY KEY,
                        gmail_message_id TEXT NOT NULL,
                        gmail_attachment_id TEXT NOT NULL,
                        sender TEXT NOT NULL,
                        subject TEXT NOT NULL,
                        filename TEXT NOT NULL,
                        bill_id TEXT NOT NULL,
                        synced_at TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS browser_sessions (
                        session_id TEXT PRIMARY KEY,
                        portal_type TEXT NOT NULL,
                        session_status TEXT NOT NULL,
                        safe_end_state TEXT NOT NULL,
                        state_json TEXT NOT NULL,
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS workspace_meta (
                        meta_key TEXT PRIMARY KEY,
                        meta_value TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS bill_documents (
                        bill_id TEXT PRIMARY KEY,
                        filename TEXT NOT NULL,
                        mime_type TEXT NOT NULL,
                        content_sha256 TEXT NOT NULL,
                        file_bytes BLOB NOT NULL,
                        created_at TEXT NOT NULL
                    );
                    """
                )
                row = conn.execute(
                    "SELECT brand_id FROM brand_profile WHERE brand_id = ?",
                    ("default",),
                ).fetchone()
                if row is None:
                    now = _now_iso()
                    conn.execute(
                        """
                        INSERT INTO brand_profile (
                            brand_id, brand_name, brand_gstin, brand_state,
                            entity_type, prior_fy_turnover_inr, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            "default",
                            "Lemon Apparel Studio Pvt. Ltd.",
                            "27AABCL1234C1Z4",
                            "MH",
                            EntityType.PRIVATE_LIMITED.value,
                            "15000000.00",
                            now,
                        ),
                    )

    def _next_seq(self, conn: sqlite3.Connection, table: str, col: str) -> int:
        # Table and column names are internal constants only.
        row = conn.execute(f"SELECT COALESCE(MAX({col}), 0) AS m FROM {table}").fetchone()
        return int(row["m"]) + 1 if row is not None else 1

    def _set_sample_mode(self, conn: sqlite3.Connection, is_sample: bool) -> None:
        conn.execute(
            """
            INSERT INTO workspace_meta (meta_key, meta_value) VALUES (?, ?)
            ON CONFLICT(meta_key) DO UPDATE SET meta_value = excluded.meta_value
            """,
            ("sample_mode", "1" if is_sample else "0"),
        )

    def _is_sample_mode(self, conn: sqlite3.Connection) -> bool:
        row = conn.execute(
            "SELECT meta_value FROM workspace_meta WHERE meta_key = ?",
            ("sample_mode",),
        ).fetchone()
        if row is not None:
            return str(row["meta_value"]) == "1"
        lifecycle = conn.execute(
            """
            SELECT action FROM audit_events
            WHERE action IN ('workspace_seeded', 'workspace_reset', 'profile_updated')
            ORDER BY seq_order DESC LIMIT 1
            """
        ).fetchone()
        if lifecycle is None:
            return False
        return str(lifecycle["action"]) == "workspace_seeded"

    def _insert_audit(
        self,
        conn: sqlite3.Connection,
        *,
        entity_type: str,
        entity_id: str,
        action: str,
        actor: str,
        detail: str,
        created_at: str | None = None,
    ) -> None:
        ts = created_at or _now_iso()
        seq = self._next_seq(conn, "audit_events", "seq_order")
        conn.execute(
            """
            INSERT INTO audit_events (
                event_id, seq_order, entity_type, entity_id, action, actor, detail, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (_new_id("evt"), seq, entity_type, entity_id, action, actor, detail, ts),
        )

    def _read_brand_profile(self, conn: sqlite3.Connection) -> BrandProfile:
        row = conn.execute(
            "SELECT * FROM brand_profile WHERE brand_id = ?",
            ("default",),
        ).fetchone()
        if row is None:
            return BrandProfile()
        return BrandProfile(
            brand_id=str(row["brand_id"]),
            brand_name=str(row["brand_name"]),
            brand_gstin=str(row["brand_gstin"]),
            brand_state=str(row["brand_state"]),
            entity_type=EntityType(str(row["entity_type"])),
            prior_fy_turnover_inr=_q(Decimal(str(row["prior_fy_turnover_inr"]))),
            updated_at=str(row["updated_at"]),
        )

    def get_brand_profile(self) -> BrandProfile:
        with self._connect() as conn:
            return self._read_brand_profile(conn)

    def get_latest_gstr2b_json(self) -> str | None:
        """Return the latest stored raw GSTR-2B JSON text if one was uploaded."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT gstr2b_json FROM gstr2b_recon_runs ORDER BY rowid DESC LIMIT 1"
            ).fetchone()
            return str(row["gstr2b_json"]) if row is not None else None

    def record_audit_event(
        self,
        *,
        entity_type: str,
        entity_id: str,
        action: str,
        actor: str = "founder",
        detail: str,
    ) -> None:
        """Append a standalone deterministic audit trail event to SQLite."""
        with self._connect() as conn:
            with conn:
                self._insert_audit(
                    conn,
                    entity_type=entity_type,
                    entity_id=entity_id,
                    action=action,
                    actor=actor,
                    detail=detail,
                )

    def _load_drafts_with_meta(
        self, conn: sqlite3.Connection
    ) -> list[tuple[int, PurchaseBillDraft, str]]:
        rows = conn.execute(
            "SELECT sort_order, draft_json, updated_at FROM purchase_bills ORDER BY sort_order ASC"
        ).fetchall()
        out: list[tuple[int, PurchaseBillDraft, str]] = []
        for row in rows:
            draft = PurchaseBillDraft.model_validate_json(str(row["draft_json"]))
            out.append((int(row["sort_order"]), draft, str(row["updated_at"])))
        return out

    def _reconcile_and_sync_bills(
        self,
        conn: sqlite3.Connection,
        *,
        profile: BrandProfile,
        booking_date: date | None = None,
        now: str | None = None,
    ) -> list[PurchaseBillDraft]:
        items = self._load_drafts_with_meta(conn)
        if not items:
            return []
        drafts = [d for _, d, _ in items]
        batch = reconcile_purchase_bill_batch(
            drafts,
            brand_state=profile.brand_state,
            brand_gstin=profile.brand_gstin,
            booking_date=booking_date or DEFAULT_BOOKING_DATE,
        )
        ts = now or _now_iso()
        for (_, draft, existing_ts), res in zip(items, batch.bills, strict=True):
            conn.execute(
                """
                UPDATE purchase_bills
                SET result_json = ?,
                    safe_end_state = ?,
                    posted_to_ledger = ?,
                    founder_approved = ?,
                    vendor_name = ?,
                    invoice_no = ?,
                    total_amount = ?,
                    eligible_goods_itc = ?,
                    eligible_services_itc = ?,
                    blocked_itc = ?,
                    updated_at = ?
                WHERE bill_id = ?
                """,
                (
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
                    ts if now else existing_ts,
                    res.bill_id,
                ),
            )
        return drafts

    def _refresh_latest_gstr2b_if_present(
        self,
        conn: sqlite3.Connection,
        *,
        profile: BrandProfile,
        drafts: list[PurchaseBillDraft],
        booking_date: date | None = None,
    ) -> None:
        row = conn.execute(
            "SELECT run_id, gstr2b_json FROM gstr2b_recon_runs ORDER BY rowid DESC LIMIT 1"
        ).fetchone()
        if row is None:
            return
        raw_2b = str(row["gstr2b_json"])
        doc = parse_gstr2b_json(raw_2b)
        recon = reconcile_gstr2b(
            doc,
            drafts,
            brand_state=profile.brand_state,
            brand_gstin=profile.brand_gstin,
            booking_date=booking_date or DEFAULT_BOOKING_DATE,
        )
        conn.execute(
            """
            UPDATE gstr2b_recon_runs
            SET return_period = ?,
                recipient_gstin = ?,
                safe_end_state = ?,
                safe_claimable_itc = ?,
                at_risk_itc = ?,
                recon_json = ?
            WHERE run_id = ?
            """,
            (
                recon.return_period or "122026",
                recon.recipient_gstin or profile.brand_gstin,
                recon.safe_end_state.value,
                str(_q(recon.safe_claimable_itc_table_4a5)),
                str(_q(recon.at_risk_itc_missing_or_mismatch)),
                recon.model_dump_json(),
                str(row["run_id"]),
            ),
        )

    def update_brand_profile(
        self, req: BrandProfileUpdateRequest, *, actor: str = "founder"
    ) -> WorkspaceStateResponse:
        norm_state = normalize_state_code(req.brand_state)
        if norm_state not in VALID_STATE_CODES:
            raise ValueError(
                f"Brand GST state '{req.brand_state}' is not a valid Indian state code."
            )
        norm_gstin = req.brand_gstin.strip().upper()
        if norm_gstin:
            g_res = validate_gstin(norm_gstin)
            if not g_res.valid:
                raise ValueError(f"Brand GSTIN '{norm_gstin}' is invalid: {g_res.error}")
            if g_res.state_code and g_res.state_code != norm_state:
                raise ValueError(
                    f"Brand GSTIN state prefix '{g_res.state_code}' does not match selected state '{norm_state}'."
                )

        now = _now_iso()
        with self._connect() as conn:
            with conn:
                conn.execute(
                    """
                    UPDATE brand_profile
                    SET brand_name = ?, brand_gstin = ?, brand_state = ?,
                        entity_type = ?, prior_fy_turnover_inr = ?, updated_at = ?
                    WHERE brand_id = ?
                    """,
                    (
                        req.brand_name.strip(),
                        norm_gstin,
                        norm_state,
                        req.entity_type.value,
                        str(_q(req.prior_fy_turnover_inr)),
                        now,
                        "default",
                    ),
                )
                profile = self._read_brand_profile(conn)
                self._set_sample_mode(conn, False)
                drafts = self._reconcile_and_sync_bills(conn, profile=profile, now=now)
                self._refresh_latest_gstr2b_if_present(conn, profile=profile, drafts=drafts)
                self._insert_audit(
                    conn,
                    entity_type="brand_profile",
                    entity_id="default",
                    action="profile_updated",
                    actor=actor,
                    detail=(
                        f"Updated brand profile to {profile.brand_name} "
                        f"({profile.brand_state}, GSTIN {profile.brand_gstin or 'Unregistered'})."
                    ),
                    created_at=now,
                )
        return self.get_workspace_state()

    def save_purchase_bill(
        self,
        draft: PurchaseBillDraft,
        *,
        booking_date: date | None = None,
        actor: str = "founder",
    ) -> tuple[PurchaseBillResult, WorkspaceStateResponse]:
        now = _now_iso()
        bill_id = draft.bill_id.strip() or draft.invoice_no.strip() or _new_id("BILL")
        normalized_draft = draft.model_copy(update={"bill_id": bill_id})

        with self._connect() as conn:
            with conn:
                profile = self._read_brand_profile(conn)
                existing = conn.execute(
                    "SELECT sort_order FROM purchase_bills WHERE bill_id = ?",
                    (bill_id,),
                ).fetchone()
                sort_order = (
                    int(existing["sort_order"])
                    if existing is not None
                    else self._next_seq(conn, "purchase_bills", "sort_order")
                )
                # Insert placeholder result, then batch-reconcile atomically across all bills.
                conn.execute(
                    """
                    INSERT INTO purchase_bills (
                        bill_id, sort_order, draft_json, result_json, safe_end_state,
                        posted_to_ledger, founder_approved, vendor_name, invoice_no,
                        total_amount, eligible_goods_itc, eligible_services_itc, blocked_itc, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(bill_id) DO UPDATE SET
                        draft_json = excluded.draft_json,
                        updated_at = excluded.updated_at
                    """,
                    (
                        bill_id,
                        sort_order,
                        normalized_draft.model_dump_json(),
                        "{}",
                        SafeEndState.NEEDS_REVIEW.value,
                        0,
                        1 if normalized_draft.founder_approved else 0,
                        normalized_draft.vendor_name.strip(),
                        normalized_draft.invoice_no.strip(),
                        str(_q(normalized_draft.total_amount)),
                        "0.00",
                        "0.00",
                        "0.00",
                        now,
                    ),
                )
                drafts = self._reconcile_and_sync_bills(
                    conn,
                    profile=profile,
                    booking_date=booking_date,
                    now=now,
                )
                self._refresh_latest_gstr2b_if_present(
                    conn,
                    profile=profile,
                    drafts=drafts,
                    booking_date=booking_date,
                )
                row = conn.execute(
                    "SELECT result_json FROM purchase_bills WHERE bill_id = ?",
                    (bill_id,),
                ).fetchone()
                result = PurchaseBillResult.model_validate_json(str(row["result_json"]))
                self._insert_audit(
                    conn,
                    entity_type="purchase_bill",
                    entity_id=bill_id,
                    action="bill_saved",
                    actor=actor,
                    detail=(
                        f"Saved bill {bill_id} ({result.vendor_name or 'Unknown'}, "
                        f"Rs {result.total_amount}) -> {result.safe_end_state.value}."
                    ),
                    created_at=now,
                )
        state = self.get_workspace_state()
        return result, state

    def approve_or_update_bill(
        self,
        bill_id: str,
        req: WorkspaceBillApproveRequest,
        *,
        actor: str = "founder",
    ) -> tuple[PurchaseBillResult | None, WorkspaceStateResponse, str | None]:
        target_id = bill_id.strip()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT draft_json FROM purchase_bills WHERE bill_id = ?",
                (target_id,),
            ).fetchone()
            if row is None:
                return None, self.get_workspace_state(), f"Bill '{target_id}' was not found."

            existing_draft = PurchaseBillDraft.model_validate_json(str(row["draft_json"]))
            updates: dict[str, object] = {"founder_approved": req.founder_approved}

            if req.vendor_name is not None:
                clean_vendor = req.vendor_name.strip()
                updates["vendor_name"] = clean_vendor
                if (
                    clean_vendor != existing_draft.vendor_name
                    and existing_draft.category_hint != ExpenseCategory.BLOCKED_SEC_17_5
                ):
                    updates["category_hint"] = None
            if req.vendor_gstin is not None:
                updates["vendor_gstin"] = req.vendor_gstin.strip().upper()
            if req.invoice_no is not None:
                updates["invoice_no"] = req.invoice_no.strip()
            if req.clear_invoice_date:
                updates["invoice_date"] = None
            elif req.invoice_date is not None:
                updates["invoice_date"] = req.invoice_date

            if req.fx_rate is not None:
                updates["fx_rate"] = _q(req.fx_rate)
                if (
                    existing_draft.usd_amount > ZERO
                    and req.taxable_value is None
                    and req.total_amount is None
                    and req.fx_rate > ZERO
                ):
                    recomputed_inr = _q(existing_draft.usd_amount * req.fx_rate)
                    updates["taxable_value"] = recomputed_inr
                    updates["total_amount"] = recomputed_inr
                if req.fx_rate_source is None and existing_draft.usd_amount > ZERO and _q(req.fx_rate) != _q(existing_draft.fx_rate):
                    updates["fx_rate_source"] = "Founder-confirmed GAAP / bank rate (CGST Rule 34(2))"
            if req.fx_rate_source is not None:
                updates["fx_rate_source"] = req.fx_rate_source.strip()
            if req.fx_rate_date is not None:
                updates["fx_rate_date"] = req.fx_rate_date

            if req.taxable_value is not None:
                updates["taxable_value"] = _q(req.taxable_value)
            if req.cgst is not None:
                updates["cgst"] = _q(req.cgst)
            if req.sgst is not None:
                updates["sgst"] = _q(req.sgst)
            if req.igst is not None:
                updates["igst"] = _q(req.igst)
            if req.total_amount is not None:
                updates["total_amount"] = _q(req.total_amount)

            updated_draft = existing_draft.model_copy(update=updates)
            now = _now_iso()

            with conn:
                profile = self._read_brand_profile(conn)
                conn.execute(
                    "UPDATE purchase_bills SET draft_json = ?, updated_at = ? WHERE bill_id = ?",
                    (updated_draft.model_dump_json(), now, target_id),
                )
                drafts = self._reconcile_and_sync_bills(
                    conn,
                    profile=profile,
                    booking_date=req.booking_date,
                    now=now,
                )
                self._refresh_latest_gstr2b_if_present(
                    conn,
                    profile=profile,
                    drafts=drafts,
                    booking_date=req.booking_date,
                )
                res_row = conn.execute(
                    "SELECT result_json FROM purchase_bills WHERE bill_id = ?",
                    (target_id,),
                ).fetchone()
                result = PurchaseBillResult.model_validate_json(str(res_row["result_json"]))
                action = (
                    "bill_approved"
                    if result.safe_end_state == SafeEndState.AUTO_VERIFIED
                    else "bill_updated_still_held"
                )
                self._insert_audit(
                    conn,
                    entity_type="purchase_bill",
                    entity_id=target_id,
                    action=action,
                    actor=actor,
                    detail=(
                        f"{result.vendor_name or target_id} ({result.invoice_no or 'No Inv'}): "
                        f"status is now {result.safe_end_state.value}; "
                        f"Goods ITC Rs {result.eligible_goods_itc}, Services ITC Rs {result.eligible_services_itc}, "
                        f"Blocked Rs {result.blocked_itc}."
                    ),
                    created_at=now,
                )
        return result, self.get_workspace_state(), None

    def delete_purchase_bill(
        self, bill_id: str, *, actor: str = "founder"
    ) -> tuple[bool, WorkspaceStateResponse]:
        """Remove a single purchase bill cleanly without affecting brand profile or sample mode."""
        target_id = bill_id.strip()
        if not target_id:
            return False, self.get_workspace_state()
        now = _now_iso()
        with self._connect() as conn:
            with conn:
                existing = conn.execute(
                    "SELECT vendor_name, invoice_no FROM purchase_bills WHERE bill_id = ?",
                    (target_id,),
                ).fetchone()
                if existing is None:
                    return False, self.get_workspace_state()
                conn.execute("DELETE FROM purchase_bills WHERE bill_id = ?", (target_id,))
                conn.execute("DELETE FROM gmail_synced_attachments WHERE bill_id = ?", (target_id,))
                conn.execute("DELETE FROM bill_documents WHERE bill_id = ?", (target_id,))
                profile = self._read_brand_profile(conn)
                drafts = self._reconcile_and_sync_bills(conn, profile=profile, now=now)
                self._refresh_latest_gstr2b_if_present(conn, profile=profile, drafts=drafts)
                self._insert_audit(
                    conn,
                    entity_type="purchase_bill",
                    entity_id=target_id,
                    action="bill_deleted",
                    actor=actor,
                    detail=(
                        f"Removed bill {target_id} ({existing['vendor_name'] or 'Unknown'} / "
                        f"{existing['invoice_no'] or 'No Inv'})."
                    ),
                    created_at=now,
                )
        return True, self.get_workspace_state()

    def save_sales_recon(
        self,
        summary: SalesReconSummary,
        *,
        seller_state: str,
        recon_date: date,
        actor: str = "founder",
    ) -> WorkspaceSalesSnapshot:
        now = _now_iso()
        run_id = _new_id("SAL")
        bank_net = ZERO
        for posting in summary.trial_balance:
            if posting.account == "Bank_Account":
                bank_net += posting.dr - posting.cr
        bank_received = _q(bank_net)

        with self._connect() as conn:
            with conn:
                conn.execute(
                    """
                    INSERT INTO sales_recon_runs (
                        run_id, recon_date, seller_state, safe_end_state,
                        net_gst_sales_total, cod_pending_total, bank_received_total,
                        summary_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        run_id,
                        recon_date.isoformat(),
                        normalize_state_code(seller_state),
                        summary.safe_end_state.value,
                        str(_q(summary.net_gst_sales_total)),
                        str(_q(summary.cod_pending_total)),
                        str(bank_received),
                        summary.model_dump_json(),
                        now,
                    ),
                )
                self._insert_audit(
                    conn,
                    entity_type="sales_recon",
                    entity_id=run_id,
                    action="sales_recon_saved",
                    actor=actor,
                    detail=(
                        f"Saved sales recon ({recon_date.isoformat()}): net GST sales Rs "
                        f"{summary.net_gst_sales_total}, COD pending Rs {summary.cod_pending_total}."
                    ),
                    created_at=now,
                )
        return WorkspaceSalesSnapshot(
            run_id=run_id,
            recon_date=recon_date,
            seller_state=normalize_state_code(seller_state),
            safe_end_state=summary.safe_end_state,
            net_gst_sales_total=_q(summary.net_gst_sales_total),
            rto_credit_notes_total=_q(summary.rto_credit_notes_total),
            cod_pending_total=_q(summary.cod_pending_total),
            weight_discrepancy_total=_q(summary.weight_discrepancy_total),
            bank_received_total=bank_received,
            exceptions_count=len(summary.exceptions),
            exceptions=summary.exceptions,
            created_at=now,
        )

    def save_gstr2b_recon(
        self,
        gstr2b_json: str,
        recon: GSTR2BReconResult,
        *,
        actor: str = "founder",
    ) -> WorkspaceGSTR2BSnapshot:
        now = _now_iso()
        run_id = _new_id("G2B")
        with self._connect() as conn:
            with conn:
                conn.execute(
                    """
                    INSERT INTO gstr2b_recon_runs (
                        run_id, return_period, recipient_gstin, safe_end_state,
                        safe_claimable_itc, at_risk_itc, gstr2b_json, recon_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        run_id,
                        recon.return_period or "122026",
                        recon.recipient_gstin,
                        recon.safe_end_state.value,
                        str(_q(recon.safe_claimable_itc_table_4a5)),
                        str(_q(recon.at_risk_itc_missing_or_mismatch)),
                        gstr2b_json,
                        recon.model_dump_json(),
                        now,
                    ),
                )
                self._insert_audit(
                    conn,
                    entity_type="gstr2b_recon",
                    entity_id=run_id,
                    action="gstr2b_recon_saved",
                    actor=actor,
                    detail=(
                        f"Saved GSTR-2B recon ({recon.return_period or '122026'}): safe claim Rs "
                        f"{recon.safe_claimable_itc_table_4a5}, stuck Rs {recon.at_risk_itc_missing_or_mismatch}."
                    ),
                    created_at=now,
                )
        return WorkspaceGSTR2BSnapshot(
            run_id=run_id,
            return_period=recon.return_period,
            recipient_gstin=recon.recipient_gstin,
            safe_end_state=recon.safe_end_state,
            safe_claimable_itc_table_4a5=_q(recon.safe_claimable_itc_table_4a5),
            rcm_itc_table_4a3=_q(recon.rcm_itc_table_4a3),
            at_risk_itc_missing_or_mismatch=_q(recon.at_risk_itc_missing_or_mismatch),
            ineligible_itc_table_4d1=_q(recon.ineligible_itc_table_4d1),
            unbooked_only_in_2b_itc=_q(recon.unbooked_only_in_2b_itc),
            whatsapp_nudges=recon.whatsapp_nudges,
            plain_english_summary=recon.plain_english_summary,
            created_at=now,
        )

    def append_chat_exchange(
        self,
        user_text: str,
        assistant_text: str,
        *,
        mode: str = "deterministic_grounded",
        citations: tuple[ChatCitation, ...] = (),
        ai_cost_inr: Decimal = ZERO,
    ) -> tuple[ChatMessageRecord, ChatMessageRecord]:
        now = _now_iso()
        citations_json = json.dumps([c.model_dump(mode="json") for c in citations])
        cost_str = str(_q(ai_cost_inr))
        with self._connect() as conn:
            with conn:
                u_seq = self._next_seq(conn, "chat_messages", "seq_order")
                u_id = _new_id("msg")
                conn.execute(
                    """
                    INSERT INTO chat_messages (
                        msg_id, seq_order, role, content, mode, citations_json, ai_cost_inr, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (u_id, u_seq, "user", user_text, "founder", "[]", "0.00", now),
                )
                a_seq = u_seq + 1
                a_id = _new_id("msg")
                conn.execute(
                    """
                    INSERT INTO chat_messages (
                        msg_id, seq_order, role, content, mode, citations_json, ai_cost_inr, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (a_id, a_seq, "assistant", assistant_text, mode, citations_json, cost_str, now),
                )
                self._insert_audit(
                    conn,
                    entity_type="chat",
                    entity_id=a_id,
                    action="chat_asked",
                    actor="founder",
                    detail=f"Founder asked: {user_text[:100]}",
                    created_at=now,
                )
        user_msg = ChatMessageRecord(
            msg_id=u_id,
            role="user",
            content=user_text,
            mode="founder",
            citations=(),
            ai_cost_inr=ZERO,
            created_at=now,
        )
        asst_msg = ChatMessageRecord(
            msg_id=a_id,
            role="assistant",
            content=assistant_text,
            mode=mode,
            citations=citations,
            ai_cost_inr=_q(ai_cost_inr),
            created_at=now,
        )
        return user_msg, asst_msg

    def reset_workspace(self, *, actor: str = "founder") -> WorkspaceStateResponse:
        now = _now_iso()
        with self._connect() as conn:
            with conn:
                conn.execute("DELETE FROM purchase_bills")
                conn.execute("DELETE FROM sales_recon_runs")
                conn.execute("DELETE FROM gstr2b_recon_runs")
                conn.execute("DELETE FROM chat_messages")
                conn.execute("DELETE FROM audit_events")
                conn.execute("DELETE FROM gmail_synced_attachments")
                conn.execute("DELETE FROM bill_documents")
                conn.execute("DELETE FROM browser_sessions")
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
                        "default",
                    ),
                )
                self._set_sample_mode(conn, False)
                self._insert_audit(
                    conn,
                    entity_type="workspace",
                    entity_id="default",
                    action="workspace_reset",
                    actor=actor,
                    detail="Cleared saved sample books and started a fresh workspace.",
                    created_at=now,
                )
        return self.get_workspace_state()

    def seed_workspace(
        self,
        *,
        brand_profile: BrandProfile,
        bills: list[PurchaseBillDraft],
        sales_summary: SalesReconSummary,
        sales_recon_date: date,
        gstr2b_json: str,
        booking_date: date = DEFAULT_BOOKING_DATE,
        actor: str = "founder",
    ) -> WorkspaceStateResponse:
        now = _now_iso()
        with self._connect() as conn:
            with conn:
                conn.execute("DELETE FROM purchase_bills")
                conn.execute("DELETE FROM sales_recon_runs")
                conn.execute("DELETE FROM gstr2b_recon_runs")
                conn.execute("DELETE FROM chat_messages")
                conn.execute("DELETE FROM audit_events")
                conn.execute("DELETE FROM gmail_synced_attachments")
                conn.execute("DELETE FROM bill_documents")
                conn.execute("DELETE FROM browser_sessions")

                conn.execute(
                    """
                    UPDATE brand_profile
                    SET brand_name = ?, brand_gstin = ?, brand_state = ?,
                        entity_type = ?, prior_fy_turnover_inr = ?, updated_at = ?
                    WHERE brand_id = ?
                    """,
                    (
                        brand_profile.brand_name,
                        brand_profile.brand_gstin.strip().upper(),
                        normalize_state_code(brand_profile.brand_state),
                        brand_profile.entity_type.value,
                        str(_q(brand_profile.prior_fy_turnover_inr)),
                        now,
                        "default",
                    ),
                )

                profile = self._read_brand_profile(conn)
                batch = reconcile_purchase_bill_batch(
                    bills,
                    brand_state=profile.brand_state,
                    brand_gstin=profile.brand_gstin,
                    booking_date=booking_date,
                )
                for idx, (draft, res) in enumerate(zip(bills, batch.bills, strict=True), start=1):
                    conn.execute(
                        """
                        INSERT INTO purchase_bills (
                            bill_id, sort_order, draft_json, result_json, safe_end_state,
                            posted_to_ledger, founder_approved, vendor_name, invoice_no,
                            total_amount, eligible_goods_itc, eligible_services_itc, blocked_itc, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            res.bill_id,
                            idx,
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
                conn.execute(
                    """
                    INSERT INTO sales_recon_runs (
                        run_id, recon_date, seller_state, safe_end_state,
                        net_gst_sales_total, cod_pending_total, bank_received_total,
                        summary_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        sales_run_id,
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
                    booking_date=booking_date,
                )
                g2b_run_id = _new_id("G2B")
                conn.execute(
                    """
                    INSERT INTO gstr2b_recon_runs (
                        run_id, return_period, recipient_gstin, safe_end_state,
                        safe_claimable_itc, at_risk_itc, gstr2b_json, recon_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        g2b_run_id,
                        recon.return_period or "122026",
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
                conn.execute(
                    """
                    INSERT INTO chat_messages (
                        msg_id, seq_order, role, content, mode, citations_json, ai_cost_inr, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        _new_id("msg"),
                        1,
                        "assistant",
                        welcome_msg,
                        "deterministic_grounded",
                        json.dumps([c.model_dump(mode="json") for c in welcome_citations]),
                        "0.00",
                        now,
                    ),
                )
                self._set_sample_mode(conn, True)
                self._insert_audit(
                    conn,
                    entity_type="workspace",
                    entity_id="default",
                    action="workspace_seeded",
                    actor=actor,
                    detail=(
                        f"Seeded {len(bills)} purchase bills, Dec 2026 sales recon, and GSTR-2B recon into SQLite."
                    ),
                    created_at=now,
                )
        return self.get_workspace_state()

    def is_gmail_attachment_synced(
        self,
        gmail_message_id: str,
        gmail_attachment_id: str,
        *,
        account_id: str = "",
    ) -> str | None:
        """Return existing bill_id if this Gmail message+attachment was already imported."""
        acct = account_id.strip()
        sync_key = (
            f"{acct}:{gmail_message_id.strip()}:{gmail_attachment_id.strip()}"
            if acct
            else f"{gmail_message_id.strip()}:{gmail_attachment_id.strip()}"
        )
        with self._connect() as conn:
            row = conn.execute(
                "SELECT bill_id FROM gmail_synced_attachments WHERE sync_key = ?",
                (sync_key,),
            ).fetchone()
            return str(row["bill_id"]) if row is not None else None

    def is_gmail_message_filename_synced(
        self,
        gmail_message_id: str,
        filename: str,
        *,
        account_id: str = "",
    ) -> str | None:
        """Return existing bill_id if this Gmail message+filename was already processed (survives rotating attachmentIds)."""
        msg_id = gmail_message_id.strip()
        clean_fn = filename.strip().lower()
        if not msg_id or not clean_fn:
            return None
        acct = account_id.strip()
        with self._connect() as conn:
            if acct:
                row = conn.execute(
                    """
                    SELECT bill_id FROM gmail_synced_attachments
                    WHERE gmail_message_id = ? AND LOWER(filename) = ? AND sync_key LIKE ?
                    LIMIT 1
                    """,
                    (msg_id, clean_fn, f"{acct}:%"),
                ).fetchone()
            else:
                row = conn.execute(
                    """
                    SELECT bill_id FROM gmail_synced_attachments
                    WHERE gmail_message_id = ? AND LOWER(filename) = ?
                    LIMIT 1
                    """,
                    (msg_id, clean_fn),
                ).fetchone()
            return str(row["bill_id"]) if row is not None else None

    def save_bill_document(
        self,
        bill_id: str,
        *,
        filename: str,
        mime_type: str,
        file_bytes: bytes,
    ) -> str:
        """Persist raw invoice PDF/image bytes in SQLite and return its SHA-256 hex digest."""
        sha256 = hashlib.sha256(file_bytes).hexdigest()
        now = _now_iso()
        with self._connect() as conn:
            with conn:
                conn.execute(
                    """
                    INSERT INTO bill_documents (
                        bill_id, filename, mime_type, content_sha256, file_bytes, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(bill_id) DO UPDATE SET
                        filename = excluded.filename,
                        mime_type = excluded.mime_type,
                        content_sha256 = excluded.content_sha256,
                        file_bytes = excluded.file_bytes,
                        created_at = excluded.created_at
                    """,
                    (
                        bill_id.strip(),
                        filename.strip() or "invoice",
                        mime_type.strip() or "application/pdf",
                        sha256,
                        file_bytes,
                        now,
                    ),
                )
        return sha256

    def get_bill_document(self, bill_id: str) -> tuple[str, str, bytes] | None:
        """Return (filename, mime_type, file_bytes) for a stored purchase bill document."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT filename, mime_type, file_bytes FROM bill_documents WHERE bill_id = ?",
                (bill_id.strip(),),
            ).fetchone()
            if row is None:
                return None
            return str(row["filename"]), str(row["mime_type"]), bytes(row["file_bytes"])

    def get_bill_document_ids(self) -> set[str]:
        """Return all bill_ids that have raw document bytes stored locally."""
        with self._connect() as conn:
            rows = conn.execute("SELECT bill_id FROM bill_documents").fetchall()
            return {str(r["bill_id"]) for r in rows}

    def find_existing_bill_by_sha256(self, content_sha256: str) -> str | None:
        """Return an active purchase bill_id whose stored file matches this exact SHA-256."""
        digest = content_sha256.strip().lower()
        if not digest:
            return None
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT d.bill_id FROM bill_documents d
                INNER JOIN purchase_bills p ON d.bill_id = p.bill_id
                WHERE d.content_sha256 = ?
                LIMIT 1
                """,
                (digest,),
            ).fetchone()
            return str(row["bill_id"]) if row is not None else None

    def cleanup_invalid_bills(self, *, actor: str = "founder") -> tuple[int, WorkspaceStateResponse]:
        """Remove unapproved failed/blocked/invalid Gmail or zero-value bill imports cleanly."""
        now = _now_iso()
        removed_ids: list[str] = []
        with self._connect() as conn:
            with conn:
                profile = self._read_brand_profile(conn)
                own_gstin = profile.brand_gstin.strip().upper()
                raw_brand = profile.brand_name.strip().lower()
                clean_brand = (
                    ""
                    if raw_brand in {"", "your d2c brand", "d2c brand"}
                    else " ".join(
                        re.sub(
                            r"\b(?:llp|pvt|ltd|private|limited|inc|llc|co)\b\.?",
                            "",
                            raw_brand,
                        )
                        .replace(".", " ")
                        .split()
                    ).strip()
                )
                rows = conn.execute(
                    """
                    SELECT bill_id, draft_json, safe_end_state, founder_approved, vendor_name, total_amount
                    FROM purchase_bills
                    """
                ).fetchall()
                for r in rows:
                    if bool(r["founder_approved"]):
                        continue
                    bid = str(r["bill_id"])
                    state = str(r["safe_end_state"])
                    vname = str(r["vendor_name"] or "").strip()
                    tot = Decimal(str(r["total_amount"] or "0.00"))
                    draft = PurchaseBillDraft.model_validate_json(str(r["draft_json"]))
                    is_own_sales_gmail = draft.source.value == "gmail_sync" and (
                        (len(own_gstin) == 15 and draft.vendor_gstin.strip().upper() == own_gstin)
                        or (len(clean_brand) >= 4 and vname.lower().startswith(clean_brand))
                    )
                    is_blocked_gmail = (
                        draft.source.value == "gmail_sync"
                        and state == SafeEndState.HARD_INTEGRITY_BLOCK.value
                    )
                    if (
                        (tot <= ZERO and state == SafeEndState.HARD_INTEGRITY_BLOCK.value)
                        or (tot <= ZERO and draft.extractor_mode in {"gemini_error_fallback", "offline_vision_stub", "empty_input"})
                        or (tot <= ZERO and not vname)
                        or is_blocked_gmail
                        or is_own_sales_gmail
                    ):
                        removed_ids.append(bid)

                if removed_ids:
                    placeholders = ",".join("?" for _ in removed_ids)
                    conn.execute(
                        f"DELETE FROM purchase_bills WHERE bill_id IN ({placeholders})",
                        removed_ids,
                    )
                    conn.execute(
                        f"DELETE FROM gmail_synced_attachments WHERE bill_id IN ({placeholders})",
                        removed_ids,
                    )
                    conn.execute(
                        f"DELETE FROM bill_documents WHERE bill_id IN ({placeholders})",
                        removed_ids,
                    )
                    profile = self._read_brand_profile(conn)
                    drafts = self._reconcile_and_sync_bills(conn, profile=profile, now=now)
                    self._refresh_latest_gstr2b_if_present(conn, profile=profile, drafts=drafts)
                    self._insert_audit(
                        conn,
                        entity_type="purchase_bill",
                        entity_id="cleanup",
                        action="bills_cleaned",
                        actor=actor,
                        detail=f"Removed {len(removed_ids)} failed or unreadable bill import(s).",
                        created_at=now,
                    )
        return len(removed_ids), self.get_workspace_state()

    def find_existing_bill_by_vendor_invoice(
        self,
        *,
        vendor_gstin: str,
        invoice_no: str,
        vendor_name: str = "",
    ) -> str | None:
        """Detect cross-inbox CC duplicates by matching Vendor GSTIN (or foreign vendor name) + Invoice No."""
        inv = invoice_no.strip().upper()
        if not inv:
            return None
        gstin = vendor_gstin.strip().upper()
        vname = vendor_name.strip().lower()
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT bill_id, draft_json FROM purchase_bills ORDER BY sort_order ASC"
            ).fetchall()
        for row in rows:
            draft = PurchaseBillDraft.model_validate_json(str(row["draft_json"]))
            if draft.invoice_no.strip().upper() != inv:
                continue
            d_gstin = draft.vendor_gstin.strip().upper()
            if gstin and d_gstin == gstin:
                return str(row["bill_id"])
            if (
                not gstin
                and not d_gstin
                and vname
                and draft.vendor_name.strip().lower() == vname
            ):
                return str(row["bill_id"])
        return None

    def record_gmail_synced_attachment(
        self,
        *,
        gmail_message_id: str,
        gmail_attachment_id: str,
        sender: str,
        subject: str,
        filename: str,
        bill_id: str,
        account_id: str = "",
        actor: str = "gmail_connector",
    ) -> None:
        """Record an imported Gmail attachment so re-syncing never creates duplicate bills."""
        now = _now_iso()
        acct = account_id.strip()
        sync_key = (
            f"{acct}:{gmail_message_id.strip()}:{gmail_attachment_id.strip()}"
            if acct
            else f"{gmail_message_id.strip()}:{gmail_attachment_id.strip()}"
        )
        with self._connect() as conn:
            with conn:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO gmail_synced_attachments (
                        sync_key, gmail_message_id, gmail_attachment_id,
                        sender, subject, filename, bill_id, synced_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        sync_key,
                        gmail_message_id.strip(),
                        gmail_attachment_id.strip(),
                        sender.strip(),
                        subject.strip(),
                        filename.strip(),
                        bill_id.strip(),
                        now,
                    ),
                )
                self._insert_audit(
                    conn,
                    entity_type="gmail_sync",
                    entity_id=bill_id.strip(),
                    action="invoice_imported",
                    actor=actor,
                    detail=f"Imported Gmail attachment '{filename.strip()}' from {sender.strip()} into {bill_id.strip()}.",
                    created_at=now,
                )

    def get_gmail_sync_stats(self) -> tuple[int, str]:
        """Return (total_synced_attachments, latest_synced_at_iso)."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS cnt, COALESCE(MAX(synced_at), '') AS last_ts FROM gmail_synced_attachments"
            ).fetchone()
            if row is None:
                return 0, ""
            return int(row["cnt"]), str(row["last_ts"])

    def save_browser_session(
        self,
        state: BrowserSessionState,
        *,
        action: str = "session_updated",
        actor: str = "founder",
    ) -> BrowserSessionState:
        """Persist Guided Browser Co-Pilot session state and log an audit trail event."""
        now = _now_iso()
        created = state.created_at or now
        updated = state.updated_at or now
        stored = state.model_copy(update={"created_at": created, "updated_at": updated})
        with self._connect() as conn:
            with conn:
                conn.execute(
                    """
                    INSERT INTO browser_sessions (
                        session_id, portal_type, session_status, safe_end_state,
                        state_json, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(session_id) DO UPDATE SET
                        session_status = excluded.session_status,
                        safe_end_state = excluded.safe_end_state,
                        state_json = excluded.state_json,
                        updated_at = excluded.updated_at
                    """,
                    (
                        stored.session_id,
                        stored.portal_type.value,
                        stored.session_status,
                        stored.safe_end_state.value,
                        stored.model_dump_json(),
                        created,
                        updated,
                    ),
                )
                self._insert_audit(
                    conn,
                    entity_type="browser_copilot",
                    entity_id=stored.session_id,
                    action=action,
                    actor=actor,
                    detail=(
                        f"{stored.portal_title} ({stored.session_status}): "
                        f"{stored.plain_english_summary[:180]}"
                    ),
                    created_at=updated,
                )
        return stored

    def get_browser_session(self, session_id: str) -> BrowserSessionState | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT state_json FROM browser_sessions WHERE session_id = ?",
                (session_id.strip(),),
            ).fetchone()
            if row is None:
                return None
            return BrowserSessionState.model_validate_json(str(row["state_json"]))

    def list_browser_sessions(self, limit: int = 15) -> list[BrowserSessionState]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT state_json FROM browser_sessions ORDER BY updated_at DESC LIMIT ?",
                (max(1, min(int(limit), 50)),),
            ).fetchall()
            return [BrowserSessionState.model_validate_json(str(r["state_json"])) for r in rows]

    def get_saved_drafts(self) -> list[PurchaseBillDraft]:
        with self._connect() as conn:
            return [d for _, d, _ in self._load_drafts_with_meta(conn)]

    def get_workspace_state(self) -> WorkspaceStateResponse:
        with self._connect() as conn:
            profile = self._read_brand_profile(conn)
            drafts_with_meta = self._load_drafts_with_meta(conn)
            drafts = [d for _, d, _ in drafts_with_meta]
            doc_ids = {
                str(r["bill_id"])
                for r in conn.execute("SELECT bill_id FROM bill_documents").fetchall()
            }

            batch = reconcile_purchase_bill_batch(
                drafts,
                brand_state=profile.brand_state,
                brand_gstin=profile.brand_gstin,
                booking_date=DEFAULT_BOOKING_DATE,
            )
            pending_bills: list[StoredPurchaseBill] = []
            verified_bills: list[StoredPurchaseBill] = []
            for (_, draft, updated_at), res in zip(drafts_with_meta, batch.bills, strict=True):
                stored = StoredPurchaseBill(
                    bill_id=res.bill_id,
                    draft=draft,
                    result=res,
                    has_document=res.bill_id in doc_ids,
                    updated_at=updated_at,
                )
                if res.safe_end_state == SafeEndState.AUTO_VERIFIED:
                    verified_bills.append(stored)
                else:
                    pending_bills.append(stored)

            dr_total = sum((p.dr for p in batch.trial_balance), ZERO)
            cr_total = sum((p.cr for p in batch.trial_balance), ZERO)
            books_balanced = dr_total == cr_total

            sales_snap: WorkspaceSalesSnapshot | None = None
            s_row = conn.execute(
                "SELECT * FROM sales_recon_runs ORDER BY rowid DESC LIMIT 1"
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
                )

            g2b_snap: WorkspaceGSTR2BSnapshot | None = None
            g_row = conn.execute(
                "SELECT * FROM gstr2b_recon_runs ORDER BY rowid DESC LIMIT 1"
            ).fetchone()
            if g_row is not None:
                recon = GSTR2BReconResult.model_validate_json(str(g_row["recon_json"]))
                g2b_snap = WorkspaceGSTR2BSnapshot(
                    run_id=str(g_row["run_id"]),
                    return_period=recon.return_period,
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
                )

            chat_rows = conn.execute(
                """
                SELECT * FROM (
                    SELECT * FROM chat_messages ORDER BY seq_order DESC LIMIT 50
                ) sub ORDER BY seq_order ASC
                """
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
                "SELECT * FROM audit_events ORDER BY seq_order DESC LIMIT 30"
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

            seeded = self._is_sample_mode(conn)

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
