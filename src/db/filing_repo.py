"""Lemon D2C OS SQLite repository: Sales/GSTR-2B persistence, SKU overrides, credit ledger, and credit note numbering repository.

Pure deterministic stdlib sqlite3 persistence: zero AI imports and exact Decimal only.
"""

from __future__ import annotations

import re
import sqlite3

from collections.abc import Callable
from datetime import date
from decimal import Decimal, ROUND_HALF_UP

from src.db.base import RATE_PRECISION, ZERO, _new_id, _now_iso
from src.db.base import DatabaseCore
from src.db.migrations import date_to_indian_fy, date_to_return_period, normalize_return_period
from src.engine.gst import _q
from src.ingest.shopify_csv import normalize_state_code
from src.schemas import GSTR2BReconResult, OpeningCreditLedgerRecord, SKUHsnOverrideRecord, SKUHsnOverrideUpsertRequest, SalesReconSummary, WorkspaceGSTR2BSnapshot, WorkspaceSalesSnapshot, default_today_ist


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


class FilingRepository:

    """Sales/GSTR-2B persistence, SKU overrides, credit ledger, and credit note numbering repository."""



    def __init__(self, db: DatabaseCore) -> None:
        self._db = db



    def list_return_periods(self, *, company_id: str | None = None) -> list[str]:
        with self._db._connect() as conn:
            cid = self._db._resolve_company_id(conn, company_id)
            return self._db._list_return_periods_conn(conn, cid)



    def get_latest_gstr2b_json(
        self,
        *,
        company_id: str | None = None,
        return_period: str | None = None,
    ) -> str | None:
        """Return the latest stored raw GSTR-2B JSON text if one was uploaded."""
        norm_period = normalize_return_period(return_period)
        with self._db._connect() as conn:
            cid = self._db._resolve_company_id(conn, company_id)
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
        with self._db._connect() as conn:
            cid = self._db._resolve_company_id(conn, company_id)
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
        with self._db._write_tx() as conn:
            cid = self._db._resolve_company_id(conn, company_id)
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
            self._db._insert_audit(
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
        with self._db._connect() as conn:
            cid = self._db._resolve_company_id(conn, company_id)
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
        with self._db._connect() as conn:
            cid = self._db._resolve_company_id(conn, company_id)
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

        with self._db._write_tx() as conn:
            cid = self._db._resolve_company_id(conn, company_id)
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
            self._db._insert_audit(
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
        with self._db._write_tx() as conn:
            cid = self._db._resolve_company_id(conn, company_id)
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
            self._db._insert_audit(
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

        with self._db._write_tx() as conn:
            cid = self._db._resolve_company_id(conn, req.company_id)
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
            self._db._insert_audit(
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
        with self._db._connect() as conn:
            cid = self._db._resolve_company_id(conn, company_id)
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
        with self._db._connect() as conn:
            cid = self._db._resolve_company_id(conn, company_id)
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
        with self._db._connect() as conn:
            cid = self._db._resolve_company_id(conn, company_id)
            rows = conn.execute(
                """
                SELECT * FROM sku_hsn_overrides
                WHERE company_id = ?
                ORDER BY sku_norm ASC
                """,
                (cid,),
            ).fetchall()
            return {str(row["sku_norm"]): _row_to_sku_override(row) for row in rows}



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
        with self._db._write_tx() as conn:
            cid = self._db._resolve_company_id(conn, company_id)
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
            self._db._insert_audit(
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
        with self._db._write_tx() as conn:
            cid = self._db._resolve_company_id(conn, company_id)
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
        with self._db._write_tx() as conn:
            cid = self._db._resolve_company_id(conn, company_id)
            fy_start = self._db._read_company_fy_start(conn, cid)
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
        with self._db._connect() as conn:
            cid = self._db._resolve_company_id(conn, company_id)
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
