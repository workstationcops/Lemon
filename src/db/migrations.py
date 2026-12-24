"""Numbered SQLite schema migration runner with automatic pre-migration snapshots.

Pure deterministic stdlib sqlite3 migrations:
- Zero AI or HTTP client imports (enforced by checks/lint_ai_boundary.py).
- Zero float() calls or float literals (enforced by checks/lint_decimal_money.py).
- Tracks schema version via PRAGMA user_version + schema_migrations audit table.
- Automatically snapshots existing non-empty databases before applying upgrades.
"""

from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path

from src.db.auto_backups import BACKUP_DIR_NAME, prune_auto_backups
from src.db.sample_company import (
    SAMPLE_BRAND_NAME,
    SAMPLE_GSTIN,
    has_any_books,
    has_founder_books,
)

logger = logging.getLogger("lemon.db")

DEFAULT_COMPANY_ID = "default"
LATEST_SCHEMA_VERSION = 11

_MMYYYY_RE = re.compile(r"^(0[1-9]|1[0-2])(20[1-9][0-9])$")


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def date_to_return_period(dt: date | None) -> str:
    """Convert a date to GST return period string 'MMYYYY', or '' if None."""
    if dt is None:
        return ""
    return f"{dt.month:02d}{dt.year:04d}"


def normalize_return_period(raw: str | None) -> str:
    """Validate and normalize a GST return period ('MMYYYY') or return '' when blank."""
    if raw is None:
        return ""
    cleaned = raw.strip()
    if not cleaned:
        return ""
    match = _MMYYYY_RE.match(cleaned)
    if not match:
        raise ValueError(
            f"Return period '{cleaned}' must be 6 digits MMYYYY (e.g. '122026' for Dec 2026)."
        )
    year = int(match.group(2))
    if year < 2017 or year > 2100:
        raise ValueError(f"Return period year '{year}' is out of supported GST range (2017-2100).")
    return cleaned


def date_to_indian_fy(dt: date | None, fy_start_month: int = 4) -> str:
    """Convert a date to Indian financial year string (e.g. '2026-27'), or '' if None."""
    if dt is None:
        return ""
    start_year = dt.year if dt.month >= fy_start_month else dt.year - 1
    end_year_short = (start_year + 1) % 100
    return f"{start_year:04d}-{end_year_short:02d}"


def return_period_to_fy(return_period: str, fy_start_month: int = 4) -> str:
    """Convert a valid 'MMYYYY' return period into Indian FY string (e.g. '2026-27')."""
    norm = normalize_return_period(return_period)
    if not norm:
        return ""
    month = int(norm[:2])
    year = int(norm[2:])
    start_year = year if month >= fy_start_month else year - 1
    end_year_short = (start_year + 1) % 100
    return f"{start_year:04d}-{end_year_short:02d}"


def _parse_iso_date(raw: str | None) -> date | None:
    if not raw:
        return None
    text = str(raw).strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        return None


def _money_text_from_docs(
    key: str, draft_obj: dict[str, object], result_obj: dict[str, object]
) -> str:
    for obj in (result_obj, draft_obj):
        raw = obj.get(key)
        if raw is None or str(raw).strip() == "":
            continue
        try:
            return str(Decimal(str(raw)).quantize(Decimal("0.01")))
        except (InvalidOperation, ValueError):
            continue
    return "0.00"


def _ensure_column(
    conn: sqlite3.Connection,
    table: str,
    column: str,
    ddl_type_default: str,
) -> None:
    cols = {
        str(row[1])
        for row in conn.execute(f"PRAGMA table_info({table})").fetchall()
    }
    if column not in cols:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl_type_default}")


def create_db_snapshot(
    db_path: Path,
    *,
    reason: str,
    from_version: int,
    to_version: int,
) -> Path | None:
    """Create a verified online SQLite snapshot before any risky change.

    Written under a temporary name and renamed once verified, so a half-written file is
    never offered for restore. Old automatic backups are pruned afterwards.
    """
    if not db_path.exists() or db_path.stat().st_size == 0:
        return None

    src_conn = sqlite3.connect(str(db_path), timeout=30)
    try:
        table_count_row = src_conn.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        ).fetchone()
        table_count = int(table_count_row[0]) if table_count_row is not None else 0
        if table_count == 0:
            return None

        snap_dir = db_path.parent / BACKUP_DIR_NAME
        snap_dir.mkdir(parents=True, exist_ok=True)
        utc_ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        safe_reason = re.sub(r"[^A-Za-z0-9_-]+", "_", reason).strip("_") or "snapshot"
        snap_name = (
            f"{db_path.stem}.{safe_reason}_v{from_version}_to_v{to_version}_"
            f"{utc_ts}_{uuid.uuid4().hex[:6]}.db"
        )
        snap_path = snap_dir / snap_name
        partial_path = snap_dir / f"{snap_name}.partial"

        try:
            dst_conn = sqlite3.connect(str(partial_path), timeout=30)
            try:
                src_conn.backup(dst_conn)
                integrity_row = dst_conn.execute("PRAGMA integrity_check").fetchone()
                integrity = str(integrity_row[0]) if integrity_row is not None else ""
                if integrity.lower() != "ok":
                    raise RuntimeError(f"Database snapshot failed integrity check: {integrity}")
            finally:
                dst_conn.close()
            os.replace(partial_path, snap_path)
        finally:
            partial_path.unlink(missing_ok=True)
    finally:
        src_conn.close()

    try:
        prune_auto_backups(db_path)
    except OSError as exc:
        logger.warning("Could not prune old backups (%s)", type(exc).__name__)
    return snap_path


