"""Lemon D2C OS SQLite repository: Purchase bills, document storage, and bill synchronization repository.

Pure deterministic stdlib sqlite3 persistence: zero AI imports and exact Decimal only.
"""

from __future__ import annotations

import hashlib
import re
import sqlite3

from datetime import date
from decimal import Decimal
from typing import Any

from src.db.base import ZERO, _new_uuid_id, _now_iso, _stored_draft
from src.db.base import DatabaseCore
from src.db.gstr2b_check import refresh_gstr2b_check
from src.db.migrations import DEFAULT_COMPANY_ID, date_to_indian_fy, date_to_return_period, normalize_return_period, return_period_to_fy
from src.db.sample_company import is_sample_company, move_sample_bill_aside
from src.db.workspace_repo import WorkspaceRepository
from src.engine.gst import _q
from src.engine.gstr2b import _norm_relaxed_inv
from src.engine.purchase_bills import reconcile_purchase_bill_batch
from src.ingest.gstr2b_json import parse_gstr2b_json
from src.schemas import BrandProfile, ExpenseCategory, PurchaseBillDraft, PurchaseBillResult, SafeEndState, StoredPurchaseBill, WorkspaceBillApproveRequest, WorkspaceStateResponse, default_today_ist


class BillsRepository:

    """Purchase bills, document storage, and bill synchronization repository."""



    def __init__(self, db: DatabaseCore, workspace: WorkspaceRepository) -> None:
        self._db = db
        self._workspace = workspace



    def reconcile_and_sync_bills(
        self,
        conn: sqlite3.Connection,
        *,
        company_id: str = DEFAULT_COMPANY_ID,
        profile: BrandProfile,
        booking_date: date | None = None,
        now: str | None = None,
    ) -> list[PurchaseBillDraft]:
        items = self._db._load_drafts_with_meta(conn, company_id=company_id)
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
                    taxable_value = ?,
                    cgst = ?,
                    sgst = ?,
                    igst = ?,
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
                    str(_q(res.taxable_value)),
                    str(_q(res.cgst)),
                    str(_q(res.sgst)),
                    str(_q(res.igst)),
                    str(_q(res.eligible_goods_itc)),
                    str(_q(res.eligible_services_itc)),
                    str(_q(res.blocked_itc)),
                    ts if now else existing_ts,
                    res.bill_id,
                    company_id,
                ),
            )
        return drafts



    def check_unique_vendor_invoice_conflict(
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

        with self._db._write_tx() as conn:
            cid = self._db._resolve_company_id(conn, company_id)
            fy_start = self._db._read_company_fy_start(conn, cid)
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
                "SELECT sort_order, company_id, draft_json, updated_at FROM purchase_bills WHERE bill_id = ?",
                (bill_id,),
            ).fetchone()
            if existing is not None and str(existing["company_id"]) != cid:
                owner_cid = str(existing["company_id"])
                if is_sample_company(conn, owner_cid):
                    # The sample company never blocks a real upload: re-label its copy.
                    move_sample_bill_aside(conn, owner_cid, bill_id)
                    existing = None
                else:
                    raise ValueError(f"Bill '{bill_id}' belongs to a different company.")
            stored_received_on: date | None = None
            if existing is not None:
                stored_draft = _stored_draft(
                    str(existing["draft_json"]), str(existing["updated_at"] or "")
                )
                stored_received_on = stored_draft.received_on
                if stored_draft.credit_choice:
                    merged_choices = dict(stored_draft.credit_choice)
                    merged_choices.update(normalized_draft.credit_choice)
                    normalized_draft = normalized_draft.model_copy(
                        update={"credit_choice": merged_choices}
                    )
            resolved_received_on = (
                stored_received_on
                if stored_received_on is not None
                else (normalized_draft.received_on or default_today_ist())
            )
            normalized_draft = normalized_draft.model_copy(
                update={"received_on": resolved_received_on}
            )

            conflict_id = self.check_unique_vendor_invoice_conflict(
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

            profile = self._db._read_brand_profile(conn, company_id=cid)
            sort_order = (
                int(existing["sort_order"])
                if existing is not None
                else self._db._next_seq(conn, "purchase_bills", "sort_order")
            )
            try:
                conn.execute(
                    """
                    INSERT INTO purchase_bills (
                        bill_id, sort_order, company_id, return_period, vendor_gstin, invoice_fy,
                        draft_json, result_json, safe_end_state,
                        posted_to_ledger, founder_approved, vendor_name, invoice_no,
                        total_amount, taxable_value, cgst, sgst, igst,
                        eligible_goods_itc, eligible_services_itc, blocked_itc, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                        str(_q(normalized_draft.taxable_value)),
                        str(_q(normalized_draft.cgst)),
                        str(_q(normalized_draft.sgst)),
                        str(_q(normalized_draft.igst)),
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

            drafts = self.reconcile_and_sync_bills(
                conn,
                company_id=cid,
                profile=profile,
                booking_date=booking_date,
                now=now,
            )
            refresh_gstr2b_check(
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
            if row is None:
                raise RuntimeError(f"Saved purchase bill row '{bill_id}' was not found.")
            result = PurchaseBillResult.model_validate_json(str(row["result_json"]))
            self._db._insert_audit(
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
        state = self._workspace.get_workspace_state(company_id=cid)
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
        with self._db._write_tx() as conn:
            cid = self._db._resolve_company_id(conn, company_id)
            resolved_cid = cid
            row = conn.execute(
                "SELECT draft_json, return_period, invoice_fy, updated_at FROM purchase_bills WHERE bill_id = ? AND company_id = ?",
                (target_id, cid),
            ).fetchone()
            if row is None:
                return None, self._workspace.read_workspace_state_conn(conn, company_id=cid), f"Bill '{target_id}' was not found."

            existing_draft = _stored_draft(
                str(row["draft_json"]), str(row["updated_at"] or "")
            )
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
            if req.place_of_supply is not None:
                updates["place_of_supply"] = req.place_of_supply.strip()
            if req.hsn_or_sac is not None:
                updates["hsn_or_sac"] = req.hsn_or_sac.strip()
            if req.description is not None:
                updates["description"] = req.description.strip()
            if req.currency is not None:
                updates["currency"] = req.currency.strip().upper()
            if req.usd_amount is not None:
                updates["usd_amount"] = _q(req.usd_amount)
            if req.round_off is not None:
                updates["round_off"] = _q(req.round_off)
            if req.other_charges is not None:
                updates["other_charges"] = _q(req.other_charges)
            if req.founder_category is not None:
                updates["founder_category"] = req.founder_category
            if req.rcm_choice is not None:
                updates["rcm_choice"] = req.rcm_choice
            if req.claim_credit is not None:
                updates["claim_credit"] = req.claim_credit
            if req.buyer_gstin_on_bill is not None:
                updates["buyer_gstin_on_bill"] = req.buyer_gstin_on_bill

            if req.fx_rate is not None:
                updates["fx_rate"] = _q(req.fx_rate)
            existing_currency = (existing_draft.currency or "INR").strip().upper() or "INR"
            effective_currency = str(updates.get("currency", existing_currency)).strip().upper() or "INR"
            effective_usd = updates.get("usd_amount", _q(existing_draft.usd_amount))
            effective_fx = updates.get("fx_rate", _q(existing_draft.fx_rate))
            fx_changed = (
                "fx_rate" in updates
                and updates["fx_rate"] != _q(existing_draft.fx_rate)
            )
            currency_changed = (
                "currency" in updates and updates["currency"] != existing_currency
            )
            usd_changed = (
                "usd_amount" in updates
                and updates["usd_amount"] != _q(existing_draft.usd_amount)
            )
            if (
                (fx_changed or currency_changed or usd_changed)
                and (
                    effective_currency not in {"INR", ""}
                    or existing_currency not in {"INR", ""}
                )
                and effective_usd > ZERO
                and effective_fx > ZERO
                and req.taxable_value is None
                and req.total_amount is None
            ):
                recomputed_inr = _q(effective_usd * effective_fx)
                updates["taxable_value"] = recomputed_inr
                updates["total_amount"] = recomputed_inr
            if req.fx_rate_source is not None:
                updates["fx_rate_source"] = req.fx_rate_source.strip()
            elif fx_changed and effective_usd > ZERO:
                updates["fx_rate_source"] = (
                    "Founder-confirmed GAAP / bank rate (CGST Rule 34(2))"
                )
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
            fy_start = self._db._read_company_fy_start(conn, cid)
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

            conflict_id = self.check_unique_vendor_invoice_conflict(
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
            profile = self._db._read_brand_profile(conn, company_id=cid)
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

            drafts = self.reconcile_and_sync_bills(
                conn,
                company_id=cid,
                profile=profile,
                booking_date=req.booking_date,
                now=now,
            )
            refresh_gstr2b_check(
                conn,
                company_id=cid,
                profile=profile,
                drafts=drafts,
                booking_date=req.booking_date,
                return_period=bill_period,
            )
            res_row = conn.execute(
                "SELECT result_json FROM purchase_bills WHERE bill_id = ?",
                (target_id,),
            ).fetchone()
            if res_row is None:
                raise RuntimeError(f"Updated purchase bill row '{target_id}' was not found.")
            result = PurchaseBillResult.model_validate_json(str(res_row["result_json"]))
            action = (
                "bill_approved"
                if result.safe_end_state == SafeEndState.AUTO_VERIFIED
                else "bill_updated_still_held"
            )
            self._db._insert_audit(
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
        return result, self._workspace.get_workspace_state(company_id=resolved_cid), None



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
            return False, self._workspace.get_workspace_state(company_id=company_id)
        now = _now_iso()
        resolved_cid = DEFAULT_COMPANY_ID
        with self._db._write_tx() as conn:
            cid = self._db._resolve_company_id(conn, company_id)
            resolved_cid = cid
            existing = conn.execute(
                "SELECT vendor_name, invoice_no, return_period FROM purchase_bills WHERE bill_id = ? AND company_id = ?",
                (target_id, cid),
            ).fetchone()
            if existing is None:
                return False, self._workspace.read_workspace_state_conn(conn, company_id=cid)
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
            profile = self._db._read_brand_profile(conn, company_id=cid)
            drafts = self.reconcile_and_sync_bills(conn, company_id=cid, profile=profile, now=now)
            refresh_gstr2b_check(
                conn,
                company_id=cid,
                profile=profile,
                drafts=drafts,
                return_period=bill_period,
            )
            self._db._insert_audit(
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
        return True, self._workspace.get_workspace_state(company_id=resolved_cid)



    def set_bill_credit_choice(
        self,
        bill_id: str,
        return_period: str,
        choice: str,
        *,
        company_id: str | None = None,
        actor: str = "founder",
    ) -> PurchaseBillDraft:
        """Save or clear one bill's credit choice for a return period."""
        target_id = bill_id.strip()
        period = normalize_return_period(return_period)
        if not period:
            raise ValueError("return_period must be MMYYYY (e.g. '122026').")
        clean_choice = choice.strip().lower()
        allowed = {"", "claim", "hold", "reject", "already_claimed"}
        if clean_choice not in allowed:
            raise ValueError(
                "choice must be claim, hold, reject, already_claimed, or blank to remove."
            )
        if not target_id:
            raise LookupError("Bill was not found.")
        with self._db._write_tx() as conn:
            cid = self._db._resolve_company_id(conn, company_id)
            row = conn.execute(
                """
                SELECT draft_json, result_json, updated_at
                FROM purchase_bills
                WHERE bill_id = ? AND company_id = ?
                """,
                (target_id, cid),
            ).fetchone()
            if row is None:
                raise LookupError(f"Bill '{target_id}' was not found.")
            now = _now_iso()
            raw_result = str(row["result_json"] or "").strip()
            if (
                raw_result
                and raw_result != "{}"
                and PurchaseBillResult.model_validate_json(raw_result).is_rcm
            ):
                raise ValueError(
                    "Reverse-charge bills pay GST in any case, so no credit choice can be saved."
                )
            draft = PurchaseBillDraft.model_validate_json(str(row["draft_json"]))
            choices = dict(draft.credit_choice)
            if clean_choice:
                choices[period] = clean_choice
            else:
                choices.pop(period, None)
            updated = draft.model_copy(update={"credit_choice": choices})
            conn.execute(
                """
                UPDATE purchase_bills
                SET draft_json = ?, updated_at = ?
                WHERE bill_id = ? AND company_id = ?
                """,
                (updated.model_dump_json(), now, target_id, cid),
            )
            action_label = clean_choice or "cleared"
            self._db._insert_audit(
                conn,
                company_id=cid,
                entity_type="purchase_bill",
                entity_id=target_id,
                action="bill_credit_choice_saved",
                actor=actor,
                detail=(
                    f"Bill {target_id} credit choice for {period}: {action_label}."
                ),
                created_at=now,
            )
        return updated

    def get_period_stored_bills(
        self,
        *,
        return_period: str,
        company_id: str | None = None,
    ) -> list[StoredPurchaseBill]:
        """Return persisted purchase bills for a company and MMYYYY return period.

        Also includes eligible prior-period booked bills when they appear on the
        latest saved GSTR-2B for this period (Sec 16(4) deadline enforced by the engine),
        so late supplier GSTR-1 filings match automatically during GSTR-3B replay
        without manual carry-forward IDs.
        """
        period = normalize_return_period(return_period)
        if not period:
            raise ValueError("return_period must be MMYYYY (e.g. '122026').")
        with self._db._connect() as conn:
            cid = self._db._resolve_company_id(conn, company_id)
            rows: list[Any] = list(
                conn.execute(
                    """
                    SELECT bill_id, draft_json, result_json, updated_at,
                           company_id, return_period, invoice_fy, sort_order
                    FROM purchase_bills
                    WHERE company_id = ? AND return_period = ?
                    ORDER BY sort_order ASC
                    """,
                    (cid, period),
                ).fetchall()
            )
            extra_rows: list[Any] = []
            g2b_row = conn.execute(
                """
                SELECT gstr2b_json FROM gstr2b_recon_runs
                WHERE company_id = ? AND return_period = ?
                ORDER BY rowid DESC LIMIT 1
                """,
                (cid, period),
            ).fetchone()
            if g2b_row is not None:
                doc = parse_gstr2b_json(str(g2b_row["gstr2b_json"] or ""))
                match_keys = {
                    (
                        row.supplier_gstin.strip().upper(),
                        _norm_relaxed_inv(row.invoice_no),
                    )
                    for row in (*doc.invoices, *doc.credit_debit_notes)
                    if row.invoice_no.strip()
                }
                if match_keys:
                    candidates = conn.execute(
                        """
                        SELECT bill_id, draft_json, result_json, updated_at,
                               company_id, return_period, invoice_fy, sort_order
                        FROM purchase_bills
                        WHERE company_id = ? AND return_period != ?
                        ORDER BY sort_order ASC
                        """,
                        (cid, period),
                    ).fetchall()
                    for candidate in candidates:
                        raw_result = str(candidate["result_json"] or "").strip()
                        if not raw_result or raw_result == "{}":
                            continue
                        draft = _stored_draft(
                            str(candidate["draft_json"]),
                            str(candidate["updated_at"] or ""),
                        )
                        if draft.invoice_date is None:
                            continue
                        key = (
                            draft.vendor_gstin.strip().upper(),
                            _norm_relaxed_inv(draft.invoice_no),
                        )
                        if key not in match_keys:
                            continue
                        result = PurchaseBillResult.model_validate_json(raw_result)
                        if (
                            not result.posted_to_ledger
                            or result.is_rcm
                            or result.safe_end_state == SafeEndState.HARD_INTEGRITY_BLOCK
                        ):
                            continue
                        # Prior-period bill already posted in an earlier month: keep it
                        # matchable for GSTR-2B replay without re-counting its ledger
                        # postings or RCM again in this period's filing compiler loops.
                        prior_row = dict(candidate)
                        prior_row["result_json"] = result.model_copy(
                            update={"posted_to_ledger": False}
                        ).model_dump_json()
                        extra_rows.append(prior_row)
                    if extra_rows:
                        rows = list(rows) + extra_rows
                        rows.sort(
                            key=lambda r: (int(r["sort_order"]), str(r["bill_id"]))
                        )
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
            draft = _stored_draft(str(row["draft_json"]), str(row["updated_at"]))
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



    def get_saved_drafts(
        self,
        *,
        company_id: str | None = None,
        return_period: str | None = None,
    ) -> list[PurchaseBillDraft]:
        norm_period = normalize_return_period(return_period)
        with self._db._connect() as conn:
            cid = self._db._resolve_company_id(conn, company_id)
            return [
                d
                for _, d, _, _, _, _ in self._db._load_drafts_with_meta(
                    conn,
                    company_id=cid,
                    return_period=norm_period,
                )
            ]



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
        with self._db._write_tx() as conn:
            cid = self._db._resolve_company_id(conn, company_id)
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
        with self._db._connect() as conn:
            cid = self._db._resolve_company_id(conn, company_id)
            row = conn.execute(
                "SELECT filename, mime_type, file_bytes FROM bill_documents WHERE bill_id = ? AND company_id = ?",
                (bill_id.strip(), cid),
            ).fetchone()
            if row is None:
                return None
            return str(row["filename"]), str(row["mime_type"]), bytes(row["file_bytes"])



    def get_bill_document_ids(self, *, company_id: str | None = None) -> set[str]:
        """Return all bill_ids that have raw document bytes stored locally."""
        with self._db._connect() as conn:
            cid = self._db._resolve_company_id(conn, company_id)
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
        with self._db._connect() as conn:
            cid = self._db._resolve_company_id(conn, company_id)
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
        with self._db._connect() as conn:
            cid = self._db._resolve_company_id(conn, company_id)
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
        with self._db._write_tx() as conn:
            cid = self._db._resolve_company_id(conn, company_id)
            resolved_cid = cid
            profile = self._db._read_brand_profile(conn, company_id=cid)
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
                id_pairs = [(cid, bid) for bid in removed_ids]
                conn.executemany(
                    "DELETE FROM purchase_bills WHERE company_id = ? AND bill_id = ?",
                    id_pairs,
                )
                conn.executemany(
                    "DELETE FROM gmail_synced_attachments WHERE company_id = ? AND bill_id = ?",
                    id_pairs,
                )
                conn.executemany(
                    "DELETE FROM bill_documents WHERE company_id = ? AND bill_id = ?",
                    id_pairs,
                )
                profile = self._db._read_brand_profile(conn, company_id=cid)
                drafts = self.reconcile_and_sync_bills(
                    conn, company_id=cid, profile=profile, now=now
                )
                refresh_gstr2b_check(conn, company_id=cid, profile=profile, drafts=drafts)
                self._db._insert_audit(
                    conn,
                    company_id=cid,
                    entity_type="purchase_bill",
                    entity_id="cleanup",
                    action="bills_cleaned",
                    actor=actor,
                    detail=f"Removed {len(removed_ids)} failed or unreadable bill import(s).",
                    created_at=now,
                )
        return len(removed_ids), self._workspace.get_workspace_state(company_id=resolved_cid)
