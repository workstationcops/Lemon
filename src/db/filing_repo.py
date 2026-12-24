"""Lemon D2C OS SQLite repository: Sales/GSTR-2B persistence, SKU overrides, credit ledger, and credit note numbering repository.

Pure deterministic stdlib sqlite3 persistence: zero AI imports and exact Decimal only.
"""

from __future__ import annotations

import calendar
import json
import re
import sqlite3

from collections.abc import Callable, Iterable, Sequence
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
from typing import Any

from src.db.base import RATE_PRECISION, ZERO, _new_id, _now_iso, read_saved, read_saved_list
from src.db.gstr2b_check import bills_signature
from src.db.base import DatabaseCore
from src.db.sales_rows import store_sales_order, store_sales_settlement, store_sales_shipment
from src.db.migrations import (
    date_to_indian_fy,
    date_to_return_period,
    normalize_return_period,
)
from src.engine.gst import VALID_STATE_CODES, _normalize_gst_state, _q, validate_gstin
from src.engine.marketplace_sales import (
    RETURN_LINE_KINDS,
    cap_marketplace_problems,
    count_each_order_once,
    legal_document_number,
)
from src.engine.payment_match import OrderReferenceIndex
from src.engine.reconcile_sales import (
    CREDIT_NOTE_QUESTION_CODES,
    line_rate_texts,
    order_line_value_with_tax,
    product_key,
    products_with_unknown_rate,
    reconcile_d2c_sales,
    value_of_product_and_shipping,
)
from src.engine.sales_products import list_sales_products
from src.ingest.shopify_csv import (
    normalize_country,
    normalize_order_id,
    normalize_state_code,
)
from src.schemas import (
    BankReconResult,
    BankReconRunRecord,
    CreditNote,
    GSTR2BReconResult,
    GSPOutwardSupplyLine,
    MarketplacePayout,
    MarketplaceSalesRunRecord,
    MultiChannelReconResult,
    OpeningCreditLedgerRecord,
    RazorpaySettlement,
    ReconciliationException,
    SKUHsnOverrideRecord,
    SKUHsnOverrideUpsertRequest,
    SalesOrderFixRequest,
    SalesProduct,
    SafeEndState,
    SalesReconSummary,
    ShiprocketShipment,
    ShopifyOrder,
    TriageBucket,
    WorkspaceGSTR2BSnapshot,
    WorkspaceSalesMonth,
    WorkspaceSalesSnapshot,
    default_today_ist,
)


class OldMonthWouldBeReplacedError(ValueError):
    """An upload would replace a legacy summary-only month without confirmation."""

    error_code = "OLD_MONTH_WOULD_BE_REPLACED"

    def __init__(self, months: list[str], message: str) -> None:
        super().__init__(message)
        self.months = months


_MONTH_FULL_NAMES = (
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
)


def _full_month_label(period: str) -> str:
    if len(period) == 6 and period.isdigit():
        month_num = int(period[:2])
        if 1 <= month_num <= 12:
            return f"{_MONTH_FULL_NAMES[month_num - 1]} {period[2:]}"
    return period


def _qty_label(value: Decimal) -> str:
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "1"


def _normalize_product_key_value(raw: str) -> str:
    return " ".join(str(raw or "").strip().upper().split())


# The yes/no answers of an order fix; each is a column of sales_order_fixes.
_YES_NO_ANSWERS = ("zero_gst_confirmed", "gst_in_price", "charged_gst_confirmed")


def _fix_row_to_dict(row: sqlite3.Row, *, order_id: str) -> dict[str, Any]:
    raw_gstin = row["buyer_gstin"]
    buyer_gstin = None if raw_gstin is None else str(raw_gstin)
    return {
        "order_id": order_id,
        "buyer_state": str(row["buyer_state"] or ""),
        "buyer_gstin": buyer_gstin,
        "no_buyer_gstin": buyer_gstin == "",
        "export_choice": str(row["export_choice"] or ""),
        **{name: bool(int(row[name] or 0)) for name in _YES_NO_ANSWERS},
        "refund_item": str(row["refund_item"] or ""),
        "updated_at": str(row["updated_at"] or ""),
    }


def _period_sort_key(period: str) -> tuple[int, int]:
    if len(period) == 6 and period.isdigit():
        return (int(period[2:]), int(period[:2]))
    return (0, 0)


_MONTH_NAMES = (
    "Jan",
    "Feb",
    "Mar",
    "Apr",
    "May",
    "Jun",
    "Jul",
    "Aug",
    "Sep",
    "Oct",
    "Nov",
    "Dec",
)


def _problem_metadata(problem: dict[str, Any]) -> dict[str, Any]:
    metadata = problem.get("metadata")
    return metadata if isinstance(metadata, dict) else {}


def _line_is_return(line: GSPOutwardSupplyLine) -> bool:
    return line.supply_kind.strip().lower() in RETURN_LINE_KINDS


def _line_doc_identity(line: GSPOutwardSupplyLine) -> tuple[bool, str]:
    return (_line_is_return(line), line.doc_no.strip().upper())


def _problem_is_summary(problem: dict[str, Any]) -> bool:
    metadata = _problem_metadata(problem)
    return bool(metadata.get("summary") or metadata.get("more_count"))


def _problem_doc_identity(problem: dict[str, Any]) -> tuple[bool, str] | None:
    if _problem_is_summary(problem):
        return None
    metadata = _problem_metadata(problem)
    doc_key = str(metadata.get("doc_key") or "").strip().upper()
    if not doc_key:
        return None
    return (bool(metadata.get("is_return")), doc_key)


def _problem_left_out(problem: dict[str, Any]) -> bool:
    metadata = _problem_metadata(problem)
    raw_flag = metadata.get("left_out")
    if isinstance(raw_flag, bool):
        return raw_flag
    code = str(problem.get("code") or "")
    return code in {
        "MARKETPLACE_RATE_UNCLEAR",
        "MARKETPLACE_STATE_MISSING",
        "MARKETPLACE_INVOICE_UNCLEAR",
    }


def _problem_merge_key(problem: dict[str, Any]) -> tuple[str, bool | str, str]:
    doc_identity = _problem_doc_identity(problem)
    if doc_identity is not None:
        return ("doc", doc_identity[0], doc_identity[1])
    metadata = _problem_metadata(problem)
    code = str(problem.get("code") or "")
    gstin = str(metadata.get("gstin") or "").strip().upper()
    if gstin:
        return ("agg", code, gstin)
    return ("agg", code, str(problem.get("narration") or ""))


def _marketplace_problem_sort_key(
    problem: dict[str, Any],
) -> tuple[str, int, int, str, str]:
    metadata = _problem_metadata(problem)
    doc_identity = _problem_doc_identity(problem)
    if doc_identity is not None:
        is_return_flag = doc_identity[0]
        doc_label = doc_identity[1]
    else:
        is_return_flag = bool(metadata.get("is_return"))
        doc_label = str(metadata.get("gstin") or "").strip().upper()
    return (
        str(problem.get("code") or ""),
        1 if _problem_is_summary(problem) else 0,
        1 if is_return_flag else 0,
        doc_label,
        str(problem.get("narration") or ""),
    )


def _marketplace_counts(
    lines: Sequence[GSPOutwardSupplyLine],
    problem_dicts: Sequence[dict[str, Any]],
) -> tuple[int, int]:
    line_ids = {
        _line_doc_identity(line) for line in lines if line.doc_no.strip()
    }
    excluded_ids: set[tuple[bool, str]] = set()
    for problem in problem_dicts:
        if not _problem_left_out(problem):
            continue
        doc_identity = _problem_doc_identity(problem)
        if doc_identity is not None:
            excluded_ids.add(doc_identity)
    return len(line_ids | excluded_ids), len(line_ids)


def _marketplace_summary_is_legacy(summary_obj: Any) -> bool:
    if not isinstance(summary_obj, dict):
        return True
    return "gst_problems" not in summary_obj and "invoices_total" not in summary_obj


def _channel_display_name(channel_name: str) -> str:
    labels = {
        "amazon_in": "Amazon",
        "flipkart": "Flipkart",
        "blinkit_b2b_po": "Blinkit",
        "zepto_b2b_po": "Zepto",
        "meesho": "Meesho",
        "nykaa": "Nykaa",
    }
    return labels.get(channel_name, channel_name)


def _month_label(period: str) -> str:
    if len(period) == 6 and period.isdigit():
        month_num = int(period[:2])
        if 1 <= month_num <= 12:
            return f"{_MONTH_NAMES[month_num - 1]} {period[2:]}"
    return period