def _migrate_v1_initial_schema(conn: sqlite3.Connection) -> None:
    """Create baseline Lemon workspace tables (equivalent to legacy v0 schema)."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS brand_profile (
            brand_id TEXT PRIMARY KEY,
            brand_name TEXT NOT NULL,
            brand_gstin TEXT NOT NULL,
            brand_state TEXT NOT NULL,
            entity_type TEXT NOT NULL,
            prior_fy_turnover_inr TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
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
        )
        """
    )
    conn.execute(
        """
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
        )
        """
    )
    conn.execute(
        """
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
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS chat_messages (
            msg_id TEXT PRIMARY KEY,
            seq_order INTEGER NOT NULL,
            role TEXT NOT NULL,
            content TEXT NOT NULL,
            mode TEXT NOT NULL,
            citations_json TEXT NOT NULL,
            ai_cost_inr TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS audit_events (
            event_id TEXT PRIMARY KEY,
            seq_order INTEGER NOT NULL,
            entity_type TEXT NOT NULL,
            entity_id TEXT NOT NULL,
            action TEXT NOT NULL,
            actor TEXT NOT NULL,
            detail TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS gmail_synced_attachments (
            sync_key TEXT PRIMARY KEY,
            gmail_message_id TEXT NOT NULL,
            gmail_attachment_id TEXT NOT NULL,
            sender TEXT NOT NULL,
            subject TEXT NOT NULL,
            filename TEXT NOT NULL,
            bill_id TEXT NOT NULL,
            synced_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS browser_sessions (
            session_id TEXT PRIMARY KEY,
            portal_type TEXT NOT NULL,
            session_status TEXT NOT NULL,
            safe_end_state TEXT NOT NULL,
            state_json TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS workspace_meta (
            meta_key TEXT PRIMARY KEY,
            meta_value TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS bill_documents (
            bill_id TEXT PRIMARY KEY,
            filename TEXT NOT NULL,
            mime_type TEXT NOT NULL,
            content_sha256 TEXT NOT NULL,
            file_bytes BLOB NOT NULL,
            created_at TEXT NOT NULL
        )
        """
    )
    row = conn.execute(
        "SELECT brand_id FROM brand_profile WHERE brand_id = ?",
        (DEFAULT_COMPANY_ID,),
    ).fetchone()
    if row is None:
        conn.execute(
            """
            INSERT INTO brand_profile (
                brand_id, brand_name, brand_gstin, brand_state,
                entity_type, prior_fy_turnover_inr, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                DEFAULT_COMPANY_ID,
                "",
                "",
                "MH",
                "private_limited",
                "15000000.00",
                _now_iso(),
            ),
        )


def insert_blank_company(conn: sqlite3.Connection, now: str) -> None:
    """The unnamed company a new install has, so Lemon opens on the welcome steps."""
    conn.execute(
        """
        INSERT INTO brand_profile (
            brand_id, brand_name, brand_gstin, brand_state,
            entity_type, prior_fy_turnover_inr, updated_at
        ) VALUES (?, '', '', 'MH', 'private_limited', '15000000.00', ?)
        """,
        (DEFAULT_COMPANY_ID, now),
    )
    conn.execute(
        """
        INSERT INTO companies (
            company_id, brand_name, gstin, state_code, entity_type,
            prior_fy_turnover_inr, fy_start_month, is_active, created_at, updated_at
        ) VALUES (?, '', '', 'MH', 'private_limited', '15000000.00', 4, 1, ?, ?)
        """,
        (DEFAULT_COMPANY_ID, now, now),
    )


def _migrate_v2_multi_company_period_and_uniqueness(conn: sqlite3.Connection) -> None:
    """Add schema_migrations, companies/gstins, return_period partitioning, and bill uniqueness."""
    now = _now_iso()

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS schema_migrations (
            version INTEGER PRIMARY KEY,
            name TEXT NOT NULL,
            applied_at TEXT NOT NULL,
            pre_migration_snapshot TEXT NOT NULL DEFAULT ''
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS companies (
            company_id TEXT PRIMARY KEY,
            brand_name TEXT NOT NULL,
            gstin TEXT NOT NULL,
            state_code TEXT NOT NULL,
            entity_type TEXT NOT NULL,
            prior_fy_turnover_inr TEXT NOT NULL,
            fy_start_month INTEGER NOT NULL DEFAULT 4,
            is_active INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS company_gstins (
            gstin_id TEXT PRIMARY KEY,
            company_id TEXT NOT NULL,
            gstin TEXT NOT NULL,
            state_code TEXT NOT NULL,
            label TEXT NOT NULL DEFAULT 'Primary',
            is_primary INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            UNIQUE(company_id, gstin),
            FOREIGN KEY (company_id) REFERENCES companies(company_id) ON DELETE CASCADE
        )
        """
    )

    profile_rows = conn.execute(
        """
        SELECT brand_id, brand_name, brand_gstin, brand_state,
               entity_type, prior_fy_turnover_inr, updated_at
        FROM brand_profile
        """
    ).fetchall()
    for pr in profile_rows:
        cid = str(pr[0]).strip() or DEFAULT_COMPANY_ID
        bname = str(pr[1]).strip()
        gstin = str(pr[2]).strip().upper()
        state = str(pr[3]).strip().upper() or "MH"
        etype = str(pr[4]).strip() or "private_limited"
        turnover = str(pr[5]).strip() or "15000000.00"
        updated = str(pr[6]).strip() or now
        conn.execute(
            """
            INSERT OR IGNORE INTO companies (
                company_id, brand_name, gstin, state_code, entity_type,
                prior_fy_turnover_inr, fy_start_month, is_active, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, 4, 1, ?, ?)
            """,
            (cid, bname, gstin, state, etype, turnover, updated, updated),
        )

    default_comp = conn.execute(
        "SELECT company_id FROM companies WHERE company_id = ?",
        (DEFAULT_COMPANY_ID,),
    ).fetchone()
    if default_comp is None:
        conn.execute(
            """
            INSERT INTO companies (
                company_id, brand_name, gstin, state_code, entity_type,
                prior_fy_turnover_inr, fy_start_month, is_active, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, 4, 1, ?, ?)
            """,
            (
                DEFAULT_COMPANY_ID,
                "",
                "",
                "MH",
                "private_limited",
                "15000000.00",
                now,
                now,
            ),
        )

    comp_rows = conn.execute(
        "SELECT company_id, gstin, state_code, created_at FROM companies"
    ).fetchall()
    for cr in comp_rows:
        cid = str(cr[0])
        gstin = str(cr[1]).strip().upper()
        state = str(cr[2]).strip().upper() or "MH"
        created = str(cr[3]).strip() or now
        if gstin:
            conn.execute(
                """
                INSERT OR IGNORE INTO company_gstins (
                    gstin_id, company_id, gstin, state_code, label, is_primary, created_at
                ) VALUES (?, ?, ?, ?, 'Primary', 1, ?)
                """,
                (f"gstin-{uuid.uuid4().hex[:12]}", cid, gstin, state, created),
            )

    _ensure_column(conn, "purchase_bills", "company_id", "TEXT NOT NULL DEFAULT 'default'")
    _ensure_column(conn, "purchase_bills", "return_period", "TEXT NOT NULL DEFAULT ''")
    _ensure_column(conn, "purchase_bills", "vendor_gstin", "TEXT NOT NULL DEFAULT ''")
    _ensure_column(conn, "purchase_bills", "invoice_fy", "TEXT NOT NULL DEFAULT ''")
    _ensure_column(conn, "purchase_bills", "taxable_value", "TEXT NOT NULL DEFAULT '0.00'")
    _ensure_column(conn, "purchase_bills", "cgst", "TEXT NOT NULL DEFAULT '0.00'")
    _ensure_column(conn, "purchase_bills", "sgst", "TEXT NOT NULL DEFAULT '0.00'")
    _ensure_column(conn, "purchase_bills", "igst", "TEXT NOT NULL DEFAULT '0.00'")

    _ensure_column(conn, "sales_recon_runs", "company_id", "TEXT NOT NULL DEFAULT 'default'")
    _ensure_column(conn, "sales_recon_runs", "return_period", "TEXT NOT NULL DEFAULT ''")

    _ensure_column(conn, "gstr2b_recon_runs", "company_id", "TEXT NOT NULL DEFAULT 'default'")
    _ensure_column(conn, "chat_messages", "company_id", "TEXT NOT NULL DEFAULT 'default'")
    _ensure_column(conn, "audit_events", "company_id", "TEXT NOT NULL DEFAULT 'default'")
    _ensure_column(conn, "gmail_synced_attachments", "company_id", "TEXT NOT NULL DEFAULT 'default'")
    _ensure_column(conn, "browser_sessions", "company_id", "TEXT NOT NULL DEFAULT 'default'")
    _ensure_column(conn, "bill_documents", "company_id", "TEXT NOT NULL DEFAULT 'default'")

    # Backfill existing purchase_bills metadata from draft_json
    bill_rows = conn.execute(
        "SELECT bill_id, draft_json, result_json, vendor_gstin, return_period, invoice_fy "
        "FROM purchase_bills"
    ).fetchall()
    for br in bill_rows:
        bid = str(br[0])
        raw_draft = str(br[1])
        raw_result = str(br[2] or "")
        cur_vgstin = str(br[3] or "").strip().upper()
        cur_period = str(br[4] or "").strip()
        cur_fy = str(br[5] or "").strip()
        try:
            draft_obj = json.loads(raw_draft)
        except json.JSONDecodeError:
            draft_obj = {}
        if not isinstance(draft_obj, dict):
            draft_obj = {}
        try:
            result_obj = json.loads(raw_result) if raw_result.strip() else {}
        except json.JSONDecodeError:
            result_obj = {}
        if not isinstance(result_obj, dict):
            result_obj = {}
        if not cur_vgstin:
            cur_vgstin = str(draft_obj.get("vendor_gstin") or "").strip().upper()
        inv_dt = _parse_iso_date(draft_obj.get("invoice_date"))
        if not cur_period and inv_dt is not None:
            cur_period = date_to_return_period(inv_dt)
        if not cur_fy:
            if inv_dt is not None:
                cur_fy = date_to_indian_fy(inv_dt)
            elif cur_period:
                cur_fy = return_period_to_fy(cur_period)
        conn.execute(
            """
            UPDATE purchase_bills
            SET vendor_gstin = ?, return_period = ?, invoice_fy = ?,
                taxable_value = ?, cgst = ?, sgst = ?, igst = ?
            WHERE bill_id = ?
            """,
            (
                cur_vgstin,
                cur_period,
                cur_fy,
                _money_text_from_docs("taxable_value", draft_obj, result_obj),
                _money_text_from_docs("cgst", draft_obj, result_obj),
                _money_text_from_docs("sgst", draft_obj, result_obj),
                _money_text_from_docs("igst", draft_obj, result_obj),
                bid,
            ),
        )

    # Backfill return_period on existing sales_recon_runs
    sales_rows = conn.execute(
        "SELECT run_id, recon_date, return_period FROM sales_recon_runs"
    ).fetchall()
    for sr in sales_rows:
        rid = str(sr[0])
        cur_period = str(sr[2] or "").strip()
        if not cur_period:
            rd = _parse_iso_date(str(sr[1]))
            if rd is not None:
                conn.execute(
                    "UPDATE sales_recon_runs SET return_period = ? WHERE run_id = ?",
                    (date_to_return_period(rd), rid),
                )

    conn.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS uq_purchase_bills_company_vendor_inv_fy
        ON purchase_bills (company_id, vendor_gstin, UPPER(TRIM(invoice_no)), invoice_fy)
        WHERE vendor_gstin != ''
          AND TRIM(invoice_no) != ''
          AND INSTR(invoice_no, '?') = 0
          AND INSTR(UPPER(invoice_no), 'UNCLEAR') = 0
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_purchase_bills_company_period
        ON purchase_bills (company_id, return_period, sort_order)
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_sales_recon_company_period
        ON sales_recon_runs (company_id, return_period)
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_gstr2b_recon_company_period
        ON gstr2b_recon_runs (company_id, return_period)
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_chat_messages_company_seq
        ON chat_messages (company_id, seq_order)
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_audit_events_company_seq
        ON audit_events (company_id, seq_order)
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_gmail_synced_company
        ON gmail_synced_attachments (company_id, gmail_message_id)
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_browser_sessions_company
        ON browser_sessions (company_id, updated_at)
        """
    )

    conn.execute(
        """
        INSERT OR IGNORE INTO workspace_meta (meta_key, meta_value)
        VALUES ('active_company_id', ?)
        """,
        (DEFAULT_COMPANY_ID,),
    )


def _migrate_v3_sku_hsn_overrides(conn: sqlite3.Connection) -> None:
    """Add per-company user-editable SKU-to-HSN override table and lookup index."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS sku_hsn_overrides (
            override_id TEXT PRIMARY KEY,
            company_id TEXT NOT NULL DEFAULT 'default',
            sku TEXT NOT NULL,
            sku_norm TEXT NOT NULL,
            hsn_code TEXT NOT NULL,
            description TEXT NOT NULL DEFAULT '',
            uqc TEXT NOT NULL DEFAULT '',
            custom_gst_rate TEXT NOT NULL DEFAULT '',
            effective_from TEXT NOT NULL DEFAULT '',
            effective_to TEXT NOT NULL DEFAULT '',
            notes TEXT NOT NULL DEFAULT '',
            updated_by TEXT NOT NULL DEFAULT 'founder',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE(company_id, sku_norm),
            FOREIGN KEY (company_id) REFERENCES companies(company_id) ON DELETE CASCADE
        )
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_sku_hsn_overrides_company_sku
        ON sku_hsn_overrides (company_id, sku_norm)
        """
    )


def _migrate_v4_credit_note_sequences(conn: sqlite3.Connection) -> None:
    """Add persistent per-company FY credit note sequence counter table."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS credit_note_sequences (
            company_id TEXT NOT NULL DEFAULT 'default',
            financial_year TEXT NOT NULL,
            prefix TEXT NOT NULL DEFAULT 'CN',
            last_seq INTEGER NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (company_id, financial_year, prefix),
            FOREIGN KEY (company_id) REFERENCES companies(company_id) ON DELETE CASCADE
        )
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_credit_note_sequences_company_fy
        ON credit_note_sequences (company_id, financial_year)
        """
    )


def _migrate_v5_opening_credit_ledger(conn: sqlite3.Connection) -> None:
    """Add per-company per-period opening Electronic Credit Ledger balance table."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS electronic_credit_ledger_opening (
            company_id TEXT NOT NULL DEFAULT 'default',
            return_period TEXT NOT NULL,
            opening_itc_igst TEXT NOT NULL DEFAULT '0.00',
            opening_itc_cgst TEXT NOT NULL DEFAULT '0.00',
            opening_itc_sgst TEXT NOT NULL DEFAULT '0.00',
            updated_at TEXT NOT NULL,
            PRIMARY KEY (company_id, return_period),
            FOREIGN KEY (company_id) REFERENCES companies(company_id) ON DELETE CASCADE
        )
        """
    )


def _migrate_v6_tds_register(conn: sqlite3.Connection) -> None:
    """Add per-company TDS register entries and vendor FY cumulative totals tables."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS tds_register_entries (
            entry_id TEXT PRIMARY KEY,
            company_id TEXT NOT NULL DEFAULT 'default',
            financial_year TEXT NOT NULL,
            return_period TEXT NOT NULL,
            quarter TEXT NOT NULL,
            invoice_date TEXT NOT NULL,
            invoice_no TEXT NOT NULL DEFAULT '',
            vendor_key TEXT NOT NULL,
            vendor_name TEXT NOT NULL,
            vendor_pan TEXT NOT NULL DEFAULT '',
            vendor_gstin TEXT NOT NULL DEFAULT '',
            deductee_type TEXT NOT NULL,
            section_enum TEXT NOT NULL,
            section_code TEXT NOT NULL,
            threshold_bucket TEXT NOT NULL,
            challan_281_code TEXT NOT NULL DEFAULT '',
            challan_281_major_head TEXT NOT NULL DEFAULT '0020',
            tds_return_form TEXT NOT NULL DEFAULT '26Q',
            invoice_taxable_inr TEXT NOT NULL,
            gst_amount_inr TEXT NOT NULL DEFAULT '0.00',
            gross_invoice_inr TEXT NOT NULL DEFAULT '0.00',
            prior_fy_spend_inr TEXT NOT NULL DEFAULT '0.00',
            new_fy_cumulative_spend_inr TEXT NOT NULL DEFAULT '0.00',
            tds_applicable INTEGER NOT NULL DEFAULT 0,
            tds_rate TEXT NOT NULL DEFAULT '0.00',
            tds_amount_inr TEXT NOT NULL DEFAULT '0.00',
            catchup_tds_inr TEXT NOT NULL DEFAULT '0.00',
            total_tds_payable_inr TEXT NOT NULL DEFAULT '0.00',
            net_payable_to_vendor_inr TEXT NOT NULL DEFAULT '0.00',
            rcm_igst_inr TEXT NOT NULL DEFAULT '0.00',
            sec_206aa_applied INTEGER NOT NULL DEFAULT 0,
            sec_195_dtaa_review_required INTEGER NOT NULL DEFAULT 0,
            tds_deposit_due_date TEXT NOT NULL DEFAULT '',
            form_26q_due_date TEXT NOT NULL DEFAULT '',
            safe_end_state TEXT NOT NULL,
            result_json TEXT NOT NULL,
            created_at TEXT NOT NULL,
            FOREIGN KEY (company_id) REFERENCES companies(company_id) ON DELETE CASCADE
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS tds_vendor_fy_totals (
            company_id TEXT NOT NULL DEFAULT 'default',
            financial_year TEXT NOT NULL,
            vendor_key TEXT NOT NULL,
            threshold_bucket TEXT NOT NULL,
            vendor_name TEXT NOT NULL,
            vendor_pan TEXT NOT NULL DEFAULT '',
            cumulative_taxable_inr TEXT NOT NULL DEFAULT '0.00',
            cumulative_tds_deducted_inr TEXT NOT NULL DEFAULT '0.00',
            entry_count INTEGER NOT NULL DEFAULT 0,
            last_invoice_date TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL,
            PRIMARY KEY (company_id, financial_year, vendor_key, threshold_bucket),
            FOREIGN KEY (company_id) REFERENCES companies(company_id) ON DELETE CASCADE
        )
        """
    )
    conn.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS uq_tds_entries_company_vendor_inv_fy_sec
        ON tds_register_entries (
            company_id, vendor_key, UPPER(TRIM(invoice_no)), financial_year, section_enum
        )
        WHERE TRIM(invoice_no) != ''
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_tds_entries_company_fy_vendor
        ON tds_register_entries (company_id, financial_year, vendor_key, threshold_bucket)
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_tds_entries_company_fy_quarter
        ON tds_register_entries (company_id, financial_year, quarter)
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_tds_entries_company_period
        ON tds_register_entries (company_id, return_period)
        """
    )


