"""Lemon D2C OS SQLite repository: TDS register and vendor FY totals repository.

Pure deterministic stdlib sqlite3 persistence: zero AI imports and exact Decimal only.
"""

from __future__ import annotations

import sqlite3
import uuid

from datetime import date
from decimal import Decimal
from typing import Any

from src.db.base import ZERO, _now_iso
from src.db.base import DatabaseCore
from src.db.productivity_repo import ProductivityRepository, _row_to_vendor_memory
from src.db.migrations import date_to_return_period, normalize_return_period
from src.engine.gst import _q
from src.engine.tds import (
    build_tds_pre_pay_warning,
    calculate_tds,
    derive_vendor_key,
    indian_fy_for_date,
    indian_quarter_for_date,
    normalize_indian_fy,
    normalize_tds_quarter,
    normalize_tds_section_code,
    pre_pay_tds_calculation,
    threshold_bucket_for_section,
    validate_pan,
)
from src.engine.tds_live import live_tds_entries, register_entry_from
from src.engine.tds_saved_bills import (
    UnloggedBill,
    earlier_bills_for_payment,
    same_tds_vendor,
    unlogged_bills,
)
from src.schemas import (
    EntityType,
    MetaTDSVendorKind,
    PurchaseBillDraft,
    PurchaseBillResult,
    SafeEndState,
    StoredPurchaseBill,
    TDSCheckRequest,
    TDSCheckResult,
    TDSDeducteeType,
    TDSRegisterCreateRequest,
    TDSRegisterEntryRecord,
    TDSSection,
    TDSVendorFYSummary,
)
from src.schemas.tds import TDSPrePayCheckRequest, TDSPrePayWarningResponse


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


class _AddedSpend:
    """Spend and TDS of saved bills, added to what the register already has for the vendor."""

    def __init__(self) -> None:
        self.spend = ZERO
        self.tds = ZERO
        self._month_spend: dict[str, Decimal] = {}
        self._month_tds: dict[str, Decimal] = {}

    def add(self, period: str, spend: Decimal, tds: Decimal) -> None:
        self.spend = _q(self.spend + spend)
        self.tds = _q(self.tds + tds)
        self._month_spend[period] = self._month_spend.get(period, ZERO) + spend
        self._month_tds[period] = self._month_tds.get(period, ZERO) + tds

    def on_top_of(
        self, totals: dict[str, Any], period: str, section: TDSSection, day: date
    ) -> dict[str, Decimal]:
        month_spend = self._month_spend.get(period, ZERO)
        rent = month_spend if day >= date(2025, 4, 1) else self.spend
        plant = rent if section == TDSSection.SEC_194I_PLANT else ZERO
        land = rent if section == TDSSection.SEC_194I_LAND else ZERO
        return {
            "prior_fy_spend_inr": _q(totals["prior_fy_spend"] + self.spend),
            "prior_tds_deducted_inr": _q(totals["prior_fy_tds"] + self.tds),
            "prior_month_spend_inr": _q(totals["prior_month_spend"] + month_spend),
            "prior_month_tds_deducted_inr": _q(
                totals["prior_month_tds"] + self._month_tds.get(period, ZERO)
            ),
            "prior_194i_plant_spend_inr": _q(totals["prior_194i_plant_spend"] + plant),
            "prior_194i_land_spend_inr": _q(totals["prior_194i_land_spend"] + land),
        }


