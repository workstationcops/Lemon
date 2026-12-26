"""Keep the saved GSTR-2B check in step with the bills and choices it was made from.

Pure deterministic stdlib sqlite3 persistence: zero AI imports and exact Decimal only.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import date
from typing import Any

from src.db.base import ZERO, DatabaseCore, _now_iso, read_saved
from src.db.migrations import date_to_return_period, normalize_return_period
from src.engine.gst import _q
from src.engine.gstr2b import (
    ReportedInvoices,
    _norm_relaxed_inv,
    _sec_16_4_deadline,
    reconcile_gstr2b,
)
from src.ingest.gstr2b_json import parse_gstr2b_json
from src.schemas import (
    BrandProfile,
    GSTR2BMatchStatus,
    GSTR2BNearMatchSuggestion,
    GSTR2BReconResult,
    LateSupplierBill,
    PurchaseBillDraft,
    WorkspaceGSTR2BSnapshot,
    default_return_period,
    default_today_ist,
)
from src.schemas.gstr2b import GSTR2BNearMatchActionRequest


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
        near_match_suggestions=recon.near_match_suggestions,
        date_questions=recon.date_questions,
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
    prev_recon = _saved_check(row)
    recon = reconcile_gstr2b(
        parse_gstr2b_json(str(row["gstr2b_json"])),
        drafts,
        brand_state=profile.brand_state,
        brand_gstin=profile.brand_gstin,
        booking_date=booking_date or default_today_ist(),
        scope_to_return_period=True,
    )
    recon = recon.model_copy(
        update={
            "bills_signature": bills_signature(conn, company_id),
            "near_match_suggestions": _filter_still_open_near_matches(
                recon,
                prev_recon.near_match_suggestions,
                prev_recon.dismissed_near_matches,
            ),
            "dismissed_near_matches": prev_recon.dismissed_near_matches,
        }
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


def _near_match_pair_key(
    supplier_gstin: str, books_invoice_no: str, gstr2b_invoice_no: str
) -> str:
    return (
        f"{supplier_gstin.strip().upper()}|"
        f"{_norm_relaxed_inv(books_invoice_no)}|"
        f"{_norm_relaxed_inv(gstr2b_invoice_no)}"
    )


def _filter_still_open_near_matches(
    recon: GSTR2BReconResult,
    suggestions: tuple[GSTR2BNearMatchSuggestion, ...],
    dismissed: tuple[str, ...],
) -> tuple[GSTR2BNearMatchSuggestion, ...]:
    dismissed_set = set(dismissed)
    missing_keys = {
        (item.supplier_gstin.strip().upper(), _norm_relaxed_inv(item.invoice_no))
        for item in recon.items
        if item.status == GSTR2BMatchStatus.MISSING_IN_2B
    }
    only2b_keys = {
        (item.supplier_gstin.strip().upper(), _norm_relaxed_inv(item.invoice_no))
        for item in recon.items
        if item.status == GSTR2BMatchStatus.ONLY_IN_2B
    }
    kept: list[GSTR2BNearMatchSuggestion] = []
    seen_pairs: set[str] = set()
    for s in suggestions:
        pair_key = _near_match_pair_key(
            s.supplier_gstin, s.books_invoice_no, s.gstr2b_invoice_no
        )
        if pair_key in dismissed_set or pair_key in seen_pairs:
            continue
        gstin_u = s.supplier_gstin.strip().upper()
        if (
            (gstin_u, _norm_relaxed_inv(s.books_invoice_no)) in missing_keys
            and (gstin_u, _norm_relaxed_inv(s.gstr2b_invoice_no)) in only2b_keys
        ):
            kept.append(s)
            seen_pairs.add(pair_key)
    return tuple(kept)


def act_on_gstr2b_near_match(
    db: DatabaseCore,
    bills_repo: Any,
    req: GSTR2BNearMatchActionRequest,
    *,
    actor: str = "founder",
) -> dict[str, Any]:
    """Confirm (update invoice no + re-reconcile) or dismiss a GSTR-2B near-match pair."""
    now = _now_iso()
    gstin_u = req.supplier_gstin.strip().upper()
    target_books_inv = req.books_invoice_no.strip()
    target_2b_inv = req.gstr2b_invoice_no.strip()
    period_req = normalize_return_period(req.return_period)
    pair_key = _near_match_pair_key(gstin_u, target_books_inv, target_2b_inv)

    if req.decision == "dismiss":
        with db._write_tx() as conn:
            cid = db._resolve_company_id(conn, req.company_id)
            row = _newest_run(conn, cid, period_req)
            if row is None:
                raise ValueError("No saved GSTR-2B check was found to update.")
            prev = _saved_check(row)
            dismissed = tuple(dict.fromkeys([*prev.dismissed_near_matches, pair_key]))
            kept = _filter_still_open_near_matches(prev, prev.near_match_suggestions, dismissed)
            updated_recon = prev.model_copy(
                update={
                    "dismissed_near_matches": dismissed,
                    "near_match_suggestions": kept,
                }
            )
            conn.execute(
                "UPDATE gstr2b_recon_runs SET recon_json = ? WHERE run_id = ? AND company_id = ?",
                (updated_recon.model_dump_json(), str(row["run_id"]), cid),
            )
            db._insert_audit(
                conn,
                company_id=cid,
                entity_type="gstr2b_recon",
                entity_id=str(row["run_id"]),
                action="gstr2b_near_match_dismissed",
                actor=actor,
                detail=(
                    f"Dismissed GSTR-2B typo match between books '{target_books_inv}' "
                    f"and portal '{target_2b_inv}' ({gstin_u})."
                ),
                created_at=now,
            )
            return {
                "status": "dismissed",
                "company_id": cid,
                "return_period": str(row["return_period"]),
                "remaining_suggestions": len(kept),
            }

    if not target_2b_inv:
        raise ValueError("GSTR-2B portal invoice number cannot be blank.")

    with db._write_tx() as conn:
        cid = db._resolve_company_id(conn, req.company_id)
        profile = db._read_brand_profile(conn, company_id=cid)
        g2b_row = _newest_run(conn, cid, period_req)
        if g2b_row is None:
            raise ValueError("No saved GSTR-2B check was found to confirm against.")
        saved_recon = _saved_check(g2b_row)
        target_2b_norm = _norm_relaxed_inv(target_2b_inv)
        has_portal_invoice = any(
            item.supplier_gstin.strip().upper() == gstin_u
            and _norm_relaxed_inv(item.invoice_no) == target_2b_norm
            and item.status == GSTR2BMatchStatus.ONLY_IN_2B
            for item in saved_recon.items
        )
        if not has_portal_invoice:
            raise ValueError(
                f"Portal invoice '{target_2b_inv}' for supplier {gstin_u} is not an unmatched "
                "ONLY_IN_2B entry in your saved GSTR-2B check."
            )
        draft_rows = db._load_drafts_with_meta(conn, company_id=cid)
        target_norm = _norm_relaxed_inv(target_books_inv)
        # Last year's bill can have the same number: the question is about the bill in the check.
        asked_days = {
            item.invoice_date
            for item in saved_recon.items
            if item.status == GSTR2BMatchStatus.MISSING_IN_2B
            and item.supplier_gstin.strip().upper() == gstin_u
            and _norm_relaxed_inv(item.invoice_no) == target_norm
        }
        matched_draft: PurchaseBillDraft | None = None
        matched_fy = ""
        exact_candidate: tuple[PurchaseBillDraft, str] | None = None
        relaxed_candidate: tuple[PurchaseBillDraft, str] | None = None
        for _, draft, _, _, _b_period, b_fy in draft_rows:
            if draft.vendor_gstin.strip().upper() != gstin_u:
                continue
            if asked_days and draft.invoice_date not in asked_days:
                continue
            if draft.invoice_no.strip().upper() == target_books_inv.upper():
                exact_candidate = (draft, b_fy)
                break
            if _norm_relaxed_inv(draft.invoice_no) == target_norm and relaxed_candidate is None:
                relaxed_candidate = (draft, b_fy)
        if exact_candidate is not None:
            matched_draft, matched_fy = exact_candidate
        elif relaxed_candidate is not None:
            matched_draft, matched_fy = relaxed_candidate
        if matched_draft is None:
            raise ValueError(
                f"Could not find saved purchase bill '{target_books_inv}' for supplier {gstin_u}."
            )

        number_is_taken = bills_repo.check_unique_vendor_invoice_conflict(
            conn,
            company_id=cid,
            vendor_gstin=gstin_u,
            invoice_no=target_2b_inv,
            invoice_fy=matched_fy,
            exclude_bill_id=matched_draft.bill_id,
            total_amount=matched_draft.total_amount,
        )
        if number_is_taken:
            raise ValueError(
                f"Another saved bill already uses invoice number '{target_2b_inv}' for {gstin_u}."
            )

        updated_draft = matched_draft.model_copy(
            update={
                "invoice_no": target_2b_inv,
            }
        )
        conn.execute(
            """
            UPDATE purchase_bills
            SET draft_json = ?,
                invoice_no = ?,
                updated_at = ?
            WHERE bill_id = ? AND company_id = ?
            """,
            (
                updated_draft.model_dump_json(),
                target_2b_inv.strip().upper(),
                now,
                matched_draft.bill_id,
                cid,
            ),
        )
        all_drafts = bills_repo.reconcile_and_sync_bills(
            conn, company_id=cid, profile=profile, now=now
        )
        period_rows = conn.execute(
            "SELECT DISTINCT return_period FROM gstr2b_recon_runs WHERE company_id = ?",
            (cid,),
        ).fetchall()
        periods_to_refresh = sorted(
            {str(r["return_period"]) for r in period_rows if str(r["return_period"]).strip()}
            | ({period_req} if period_req else set())
        )
        for rp in periods_to_refresh:
            refresh_gstr2b_check(
                conn,
                company_id=cid,
                profile=profile,
                drafts=all_drafts,
                return_period=rp,
            )
        refreshed_row = _newest_run(
            conn, cid, period_req or date_to_return_period(default_today_ist())
        )
        refreshed_recon = _saved_check(refreshed_row) if refreshed_row is not None else None
        db._insert_audit(
            conn,
            company_id=cid,
            entity_type="purchase_bill",
            entity_id=matched_draft.bill_id,
            action="gstr2b_near_match_confirmed",
            actor=actor,
            detail=(
                f"Updated invoice number from '{matched_draft.invoice_no}' to "
                f"'{target_2b_inv}' to match supplier's GSTR-2B ({gstin_u})."
            ),
            created_at=now,
        )
        return {
            "status": "confirmed",
            "company_id": cid,
            "bill_id": matched_draft.bill_id,
            "vendor_name": matched_draft.vendor_name,
            "old_invoice_no": matched_draft.invoice_no,
            "new_invoice_no": target_2b_inv,
            "founder_approved": updated_draft.founder_approved,
            "safe_claimable_itc_table_4a5": (
                str(_q(refreshed_recon.safe_claimable_itc_table_4a5))
                if refreshed_recon is not None
                else "0.00"
            ),
            "at_risk_itc_missing_or_mismatch": (
                str(_q(refreshed_recon.at_risk_itc_missing_or_mismatch))
                if refreshed_recon is not None
                else "0.00"
            ),
        }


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
    reported_later = ReportedInvoices()
    months: list[WorkspaceGSTR2BSnapshot] = []
    for index, (row, recon) in enumerate(checks):
        open_reminders = tuple(
            nudge
            for nudge in recon.whatsapp_nudges
            if not reported_later.has(nudge.vendor_gstin, nudge.invoice_no, nudge.invoice_date)
            and (nudge.invoice_date is None or day <= _sec_16_4_deadline(nudge.invoice_date))
        )
        open_near_matches = tuple(
            sug
            for sug in _filter_still_open_near_matches(
                recon, recon.near_match_suggestions, recon.dismissed_near_matches
            )
            if not reported_later.has(
                sug.supplier_gstin, sug.gstr2b_invoice_no, sug.gstr2b_invoice_date
            )
            and not reported_later.has(
                sug.supplier_gstin, sug.books_invoice_no, sug.books_invoice_date
            )
            and (sug.books_invoice_date is None or day <= _sec_16_4_deadline(sug.books_invoice_date))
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
                    "near_match_suggestions": open_near_matches,
                    "at_risk_itc_missing_or_mismatch": max(ZERO, _q(at_risk)),
                }
            )
        )
        for item in recon.items:
            if item.gstr2b_taxable > ZERO or item.gstr2b_tax > ZERO:
                reported_later.add(item.supplier_gstin, item.invoice_no, item.invoice_date)
    return months