def _is_loaded_with_sample(conn: sqlite3.Connection, company_id: str) -> bool:
    """Was the sample brand the last thing loaded into this company?"""
    key = "sample_mode" if company_id == DEFAULT_COMPANY_ID else f"sample_mode:{company_id}"
    row = conn.execute(
        "SELECT meta_value FROM workspace_meta WHERE meta_key = ?", (key,)
    ).fetchone()
    if row is not None:
        return str(row[0]) == "1"
    lifecycle = conn.execute(
        """
        SELECT action FROM audit_events
        WHERE company_id = ?
          AND action IN ('workspace_seeded', 'workspace_reset', 'profile_updated')
        ORDER BY seq_order DESC LIMIT 1
        """,
        (company_id,),
    ).fetchone()
    return lifecycle is not None and str(lifecycle[0]) == "workspace_seeded"


def _migrate_v7_separate_sample_company(conn: sqlite3.Connection) -> None:
    """Mark the company holding the sample brand and drop demo identity nobody typed.

    No bills, sales, chat or audit rows are changed or removed. A company that mixes
    sample rows with the founder's own details is left alone; the screen offers to
    remove the sample entries instead of this migration guessing.
    """
    _ensure_column(
        conn, "companies", "is_sample", "is_sample INTEGER NOT NULL DEFAULT 0"
    )
    _ensure_column(conn, "purchase_bills", "taxable_value", "TEXT NOT NULL DEFAULT '0.00'")
    _ensure_column(conn, "purchase_bills", "cgst", "TEXT NOT NULL DEFAULT '0.00'")
    _ensure_column(conn, "purchase_bills", "sgst", "TEXT NOT NULL DEFAULT '0.00'")
    _ensure_column(conn, "purchase_bills", "igst", "TEXT NOT NULL DEFAULT '0.00'")
    bill_rows = conn.execute(
        "SELECT bill_id, draft_json, result_json FROM purchase_bills"
    ).fetchall()
    for br in bill_rows:
        try:
            draft_obj = json.loads(str(br[1]))
        except json.JSONDecodeError:
            draft_obj = {}
        if not isinstance(draft_obj, dict):
            draft_obj = {}
        try:
            result_obj = json.loads(str(br[2] or ""))
        except json.JSONDecodeError:
            result_obj = {}
        if not isinstance(result_obj, dict):
            result_obj = {}
        conn.execute(
            """
            UPDATE purchase_bills
            SET taxable_value = ?, cgst = ?, sgst = ?, igst = ?
            WHERE bill_id = ?
            """,
            (
                _money_text_from_docs("taxable_value", draft_obj, result_obj),
                _money_text_from_docs("cgst", draft_obj, result_obj),
                _money_text_from_docs("sgst", draft_obj, result_obj),
                _money_text_from_docs("igst", draft_obj, result_obj),
                str(br[0]),
            ),
        )
    companies = conn.execute(
        "SELECT company_id, brand_name, gstin, state_code, created_at FROM companies"
    ).fetchall()
    for row in companies:
        company_id = str(row[0])
        name = str(row[1]).strip()
        gstin = str(row[2]).strip().upper()
        other_gstins = conn.execute(
            "SELECT COUNT(*) FROM company_gstins WHERE company_id = ? AND gstin != ?",
            (company_id, SAMPLE_GSTIN),
        ).fetchone()[0]
        if gstin != SAMPLE_GSTIN:
            if gstin:
                # Older versions added the demo number as a second registration.
                conn.execute(
                    "DELETE FROM company_gstins WHERE company_id = ? AND gstin = ?",
                    (company_id, SAMPLE_GSTIN),
                )
            continue
        if (
            _is_loaded_with_sample(conn, company_id)
            and not other_gstins
            and not has_founder_books(conn, company_id)
        ):
            conn.execute(
                "UPDATE companies SET is_sample = 1 WHERE company_id = ?", (company_id,)
            )
            conn.execute(
                """
                INSERT OR IGNORE INTO company_gstins (
                    gstin_id, company_id, gstin, state_code, label, is_primary, created_at
                ) VALUES (?, ?, ?, ?, 'Primary', 1, ?)
                """,
                (
                    f"gstin_{uuid.uuid4().hex[:12]}",
                    company_id,
                    SAMPLE_GSTIN,
                    str(row[3]),
                    str(row[4]),
                ),
            )
        elif name == SAMPLE_BRAND_NAME and not has_any_books(conn, company_id):
            # A placeholder the founder never filled in: show it as empty.
            conn.execute(
                "UPDATE companies SET brand_name = '', gstin = '' WHERE company_id = ?",
                (company_id,),
            )
            conn.execute(
                "UPDATE brand_profile SET brand_name = '', brand_gstin = '' WHERE brand_id = ?",
                (company_id,),
            )
            conn.execute(
                "DELETE FROM company_gstins WHERE company_id = ? AND gstin = ?",
                (company_id, SAMPLE_GSTIN),
            )