class TDSRepository:

    """TDS register and vendor FY totals repository."""



    def __init__(self, db: DatabaseCore) -> None:
        self._db = db



    def _read_prior_vendor_totals(
        self,
        conn: sqlite3.Connection,
        *,
        cid: str,
        fy: str,
        period: str,
        vendor_key: str,
        bucket: str,
        section: TDSSection,
        invoice_date: date,
    ) -> dict[str, Any]:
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
        stored_pan = str(tot_row["vendor_pan"] or "") if tot_row is not None else ""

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
        if section in {TDSSection.SEC_194I_PLANT, TDSSection.SEC_194I_LAND}:
            if invoice_date >= date(2025, 4, 1):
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

        return {
            "prior_fy_spend": prior_fy_spend,
            "prior_fy_tds": prior_fy_tds,
            "prior_count": prior_count,
            "prior_last_invoice": prior_last_invoice,
            "stored_pan": stored_pan,
            "prior_month_spend": prior_month_spend,
            "prior_month_tds": prior_month_tds,
            "prior_194i_plant_spend": prior_194i_plant_spend,
            "prior_194i_land_spend": prior_194i_land_spend,
        }

    def _resolve_vendor_key(
        self,
        conn: sqlite3.Connection,
        *,
        cid: str,
        fy: str,
        bucket: str,
        vendor_name: str,
        vendor_key: str,
        resolved_pan: str,
    ) -> str:
        """The key this vendor is already logged under, so a PAN added later keeps one total."""

        def has_total(key: str) -> bool:
            return (
                conn.execute(
                    """
                    SELECT 1 FROM tds_vendor_fy_totals
                    WHERE company_id = ? AND financial_year = ?
                      AND vendor_key = ? AND threshold_bucket = ?
                    """,
                    (cid, fy, key, bucket),
                ).fetchone()
                is not None
            )

        if has_total(vendor_key):
            return vendor_key
        name_key, _ = derive_vendor_key(vendor_name, "", "")
        if resolved_pan:
            return name_key if has_total(name_key) else vendor_key
        matches = conn.execute(
            """
            SELECT DISTINCT vendor_key FROM tds_vendor_fy_totals
            WHERE company_id = ? AND financial_year = ? AND threshold_bucket = ?
              AND UPPER(TRIM(vendor_name)) = UPPER(TRIM(?))
            """,
            (cid, fy, bucket, vendor_name),
        ).fetchall()
        return str(matches[0]["vendor_key"]) if len(matches) == 1 else vendor_key

    def _unlogged_vendor_bills(
        self,
        conn: sqlite3.Connection,
        *,
        cid: str,
        vendor_name: str,
        vendor_pan: str,
        vendor_gstin: str,
        invoice_date: date,
    ) -> tuple[UnloggedBill, ...]:
        """This vendor's saved bills of the year that the register does not have."""
        rows = conn.execute(
            """
            SELECT bill_id, vendor_name, vendor_gstin, draft_json, result_json
            FROM purchase_bills WHERE company_id = ?
            """,
            (cid,),
        ).fetchall()
        bills = [
            StoredPurchaseBill(
                bill_id=str(row["bill_id"]),
                draft=PurchaseBillDraft.model_validate_json(str(row["draft_json"])),
                result=PurchaseBillResult.model_validate_json(str(row["result_json"])),
            )
            for row in rows
            if same_tds_vendor(
                vendor_name, vendor_pan, vendor_gstin,
                str(row["vendor_name"] or ""), "", str(row["vendor_gstin"] or ""),
            )
        ]
        if not bills:
            return ()
        fy = indian_fy_for_date(invoice_date)
        entries = [
            _row_to_tds_entry_record(row)
            for row in conn.execute(
                "SELECT * FROM tds_register_entries WHERE company_id = ? AND financial_year = ?",
                (cid, fy),
            ).fetchall()
        ]
        memories = [
            _row_to_vendor_memory(row)
            for row in conn.execute(
                "SELECT * FROM vendor_memory WHERE company_id = ?", (cid,)
            ).fetchall()
        ]
        return unlogged_bills(bills, entries, vendor_memories=memories, financial_year=fy)

    def _earlier_unlogged_bills(
        self,
        conn: sqlite3.Connection,
        *,
        cid: str,
        vendor_name: str,
        vendor_pan: str,
        vendor_gstin: str,
        section: TDSSection,
        invoice_date: date,
        invoice_no: str,
    ) -> tuple[UnloggedBill, ...]:
        """The vendor's unlogged bills up to this payment, without the bill being paid."""
        return earlier_bills_for_payment(
            self._unlogged_vendor_bills(
                conn,
                cid=cid,
                vendor_name=vendor_name,
                vendor_pan=vendor_pan,
                vendor_gstin=vendor_gstin,
                invoice_date=invoice_date,
            ),
            vendor_name=vendor_name,
            vendor_pan=vendor_pan,
            vendor_gstin=vendor_gstin,
            section=section,
            invoice_date=invoice_date,
            invoice_no=invoice_no,
        )

    def _printed_gst_rate(
        self,
        conn: sqlite3.Connection,
        cid: str,
        req: TDSPrePayCheckRequest | TDSRegisterCreateRequest,
    ) -> dict[str, Decimal]:
        """The GST rate on the saved bill being paid, unless the caller already gave one.

        A landlord without a GST number charges none, so 18% on top would be paid for nothing.
        """
        invoice = req.invoice_no.strip().upper()
        if "gst_rate" in req.model_fields_set or not invoice:
            return {}
        for bill in self._unlogged_vendor_bills(
            conn,
            cid=cid,
            vendor_name=req.vendor_name,
            vendor_pan=(req.vendor_pan or "").strip().upper(),
            vendor_gstin=(req.vendor_gstin or "").strip().upper(),
            invoice_date=req.invoice_date,
        ):
            if (
                bill.invoice_no.strip().upper() == invoice
                and bill.taxable_inr == _q(req.invoice_taxable_inr)
            ):
                return {"gst_rate": bill.gst_rate}
        return {}

    def preview_tds_pre_pay(
        self,
        req: TDSPrePayCheckRequest,
        *,
        company_id: str | None = None,
    ) -> TDSPrePayWarningResponse:
        """Preview TDS & legal threshold warnings against real stored FY/month vendor totals."""
        with self._db._connect() as conn:
            cid = self._db._resolve_company_id(conn, company_id or req.company_id)
            comp_row = conn.execute(
                "SELECT entity_type, prior_fy_turnover_inr FROM companies WHERE company_id = ?",
                (cid,),
            ).fetchone()
            entity_type = (
                EntityType(str(comp_row["entity_type"]))
                if comp_row is not None
                else EntityType.PRIVATE_LIMITED
            )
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
            bucket = threshold_bucket_for_section(req.section)
            vendor_gstin = (req.vendor_gstin or "").strip().upper()
            if req.vendor_pan_available:
                vendor_key, resolved_pan = derive_vendor_key(
                    req.vendor_name, pan_clean, vendor_gstin
                )
            else:
                vendor_key, resolved_pan = derive_vendor_key(req.vendor_name, "", "")
            vendor_key = self._resolve_vendor_key(
                conn,
                cid=cid,
                fy=fy,
                bucket=bucket,
                vendor_name=req.vendor_name,
                vendor_key=vendor_key,
                resolved_pan=resolved_pan,
            )
            totals = self._read_prior_vendor_totals(
                conn,
                cid=cid,
                fy=fy,
                period=period,
                vendor_key=vendor_key,
                bucket=bucket,
                section=req.section,
                invoice_date=req.invoice_date,
            )
            saved = self._earlier_unlogged_bills(
                conn,
                cid=cid,
                vendor_name=req.vendor_name,
                vendor_pan=resolved_pan or totals["stored_pan"],
                vendor_gstin=vendor_gstin,
                section=req.section,
                invoice_date=req.invoice_date,
                invoice_no=req.invoice_no,
            )
            effective_pan = (
                (pan_clean or totals["stored_pan"]) if req.vendor_pan_available else ""
            )
            effective_req = req.model_copy(
                update={"vendor_pan": effective_pan, **self._printed_gst_rate(conn, cid, req)}
            )
            # Go through the saved bills oldest first, as logging them would, so that the TDS
            # they missed and the TDS on this payment come out the same as in the register.
            added = _AddedSpend()
            for bill in saved:
                bill_period = date_to_return_period(bill.invoice_date)
                bill_totals = self._read_prior_vendor_totals(
                    conn,
                    cid=cid,
                    fy=fy,
                    period=bill_period,
                    vendor_key=vendor_key,
                    bucket=bucket,
                    section=req.section,
                    invoice_date=bill.invoice_date,
                )
                calc = pre_pay_tds_calculation(
                    effective_req.model_copy(
                        update={
                            "invoice_no": bill.invoice_no,
                            "invoice_date": bill.invoice_date,
                            "invoice_taxable_inr": bill.taxable_inr,
                            "gst_rate": bill.gst_rate,
                        }
                    ),
                    entity_type=entity_type,
                    prior_fy_turnover_inr=prior_turnover,
                    **added.on_top_of(bill_totals, bill_period, req.section, bill.invoice_date),
                )
                added.add(bill_period, bill.taxable_inr, calc.total_tds_payable)
        return build_tds_pre_pay_warning(
            effective_req,
            entity_type=entity_type,
            prior_fy_turnover_inr=prior_turnover,
            **added.on_top_of(totals, period, req.section, req.invoice_date),
            saved_bill_count=len(saved),
            saved_bills_inr=added.spend,
            missed_tds_inr=added.tds,
        )

    def list_tds_available_fys(self, *, company_id: str | None = None) -> list[str]:
        with self._db._connect() as conn:
            cid = self._db._resolve_company_id(conn, company_id)
            rows = conn.execute(
                """
                SELECT DISTINCT financial_year FROM tds_register_entries
                WHERE company_id = ?
                ORDER BY financial_year DESC
                """,
                (cid,),
            ).fetchall()
            return [str(r["financial_year"]) for r in rows if str(r["financial_year"]).strip()]

    def record_tds_entry(
        self,
        req: TDSRegisterCreateRequest,
        *,
        actor: str = "founder",
    ) -> tuple[TDSRegisterEntryRecord, TDSCheckResult]:
        """Atomically record a TDS register entry and update exact Decimal vendor FY totals.

        With include_saved_bills, this vendor's earlier saved bills of the year are logged
        first, oldest first, so the register crosses the limit where the law says it does.
        """
        now = _now_iso()
        with self._db._write_tx() as conn:
            cid = self._db._resolve_company_id(conn, req.company_id)
            req = req.model_copy(update=self._printed_gst_rate(conn, cid, req))
            if req.include_saved_bills:
                for bill in self._earlier_unlogged_bills(
                    conn,
                    cid=cid,
                    vendor_name=req.vendor_name,
                    vendor_pan=(req.vendor_pan or "").strip().upper(),
                    vendor_gstin=(req.vendor_gstin or "").strip().upper(),
                    section=req.section,
                    invoice_date=req.invoice_date,
                    invoice_no=req.invoice_no,
                ):
                    self._record_tds_entry_conn(
                        conn,
                        cid,
                        req.model_copy(
                            update={
                                "invoice_no": bill.invoice_no,
                                "invoice_date": bill.invoice_date,
                                "invoice_taxable_inr": bill.taxable_inr,
                                "gst_rate": bill.gst_rate,
                                "usd_amount": ZERO,
                            }
                        ),
                        actor=actor,
                        now=now,
                    )
            return self._record_tds_entry_conn(conn, cid, req, actor=actor, now=now)

    def _record_tds_entry_conn(
        self,
        conn: sqlite3.Connection,
        cid: str,
        req: TDSRegisterCreateRequest,
        *,
        actor: str,
        now: str,
    ) -> tuple[TDSRegisterEntryRecord, TDSCheckResult]:
        """Record one entry inside the caller's write transaction."""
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
        known_key = self._resolve_vendor_key(
            conn,
            cid=cid,
            fy=fy,
            bucket=bucket,
            vendor_name=req.vendor_name,
            vendor_key=vendor_key,
            resolved_pan=resolved_pan,
        )
        if known_key != vendor_key and resolved_pan:
            # Earlier bills were logged without the PAN. Move them, so there is one yearly total.
            conn.execute(
                """
                UPDATE tds_register_entries SET vendor_key = ?, vendor_pan = ?
                WHERE company_id = ? AND financial_year = ?
                  AND vendor_key = ? AND threshold_bucket = ?
                """,
                (vendor_key, resolved_pan, cid, fy, known_key, bucket),
            )
            conn.execute(
                """
                UPDATE tds_vendor_fy_totals SET vendor_key = ?, vendor_pan = ?
                WHERE company_id = ? AND financial_year = ?
                  AND vendor_key = ? AND threshold_bucket = ?
                """,
                (vendor_key, resolved_pan, cid, fy, known_key, bucket),
            )
        elif known_key != vendor_key:
            vendor_key = known_key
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

        totals = self._read_prior_vendor_totals(
            conn,
            cid=cid,
            fy=fy,
            period=period,
            vendor_key=vendor_key,
            bucket=bucket,
            section=req.section,
            invoice_date=req.invoice_date,
        )
        prior_fy_spend = totals["prior_fy_spend"]
        prior_fy_tds = totals["prior_fy_tds"]
        prior_count = totals["prior_count"]
        prior_last_invoice = totals["prior_last_invoice"]
        prior_month_spend = totals["prior_month_spend"]
        prior_month_tds = totals["prior_month_tds"]
        prior_194i_plant_spend = totals["prior_194i_plant_spend"]
        prior_194i_land_spend = totals["prior_194i_land_spend"]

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
        ProductivityRepository(self._db).learn_vendor_memory_conn(
            conn,
            company_id=cid,
            vendor_name=req.vendor_name,
            vendor_gstin=vendor_gstin,
            tds_applicable=True,
            tds_section=req.section,
            tds_deductee_type=req.deductee_type,
            vendor_pan=resolved_pan,
            now=now,
        )
        self._db._insert_audit(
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
        record = register_entry_from(
            result,
            entry_id=entry_id,
            company_id=cid,
            section=req.section,
            deductee_type=req.deductee_type,
            vendor_key=vendor_key,
            vendor_name=req.vendor_name,
            vendor_pan=resolved_pan,
            vendor_gstin=vendor_gstin,
            invoice_no=invoice_no_clean,
            invoice_date=req.invoice_date,
            invoice_taxable_inr=invoice_taxable_q,
            prior_fy_spend_inr=prior_fy_spend,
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
        with self._db._connect() as conn:
            cid = self._db._resolve_company_id(conn, company_id)
            period_norm = (
                normalize_return_period(return_period) if return_period.strip() else ""
            )
            sql = (
                "SELECT * FROM tds_register_entries "
                "WHERE company_id = ? "
                "AND (? = '' OR financial_year = ?) "
                "AND (? = '' OR quarter = ?) "
                "AND (? = '' OR section_code = ?) "
                "AND (? = '' OR return_period = ?) "
                "ORDER BY invoice_date ASC, created_at ASC, entry_id ASC"
            )
            params: tuple[Any, ...] = (
                cid,
                fy_norm,
                fy_norm,
                quarter_norm,
                quarter_norm,
                section_norm,
                section_norm,
                period_norm,
                period_norm,
            )
            rows = conn.execute(sql, params).fetchall()
            return [_row_to_tds_entry_record(row) for row in rows]



    def unlogged_saved_bills(
        self, *, company_id: str | None = None, financial_year: str = ""
    ) -> tuple[UnloggedBill, ...]:
        """The year's saved bills that no logged entry stands for."""
        fy = normalize_indian_fy(financial_year)
        with self._db._connect() as conn:
            cid = self._db._resolve_company_id(conn, company_id)
            bills = [
                StoredPurchaseBill(
                    bill_id=str(row["bill_id"]),
                    draft=PurchaseBillDraft.model_validate_json(str(row["draft_json"])),
                    result=PurchaseBillResult.model_validate_json(str(row["result_json"])),
                )
                for row in conn.execute(
                    "SELECT bill_id, draft_json, result_json FROM purchase_bills "
                    "WHERE company_id = ? AND safe_end_state != ?",
                    (cid, SafeEndState.HARD_INTEGRITY_BLOCK.value),
                ).fetchall()
            ]
            memories = [
                _row_to_vendor_memory(row)
                for row in conn.execute(
                    "SELECT * FROM vendor_memory WHERE company_id = ?", (cid,)
                ).fetchall()
            ]
        return unlogged_bills(
            bills,
            self.list_tds_entries(company_id=cid, financial_year=fy),
            vendor_memories=memories,
            financial_year=fy,
        )

    def list_tds_from_bills(
        self,
        *,
        company_id: str | None = None,
        financial_year: str = "",
        quarter: str = "",
        return_period: str = "",
    ) -> list[TDSRegisterEntryRecord]:
        """TDS lines worked out from booked bills. They are never stored, so they stay current."""
        period = normalize_return_period(return_period) if return_period.strip() else ""
        quarter_norm = normalize_tds_quarter(quarter)
        with self._db._connect() as conn:
            cid = self._db._resolve_company_id(conn, company_id)
            company = conn.execute(
                "SELECT entity_type, prior_fy_turnover_inr FROM companies WHERE company_id = ?",
                (cid,),
            ).fetchone()
        fy = normalize_indian_fy(financial_year)
        saved = self.unlogged_saved_bills(company_id=cid, financial_year=fy)
        lines: list[TDSRegisterEntryRecord] = []
        for year in sorted({indian_fy_for_date(bill.invoice_date) for bill in saved}):
            lines += live_tds_entries(
                [bill for bill in saved if indian_fy_for_date(bill.invoice_date) == year],
                self.list_tds_entries(company_id=cid, financial_year=year),
                company_id=cid,
                entity_type=(
                    EntityType(str(company["entity_type"]))
                    if company is not None
                    else EntityType.PRIVATE_LIMITED
                ),
                prior_fy_turnover_inr=(
                    _q(Decimal(str(company["prior_fy_turnover_inr"])))
                    if company is not None
                    else ZERO
                ),
            )
        return [
            line
            for line in lines
            if (not quarter_norm or line.quarter == quarter_norm)
            and (not period or line.return_period == period)
        ]

    def list_all_tds(
        self,
        *,
        company_id: str | None = None,
        financial_year: str = "",
        quarter: str = "",
        return_period: str = "",
    ) -> list[TDSRegisterEntryRecord]:
        """What was logged by hand plus what the saved bills add, each payment once."""
        both = [
            *self.list_tds_entries(
                company_id=company_id,
                financial_year=financial_year,
                quarter=quarter,
                return_period=return_period,
            ),
            *self.list_tds_from_bills(
                company_id=company_id,
                financial_year=financial_year,
                quarter=quarter,
                return_period=return_period,
            ),
        ]
        return sorted(both, key=lambda entry: entry.invoice_date)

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
        with self._db._connect() as conn:
            cid = self._db._resolve_company_id(conn, company_id)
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
        with self._db._connect() as conn:
            cid = self._db._resolve_company_id(conn, company_id)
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
        with self._db._write_tx() as conn:
            cid = self._db._resolve_company_id(conn, company_id)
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
            self._db._insert_audit(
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
