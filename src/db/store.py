"""Local SQLite persistence store for Lemon D2C OS.

Pure deterministic stdlib sqlite3 persistence:
- Zero AI or HTTP client imports (enforced by checks/lint_ai_boundary.py).
- Zero float() calls or float literals (enforced by checks/lint_decimal_money.py).
- All Rupee figures stored as exact TEXT Decimal strings.
- Numbered PRAGMA user_version migrations with automatic pre-migration snapshots.
- Multi-company & return_period (MMYYYY) partitioning with immutable UUID bill_id.
- BEGIN IMMEDIATE write transactions and online SQLite ZIP+SHA-256 backup/restore.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import tempfile
import threading
import uuid
import zipfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import date, datetime, timezone
from decimal import ROUND_HALF_UP, Decimal
from io import BytesIO
from pathlib import Path
from typing import Any

from src.db.migrations import (
    DEFAULT_COMPANY_ID,
    LATEST_SCHEMA_VERSION,
    create_db_snapshot,
    date_to_indian_fy,
    date_to_return_period,
    get_schema_version,
    normalize_return_period,
    return_period_to_fy,
    run_migrations,
)
from src.engine.gst import VALID_STATE_CODES, _q, validate_gstin
from src.engine.gstr2b import reconcile_gstr2b
from src.engine.purchase_bills import reconcile_purchase_bill_batch
from src.engine.tds import (
    calculate_tds,
    derive_vendor_key,
    indian_fy_for_date,
    indian_quarter_for_date,
    normalize_indian_fy,
    normalize_tds_quarter,
    normalize_tds_section_code,
    threshold_bucket_for_section,
    validate_pan,
)
from src.ingest.gstr2b_json import parse_gstr2b_json
from src.ingest.shopify_csv import normalize_state_code
from src.schema import (
    AuditEventRecord,
    BrandProfile,
    BrandProfileUpdateRequest,
    BrowserSessionState,
    ChatCitation,
    ChatMessageRecord,
    CompanyCreateRequest,
    CompanyGSTINCreateRequest,
    CompanyGSTINRecord,
    CompanyRecord,
    EntityType,
    ExpenseCategory,
    GSTR2BReconResult,
    MetaTDSVendorKind,
    OpeningCreditLedgerRecord,
    PurchaseBillDraft,
    PurchaseBillResult,
    SafeEndState,
    SalesReconSummary,
    SKUHsnOverrideRecord,
    SKUHsnOverrideUpsertRequest,
    StoredPurchaseBill,
    TDSCheckRequest,
    TDSCheckResult,
    TDSDeducteeType,
    TDSRegisterCreateRequest,
    TDSRegisterEntryRecord,
    TDSSection,
    TDSVendorFYSummary,
    WorkspaceBillApproveRequest,
    WorkspaceGSTR2BSnapshot,
    WorkspaceSalesSnapshot,
    WorkspaceStateResponse,
    default_return_period,
    default_today_ist,
)

ZERO = Decimal("0.00")
RATE_PRECISION = Decimal("0.0001")
MAX_BACKUP_ZIP_BYTES = 200 * 1024 * 1024


def resolve_default_db_path() -> Path:
    """Resolve the default SQLite path (%LOCALAPPDATA%\\Lemon\\lemon.db or LEMON_DB_PATH)."""
    env_db = os.getenv("LEMON_DB_PATH", "").strip()
    if env_db:
        return Path(env_db).expanduser()
    local_app_data = os.getenv("LOCALAPPDATA", "").strip()
    if local_app_data:
        return Path(local_app_data) / "Lemon" / "lemon.db"
    return Path.home() / ".local" / "share" / "Lemon" / "lemon.db"


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


def _new_uuid_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4()}"


def _normalize_cn_financial_year(financial_year: str) -> tuple[str, str]:
    """Normalize '2026-27' or '2627' -> (canonical '2026-27', 4-digit CN tag '2627')."""
    raw = (financial_year or "").strip()
    full_match = re.fullmatch(r"(\d{4})-(\d{2})", raw)
    if full_match:
        start_year = int(full_match.group(1))
        end_short = int(full_match.group(2))
    else:
        short_match = re.fullmatch(r"(\d{2})(\d{2})", raw)
        if not short_match:
            raise ValueError(
                f"Financial year '{financial_year}' must look like '2026-27' or '2627'."
            )
        start_short = int(short_match.group(1))
        start_year = 2000 + start_short
        end_short = int(short_match.group(2))
    if end_short != (start_year + 1) % 100:
        raise ValueError(f"Financial year '{financial_year}' is not a contiguous Indian FY.")
    if start_year < 2017 or start_year > 2100:
        raise ValueError(f"Financial year '{financial_year}' is outside supported GST years.")
    return f"{start_year:04d}-{end_short:02d}", f"{start_year % 100:02d}{end_short:02d}"


def _sanitize_cn_prefix(prefix: str, fy_tag: str) -> str:
    """Sanitize CN prefix to ASCII uppercase alphanumerics clamped for the 16-char Rule 53(1A) cap."""
    clean = re.sub(r"[^A-Z0-9]", "", (prefix or "").strip().upper()) or "CN"
    max_prefix_len = max(1, 16 - len(fy_tag) - 2 - 4)
    return clean[:max_prefix_len]


def _format_cn_number(clean_prefix: str, fy_tag: str, seq: int) -> str:
    seq_str = f"{seq:04d}"
    max_prefix_len = 16 - len(fy_tag) - 2 - len(seq_str)
    if max_prefix_len < 1:
        raise ValueError("Credit note sequence exceeds the 16-character GSTN Rule 53(1A) limit.")
    prefix = clean_prefix[:max_prefix_len]
    return f"{prefix}-{fy_tag}-{seq_str}"


def _row_to_sku_override(row: sqlite3.Row) -> SKUHsnOverrideRecord:
    raw_rate = str(row["custom_gst_rate"] or "").strip()
    raw_from = str(row["effective_from"] or "").strip()
    raw_to = str(row["effective_to"] or "").strip()
    return SKUHsnOverrideRecord(
        override_id=str(row["override_id"]),
        company_id=str(row["company_id"]),
        sku=str(row["sku"]),
        hsn_code=str(row["hsn_code"]),
        description=str(row["description"] or ""),
        uqc=str(row["uqc"] or ""),
        custom_gst_rate=Decimal(raw_rate) if raw_rate else None,
        effective_from=date.fromisoformat(raw_from) if raw_from else None,
        effective_to=date.fromisoformat(raw_to) if raw_to else None,
        notes=str(row["notes"] or ""),
        updated_by=str(row["updated_by"] or "founder"),
        created_at=str(row["created_at"] or ""),
        updated_at=str(row["updated_at"] or ""),
    )


def _row_to_tds_entry_record(row: sqlite3.Row) -> TDSRegisterEntryRecord:
    raw_result = str(row["result_json"] or "{}")
    warnings: tuple[str, ...] = ()
    summary = ""
    try:
        parsed_result = TDSCheckResult.model_validate_json(raw_result)
        warnings = parsed_result.warnings
        summary = parsed_result.plain_english_summary
    except ValueError:
        warnings = ()
        summary = ""
    raw_deposit = str(row["tds_deposit_due_date"] or "").strip()
    raw_return_due = str(row["form_26q_due_date"] or "").strip()
    return TDSRegisterEntryRecord(
        entry_id=str(row["entry_id"]),
        company_id=str(row["company_id"]),
        financial_year=str(row["financial_year"]),
        return_period=str(row["return_period"]),
        quarter=str(row["quarter"]),
        invoice_date=date.fromisoformat(str(row["invoice_date"])),
        invoice_no=str(row["invoice_no"] or ""),
        vendor_key=str(row["vendor_key"]),
        vendor_name=str(row["vendor_name"]),
        vendor_pan=str(row["vendor_pan"] or ""),
        vendor_gstin=str(row["vendor_gstin"] or ""),
        deductee_type=TDSDeducteeType(str(row["deductee_type"])),
        section_enum=TDSSection(str(row["section_enum"])),
        section_code=str(row["section_code"]),
        threshold_bucket=str(row["threshold_bucket"]),
        challan_281_code=str(row["challan_281_code"] or ""),
        challan_281_major_head=str(row["challan_281_major_head"] or "0020"),
        tds_return_form=str(row["tds_return_form"] or "26Q"),
        invoice_taxable_inr=_q(Decimal(str(row["invoice_taxable_inr"]))),
        gst_amount_inr=_q(Decimal(str(row["gst_amount_inr"]))),
        gross_invoice_inr=_q(Decimal(str(row["gross_invoice_inr"]))),
        prior_fy_spend_inr=_q(Decimal(str(row["prior_fy_spend_inr"]))),
        new_fy_cumulative_spend_inr=_q(
            Decimal(str(row["new_fy_cumulative_spend_inr"]))
        ),
        tds_applicable=bool(int(row["tds_applicable"])),
        tds_rate=Decimal(str(row["tds_rate"])),
        tds_amount_inr=_q(Decimal(str(row["tds_amount_inr"]))),
        catchup_tds_inr=_q(Decimal(str(row["catchup_tds_inr"]))),
        total_tds_payable_inr=_q(Decimal(str(row["total_tds_payable_inr"]))),
        net_payable_to_vendor_inr=_q(Decimal(str(row["net_payable_to_vendor_inr"]))),
        rcm_igst_inr=_q(Decimal(str(row["rcm_igst_inr"]))),
        sec_206aa_applied=bool(int(row["sec_206aa_applied"])),
        sec_195_dtaa_review_required=bool(int(row["sec_195_dtaa_review_required"])),
        tds_deposit_due_date=date.fromisoformat(raw_deposit) if raw_deposit else None,
        form_26q_due_date=date.fromisoformat(raw_return_due) if raw_return_due else None,
        safe_end_state=SafeEndState(str(row["safe_end_state"])),
        warnings=warnings,
        plain_english_summary=summary,
        created_at=str(row["created_at"] or ""),
    )


class WorkspaceStore:
    """Thread-safe local SQLite workspace persisting multi-company books, approvals, chat, and audit logs."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._write_lock = threading.RLock()
        self.schema_version, self.last_migration_snapshot = run_migrations(self.db_path)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=30)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA busy_timeout=15000")
            yield conn
        finally:
            conn.close()

    @contextmanager
    def _write_tx(self) -> Iterator[sqlite3.Connection]:
        """Serialize writers and wrap read-modify-write sequences in BEGIN IMMEDIATE."""
        with self._write_lock:
            conn = sqlite3.connect(str(self.db_path), timeout=30, isolation_level=None)
            try:
                conn.row_factory = sqlite3.Row
                conn.execute("PRAGMA foreign_keys=ON")
                conn.execute("PRAGMA busy_timeout=15000")
                conn.execute("BEGIN IMMEDIATE")
                yield conn
                if conn.in_transaction:
                    conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def _next_seq(
        self,
        conn: sqlite3.Connection,
        table: str,
        col: str,
        *,
        company_id: str | None = None,
    ) -> int:
        # Table and column names are internal constants only.
        if company_id is not None:
            row = conn.execute(
                f"SELECT COALESCE(MAX({col}), 0) AS m FROM {table} WHERE company_id = ?",
                (company_id,),
            ).fetchone()
        else:
            row = conn.execute(f"SELECT COALESCE(MAX({col}), 0) AS m FROM {table}").fetchone()
        return int(row["m"]) + 1 if row is not None else 1

    def _resolve_company_id(
        self,
        conn: sqlite3.Connection,
        company_id: str | None = None,
    ) -> str:
        if company_id is not None and company_id.strip():
            cid = company_id.strip()
            exists = conn.execute(
                "SELECT company_id FROM companies WHERE company_id = ?",
                (cid,),
            ).fetchone()
            if exists is None:
                raise ValueError(f"Company '{cid}' was not found.")
            return cid

        meta_row = conn.execute(
            "SELECT meta_value FROM workspace_meta WHERE meta_key = ?",
            ("active_company_id",),
        ).fetchone()
        if meta_row is not None and str(meta_row["meta_value"]).strip():
            active = str(meta_row["meta_value"]).strip()
            exists = conn.execute(
                "SELECT company_id FROM companies WHERE company_id = ?",
                (active,),
            ).fetchone()
            if exists is not None:
                return active
        return DEFAULT_COMPANY_ID

    def _sample_meta_key(self, company_id: str) -> str:
        if company_id == DEFAULT_COMPANY_ID:
            return "sample_mode"
        return f"sample_mode:{company_id}"

    def _set_sample_mode(
        self,
        conn: sqlite3.Connection,
        is_sample: bool,
        *,
        company_id: str = DEFAULT_COMPANY_ID,
    ) -> None:
        conn.execute(
            """
            INSERT INTO workspace_meta (meta_key, meta_value) VALUES (?, ?)
            ON CONFLICT(meta_key) DO UPDATE SET meta_value = excluded.meta_value
            """,
            (self._sample_meta_key(company_id), "1" if is_sample else "0"),
        )

    def _is_sample_mode(
        self,
        conn: sqlite3.Connection,
        *,
        company_id: str = DEFAULT_COMPANY_ID,
    ) -> bool:
        row = conn.execute(
            "SELECT meta_value FROM workspace_meta WHERE meta_key = ?",
            (self._sample_meta_key(company_id),),
        ).fetchone()
        if row is not None:
            return str(row["meta_value"]) == "1"
        lifecycle = conn.execute(
            """
            SELECT action FROM audit_events
            WHERE company_id = ?
              AND action IN ('workspace_seeded', 'workspace_reset', 'profile_updated')
            ORDER BY seq_order DESC LIMIT 1
            """,
            (company_id,),
        ).fetchone()
        if lifecycle is None:
            return False
        return str(lifecycle["action"]) == "workspace_seeded"

    def _insert_audit(
        self,
        conn: sqlite3.Connection,
        *,
        company_id: str = DEFAULT_COMPANY_ID,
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
                event_id, seq_order, company_id, entity_type, entity_id,
                action, actor, detail, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                _new_id("evt"),
                seq,
                company_id,
                entity_type,
                entity_id,
                action,
                actor,
                detail,
                ts,
            ),
        )

    def _row_to_company_record(
        self,
        row: sqlite3.Row,
        *,
        active_company_id: str,
    ) -> CompanyRecord:
        cid = str(row["company_id"])
        return CompanyRecord(
            company_id=cid,
            brand_name=str(row["brand_name"]),
            gstin=str(row["gstin"]),
            state_code=str(row["state_code"]),
            entity_type=EntityType(str(row["entity_type"])),
            prior_fy_turnover_inr=_q(Decimal(str(row["prior_fy_turnover_inr"]))),
            fy_start_month=int(row["fy_start_month"]),
            is_active=(cid == active_company_id),
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
        )

    def _read_company_fy_start(self, conn: sqlite3.Connection, company_id: str) -> int:
        row = conn.execute(
            "SELECT fy_start_month FROM companies WHERE company_id = ?",
            (company_id,),
        ).fetchone()
        return int(row["fy_start_month"]) if row is not None else 4

    def _read_brand_profile(
        self,
        conn: sqlite3.Connection,
        *,
        company_id: str = DEFAULT_COMPANY_ID,
    ) -> BrandProfile:
        comp_row = conn.execute(
            "SELECT * FROM companies WHERE company_id = ?",
            (company_id,),
        ).fetchone()
        if comp_row is not None:
            return BrandProfile(
                brand_id=str(comp_row["company_id"]),
                brand_name=str(comp_row["brand_name"]),
                brand_gstin=str(comp_row["gstin"]),
                brand_state=str(comp_row["state_code"]),
                entity_type=EntityType(str(comp_row["entity_type"])),
                prior_fy_turnover_inr=_q(Decimal(str(comp_row["prior_fy_turnover_inr"]))),
                updated_at=str(comp_row["updated_at"]),
            )
        row = conn.execute(
            "SELECT * FROM brand_profile WHERE brand_id = ?",
            (company_id,),
        ).fetchone()
        if row is None:
            return BrandProfile(brand_id=company_id)
        return BrandProfile(
            brand_id=str(row["brand_id"]),
            brand_name=str(row["brand_name"]),
            brand_gstin=str(row["brand_gstin"]),
            brand_state=str(row["brand_state"]),
            entity_type=EntityType(str(row["entity_type"])),
            prior_fy_turnover_inr=_q(Decimal(str(row["prior_fy_turnover_inr"]))),
            updated_at=str(row["updated_at"]),
        )

    def get_brand_profile(self, *, company_id: str | None = None) -> BrandProfile:
        with self._connect() as conn:
            cid = self._resolve_company_id(conn, company_id)
            return self._read_brand_profile(conn, company_id=cid)

    def get_active_company_id(self) -> str:
        with self._connect() as conn:
            return self._resolve_company_id(conn, None)

    def list_companies(self) -> list[CompanyRecord]:
        with self._connect() as conn:
            active_id = self._resolve_company_id(conn, None)
            rows = conn.execute(
                "SELECT * FROM companies ORDER BY CASE WHEN company_id = 'default' THEN 0 ELSE 1 END, created_at ASC"
            ).fetchall()
            return [
                self._row_to_company_record(row, active_company_id=active_id)
                for row in rows
            ]

    def get_company(self, company_id: str) -> CompanyRecord | None:
        cid = company_id.strip()
        if not cid:
            return None
        with self._connect() as conn:
            active_id = self._resolve_company_id(conn, None)
            row = conn.execute(
                "SELECT * FROM companies WHERE company_id = ?",
                (cid,),
            ).fetchone()
            if row is None:
                return None
            return self._row_to_company_record(row, active_company_id=active_id)

    def set_active_company_id(
        self,
        company_id: str,
        *,
        actor: str = "founder",
    ) -> CompanyRecord:
        cid = company_id.strip()
        if not cid:
            raise ValueError("Company ID cannot be blank.")
        now = _now_iso()
        with self._write_tx() as conn:
            row = conn.execute(
                "SELECT * FROM companies WHERE company_id = ?",
                (cid,),
            ).fetchone()
            if row is None:
                raise ValueError(f"Company '{cid}' was not found.")
            conn.execute(
                """
                INSERT INTO workspace_meta (meta_key, meta_value) VALUES ('active_company_id', ?)
                ON CONFLICT(meta_key) DO UPDATE SET meta_value = excluded.meta_value
                """,
                (cid,),
            )
            self._insert_audit(
                conn,
                company_id=cid,
                entity_type="company",
                entity_id=cid,
                action="company_activated",
                actor=actor,
                detail=f"Switched active workspace company to {row['brand_name']} ({cid}).",
                created_at=now,
            )
            return self._row_to_company_record(row, active_company_id=cid)

    def create_company(
        self,
        req: CompanyCreateRequest,
        *,
        actor: str = "founder",
    ) -> CompanyRecord:
        clean_name = req.brand_name.strip()
        if not clean_name:
            raise ValueError("Company brand name cannot be blank.")
        norm_state = normalize_state_code(req.state_code)
        if norm_state not in VALID_STATE_CODES:
            raise ValueError(f"State '{req.state_code}' is not a valid Indian GST state code.")
        norm_gstin = req.gstin.strip().upper()
        if norm_gstin:
            g_res = validate_gstin(norm_gstin)
            if not g_res.valid:
                raise ValueError(f"GSTIN '{norm_gstin}' is invalid: {g_res.error}")
            if g_res.state_code and g_res.state_code != norm_state:
                raise ValueError(
                    f"GSTIN state prefix '{g_res.state_code}' does not match state '{norm_state}'."
                )

        cid = req.company_id.strip() or _new_uuid_id("comp")
        now = _now_iso()
        with self._write_tx() as conn:
            existing = conn.execute(
                "SELECT company_id FROM companies WHERE company_id = ?",
                (cid,),
            ).fetchone()
            if existing is not None:
                raise ValueError(f"Company '{cid}' already exists.")

            conn.execute(
                """
                INSERT INTO companies (
                    company_id, brand_name, gstin, state_code, entity_type,
                    prior_fy_turnover_inr, fy_start_month, is_active, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
                """,
                (
                    cid,
                    clean_name,
                    norm_gstin,
                    norm_state,
                    req.entity_type.value,
                    str(_q(req.prior_fy_turnover_inr)),
                    int(req.fy_start_month),
                    now,
                    now,
                ),
            )
            conn.execute(
                """
                INSERT OR REPLACE INTO brand_profile (
                    brand_id, brand_name, brand_gstin, brand_state,
                    entity_type, prior_fy_turnover_inr, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    cid,
                    clean_name,
                    norm_gstin,
                    norm_state,
                    req.entity_type.value,
                    str(_q(req.prior_fy_turnover_inr)),
                    now,
                ),
            )
            if norm_gstin:
                conn.execute(
                    """
                    INSERT INTO company_gstins (
                        gstin_id, company_id, gstin, state_code, label, is_primary, created_at
                    ) VALUES (?, ?, ?, ?, 'Primary', 1, ?)
                    """,
                    (_new_uuid_id("gstin"), cid, norm_gstin, norm_state, now),
                )
            self._set_sample_mode(conn, False, company_id=cid)
            self._insert_audit(
                conn,
                company_id=cid,
                entity_type="company",
                entity_id=cid,
                action="company_created",
                actor=actor,
                detail=(
                    f"Created company {clean_name} ({norm_state}, GSTIN {norm_gstin or 'Unregistered'})."
                ),
                created_at=now,
            )
            active_id = self._resolve_company_id(conn, None)
            row = conn.execute(
                "SELECT * FROM companies WHERE company_id = ?",
                (cid,),
            ).fetchone()
            assert row is not None
            return self._row_to_company_record(row, active_company_id=active_id)

    def add_company_gstin(
        self,
        company_id: str,
        req: CompanyGSTINCreateRequest,
        *,
        actor: str = "founder",
    ) -> CompanyGSTINRecord:
        norm_gstin = req.gstin.strip().upper()
        g_res = validate_gstin(norm_gstin)
        if not g_res.valid:
            raise ValueError(f"GSTIN '{norm_gstin}' is invalid: {g_res.error}")

        inferred_state = g_res.state_code
        norm_state = normalize_state_code(req.state_code) if req.state_code.strip() else inferred_state
        if norm_state not in VALID_STATE_CODES:
            raise ValueError(f"State '{req.state_code}' is not a valid Indian state code.")
        if inferred_state and norm_state != inferred_state:
            raise ValueError(
                f"GSTIN state prefix '{inferred_state}' does not match state '{norm_state}'."
            )

        now = _now_iso()
        gid = _new_uuid_id("gstin")
        label = req.label.strip() or f"{norm_state} Branch"
        with self._write_tx() as conn:
            cid = self._resolve_company_id(conn, company_id)
            dup = conn.execute(
                "SELECT gstin_id FROM company_gstins WHERE company_id = ? AND gstin = ?",
                (cid, norm_gstin),
            ).fetchone()
            if dup is not None:
                raise ValueError(
                    f"GSTIN '{norm_gstin}' is already registered under company '{cid}'."
                )
            comp_row = conn.execute(
                "SELECT gstin, state_code FROM companies WHERE company_id = ?",
                (cid,),
            ).fetchone()
            original_gstin = (
                str(comp_row["gstin"]).strip().upper()
                if comp_row is not None and comp_row["gstin"]
                else ""
            )
            if original_gstin and original_gstin != norm_gstin:
                original_valid = validate_gstin(original_gstin).valid
                original_row = conn.execute(
                    "SELECT gstin_id FROM company_gstins WHERE company_id = ? AND gstin = ?",
                    (cid, original_gstin),
                ).fetchone()
                if original_valid and original_row is None:
                    original_state = (
                        str(comp_row["state_code"]).strip()
                        if comp_row is not None and comp_row["state_code"]
                        else ""
                    ) or (validate_gstin(original_gstin).state_code or norm_state)
                    conn.execute(
                        """
                        INSERT INTO company_gstins (
                            gstin_id, company_id, gstin, state_code, label, is_primary, created_at
                        ) VALUES (?, ?, ?, ?, 'Primary', ?, ?)
                        """,
                        (
                            _new_uuid_id("gstin"),
                            cid,
                            original_gstin,
                            original_state,
                            0 if req.is_primary else 1,
                            now,
                        ),
                    )
            if req.is_primary:
                conn.execute(
                    "UPDATE company_gstins SET is_primary = 0 WHERE company_id = ?",
                    (cid,),
                )
                conn.execute(
                    "UPDATE companies SET gstin = ?, state_code = ?, updated_at = ? WHERE company_id = ?",
                    (norm_gstin, norm_state, now, cid),
                )
                conn.execute(
                    "UPDATE brand_profile SET brand_gstin = ?, brand_state = ?, updated_at = ? WHERE brand_id = ?",
                    (norm_gstin, norm_state, now, cid),
                )
            conn.execute(
                """
                INSERT INTO company_gstins (
                    gstin_id, company_id, gstin, state_code, label, is_primary, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (gid, cid, norm_gstin, norm_state, label, 1 if req.is_primary else 0, now),
            )
            if req.is_primary:
                profile = self._read_brand_profile(conn, company_id=cid)
                drafts = self._reconcile_and_sync_bills(
                    conn, company_id=cid, profile=profile, now=now
                )
                self._refresh_latest_gstr2b_if_present(
                    conn, company_id=cid, profile=profile, drafts=drafts
                )
            self._insert_audit(
                conn,
                company_id=cid,
                entity_type="company_gstin",
                entity_id=gid,
                action="gstin_added",
                actor=actor,
                detail=f"Added GSTIN {norm_gstin} ({norm_state}, {label}) to company {cid}.",
                created_at=now,
            )
            return CompanyGSTINRecord(
                gstin_id=gid,
                company_id=cid,
                gstin=norm_gstin,
                state_code=norm_state,
                label=label,
                is_primary=req.is_primary,
                created_at=now,
            )

    def set_primary_company_gstin(
        self,
        company_id: str,
        gstin_id: str,
        *,
        actor: str = "founder",
    ) -> CompanyGSTINRecord:
        """Set an existing state GSTIN as primary and sync company/brand profile state."""
        now = _now_iso()
        with self._write_tx() as conn:
            cid = self._resolve_company_id(conn, company_id)
            row = conn.execute(
                "SELECT * FROM company_gstins WHERE company_id = ? AND gstin_id = ?",
                (cid, gstin_id),
            ).fetchone()
            if row is None:
                raise ValueError(f"GSTIN '{gstin_id}' was not found for company '{cid}'.")
            conn.execute(
                "UPDATE company_gstins SET is_primary = 0 WHERE company_id = ?",
                (cid,),
            )
            conn.execute(
                "UPDATE company_gstins SET is_primary = 1 WHERE company_id = ? AND gstin_id = ?",
                (cid, gstin_id),
            )
            conn.execute(
                "UPDATE companies SET gstin = ?, state_code = ?, updated_at = ? WHERE company_id = ?",
                (str(row["gstin"]), str(row["state_code"]), now, cid),
            )
            conn.execute(
                "UPDATE brand_profile SET brand_gstin = ?, brand_state = ?, updated_at = ? WHERE brand_id = ?",
                (str(row["gstin"]), str(row["state_code"]), now, cid),
            )
            profile = self._read_brand_profile(conn, company_id=cid)
            drafts = self._reconcile_and_sync_bills(
                conn, company_id=cid, profile=profile, now=now
            )
            self._refresh_latest_gstr2b_if_present(
                conn, company_id=cid, profile=profile, drafts=drafts
            )
            self._insert_audit(
                conn,
                company_id=cid,
                entity_type="company_gstin",
                entity_id=gstin_id,
                action="gstin_activated",
                actor=actor,
                detail=(
                    f"Set GSTIN {row['gstin']} ({row['state_code']}, {row['label']}) "
                    f"as primary for company {cid}."
                ),
                created_at=now,
            )
            return CompanyGSTINRecord(
                gstin_id=str(row["gstin_id"]),
                company_id=str(row["company_id"]),
                gstin=str(row["gstin"]),
                state_code=str(row["state_code"]),
                label=str(row["label"]),
                is_primary=True,
                created_at=str(row["created_at"]),
            )

    def list_company_gstins(self, company_id: str | None = None) -> list[CompanyGSTINRecord]:
        with self._connect() as conn:
            cid = self._resolve_company_id(conn, company_id)
            rows = conn.execute(
                """
                SELECT * FROM company_gstins
                WHERE company_id = ?
                ORDER BY is_primary DESC, created_at ASC
                """,
                (cid,),
            ).fetchall()
            return [
                CompanyGSTINRecord(
                    gstin_id=str(r["gstin_id"]),
                    company_id=str(r["company_id"]),
                    gstin=str(r["gstin"]),
                    state_code=str(r["state_code"]),
                    label=str(r["label"]),
                    is_primary=bool(r["is_primary"]),
                    created_at=str(r["created_at"]),
                )
                for r in rows
            ]

    def _list_return_periods_conn(
        self,
        conn: sqlite3.Connection,
        company_id: str,
    ) -> list[str]:
        rows = conn.execute(
            """
            SELECT return_period FROM purchase_bills
            WHERE company_id = ? AND return_period != ''
            UNION
            SELECT return_period FROM sales_recon_runs
            WHERE company_id = ? AND return_period != ''
            UNION
            SELECT return_period FROM gstr2b_recon_runs
            WHERE company_id = ? AND return_period != ''
            """,
            (company_id, company_id, company_id),
        ).fetchall()
        periods: list[str] = []
        for r in rows:
            val = str(r[0]).strip()
            if len(val) == 6 and val.isdigit():
                periods.append(val)
        periods.sort(key=lambda p: (int(p[2:]), int(p[:2])), reverse=True)
        return periods

    def list_return_periods(self, *, company_id: str | None = None) -> list[str]:
        with self._connect() as conn:
            cid = self._resolve_company_id(conn, company_id)
            return self._list_return_periods_conn(conn, cid)

    def get_latest_gstr2b_json(
        self,
        *,
        company_id: str | None = None,
        return_period: str | None = None,
    ) -> str | None:
        """Return the latest stored raw GSTR-2B JSON text if one was uploaded."""
        norm_period = normalize_return_period(return_period)
        with self._connect() as conn:
            cid = self._resolve_company_id(conn, company_id)
            if norm_period:
                row = conn.execute(
                    """
                    SELECT gstr2b_json FROM gstr2b_recon_runs
                    WHERE company_id = ? AND return_period = ?
                    ORDER BY rowid DESC LIMIT 1
                    """,
                    (cid, norm_period),
                ).fetchone()
            else:
                row = conn.execute(
                    """
                    SELECT gstr2b_json FROM gstr2b_recon_runs
                    WHERE company_id = ?
                    ORDER BY rowid DESC LIMIT 1
                    """,
                    (cid,),
                ).fetchone()
            return str(row["gstr2b_json"]) if row is not None else None

    def get_opening_credit_ledger(
        self,
        return_period: str,
        *,
        company_id: str | None = None,
    ) -> OpeningCreditLedgerRecord:
        """Return the saved opening Electronic Credit Ledger for a period (zeros if unset)."""
        period = normalize_return_period(return_period)
        if not period:
            raise ValueError("return_period must be MMYYYY (e.g. '122026').")
        with self._connect() as conn:
            cid = self._resolve_company_id(conn, company_id)
            row = conn.execute(
                """
                SELECT * FROM electronic_credit_ledger_opening
                WHERE company_id = ? AND return_period = ?
                """,
                (cid, period),
            ).fetchone()
            if row is None:
                return OpeningCreditLedgerRecord(
                    company_id=cid,
                    return_period=period,
                    opening_itc_igst=ZERO,
                    opening_itc_cgst=ZERO,
                    opening_itc_sgst=ZERO,
                    updated_at="",
                )
            return OpeningCreditLedgerRecord(
                company_id=cid,
                return_period=period,
                opening_itc_igst=_q(Decimal(str(row["opening_itc_igst"]))),
                opening_itc_cgst=_q(Decimal(str(row["opening_itc_cgst"]))),
                opening_itc_sgst=_q(Decimal(str(row["opening_itc_sgst"]))),
                updated_at=str(row["updated_at"] or ""),
            )

    def save_opening_credit_ledger(
        self,
        return_period: str,
        *,
        opening_itc_igst: Decimal,
        opening_itc_cgst: Decimal,
        opening_itc_sgst: Decimal,
        company_id: str | None = None,
        actor: str = "founder",
    ) -> OpeningCreditLedgerRecord:
        """Persist opening Electronic Credit Ledger balances with validation and audit trail."""
        period = normalize_return_period(return_period)
        if not period:
            raise ValueError("return_period must be MMYYYY (e.g. '122026').")
        for label, val in (
            ("opening_itc_igst", opening_itc_igst),
            ("opening_itc_cgst", opening_itc_cgst),
            ("opening_itc_sgst", opening_itc_sgst),
        ):
            if not isinstance(val, Decimal) or not val.is_finite() or val < ZERO:
                raise ValueError(f"{label} must be a non-negative finite Decimal.")
        igst = _q(opening_itc_igst)
        cgst = _q(opening_itc_cgst)
        sgst = _q(opening_itc_sgst)
        now = _now_iso()
        with self._write_tx() as conn:
            cid = self._resolve_company_id(conn, company_id)
            conn.execute(
                """
                INSERT INTO electronic_credit_ledger_opening (
                    company_id, return_period, opening_itc_igst,
                    opening_itc_cgst, opening_itc_sgst, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(company_id, return_period) DO UPDATE SET
                    opening_itc_igst = excluded.opening_itc_igst,
                    opening_itc_cgst = excluded.opening_itc_cgst,
                    opening_itc_sgst = excluded.opening_itc_sgst,
                    updated_at = excluded.updated_at
                """,
                (cid, period, str(igst), str(cgst), str(sgst), now),
            )
            self._insert_audit(
                conn,
                company_id=cid,
                entity_type="opening_credit_ledger",
                entity_id=f"{cid}:{period}",
                action="opening_credit_ledger_saved",
                actor=actor,
                detail=(
                    f"Saved opening Electronic Credit Ledger for {period}: IGST Rs {igst}, "
                    f"CGST Rs {cgst}, SGST Rs {sgst}."
                ),
                created_at=now,
            )
        return OpeningCreditLedgerRecord(
            company_id=cid,
            return_period=period,
            opening_itc_igst=igst,
            opening_itc_cgst=cgst,
            opening_itc_sgst=sgst,
            updated_at=now,
        )

    def record_tds_entry(
        self,
        req: TDSRegisterCreateRequest,
        *,
        actor: str = "founder",
    ) -> tuple[TDSRegisterEntryRecord, TDSCheckResult]:
        """Atomically record a TDS register entry and update exact Decimal vendor FY totals."""
        now = _now_iso()
        with self._write_tx() as conn:
            cid = self._resolve_company_id(conn, req.company_id)
            comp_row = conn.execute(
                "SELECT entity_type, prior_fy_turnover_inr FROM companies WHERE company_id = ?",
                (cid,),
            ).fetchone()
            entity_type = req.entity_type
            if entity_type is None:
                entity_type = (
                    EntityType(str(comp_row["entity_type"]))
                    if comp_row is not None
                    else EntityType.PRIVATE_LIMITED
                )
            prior_turnover = req.prior_fy_turnover_inr
            if prior_turnover is None:
                prior_turnover = (
                    _q(Decimal(str(comp_row["prior_fy_turnover_inr"])))
                    if comp_row is not None
                    else ZERO
                )

            pan_clean = (req.vendor_pan or "").strip().upper()
            if pan_clean and not validate_pan(pan_clean):
                raise ValueError("Invalid 10-character PAN format.")

            fy = indian_fy_for_date(req.invoice_date)
            period = date_to_return_period(req.invoice_date)
            quarter = indian_quarter_for_date(req.invoice_date)
            bucket = threshold_bucket_for_section(req.section)
            vendor_gstin = (req.vendor_gstin or "").strip().upper()
            if req.vendor_pan_available:
                vendor_key, resolved_pan = derive_vendor_key(
                    req.vendor_name, pan_clean, vendor_gstin
                )
            else:
                vendor_key, resolved_pan = derive_vendor_key(req.vendor_name, "", "")
            invoice_no_clean = req.invoice_no.strip()

            if invoice_no_clean:
                dup = conn.execute(
                    """
                    SELECT entry_id FROM tds_register_entries
                    WHERE company_id = ?
                      AND vendor_key = ?
                      AND UPPER(TRIM(invoice_no)) = UPPER(?)
                      AND financial_year = ?
                      AND section_enum = ?
                    """,
                    (cid, vendor_key, invoice_no_clean, fy, req.section.value),
                ).fetchone()
                if dup is not None:
                    raise ValueError(
                        f"Duplicate TDS register entry for vendor invoice "
                        f"'{invoice_no_clean}' ({req.section.value}) in FY {fy}."
                    )

            tot_row = conn.execute(
                """
                SELECT * FROM tds_vendor_fy_totals
                WHERE company_id = ? AND financial_year = ?
                  AND vendor_key = ? AND threshold_bucket = ?
                """,
                (cid, fy, vendor_key, bucket),
            ).fetchone()
            prior_fy_spend = (
                _q(Decimal(str(tot_row["cumulative_taxable_inr"])))
                if tot_row is not None
                else ZERO
            )
            prior_fy_tds = (
                _q(Decimal(str(tot_row["cumulative_tds_deducted_inr"])))
                if tot_row is not None
                else ZERO
            )
            prior_count = int(tot_row["entry_count"]) if tot_row is not None else 0
            prior_last_invoice = (
                str(tot_row["last_invoice_date"] or "") if tot_row is not None else ""
            )

            month_rows = conn.execute(
                """
                SELECT invoice_taxable_inr, gross_invoice_inr, total_tds_payable_inr,
                       section_enum
                FROM tds_register_entries
                WHERE company_id = ? AND return_period = ?
                  AND vendor_key = ? AND threshold_bucket = ?
                """,
                (cid, period, vendor_key, bucket),
            ).fetchall()
            prior_month_spend = ZERO
            prior_month_tds = ZERO
            for mrow in month_rows:
                if str(mrow["section_enum"]) == TDSSection.SEC_195.value:
                    prior_month_spend += Decimal(str(mrow["gross_invoice_inr"]))
                else:
                    prior_month_spend += Decimal(str(mrow["invoice_taxable_inr"]))
                prior_month_tds += Decimal(str(mrow["total_tds_payable_inr"]))
            prior_month_spend = _q(prior_month_spend)
            prior_month_tds = _q(prior_month_tds)

            prior_194i_plant_spend = ZERO
            prior_194i_land_spend = ZERO
            if req.section in {TDSSection.SEC_194I_PLANT, TDSSection.SEC_194I_LAND}:
                if req.invoice_date >= date(2025, 4, 1):
                    for mrow in month_rows:
                        sec_val = str(mrow["section_enum"])
                        if sec_val == TDSSection.SEC_194I_PLANT.value:
                            prior_194i_plant_spend += Decimal(
                                str(mrow["invoice_taxable_inr"])
                            )
                        elif sec_val == TDSSection.SEC_194I_LAND.value:
                            prior_194i_land_spend += Decimal(
                                str(mrow["invoice_taxable_inr"])
                            )
                else:
                    fy_194i_rows = conn.execute(
                        """
                        SELECT invoice_taxable_inr, section_enum
                        FROM tds_register_entries
                        WHERE company_id = ? AND financial_year = ?
                          AND vendor_key = ? AND threshold_bucket = ?
                        """,
                        (cid, fy, vendor_key, bucket),
                    ).fetchall()
                    for frow in fy_194i_rows:
                        sec_val = str(frow["section_enum"])
                        if sec_val == TDSSection.SEC_194I_PLANT.value:
                            prior_194i_plant_spend += Decimal(
                                str(frow["invoice_taxable_inr"])
                            )
                        elif sec_val == TDSSection.SEC_194I_LAND.value:
                            prior_194i_land_spend += Decimal(
                                str(frow["invoice_taxable_inr"])
                            )
                prior_194i_plant_spend = _q(prior_194i_plant_spend)
                prior_194i_land_spend = _q(prior_194i_land_spend)

            vendor_kind = req.vendor_kind
            if vendor_kind is None:
                vendor_kind = (
                    MetaTDSVendorKind.FOREIGN_SAAS
                    if req.section == TDSSection.SEC_195
                    else MetaTDSVendorKind.DOMESTIC_AGENCY
                )

            calc_req = TDSCheckRequest(
                entity_type=entity_type,
                prior_fy_turnover_inr=prior_turnover,
                vendor_kind=vendor_kind,
                vendor_name=req.vendor_name,
                vendor_pan_available=req.vendor_pan_available,
                invoice_taxable_inr=req.invoice_taxable_inr,
                fy_cumulative_spend_inr=prior_fy_spend,
                prior_tds_deducted_inr=prior_fy_tds,
                invoice_date=req.invoice_date,
                usd_amount=req.usd_amount,
                fx_rate=req.fx_rate,
                payee_is_individual=(req.deductee_type == TDSDeducteeType.INDIVIDUAL_HUF),
                section=req.section,
                deductee_type=req.deductee_type,
                vendor_pan=pan_clean,
                vendor_gstin=vendor_gstin,
                invoice_no=invoice_no_clean,
                month_cumulative_spend_inr=prior_month_spend,
                prior_month_tds_deducted_inr=prior_month_tds,
                prior_194i_plant_spend_inr=prior_194i_plant_spend,
                prior_194i_land_spend_inr=prior_194i_land_spend,
                gst_rate=req.gst_rate,
                sec_195_treaty_rate=req.sec_195_treaty_rate,
                dtaa_country=req.dtaa_country,
                has_trc_and_form10f=req.has_trc_and_form10f,
                apply_gst_rcm=req.apply_gst_rcm,
            )
            result = calculate_tds(calc_req)
            if result.safe_end_state == SafeEndState.HARD_INTEGRITY_BLOCK:
                raise ValueError(result.plain_english_summary or "Invalid TDS entry.")

            if req.section == TDSSection.SEC_195:
                base_taxable_used = _q(result.gross_invoice_inr)
            else:
                base_taxable_used = _q(req.invoice_taxable_inr)
            invoice_taxable_q = base_taxable_used
            new_cum_taxable = _q(prior_fy_spend + base_taxable_used)
            new_cum_tds = _q(prior_fy_tds + result.total_tds_payable)
            new_entry_count = prior_count + 1
            inv_iso = req.invoice_date.isoformat()
            new_last_invoice = (
                inv_iso if not prior_last_invoice or inv_iso >= prior_last_invoice else prior_last_invoice
            )

            entry_id = f"tds-{uuid.uuid4().hex[:12]}"
            deposit_due_str = (
                result.tds_deposit_due_date.isoformat()
                if result.tds_deposit_due_date is not None
                else ""
            )
            form_due_str = (
                result.form_26q_due_date.isoformat()
                if result.form_26q_due_date is not None
                else ""
            )
            conn.execute(
                """
                INSERT INTO tds_register_entries (
                    entry_id, company_id, financial_year, return_period, quarter,
                    invoice_date, invoice_no, vendor_key, vendor_name, vendor_pan,
                    vendor_gstin, deductee_type, section_enum, section_code,
                    threshold_bucket, challan_281_code, challan_281_major_head,
                    tds_return_form, invoice_taxable_inr, gst_amount_inr,
                    gross_invoice_inr, prior_fy_spend_inr, new_fy_cumulative_spend_inr,
                    tds_applicable, tds_rate, tds_amount_inr, catchup_tds_inr,
                    total_tds_payable_inr, net_payable_to_vendor_inr, rcm_igst_inr,
                    sec_206aa_applied, sec_195_dtaa_review_required,
                    tds_deposit_due_date, form_26q_due_date, safe_end_state,
                    result_json, created_at
                ) VALUES (
                    ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                    ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
                )
                """,
                (
                    entry_id,
                    cid,
                    fy,
                    period,
                    quarter,
                    inv_iso,
                    invoice_no_clean,
                    vendor_key,
                    req.vendor_name,
                    resolved_pan,
                    vendor_gstin,
                    req.deductee_type.value,
                    req.section.value,
                    result.section_code,
                    bucket,
                    result.challan_281_section_code,
                    result.challan_281_major_head,
                    result.tds_return_form,
                    str(invoice_taxable_q),
                    str(result.gst_forward_charge_18),
                    str(result.gross_invoice_inr),
                    str(prior_fy_spend),
                    str(result.new_fy_cumulative_spend_inr),
                    1 if result.tds_applicable else 0,
                    str(result.tds_rate),
                    str(result.tds_amount),
                    str(result.prior_spend_catchup_tds),
                    str(result.total_tds_payable),
                    str(result.net_payable_to_vendor),
                    str(result.rcm_igst_18),
                    1 if result.sec_206aa_applied else 0,
                    1 if result.sec_195_dtaa_review_required else 0,
                    deposit_due_str,
                    form_due_str,
                    result.safe_end_state.value,
                    result.model_dump_json(),
                    now,
                ),
            )
            conn.execute(
                """
                INSERT INTO tds_vendor_fy_totals (
                    company_id, financial_year, vendor_key, threshold_bucket,
                    vendor_name, vendor_pan, cumulative_taxable_inr,
                    cumulative_tds_deducted_inr, entry_count, last_invoice_date, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(company_id, financial_year, vendor_key, threshold_bucket)
                DO UPDATE SET
                    vendor_name = excluded.vendor_name,
                    vendor_pan = excluded.vendor_pan,
                    cumulative_taxable_inr = excluded.cumulative_taxable_inr,
                    cumulative_tds_deducted_inr = excluded.cumulative_tds_deducted_inr,
                    entry_count = excluded.entry_count,
                    last_invoice_date = excluded.last_invoice_date,
                    updated_at = excluded.updated_at
                """,
                (
                    cid,
                    fy,
                    vendor_key,
                    bucket,
                    req.vendor_name,
                    resolved_pan,
                    str(new_cum_taxable),
                    str(new_cum_tds),
                    new_entry_count,
                    new_last_invoice,
                    now,
                ),
            )
            self._insert_audit(
                conn,
                company_id=cid,
                entity_type="tds_register",
                entity_id=entry_id,
                action="tds_entry_recorded",
                actor=actor,
                detail=(
                    f"Recorded TDS {result.section_code} entry for {req.vendor_name} "
                    f"(Invoice {invoice_no_clean or '-'}): TDS Rs {result.total_tds_payable}, "
                    f"state {result.safe_end_state.value}."
                ),
                created_at=now,
            )
            record = TDSRegisterEntryRecord(
                entry_id=entry_id,
                company_id=cid,
                financial_year=fy,
                return_period=period,
                quarter=quarter,
                invoice_date=req.invoice_date,
                invoice_no=invoice_no_clean,
                vendor_key=vendor_key,
                vendor_name=req.vendor_name,
                vendor_pan=resolved_pan,
                vendor_gstin=vendor_gstin,
                deductee_type=req.deductee_type,
                section_enum=req.section,
                section_code=result.section_code,
                threshold_bucket=bucket,
                challan_281_code=result.challan_281_section_code,
                challan_281_major_head=result.challan_281_major_head,
                tds_return_form=result.tds_return_form,
                invoice_taxable_inr=invoice_taxable_q,
                gst_amount_inr=result.gst_forward_charge_18,
                gross_invoice_inr=result.gross_invoice_inr,
                prior_fy_spend_inr=prior_fy_spend,
                new_fy_cumulative_spend_inr=result.new_fy_cumulative_spend_inr,
                tds_applicable=result.tds_applicable,
                tds_rate=result.tds_rate,
                tds_amount_inr=result.tds_amount,
                catchup_tds_inr=result.prior_spend_catchup_tds,
                total_tds_payable_inr=result.total_tds_payable,
                net_payable_to_vendor_inr=result.net_payable_to_vendor,
                rcm_igst_inr=result.rcm_igst_18,
                sec_206aa_applied=result.sec_206aa_applied,
                sec_195_dtaa_review_required=result.sec_195_dtaa_review_required,
                tds_deposit_due_date=result.tds_deposit_due_date,
                form_26q_due_date=result.form_26q_due_date,
                safe_end_state=result.safe_end_state,
                warnings=result.warnings,
                plain_english_summary=result.plain_english_summary,
                created_at=now,
            )
            return record, result

    def list_tds_entries(
        self,
        *,
        company_id: str | None = None,
        financial_year: str = "",
        quarter: str = "",
        section_code: str = "",
        return_period: str = "",
    ) -> list[TDSRegisterEntryRecord]:
        """List TDS register entries for a company with optional filters."""
        fy_norm = normalize_indian_fy(financial_year)
        quarter_norm = normalize_tds_quarter(quarter)
        section_norm = normalize_tds_section_code(section_code)
        with self._connect() as conn:
            cid = self._resolve_company_id(conn, company_id)
            clauses = ["company_id = ?"]
            params: list[Any] = [cid]
            if fy_norm:
                clauses.append("financial_year = ?")
                params.append(fy_norm)
            if quarter_norm:
                clauses.append("quarter = ?")
                params.append(quarter_norm)
            if section_norm:
                clauses.append("section_code = ?")
                params.append(section_norm)
            if return_period.strip():
                clauses.append("return_period = ?")
                params.append(normalize_return_period(return_period))
            sql = (
                "SELECT * FROM tds_register_entries WHERE "
                + " AND ".join(clauses)
                + " ORDER BY invoice_date ASC, created_at ASC, entry_id ASC"
            )
            rows = conn.execute(sql, tuple(params)).fetchall()
            return [_row_to_tds_entry_record(row) for row in rows]

    def _row_to_tds_vendor_total(self, row: sqlite3.Row) -> TDSVendorFYSummary:
        return TDSVendorFYSummary(
            company_id=str(row["company_id"]),
            financial_year=str(row["financial_year"]),
            vendor_key=str(row["vendor_key"]),
            threshold_bucket=str(row["threshold_bucket"]),
            vendor_name=str(row["vendor_name"]),
            vendor_pan=str(row["vendor_pan"] or ""),
            cumulative_taxable_inr=_q(Decimal(str(row["cumulative_taxable_inr"]))),
            cumulative_tds_deducted_inr=_q(
                Decimal(str(row["cumulative_tds_deducted_inr"]))
            ),
            entry_count=int(row["entry_count"]),
            last_invoice_date=str(row["last_invoice_date"] or ""),
            updated_at=str(row["updated_at"] or ""),
        )

    def list_tds_vendor_fy_totals(
        self,
        *,
        company_id: str | None = None,
        financial_year: str = "",
    ) -> list[TDSVendorFYSummary]:
        """List exact Decimal vendor FY cumulative totals for a company."""
        fy_norm = normalize_indian_fy(financial_year)
        with self._connect() as conn:
            cid = self._resolve_company_id(conn, company_id)
            if fy_norm:
                rows = conn.execute(
                    """
                    SELECT * FROM tds_vendor_fy_totals
                    WHERE company_id = ? AND financial_year = ?
                    ORDER BY financial_year ASC, vendor_name ASC,
                             vendor_key ASC, threshold_bucket ASC
                    """,
                    (cid, fy_norm),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM tds_vendor_fy_totals
                    WHERE company_id = ?
                    ORDER BY financial_year ASC, vendor_name ASC,
                             vendor_key ASC, threshold_bucket ASC
                    """,
                    (cid,),
                ).fetchall()
            return [self._row_to_tds_vendor_total(row) for row in rows]

    def get_tds_vendor_fy_total(
        self,
        *,
        vendor_name: str,
        section: TDSSection,
        financial_year: str,
        vendor_pan: str = "",
        vendor_gstin: str = "",
        company_id: str | None = None,
    ) -> TDSVendorFYSummary | None:
        """Return one vendor FY total bucket for the given section, or None."""
        vendor_key, _ = derive_vendor_key(
            vendor_name,
            (vendor_pan or "").strip().upper(),
            (vendor_gstin or "").strip().upper(),
        )
        bucket = threshold_bucket_for_section(section)
        with self._connect() as conn:
            cid = self._resolve_company_id(conn, company_id)
            row = conn.execute(
                """
                SELECT * FROM tds_vendor_fy_totals
                WHERE company_id = ? AND financial_year = ?
                  AND vendor_key = ? AND threshold_bucket = ?
                """,
                (cid, financial_year.strip(), vendor_key, bucket),
            ).fetchone()
            if row is None and not (vendor_pan or "").strip() and not (vendor_gstin or "").strip():
                fallback_rows = conn.execute(
                    """
                    SELECT * FROM tds_vendor_fy_totals
                    WHERE company_id = ? AND financial_year = ?
                      AND vendor_name = ? AND threshold_bucket = ?
                    """,
                    (cid, financial_year.strip(), vendor_name, bucket),
                ).fetchall()
                if len(fallback_rows) == 1:
                    row = fallback_rows[0]
            if row is None:
                return None
            return self._row_to_tds_vendor_total(row)

    def delete_tds_entry(
        self,
        entry_id: str,
        *,
        company_id: str | None = None,
        actor: str = "founder",
    ) -> bool:
        """Delete a TDS entry and recompute vendor FY totals in exact Python Decimal."""
        now = _now_iso()
        with self._write_tx() as conn:
            cid = self._resolve_company_id(conn, company_id)
            row = conn.execute(
                """
                SELECT * FROM tds_register_entries
                WHERE entry_id = ? AND company_id = ?
                """,
                (entry_id, cid),
            ).fetchone()
            if row is None:
                return False
            fy = str(row["financial_year"])
            vendor_key = str(row["vendor_key"])
            bucket = str(row["threshold_bucket"])
            vendor_name = str(row["vendor_name"])
            conn.execute(
                "DELETE FROM tds_register_entries WHERE entry_id = ? AND company_id = ?",
                (entry_id, cid),
            )
            remaining = conn.execute(
                """
                SELECT invoice_taxable_inr, gross_invoice_inr, total_tds_payable_inr,
                       section_enum, invoice_date, vendor_name, vendor_pan, created_at
                FROM tds_register_entries
                WHERE company_id = ? AND financial_year = ?
                  AND vendor_key = ? AND threshold_bucket = ?
                ORDER BY invoice_date DESC, created_at DESC, entry_id DESC
                """,
                (cid, fy, vendor_key, bucket),
            ).fetchall()
            if not remaining:
                conn.execute(
                    """
                    DELETE FROM tds_vendor_fy_totals
                    WHERE company_id = ? AND financial_year = ?
                      AND vendor_key = ? AND threshold_bucket = ?
                    """,
                    (cid, fy, vendor_key, bucket),
                )
            else:
                cum_taxable = ZERO
                cum_tds = ZERO
                last_invoice = ""
                latest_row = remaining[0]
                latest_vendor_name = str(latest_row["vendor_name"] or vendor_name)
                latest_vendor_pan = str(latest_row["vendor_pan"] or "")
                for rrow in remaining:
                    if str(rrow["section_enum"]) == TDSSection.SEC_195.value:
                        cum_taxable += Decimal(str(rrow["gross_invoice_inr"]))
                    else:
                        cum_taxable += Decimal(str(rrow["invoice_taxable_inr"]))
                    cum_tds += Decimal(str(rrow["total_tds_payable_inr"]))
                    inv_date_s = str(rrow["invoice_date"])
                    if inv_date_s > last_invoice:
                        last_invoice = inv_date_s
                conn.execute(
                    """
                    INSERT INTO tds_vendor_fy_totals (
                        company_id, financial_year, vendor_key, threshold_bucket,
                        vendor_name, vendor_pan, cumulative_taxable_inr,
                        cumulative_tds_deducted_inr, entry_count, last_invoice_date, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(company_id, financial_year, vendor_key, threshold_bucket)
                    DO UPDATE SET
                        vendor_name = excluded.vendor_name,
                        vendor_pan = excluded.vendor_pan,
                        cumulative_taxable_inr = excluded.cumulative_taxable_inr,
                        cumulative_tds_deducted_inr = excluded.cumulative_tds_deducted_inr,
                        entry_count = excluded.entry_count,
                        last_invoice_date = excluded.last_invoice_date,
                        updated_at = excluded.updated_at
                    """,
                    (
                        cid,
                        fy,
                        vendor_key,
                        bucket,
                        latest_vendor_name,
                        latest_vendor_pan,
                        str(_q(cum_taxable)),
                        str(_q(cum_tds)),
                        len(remaining),
                        last_invoice,
                        now,
                    ),
                )
            self._insert_audit(
                conn,
                company_id=cid,
                entity_type="tds_register",
                entity_id=entry_id,
                action="tds_entry_deleted",
                actor=actor,
                detail=f"Deleted TDS register entry {entry_id} for {vendor_name}.",
                created_at=now,
            )
            return True

    def get_latest_sales_summary(
        self,
        *,
        return_period: str,
        company_id: str | None = None,
    ) -> tuple[SalesReconSummary, date, str] | None:
        """Return (summary, recon_date, run_id) for the latest sales run in a period."""
        period = normalize_return_period(return_period)
        if not period:
            raise ValueError("return_period must be MMYYYY (e.g. '122026').")
        with self._connect() as conn:
            cid = self._resolve_company_id(conn, company_id)
            row = conn.execute(
                """
                SELECT run_id, recon_date, summary_json
                FROM sales_recon_runs
                WHERE company_id = ? AND return_period = ?
                ORDER BY rowid DESC LIMIT 1
                """,
                (cid, period),
            ).fetchone()
            if row is None:
                return None
            summary = SalesReconSummary.model_validate_json(str(row["summary_json"]))
            recon_dt = date.fromisoformat(str(row["recon_date"]))
            return summary, recon_dt, str(row["run_id"])

    def get_latest_gstr2b_run(
        self,
        *,
        return_period: str,
        company_id: str | None = None,
    ) -> tuple[GSTR2BReconResult, str, str] | None:
        """Return (recon, raw_gstr2b_json, run_id) for the latest GSTR-2B run in a period."""
        period = normalize_return_period(return_period)
        if not period:
            raise ValueError("return_period must be MMYYYY (e.g. '122026').")
        with self._connect() as conn:
            cid = self._resolve_company_id(conn, company_id)
            row = conn.execute(
                """
                SELECT run_id, gstr2b_json, recon_json
                FROM gstr2b_recon_runs
                WHERE company_id = ? AND return_period = ?
                ORDER BY rowid DESC LIMIT 1
                """,
                (cid, period),
            ).fetchone()
            if row is None:
                return None
            recon = GSTR2BReconResult.model_validate_json(str(row["recon_json"]))
            return recon, str(row["gstr2b_json"]), str(row["run_id"])

    def get_period_stored_bills(
        self,
        *,
        return_period: str,
        company_id: str | None = None,
    ) -> list[StoredPurchaseBill]:
        """Return persisted purchase bills for a company and MMYYYY return period."""
        period = normalize_return_period(return_period)
        if not period:
            raise ValueError("return_period must be MMYYYY (e.g. '122026').")
        with self._connect() as conn:
            cid = self._resolve_company_id(conn, company_id)
            rows = conn.execute(
                """
                SELECT bill_id, draft_json, result_json, updated_at,
                       company_id, return_period, invoice_fy
                FROM purchase_bills
                WHERE company_id = ? AND return_period = ?
                ORDER BY sort_order ASC
                """,
                (cid, period),
            ).fetchall()
            doc_ids = {
                str(r["bill_id"])
                for r in conn.execute(
                    "SELECT bill_id FROM bill_documents WHERE company_id = ?",
                    (cid,),
                ).fetchall()
            }
        stored: list[StoredPurchaseBill] = []
        for row in rows:
            raw_result = str(row["result_json"] or "").strip()
            if not raw_result or raw_result == "{}":
                continue
            draft = PurchaseBillDraft.model_validate_json(str(row["draft_json"]))
            result = PurchaseBillResult.model_validate_json(raw_result)
            bill_id = str(row["bill_id"])
            stored.append(
                StoredPurchaseBill(
                    bill_id=bill_id,
                    draft=draft,
                    result=result,
                    has_document=bill_id in doc_ids,
                    updated_at=str(row["updated_at"] or ""),
                    company_id=str(row["company_id"]),
                    return_period=str(row["return_period"]),
                    invoice_fy=str(row["invoice_fy"]),
                )
            )
        return stored

    def record_audit_event(
        self,
        *,
        entity_type: str,
        entity_id: str,
        action: str,
        actor: str = "founder",
        detail: str,
        company_id: str | None = None,
    ) -> None:
        """Append a standalone deterministic audit trail event to SQLite."""
        with self._write_tx() as conn:
            cid = self._resolve_company_id(conn, company_id)
            self._insert_audit(
                conn,
                company_id=cid,
                entity_type=entity_type,
                entity_id=entity_id,
                action=action,
                actor=actor,
                detail=detail,
            )

    def upsert_sku_hsn_override(
        self,
        req: SKUHsnOverrideUpsertRequest,
        *,
        actor: str = "founder",
    ) -> SKUHsnOverrideRecord:
        """Create or update a per-company SKU-to-HSN override with audit trail."""
        sku_clean = req.sku.strip()
        if not sku_clean:
            raise ValueError("SKU cannot be blank.")
        hsn_clean = req.hsn_code.strip()
        if not (hsn_clean.isascii() and hsn_clean.isdigit() and len(hsn_clean) in {4, 6, 8}):
            raise ValueError("HSN code must be 4, 6, or 8 ASCII digits.")
        if (
            req.effective_from is not None
            and req.effective_to is not None
            and req.effective_from > req.effective_to
        ):
            raise ValueError("effective_from cannot be later than effective_to.")

        rate_str = ""
        if req.custom_gst_rate is not None:
            rate = req.custom_gst_rate
            if not rate.is_finite() or rate < Decimal("0.00") or rate > Decimal("1.00"):
                raise ValueError("Custom GST rate must be finite and between 0.00 and 1.00.")
            rate_q4 = rate.quantize(RATE_PRECISION, rounding=ROUND_HALF_UP)
            if rate_q4 == _q(rate_q4):
                rate_str = str(_q(rate_q4))
            else:
                rate_str = format(rate_q4.normalize(), "f")

        sku_norm = sku_clean.upper()
        eff_from_str = req.effective_from.isoformat() if req.effective_from else ""
        eff_to_str = req.effective_to.isoformat() if req.effective_to else ""
        description = req.description.strip()
        uqc = req.uqc.strip()
        notes = req.notes.strip()
        now = _now_iso()

        with self._write_tx() as conn:
            cid = self._resolve_company_id(conn, req.company_id)
            existing = conn.execute(
                """
                SELECT override_id, created_at FROM sku_hsn_overrides
                WHERE company_id = ? AND sku_norm = ?
                """,
                (cid, sku_norm),
            ).fetchone()
            if existing is not None:
                override_id = str(existing["override_id"])
                created_at = str(existing["created_at"]) or now
                conn.execute(
                    """
                    UPDATE sku_hsn_overrides
                    SET sku = ?, hsn_code = ?, description = ?, uqc = ?,
                        custom_gst_rate = ?, effective_from = ?, effective_to = ?,
                        notes = ?, updated_by = ?, updated_at = ?
                    WHERE override_id = ?
                    """,
                    (
                        sku_clean,
                        hsn_clean,
                        description,
                        uqc,
                        rate_str,
                        eff_from_str,
                        eff_to_str,
                        notes,
                        actor,
                        now,
                        override_id,
                    ),
                )
            else:
                override_id = _new_id("skuovr")
                created_at = now
                conn.execute(
                    """
                    INSERT INTO sku_hsn_overrides (
                        override_id, company_id, sku, sku_norm, hsn_code,
                        description, uqc, custom_gst_rate, effective_from,
                        effective_to, notes, updated_by, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        override_id,
                        cid,
                        sku_clean,
                        sku_norm,
                        hsn_clean,
                        description,
                        uqc,
                        rate_str,
                        eff_from_str,
                        eff_to_str,
                        notes,
                        actor,
                        created_at,
                        now,
                    ),
                )
            self._insert_audit(
                conn,
                company_id=cid,
                entity_type="sku_hsn_override",
                entity_id=override_id,
                action="sku_hsn_override_saved",
                actor=actor,
                detail=f"Saved SKU-HSN override for '{sku_clean}' -> {hsn_clean}.",
                created_at=now,
            )
            row = conn.execute(
                "SELECT * FROM sku_hsn_overrides WHERE override_id = ?",
                (override_id,),
            ).fetchone()
            if row is None:
                raise RuntimeError("Failed to read saved SKU-HSN override.")
            return _row_to_sku_override(row)

    def list_sku_hsn_overrides(
        self,
        *,
        company_id: str | None = None,
        query: str = "",
    ) -> list[SKUHsnOverrideRecord]:
        with self._connect() as conn:
            cid = self._resolve_company_id(conn, company_id)
            rows = conn.execute(
                """
                SELECT * FROM sku_hsn_overrides
                WHERE company_id = ?
                ORDER BY sku_norm ASC
                """,
                (cid,),
            ).fetchall()
        records = [_row_to_sku_override(row) for row in rows]
        q = query.strip().lower()
        if not q:
            return records
        return [
            rec
            for rec in records
            if q in rec.sku.lower()
            or q in rec.hsn_code.lower()
            or q in rec.description.lower()
        ]

    def get_sku_hsn_override(
        self,
        sku: str,
        *,
        company_id: str | None = None,
    ) -> SKUHsnOverrideRecord | None:
        sku_norm = sku.strip().upper()
        if not sku_norm:
            return None
        with self._connect() as conn:
            cid = self._resolve_company_id(conn, company_id)
            row = conn.execute(
                """
                SELECT * FROM sku_hsn_overrides
                WHERE company_id = ? AND sku_norm = ?
                """,
                (cid, sku_norm),
            ).fetchone()
            return _row_to_sku_override(row) if row is not None else None

    def get_sku_hsn_override_map(
        self,
        *,
        company_id: str | None = None,
    ) -> dict[str, SKUHsnOverrideRecord]:
        with self._connect() as conn:
            cid = self._resolve_company_id(conn, company_id)
            rows = conn.execute(
                """
                SELECT * FROM sku_hsn_overrides
                WHERE company_id = ?
                ORDER BY sku_norm ASC
                """,
                (cid,),
            ).fetchall()
            return {str(row["sku_norm"]): _row_to_sku_override(row) for row in rows}

    def _allocate_cn_rows(
        self,
        conn: sqlite3.Connection,
        company_id: str,
        financial_year: str,
        count: int,
        prefix: str,
    ) -> list[str]:
        canonical_fy, fy_tag = _normalize_cn_financial_year(financial_year)
        clean_prefix = _sanitize_cn_prefix(prefix, fy_tag)
        row = conn.execute(
            """
            SELECT last_seq FROM credit_note_sequences
            WHERE company_id = ? AND financial_year = ? AND prefix = ?
            """,
            (company_id, canonical_fy, clean_prefix),
        ).fetchone()
        last_seq = int(row["last_seq"]) if row is not None else 0
        numbers = [
            _format_cn_number(clean_prefix, fy_tag, last_seq + offset)
            for offset in range(1, count + 1)
        ]
        new_last = last_seq + count
        now = _now_iso()
        if row is None:
            conn.execute(
                """
                INSERT INTO credit_note_sequences (
                    company_id, financial_year, prefix, last_seq, updated_at
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (company_id, canonical_fy, clean_prefix, new_last, now),
            )
        else:
            conn.execute(
                """
                UPDATE credit_note_sequences
                SET last_seq = ?, updated_at = ?
                WHERE company_id = ? AND financial_year = ? AND prefix = ?
                """,
                (new_last, now, company_id, canonical_fy, clean_prefix),
            )
        return numbers

    def allocate_credit_note_numbers(
        self,
        *,
        financial_year: str,
        count: int = 1,
        prefix: str = "CN",
        company_id: str | None = None,
    ) -> list[str]:
        """Atomically allocate a contiguous batch of per-company FY credit note numbers."""
        if not isinstance(count, int) or isinstance(count, bool) or count < 1:
            raise ValueError("Credit note allocation count must be an integer >= 1.")
        with self._write_tx() as conn:
            cid = self._resolve_company_id(conn, company_id)
            return self._allocate_cn_rows(conn, cid, financial_year, count, prefix)

    def next_credit_note_number(
        self,
        *,
        cn_date: date,
        prefix: str = "CN",
        company_id: str | None = None,
    ) -> str:
        """Compute Indian FY for cn_date and atomically allocate the next credit note number."""
        if not isinstance(cn_date, date):
            raise ValueError("cn_date must be a calendar date.")
        with self._write_tx() as conn:
            cid = self._resolve_company_id(conn, company_id)
            fy_start = self._read_company_fy_start(conn, cid)
            financial_year = date_to_indian_fy(cn_date, fy_start_month=fy_start)
            return self._allocate_cn_rows(conn, cid, financial_year, 1, prefix)[0]

    def get_credit_note_sequence(
        self,
        *,
        financial_year: str,
        prefix: str = "CN",
        company_id: str | None = None,
    ) -> int:
        """Return the current last_seq counter for a company/FY/prefix (0 if none)."""
        canonical_fy, fy_tag = _normalize_cn_financial_year(financial_year)
        clean_prefix = _sanitize_cn_prefix(prefix, fy_tag)
        with self._connect() as conn:
            cid = self._resolve_company_id(conn, company_id)
            row = conn.execute(
                """
                SELECT last_seq FROM credit_note_sequences
                WHERE company_id = ? AND financial_year = ? AND prefix = ?
                """,
                (cid, canonical_fy, clean_prefix),
            ).fetchone()
            return int(row["last_seq"]) if row is not None else 0

    def make_credit_note_allocator(
        self,
        *,
        company_id: str | None = None,
    ) -> Callable[[date, str], str]:
        """Return a callback (cn_date, prefix) -> next persistent credit note number."""

        def _allocate(cn_date: date, prefix: str = "CN") -> str:
            return self.next_credit_note_number(
                cn_date=cn_date,
                prefix=prefix,
                company_id=company_id,
            )

        return _allocate

    def delete_sku_hsn_override(
        self,
        sku: str,
        *,
        company_id: str | None = None,
        actor: str = "founder",
    ) -> bool:
        sku_clean = sku.strip()
        sku_norm = sku_clean.upper()
        if not sku_norm:
            return False
        now = _now_iso()
        with self._write_tx() as conn:
            cid = self._resolve_company_id(conn, company_id)
            existing = conn.execute(
                """
                SELECT override_id FROM sku_hsn_overrides
                WHERE company_id = ? AND sku_norm = ?
                """,
                (cid, sku_norm),
            ).fetchone()
            if existing is None:
                return False
            override_id = str(existing["override_id"])
            conn.execute(
                "DELETE FROM sku_hsn_overrides WHERE override_id = ?",
                (override_id,),
            )
            self._insert_audit(
                conn,
                company_id=cid,
                entity_type="sku_hsn_override",
                entity_id=override_id,
                action="sku_hsn_override_deleted",
                actor=actor,
                detail=f"Deleted SKU-HSN override for '{sku_clean}'.",
                created_at=now,
            )
            return True

    def _load_drafts_with_meta(
        self,
        conn: sqlite3.Connection,
        *,
        company_id: str = DEFAULT_COMPANY_ID,
        return_period: str = "",
    ) -> list[tuple[int, PurchaseBillDraft, str, str, str, str]]:
        if return_period:
            rows = conn.execute(
                """
                SELECT sort_order, draft_json, updated_at, company_id, return_period, invoice_fy
                FROM purchase_bills
                WHERE company_id = ? AND return_period = ?
                ORDER BY sort_order ASC
                """,
                (company_id, return_period),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT sort_order, draft_json, updated_at, company_id, return_period, invoice_fy
                FROM purchase_bills
                WHERE company_id = ?
                ORDER BY sort_order ASC
                """,
                (company_id,),
            ).fetchall()
        out: list[tuple[int, PurchaseBillDraft, str, str, str, str]] = []
        for row in rows:
            draft = PurchaseBillDraft.model_validate_json(str(row["draft_json"]))
            out.append(
                (
                    int(row["sort_order"]),
                    draft,
                    str(row["updated_at"]),
                    str(row["company_id"]),
                    str(row["return_period"]),
                    str(row["invoice_fy"]),
                )
            )
        return out

    def _reconcile_and_sync_bills(
        self,
        conn: sqlite3.Connection,
        *,
        company_id: str = DEFAULT_COMPANY_ID,
        profile: BrandProfile,
        booking_date: date | None = None,
        now: str | None = None,
    ) -> list[PurchaseBillDraft]:
        items = self._load_drafts_with_meta(conn, company_id=company_id)
        if not items:
            return []
        drafts = [d for _, d, _, _, _, _ in items]
        batch = reconcile_purchase_bill_batch(
            drafts,
            brand_state=profile.brand_state,
            brand_gstin=profile.brand_gstin,
            booking_date=booking_date or default_today_ist(),
        )
        ts = now or _now_iso()
        for (_, draft, existing_ts, _, _, _), res in zip(items, batch.bills, strict=True):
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
                WHERE bill_id = ? AND company_id = ?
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
                    company_id,
                ),
            )
        return drafts

    def _refresh_latest_gstr2b_if_present(
        self,
        conn: sqlite3.Connection,
        *,
        company_id: str = DEFAULT_COMPANY_ID,
        profile: BrandProfile,
        drafts: list[PurchaseBillDraft],
        booking_date: date | None = None,
        return_period: str | None = None,
    ) -> None:
        if return_period:
            row = conn.execute(
                """
                SELECT run_id, return_period, gstr2b_json FROM gstr2b_recon_runs
                WHERE company_id = ? AND return_period = ?
                ORDER BY rowid DESC LIMIT 1
                """,
                (company_id, return_period),
            ).fetchone()
        else:
            row = conn.execute(
                """
                SELECT run_id, return_period, gstr2b_json FROM gstr2b_recon_runs
                WHERE company_id = ?
                ORDER BY rowid DESC LIMIT 1
                """,
                (company_id,),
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
            booking_date=booking_date or default_today_ist(),
            scope_to_return_period=True,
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
            WHERE run_id = ? AND company_id = ?
            """,
            (
                recon.return_period or str(row["return_period"]) or default_return_period(),
                recon.recipient_gstin or profile.brand_gstin,
                recon.safe_end_state.value,
                str(_q(recon.safe_claimable_itc_table_4a5)),
                str(_q(recon.at_risk_itc_missing_or_mismatch)),
                recon.model_dump_json(),
                str(row["run_id"]),
                company_id,
            ),
        )

    def update_brand_profile(
        self,
        req: BrandProfileUpdateRequest,
        *,
        company_id: str | None = None,
        actor: str = "founder",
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
        clean_name = req.brand_name.strip()
        turnover_str = str(_q(req.prior_fy_turnover_inr))
        with self._write_tx() as conn:
            cid = self._resolve_company_id(conn, company_id)
            conn.execute(
                """
                UPDATE companies
                SET brand_name = ?, gstin = ?, state_code = ?,
                    entity_type = ?, prior_fy_turnover_inr = ?, updated_at = ?
                WHERE company_id = ?
                """,
                (
                    clean_name,
                    norm_gstin,
                    norm_state,
                    req.entity_type.value,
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
                    clean_name,
                    norm_gstin,
                    norm_state,
                    req.entity_type.value,
                    turnover_str,
                    now,
                ),
            )
            if norm_gstin:
                existing_gstin = conn.execute(
                    "SELECT gstin_id FROM company_gstins WHERE company_id = ? AND gstin = ?",
                    (cid, norm_gstin),
                ).fetchone()
                conn.execute(
                    "UPDATE company_gstins SET is_primary = 0 WHERE company_id = ?",
                    (cid,),
                )
                if existing_gstin is not None:
                    conn.execute(
                        "UPDATE company_gstins SET is_primary = 1, state_code = ? WHERE gstin_id = ?",
                        (norm_state, str(existing_gstin["gstin_id"])),
                    )
                else:
                    conn.execute(
                        """
                        INSERT INTO company_gstins (
                            gstin_id, company_id, gstin, state_code, label, is_primary, created_at
                        ) VALUES (?, ?, ?, ?, 'Primary', 1, ?)
                        """,
                        (_new_uuid_id("gstin"), cid, norm_gstin, norm_state, now),
                    )

            profile = self._read_brand_profile(conn, company_id=cid)
            self._set_sample_mode(conn, False, company_id=cid)
            drafts = self._reconcile_and_sync_bills(conn, company_id=cid, profile=profile, now=now)
            self._refresh_latest_gstr2b_if_present(conn, company_id=cid, profile=profile, drafts=drafts)
            self._insert_audit(
                conn,
                company_id=cid,
                entity_type="brand_profile",
                entity_id=cid,
                action="profile_updated",
                actor=actor,
                detail=(
                    f"Updated brand profile to {profile.brand_name} "
                    f"({profile.brand_state}, GSTIN {profile.brand_gstin or 'Unregistered'})."
                ),
                created_at=now,
            )
        return self.get_workspace_state(company_id=cid)

    def _check_unique_vendor_invoice_conflict(
        self,
        conn: sqlite3.Connection,
        *,
        company_id: str,
        vendor_gstin: str,
        invoice_no: str,
        invoice_fy: str,
        exclude_bill_id: str,
    ) -> str | None:
        norm_gstin = vendor_gstin.strip().upper()
        norm_inv = invoice_no.strip().upper()
        if (
            not norm_gstin
            or not norm_inv
            or "?" in norm_inv
            or "UNCLEAR" in norm_inv
        ):
            return None
        row = conn.execute(
            """
            SELECT bill_id FROM purchase_bills
            WHERE company_id = ?
              AND vendor_gstin = ?
              AND UPPER(TRIM(invoice_no)) = ?
              AND invoice_fy = ?
              AND bill_id != ?
            LIMIT 1
            """,
            (company_id, norm_gstin, norm_inv, invoice_fy, exclude_bill_id),
        ).fetchone()
        return str(row["bill_id"]) if row is not None else None

    def save_purchase_bill(
        self,
        draft: PurchaseBillDraft,
        *,
        booking_date: date | None = None,
        return_period: str | None = None,
        company_id: str | None = None,
        actor: str = "founder",
    ) -> tuple[PurchaseBillResult, WorkspaceStateResponse]:
        now = _now_iso()
        explicit_period = normalize_return_period(return_period)
        bill_id = draft.bill_id.strip() or _new_uuid_id("bill")
        normalized_draft = draft.model_copy(update={"bill_id": bill_id})
        norm_vendor_gstin = normalized_draft.vendor_gstin.strip().upper()
        norm_invoice_no = normalized_draft.invoice_no.strip()

        with self._write_tx() as conn:
            cid = self._resolve_company_id(conn, company_id)
            fy_start = self._read_company_fy_start(conn, cid)
            ref_date = normalized_draft.invoice_date or booking_date
            bill_period = (
                explicit_period
                or date_to_return_period(ref_date)
                or date_to_return_period(default_today_ist())
            )
            invoice_fy = (
                date_to_indian_fy(ref_date, fy_start_month=fy_start)
                or (return_period_to_fy(bill_period, fy_start_month=fy_start) if bill_period else "")
            )

            existing = conn.execute(
                "SELECT sort_order, company_id FROM purchase_bills WHERE bill_id = ?",
                (bill_id,),
            ).fetchone()
            if existing is not None and str(existing["company_id"]) != cid:
                raise ValueError(f"Bill '{bill_id}' belongs to a different company.")

            conflict_id = self._check_unique_vendor_invoice_conflict(
                conn,
                company_id=cid,
                vendor_gstin=norm_vendor_gstin,
                invoice_no=norm_invoice_no,
                invoice_fy=invoice_fy,
                exclude_bill_id=bill_id,
            )
            if conflict_id is not None:
                raise ValueError(
                    f"Duplicate bill: invoice '{norm_invoice_no}' from vendor GSTIN '{norm_vendor_gstin}' "
                    f"in FY {invoice_fy} already exists (bill_id={conflict_id})."
                )

            profile = self._read_brand_profile(conn, company_id=cid)
            sort_order = (
                int(existing["sort_order"])
                if existing is not None
                else self._next_seq(conn, "purchase_bills", "sort_order")
            )
            try:
                conn.execute(
                    """
                    INSERT INTO purchase_bills (
                        bill_id, sort_order, company_id, return_period, vendor_gstin, invoice_fy,
                        draft_json, result_json, safe_end_state,
                        posted_to_ledger, founder_approved, vendor_name, invoice_no,
                        total_amount, eligible_goods_itc, eligible_services_itc, blocked_itc, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(bill_id) DO UPDATE SET
                        return_period = excluded.return_period,
                        vendor_gstin = excluded.vendor_gstin,
                        invoice_fy = excluded.invoice_fy,
                        draft_json = excluded.draft_json,
                        vendor_name = excluded.vendor_name,
                        invoice_no = excluded.invoice_no,
                        updated_at = excluded.updated_at
                    """,
                    (
                        bill_id,
                        sort_order,
                        cid,
                        bill_period,
                        norm_vendor_gstin,
                        invoice_fy,
                        normalized_draft.model_dump_json(),
                        "{}",
                        SafeEndState.NEEDS_REVIEW.value,
                        0,
                        1 if normalized_draft.founder_approved else 0,
                        normalized_draft.vendor_name.strip(),
                        norm_invoice_no,
                        str(_q(normalized_draft.total_amount)),
                        "0.00",
                        "0.00",
                        "0.00",
                        now,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise ValueError(
                    f"Duplicate purchase bill constraint violated for '{norm_invoice_no}' ({norm_vendor_gstin}): {exc}"
                ) from exc

            drafts = self._reconcile_and_sync_bills(
                conn,
                company_id=cid,
                profile=profile,
                booking_date=booking_date,
                now=now,
            )
            self._refresh_latest_gstr2b_if_present(
                conn,
                company_id=cid,
                profile=profile,
                drafts=drafts,
                booking_date=booking_date,
                return_period=bill_period,
            )
            row = conn.execute(
                "SELECT result_json FROM purchase_bills WHERE bill_id = ?",
                (bill_id,),
            ).fetchone()
            assert row is not None
            result = PurchaseBillResult.model_validate_json(str(row["result_json"]))
            self._insert_audit(
                conn,
                company_id=cid,
                entity_type="purchase_bill",
                entity_id=bill_id,
                action="bill_saved",
                actor=actor,
                detail=(
                    f"Saved bill {bill_id} [{bill_period}] ({result.vendor_name or 'Unknown'}, "
                    f"Rs {result.total_amount}) -> {result.safe_end_state.value}."
                ),
                created_at=now,
            )
        state = self.get_workspace_state(company_id=cid)
        return result, state

    def approve_or_update_bill(
        self,
        bill_id: str,
        req: WorkspaceBillApproveRequest,
        *,
        company_id: str | None = None,
        actor: str = "founder",
    ) -> tuple[PurchaseBillResult | None, WorkspaceStateResponse, str | None]:
        target_id = bill_id.strip()
        resolved_cid = DEFAULT_COMPANY_ID
        with self._write_tx() as conn:
            cid = self._resolve_company_id(conn, company_id)
            resolved_cid = cid
            row = conn.execute(
                "SELECT draft_json, return_period, invoice_fy FROM purchase_bills WHERE bill_id = ? AND company_id = ?",
                (target_id, cid),
            ).fetchone()
            if row is None:
                return None, self._read_workspace_state_conn(conn, company_id=cid), f"Bill '{target_id}' was not found."

            existing_draft = PurchaseBillDraft.model_validate_json(str(row["draft_json"]))
            prev_period = str(row["return_period"] or "")
            prev_fy = str(row["invoice_fy"] or "")
            updates: dict[str, Any] = {"founder_approved": req.founder_approved}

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
                if (
                    req.fx_rate_source is None
                    and existing_draft.usd_amount > ZERO
                    and _q(req.fx_rate) != _q(existing_draft.fx_rate)
                ):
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
            fy_start = self._read_company_fy_start(conn, cid)
            norm_vendor_gstin = updated_draft.vendor_gstin.strip().upper()
            norm_invoice_no = updated_draft.invoice_no.strip()
            if req.clear_invoice_date:
                bill_period = prev_period
                invoice_fy = prev_fy
            elif updated_draft.invoice_date is not None:
                bill_period = date_to_return_period(updated_draft.invoice_date)
                invoice_fy = date_to_indian_fy(updated_draft.invoice_date, fy_start_month=fy_start)
            else:
                bill_period = prev_period or date_to_return_period(req.booking_date)
                invoice_fy = prev_fy or date_to_indian_fy(req.booking_date, fy_start_month=fy_start)

            conflict_id = self._check_unique_vendor_invoice_conflict(
                conn,
                company_id=cid,
                vendor_gstin=norm_vendor_gstin,
                invoice_no=norm_invoice_no,
                invoice_fy=invoice_fy,
                exclude_bill_id=target_id,
            )
            if conflict_id is not None:
                raise ValueError(
                    f"Duplicate bill: invoice '{norm_invoice_no}' from vendor GSTIN '{norm_vendor_gstin}' "
                    f"in FY {invoice_fy} already exists (bill_id={conflict_id})."
                )

            now = _now_iso()
            profile = self._read_brand_profile(conn, company_id=cid)
            try:
                conn.execute(
                    """
                    UPDATE purchase_bills
                    SET draft_json = ?,
                        vendor_gstin = ?,
                        invoice_no = ?,
                        return_period = ?,
                        invoice_fy = ?,
                        updated_at = ?
                    WHERE bill_id = ? AND company_id = ?
                    """,
                    (
                        updated_draft.model_dump_json(),
                        norm_vendor_gstin,
                        norm_invoice_no,
                        bill_period,
                        invoice_fy,
                        now,
                        target_id,
                        cid,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise ValueError(
                    f"Duplicate purchase bill constraint violated for '{norm_invoice_no}' ({norm_vendor_gstin}): {exc}"
                ) from exc

            drafts = self._reconcile_and_sync_bills(
                conn,
                company_id=cid,
                profile=profile,
                booking_date=req.booking_date,
                now=now,
            )
            self._refresh_latest_gstr2b_if_present(
                conn,
                company_id=cid,
                profile=profile,
                drafts=drafts,
                booking_date=req.booking_date,
                return_period=bill_period or None,
            )
            res_row = conn.execute(
                "SELECT result_json FROM purchase_bills WHERE bill_id = ?",
                (target_id,),
            ).fetchone()
            assert res_row is not None
            result = PurchaseBillResult.model_validate_json(str(res_row["result_json"]))
            action = (
                "bill_approved"
                if result.safe_end_state == SafeEndState.AUTO_VERIFIED
                else "bill_updated_still_held"
            )
            self._insert_audit(
                conn,
                company_id=cid,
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
        return result, self.get_workspace_state(company_id=resolved_cid), None

    def delete_purchase_bill(
        self,
        bill_id: str,
        *,
        company_id: str | None = None,
        actor: str = "founder",
    ) -> tuple[bool, WorkspaceStateResponse]:
        """Remove a single purchase bill cleanly without affecting brand profile or sample mode."""
        target_id = bill_id.strip()
        if not target_id:
            return False, self.get_workspace_state(company_id=company_id)
        now = _now_iso()
        resolved_cid = DEFAULT_COMPANY_ID
        with self._write_tx() as conn:
            cid = self._resolve_company_id(conn, company_id)
            resolved_cid = cid
            existing = conn.execute(
                "SELECT vendor_name, invoice_no, return_period FROM purchase_bills WHERE bill_id = ? AND company_id = ?",
                (target_id, cid),
            ).fetchone()
            if existing is None:
                return False, self._read_workspace_state_conn(conn, company_id=cid)
            bill_period = str(existing["return_period"] or "")
            conn.execute(
                "DELETE FROM purchase_bills WHERE bill_id = ? AND company_id = ?",
                (target_id, cid),
            )
            conn.execute(
                "DELETE FROM gmail_synced_attachments WHERE bill_id = ? AND company_id = ?",
                (target_id, cid),
            )
            conn.execute(
                "DELETE FROM bill_documents WHERE bill_id = ? AND company_id = ?",
                (target_id, cid),
            )
            profile = self._read_brand_profile(conn, company_id=cid)
            drafts = self._reconcile_and_sync_bills(conn, company_id=cid, profile=profile, now=now)
            self._refresh_latest_gstr2b_if_present(
                conn,
                company_id=cid,
                profile=profile,
                drafts=drafts,
                return_period=bill_period or None,
            )
            self._insert_audit(
                conn,
                company_id=cid,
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
        return True, self.get_workspace_state(company_id=resolved_cid)

    def save_sales_recon(
        self,
        summary: SalesReconSummary,
        *,
        seller_state: str,
        recon_date: date,
        return_period: str | None = None,
        company_id: str | None = None,
        actor: str = "founder",
    ) -> WorkspaceSalesSnapshot:
        now = _now_iso()
        run_id = _new_id("SAL")
        period = normalize_return_period(return_period) or date_to_return_period(recon_date)
        bank_net = ZERO
        for posting in summary.trial_balance:
            if posting.account == "Bank_Account":
                bank_net += posting.dr - posting.cr
        bank_received = _q(bank_net)

        with self._write_tx() as conn:
            cid = self._resolve_company_id(conn, company_id)
            conn.execute(
                """
                INSERT INTO sales_recon_runs (
                    run_id, company_id, return_period, recon_date, seller_state, safe_end_state,
                    net_gst_sales_total, cod_pending_total, bank_received_total,
                    summary_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    cid,
                    period,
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
                company_id=cid,
                entity_type="sales_recon",
                entity_id=run_id,
                action="sales_recon_saved",
                actor=actor,
                detail=(
                    f"Saved sales recon ({recon_date.isoformat()}, {period}): net GST sales Rs "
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
            company_id=cid,
            return_period=period,
        )

    def save_gstr2b_recon(
        self,
        gstr2b_json: str,
        recon: GSTR2BReconResult,
        *,
        return_period: str | None = None,
        company_id: str | None = None,
        actor: str = "founder",
    ) -> WorkspaceGSTR2BSnapshot:
        now = _now_iso()
        run_id = _new_id("G2B")
        period = (
            normalize_return_period(return_period)
            or normalize_return_period(recon.return_period)
            or date_to_return_period(default_today_ist())
        )
        with self._write_tx() as conn:
            cid = self._resolve_company_id(conn, company_id)
            conn.execute(
                """
                INSERT INTO gstr2b_recon_runs (
                    run_id, company_id, return_period, recipient_gstin, safe_end_state,
                    safe_claimable_itc, at_risk_itc, gstr2b_json, recon_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    cid,
                    period,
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
                company_id=cid,
                entity_type="gstr2b_recon",
                entity_id=run_id,
                action="gstr2b_recon_saved",
                actor=actor,
                detail=(
                    f"Saved GSTR-2B recon ({period}): safe claim Rs "
                    f"{recon.safe_claimable_itc_table_4a5}, stuck Rs {recon.at_risk_itc_missing_or_mismatch}."
                ),
                created_at=now,
            )
        return WorkspaceGSTR2BSnapshot(
            run_id=run_id,
            return_period=period,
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
            company_id=cid,
        )

    def append_chat_exchange(
        self,
        user_text: str,
        assistant_text: str,
        *,
        mode: str = "deterministic_grounded",
        citations: tuple[ChatCitation, ...] = (),
        ai_cost_inr: Decimal = ZERO,
        company_id: str | None = None,
    ) -> tuple[ChatMessageRecord, ChatMessageRecord]:
        now = _now_iso()
        citations_json = json.dumps([c.model_dump(mode="json") for c in citations])
        cost_str = str(_q(ai_cost_inr))
        with self._write_tx() as conn:
            cid = self._resolve_company_id(conn, company_id)
            u_seq = self._next_seq(conn, "chat_messages", "seq_order")
            u_id = _new_id("msg")
            conn.execute(
                """
                INSERT INTO chat_messages (
                    msg_id, seq_order, company_id, role, content, mode, citations_json, ai_cost_inr, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (u_id, u_seq, cid, "user", user_text, "founder", "[]", "0.00", now),
            )
            a_seq = u_seq + 1
            a_id = _new_id("msg")
            conn.execute(
                """
                INSERT INTO chat_messages (
                    msg_id, seq_order, company_id, role, content, mode, citations_json, ai_cost_inr, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (a_id, a_seq, cid, "assistant", assistant_text, mode, citations_json, cost_str, now),
            )
            self._insert_audit(
                conn,
                company_id=cid,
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

    def reset_workspace(
        self,
        *,
        company_id: str | None = None,
        actor: str = "founder",
    ) -> WorkspaceStateResponse:
        now = _now_iso()
        resolved_cid = DEFAULT_COMPANY_ID
        with self._write_tx() as conn:
            cid = self._resolve_company_id(conn, company_id)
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
            self._set_sample_mode(conn, False, company_id=cid)
            self._insert_audit(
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
        with self._write_tx() as conn:
            cid = self._resolve_company_id(conn, company_id)
            resolved_cid = cid
            fy_start = self._read_company_fy_start(conn, cid)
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

            profile = self._read_brand_profile(conn, company_id=cid)
            batch = reconcile_purchase_bill_batch(
                bills,
                brand_state=profile.brand_state,
                brand_gstin=profile.brand_gstin,
                booking_date=effective_booking_date,
            )
            base_sort = self._next_seq(conn, "purchase_bills", "sort_order") - 1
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
            msg_seq = self._next_seq(conn, "chat_messages", "seq_order")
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
            self._set_sample_mode(conn, True, company_id=cid)
            self._insert_audit(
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

    def is_gmail_attachment_synced(
        self,
        gmail_message_id: str,
        gmail_attachment_id: str,
        *,
        account_id: str = "",
        company_id: str | None = None,
    ) -> str | None:
        """Return existing bill_id if this Gmail message+attachment was already imported."""
        acct = account_id.strip()
        sync_key = (
            f"{acct}:{gmail_message_id.strip()}:{gmail_attachment_id.strip()}"
            if acct
            else f"{gmail_message_id.strip()}:{gmail_attachment_id.strip()}"
        )
        with self._connect() as conn:
            cid = self._resolve_company_id(conn, company_id)
            row = conn.execute(
                "SELECT bill_id FROM gmail_synced_attachments WHERE sync_key = ? AND company_id = ?",
                (sync_key, cid),
            ).fetchone()
            return str(row["bill_id"]) if row is not None else None

    def is_gmail_message_filename_synced(
        self,
        gmail_message_id: str,
        filename: str,
        *,
        account_id: str = "",
        company_id: str | None = None,
    ) -> str | None:
        """Return existing bill_id if this Gmail message+filename was already processed (survives rotating attachmentIds)."""
        msg_id = gmail_message_id.strip()
        clean_fn = filename.strip().lower()
        if not msg_id or not clean_fn:
            return None
        acct = account_id.strip()
        with self._connect() as conn:
            cid = self._resolve_company_id(conn, company_id)
            if acct:
                row = conn.execute(
                    """
                    SELECT bill_id FROM gmail_synced_attachments
                    WHERE company_id = ? AND gmail_message_id = ? AND LOWER(filename) = ? AND sync_key LIKE ?
                    LIMIT 1
                    """,
                    (cid, msg_id, clean_fn, f"{acct}:%"),
                ).fetchone()
            else:
                row = conn.execute(
                    """
                    SELECT bill_id FROM gmail_synced_attachments
                    WHERE company_id = ? AND gmail_message_id = ? AND LOWER(filename) = ?
                    LIMIT 1
                    """,
                    (cid, msg_id, clean_fn),
                ).fetchone()
            return str(row["bill_id"]) if row is not None else None

    def save_bill_document(
        self,
        bill_id: str,
        *,
        filename: str,
        mime_type: str,
        file_bytes: bytes,
        company_id: str | None = None,
    ) -> str:
        """Persist raw invoice PDF/image bytes in SQLite and return its SHA-256 hex digest."""
        sha256 = hashlib.sha256(file_bytes).hexdigest()
        now = _now_iso()
        with self._write_tx() as conn:
            cid = self._resolve_company_id(conn, company_id)
            conn.execute(
                """
                INSERT INTO bill_documents (
                    bill_id, company_id, filename, mime_type, content_sha256, file_bytes, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(bill_id) DO UPDATE SET
                    company_id = excluded.company_id,
                    filename = excluded.filename,
                    mime_type = excluded.mime_type,
                    content_sha256 = excluded.content_sha256,
                    file_bytes = excluded.file_bytes,
                    created_at = excluded.created_at
                """,
                (
                    bill_id.strip(),
                    cid,
                    filename.strip() or "invoice",
                    mime_type.strip() or "application/pdf",
                    sha256,
                    file_bytes,
                    now,
                ),
            )
        return sha256

    def get_bill_document(
        self,
        bill_id: str,
        *,
        company_id: str | None = None,
    ) -> tuple[str, str, bytes] | None:
        """Return (filename, mime_type, file_bytes) for a stored purchase bill document."""
        with self._connect() as conn:
            cid = self._resolve_company_id(conn, company_id)
            row = conn.execute(
                "SELECT filename, mime_type, file_bytes FROM bill_documents WHERE bill_id = ? AND company_id = ?",
                (bill_id.strip(), cid),
            ).fetchone()
            if row is None:
                return None
            return str(row["filename"]), str(row["mime_type"]), bytes(row["file_bytes"])

    def get_bill_document_ids(self, *, company_id: str | None = None) -> set[str]:
        """Return all bill_ids that have raw document bytes stored locally."""
        with self._connect() as conn:
            cid = self._resolve_company_id(conn, company_id)
            rows = conn.execute(
                "SELECT bill_id FROM bill_documents WHERE company_id = ?",
                (cid,),
            ).fetchall()
            return {str(r["bill_id"]) for r in rows}

    def find_existing_bill_by_sha256(
        self,
        content_sha256: str,
        *,
        company_id: str | None = None,
    ) -> str | None:
        """Return an active purchase bill_id whose stored file matches this exact SHA-256."""
        digest = content_sha256.strip().lower()
        if not digest:
            return None
        with self._connect() as conn:
            cid = self._resolve_company_id(conn, company_id)
            row = conn.execute(
                """
                SELECT d.bill_id FROM bill_documents d
                INNER JOIN purchase_bills p ON d.bill_id = p.bill_id
                WHERE d.content_sha256 = ? AND p.company_id = ?
                LIMIT 1
                """,
                (digest, cid),
            ).fetchone()
            return str(row["bill_id"]) if row is not None else None

    def cleanup_invalid_bills(
        self,
        *,
        company_id: str | None = None,
        actor: str = "founder",
    ) -> tuple[int, WorkspaceStateResponse]:
        """Remove unapproved failed/blocked/invalid Gmail or zero-value bill imports cleanly."""
        now = _now_iso()
        removed_ids: list[str] = []
        resolved_cid = DEFAULT_COMPANY_ID
        with self._write_tx() as conn:
            cid = self._resolve_company_id(conn, company_id)
            resolved_cid = cid
            profile = self._read_brand_profile(conn, company_id=cid)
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
                WHERE company_id = ?
                """,
                (cid,),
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
                    or (
                        tot <= ZERO
                        and draft.extractor_mode
                        in {"gemini_error_fallback", "offline_vision_stub", "empty_input"}
                    )
                    or (tot <= ZERO and not vname)
                    or is_blocked_gmail
                    or is_own_sales_gmail
                ):
                    removed_ids.append(bid)

            if removed_ids:
                placeholders = ",".join("?" for _ in removed_ids)
                conn.execute(
                    f"DELETE FROM purchase_bills WHERE company_id = ? AND bill_id IN ({placeholders})",
                    [cid, *removed_ids],
                )
                conn.execute(
                    f"DELETE FROM gmail_synced_attachments WHERE company_id = ? AND bill_id IN ({placeholders})",
                    [cid, *removed_ids],
                )
                conn.execute(
                    f"DELETE FROM bill_documents WHERE company_id = ? AND bill_id IN ({placeholders})",
                    [cid, *removed_ids],
                )
                profile = self._read_brand_profile(conn, company_id=cid)
                drafts = self._reconcile_and_sync_bills(
                    conn, company_id=cid, profile=profile, now=now
                )
                self._refresh_latest_gstr2b_if_present(
                    conn, company_id=cid, profile=profile, drafts=drafts
                )
                self._insert_audit(
                    conn,
                    company_id=cid,
                    entity_type="purchase_bill",
                    entity_id="cleanup",
                    action="bills_cleaned",
                    actor=actor,
                    detail=f"Removed {len(removed_ids)} failed or unreadable bill import(s).",
                    created_at=now,
                )
        return len(removed_ids), self.get_workspace_state(company_id=resolved_cid)

    def find_existing_bill_by_vendor_invoice(
        self,
        *,
        vendor_gstin: str,
        invoice_no: str,
        vendor_name: str = "",
        invoice_fy: str = "",
        company_id: str | None = None,
    ) -> str | None:
        """Detect cross-inbox CC duplicates by matching Vendor GSTIN (or foreign vendor name) + Invoice No (+ FY)."""
        inv = invoice_no.strip().upper()
        if not inv:
            return None
        gstin = vendor_gstin.strip().upper()
        vname = vendor_name.strip().lower()
        target_fy = invoice_fy.strip()
        with self._connect() as conn:
            cid = self._resolve_company_id(conn, company_id)
            rows = conn.execute(
                "SELECT bill_id, draft_json, invoice_fy FROM purchase_bills WHERE company_id = ? ORDER BY sort_order ASC",
                (cid,),
            ).fetchall()
        for row in rows:
            if target_fy and str(row["invoice_fy"] or "") and str(row["invoice_fy"]) != target_fy:
                continue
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
        company_id: str | None = None,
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
        with self._write_tx() as conn:
            cid = self._resolve_company_id(conn, company_id)
            conn.execute(
                """
                INSERT OR IGNORE INTO gmail_synced_attachments (
                    sync_key, company_id, gmail_message_id, gmail_attachment_id,
                    sender, subject, filename, bill_id, synced_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    sync_key,
                    cid,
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
                company_id=cid,
                entity_type="gmail_sync",
                entity_id=bill_id.strip(),
                action="invoice_imported",
                actor=actor,
                detail=f"Imported Gmail attachment '{filename.strip()}' from {sender.strip()} into {bill_id.strip()}.",
                created_at=now,
            )

    def get_gmail_sync_stats(self, *, company_id: str | None = None) -> tuple[int, str]:
        """Return (total_synced_attachments, latest_synced_at_iso)."""
        with self._connect() as conn:
            cid = self._resolve_company_id(conn, company_id)
            row = conn.execute(
                "SELECT COUNT(*) AS cnt, COALESCE(MAX(synced_at), '') AS last_ts FROM gmail_synced_attachments WHERE company_id = ?",
                (cid,),
            ).fetchone()
            if row is None:
                return 0, ""
            return int(row["cnt"]), str(row["last_ts"])

    def save_browser_session(
        self,
        state: BrowserSessionState,
        *,
        company_id: str | None = None,
        action: str = "session_updated",
        actor: str = "founder",
    ) -> BrowserSessionState:
        """Persist Guided Browser Co-Pilot session state and log an audit trail event."""
        now = _now_iso()
        created = state.created_at or now
        updated = state.updated_at or now
        stored = state.model_copy(update={"created_at": created, "updated_at": updated})
        with self._write_tx() as conn:
            cid = self._resolve_company_id(conn, company_id)
            conn.execute(
                """
                INSERT INTO browser_sessions (
                    session_id, company_id, portal_type, session_status, safe_end_state,
                    state_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(session_id) DO UPDATE SET
                    company_id = excluded.company_id,
                    session_status = excluded.session_status,
                    safe_end_state = excluded.safe_end_state,
                    state_json = excluded.state_json,
                    updated_at = excluded.updated_at
                """,
                (
                    stored.session_id,
                    cid,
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
                company_id=cid,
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

    def get_browser_session(
        self,
        session_id: str,
        *,
        company_id: str | None = None,
    ) -> BrowserSessionState | None:
        with self._connect() as conn:
            cid = self._resolve_company_id(conn, company_id)
            row = conn.execute(
                "SELECT state_json FROM browser_sessions WHERE session_id = ? AND company_id = ?",
                (session_id.strip(), cid),
            ).fetchone()
            if row is None:
                return None
            return BrowserSessionState.model_validate_json(str(row["state_json"]))

    def list_browser_sessions(
        self,
        limit: int = 15,
        *,
        company_id: str | None = None,
    ) -> list[BrowserSessionState]:
        with self._connect() as conn:
            cid = self._resolve_company_id(conn, company_id)
            rows = conn.execute(
                "SELECT state_json FROM browser_sessions WHERE company_id = ? ORDER BY updated_at DESC LIMIT ?",
                (cid, max(1, min(int(limit), 50))),
            ).fetchall()
            return [BrowserSessionState.model_validate_json(str(r["state_json"])) for r in rows]

    def get_saved_drafts(
        self,
        *,
        company_id: str | None = None,
        return_period: str | None = None,
    ) -> list[PurchaseBillDraft]:
        norm_period = normalize_return_period(return_period)
        with self._connect() as conn:
            cid = self._resolve_company_id(conn, company_id)
            return [
                d
                for _, d, _, _, _, _ in self._load_drafts_with_meta(
                    conn,
                    company_id=cid,
                    return_period=norm_period,
                )
            ]

    def _read_workspace_state_conn(
        self,
        conn: sqlite3.Connection,
        *,
        company_id: str,
        return_period: str = "",
    ) -> WorkspaceStateResponse:
        profile = self._read_brand_profile(conn, company_id=company_id)
        available_periods = self._list_return_periods_conn(conn, company_id)
        drafts_with_meta = self._load_drafts_with_meta(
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

        seeded = self._is_sample_mode(conn, company_id=company_id)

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
            schema_version=self.schema_version,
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
        with self._connect() as conn:
            cid = self._resolve_company_id(conn, company_id)
            return self._read_workspace_state_conn(
                conn,
                company_id=cid,
                return_period=norm_period,
            )

    def _collect_db_counts(self, conn: sqlite3.Connection) -> dict[str, int]:
        counts: dict[str, int] = {}
        for table in (
            "companies",
            "company_gstins",
            "purchase_bills",
            "sales_recon_runs",
            "gstr2b_recon_runs",
            "bill_documents",
            "audit_events",
            "sku_hsn_overrides",
            "credit_note_sequences",
            "electronic_credit_ledger_opening",
            "tds_register_entries",
            "tds_vendor_fy_totals",
        ):
            row = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()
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
        with self._write_lock:
            with tempfile.TemporaryDirectory() as tmpdir:
                staged_db = Path(tmpdir) / "lemon.db"
                src_conn = sqlite3.connect(str(self.db_path), timeout=30)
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

        self.record_audit_event(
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

            with self._write_lock:
                cur_ver = get_schema_version(self.db_path)
                pre_restore_snap = create_db_snapshot(
                    self.db_path,
                    reason="pre_restore",
                    from_version=cur_ver,
                    to_version=LATEST_SCHEMA_VERSION,
                )
                staged_conn = sqlite3.connect(str(staged_db), timeout=30)
                try:
                    target_conn = sqlite3.connect(str(self.db_path), timeout=30)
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
                self.schema_version = final_ver

        self.record_audit_event(
            entity_type="workspace_restore",
            entity_id=actual_zip_sha256[:12],
            action="workspace_restored",
            actor=actor,
            detail=f"Restored workspace from verified backup (SHA-256 {actual_zip_sha256[:16]}...).",
        )
        return {
            "status": "restored",
            "integrity_check": "ok",
            "schema_version": self.schema_version,
            "db_sha256": actual_db_sha256,
            "zip_sha256": actual_zip_sha256,
            "pre_restore_snapshot": str(pre_restore_snap) if pre_restore_snap is not None else "",
            "counts": counts,
        }