def _migrate_v8_sales_orders_bank_and_marketplace_runs(conn: sqlite3.Connection) -> None:
    """Persist per-order sales rows, bank recon runs, and marketplace sales runs."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS sales_orders (
            company_id TEXT NOT NULL,
            return_period TEXT NOT NULL,
            order_key TEXT NOT NULL,
            order_json TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (company_id, return_period, order_key)
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS sales_shipments (
            company_id TEXT NOT NULL,
            return_period TEXT NOT NULL,
            order_key TEXT NOT NULL,
            shipment_json TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (company_id, return_period, order_key)
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS sales_settlements (
            company_id TEXT NOT NULL,
            return_period TEXT NOT NULL,
            entity_key TEXT NOT NULL,
            settlement_json TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (company_id, return_period, entity_key)
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS bank_recon_runs (
            run_id TEXT PRIMARY KEY,
            company_id TEXT NOT NULL,
            return_period TEXT NOT NULL,
            bank_name TEXT NOT NULL,
            opening_balance TEXT NOT NULL,
            closing_balance TEXT NOT NULL,
            summary_json TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS marketplace_sales_runs (
            run_id TEXT PRIMARY KEY,
            company_id TEXT NOT NULL,
            return_period TEXT NOT NULL,
            channel TEXT NOT NULL,
            summary_json TEXT NOT NULL,
            outward_lines_json TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_sales_orders_company_period
        ON sales_orders (company_id, return_period)
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_sales_shipments_company_period
        ON sales_shipments (company_id, return_period)
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_sales_settlements_company_period
        ON sales_settlements (company_id, return_period)
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_bank_recon_runs_company_period
        ON bank_recon_runs (company_id, return_period)
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_marketplace_sales_runs_company_period
        ON marketplace_sales_runs (company_id, return_period)
        """
    )


