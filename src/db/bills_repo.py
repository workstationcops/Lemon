"""Lemon D2C OS SQLite repository: Purchase bills, document storage, and bill synchronization repository.

Pure deterministic stdlib sqlite3 persistence: zero AI imports and exact Decimal only.
"""

from __future__ import annotations

import hashlib
import re
import sqlite3

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from difflib import SequenceMatcher
from typing import Any

from src.db.base import ZERO, _new_uuid_id, _now_iso, _stored_draft
from src.db.base import DatabaseCore
from src.db.gstr2b_check import refresh_gstr2b_check
from src.db.migrations import DEFAULT_COMPANY_ID, date_to_indian_fy, date_to_return_period, normalize_return_period, return_period_to_fy
from src.db.productivity_repo import ProductivityRepository, _row_to_vendor_memory
from src.db.sample_company import is_sample_company, move_sample_bill_aside
from src.db.workspace_repo import WorkspaceRepository
from src.engine.autopilot import number_note
from src.engine.gst import _q, _q_fx, format_fx_rate, format_inr
from src.engine.gstr2b import ReportedInvoices
from src.engine.purchase_bills import (
    is_clean_bill_for_bulk_approval,
    reconcile_purchase_bill_batch,
    verify_and_book_purchase_bill,
)
from src.engine.reading_record import (
    COMPARED_RIGHT,
    COMPARED_WRONG,
    SKIPPED,
    corrected_details,
)
from src.engine.supplier_numbers import (
    known_number,
    lacks_a_valid_number,
    with_known_number,
)
from src.engine.vendor_memory import (
    apply_vendor_memory_to_draft,
    derive_memory_fields_from_bill,
    match_vendor_memory,
    should_learn_from_bill,
)
from src.ingest.gstr2b_json import parse_gstr2b_json
from src.ingest.second_look import INVOICE_DATE, INVOICE_NO, TOTAL, VENDOR_GSTIN, VENDOR_NAME
from src.schemas import AuditEventRecord, AutonomyMode, BrandProfile, ExpenseCategory, PurchaseBillDraft, PurchaseBillResult, ReverseChargeKind, SafeEndState, StoredPurchaseBill, WorkspaceBillApproveRequest, WorkspaceStateResponse, default_today_ist


_CATEGORY_NAMES = {
    ExpenseCategory.INVENTORY_GOODS: "Stock",
    ExpenseCategory.PACKAGING_GOODS: "Packaging",
    ExpenseCategory.META_ADS_SERVICE: "Meta ads",
    ExpenseCategory.LOGISTICS_SERVICE: "Courier",
    ExpenseCategory.PAYMENT_GATEWAY_SERVICE: "Payment gateway",
    ExpenseCategory.FOREIGN_SAAS_RCM: "Foreign software",
    ExpenseCategory.BLOCKED_SEC_17_5: "Meals or personal, no credit",
    ExpenseCategory.OTHER_OVERHEAD: "Other expense",
}
_STATE_NAMES = {
    SafeEndState.AUTO_VERIFIED: "Ready in your books",
    SafeEndState.NEEDS_REVIEW: "Waiting in To-Do",
    SafeEndState.HARD_INTEGRITY_BLOCK: "Not booked, a detail does not add up",
}


def _reverse_charge_name(kind: ReverseChargeKind | None) -> str:
    if kind is None:
        return ""
    if kind == ReverseChargeKind.NONE:
        return "No"
    return kind.value.replace("_", " ").capitalize()


def _yes_no(value: bool | None) -> str:
    return "Not checked" if value is None else "Yes" if value else "No"


def _bill_status_note(result: PurchaseBillResult) -> str:
    """One plain line for the edit history: where the bill stands and what credit it gives."""
    credit = _q(result.eligible_goods_itc + result.eligible_services_itc)
    note = f"{_STATE_NAMES[result.safe_end_state]}."
    if result.safe_end_state == SafeEndState.AUTO_VERIFIED:
        note += f" GST credit {format_inr(credit)}." if credit else " No GST credit."
    return note


def _describe_bill_changes(before: PurchaseBillDraft, after: PurchaseBillDraft) -> str:
    """Return a concise plain-English summary of fields changed during a bill edit."""
    changes: list[str] = []
    text_checks: tuple[tuple[str, str, str], ...] = (
        ("Supplier", before.vendor_name.strip(), after.vendor_name.strip()),
        ("Supplier GSTIN", before.vendor_gstin.strip(), after.vendor_gstin.strip()),
        ("Invoice no.", before.invoice_no.strip(), after.invoice_no.strip()),
        (
            "Bill date",
            before.invoice_date.isoformat() if before.invoice_date else "",
            after.invoice_date.isoformat() if after.invoice_date else "",
        ),
        ("Place of supply", before.place_of_supply.strip(), after.place_of_supply.strip()),
        ("HSN/SAC", before.hsn_or_sac.strip(), after.hsn_or_sac.strip()),
        ("Description", before.description.strip(), after.description.strip()),
        ("Currency", before.currency.strip().upper(), after.currency.strip().upper()),
        (
            "Category",
            _CATEGORY_NAMES.get(before.founder_category, "") if before.founder_category else "",
            _CATEGORY_NAMES.get(after.founder_category, "") if after.founder_category else "",
        ),
        (
            "Reverse charge",
            _reverse_charge_name(before.rcm_choice),
            _reverse_charge_name(after.rcm_choice),
        ),
    )
    for label, old_val, new_val in text_checks:
        if old_val != new_val:
            changes.append(f"{label} from {old_val or 'blank'} to {new_val or 'blank'}")

    money_checks: tuple[tuple[str, Decimal | str, Decimal | str], ...] = (
        ("Taxable value", _q(before.taxable_value), _q(after.taxable_value)),
        ("CGST", _q(before.cgst), _q(after.cgst)),
        ("SGST", _q(before.sgst), _q(after.sgst)),
        ("IGST", _q(before.igst), _q(after.igst)),
        ("Other charges", _q(before.other_charges), _q(after.other_charges)),
        ("Round off", _q(before.round_off), _q(after.round_off)),
        ("Total", _q(before.total_amount), _q(after.total_amount)),
        ("Foreign amount", _q(before.usd_amount), _q(after.usd_amount)),
        ("Exchange rate", format_fx_rate(before.fx_rate), format_fx_rate(after.fx_rate)),
    )
    for label, old_amt, new_amt in money_checks:
        if old_amt != new_amt:
            changes.append(f"{label} from {old_amt} to {new_amt}")

    if before.claim_credit != after.claim_credit:
        changes.append(
            f"GST credit claimed from {_yes_no(before.claim_credit)} to {_yes_no(after.claim_credit)}"
        )
    if before.buyer_gstin_on_bill != after.buyer_gstin_on_bill:
        changes.append(
            f"Your GST number on the bill from {_yes_no(before.buyer_gstin_on_bill)} "
            f"to {_yes_no(after.buyer_gstin_on_bill)}"
        )
    return ", ".join(changes)