def _safe_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().lstrip("-").isdigit():
        return int(value.strip())
    return default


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



    def list_sales_months(
        self, *, company_id: str | None = None, selected: str = "", limit: int = 24
    ) -> list[WorkspaceSalesMonth]:
        """Saved sales and marketplace results of every month, newest month first.

        A GST return can still be corrected until 30 November after the financial year,
        so the newest 24 months cover everything that can still be changed. The selected
        month is added when it is older than those.
        """
        chosen = normalize_return_period(selected)
        with self._db._connect() as conn:
            cid = self._db._resolve_company_id(conn, company_id)
            newest = {
                str(row["return_period"]): row
                for row in conn.execute(
                    """
                    SELECT return_period, MAX(rowid) AS run_row, safe_end_state
                    FROM sales_recon_runs WHERE company_id = ? AND return_period != ''
                    GROUP BY return_period
                    """,
                    (cid,),
                )
            }
            marketplace = {
                str(row["return_period"])
                for row in conn.execute(
                    "SELECT DISTINCT return_period FROM marketplace_sales_runs WHERE company_id = ?",
                    (cid,),
                )
            }
            periods = sorted(
                {*newest, *marketplace}, key=lambda item: (item[2:], item[:2]), reverse=True
            )
            selected_periods = periods[: max(0, limit)]
            if chosen in periods and chosen not in selected_periods:
                selected_periods.append(chosen)
            summaries = {
                period: read_saved(
                    SalesReconSummary,
                    str(
                        conn.execute(
                            "SELECT summary_json FROM sales_recon_runs WHERE rowid = ?",
                            (newest[period]["run_row"],),
                        ).fetchone()[0]
                    ),
                    "sales month",
                )
                for period in selected_periods
                if period in newest
            }
        months: list[WorkspaceSalesMonth] = []
        for period in selected_periods:
            found: dict[str, Any] = {"return_period": period}
            summary = summaries.get(period)
            if summary is not None:
                found.update(
                    exceptions=summary.exceptions,
                    outward_lines=summary.outward_lines,
                    cod_pending_total=_q(summary.cod_pending_total),
                    weight_discrepancy_total=_q(summary.weight_discrepancy_total),
                )
            if period in marketplace:
                status = self.get_period_marketplace_status(period, company_id=cid)
                found.update(
                    marketplace_problems=tuple(status["problems"]),
                    marketplace_channels=tuple(
                        str(item["channel"]) for item in status["channels"]
                    ),
                )
            months.append(WorkspaceSalesMonth(**found))
        return months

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



    def _insert_sales_recon_with_conn(
        self,
        conn: sqlite3.Connection,
        summary: SalesReconSummary,
        *,
        cid: str,
        period: str,
        recon_date: date,
        seller_state: str,
        actor: str,
        now: str,
    ) -> WorkspaceSalesSnapshot:
        run_id = _new_id("SAL")
        bank_net = ZERO
        for posting in summary.trial_balance:
            if posting.account == "Bank_Account":
                bank_net += posting.dr - posting.cr
        bank_received = _q(bank_net)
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
        period = normalize_return_period(return_period) or date_to_return_period(recon_date)
        with self._db._write_tx() as conn:
            cid = self._db._resolve_company_id(conn, company_id)
            return self._insert_sales_recon_with_conn(
                conn,
                summary,
                cid=cid,
                period=period,
                recon_date=recon_date,
                seller_state=seller_state,
                actor=actor,
                now=now,
            )

    def _make_credit_note_registry(
        self,
        conn: sqlite3.Connection,
        company_id: str,
        fy_start: int,
    ) -> Callable[[str, date, bool], tuple[str, date, bool]]:
        """Return a durable credit-note number/date resolver bound to one write connection."""

        def _registry(
            note_key: str,
            cn_date: date,
            date_is_estimated: bool,
        ) -> tuple[str, date, bool]:
            now = _now_iso()
            row = conn.execute(
                """
                SELECT credit_note_no, note_date, date_is_estimated
                FROM sales_credit_note_numbers
                WHERE company_id = ? AND note_key = ?
                """,
                (company_id, note_key),
            ).fetchone()
            if row is not None:
                stored_no = str(row["credit_note_no"])
                try:
                    stored_date = date.fromisoformat(str(row["note_date"]))
                except ValueError:
                    stored_date = cn_date
                stored_estimated = bool(int(row["date_is_estimated"] or 0))
                if date_is_estimated:
                    return stored_no, stored_date, stored_estimated
                if stored_date != cn_date or stored_estimated:
                    conn.execute(
                        """
                        UPDATE sales_credit_note_numbers
                        SET note_date = ?, date_is_estimated = 0, updated_at = ?
                        WHERE company_id = ? AND note_key = ?
                        """,
                        (cn_date.isoformat(), now, company_id, note_key),
                    )
                return stored_no, cn_date, False

            financial_year = date_to_indian_fy(cn_date, fy_start_month=fy_start)
            number = ""
            for _attempt in range(10000):
                number = self._allocate_cn_rows(
                    conn, company_id, financial_year, 1, "CN"
                )[0]
                clash = conn.execute(
                    """
                    SELECT 1 FROM sales_credit_note_numbers
                    WHERE company_id = ? AND credit_note_no = ?
                    """,
                    (company_id, number),
                ).fetchone()
                if clash is None:
                    break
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
                    number,
                    cn_date.isoformat(),
                    1 if date_is_estimated else 0,
                    now,
                ),
            )
            return number, cn_date, date_is_estimated

        return _registry

    def _apply_order_fix(
        self,
        order: ShopifyOrder,
        fix_row: sqlite3.Row | None,
        wildcard_export_choice: str,
    ) -> ShopifyOrder:
        """Apply saved founder fixes on top of the uploaded order without mutating storage."""
        updates: dict[str, Any] = {}
        if fix_row is not None:
            buyer_state = str(fix_row["buyer_state"] or "").strip()
            if buyer_state:
                updates["buyer_state"] = buyer_state
            raw_gstin = fix_row["buyer_gstin"]
            if raw_gstin is not None:
                updates["buyer_gstin"] = str(raw_gstin)
            choice = str(fix_row["export_choice"] or "").strip()
            if choice:
                updates["export_choice"] = choice
            updates.update({name: True for name in _YES_NO_ANSWERS if int(fix_row[name] or 0)})
            refund_item = str(fix_row["refund_item"] or "").strip()
            if refund_item:
                updates["refund_item"] = refund_item
        if wildcard_export_choice and "export_choice" not in updates:
            country = normalize_country(order.shipping_country)
            is_foreign = bool(country) and country != "IN"
            if is_foreign and not order.export_choice.strip():
                updates["export_choice"] = wildcard_export_choice
        if not updates:
            return order
        return order.model_copy(update=updates)

    def _recalculate_periods_conn(
        self,
        conn: sqlite3.Connection,
        cid: str,
        periods: Iterable[str],
        *,
        actor: str = "founder",
        seller_state: str | None = None,
        recon_date: date | None = None,
        require_orders: bool = True,
    ) -> tuple[dict[str, SalesReconSummary], dict[str, int], list[str]]:
        normalized: list[str] = []
        seen: set[str] = set()
        for raw in periods:
            period = normalize_return_period(str(raw))
            if period and period not in seen:
                seen.add(period)
                normalized.append(period)
        normalized.sort(key=_period_sort_key)
        if not normalized:
            return {}, {}, []

        override_rows = conn.execute(
            "SELECT * FROM sku_hsn_overrides WHERE company_id = ?", (cid,)
        ).fetchall()
        overrides_map = {
            str(row["sku_norm"]): _row_to_sku_override(row) for row in override_rows
        }
        fix_rows = conn.execute(
            "SELECT * FROM sales_order_fixes WHERE company_id = ?", (cid,)
        ).fetchall()
        ext_inv_rows = conn.execute(
            "SELECT * FROM sales_invoice_mappings WHERE company_id = ?", (cid,)
        ).fetchall()
        ext_inv_by_key: dict[str, sqlite3.Row] = {
            str(row["order_key"]).upper(): row for row in ext_inv_rows
        }
        fixes_by_key: dict[str, sqlite3.Row] = {}
        wildcard_row: sqlite3.Row | None = None
        for row in fix_rows:
            key = str(row["order_key"])
            if key == "*":
                wildcard_row = row
            else:
                fixes_by_key[key.upper()] = row
        wildcard_export = (
            str(wildcard_row["export_choice"] or "").strip()
            if wildcard_row is not None
            else ""
        )
        effective_seller_state = (seller_state or "").strip()
        if not effective_seller_state:
            effective_seller_state = self._db._read_brand_profile(
                conn, company_id=cid
            ).brand_state
        fy_start = self._db._read_company_fy_start(conn, cid)
        registry = self._make_credit_note_registry(conn, cid, fy_start)

        summaries: dict[str, SalesReconSummary] = {}
        order_counts: dict[str, int] = {}
        processed: list[str] = []
        for period in normalized:
            order_rows = conn.execute(
                """
                SELECT order_json FROM sales_orders
                WHERE company_id = ? AND return_period = ?
                ORDER BY order_key ASC
                """,
                (cid, period),
            ).fetchall()
            if require_orders and not order_rows:
                continue
            period_orders: list[ShopifyOrder] = []
            for row in order_rows:
                order = read_saved(ShopifyOrder, str(row["order_json"]), "order")
                key = normalize_order_id(order.order_id)
                ext_row = ext_inv_by_key.get(key)
                if ext_row is not None:
                    ext_updates: dict[str, Any] = {
                        "external_invoice_no": str(ext_row["invoice_number"] or "").strip(),
                        "external_invoice_source": str(ext_row["source_app"] or "").strip(),
                    }
                    raw_ext_dt = str(ext_row["invoice_date"] or "").strip()
                    if raw_ext_dt:
                        try:
                            ext_updates["external_invoice_date"] = date.fromisoformat(raw_ext_dt[:10])
                        except ValueError:
                            pass
                    raw_ext_cn = str(ext_row["credit_note_no"] or "").strip()
                    if raw_ext_cn:
                        ext_updates["external_credit_note_no"] = raw_ext_cn
                    raw_ext_cn_dt = str(ext_row["credit_note_date"] or "").strip()
                    if raw_ext_cn_dt:
                        try:
                            ext_updates["external_credit_note_date"] = date.fromisoformat(raw_ext_cn_dt[:10])
                        except ValueError:
                            pass
                    ext_gstin = str(ext_row["buyer_gstin"] or "").strip().upper()
                    if ext_gstin and not order.buyer_gstin.strip():
                        ext_updates["buyer_gstin"] = ext_gstin
                    order = order.model_copy(update=ext_updates)
                order = self._apply_order_fix(
                    order, fixes_by_key.get(key), wildcard_export
                )
                period_orders.append(order)
            shipment_rows = conn.execute(
                """
                SELECT shipment_json FROM sales_shipments
                WHERE company_id = ? AND return_period = ?
                ORDER BY order_key ASC
                """,
                (cid, period),
            ).fetchall()
            settlement_rows = conn.execute(
                """
                SELECT settlement_json FROM sales_settlements
                WHERE company_id = ? AND return_period = ?
                ORDER BY entity_key ASC
                """,
                (cid, period),
            ).fetchall()
            period_shipments: list[ShiprocketShipment] = []
            for row in shipment_rows:
                period_shipments.append(
                    read_saved(ShiprocketShipment, str(row["shipment_json"]), "parcel")
                )
            period_settlements: list[RazorpaySettlement] = []
            for row in settlement_rows:
                period_settlements.append(
                    read_saved(RazorpaySettlement, str(row["settlement_json"]), "payment")
                )
            effective_recon_date = recon_date
            if effective_recon_date is None:
                stored_run = conn.execute(
                    """
                    SELECT recon_date FROM sales_recon_runs
                    WHERE company_id = ? AND return_period = ?
                    ORDER BY rowid DESC LIMIT 1
                    """,
                    (cid, period),
                ).fetchone()
                if stored_run is not None:
                    try:
                        effective_recon_date = date.fromisoformat(
                            str(stored_run["recon_date"])
                        )
                    except ValueError:
                        effective_recon_date = None
            if effective_recon_date is None:
                year = int(period[2:])
                month = int(period[:2])
                effective_recon_date = date(
                    year, month, calendar.monthrange(year, month)[1]
                )
            summary = reconcile_d2c_sales(
                orders=period_orders,
                shipments=period_shipments,
                settlements=period_settlements,
                seller_state=effective_seller_state,
                recon_date=effective_recon_date,
                sku_overrides=overrides_map,
                credit_note_registry=registry,
            )
            self._insert_sales_recon_with_conn(
                conn,
                summary,
                cid=cid,
                period=period,
                recon_date=effective_recon_date,
                seller_state=effective_seller_state,
                actor=actor,
                now=_now_iso(),
            )
            summaries[period] = summary
            order_counts[period] = len(period_orders)
            processed.append(period)
        return summaries, order_counts, processed

    def recalculate_sales_months(
        self,
        periods: Iterable[str] | None = None,
        *,
        company_id: str | None = None,
        actor: str = "founder",
    ) -> dict[str, SalesReconSummary]:
        """Recalculate stored months without a new upload; months without orders stay alone."""
        with self._db._write_tx() as conn:
            cid = self._db._resolve_company_id(conn, company_id)
            if periods is None:
                rows = conn.execute(
                    """
                    SELECT DISTINCT return_period FROM sales_orders
                    WHERE company_id = ?
                    """,
                    (cid,),
                ).fetchall()
                period_list = [str(row["return_period"]) for row in rows]
            elif isinstance(periods, str):
                period_list = [periods]
            else:
                period_list = [str(period) for period in periods]
            summaries, _counts, _processed = self._recalculate_periods_conn(
                conn,
                cid,
                period_list,
                actor=actor,
                require_orders=True,
            )
            return summaries

    def _newest_sales_summaries(
        self, conn: sqlite3.Connection, company_id: str
    ) -> list[SalesReconSummary]:
        """The newest saved result of every sales month."""
        rows = conn.execute(
            """
            SELECT return_period, summary_json FROM sales_recon_runs
            WHERE company_id = ?
            ORDER BY rowid ASC
            """,
            (company_id,),
        ).fetchall()
        latest = {str(row["return_period"]): str(row["summary_json"]) for row in rows}
        return [read_saved(SalesReconSummary, raw, "sales month") for raw in latest.values()]

    def list_credit_notes_by_month(
        self, *, company_id: str | None = None
    ) -> dict[str, list[CreditNote]]:
        """Every credit note under the month of its own date, as list_credit_notes_for_month."""
        with self._db._connect() as conn:
            cid = self._db._resolve_company_id(conn, company_id)
            summaries = self._newest_sales_summaries(conn, cid)
        months: dict[str, dict[str, CreditNote]] = {}
        for summary in summaries:
            for note in summary.credit_notes:
                period = date_to_return_period(note.credit_note_date)
                months.setdefault(period, {})[note.credit_note_no] = note
        return {
            period: sorted(by_number.values(), key=lambda note: note.credit_note_no)
            for period, by_number in months.items()
        }

    def list_credit_notes_for_month(
        self,
        return_period: str,
        *,
        company_id: str | None = None,
    ) -> tuple[list[CreditNote], list[ReconciliationException]]:
        """The credit notes whose own date falls in this month, and the open questions about them.

        The order can be from an earlier month, so every saved sales month is read.
        """
        period = normalize_return_period(return_period)
        if not period:
            raise ValueError("return_period must be MMYYYY (e.g. '122026').")
        with self._db._connect() as conn:
            cid = self._db._resolve_company_id(conn, company_id)
            summaries = self._newest_sales_summaries(conn, cid)
        by_number: dict[str, CreditNote] = {}
        questions: list[ReconciliationException] = []
        for summary in summaries:
            due = [
                note
                for note in summary.credit_notes
                if date_to_return_period(note.credit_note_date) == period
            ]
            by_number.update({note.credit_note_no: note for note in due})
            orders = {note.original_order_id for note in due}
            questions += [
                problem
                for problem in summary.exceptions
                if problem.code in CREDIT_NOTE_QUESTION_CODES
                and problem.metadata.get("order_id") in orders
            ]
        return sorted(by_number.values(), key=lambda note: note.credit_note_no), questions

    def _order_refund_gross_on_conn(
        self,
        conn: sqlite3.Connection,
        company_id: str,
        order_key: str,
    ) -> Decimal:
        total = ZERO
        rows = conn.execute(
            "SELECT settlement_json FROM sales_settlements WHERE company_id = ?",
            (company_id,),
        ).fetchall()
        for row in rows:
            settlement = read_saved(RazorpaySettlement, str(row["settlement_json"]), "payment")
            if settlement.transaction_type != "refund":
                continue
            if normalize_order_id(settlement.order_id) != order_key:
                continue
            if settlement.gross_amount > ZERO:
                total = _q(total + settlement.gross_amount)
        return total

    def save_sales_order_fixes(
        self,
        req: SalesOrderFixRequest,
        *,
        company_id: str | None = None,
        actor: str = "founder",
    ) -> tuple[int, list[str], dict[str, SalesReconSummary]]:
        """Validate and persist order fixes, then recalculate every affected month."""
        now = _now_iso()
        cid = ""
        affected: set[str] = set()
        with self._db._write_tx() as conn:
            cid = self._db._resolve_company_id(
                conn, req.company_id if req.company_id is not None else company_id
            )
            override_rows = conn.execute(
                "SELECT * FROM sku_hsn_overrides WHERE company_id = ?", (cid,)
            ).fetchall()
            overrides_map = {
                str(row["sku_norm"]): _row_to_sku_override(row) for row in override_rows
            }
            fix_rows = conn.execute(
                "SELECT * FROM sales_order_fixes WHERE company_id = ?", (cid,)
            ).fetchall()
            state: dict[str, dict[str, Any]] = {}
            for row in fix_rows:
                key = str(row["order_key"])
                state[key] = {
                    "buyer_state": str(row["buyer_state"] or ""),
                    "buyer_gstin": (
                        None
                        if row["buyer_gstin"] is None
                        else str(row["buyer_gstin"])
                    ),
                    "export_choice": str(row["export_choice"] or ""),
                    **{name: bool(int(row[name] or 0)) for name in _YES_NO_ANSWERS},
                    "refund_item": str(row["refund_item"] or ""),
                }
            touched: set[str] = set()
            for fix in req.fixes:
                raw_order = fix.order_id.strip()
                if not raw_order:
                    raise ValueError("An order fix needs an order number.")
                if raw_order == "*":
                    if (
                        fix.buyer_state.strip()
                        or fix.buyer_gstin is not None
                        or fix.no_buyer_gstin
                        or any(getattr(fix, name) is not None for name in _YES_NO_ANSWERS)
                        or fix.refund_item.strip()
                        or fix.clear
                    ):
                        raise ValueError("Order * only accepts an export choice.")
                    choice = fix.export_choice.strip().lower()
                    if choice not in {"with_tax", "without_tax"}:
                        raise ValueError(
                            "Order * needs an export choice: 'with_tax' or 'without_tax'."
                        )
                    current = state.setdefault(
                        "*",
                        {
                            "buyer_state": "",
                            "buyer_gstin": None,
                            "export_choice": "",
                            **dict.fromkeys(_YES_NO_ANSWERS, False),
                            "refund_item": "",
                        },
                    )
                    current["export_choice"] = choice
                    touched.add("*")
                    continue

                key = normalize_order_id(raw_order)
                if not key:
                    raise ValueError(f"Order '{fix.order_id}' has no order number.")
                order_row = conn.execute(
                    """
                    SELECT order_json FROM sales_orders
                    WHERE company_id = ? AND order_key = ?
                    ORDER BY rowid DESC LIMIT 1
                    """,
                    (cid, key),
                ).fetchone()
                if order_row is None:
                    raise ValueError(
                        f"Order {raw_order} was not found in this company's uploaded orders."
                    )
                try:
                    order = ShopifyOrder.model_validate_json(str(order_row["order_json"]))
                except ValueError as exc:
                    raise ValueError(
                        f"Order {raw_order} could not be read: {exc}"
                    ) from exc
                period_rows = conn.execute(
                    """
                    SELECT DISTINCT return_period FROM sales_orders
                    WHERE company_id = ? AND order_key = ?
                    """,
                    (cid, key),
                ).fetchall()
                period_keys = [str(row["return_period"]) for row in period_rows]
                if fix.clear:
                    state.pop(key, None)
                    touched.add(key)
                    affected.update(period_keys)
                    continue

                current = state.get(
                    key,
                    {
                        "buyer_state": "",
                        "buyer_gstin": None,
                        "export_choice": "",
                        **dict.fromkeys(_YES_NO_ANSWERS, False),
                        "refund_item": "",
                    },
                )
                raw_state = fix.buyer_state.strip()
                if raw_state:
                    normalized_state = _normalize_gst_state(raw_state)
                    if normalized_state not in VALID_STATE_CODES:
                        raise ValueError(
                            f"Order {raw_order}: '{fix.buyer_state}' is not an Indian "
                            "state or union territory."
                        )
                    current["buyer_state"] = normalized_state
                if (
                    fix.no_buyer_gstin
                    and fix.buyer_gstin is not None
                    and fix.buyer_gstin.strip()
                ):
                    raise ValueError(
                        f"Order {raw_order}: choose either a customer GST number or "
                        "that the customer has no GST number."
                    )
                if fix.no_buyer_gstin:
                    current["buyer_gstin"] = ""
                elif fix.buyer_gstin is not None and fix.buyer_gstin.strip():
                    gstin = fix.buyer_gstin.strip().upper()
                    gstin_check = validate_gstin(gstin)
                    if not gstin_check.valid:
                        raise ValueError(
                            f"Order {raw_order}: the customer's GST number {gstin} is not "
                            f"right. {gstin_check.error}"
                        )
                    current["buyer_gstin"] = gstin
                choice = fix.export_choice.strip().lower()
                if choice and choice not in {"with_tax", "without_tax"}:
                    raise ValueError(
                        f"Order {raw_order}: export choice must be 'with_tax' or "
                        "'without_tax'."
                    )
                if choice:
                    current["export_choice"] = choice
                if fix.zero_gst_confirmed and fix.gst_in_price:
                    raise ValueError(
                        f"Order {raw_order}: choose either that the products are tax free "
                        "or that GST is due."
                    )
                if fix.zero_gst_confirmed is not None:
                    current["zero_gst_confirmed"] = bool(fix.zero_gst_confirmed)
                    if fix.zero_gst_confirmed:
                        current["gst_in_price"] = False
                if fix.gst_in_price is not None:
                    if fix.gst_in_price:
                        unknown = products_with_unknown_rate(order, overrides_map)
                        if unknown:
                            names = " and ".join(f'"{title}"' for title in unknown)
                            raise ValueError(
                                f"Order {raw_order}: Lemon does not know the GST rate of "
                                f"{names} yet. Save its tax code and GST rate first."
                            )
                        current["zero_gst_confirmed"] = False
                    current["gst_in_price"] = bool(fix.gst_in_price)
                if fix.charged_gst_confirmed is not None:
                    current["charged_gst_confirmed"] = bool(fix.charged_gst_confirmed)
                raw_refund = fix.refund_item.strip()
                if raw_refund:
                    if raw_refund == "*":
                        current["refund_item"] = "*"
                    else:
                        target_key = _normalize_product_key_value(raw_refund)
                        matched_idx = next(
                            (
                                idx
                                for idx, line in enumerate(order.lines)
                                if product_key(line.sku, line.title) == target_key
                            ),
                            None,
                        )
                        if matched_idx is None:
                            raise ValueError(
                                f"Order {raw_order}: item '{raw_refund}' is not in this order."
                            )
                        answered = {
                            key_name: value
                            for key_name, value in current.items()
                            if key_name
                            in ("zero_gst_confirmed", "gst_in_price", "export_choice")
                        }
                        line_value, shipping_value, tolerance = value_of_product_and_shipping(
                            order.model_copy(update={**answered, "refund_item": target_key}),
                            target_key,
                            overrides_map,
                        )
                        refund_total = (
                            _q(order.refunded_amount)
                            if order.refunded_amount > ZERO
                            else self._order_refund_gross_on_conn(conn, cid, key)
                        )
                        if refund_total > line_value + shipping_value + tolerance:
                            shipping_text = (
                                f" plus shipping Rs {shipping_value}" if shipping_value else ""
                            )
                            raise ValueError(
                                f"Order {raw_order}: refund Rs {refund_total} is larger "
                                f"than the item's value with tax Rs {line_value}{shipping_text}."
                            )
                        current["refund_item"] = target_key
                state[key] = current
                touched.add(key)
                affected.update(period_keys)

            for key in touched:
                if key not in state:
                    conn.execute(
                        "DELETE FROM sales_order_fixes WHERE company_id = ? AND order_key = ?",
                        (cid, key),
                    )
                    continue
                cur = state[key]
                conn.execute(
                    """
                    INSERT INTO sales_order_fixes (
                        company_id, order_key, buyer_state, buyer_gstin,
                        export_choice, zero_gst_confirmed, gst_in_price,
                        charged_gst_confirmed, refund_item, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(company_id, order_key) DO UPDATE SET
                        buyer_state = excluded.buyer_state,
                        buyer_gstin = excluded.buyer_gstin,
                        export_choice = excluded.export_choice,
                        zero_gst_confirmed = excluded.zero_gst_confirmed,
                        gst_in_price = excluded.gst_in_price,
                        charged_gst_confirmed = excluded.charged_gst_confirmed,
                        refund_item = excluded.refund_item,
                        updated_at = excluded.updated_at
                    """,
                    (
                        cid,
                        key,
                        str(cur["buyer_state"]),
                        cur["buyer_gstin"],
                        str(cur["export_choice"]),
                        *(int(bool(cur[name])) for name in _YES_NO_ANSWERS),
                        str(cur["refund_item"]),
                        now,
                    ),
                )
            if "*" in touched:
                all_order_rows = conn.execute(
                    "SELECT return_period, order_json FROM sales_orders WHERE company_id = ?",
                    (cid,),
                ).fetchall()
                for row in all_order_rows:
                    order = read_saved(ShopifyOrder, str(row["order_json"]), "order")
                    country = normalize_country(order.shipping_country)
                    if country and country != "IN":
                        affected.add(str(row["return_period"]))
            self._db._insert_audit(
                conn,
                company_id=cid,
                entity_type="sales_order_fix",
                entity_id=cid,
                action="sales_order_fixes_saved",
                actor=actor,
                detail=f"Saved {len(req.fixes)} order fix(es).",
                created_at=now,
            )
        summaries = (
            self.recalculate_sales_months(
                sorted(affected, key=_period_sort_key),
                company_id=cid,
                actor=actor,
            )
            if affected
            else {}
        )
        return (
            len(req.fixes),
            sorted(summaries.keys(), key=_period_sort_key),
            summaries,
        )

    def list_sales_order_fixes(
        self,
        *,
        company_id: str | None = None,
    ) -> list[dict[str, Any]]:
        with self._db._connect() as conn:
            cid = self._db._resolve_company_id(conn, company_id)
            rows = conn.execute(
                """
                SELECT * FROM sales_order_fixes
                WHERE company_id = ?
                ORDER BY order_key ASC
                """,
                (cid,),
            ).fetchall()
            order_keys_by_id: dict[str, str] = {}
            order_rows = conn.execute(
                """
                SELECT order_key, order_json FROM sales_orders
                WHERE company_id = ?
                ORDER BY rowid DESC
                """,
                (cid,),
            ).fetchall()
            for order_row in order_rows:
                key = str(order_row["order_key"])
                if key in order_keys_by_id:
                    continue
                try:
                    order = ShopifyOrder.model_validate_json(
                        str(order_row["order_json"])
                    )
                    order_keys_by_id[key] = order.order_id
                except ValueError:
                    order_keys_by_id[key] = key
        fixes: list[dict[str, Any]] = []
        for row in rows:
            key = str(row["order_key"])
            display_id = "*" if key == "*" else order_keys_by_id.get(key, f"#{key}")
            fixes.append(_fix_row_to_dict(row, order_id=display_id))
        return fixes

    def list_sales_orders_for_ui(
        self,
        return_period: str = "",
        order_ids: Sequence[str] | None = None,
        *,
        company_id: str | None = None,
    ) -> list[dict[str, Any]]:
        period = normalize_return_period(return_period or None)
        if order_ids is not None and len(order_ids) > 200:
            raise ValueError("Please ask for at most 200 orders at once.")
        with self._db._connect() as conn:
            cid = self._db._resolve_company_id(conn, company_id)
            override_rows = conn.execute(
                "SELECT * FROM sku_hsn_overrides WHERE company_id = ?", (cid,)
            ).fetchall()
            overrides_map = {
                str(row["sku_norm"]): _row_to_sku_override(row) for row in override_rows
            }
            fix_rows = conn.execute(
                "SELECT * FROM sales_order_fixes WHERE company_id = ?", (cid,)
            ).fetchall()
            fixes_by_key = {
                str(row["order_key"]): row
                for row in fix_rows
                if str(row["order_key"]) != "*"
            }
            wildcard_row = next(
                (row for row in fix_rows if str(row["order_key"]) == "*"), None
            )
            wildcard_choice = (
                str(wildcard_row["export_choice"] or "").strip()
                if wildcard_row is not None
                else ""
            )
            wildcard_updated = (
                str(wildcard_row["updated_at"] or "")
                if wildcard_row is not None
                else ""
            )
            query = (
                "SELECT return_period, order_key, order_json FROM sales_orders "
                "WHERE company_id = ?"
            )
            params: list[Any] = [cid]
            if period:
                query += " AND return_period = ?"
                params.append(period)
            query += " ORDER BY rowid DESC"
            rows = conn.execute(query, tuple(params)).fetchall()

        order_by_key: dict[str, ShopifyOrder] = {}
        for row in rows:
            key = str(row["order_key"])
            if key in order_by_key:
                continue
            order_by_key[key] = read_saved(ShopifyOrder, str(row["order_json"]), "order")

        def _effective_fix(
            key: str, order: ShopifyOrder
        ) -> dict[str, Any] | None:
            row = fixes_by_key.get(key)
            country = normalize_country(order.shipping_country)
            is_foreign = bool(country) and country != "IN"
            wildcard_applies = bool(wildcard_choice) and is_foreign
            if row is None and not wildcard_applies:
                return None
            if row is not None:
                fix_dict = _fix_row_to_dict(row, order_id=order.order_id)
                if wildcard_applies and not fix_dict["export_choice"]:
                    fix_dict["export_choice"] = wildcard_choice
                return fix_dict
            return {
                "order_id": order.order_id,
                "buyer_state": "",
                "buyer_gstin": None,
                "no_buyer_gstin": False,
                "export_choice": wildcard_choice,
                **dict.fromkeys(_YES_NO_ANSWERS, False),
                "refund_item": "",
                "updated_at": wildcard_updated,
            }

        def _build_card(key: str, order: ShopifyOrder) -> dict[str, Any]:
            item_parts: list[str] = []
            item_options: list[dict[str, str | None]] = []
            rate_texts = line_rate_texts(order, overrides_map)
            for idx, line in enumerate(order.lines):
                title = line.title.strip() or line.sku.strip() or "Item"
                qty = line.quantity if line.quantity > ZERO else Decimal("1")
                item_parts.append(f"{title} x{_qty_label(qty)}")
                item_options.append(
                    {
                        "product_key": product_key(line.sku, line.title),
                        "title": title,
                        "amount": str(
                            _q(order_line_value_with_tax(order, idx, overrides_map))
                        ),
                        "charged_rate_pct": rate_texts[idx][0],
                        "known_rate_pct": rate_texts[idx][1],
                    }
                )
            return {
                "order_id": order.order_id,
                "order_date": order.order_date.isoformat(),
                "customer": order.buyer_name,
                "buyer_state": order.buyer_state,
                "shipping_country": order.shipping_country,
                "buyer_gstin": order.buyer_gstin,
                "total": str(_q(order.total)),
                "taxes": str(_q(order.taxes)),
                "items": ", ".join(item_parts),
                "item_options": item_options,
                "refunded_amount": str(_q(order.refunded_amount)),
                "fix": _effective_fix(key, order),
            }

        if order_ids is not None:
            result: list[dict[str, Any]] = []
            seen: set[str] = set()
            for raw in order_ids:
                key = normalize_order_id(raw)
                if not key or key in seen:
                    continue
                seen.add(key)
                order = order_by_key.get(key)
                if order is None:
                    continue
                result.append(_build_card(key, order))
            return result

        cards: list[tuple[str, dict[str, Any]]] = []
        for key, order in order_by_key.items():
            if _effective_fix(key, order) is None:
                continue
            cards.append((order.order_date.isoformat(), _build_card(key, order)))
        cards.sort(key=lambda item: (item[0], item[1]["order_id"]))
        return [card for _date, card in cards]

    def get_sales_products(
        self,
        return_period: str = "",
        *,
        company_id: str | None = None,
    ) -> list[SalesProduct]:
        period = normalize_return_period(return_period or None)
        with self._db._connect() as conn:
            cid = self._db._resolve_company_id(conn, company_id)
            profile = self._db._read_brand_profile(conn, company_id=cid)
            override_rows = conn.execute(
                "SELECT * FROM sku_hsn_overrides WHERE company_id = ?", (cid,)
            ).fetchall()
            overrides_map = {
                str(row["sku_norm"]): _row_to_sku_override(row) for row in override_rows
            }
            query = (
                "SELECT order_key, order_json FROM sales_orders WHERE company_id = ?"
            )
            params: list[Any] = [cid]
            if period:
                query += " AND return_period = ?"
                params.append(period)
            query += " ORDER BY rowid ASC"
            rows = conn.execute(query, tuple(params)).fetchall()
        orders_by_key: dict[str, ShopifyOrder] = {}
        for row in rows:
            orders_by_key[str(row["order_key"])] = read_saved(
                ShopifyOrder, str(row["order_json"]), "order"
            )
        return list_sales_products(
            list(orders_by_key.values()),
            overrides_map,
            aato_inr=profile.prior_fy_turnover_inr,
        )

    def periods_containing_products(
        self,
        product_keys: Iterable[str] | str,
        *,
        company_id: str | None = None,
    ) -> list[str]:
        if isinstance(product_keys, str):
            key_source: Iterable[str] = [product_keys]
        else:
            key_source = product_keys
        keys = {
            _normalize_product_key_value(key)
            for key in key_source
            if str(key).strip()
        }
        if not keys:
            return []
        with self._db._connect() as conn:
            cid = self._db._resolve_company_id(conn, company_id)
            rows = conn.execute(
                "SELECT return_period, order_json FROM sales_orders WHERE company_id = ?",
                (cid,),
            ).fetchall()
        periods: set[str] = set()
        for row in rows:
            order = read_saved(ShopifyOrder, str(row["order_json"]), "order")
            if any(
                product_key(line.sku, line.title) in keys for line in order.lines
            ):
                periods.add(str(row["return_period"]))
        return sorted(periods, key=_period_sort_key)

    def merge_sales_orders_and_reconcile(
        self,
        *,
        orders: list[ShopifyOrder],
        shipments: list[ShiprocketShipment],
        settlements: list[RazorpaySettlement],
        seller_state: str,
        recon_date: date,
        explicit_return_period: str | None = None,
        company_id: str | None = None,
        actor: str = "founder",
        replace_old_months: bool = False,
    ) -> tuple[str, list[str], dict[str, int], dict[str, SalesReconSummary]]:
        """Upsert uploaded sales rows by order key and re-reconcile every affected month."""
        norm_explicit = normalize_return_period(explicit_return_period)
        fallback_period = norm_explicit or date_to_return_period(recon_date)
        upload_entries: dict[str, tuple[str, ShopifyOrder]] = {}
        for idx, order in enumerate(orders, start=1):
            key = normalize_order_id(order.order_id) or f"ORDER-{idx:04d}"
            if (
                order.order_date_valid
                and not order.date_parse_error
                and order.order_date >= date(2017, 7, 1)
            ):
                period = date_to_return_period(order.order_date)
            else:
                period = fallback_period
            upload_entries[key] = (period, order)
        uploaded_periods = [period for period, _ in upload_entries.values()]
        uploaded_primary = (
            max(uploaded_periods, key=_period_sort_key)
            if uploaded_periods
            else fallback_period
        )
        now = _now_iso()
        summaries: dict[str, SalesReconSummary] = {}
        orders_merged: dict[str, int] = {}
        with self._db._write_tx() as conn:
            cid = self._db._resolve_company_id(conn, company_id)
            upload_counts: dict[str, int] = {}
            for upload_period, _upload_order in upload_entries.values():
                upload_counts[upload_period] = upload_counts.get(upload_period, 0) + 1
            if not replace_old_months:
                old_uploads: list[tuple[str, int, int]] = []
                for candidate_period in sorted(upload_counts, key=_period_sort_key):
                    run_row = conn.execute(
                        """
                        SELECT summary_json FROM sales_recon_runs
                        WHERE company_id = ? AND return_period = ?
                        ORDER BY rowid DESC LIMIT 1
                        """,
                        (cid, candidate_period),
                    ).fetchone()
                    if run_row is None:
                        continue
                    order_count_row = conn.execute(
                        """
                        SELECT COUNT(*) FROM sales_orders
                        WHERE company_id = ? AND return_period = ?
                        """,
                        (cid, candidate_period),
                    ).fetchone()
                    if order_count_row is not None and int(order_count_row[0]) > 0:
                        continue
                    existing_orders = 0
                    try:
                        raw_summary = json.loads(str(run_row["summary_json"]))
                        if isinstance(raw_summary, dict):
                            existing_orders = int(raw_summary.get("total_orders", 0))
                    except (json.JSONDecodeError, TypeError, ValueError):
                        existing_orders = 0
                    old_uploads.append(
                        (
                            candidate_period,
                            existing_orders,
                            upload_counts[candidate_period],
                        )
                    )
                if old_uploads:
                    months = [period for period, _old, _new in old_uploads]
                    message = " ".join(
                        f"{_full_month_label(period)} was saved by an older Lemon "
                        f"version with {existing_orders} orders. This upload has "
                        f"{upload_orders} orders for that month and would replace it. "
                        "Upload the full month, or confirm that you want to replace it."
                        for period, existing_orders, upload_orders in old_uploads
                    )
                    raise OldMonthWouldBeReplacedError(months, message)
            existing_rows = conn.execute(
                "SELECT return_period, order_key, order_json FROM sales_orders WHERE company_id = ?",
                (cid,),
            ).fetchall()
            order_period_by_key: dict[str, str] = {}
            merged_orders_by_key: dict[str, ShopifyOrder] = {}
            for row in existing_rows:
                key = str(row["order_key"])
                order_period_by_key[key] = str(row["return_period"])
                merged_orders_by_key[key] = read_saved(
                    ShopifyOrder, str(row["order_json"]), "order"
                )

            affected_periods: set[str] = set()
            for key, (period, order) in upload_entries.items():
                conn.execute(
                    "DELETE FROM sales_shipments WHERE company_id = ? AND order_key = ? AND return_period != ?",
                    (cid, key, period),
                )
                store_sales_order(conn, cid, period, key, order, now)
                order_period_by_key[key] = period
                merged_orders_by_key[key] = order
                affected_periods.add(period)

            ref_index = OrderReferenceIndex(list(merged_orders_by_key.values()))
            for idx, ship in enumerate(shipments, start=1):
                key = normalize_order_id(ship.order_id)
                if not key:
                    awb_key = ship.awb.strip().upper()
                    key = awb_key or f"AWB-{idx:04d}"
                # The parcel a customer sends back must not wipe the delivery and its COD payout.
                if ship.is_customer_return and conn.execute(
                    "SELECT 1 FROM sales_shipments WHERE company_id = ? AND order_key = ?",
                    (cid, key),
                ).fetchone():
                    continue
                ship_period: str | None = order_period_by_key.get(key)
                if ship_period is None:
                    dates = [
                        dt
                        for dt in (
                            ship.dispatch_date,
                            ship.rto_delivered_date,
                            ship.remittance_date,
                        )
                        if dt is not None and dt >= date(2017, 7, 1)
                    ]
                    ship_period = (
                        date_to_return_period(max(dates))
                        if dates
                        else uploaded_primary
                    )
                # Live API order lists omit COD remittance & freight unless enriched; never erase
                # previously saved COD payouts or freight charges when live_sync re-syncs the parcel.
                merged_ship = ship
                if actor == "live_sync":
                    prev_ship_row = conn.execute(
                        """
                        SELECT shipment_json FROM sales_shipments
                        WHERE company_id = ? AND return_period = ? AND order_key = ?
                        """,
                        (cid, ship_period, key),
                    ).fetchone()
                    if prev_ship_row is not None:
                        prev_ship = read_saved(
                            ShiprocketShipment, str(prev_ship_row["shipment_json"]), "shipment"
                        )
                        ship_updates: dict[str, object] = {}
                        if (
                            merged_ship.cod_remitted_amount == ZERO
                            and prev_ship.cod_remitted_amount > ZERO
                        ):
                            ship_updates["cod_remitted_amount"] = prev_ship.cod_remitted_amount
                        if not merged_ship.remittance_utr.strip() and prev_ship.remittance_utr.strip():
                            ship_updates["remittance_utr"] = prev_ship.remittance_utr
                        if merged_ship.remittance_date is None and prev_ship.remittance_date is not None:
                            ship_updates["remittance_date"] = prev_ship.remittance_date
                        if merged_ship.forward_freight == ZERO and prev_ship.forward_freight > ZERO:
                            ship_updates["forward_freight"] = prev_ship.forward_freight
                        if merged_ship.rto_freight == ZERO and prev_ship.rto_freight > ZERO:
                            ship_updates["rto_freight"] = prev_ship.rto_freight
                        if (
                            merged_ship.weight_discrepancy_charge == ZERO
                            and prev_ship.weight_discrepancy_charge > ZERO
                        ):
                            ship_updates["weight_discrepancy_charge"] = (
                                prev_ship.weight_discrepancy_charge
                            )
                        if not merged_ship.courier_name.strip() and prev_ship.courier_name.strip():
                            ship_updates["courier_name"] = prev_ship.courier_name
                        if not merged_ship.awb.strip() and prev_ship.awb.strip():
                            ship_updates["awb"] = prev_ship.awb
                        if ship_updates:
                            merged_ship = merged_ship.model_copy(update=ship_updates)
                store_sales_shipment(conn, cid, ship_period, key, merged_ship, now)
                affected_periods.add(ship_period)

            for idx, settlement in enumerate(settlements, start=1):
                match = ref_index.match(settlement)
                entity_clean = settlement.entity_id.strip().upper()
                if entity_clean:
                    entity_key = entity_clean
                else:
                    order_key_norm = normalize_order_id(settlement.order_id)
                    utr_key = settlement.settlement_utr.strip().upper()
                    entity_key = (
                        f"{order_key_norm}|{utr_key}|{settlement.gross_amount}"
                        if (order_key_norm or utr_key)
                        else f"SETTLE-{idx:04d}"
                    )
                settlement_period: str | None = (
                    order_period_by_key.get(match.order_key) if match.order_key else None
                )
                if settlement_period is None:
                    if (
                        settlement.settlement_date is not None
                        and settlement.settlement_date >= date(2017, 7, 1)
                    ):
                        settlement_period = date_to_return_period(settlement.settlement_date)
                    else:
                        settlement_period = uploaded_primary
                store_sales_settlement(conn, cid, settlement_period, entity_key, settlement, now)
                affected_periods.add(settlement_period)

            summaries, orders_merged, sorted_periods = self._recalculate_periods_conn(
                conn,
                cid,
                affected_periods,
                actor=actor,
                seller_state=seller_state,
                recon_date=recon_date,
                require_orders=False,
            )

        if sorted_periods:
            primary = (
                norm_explicit
                if norm_explicit and norm_explicit in summaries
                else sorted_periods[-1]
            )
        else:
            primary = norm_explicit or fallback_period
        return primary, sorted_periods, orders_merged, summaries

    def save_bank_recon_run(
        self,
        result: BankReconResult,
        *,
        opening_balance: Decimal,
        return_period: str | None = None,
        company_id: str | None = None,
        actor: str = "founder",
    ) -> BankReconRunRecord:
        period = normalize_return_period(return_period) or date_to_return_period(
            default_today_ist()
        )
        run_id = _new_id("BNK")
        now = _now_iso()
        opening = _q(opening_balance)
        closing = _q(result.computed_closing_balance)
        with self._db._write_tx() as conn:
            cid = self._db._resolve_company_id(conn, company_id)
            conn.execute(
                """
                INSERT INTO bank_recon_runs (
                    run_id, company_id, return_period, bank_name,
                    opening_balance, closing_balance, summary_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    cid,
                    period,
                    result.bank_name.strip() or "Bank",
                    str(opening),
                    str(closing),
                    result.model_dump_json(),
                    now,
                ),
            )
            self._db._insert_audit(
                conn,
                company_id=cid,
                entity_type="bank_recon",
                entity_id=run_id,
                action="bank_recon_run_saved",
                actor=actor,
                detail=(
                    f"Saved bank recon ({period}): {result.bank_name} opening Rs {opening}, "
                    f"closing Rs {closing}, state {result.safe_end_state.value}."
                ),
                created_at=now,
            )
        return BankReconRunRecord(
            run_id=run_id,
            company_id=cid,
            return_period=period,
            bank_name=result.bank_name.strip() or "Bank",
            opening_balance=opening,
            closing_balance=closing,
            safe_end_state=result.safe_end_state,
            rows_processed=result.rows_processed,
            matched_count=result.matched_count,
            books_balanced=result.books_balanced,
            result=result,
            created_at=now,
        )

    def list_bank_recon_runs(
        self,
        *,
        company_id: str | None = None,
        return_period: str = "",
        limit: int = 20,
    ) -> list[BankReconRunRecord]:
        period = normalize_return_period(return_period)
        safe_limit = max(1, min(int(limit), 100))
        with self._db._connect() as conn:
            cid = self._db._resolve_company_id(conn, company_id)
            if period:
                rows = conn.execute(
                    """
                    SELECT * FROM bank_recon_runs
                    WHERE company_id = ? AND return_period = ?
                    ORDER BY rowid DESC LIMIT ?
                    """,
                    (cid, period, safe_limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM bank_recon_runs
                    WHERE company_id = ?
                    ORDER BY rowid DESC LIMIT ?
                    """,
                    (cid, safe_limit),
                ).fetchall()
        records: list[BankReconRunRecord] = []
        for row in rows:
            result: BankReconResult | None
            try:
                result = BankReconResult.model_validate_json(str(row["summary_json"]))
            except ValueError:
                result = None
            records.append(
                BankReconRunRecord(
                    run_id=str(row["run_id"]),
                    company_id=str(row["company_id"]),
                    return_period=str(row["return_period"]),
                    bank_name=str(row["bank_name"]),
                    opening_balance=_q(Decimal(str(row["opening_balance"]))),
                    closing_balance=_q(Decimal(str(row["closing_balance"]))),
                    safe_end_state=(
                        result.safe_end_state
                        if result is not None
                        else SafeEndState.NEEDS_REVIEW
                    ),
                    rows_processed=result.rows_processed if result is not None else 0,
                    matched_count=result.matched_count if result is not None else 0,
                    books_balanced=result.books_balanced if result is not None else False,
                    result=result,
                    created_at=str(row["created_at"]),
                )
            )
        return records

    def save_marketplace_sales_run(
        self,
        *,
        channel: str,
        return_period: str,
        summary: MultiChannelReconResult | None = None,
        outward_lines: Sequence[GSPOutwardSupplyLine] = (),
        company_id: str | None = None,
        actor: str = "founder",
        gst_problems: Sequence[ReconciliationException] = (),
        invoices_total: int | None = None,
        invoices_included: int | None = None,
        payouts: Sequence[MarketplacePayout] = (),
    ) -> MarketplaceSalesRunRecord:
        period = normalize_return_period(return_period)
        if not period:
            raise ValueError("return_period must be MMYYYY (e.g. '042026').")
        channel_clean = channel.strip().lower()
        if not channel_clean:
            raise ValueError("channel cannot be blank.")
        new_lines = list(outward_lines)
        raw_new_problem_dicts = [
            problem.model_dump(mode="json") for problem in gst_problems
        ]
        now = _now_iso()
        with self._db._write_tx() as conn:
            cid = self._db._resolve_company_id(conn, company_id)
            all_rows = conn.execute(
                """
                SELECT run_id, summary_json FROM marketplace_sales_runs
                WHERE company_id = ? AND channel = ? AND return_period = ?
                ORDER BY rowid ASC
                """,
                (cid, channel_clean, period),
            ).fetchall()
            legacy_run_ids: list[str] = []
            for candidate in all_rows:
                try:
                    candidate_summary = json.loads(str(candidate["summary_json"]))
                except json.JSONDecodeError:
                    candidate_summary = None
                if _marketplace_summary_is_legacy(candidate_summary):
                    legacy_run_ids.append(str(candidate["run_id"]))
            latest_row = conn.execute(
                """
                SELECT * FROM marketplace_sales_runs
                WHERE company_id = ? AND channel = ? AND return_period = ?
                ORDER BY rowid DESC LIMIT 1
                """,
                (cid, channel_clean, period),
            ).fetchone()

            old_lines: list[GSPOutwardSupplyLine] = []
            old_problem_dicts: list[dict[str, Any]] = []
            payouts_by_reference: dict[str, MarketplacePayout] = {}
            if latest_row is not None:
                try:
                    latest_summary_obj = json.loads(str(latest_row["summary_json"]))
                except json.JSONDecodeError:
                    latest_summary_obj = None
                if not _marketplace_summary_is_legacy(latest_summary_obj):
                    old_lines.extend(
                        read_saved(GSPOutwardSupplyLine, item, "marketplace invoice")
                        for item in read_saved_list(
                            str(latest_row["outward_lines_json"]), "marketplace month"
                        )
                    )
                    if isinstance(latest_summary_obj, dict):
                        raw_old_problems = latest_summary_obj.get("gst_problems")
                        if isinstance(raw_old_problems, list):
                            old_problem_dicts = [
                                item
                                for item in raw_old_problems
                                if isinstance(item, dict)
                            ]
                        # A later upload without a settlement file keeps the saved payouts.
                        for item in latest_summary_obj.get("payouts") or []:
                            saved = read_saved(MarketplacePayout, item, "marketplace payout")
                            payouts_by_reference[saved.reference] = saved

            sale_numbers = {
                line.doc_no.strip().upper()
                for line in [*old_lines, *new_lines]
                if not _line_is_return(line) and line.doc_no.strip()
            }

            def _prepare_return_line(
                line: GSPOutwardSupplyLine,
            ) -> GSPOutwardSupplyLine:
                if not _line_is_return(line):
                    return line
                old_number = line.doc_no.strip()
                if not old_number or old_number.upper() not in sale_numbers:
                    return line
                new_number = legal_document_number(f"CN-{old_number}")
                update: dict[str, Any] = {
                    "doc_no": new_number,
                    "invoice_number": new_number,
                }
                if line.orig_doc_no.strip().upper() != old_number.upper():
                    update["orig_doc_no"] = legal_document_number(old_number)
                return line.model_copy(update=update)

            old_lines = [_prepare_return_line(line) for line in old_lines]
            new_lines = [_prepare_return_line(line) for line in new_lines]

            def _prepare_return_problem(
                problem: dict[str, Any],
            ) -> dict[str, Any]:
                if _problem_is_summary(problem):
                    return problem
                metadata = _problem_metadata(problem)
                if not bool(metadata.get("is_return")):
                    return problem
                old_number = str(metadata.get("doc_key") or "").strip()
                if not old_number or old_number.upper() not in sale_numbers:
                    return problem
                new_number = legal_document_number(f"CN-{old_number}")
                new_metadata = dict(metadata)
                new_metadata["doc_key"] = new_number
                if (
                    str(new_metadata.get("invoice_number") or "").strip().upper()
                    == old_number.upper()
                ):
                    new_metadata["invoice_number"] = new_number
                updated_problem = dict(problem)
                updated_problem["metadata"] = new_metadata
                return updated_problem

            old_problem_dicts = [
                _prepare_return_problem(problem) for problem in old_problem_dicts
            ]
            new_problem_dicts = [
                _prepare_return_problem(problem)
                for problem in raw_new_problem_dicts
            ]

            new_line_ids = {
                _line_doc_identity(line) for line in new_lines if line.doc_no.strip()
            }
            merged_line_models: list[GSPOutwardSupplyLine] = [
                line
                for line in old_lines
                if _line_doc_identity(line) not in new_line_ids
            ]
            merged_line_models.extend(new_lines)
            merged_line_models, disagreements = count_each_order_once(
                merged_line_models,
                channel_label=_channel_display_name(channel_clean),
                period=period,
            )
            new_problem_dicts.extend(
                problem.model_dump(mode="json") for problem in disagreements
            )
            merged_line_models.sort(
                key=lambda line: (
                    line.doc_no.strip().upper(),
                    line.hsn_code.strip().upper(),
                    str(line.gst_rate_pct if line.gst_rate_pct is not None else ""),
                    line.supply_kind,
                )
            )

            new_problem_keys = {
                _problem_merge_key(problem) for problem in new_problem_dicts
            }
            new_uploaded_doc_ids = set(new_line_ids)
            for problem in new_problem_dicts:
                problem_identity = _problem_doc_identity(problem)
                if problem_identity is not None:
                    new_uploaded_doc_ids.add(problem_identity)
            merged_problem_dicts: list[dict[str, Any]] = []
            for old_problem in old_problem_dicts:
                if _problem_merge_key(old_problem) in new_problem_keys:
                    continue
                old_identity = _problem_doc_identity(old_problem)
                if old_identity is not None and old_identity in new_uploaded_doc_ids:
                    continue
                merged_problem_dicts.append(old_problem)
            merged_problem_dicts.extend(new_problem_dicts)
            merged_problem_dicts.sort(key=_marketplace_problem_sort_key)

            merged_total, merged_included = _marketplace_counts(
                merged_line_models, merged_problem_dicts
            )

            summary_obj = {
                "reconciliation": (
                    summary.model_dump(mode="json") if summary is not None else None
                ),
                "gst_problems": merged_problem_dicts,
                "invoices_total": merged_total,
                "invoices_included": merged_included,
            }
            payouts_by_reference.update({payout.reference: payout for payout in payouts})
            if payouts_by_reference:
                summary_obj["payouts"] = [
                    payouts_by_reference[reference].model_dump(mode="json")
                    for reference in sorted(payouts_by_reference)
                ]
            summary_json = json.dumps(summary_obj, ensure_ascii=False)
            lines_payload = [
                line.model_dump(mode="json") for line in merged_line_models
            ]
            lines_json = json.dumps(lines_payload, ensure_ascii=False)

            if latest_row is not None:
                try:
                    old_summary_cmp = json.loads(str(latest_row["summary_json"]))
                except json.JSONDecodeError:
                    old_summary_cmp = None
                try:
                    old_lines_cmp = json.loads(str(latest_row["outward_lines_json"]))
                except json.JSONDecodeError:
                    old_lines_cmp = None
                if old_summary_cmp == summary_obj and old_lines_cmp == lines_payload:
                    return MarketplaceSalesRunRecord(
                        run_id=str(latest_row["run_id"]),
                        company_id=str(latest_row["company_id"]),
                        return_period=period,
                        channel=channel_clean,
                        summary=summary_obj,
                        outward_lines=tuple(merged_line_models),
                        outward_lines_count=len(merged_line_models),
                        created_at=str(latest_row["created_at"]),
                    )

            for legacy_run_id in legacy_run_ids:
                conn.execute(
                    """
                    DELETE FROM marketplace_sales_runs
                    WHERE company_id = ? AND channel = ? AND return_period = ?
                      AND run_id = ?
                    """,
                    (cid, channel_clean, period, legacy_run_id),
                )

            run_id = _new_id("MKT")
            conn.execute(
                """
                INSERT INTO marketplace_sales_runs (
                    run_id, company_id, return_period, channel,
                    summary_json, outward_lines_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    cid,
                    period,
                    channel_clean,
                    summary_json,
                    lines_json,
                    now,
                ),
            )
            self._db._insert_audit(
                conn,
                company_id=cid,
                entity_type="marketplace_sales",
                entity_id=run_id,
                action="marketplace_sales_run_saved",
                actor=actor,
                detail=(
                    f"Saved {channel_clean} GST sales run ({period}): "
                    f"{merged_included} of {merged_total} invoice(s) included, "
                    f"{len(merged_line_models)} outward line(s), "
                    f"{len(merged_problem_dicts)} problem(s)."
                ),
                created_at=now,
            )
        return MarketplaceSalesRunRecord(
            run_id=run_id,
            company_id=cid,
            return_period=period,
            channel=channel_clean,
            summary=summary_obj,
            outward_lines=tuple(merged_line_models),
            outward_lines_count=len(merged_line_models),
            created_at=now,
        )

    def get_period_marketplace_status(
        self,
        return_period: str,
        *,
        company_id: str | None = None,
    ) -> dict[str, Any]:
        period = normalize_return_period(return_period)
        empty: dict[str, Any] = {
            "problems": [],
            "invoices_total": 0,
            "invoices_included": 0,
            "channels": [],
        }
        if not period:
            return empty
        with self._db._connect() as conn:
            cid = self._db._resolve_company_id(conn, company_id)
            rows = conn.execute(
                """
                SELECT * FROM marketplace_sales_runs
                WHERE company_id = ? AND return_period = ?
                ORDER BY rowid ASC
                """,
                (cid, period),
            ).fetchall()
        latest_by_channel: dict[str, sqlite3.Row] = {}
        for row in rows:
            latest_by_channel[str(row["channel"])] = row
        problems: list[ReconciliationException] = []
        invoices_total = 0
        invoices_included = 0
        channels: list[dict[str, Any]] = []
        for channel_name in sorted(latest_by_channel):
            row = latest_by_channel[channel_name]
            try:
                raw_summary = json.loads(str(row["summary_json"]))
            except json.JSONDecodeError:
                raw_summary = None
            legacy_summary = _marketplace_summary_is_legacy(raw_summary)
            parsed_lines = [
                read_saved(GSPOutwardSupplyLine, item, "marketplace invoice")
                for item in read_saved_list(str(row["outward_lines_json"]), "marketplace month")
            ]
            stored_problem_dicts: list[dict[str, Any]] = []
            if not legacy_summary and isinstance(raw_summary, dict):
                raw_problems = raw_summary.get("gst_problems")
                if isinstance(raw_problems, list):
                    stored_problem_dicts = [
                        item for item in raw_problems if isinstance(item, dict)
                    ]
            problems.extend(
                read_saved(ReconciliationException, item, "marketplace problem")
                for item in stored_problem_dicts
            )
            if legacy_summary:
                problems.append(
                    ReconciliationException(
                        source="marketplace_sales",
                        code="MARKETPLACE_UPLOAD_AGAIN",
                        severity=SafeEndState.NEEDS_REVIEW,
                        bucket=TriageBucket.C,
                        amount_diff=ZERO,
                        narration=(
                            f"Upload the {_channel_display_name(channel_name)} report for "
                            f"{_month_label(period)} again. Lemon had saved only totals per "
                            "state, without invoice numbers and product codes."
                        ),
                        metadata={
                            "period": period,
                            "channel": channel_name,
                            "left_out": False,
                        },
                    )
                )
            channel_total, channel_included = _marketplace_counts(
                parsed_lines, stored_problem_dicts
            )
            sales_value = ZERO
            for line in parsed_lines:
                if _line_is_return(line):
                    sales_value -= line.taxable_value
                else:
                    sales_value += line.taxable_value
            invoices_total += channel_total
            invoices_included += channel_included
            channels.append(
                {
                    "channel": channel_name,
                    "invoices_included": channel_included,
                    "sales_value": _q(sales_value),
                }
            )
        if len(channels) == 1:
            cap_label = _channel_display_name(str(channels[0]["channel"]))
        else:
            cap_label = "Marketplace"
        capped_problems = list(
            cap_marketplace_problems(
                problems,
                period=period,
                channel_label=cap_label,
            )
        )
        return {
            "problems": capped_problems,
            "invoices_total": invoices_total,
            "invoices_included": invoices_included,
            "channels": channels,
        }

    def delete_marketplace_month(
        self,
        channel: str,
        return_period: str,
        *,
        company_id: str | None = None,
        actor: str = "founder",
    ) -> int:
        period = normalize_return_period(return_period)
        if not period:
            raise ValueError("return_period must be MMYYYY (e.g. '042026').")
        channel_clean = channel.strip().lower()
        if not channel_clean:
            raise ValueError("channel cannot be blank.")
        now = _now_iso()
        with self._db._write_tx() as conn:
            cid = self._db._resolve_company_id(conn, company_id)
            cursor = conn.execute(
                """
                DELETE FROM marketplace_sales_runs
                WHERE company_id = ? AND channel = ? AND return_period = ?
                """,
                (cid, channel_clean, period),
            )
            deleted = int(cursor.rowcount if cursor.rowcount is not None else 0)
            self._db._insert_audit(
                conn,
                company_id=cid,
                entity_type="marketplace_sales",
                entity_id=f"{channel_clean}:{period}",
                action="marketplace_sales_month_deleted",
                actor=actor,
                detail=(
                    f"Deleted {deleted} {channel_clean} marketplace sales run(s) for {period}."
                ),
                created_at=now,
            )
        return deleted

    def list_marketplace_sales_runs(
        self,
        *,
        company_id: str | None = None,
        return_period: str = "",
        channel: str = "",
        limit: int = 50,
    ) -> list[MarketplaceSalesRunRecord]:
        period = normalize_return_period(return_period)
        safe_limit = max(1, min(int(limit), 200))
        channel_clean = channel.strip().lower()
        with self._db._connect() as conn:
            cid = self._db._resolve_company_id(conn, company_id)
            if period and channel_clean:
                rows = conn.execute(
                    """
                    SELECT * FROM marketplace_sales_runs
                    WHERE company_id = ? AND return_period = ? AND channel = ?
                    ORDER BY rowid DESC LIMIT ?
                    """,
                    (cid, period, channel_clean, safe_limit),
                ).fetchall()
            elif period:
                rows = conn.execute(
                    """
                    SELECT * FROM marketplace_sales_runs
                    WHERE company_id = ? AND return_period = ?
                    ORDER BY rowid DESC LIMIT ?
                    """,
                    (cid, period, safe_limit),
                ).fetchall()
            elif channel_clean:
                rows = conn.execute(
                    """
                    SELECT * FROM marketplace_sales_runs
                    WHERE company_id = ? AND channel = ?
                    ORDER BY rowid DESC LIMIT ?
                    """,
                    (cid, channel_clean, safe_limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM marketplace_sales_runs
                    WHERE company_id = ?
                    ORDER BY rowid DESC LIMIT ?
                    """,
                    (cid, safe_limit),
                ).fetchall()
        records: list[MarketplaceSalesRunRecord] = []
        for row in rows:
            try:
                summary_obj = json.loads(str(row["summary_json"]))
            except json.JSONDecodeError:
                summary_obj = {}
            if not isinstance(summary_obj, dict):
                summary_obj = {}
            parsed_lines = [
                read_saved(GSPOutwardSupplyLine, item, "marketplace invoice")
                for item in read_saved_list(str(row["outward_lines_json"]), "marketplace month")
            ]
            records.append(
                MarketplaceSalesRunRecord(
                    run_id=str(row["run_id"]),
                    company_id=str(row["company_id"]),
                    return_period=str(row["return_period"]),
                    channel=str(row["channel"]),
                    summary=summary_obj,
                    outward_lines=tuple(parsed_lines),
                    outward_lines_count=len(parsed_lines),
                    created_at=str(row["created_at"]),
                )
            )
        return records

    def get_period_marketplace_sales(
        self,
        return_period: str,
        *,
        company_id: str | None = None,
    ) -> dict[str, list[GSPOutwardSupplyLine]]:
        """The month's marketplace invoices by channel. The newest upload of a channel counts."""
        period = normalize_return_period(return_period)
        if not period:
            return {}
        with self._db._connect() as conn:
            cid = self._db._resolve_company_id(conn, company_id)
            rows = conn.execute(
                """
                SELECT channel, outward_lines_json FROM marketplace_sales_runs
                WHERE company_id = ? AND return_period = ?
                ORDER BY rowid ASC
                """,
                (cid, period),
            ).fetchall()
        latest_by_channel = {str(row["channel"]): str(row["outward_lines_json"]) for row in rows}
        return {
            channel: [
                read_saved(GSPOutwardSupplyLine, item, "marketplace invoice")
                for item in read_saved_list(raw, "marketplace month")
            ]
            for channel, raw in latest_by_channel.items()
        }

    def get_period_marketplace_outward_lines(
        self,
        return_period: str,
        *,
        company_id: str | None = None,
    ) -> list[GSPOutwardSupplyLine]:
        by_channel = self.get_period_marketplace_sales(return_period, company_id=company_id)
        return [line for lines in by_channel.values() for line in lines]

    def get_reset_aux_counts(self, *, company_id: str | None = None) -> dict[str, int]:
        with self._db._connect() as conn:
            cid = self._db._resolve_company_id(conn, company_id)
            counts: dict[str, int] = {}
            for key, sql in (
                ("sales_orders", "SELECT COUNT(*) FROM sales_orders WHERE company_id = ?"),
                ("bank_runs", "SELECT COUNT(*) FROM bank_recon_runs WHERE company_id = ?"),
                (
                    "marketplace_runs",
                    "SELECT COUNT(*) FROM marketplace_sales_runs WHERE company_id = ?",
                ),
                (
                    "sales_order_fixes",
                    "SELECT COUNT(*) FROM sales_order_fixes WHERE company_id = ?",
                ),
                (
                    "sales_credit_note_numbers",
                    "SELECT COUNT(*) FROM sales_credit_note_numbers WHERE company_id = ?",
                ),
            ):
                row = conn.execute(sql, (cid,)).fetchone()
                counts[key] = int(row[0]) if row is not None else 0
            return counts

    def collect_aux_table_counts(self, conn: sqlite3.Connection) -> dict[str, int]:
        counts: dict[str, int] = {}
        for table, sql in (
            ("sales_orders", "SELECT COUNT(*) FROM sales_orders"),
            ("sales_shipments", "SELECT COUNT(*) FROM sales_shipments"),
            ("sales_settlements", "SELECT COUNT(*) FROM sales_settlements"),
            ("bank_recon_runs", "SELECT COUNT(*) FROM bank_recon_runs"),
            ("marketplace_sales_runs", "SELECT COUNT(*) FROM marketplace_sales_runs"),
            ("sales_order_fixes", "SELECT COUNT(*) FROM sales_order_fixes"),
            (
                "sales_credit_note_numbers",
                "SELECT COUNT(*) FROM sales_credit_note_numbers",
            ),
        ):
            row = conn.execute(sql).fetchone()
            counts[table] = int(row[0]) if row is not None else 0
        return counts

    def clear_company_aux_runs(self, company_id: str) -> None:
        with self._db._write_tx() as conn:
            conn.execute("DELETE FROM sales_orders WHERE company_id = ?", (company_id,))
            conn.execute("DELETE FROM sales_shipments WHERE company_id = ?", (company_id,))
            conn.execute("DELETE FROM sales_settlements WHERE company_id = ?", (company_id,))
            conn.execute("DELETE FROM bank_recon_runs WHERE company_id = ?", (company_id,))
            conn.execute(
                "DELETE FROM marketplace_sales_runs WHERE company_id = ?", (company_id,)
            )
            conn.execute(
                "DELETE FROM sales_order_fixes WHERE company_id = ?", (company_id,)
            )
            conn.execute(
                "DELETE FROM sales_credit_note_numbers WHERE company_id = ?",
                (company_id,),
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
            recon = recon.model_copy(update={"bills_signature": bills_signature(conn, cid)})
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
            rcm_itc_table_4a2=_q(recon.rcm_itc_table_4a2),
            at_risk_itc_missing_or_mismatch=_q(recon.at_risk_itc_missing_or_mismatch),
            ineligible_itc_table_4d1=_q(recon.ineligible_itc_table_4d1),
            unbooked_only_in_2b_itc=_q(recon.unbooked_only_in_2b_itc),
            whatsapp_nudges=recon.whatsapp_nudges,
            near_match_suggestions=recon.near_match_suggestions,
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