def _migrate_v9_order_fixes_and_credit_note_numbers(conn: sqlite3.Connection) -> None:
    """Persist durable order fixes and stable credit-note numbers/dates with v8 backfill."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS sales_order_fixes (
            company_id TEXT NOT NULL,
            order_key TEXT NOT NULL,
            buyer_state TEXT NOT NULL DEFAULT '',
            buyer_gstin TEXT,
            export_choice TEXT NOT NULL DEFAULT '',
            zero_gst_confirmed INTEGER NOT NULL DEFAULT 0,
            gst_in_price INTEGER NOT NULL DEFAULT 0,
            charged_gst_confirmed INTEGER NOT NULL DEFAULT 0,
            refund_item TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL,
            PRIMARY KEY (company_id, order_key)
        )
        """
    )
    # A file that got this table before these columns existed.
    for column in ("gst_in_price", "charged_gst_confirmed"):
        _ensure_column(conn, "sales_order_fixes", column, "INTEGER NOT NULL DEFAULT 0")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS sales_credit_note_numbers (
            company_id TEXT NOT NULL,
            note_key TEXT NOT NULL,
            credit_note_no TEXT NOT NULL,
            note_date TEXT NOT NULL,
            date_is_estimated INTEGER NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (company_id, note_key),
            UNIQUE (company_id, credit_note_no)
        )
        """
    )

    # An uploaded order, parcel or payment is looked up by its number in all other months.
    # Without the month in it, SQLite does not use the index for that question.
    for table, key in (
        ("sales_orders", "order_key"),
        ("sales_shipments", "order_key"),
        ("sales_settlements", "entity_key"),
    ):
        conn.execute(
            f"CREATE INDEX IF NOT EXISTS idx_{table}_number "
            f"ON {table} (company_id, {key}, return_period)"
        )

    # Backfill the registry from the latest saved sales run of every company and month,
    # so existing credit notes keep the number they already have. One bad row never
    # fails the migration: malformed / clashing notes are skipped.
    latest_by_company_month: dict[tuple[str, str], str] = {}
    run_rows = conn.execute(
        """
        SELECT company_id, return_period, summary_json
        FROM sales_recon_runs
        ORDER BY rowid ASC
        """
    ).fetchall()
    for row in run_rows:
        company_id = str(row[0] or "").strip() or DEFAULT_COMPANY_ID
        period = str(row[1] or "").strip()
        if period:
            latest_by_company_month[(company_id, period)] = str(row[2] or "")
    now = _now_iso()
    for (company_id, _period), raw_summary in latest_by_company_month.items():
        try:
            summary_obj = json.loads(raw_summary)
        except (json.JSONDecodeError, TypeError, ValueError):
            continue
        if not isinstance(summary_obj, dict):
            continue
        raw_notes = summary_obj.get("credit_notes")
        if not isinstance(raw_notes, list):
            continue
        for raw_note in raw_notes:
            if not isinstance(raw_note, dict):
                continue
            try:
                note_no = str(raw_note.get("credit_note_no") or "").strip()
                raw_date = str(raw_note.get("credit_note_date") or "").strip()
                raw_order = str(raw_note.get("original_order_id") or "").strip()
                reason = str(raw_note.get("reason") or "").strip()
                if not note_no or not raw_date or not raw_order or not reason:
                    continue
                note_date = date.fromisoformat(raw_date[:10])
                order_key = raw_order.strip().lstrip("#").strip().upper()
                if not order_key:
                    continue
                reason_lower = reason.lower()
                if "rto" in reason_lower:
                    note_key = f"{order_key}|rto"
                elif "refund" in reason_lower or "partial" in reason_lower:
                    note_key = f"{order_key}|refund"
                else:
                    continue
                estimated = 1 if bool(raw_note.get("date_is_estimated")) else 0
                existing_key = conn.execute(
                    "SELECT 1 FROM sales_credit_note_numbers "
                    "WHERE company_id = ? AND note_key = ?",
                    (company_id, note_key),
                ).fetchone()
                if existing_key is not None:
                    continue
                existing_no = conn.execute(
                    "SELECT 1 FROM sales_credit_note_numbers "
                    "WHERE company_id = ? AND credit_note_no = ?",
                    (company_id, note_no),
                ).fetchone()
                if existing_no is not None:
                    continue
                conn.execute(
                    """
                    INSERT INTO sales_credit_note_numbers (
                        company_id, note_key, credit_note_no, note_date,
                        date_is_estimated, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        company_id,
                        note_key,
                        note_no,
                        note_date.isoformat(),
                        estimated,
                        now,
                    ),
                )
            except (ValueError, TypeError, sqlite3.IntegrityError):
                continue