def is_same_amount(one: Decimal, two: Decimal) -> bool:
    """Two readings of one bill can differ by a rupee of rounding. A credit note is saved negative."""
    return abs(abs(one) - abs(two)) <= Decimal("1.00")


class DuplicateBillError(ValueError):
    """The same bill is already saved: same supplier, number, year and amount."""

    def __init__(self, invoice_no: str, vendor_gstin: str, invoice_fy: str, bill_id: str) -> None:
        super().__init__(
            f"Duplicate bill: invoice '{invoice_no}' from vendor GSTIN '{vendor_gstin}' "
            f"in FY {invoice_fy} already exists (bill_id={bill_id})."
        )
        self.bill_id = bill_id


@dataclass(frozen=True)
class _SavedDraft:
    """A bill that is written down but not checked against the books yet."""

    bill_id: str
    period: str
    approved_by_memory: bool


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
        """Check all bills against each other and write down what became of each one.

        A bill that is now in the books can show what a hard-to-read GST number of the same
        supplier should be. Then the bills are checked once more.
        """
        drafts = self._check_and_write(
            conn, company_id=company_id, profile=profile, booking_date=booking_date, now=now
        )
        put_right = self._use_known_numbers(conn, company_id, drafts, profile.brand_gstin)
        if put_right is None:
            return drafts
        drafts = self._check_and_write(
            conn, company_id=company_id, profile=profile, booking_date=booking_date, now=now
        )
        for period in sorted(put_right):
            refresh_gstr2b_check(
                conn,
                company_id=company_id,
                profile=profile,
                drafts=drafts,
                booking_date=booking_date,
                return_period=period,
            )
        return drafts

    def _known_suppliers(
        self, conn: sqlite3.Connection, company_id: str
    ) -> list[tuple[str, str]]:
        """Name and GST number of every supplier in the books or remembered by the founder."""
        rows = conn.execute(
            """
            SELECT vendor_name, vendor_gstin FROM purchase_bills
            WHERE company_id = ? AND safe_end_state = 'auto_verified' AND vendor_gstin != ''
            UNION
            SELECT vendor_name, vendor_gstin FROM vendor_memory
            WHERE company_id = ? AND vendor_gstin != ''
            """,
            (company_id, company_id),
        ).fetchall()
        return [(str(row["vendor_name"]), str(row["vendor_gstin"])) for row in rows]

    def _use_known_numbers(
        self,
        conn: sqlite3.Connection,
        company_id: str,
        drafts: Sequence[PurchaseBillDraft],
        own_gstin: str,
    ) -> set[str] | None:
        """Put misread GST numbers right, or note the known one for the founder to compare.

        Returns the months of the bills that were put right, or None when nothing has changed.
        """
        waiting = [draft for draft in drafts if lacks_a_valid_number(draft)]
        if not waiting:
            return None
        suppliers = self._known_suppliers(conn, company_id)
        periods: set[str] = set()
        has_changed = False
        for draft in waiting:
            known = known_number(draft, suppliers, own_gstin=own_gstin)
            row = conn.execute(
                """
                SELECT return_period, invoice_fy FROM purchase_bills
                WHERE bill_id = ? AND company_id = ?
                """,
                (draft.bill_id, company_id),
            ).fetchone()
            better = draft.model_copy(update={"known_gstin": known.gstin})
            if known.is_small_slip and not self._is_number_taken(
                conn, company_id, draft, known.gstin, str(row["invoice_fy"] or "")
            ):
                better = with_known_number(draft, known.gstin)
                periods.add(str(row["return_period"] or ""))
                self._note_known_number(conn, company_id, better)
            if better != draft:
                has_changed = True
                conn.execute(
                    """
                    UPDATE purchase_bills SET draft_json = ?, vendor_gstin = ?
                    WHERE bill_id = ? AND company_id = ?
                    """,
                    (
                        better.model_dump_json(),
                        better.vendor_gstin.strip().upper(),
                        draft.bill_id,
                        company_id,
                    ),
                )
        return periods if has_changed else None

    def _note_known_number(
        self, conn: sqlite3.Connection, company_id: str, draft: PurchaseBillDraft
    ) -> None:
        """Keep in the history which GST number was read and which one Lemon used."""
        self._db._insert_audit(
            conn,
            company_id=company_id,
            entity_type="purchase_bill",
            entity_id=draft.bill_id,
            action="bill_corrected_by_itself",
            actor="lemon",
            detail=f"{number_note(draft)} It was read as {draft.gstin_as_read}.",
            created_at=_now_iso(),
        )

    def _is_number_taken(
        self,
        conn: sqlite3.Connection,
        company_id: str,
        draft: PurchaseBillDraft,
        gstin: str,
        invoice_fy: str,
    ) -> bool:
        """True when a bill with this GST number and bill number is saved, whatever its amount."""
        try:
            return self.check_unique_vendor_invoice_conflict(
                conn,
                company_id=company_id,
                vendor_gstin=gstin,
                invoice_no=draft.invoice_no,
                invoice_fy=invoice_fy,
                exclude_bill_id=draft.bill_id,
                total_amount=draft.total_amount,
            )
        except DuplicateBillError:
            return True

    def _check_and_write(
        self,
        conn: sqlite3.Connection,
        *,
        company_id: str,
        profile: BrandProfile,
        booking_date: date | None,
        now: str | None,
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
        pairs = [
            (draft, existing_ts, res)
            for (_, draft, existing_ts, _, _, _), res in zip(items, batch.bills, strict=True)
        ]
        # Stopped bills first: only bills that are not stopped must have a number of their own.
        pairs.sort(key=lambda pair: pair[2].safe_end_state != SafeEndState.HARD_INTEGRITY_BLOCK)
        for draft, existing_ts, res in pairs:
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



    def _name_on_digital_bills(
        self, conn: sqlite3.Connection, company_id: str, draft: PurchaseBillDraft
    ) -> str:
        """A photo can lose a letter of a name. The same GST number on a digital bill has it right."""
        name = draft.vendor_name
        gstin = draft.vendor_gstin.strip().upper()
        if not gstin or not name.strip() or draft.extractor_mode.startswith("deterministic_"):
            return name
        rows = conn.execute(
            """
            SELECT vendor_name FROM purchase_bills
            WHERE company_id = ? AND vendor_gstin = ?
              AND json_extract(draft_json, '$.extractor_mode') LIKE 'deterministic#_%' ESCAPE '#'
            ORDER BY updated_at DESC LIMIT 1
            """,
            (company_id, gstin),
        ).fetchall()
        for row in rows:
            known = str(row["vendor_name"])
            if SequenceMatcher(None, known.lower(), name.lower()).ratio() * 10 >= 8:
                return known
        return name

    def check_unique_vendor_invoice_conflict(
        self,
        conn: sqlite3.Connection,
        *,
        company_id: str,
        vendor_gstin: str,
        invoice_no: str,
        invoice_fy: str,
        exclude_bill_id: str,
        total_amount: Decimal,
    ) -> bool:
        """True when a bill with this number but another amount is saved. The same bill raises."""
        norm_gstin = vendor_gstin.strip().upper()
        norm_inv = invoice_no.strip().upper()
        if (
            not norm_gstin
            or not norm_inv
            or "?" in norm_inv
            or "UNCLEAR" in norm_inv
            or total_amount == ZERO  # not read yet, so nobody can say that it is the same bill
        ):
            return False
        rows = conn.execute(
            """
            SELECT bill_id, total_amount FROM purchase_bills
            WHERE company_id = ?
              AND vendor_gstin = ?
              AND UPPER(TRIM(invoice_no)) = ?
              AND invoice_fy = ?
              AND bill_id != ?
            """,
            (company_id, norm_gstin, norm_inv, invoice_fy, exclude_bill_id),
        ).fetchall()
        for row in rows:
            if is_same_amount(Decimal(str(row["total_amount"])), total_amount):
                raise DuplicateBillError(invoice_no, norm_gstin, invoice_fy, str(row["bill_id"]))
        return bool(rows)



    def _refuse_same_bill_by_name(
        self,
        conn: sqlite3.Connection,
        draft: PurchaseBillDraft,
        *,
        company_id: str,
        invoice_fy: str,
        exclude_bill_id: str,
    ) -> None:
        """A supplier abroad has no GST number, so its name says who it is.

        They send the bill, and then a payment receipt with the same number and amount on it. The
        receipt is not a second bill.
        """

        def name_of(one: PurchaseBillDraft) -> str:
            return "".join(letter for letter in one.vendor_name.lower() if letter.isalnum())

        def amount_of(one: PurchaseBillDraft) -> tuple[str, Decimal]:
            """As printed. The rupee value of a foreign bill depends on the day's rate."""
            if one.usd_amount:
                return one.currency.strip().upper(), abs(one.usd_amount)
            return "INR", abs(one.total_amount)

        number = draft.invoice_no.strip().upper()
        if draft.vendor_gstin.strip() or not number or "?" in number or not name_of(draft):
            return
        if amount_of(draft)[1] == ZERO:
            return
        rows = conn.execute(
            """
            SELECT bill_id, draft_json FROM purchase_bills
            WHERE company_id = ? AND vendor_gstin = '' AND UPPER(TRIM(invoice_no)) = ?
              AND invoice_fy = ? AND bill_id != ?
            """,
            (company_id, number, invoice_fy, exclude_bill_id),
        ).fetchall()
        for row in rows:
            saved = PurchaseBillDraft.model_validate_json(str(row["draft_json"]))
            if (
                name_of(saved) == name_of(draft)
                and amount_of(saved) == amount_of(draft)
                and saved.is_credit_note == draft.is_credit_note
            ):
                raise DuplicateBillError(number, "", invoice_fy, str(row["bill_id"]))

    def save_purchase_bill(
        self,
        draft: PurchaseBillDraft,
        *,
        booking_date: date | None = None,
        return_period: str | None = None,
        company_id: str | None = None,
        actor: str = "founder",
    ) -> tuple[PurchaseBillResult, WorkspaceStateResponse]:
        """Save one bill. The same bill again raises, and nothing is written."""
        with self._db._write_tx() as conn:
            cid = self._db._resolve_company_id(conn, company_id)
            saved = self._put_draft(
                conn,
                draft,
                cid=cid,
                booking_date=booking_date,
                explicit_period=normalize_return_period(return_period),
            )
            results = self._book_saved(
                conn, [saved], cid=cid, booking_date=booking_date, actor=actor
            )
        state = self._workspace.get_workspace_state(company_id=cid)
        return results[saved.bill_id], state

    def save_purchase_bills(
        self,
        drafts: Sequence[PurchaseBillDraft],
        *,
        booking_date: date | None = None,
        company_id: str | None = None,
        actor: str = "founder",
    ) -> dict[str, PurchaseBillResult | ValueError]:
        """Save many bills and check the books once, not once for every bill.

        A bill that cannot be saved (a copy of one you have) comes back as its error. It never
        stops the others.
        """
        found: dict[str, PurchaseBillResult | ValueError] = {}
        saved: list[_SavedDraft] = []
        with self._db._write_tx() as conn:
            cid = self._db._resolve_company_id(conn, company_id)
            for draft in drafts:
                try:
                    saved.append(
                        self._put_draft(
                            conn, draft, cid=cid, booking_date=booking_date, explicit_period=""
                        )
                    )
                except ValueError as exc:
                    found[draft.bill_id] = exc
            if saved:
                found.update(
                    self._book_saved(conn, saved, cid=cid, booking_date=booking_date, actor=actor)
                )
        return found

    def _put_draft(
        self,
        conn: sqlite3.Connection,
        draft: PurchaseBillDraft,
        *,
        cid: str,
        booking_date: date | None,
        explicit_period: str,
    ) -> _SavedDraft:
        """Write one bill as it was read. The books are checked afterwards (_book_saved)."""
        now = _now_iso()
        bill_id = draft.bill_id.strip() or _new_uuid_id("bill")
        normalized_draft = draft.model_copy(update={"bill_id": bill_id})
        norm_invoice_no = normalized_draft.invoice_no.strip()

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

        profile = self._db._read_brand_profile(conn, company_id=cid)
        if existing is None:
            if lacks_a_valid_number(normalized_draft):
                # Before the search for a copy: a second photo of a bill you have is one, too.
                known = known_number(
                    normalized_draft,
                    self._known_suppliers(conn, cid),
                    own_gstin=profile.brand_gstin,
                )
                if known.is_small_slip:
                    normalized_draft = with_known_number(normalized_draft, known.gstin)
            normalized_draft = normalized_draft.model_copy(
                update={
                    "vendor_name": self._name_on_digital_bills(conn, cid, normalized_draft),
                    "autopilot": profile.autonomy_mode is AutonomyMode.AUTOPILOT,
                    "fx_rule": profile.fx_rule.value,
                }
            )
        norm_vendor_gstin = normalized_draft.vendor_gstin.strip().upper()

        number_is_taken = self.check_unique_vendor_invoice_conflict(
            conn,
            company_id=cid,
            vendor_gstin=norm_vendor_gstin,
            invoice_no=norm_invoice_no,
            invoice_fy=invoice_fy,
            exclude_bill_id=bill_id,
            total_amount=normalized_draft.total_amount,
        )
        if existing is None:
            self._refuse_same_bill_by_name(
                conn,
                normalized_draft,
                company_id=cid,
                invoice_fy=invoice_fy,
                exclude_bill_id=bill_id,
            )

        # Smart Vendor Memory: automatically pre-fill new bills from last month's vendor rule
        auto_approved_by_memory = False
        if (
            existing is None
            and not normalized_draft.vendor_memory_id.strip()
            and (normalized_draft.vendor_name.strip() or normalized_draft.vendor_gstin.strip())
        ):
            mem_rows = conn.execute(
                "SELECT * FROM vendor_memory WHERE company_id = ?",
                (cid,),
            ).fetchall()
            memories = [_row_to_vendor_memory(mr) for mr in mem_rows]
            matched_mem, _reason = match_vendor_memory(
                normalized_draft.vendor_name,
                normalized_draft.vendor_gstin,
                memories,
            )
            if matched_mem is not None:
                was_approved = normalized_draft.founder_approved
                normalized_draft = apply_vendor_memory_to_draft(
                    normalized_draft, matched_mem
                )
                auto_approved_by_memory = (not was_approved) and normalized_draft.founder_approved
                if normalized_draft.vendor_memory_id:
                    conn.execute(
                        "UPDATE vendor_memory SET times_applied = times_applied + 1 WHERE memory_id = ? AND company_id = ?",
                        (matched_mem.memory_id, cid),
                    )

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
                    (
                        SafeEndState.HARD_INTEGRITY_BLOCK
                        if number_is_taken
                        else SafeEndState.NEEDS_REVIEW
                    ).value,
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

        if existing is None and normalized_draft.gstin_as_read:
            self._note_known_number(conn, cid, normalized_draft)
        return _SavedDraft(
            bill_id=bill_id, period=bill_period, approved_by_memory=auto_approved_by_memory
        )

    def _book_saved(
        self,
        conn: sqlite3.Connection,
        saved: Sequence[_SavedDraft],
        *,
        cid: str,
        booking_date: date | None,
        actor: str,
    ) -> dict[str, PurchaseBillResult]:
        """Check the books with the new bills in them, then say what happened to each."""
        now = _now_iso()
        profile = self._db._read_brand_profile(conn, company_id=cid)

        def check_books() -> list[PurchaseBillDraft]:
            return self.reconcile_and_sync_bills(
                conn, company_id=cid, profile=profile, booking_date=booking_date, now=now
            )

        def result_of(bill_id: str) -> PurchaseBillResult:
            row = conn.execute(
                "SELECT result_json FROM purchase_bills WHERE bill_id = ?", (bill_id,)
            ).fetchone()
            if row is None:
                raise RuntimeError(f"Saved purchase bill row '{bill_id}' was not found.")
            return PurchaseBillResult.model_validate_json(str(row["result_json"]))

        drafts = check_books()
        for period in dict.fromkeys(one.period for one in saved):
            refresh_gstr2b_check(
                conn,
                company_id=cid,
                profile=profile,
                drafts=drafts,
                booking_date=booking_date,
                return_period=period,
            )
        by_id = {draft.bill_id: draft for draft in drafts}
        # What a remembered supplier approved still has to hold up. If not, you are asked.
        taken_back = [
            by_id[one.bill_id]
            for one in saved
            if one.approved_by_memory
            and result_of(one.bill_id).safe_end_state != SafeEndState.AUTO_VERIFIED
        ]
        for draft in taken_back:
            conn.execute(
                "UPDATE purchase_bills SET draft_json = ?, founder_approved = 0 WHERE bill_id = ?",
                (draft.model_copy(update={"founder_approved": False}).model_dump_json(), draft.bill_id),
            )
        if taken_back:
            check_books()
        results = {one.bill_id: result_of(one.bill_id) for one in saved}
        for bill_id, result in results.items():
            self._db._insert_audit(
                conn,
                company_id=cid,
                entity_type="purchase_bill",
                entity_id=bill_id,
                action="bill_saved",
                actor=actor,
                detail=(
                    f"{result.vendor_name or 'Unknown supplier'}, "
                    f"{format_inr(result.total_amount)}. {_bill_status_note(result)}"
                ),
                created_at=now,
            )
        return results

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
                "SELECT draft_json, return_period, invoice_fy, updated_at, safe_end_state FROM purchase_bills WHERE bill_id = ? AND company_id = ?",
                (target_id, cid),
            ).fetchone()
            if row is None:
                return None, self._workspace.read_workspace_state_conn(conn, company_id=cid), f"Bill '{target_id}' was not found."

            prev_safe_state = str(row["safe_end_state"] or "")
            existing_draft = _stored_draft(
                str(row["draft_json"]), str(row["updated_at"] or "")
            )
            prev_period = str(row["return_period"] or "")
            prev_fy = str(row["invoice_fy"] or "")
            if req.compared:
                # It says that the reading is right, not what the bill is for.
                req = req.model_copy(update={"founder_approved": existing_draft.founder_approved})
            updates: dict[str, Any] = {
                "founder_approved": req.founder_approved,
                "held_by_founder": existing_draft.held_by_founder and not req.founder_approved,
            }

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
                if updates["vendor_gstin"] != existing_draft.vendor_gstin.strip().upper():
                    # What the founder typed is never put right or compared again.
                    updates.update(gstin_from_photo=False, gstin_as_read="", known_gstin="")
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
            for choice in req.clear_choices:
                updates[choice] = None
            if req.gst_record_date is not None:
                updates["gst_record_date"] = req.gst_record_date
            if updates.get("invoice_date", existing_draft.invoice_date) != existing_draft.invoice_date:
                updates["details_confirmed"] = False  # nobody saw the new date on the page

            if req.fx_rate is not None:
                updates["fx_rate"] = _q_fx(req.fx_rate)
            existing_currency = (existing_draft.currency or "INR").strip().upper() or "INR"
            effective_currency = str(updates.get("currency", existing_currency)).strip().upper() or "INR"
            effective_usd = updates.get("usd_amount", _q(existing_draft.usd_amount))
            existing_fx = _q_fx(existing_draft.fx_rate)
            is_foreign = effective_currency not in {"INR", ""}
            currency_changed = (
                "currency" in updates and updates["currency"] != existing_currency
            )
            if currency_changed and is_foreign and (
                "fx_rate" not in updates
                or (existing_currency != "INR" and updates["fx_rate"] == existing_fx)
            ):
                updates["fx_rate"] = ZERO  # the saved rate is the old currency's
            effective_fx = updates.get("fx_rate", existing_fx)
            fx_changed = effective_fx != existing_fx
            usd_changed = (
                "usd_amount" in updates
                and updates["usd_amount"] != _q(existing_draft.usd_amount)
            )
            # The edit form sends every amount back, so an unchanged rupee figure is not an edit.
            rupees_untouched = all(
                sent is None or _q(sent) == _q(saved)
                for sent, saved in (
                    (req.taxable_value, existing_draft.taxable_value),
                    (req.total_amount, existing_draft.total_amount),
                )
            )
            # Rupees worked out from the saved rate say nothing about another currency or rate.
            rupees_from_old_rate = (
                rupees_untouched
                and existing_currency not in {"INR", ""}
                and existing_fx > ZERO
                and abs(
                    _q(existing_draft.total_amount) - _q(existing_draft.usd_amount * existing_fx)
                )
                <= Decimal("1.00")
            )
            rupees_recomputed = (
                (fx_changed or currency_changed or usd_changed)
                and (is_foreign or existing_currency not in {"INR", ""})
                and effective_usd > ZERO
                and effective_fx > ZERO
                and rupees_untouched
            )
            if rupees_recomputed:
                recomputed_inr = _q(effective_usd * effective_fx)
                updates["taxable_value"] = recomputed_inr
                updates["total_amount"] = recomputed_inr
            elif is_foreign and effective_usd > ZERO and effective_fx <= ZERO and rupees_from_old_rate:
                rupees_recomputed = True
                updates["taxable_value"] = ZERO
                updates["total_amount"] = ZERO
            elif (
                is_foreign
                and effective_usd > ZERO
                and effective_fx <= ZERO
                and not (currency_changed and rupees_untouched)
                and req.total_amount is not None
                and _q(req.total_amount) > ZERO
            ):
                derived_fx = _q_fx(_q(req.total_amount) / effective_usd)
                if Decimal("10.00") <= derived_fx <= Decimal("1000.00"):
                    updates["fx_rate"] = derived_fx
                    effective_fx = derived_fx
                    fx_changed = False  # worked out, not typed: keep the label below
                    if req.fx_rate_source is None:
                        updates["fx_rate_source"] = (
                            "Derived from rupee total (founder confirmed)"
                        )
            rate_removed = is_foreign and fx_changed and effective_fx <= ZERO
            if rate_removed:
                updates["fx_rate_source"] = ""
                updates["fx_rate_date"] = None
            elif req.fx_rate_source is not None:
                updates["fx_rate_source"] = req.fx_rate_source.strip()
            elif fx_changed and effective_usd > ZERO:
                updates["fx_rate_source"] = (
                    "Founder-confirmed GAAP / bank rate (CGST Rule 34(2))"
                )
            if req.fx_rate_date is not None and not rate_removed:
                updates["fx_rate_date"] = req.fx_rate_date

            if req.taxable_value is not None and not rupees_recomputed:
                updates["taxable_value"] = _q(req.taxable_value)
            if req.cgst is not None:
                updates["cgst"] = _q(req.cgst)
            if req.sgst is not None:
                updates["sgst"] = _q(req.sgst)
            if req.igst is not None:
                updates["igst"] = _q(req.igst)
            if req.total_amount is not None and not rupees_recomputed:
                updates["total_amount"] = _q(req.total_amount)

            sent = {
                INVOICE_DATE: req.invoice_date is not None or req.clear_invoice_date,
                INVOICE_NO: req.invoice_no is not None,
                VENDOR_NAME: req.vendor_name is not None,
                TOTAL: req.total_amount is not None or req.usd_amount is not None,
                VENDOR_GSTIN: req.vendor_gstin is not None,
            }
            details_answered = bool(existing_draft.unconfirmed) and req.founder_approved and all(
                sent[detail] for detail in existing_draft.unconfirmed
            )
            if details_answered:
                updates["unconfirmed"] = {}

            updated_draft = existing_draft.model_copy(update=updates)
            corrected = corrected_details(existing_draft, updated_draft)
            updated_draft = updated_draft.model_copy(update={"corrected": corrected})
            if corrected != existing_draft.corrected:
                # The QR code said something else, so it is no longer named as the witness.
                updated_draft = updated_draft.model_copy(update={"qr_details": {}})
            if req.compared:
                answer = COMPARED_WRONG if corrected else COMPARED_RIGHT
                updated_draft = updated_draft.model_copy(
                    update={
                        "compared": SKIPPED if req.compared == SKIPPED else answer,
                        "compared_on": default_today_ist(),
                    }
                )
            profile = self._db._read_brand_profile(conn, company_id=cid)
            if (
                details_answered
                and not existing_draft.founder_approved
                and req.founder_category is None
                and req.rcm_choice is None
            ):
                # The card asked about these details, and about the amounts of a bill that was hard
                # to read. Any other question is still to be asked.
                not_approved = updated_draft.model_copy(update={"founder_approved": False})
                if (
                    verify_and_book_purchase_bill(
                        not_approved.model_copy(update={"confidence": Decimal("1.00")}),
                        brand_state=profile.brand_state,
                        brand_gstin=profile.brand_gstin,
                        booking_date=req.booking_date,
                        _skip_ledger_post=True,
                    ).safe_end_state
                    is SafeEndState.NEEDS_REVIEW
                ):
                    updated_draft = not_approved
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

            number_is_taken = self.check_unique_vendor_invoice_conflict(
                conn,
                company_id=cid,
                vendor_gstin=norm_vendor_gstin,
                invoice_no=norm_invoice_no,
                invoice_fy=invoice_fy,
                exclude_bill_id=target_id,
                total_amount=updated_draft.total_amount,
            )

            now = _now_iso()
            try:
                conn.execute(
                    """
                    UPDATE purchase_bills
                    SET draft_json = ?,
                        vendor_gstin = ?,
                        invoice_no = ?,
                        return_period = ?,
                        invoice_fy = ?,
                        safe_end_state = CASE WHEN ? THEN 'hard_integrity_block'
                                              ELSE safe_end_state END,
                        updated_at = ?
                    WHERE bill_id = ? AND company_id = ?
                    """,
                    (
                        updated_draft.model_dump_json(),
                        norm_vendor_gstin,
                        norm_invoice_no,
                        bill_period,
                        invoice_fy,
                        number_is_taken,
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
            if req.founder_approved and should_learn_from_bill(updated_draft, result):
                mem_rows = conn.execute(
                    "SELECT * FROM vendor_memory WHERE company_id = ?", (cid,)
                ).fetchall()
                existing_mem, _ = match_vendor_memory(
                    updated_draft.vendor_name or result.vendor_name,
                    updated_draft.vendor_gstin or result.vendor_gstin,
                    [_row_to_vendor_memory(mr) for mr in mem_rows],
                )
                derived = derive_memory_fields_from_bill(
                    updated_draft, result, existing=existing_mem
                )
                ProductivityRepository(self._db).learn_vendor_memory_conn(
                    conn,
                    company_id=cid,
                    vendor_name=str(derived["vendor_name"]),
                    vendor_gstin=str(derived["vendor_gstin"]),
                    friendly_label=str(derived["friendly_label"]),
                    expense_category=derived["expense_category"],  # type: ignore[arg-type]
                    claim_credit=bool(derived["claim_credit"]),
                    rcm_choice=derived["rcm_choice"],  # type: ignore[arg-type]
                    default_hsn_or_sac=str(derived["default_hsn_or_sac"]),
                    tds_applicable=bool(derived["tds_applicable"]),
                    tds_section=derived["tds_section"],  # type: ignore[arg-type]
                    tds_deductee_type=derived["tds_deductee_type"],  # type: ignore[arg-type]
                    vendor_pan=str(derived["vendor_pan"]),
                    last_bill_id=str(derived["last_bill_id"]),
                    now=now,
                )
            change_summary = _describe_bill_changes(existing_draft, updated_draft)
            if result.safe_end_state == SafeEndState.AUTO_VERIFIED:
                action = (
                    "bill_edited"
                    if prev_safe_state == SafeEndState.AUTO_VERIFIED.value and change_summary
                    else "bill_approved"
                )
            else:
                action = "bill_updated_still_held"
            detail_parts = [_bill_status_note(result)]
            if req.compared and not change_summary:
                action = "bill_compared" if req.compared != SKIPPED else "bill_not_compared"
                detail_parts = [
                    "You compared it with the bill, and it is right."
                    if req.compared != SKIPPED
                    else "Lemon asked if this bill is right, and you skipped it."
                ]
            if change_summary:
                detail_parts.append(f"Changed: {change_summary}.")
            self._db._insert_audit(
                conn,
                company_id=cid,
                entity_type="purchase_bill",
                entity_id=target_id,
                action=action,
                actor=actor,
                detail=" ".join(detail_parts),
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



    def finish_waiting_bills(
        self, *, company_id: str | None = None, actor: str = "founder"
    ) -> int:
        """Let Autopilot settle the bills that were waiting when it was switched on."""
        now = _now_iso()
        with self._db._write_tx() as conn:
            cid = self._db._resolve_company_id(conn, company_id)
            profile = self._db._read_brand_profile(conn, company_id=cid)
            rows = conn.execute(
                """
                SELECT draft_json, updated_at FROM purchase_bills
                WHERE company_id = ? AND safe_end_state = 'needs_review'
                """,
                (cid,),
            ).fetchall()
            saved = [_stored_draft(str(r["draft_json"]), str(r["updated_at"] or "")) for r in rows]
            waiting = [
                draft for draft in saved if not (draft.founder_approved or draft.held_by_founder)
            ]
            for draft in waiting:
                conn.execute(
                    "UPDATE purchase_bills SET draft_json = ? WHERE bill_id = ? AND company_id = ?",
                    (
                        draft.model_copy(
                            update={"autopilot": True, "fx_rule": profile.fx_rule.value}
                        ).model_dump_json(),
                        draft.bill_id,
                        cid,
                    ),
                )
            if waiting:
                drafts = self.reconcile_and_sync_bills(
                    conn, company_id=cid, profile=profile, now=now
                )
                refresh_gstr2b_check(conn, company_id=cid, profile=profile, drafts=drafts)
            return len(waiting)

    def undo_booked_bill(
        self,
        bill_id: str,
        *,
        company_id: str | None = None,
        actor: str = "founder",
    ) -> tuple[PurchaseBillResult | None, WorkspaceStateResponse]:
        """Take a bill out of the books and back to To-Do. Lemon never books it again by itself."""
        now = _now_iso()
        with self._db._write_tx() as conn:
            cid = self._db._resolve_company_id(conn, company_id)
            row = conn.execute(
                """
                SELECT draft_json, updated_at, return_period FROM purchase_bills
                WHERE bill_id = ? AND company_id = ?
                """,
                (bill_id.strip(), cid),
            ).fetchone()
            if row is None:
                return None, self._workspace.read_workspace_state_conn(conn, company_id=cid)
            draft = _stored_draft(str(row["draft_json"]), str(row["updated_at"] or ""))
            draft = draft.model_copy(update={"founder_approved": False, "held_by_founder": True})
            conn.execute(
                "UPDATE purchase_bills SET draft_json = ? WHERE bill_id = ? AND company_id = ?",
                (draft.model_dump_json(), bill_id.strip(), cid),
            )
            profile = self._db._read_brand_profile(conn, company_id=cid)
            drafts = self.reconcile_and_sync_bills(conn, company_id=cid, profile=profile, now=now)
            refresh_gstr2b_check(
                conn,
                company_id=cid,
                profile=profile,
                drafts=drafts,
                return_period=str(row["return_period"] or ""),
            )
            saved = conn.execute(
                "SELECT result_json FROM purchase_bills WHERE bill_id = ?", (bill_id.strip(),)
            ).fetchone()
            result = PurchaseBillResult.model_validate_json(str(saved["result_json"]))
            self._db._insert_audit(
                conn,
                company_id=cid,
                entity_type="purchase_bill",
                entity_id=bill_id.strip(),
                action="bill_undone",
                actor=actor,
                detail=(
                    f"{result.vendor_name or 'Unknown supplier'}, "
                    f"{format_inr(result.total_amount)}. Taken out of the books by you."
                ),
                created_at=now,
            )
        return result, self._workspace.get_workspace_state(company_id=cid)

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
                rows_in_file = (*doc.invoices, *doc.credit_debit_notes)
                reported = ReportedInvoices(
                    (row.supplier_gstin, row.invoice_no, row.invoice_date) for row in rows_in_file
                )
                if rows_in_file:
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
                        if not reported.has(
                            draft.vendor_gstin, draft.invoice_no, draft.invoice_date
                        ):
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
        total_amount: Decimal | None = None,
        company_id: str | None = None,
    ) -> str | None:
        """Detect cross-inbox CC duplicates by matching Vendor GSTIN (or foreign vendor name) + Invoice No (+ FY).

        With an amount, only a bill of that amount counts. The same number with another amount is
        not a copy: it is saved and stopped, so you see it.
        """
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
            if total_amount is not None and not is_same_amount(draft.total_amount, total_amount):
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
        """Remove unapproved imports without a readable amount, and the brand's own sales invoices.

        A stopped bill that has an amount stays in To-Do: only the founder decides about it.
        """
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
                if (
                    (tot <= ZERO and state == SafeEndState.HARD_INTEGRITY_BLOCK.value)
                    or (
                        tot <= ZERO
                        and draft.extractor_mode
                        in {"gemini_error_fallback", "offline_vision_stub", "empty_input"}
                    )
                    or (tot <= ZERO and not vname)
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

    def list_bill_history(
        self,
        bill_id: str,
        *,
        company_id: str | None = None,
        limit: int = 50,
    ) -> list[AuditEventRecord] | None:
        """Return newest-first audit history for one bill, or None if not found in company."""
        target_id = bill_id.strip()
        if not target_id:
            return None
        safe_limit = max(1, min(int(limit), 200))
        with self._db._connect() as conn:
            cid = self._db._resolve_company_id(conn, company_id)
            exists = conn.execute(
                "SELECT 1 FROM purchase_bills WHERE bill_id = ? AND company_id = ? LIMIT 1",
                (target_id, cid),
            ).fetchone()
            if exists is None:
                return None
            rows = conn.execute(
                """
                SELECT event_id, entity_type, entity_id, action, actor, detail, created_at
                FROM audit_events
                WHERE company_id = ? AND entity_type = 'purchase_bill' AND entity_id = ?
                ORDER BY seq_order DESC
                LIMIT ?
                """,
                (cid, target_id, safe_limit),
            ).fetchall()
        return [
            AuditEventRecord(
                event_id=str(row["event_id"]),
                entity_type=str(row["entity_type"]),
                entity_id=str(row["entity_id"]),
                action=str(row["action"]),
                actor=str(row["actor"]),
                detail=str(row["detail"]),
                created_at=str(row["created_at"]),
            )
            for row in rows
        ]

    def approve_clean_bills(
        self,
        *,
        bill_ids: Sequence[str] = (),
        company_id: str | None = None,
        actor: str = "founder",
    ) -> tuple[list[str], list[dict[str, str]], WorkspaceStateResponse]:
        """Atomically approve only clean, safe-to-book pending bills and refresh GSTR-2B once."""
        now = _now_iso()
        requested_ids = {bid.strip() for bid in bill_ids if bid.strip()}
        approved_ids: list[str] = []
        skipped: list[dict[str, str]] = []
        resolved_cid = DEFAULT_COMPANY_ID

        with self._db._write_tx() as conn:
            cid = self._db._resolve_company_id(conn, company_id)
            resolved_cid = cid
            profile = self._db._read_brand_profile(conn, company_id=cid)
            rows = conn.execute(
                """
                SELECT bill_id, draft_json, result_json, safe_end_state, return_period, updated_at
                FROM purchase_bills
                WHERE company_id = ?
                ORDER BY sort_order ASC
                """,
                (cid,),
            ).fetchall()

            affected_periods: set[str] = set()
            eligible_rows: list[tuple[str, PurchaseBillDraft, str]] = []
            for row in rows:
                bid = str(row["bill_id"])
                if requested_ids and bid not in requested_ids:
                    continue
                if str(row["safe_end_state"]) == SafeEndState.AUTO_VERIFIED.value:
                    if requested_ids:
                        skipped.append({"bill_id": bid, "reason": "Already saved and verified."})
                    continue
                draft = _stored_draft(str(row["draft_json"]), str(row["updated_at"] or ""))
                raw_res = str(row["result_json"] or "").strip()
                if not raw_res or raw_res == "{}":
                    skipped.append({"bill_id": bid, "reason": "Bill has not been checked yet."})
                    continue
                result = PurchaseBillResult.model_validate_json(raw_res)
                ok, reason = is_clean_bill_for_bulk_approval(
                    draft,
                    result,
                    brand_state=profile.brand_state,
                    brand_gstin=profile.brand_gstin,
                )
                if not ok:
                    skipped.append({"bill_id": bid, "reason": reason})
                    continue
                eligible_rows.append((bid, draft, str(row["return_period"] or "")))

            if eligible_rows:
                for bid, draft, period in eligible_rows:
                    updated_draft = draft.model_copy(update={"founder_approved": True})
                    conn.execute(
                        """
                        UPDATE purchase_bills
                        SET draft_json = ?, founder_approved = 1, updated_at = ?
                        WHERE bill_id = ? AND company_id = ?
                        """,
                        (updated_draft.model_dump_json(), now, bid, cid),
                    )
                    if period:
                        affected_periods.add(period)

                all_drafts = self.reconcile_and_sync_bills(
                    conn,
                    company_id=cid,
                    profile=profile,
                    now=now,
                )
                for period in sorted(affected_periods) or [""]:
                    refresh_gstr2b_check(
                        conn,
                        company_id=cid,
                        profile=profile,
                        drafts=all_drafts,
                        return_period=period,
                    )

                still_held: list[tuple[str, PurchaseBillDraft]] = []
                for bid, orig_draft, _ in eligible_rows:
                    res_row = conn.execute(
                        "SELECT safe_end_state, result_json FROM purchase_bills WHERE bill_id = ? AND company_id = ?",
                        (bid, cid),
                    ).fetchone()
                    if res_row is None:
                        continue
                    final_res = PurchaseBillResult.model_validate_json(str(res_row["result_json"]))
                    if final_res.safe_end_state == SafeEndState.AUTO_VERIFIED:
                        approved_ids.append(bid)
                        approved_draft = orig_draft.model_copy(update={"founder_approved": True})
                        if should_learn_from_bill(approved_draft, final_res):
                            mem_rows = conn.execute(
                                "SELECT * FROM vendor_memory WHERE company_id = ?", (cid,)
                            ).fetchall()
                            existing_mem, _ = match_vendor_memory(
                                approved_draft.vendor_name or final_res.vendor_name,
                                approved_draft.vendor_gstin or final_res.vendor_gstin,
                                [_row_to_vendor_memory(mr) for mr in mem_rows],
                            )
                            derived = derive_memory_fields_from_bill(
                                approved_draft, final_res, existing=existing_mem
                            )
                            ProductivityRepository(self._db).learn_vendor_memory_conn(
                                conn,
                                company_id=cid,
                                vendor_name=str(derived["vendor_name"]),
                                vendor_gstin=str(derived["vendor_gstin"]),
                                friendly_label=str(derived["friendly_label"]),
                                expense_category=derived["expense_category"],  # type: ignore[arg-type]
                                claim_credit=bool(derived["claim_credit"]),
                                rcm_choice=derived["rcm_choice"],  # type: ignore[arg-type]
                                default_hsn_or_sac=str(derived["default_hsn_or_sac"]),
                                tds_applicable=bool(derived["tds_applicable"]),
                                tds_section=derived["tds_section"],  # type: ignore[arg-type]
                                tds_deductee_type=derived["tds_deductee_type"],  # type: ignore[arg-type]
                                vendor_pan=str(derived["vendor_pan"]),
                                last_bill_id=str(derived["last_bill_id"]),
                                now=now,
                            )
                        self._db._insert_audit(
                            conn,
                            company_id=cid,
                            entity_type="purchase_bill",
                            entity_id=bid,
                            action="bill_bulk_approved",
                            actor=actor,
                            detail=(
                                f"{final_res.vendor_name or bid}, "
                                f"{format_inr(final_res.total_amount)}. {_bill_status_note(final_res)}"
                            ),
                            created_at=now,
                        )
                    else:
                        still_held.append((bid, orig_draft))
                        skipped.append(
                            {
                                "bill_id": bid,
                                "reason": "Lemon found a question in this bill. Check it on its own.",
                            }
                        )
                if still_held:
                    # The founder said yes to clean bills only, so take the yes back here.
                    for bid, orig_draft in still_held:
                        conn.execute(
                            """
                            UPDATE purchase_bills SET draft_json = ?, founder_approved = 0
                            WHERE bill_id = ? AND company_id = ?
                            """,
                            (orig_draft.model_dump_json(), bid, cid),
                        )
                    all_drafts = self.reconcile_and_sync_bills(
                        conn, company_id=cid, profile=profile, now=now
                    )
                    for period in sorted(affected_periods) or [""]:
                        refresh_gstr2b_check(
                            conn,
                            company_id=cid,
                            profile=profile,
                            drafts=all_drafts,
                            return_period=period,
                        )

        return approved_ids, skipped, self._workspace.get_workspace_state(company_id=resolved_cid)
