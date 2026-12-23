"""Keep the saved GSTR-2B check in step with the bills and choices it was made from.

Pure deterministic stdlib sqlite3 persistence: zero AI imports and exact Decimal only.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import date

from src.db.base import ZERO, DatabaseCore, read_saved
from src.db.migrations import normalize_return_period
from src.engine.gst import _q
from src.engine.gstr2b import _norm_relaxed_inv, _sec_16_4_deadline, reconcile_gstr2b
from src.ingest.gstr2b_json import parse_gstr2b_json
from src.schemas import (
    BrandProfile,
    GSTR2BReconResult,
    LateSupplierBill,
    PurchaseBillDraft,
    WorkspaceGSTR2BSnapshot,
    default_return_period,
    default_today_ist,
)


def bills_signature(conn: sqlite3.Connection, company_id: str) -> str:
    """Return a fingerprint of everything in the books that the GSTR-2B check depends on."""
    digest = hashlib.sha256()

    def add(value: object) -> None:
        digest.update(str(value or "").encode("utf-8"))
        digest.update(b"\x00")

    profile = conn.execute(
        "SELECT brand_gstin, brand_state FROM brand_profile WHERE brand_id = ?", (company_id,)
    ).fetchone()
    if profile is not None:
        add(profile["brand_gstin"])
        add(profile["brand_state"])
    for row in conn.execute(
        "SELECT bill_id, draft_json FROM purchase_bills WHERE company_id = ? ORDER BY bill_id",
        (company_id,),
    ):
        add(row["bill_id"])
        add(row["draft_json"])
    return digest.hexdigest()


def _saved_check(row: sqlite3.Row) -> GSTR2BReconResult:
    return read_saved(GSTR2BReconResult, str(row["recon_json"]), "GST credit check")


def gstr2b_snapshot(
    row: sqlite3.Row, recon: GSTR2BReconResult | None = None
) -> WorkspaceGSTR2BSnapshot:
    """The snapshot of one saved check, with the bills that suppliers reported late."""
    recon = recon or _saved_check(row)
    late_bills: list[LateSupplierBill] = []
    for ex in recon.exceptions:
        if ex.code != "LATE_SUPPLIER_CREDIT_CONFIRM":
            continue
        meta = ex.metadata if isinstance(ex.metadata, dict) else {}
        inv_date: date | None = None
        raw_dt = str(meta.get("invoice_date") or "").strip()
        if raw_dt:
            try:
                inv_date = date.fromisoformat(raw_dt[:10])
            except ValueError:
                inv_date = None
        late_bills.append(
            LateSupplierBill(
                bill_id=str(meta.get("bill_id") or ""),
                vendor_name=str(meta.get("vendor_name") or ""),
                invoice_no=str(meta.get("invoice_no") or ""),
                invoice_date=inv_date,
                gst=_q(ex.amount_diff),
                return_period=str(meta.get("return_period") or ""),
            )
        )
    return WorkspaceGSTR2BSnapshot(
        run_id=str(row["run_id"]),
        return_period=recon.return_period or str(row["return_period"]),
        recipient_gstin=recon.recipient_gstin,
        safe_end_state=recon.safe_end_state,
        safe_claimable_itc_table_4a5=_q(recon.safe_claimable_itc_table_4a5),
        rcm_itc_table_4a3=_q(recon.rcm_itc_table_4a3),
        rcm_itc_table_4a2=_q(recon.rcm_itc_table_4a2),
        at_risk_itc_missing_or_mismatch=_q(recon.at_risk_itc_missing_or_mismatch),
        ineligible_itc_table_4d1=_q(recon.ineligible_itc_table_4d1),
        unbooked_only_in_2b_itc=_q(recon.unbooked_only_in_2b_itc),
        whatsapp_nudges=recon.whatsapp_nudges,
        late_bills=tuple(late_bills),
        plain_english_summary=recon.plain_english_summary,
        created_at=str(row["created_at"]),
        company_id=str(row["company_id"]),
    )


def _newest_run(
    conn: sqlite3.Connection, company_id: str, return_period: str
) -> sqlite3.Row | None:
    if return_period:
        row: sqlite3.Row | None = conn.execute(
            """
            SELECT run_id, return_period, gstr2b_json, recon_json FROM gstr2b_recon_runs
            WHERE company_id = ? AND return_period = ?
            ORDER BY rowid DESC LIMIT 1
            """,
            (company_id, return_period),
        ).fetchone()
    else:
        row = conn.execute(
            """
            SELECT run_id, return_period, gstr2b_json, recon_json FROM gstr2b_recon_runs
            WHERE company_id = ?
            ORDER BY rowid DESC LIMIT 1
            """,
            (company_id,),
        ).fetchone()
    return row


def refresh_gstr2b_check(
    conn: sqlite3.Connection,
    *,
    company_id: str,
    profile: BrandProfile,
    drafts: list[PurchaseBillDraft],
    booking_date: date | None = None,
    return_period: str = "",
) -> None:
    """Check the newest saved GSTR-2B file again with the current bills, in place."""
    row = _newest_run(conn, company_id, return_period)
    if row is None:
        return
    recon = reconcile_gstr2b(
        parse_gstr2b_json(str(row["gstr2b_json"])),
        drafts,
        brand_state=profile.brand_state,
        brand_gstin=profile.brand_gstin,
        booking_date=booking_date or default_today_ist(),
        scope_to_return_period=True,
    )
    recon = recon.model_copy(update={"bills_signature": bills_signature(conn, company_id)})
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


def _is_outdated(conn: sqlite3.Connection, company_id: str, return_period: str) -> bool:
    row = _newest_run(conn, company_id, return_period)
    if row is None:
        return False
    saved = json.loads(str(row["recon_json"])).get("bills_signature") or ""
    return bool(saved != bills_signature(conn, company_id))


def refresh_outdated_gstr2b_check(
    db: DatabaseCore,
    *,
    company_id: str | None = None,
    return_period: str | None = None,
) -> bool:
    """Refresh the newest saved check only if bills, choices or the profile changed since."""
    period = normalize_return_period(return_period)
    with db._connect() as conn:
        cid = db._resolve_company_id(conn, company_id)
        if not _is_outdated(conn, cid, period):
            return False
    with db._write_tx() as conn:
        if not _is_outdated(conn, cid, period):
            return False
        refresh_gstr2b_check(
            conn,
            company_id=cid,
            profile=db._read_brand_profile(conn, company_id=cid),
            drafts=[meta[1] for meta in db._load_drafts_with_meta(conn, company_id=cid)],
            return_period=period,
        )
    return True


def _newest_checks(
    conn: sqlite3.Connection, company_id: str, limit: int
) -> list[tuple[sqlite3.Row, GSTR2BReconResult]]:
    """The newest saved check of every month, newest month first."""
    rows = conn.execute(
        """
        SELECT * FROM gstr2b_recon_runs
        WHERE rowid IN (
            SELECT MAX(rowid) FROM gstr2b_recon_runs WHERE company_id = ? GROUP BY return_period
        )
        ORDER BY substr(return_period, 3) DESC, substr(return_period, 1, 2) DESC
        LIMIT ?
        """,
        (company_id, max(0, limit)),
    ).fetchall()
    return [(row, _saved_check(row)) for row in rows]


def _invoice_key(supplier_gstin: str, invoice_no: str) -> tuple[str, str]:
    return supplier_gstin.strip().upper(), _norm_relaxed_inv(invoice_no)


def list_gstr2b_months(
    db: DatabaseCore,
    *,
    company_id: str | None = None,
    limit: int = 24,
    today: date | None = None,
) -> list[WorkspaceGSTR2BSnapshot]:
    """The saved GSTR-2B check of every month for To-Do, newest month first.

    Checks made from older bills run again first. A supplier reminder ends, together with its
    money at risk, when a later month's file has the invoice or when the last day for its
    credit (Section 16(4)) is over.
    """
    with db._connect() as conn:
        cid = db._resolve_company_id(conn, company_id)
        checks = _newest_checks(conn, cid, limit)
        signature = bills_signature(conn, cid)
    if any(recon.bills_signature != signature for _row, recon in checks):
        with db._write_tx() as conn:
            signature = bills_signature(conn, cid)
            profile = db._read_brand_profile(conn, company_id=cid)
            drafts = [meta[1] for meta in db._load_drafts_with_meta(conn, company_id=cid)]
            for row, recon in _newest_checks(conn, cid, limit):
                if recon.bills_signature != signature:
                    refresh_gstr2b_check(
                        conn,
                        company_id=cid,
                        profile=profile,
                        drafts=drafts,
                        return_period=str(row["return_period"]),
                    )
            checks = _newest_checks(conn, cid, limit)
    day = today or default_today_ist()
    reported_later: set[tuple[str, str]] = set()
    months: list[WorkspaceGSTR2BSnapshot] = []
    for index, (row, recon) in enumerate(checks):
        open_reminders = tuple(
            nudge
            for nudge in recon.whatsapp_nudges
            if _invoice_key(nudge.vendor_gstin, nudge.invoice_no) not in reported_later
            and (nudge.invoice_date is None or day <= _sec_16_4_deadline(nudge.invoice_date))
        )
        at_risk = recon.at_risk_itc_missing_or_mismatch - sum(
            (nudge.stuck_itc for nudge in recon.whatsapp_nudges if nudge not in open_reminders),
            ZERO,
        )
        if index > 0:
            # A bill without a date is in the check of every month; it counts in the newest one.
            at_risk -= sum(
                (item.at_risk_itc for item in recon.items if item.invoice_date is None), ZERO
            )
        months.append(
            gstr2b_snapshot(row, recon).model_copy(
                update={
                    "whatsapp_nudges": open_reminders,
                    "at_risk_itc_missing_or_mismatch": max(ZERO, _q(at_risk)),
                }
            )
        )
        reported_later.update(
            _invoice_key(item.supplier_gstin, item.invoice_no)
            for item in recon.items
            if item.gstr2b_taxable > ZERO or item.gstr2b_tax > ZERO
        )
    return months