def _migrate_v10_productivity_tables(conn: sqlite3.Connection) -> None:
    """Add tables for external invoice mappings, vendor memory, nudge tracking, and deadline dismissals."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS sales_invoice_mappings (
            company_id TEXT NOT NULL DEFAULT 'default',
            order_key TEXT NOT NULL,
            order_id TEXT NOT NULL DEFAULT '',
            source_app TEXT NOT NULL DEFAULT 'generic',
            invoice_number TEXT NOT NULL,
            raw_invoice_number TEXT NOT NULL DEFAULT '',
            invoice_date TEXT NOT NULL DEFAULT '',
            credit_note_no TEXT NOT NULL DEFAULT '',
            credit_note_date TEXT NOT NULL DEFAULT '',
            buyer_gstin TEXT NOT NULL DEFAULT '',
            hsn_code TEXT NOT NULL DEFAULT '',
            channel TEXT NOT NULL DEFAULT '',
            invoice_total TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL,
            PRIMARY KEY (company_id, order_key),
            FOREIGN KEY (company_id) REFERENCES companies(company_id) ON DELETE CASCADE
        )
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_sales_invoice_mappings_inv
        ON sales_invoice_mappings (company_id, invoice_number)
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS vendor_memory (
            memory_id TEXT PRIMARY KEY,
            company_id TEXT NOT NULL DEFAULT 'default',
            vendor_key TEXT NOT NULL,
            vendor_gstin TEXT NOT NULL DEFAULT '',
            vendor_name TEXT NOT NULL,
            vendor_name_norm TEXT NOT NULL,
            friendly_label TEXT NOT NULL DEFAULT '',
            expense_category TEXT NOT NULL DEFAULT '',
            claim_credit INTEGER NOT NULL DEFAULT 1,
            rcm_choice TEXT NOT NULL DEFAULT '',
            default_hsn_or_sac TEXT NOT NULL DEFAULT '',
            tds_applicable INTEGER NOT NULL DEFAULT 0,
            tds_section TEXT NOT NULL DEFAULT '',
            tds_deductee_type TEXT NOT NULL DEFAULT '',
            vendor_pan TEXT NOT NULL DEFAULT '',
            auto_confirm INTEGER NOT NULL DEFAULT 0,
            times_applied INTEGER NOT NULL DEFAULT 0,
            last_bill_id TEXT NOT NULL DEFAULT '',
            source TEXT NOT NULL DEFAULT 'learned',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE(company_id, vendor_key),
            FOREIGN KEY (company_id) REFERENCES companies(company_id) ON DELETE CASCADE
        )
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_vendor_memory_company_gstin
        ON vendor_memory (company_id, vendor_gstin)
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_vendor_memory_company_name
        ON vendor_memory (company_id, vendor_name_norm)
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS vendor_nudge_log (
            nudge_id TEXT PRIMARY KEY,
            company_id TEXT NOT NULL DEFAULT 'default',
            return_period TEXT NOT NULL DEFAULT '',
            vendor_gstin TEXT NOT NULL DEFAULT '',
            vendor_name TEXT NOT NULL,
            invoice_no TEXT NOT NULL,
            channel TEXT NOT NULL,
            recipient_contact TEXT NOT NULL DEFAULT '',
            stuck_itc TEXT NOT NULL DEFAULT '0.00',
            status TEXT NOT NULL DEFAULT 'sent',
            note TEXT NOT NULL DEFAULT '',
            nudged_at TEXT NOT NULL,
            FOREIGN KEY (company_id) REFERENCES companies(company_id) ON DELETE CASCADE
        )
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_vendor_nudge_log_company_inv
        ON vendor_nudge_log (company_id, return_period, vendor_gstin, invoice_no)
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_vendor_nudge_log_company_time
        ON vendor_nudge_log (company_id, nudged_at)
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS deadline_nudge_dismissals (
            company_id TEXT NOT NULL DEFAULT 'default',
            nudge_key TEXT NOT NULL,
            dismissed_until TEXT NOT NULL,
            dismissed_at TEXT NOT NULL,
            PRIMARY KEY (company_id, nudge_key),
            FOREIGN KEY (company_id) REFERENCES companies(company_id) ON DELETE CASCADE
        )
        """
    )


def _migrate_v11_company_rules_and_readings(conn: sqlite3.Connection) -> None:
    """Add each company's automation rules, saved bill readings and the last product check.

    A second bill with a known number but another amount can now be kept, as a stopped bill the
    founder can look at. Two bills that are not stopped still cannot share a number.
    """
    conn.execute("DROP INDEX IF EXISTS uq_purchase_bills_company_vendor_inv_fy")
    conn.execute(
        """
        CREATE UNIQUE INDEX uq_purchase_bills_company_vendor_inv_fy
        ON purchase_bills (company_id, vendor_gstin, UPPER(TRIM(invoice_no)), invoice_fy)
        WHERE vendor_gstin != ''
          AND TRIM(invoice_no) != ''
          AND INSTR(invoice_no, '?') = 0
          AND INSTR(UPPER(invoice_no), 'UNCLEAR') = 0
          AND safe_end_state != 'hard_integrity_block'
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS company_rules (
            company_id TEXT PRIMARY KEY,
            autonomy_mode TEXT NOT NULL DEFAULT 'autopilot',
            fx_rule TEXT NOT NULL DEFAULT 'official',
            updated_at TEXT NOT NULL,
            FOREIGN KEY (company_id) REFERENCES companies(company_id) ON DELETE CASCADE
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS reading_cache (
            company_id TEXT NOT NULL,
            content_sha256 TEXT NOT NULL,
            reader_version TEXT NOT NULL,
            draft_json TEXT NOT NULL,
            screening_json TEXT NOT NULL,
            cost_inr TEXT NOT NULL DEFAULT '0.00',
            created_at TEXT NOT NULL,
            PRIMARY KEY (company_id, content_sha256, reader_version),
            FOREIGN KEY (company_id) REFERENCES companies(company_id) ON DELETE CASCADE
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS catalog_checks (
            company_id TEXT PRIMARY KEY,
            filename TEXT NOT NULL DEFAULT '',
            result_json TEXT NOT NULL,
            created_at TEXT NOT NULL,
            FOREIGN KEY (company_id) REFERENCES companies(company_id) ON DELETE CASCADE
        )
        """
    )


@dataclass(frozen=True)
class MigrationSpec:
    version: int
    name: str
    apply: Callable[[sqlite3.Connection], None]


MIGRATIONS: tuple[MigrationSpec, ...] = (
    MigrationSpec(
        version=1,
        name="initial_workspace_schema",
        apply=_migrate_v1_initial_schema,
    ),
    MigrationSpec(
        version=2,
        name="multi_company_period_partitioning_and_bill_uniqueness",
        apply=_migrate_v2_multi_company_period_and_uniqueness,
    ),
    MigrationSpec(
        version=3,
        name="sku_hsn_overrides_table",
        apply=_migrate_v3_sku_hsn_overrides,
    ),
    MigrationSpec(
        version=4,
        name="credit_note_sequences_table",
        apply=_migrate_v4_credit_note_sequences,
    ),
    MigrationSpec(
        version=5,
        name="electronic_credit_ledger_opening_table",
        apply=_migrate_v5_opening_credit_ledger,
    ),
    MigrationSpec(
        version=6,
        name="tds_register_and_vendor_fy_totals",
        apply=_migrate_v6_tds_register,
    ),
    MigrationSpec(
        version=7,
        name="separate_sample_company",
        apply=_migrate_v7_separate_sample_company,
    ),
    MigrationSpec(
        version=8,
        name="sales_orders_bank_recon_and_marketplace_runs",
        apply=_migrate_v8_sales_orders_bank_and_marketplace_runs,
    ),
    MigrationSpec(
        version=9,
        name="sales_order_fixes_and_credit_note_numbers",
        apply=_migrate_v9_order_fixes_and_credit_note_numbers,
    ),
    MigrationSpec(
        version=10,
        name="productivity_invoice_mappings_vendor_memory_and_nudges",
        apply=_migrate_v10_productivity_tables,
    ),
    MigrationSpec(
        version=11,
        name="company_rules_saved_readings_and_product_check",
        apply=_migrate_v11_company_rules_and_readings,
    ),
)


def get_schema_version(db_path: Path) -> int:
    """Return current PRAGMA user_version for an existing SQLite database (0 if missing)."""
    if not db_path.exists():
        return 0
    conn = sqlite3.connect(str(db_path), timeout=30)
    try:
        row = conn.execute("PRAGMA user_version").fetchone()
        return int(row[0]) if row is not None else 0
    finally:
        conn.close()


def run_migrations(db_path: Path) -> tuple[int, Path | None]:
    """Upgrade SQLite schema atomically to LATEST_SCHEMA_VERSION with pre-migration snapshot."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=30, isolation_level=None)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=15000")

        ver_row = conn.execute("PRAGMA user_version").fetchone()
        current_version = int(ver_row[0]) if ver_row is not None else 0
        if current_version > LATEST_SCHEMA_VERSION:
            raise RuntimeError(
                f"Database schema version {current_version} is newer than supported version "
                f"{LATEST_SCHEMA_VERSION}. Upgrade Lemon before opening this database."
            )

        if current_version == LATEST_SCHEMA_VERSION:
            return current_version, None

        snapshot_path = create_db_snapshot(
            db_path,
            reason="pre_migration",
            from_version=current_version,
            to_version=LATEST_SCHEMA_VERSION,
        )
        snap_str = str(snapshot_path) if snapshot_path is not None else ""

        for spec in MIGRATIONS:
            if spec.version <= current_version:
                continue
            conn.execute("BEGIN IMMEDIATE")
            try:
                spec.apply(conn)
                conn.execute(f"PRAGMA user_version = {int(spec.version)}")
                has_mig_table = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_migrations'"
                ).fetchone()
                if has_mig_table is not None:
                    now = _now_iso()
                    if current_version == 0 and spec.version >= 2:
                        conn.execute(
                            """
                            INSERT OR IGNORE INTO schema_migrations (
                                version, name, applied_at, pre_migration_snapshot
                            ) VALUES (1, ?, ?, ?)
                            """,
                            ("initial_workspace_schema", now, snap_str),
                        )
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO schema_migrations (
                            version, name, applied_at, pre_migration_snapshot
                        ) VALUES (?, ?, ?, ?)
                        """,
                        (spec.version, spec.name, now, snap_str),
                    )
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

        return LATEST_SCHEMA_VERSION, snapshot_path
    finally:
        conn.close()
