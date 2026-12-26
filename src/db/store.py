"""Local SQLite persistence store for Lemon D2C OS (thin repository facade).

Pure deterministic stdlib sqlite3 persistence:
- Zero AI or HTTP client imports (enforced by checks/lint_ai_boundary.py).
- Zero float() calls or float literals (enforced by checks/lint_decimal_money.py).
- All Rupee figures stored as exact TEXT Decimal strings.
- Numbered PRAGMA user_version migrations with automatic pre-migration snapshots.
- Multi-company & return_period (MMYYYY) partitioning with immutable UUID bill_id.
- BEGIN IMMEDIATE write transactions and online SQLite ZIP+SHA-256 backup/restore.

Implementation details live in focused repository modules under ``src/db/``.
This module preserves the 100% backwards-compatible ``WorkspaceStore`` facade.
"""

from __future__ import annotations

import sqlite3
import threading

from collections.abc import Callable, Iterable, Sequence
from contextlib import AbstractContextManager
from datetime import date
from decimal import Decimal
from pathlib import Path
from src.db.bank_flows import load_bank_flows
from src.db.base import DatabaseCore, MAX_BACKUP_ZIP_BYTES, RATE_PRECISION, ZERO, _new_id, _new_uuid_id, _now_iso, resolve_default_db_path
from src.db.automation_repo import AutomationRepository
from src.db.bills_repo import BillsRepository
from src.db.company_repo import CompanyRepository
from src.db.filing_repo import FilingRepository, _format_cn_number, _normalize_cn_financial_year, _row_to_sku_override, _sanitize_cn_prefix
from src.db.gstr2b_check import list_gstr2b_months as _list_gstr2b_months
from src.db.integrations_repo import IntegrationsRepository
from src.db.migrations import DEFAULT_COMPANY_ID
from src.db.productivity_repo import ProductivityRepository
from src.db.tds_repo import TDSRepository, _row_to_tds_entry_record
from src.db.workspace_repo import WorkspaceRepository
from src.schemas import AuditEventRecord, BankReconResult, BankReconRunRecord, BrandProfile, BrandProfileUpdateRequest, BrowserSessionState, ChatCitation, ChatMessageRecord, CompanyCreateRequest, CompanyGSTINCreateRequest, CompanyGSTINRecord, CompanyRecord, CreditNote, ExpectedBankFlow, ExternalInvoiceMapping, GSPOutwardSupplyLine, GSTR2BReconResult, MarketplacePayout, MarketplaceSalesRunRecord, MultiChannelReconResult, OpeningCreditLedgerRecord, PurchaseBillDraft, PurchaseBillResult, RazorpaySettlement, ReconciliationException, SKUHsnOverrideRecord, SKUHsnOverrideUpsertRequest, SalesOrderFixRequest, SalesProduct, SalesReconSummary, ShiprocketShipment, ShopifyOrder, StoredPurchaseBill, TDSCheckResult, TDSRegisterCreateRequest, TDSRegisterEntryRecord, TDSSection, TDSVendorFYSummary, VendorMemoryRecord, VendorMemoryUpsertRequest, VendorNudgeLogItemRequest, VendorNudgeLogRecord, WorkspaceBillApproveRequest, WorkspaceGSTR2BSnapshot, WorkspaceSalesMonth, WorkspaceSalesSnapshot, WorkspaceStateResponse
from typing import Any

__all__ = [
    "ZERO",
    "RATE_PRECISION",
    "MAX_BACKUP_ZIP_BYTES",
    "resolve_default_db_path",
    "_now_iso",
    "_new_id",
    "_new_uuid_id",
    "_normalize_cn_financial_year",
    "_sanitize_cn_prefix",
    "_format_cn_number",
    "_row_to_sku_override",
    "_row_to_tds_entry_record",
    "WorkspaceStore",
]


class WorkspaceStore:
    """Thread-safe local SQLite workspace facade delegating to focused repositories."""

    def __init__(self, db_path: Path) -> None:
        self._db = DatabaseCore(db_path)
        self.workspace = WorkspaceRepository(self._db)
        self.bills = BillsRepository(self._db, self.workspace)
        self.companies = CompanyRepository(self._db, self.bills, self.workspace)
        self.filing = FilingRepository(self._db)
        self.tds = TDSRepository(self._db)
        self.integrations = IntegrationsRepository(self._db)
        self.productivity = ProductivityRepository(self._db)
        self.automation = AutomationRepository(self._db)

    def books_version(self) -> str:
        return self._db.books_version()

    @property
    def db_path(self) -> Path:
        return self._db.db_path

    @property
    def _write_lock(self) -> threading.RLock:
        return self._db._write_lock

    @property
    def schema_version(self) -> int:
        return self._db.schema_version

    @schema_version.setter
    def schema_version(self, value: int) -> None:
        self._db.schema_version = value

    @property
    def last_migration_snapshot(self) -> Path | None:
        return self._db.last_migration_snapshot

    @last_migration_snapshot.setter
    def last_migration_snapshot(self, value: Path | None) -> None:
        self._db.last_migration_snapshot = value
    def _connect(self) -> AbstractContextManager[sqlite3.Connection]:
        return self._db._connect()
    def _write_tx(self) -> AbstractContextManager[sqlite3.Connection]:
        return self._db._write_tx()
    def _next_seq(self, conn: sqlite3.Connection, table: str, col: str, *, company_id: str | None=None) -> int:
        return self._db._next_seq(conn, table, col, company_id=company_id)
    def _resolve_company_id(self, conn: sqlite3.Connection, company_id: str | None=None) -> str:
        return self._db._resolve_company_id(conn, company_id)
    def _sample_meta_key(self, company_id: str) -> str:
        return self._db._sample_meta_key(company_id)
    def _set_sample_mode(self, conn: sqlite3.Connection, is_sample: bool, *, company_id: str=DEFAULT_COMPANY_ID) -> None:
        return self._db._set_sample_mode(conn, is_sample, company_id=company_id)
    def _is_sample_mode(self, conn: sqlite3.Connection, *, company_id: str=DEFAULT_COMPANY_ID) -> bool:
        return self._db._is_sample_mode(conn, company_id=company_id)
    def _insert_audit(self, conn: sqlite3.Connection, *, company_id: str=DEFAULT_COMPANY_ID, entity_type: str, entity_id: str, action: str, actor: str, detail: str, created_at: str | None=None) -> None:
        return self._db._insert_audit(conn, company_id=company_id, entity_type=entity_type, entity_id=entity_id, action=action, actor=actor, detail=detail, created_at=created_at)
    def _row_to_company_record(self, row: sqlite3.Row, *, active_company_id: str) -> CompanyRecord:
        return self._db._row_to_company_record(row, active_company_id=active_company_id)
    def _read_company_fy_start(self, conn: sqlite3.Connection, company_id: str) -> int:
        return self._db._read_company_fy_start(conn, company_id)
    def _read_brand_profile(self, conn: sqlite3.Connection, *, company_id: str=DEFAULT_COMPANY_ID) -> BrandProfile:
        return self._db._read_brand_profile(conn, company_id=company_id)
    def get_brand_profile(self, *, company_id: str | None=None) -> BrandProfile:
        return self.companies.get_brand_profile(company_id=company_id)
    def get_active_company_id(self) -> str:
        return self.companies.get_active_company_id()
    def list_companies(self) -> list[CompanyRecord]:
        return self.companies.list_companies()
    def get_company(self, company_id: str) -> CompanyRecord | None:
        return self.companies.get_company(company_id)
    def set_active_company_id(self, company_id: str, *, actor: str='founder') -> CompanyRecord:
        return self.companies.set_active_company_id(company_id, actor=actor)
    def create_company(self, req: CompanyCreateRequest, *, actor: str='founder') -> CompanyRecord:
        return self.companies.create_company(req, actor=actor)
    def add_company_gstin(self, company_id: str, req: CompanyGSTINCreateRequest, *, actor: str='founder') -> CompanyGSTINRecord:
        return self.companies.add_company_gstin(company_id, req, actor=actor)
    def set_primary_company_gstin(self, company_id: str, gstin_id: str, *, actor: str='founder') -> CompanyGSTINRecord:
        return self.companies.set_primary_company_gstin(company_id, gstin_id, actor=actor)
    def list_company_gstins(self, company_id: str | None=None) -> list[CompanyGSTINRecord]:
        return self.companies.list_company_gstins(company_id)
    def _list_return_periods_conn(self, conn: sqlite3.Connection, company_id: str) -> list[str]:
        return self._db._list_return_periods_conn(conn, company_id)
    def list_return_periods(self, *, company_id: str | None=None) -> list[str]:
        return self.filing.list_return_periods(company_id=company_id)
    def get_latest_gstr2b_json(self, *, company_id: str | None=None, return_period: str | None=None) -> str | None:
        return self.filing.get_latest_gstr2b_json(company_id=company_id, return_period=return_period)
    def get_opening_credit_ledger(self, return_period: str, *, company_id: str | None=None) -> OpeningCreditLedgerRecord:
        return self.filing.get_opening_credit_ledger(return_period, company_id=company_id)
    def save_opening_credit_ledger(self, return_period: str, *, opening_itc_igst: Decimal, opening_itc_cgst: Decimal, opening_itc_sgst: Decimal, company_id: str | None=None, actor: str='founder') -> OpeningCreditLedgerRecord:
        return self.filing.save_opening_credit_ledger(return_period, opening_itc_igst=opening_itc_igst, opening_itc_cgst=opening_itc_cgst, opening_itc_sgst=opening_itc_sgst, company_id=company_id, actor=actor)
    def record_tds_entry(self, req: TDSRegisterCreateRequest, *, actor: str='founder') -> tuple[TDSRegisterEntryRecord, TDSCheckResult]:
        return self.tds.record_tds_entry(req, actor=actor)
    def list_tds_entries(self, *, company_id: str | None=None, financial_year: str='', quarter: str='', section_code: str='', return_period: str='') -> list[TDSRegisterEntryRecord]:
        return self.tds.list_tds_entries(company_id=company_id, financial_year=financial_year, quarter=quarter, section_code=section_code, return_period=return_period)
    def _row_to_tds_vendor_total(self, row: sqlite3.Row) -> TDSVendorFYSummary:
        return self.tds._row_to_tds_vendor_total(row)
    def list_tds_vendor_fy_totals(self, *, company_id: str | None=None, financial_year: str='') -> list[TDSVendorFYSummary]:
        return self.tds.list_tds_vendor_fy_totals(company_id=company_id, financial_year=financial_year)
    def get_tds_vendor_fy_total(self, *, vendor_name: str, section: TDSSection, financial_year: str, vendor_pan: str='', vendor_gstin: str='', company_id: str | None=None) -> TDSVendorFYSummary | None:
        return self.tds.get_tds_vendor_fy_total(vendor_name=vendor_name, section=section, financial_year=financial_year, vendor_pan=vendor_pan, vendor_gstin=vendor_gstin, company_id=company_id)
    def delete_tds_entry(self, entry_id: str, *, company_id: str | None=None, actor: str='founder') -> bool:
        return self.tds.delete_tds_entry(entry_id, company_id=company_id, actor=actor)
    def get_latest_sales_summary(self, *, return_period: str, company_id: str | None=None) -> tuple[SalesReconSummary, date, str] | None:
        return self.filing.get_latest_sales_summary(return_period=return_period, company_id=company_id)
    def list_sales_months(self, *, company_id: str | None=None, selected: str='', limit: int=24) -> list[WorkspaceSalesMonth]:
        return self.filing.list_sales_months(company_id=company_id, selected=selected, limit=limit)
    def list_gstr2b_months(self, *, company_id: str | None=None, limit: int=24, today: date | None=None) -> list[WorkspaceGSTR2BSnapshot]:
        return _list_gstr2b_months(self._db, company_id=company_id, limit=limit, today=today)
    def get_latest_gstr2b_run(self, *, return_period: str, company_id: str | None=None) -> tuple[GSTR2BReconResult, str, str] | None:
        return self.filing.get_latest_gstr2b_run(return_period=return_period, company_id=company_id)
    def get_period_stored_bills(self, *, return_period: str, company_id: str | None=None) -> list[StoredPurchaseBill]:
        return self.bills.get_period_stored_bills(return_period=return_period, company_id=company_id)
    def record_audit_event(self, *, entity_type: str, entity_id: str, action: str, actor: str='founder', detail: str, company_id: str | None=None) -> None:
        return self._db.record_audit_event(entity_type=entity_type, entity_id=entity_id, action=action, actor=actor, detail=detail, company_id=company_id)
    def upsert_sku_hsn_override(self, req: SKUHsnOverrideUpsertRequest, *, actor: str='founder') -> SKUHsnOverrideRecord:
        return self.filing.upsert_sku_hsn_override(req, actor=actor)
    def list_sku_hsn_overrides(self, *, company_id: str | None=None, query: str='') -> list[SKUHsnOverrideRecord]:
        return self.filing.list_sku_hsn_overrides(company_id=company_id, query=query)
    def get_sku_hsn_override(self, sku: str, *, company_id: str | None=None) -> SKUHsnOverrideRecord | None:
        return self.filing.get_sku_hsn_override(sku, company_id=company_id)
    def get_sku_hsn_override_map(self, *, company_id: str | None=None) -> dict[str, SKUHsnOverrideRecord]:
        return self.filing.get_sku_hsn_override_map(company_id=company_id)
    def _allocate_cn_rows(self, conn: sqlite3.Connection, company_id: str, financial_year: str, count: int, prefix: str) -> list[str]:
        return self.filing._allocate_cn_rows(conn, company_id, financial_year, count, prefix)
    def allocate_credit_note_numbers(self, *, financial_year: str, count: int=1, prefix: str='CN', company_id: str | None=None) -> list[str]:
        return self.filing.allocate_credit_note_numbers(financial_year=financial_year, count=count, prefix=prefix, company_id=company_id)
    def next_credit_note_number(self, *, cn_date: date, prefix: str='CN', company_id: str | None=None) -> str:
        return self.filing.next_credit_note_number(cn_date=cn_date, prefix=prefix, company_id=company_id)
    def get_credit_note_sequence(self, *, financial_year: str, prefix: str='CN', company_id: str | None=None) -> int:
        return self.filing.get_credit_note_sequence(financial_year=financial_year, prefix=prefix, company_id=company_id)
    def make_credit_note_allocator(self, *, company_id: str | None=None) -> Callable[[date, str], str]:
        return self.filing.make_credit_note_allocator(company_id=company_id)
    def delete_sku_hsn_override(self, sku: str, *, company_id: str | None=None, actor: str='founder') -> bool:
        return self.filing.delete_sku_hsn_override(sku, company_id=company_id, actor=actor)
    def _load_drafts_with_meta(self, conn: sqlite3.Connection, *, company_id: str=DEFAULT_COMPANY_ID, return_period: str='') -> list[tuple[int, PurchaseBillDraft, str, str, str, str]]:
        return self._db._load_drafts_with_meta(conn, company_id=company_id, return_period=return_period)
    def _reconcile_and_sync_bills(self, conn: sqlite3.Connection, *, company_id: str=DEFAULT_COMPANY_ID, profile: BrandProfile, booking_date: date | None=None, now: str | None=None) -> list[PurchaseBillDraft]:
        return self.bills.reconcile_and_sync_bills(conn, company_id=company_id, profile=profile, booking_date=booking_date, now=now)
    def update_brand_profile(self, req: BrandProfileUpdateRequest, *, company_id: str | None=None, actor: str='founder') -> WorkspaceStateResponse:
        return self.companies.update_brand_profile(req, company_id=company_id, actor=actor)
    def save_purchase_bill(self, draft: PurchaseBillDraft, *, booking_date: date | None=None, return_period: str | None=None, company_id: str | None=None, actor: str='founder') -> tuple[PurchaseBillResult, WorkspaceStateResponse]:
        return self.bills.save_purchase_bill(draft, booking_date=booking_date, return_period=return_period, company_id=company_id, actor=actor)
    def approve_or_update_bill(self, bill_id: str, req: WorkspaceBillApproveRequest, *, company_id: str | None=None, actor: str='founder') -> tuple[PurchaseBillResult | None, WorkspaceStateResponse, str | None]:
        return self.bills.approve_or_update_bill(bill_id, req, company_id=company_id, actor=actor)
    def undo_booked_bill(self, bill_id: str, *, company_id: str | None=None, actor: str='founder') -> tuple[PurchaseBillResult | None, WorkspaceStateResponse]:
        return self.bills.undo_booked_bill(bill_id, company_id=company_id, actor=actor)
    def delete_purchase_bill(self, bill_id: str, *, company_id: str | None=None, actor: str='founder') -> tuple[bool, WorkspaceStateResponse]:
        return self.bills.delete_purchase_bill(bill_id, company_id=company_id, actor=actor)
    def save_sales_recon(self, summary: SalesReconSummary, *, seller_state: str, recon_date: date, return_period: str | None=None, company_id: str | None=None, actor: str='founder') -> WorkspaceSalesSnapshot:
        return self.filing.save_sales_recon(summary, seller_state=seller_state, recon_date=recon_date, return_period=return_period, company_id=company_id, actor=actor)
    def merge_sales_orders_and_reconcile(self, *, orders: list[ShopifyOrder], shipments: list[ShiprocketShipment], settlements: list[RazorpaySettlement], seller_state: str, recon_date: date, explicit_return_period: str | None=None, company_id: str | None=None, actor: str='founder', replace_old_months: bool=False) -> tuple[str, list[str], dict[str, int], dict[str, SalesReconSummary]]:
        return self.filing.merge_sales_orders_and_reconcile(orders=orders, shipments=shipments, settlements=settlements, seller_state=seller_state, recon_date=recon_date, explicit_return_period=explicit_return_period, company_id=company_id, actor=actor, replace_old_months=replace_old_months)
    def recalculate_sales_months(self, periods: Iterable[str] | None=None, *, company_id: str | None=None, actor: str='founder') -> dict[str, SalesReconSummary]:
        return self.filing.recalculate_sales_months(periods, company_id=company_id, actor=actor)
    def list_credit_notes_by_month(self, *, company_id: str | None=None) -> dict[str, list[CreditNote]]:
        return self.filing.list_credit_notes_by_month(company_id=company_id)
    def list_credit_notes_for_month(self, return_period: str, *, company_id: str | None=None) -> tuple[list[CreditNote], list[ReconciliationException]]:
        return self.filing.list_credit_notes_for_month(return_period, company_id=company_id)
    def save_sales_order_fixes(self, req: SalesOrderFixRequest, *, company_id: str | None=None, actor: str='founder') -> tuple[int, list[str], dict[str, SalesReconSummary]]:
        return self.filing.save_sales_order_fixes(req, company_id=company_id, actor=actor)
    def list_sales_order_fixes(self, *, company_id: str | None=None) -> list[dict[str, Any]]:
        return self.filing.list_sales_order_fixes(company_id=company_id)
    def list_sales_orders_for_ui(self, return_period: str='', order_ids: list[str] | None=None, *, company_id: str | None=None) -> list[dict[str, Any]]:
        return self.filing.list_sales_orders_for_ui(return_period, order_ids, company_id=company_id)
    def get_sales_products(self, return_period: str='', *, company_id: str | None=None) -> list[SalesProduct]:
        return self.filing.get_sales_products(return_period, company_id=company_id)
    def periods_containing_products(self, product_keys: Iterable[str] | str, *, company_id: str | None=None) -> list[str]:
        return self.filing.periods_containing_products(product_keys, company_id=company_id)
    def save_bank_recon_run(self, result: BankReconResult, *, opening_balance: Decimal, return_period: str | None=None, company_id: str | None=None, actor: str='founder') -> BankReconRunRecord:
        return self.filing.save_bank_recon_run(result, opening_balance=opening_balance, return_period=return_period, company_id=company_id, actor=actor)
    def list_bank_recon_runs(self, *, company_id: str | None=None, return_period: str='', limit: int=20) -> list[BankReconRunRecord]:
        return self.filing.list_bank_recon_runs(company_id=company_id, return_period=return_period, limit=limit)
    def save_marketplace_sales_run(self, *, channel: str, return_period: str, summary: MultiChannelReconResult | None=None, outward_lines: list[GSPOutwardSupplyLine] | tuple[GSPOutwardSupplyLine, ...] = (), company_id: str | None=None, actor: str='founder', gst_problems: list[ReconciliationException] | tuple[ReconciliationException, ...] = (), invoices_total: int | None=None, invoices_included: int | None=None, payouts: Sequence[MarketplacePayout] = ()) -> MarketplaceSalesRunRecord:
        return self.filing.save_marketplace_sales_run(channel=channel, return_period=return_period, summary=summary, outward_lines=outward_lines, company_id=company_id, actor=actor, gst_problems=gst_problems, invoices_total=invoices_total, invoices_included=invoices_included, payouts=payouts)
    def bank_flows_for(self, first_day: date, last_day: date, company_id: str | None=None) -> tuple[ExpectedBankFlow, ...]:
        return load_bank_flows(self._db, first_day, last_day, company_id)
    def list_marketplace_sales_runs(self, *, company_id: str | None=None, return_period: str='', channel: str='', limit: int=50) -> list[MarketplaceSalesRunRecord]:
        return self.filing.list_marketplace_sales_runs(company_id=company_id, return_period=return_period, channel=channel, limit=limit)
    def get_period_marketplace_sales(self, return_period: str, *, company_id: str | None=None) -> dict[str, list[GSPOutwardSupplyLine]]:
        return self.filing.get_period_marketplace_sales(return_period, company_id=company_id)
    def get_period_marketplace_outward_lines(self, return_period: str, *, company_id: str | None=None) -> list[GSPOutwardSupplyLine]:
        return self.filing.get_period_marketplace_outward_lines(return_period, company_id=company_id)
    def get_period_marketplace_status(self, return_period: str, *, company_id: str | None=None) -> dict[str, Any]:
        return self.filing.get_period_marketplace_status(return_period, company_id=company_id)
    def delete_marketplace_month(self, channel: str, return_period: str, *, company_id: str | None=None, actor: str='founder') -> int:
        return self.filing.delete_marketplace_month(channel, return_period, company_id=company_id, actor=actor)
    def clear_company_aux_runs(self, company_id: str) -> None:
        self.filing.clear_company_aux_runs(company_id)
    def save_gstr2b_recon(self, gstr2b_json: str, recon: GSTR2BReconResult, *, return_period: str | None=None, company_id: str | None=None, actor: str='founder') -> WorkspaceGSTR2BSnapshot:
        return self.filing.save_gstr2b_recon(gstr2b_json, recon, return_period=return_period, company_id=company_id, actor=actor)
    def set_bill_credit_choice(self, bill_id: str, return_period: str, choice: str, *, company_id: str | None=None, actor: str='founder') -> PurchaseBillDraft:
        return self.bills.set_bill_credit_choice(bill_id, return_period, choice, company_id=company_id, actor=actor)
    def append_chat_exchange(self, user_text: str, assistant_text: str, *, mode: str='deterministic_grounded', citations: tuple[ChatCitation, ...]=(), ai_cost_inr: Decimal=ZERO, company_id: str | None=None) -> tuple[ChatMessageRecord, ChatMessageRecord]:
        return self.integrations.append_chat_exchange(user_text, assistant_text, mode=mode, citations=citations, ai_cost_inr=ai_cost_inr, company_id=company_id)
    def reset_preview(self, *, company_id: str | None=None) -> dict[str, Any]:
        preview = self.workspace.reset_preview(company_id=company_id)
        cid = str(preview.get("company_id", DEFAULT_COMPANY_ID))
        preview.update(self.filing.get_reset_aux_counts(company_id=cid))
        return preview
    def reset_workspace(self, *, company_id: str | None=None, actor: str='founder') -> WorkspaceStateResponse:
        ws = self.workspace.reset_workspace(company_id=company_id, actor=actor)
        self.filing.clear_company_aux_runs(ws.active_company_id)
        return ws
    def erase_preview(self) -> dict[str, Any]:
        return self.workspace.erase_preview()
    def erase_everything(self, *, actor: str='founder') -> str:
        return self.workspace.erase_everything(actor=actor)
    def seed_workspace(self, *, brand_profile: BrandProfile, bills: list[PurchaseBillDraft], sales_summary: SalesReconSummary, sales_recon_date: date, gstr2b_json: str, booking_date: date | None=None, company_id: str | None=None, actor: str='founder') -> WorkspaceStateResponse:
        return self.workspace.seed_workspace(brand_profile=brand_profile, bills=bills, sales_summary=sales_summary, sales_recon_date=sales_recon_date, gstr2b_json=gstr2b_json, booking_date=booking_date, company_id=company_id, actor=actor)
    def seed_sample_workspace(self, *, brand_profile: BrandProfile, bills: list[PurchaseBillDraft], sales_summary: SalesReconSummary, sales_recon_date: date, gstr2b_json: str, orders: Sequence[ShopifyOrder]=(), shipments: Sequence[ShiprocketShipment]=(), settlements: Sequence[RazorpaySettlement]=(), booking_date: date | None=None, actor: str='founder') -> WorkspaceStateResponse:
        return self.workspace.seed_sample_workspace(brand_profile=brand_profile, bills=bills, sales_summary=sales_summary, sales_recon_date=sales_recon_date, gstr2b_json=gstr2b_json, orders=orders, shipments=shipments, settlements=settlements, booking_date=booking_date, actor=actor)
    def leave_sample_workspace(self, *, actor: str='founder') -> WorkspaceStateResponse:
        return self.workspace.leave_sample_workspace(actor=actor)
    def remove_sample_entries(self, *, company_id: str | None=None, actor: str='founder') -> WorkspaceStateResponse:
        return self.workspace.remove_sample_entries(company_id=company_id, actor=actor)
    def restore_auto_backup(self, name: str, *, actor: str='founder') -> WorkspaceStateResponse:
        return self.workspace.restore_auto_backup(name, actor=actor)
    def is_gmail_attachment_synced(self, gmail_message_id: str, gmail_attachment_id: str, *, account_id: str='', company_id: str | None=None) -> str | None:
        return self.integrations.is_gmail_attachment_synced(gmail_message_id, gmail_attachment_id, account_id=account_id, company_id=company_id)
    def is_gmail_message_filename_synced(self, gmail_message_id: str, filename: str, *, account_id: str='', company_id: str | None=None) -> str | None:
        return self.integrations.is_gmail_message_filename_synced(gmail_message_id, filename, account_id=account_id, company_id=company_id)
    def save_bill_document(self, bill_id: str, *, filename: str, mime_type: str, file_bytes: bytes, company_id: str | None=None) -> str:
        return self.bills.save_bill_document(bill_id, filename=filename, mime_type=mime_type, file_bytes=file_bytes, company_id=company_id)
    def get_bill_document(self, bill_id: str, *, company_id: str | None=None) -> tuple[str, str, bytes] | None:
        return self.bills.get_bill_document(bill_id, company_id=company_id)
    def get_bill_document_ids(self, *, company_id: str | None=None) -> set[str]:
        return self.bills.get_bill_document_ids(company_id=company_id)
    def find_existing_bill_by_sha256(self, content_sha256: str, *, company_id: str | None=None) -> str | None:
        return self.bills.find_existing_bill_by_sha256(content_sha256, company_id=company_id)
    def cleanup_invalid_bills(self, *, company_id: str | None=None, actor: str='founder') -> tuple[int, WorkspaceStateResponse]:
        return self.bills.cleanup_invalid_bills(company_id=company_id, actor=actor)
    def list_bill_history(self, bill_id: str, *, company_id: str | None=None, limit: int=50) -> list[AuditEventRecord] | None:
        return self.bills.list_bill_history(bill_id, company_id=company_id, limit=limit)
    def approve_clean_bills(self, *, bill_ids: Sequence[str]=(), company_id: str | None=None, actor: str='founder') -> tuple[list[str], list[dict[str, str]], WorkspaceStateResponse]:
        return self.bills.approve_clean_bills(bill_ids=bill_ids, company_id=company_id, actor=actor)
    def find_existing_bill_by_vendor_invoice(self, *, vendor_gstin: str, invoice_no: str, vendor_name: str='', invoice_fy: str='', total_amount: Decimal | None=None, company_id: str | None=None) -> str | None:
        return self.bills.find_existing_bill_by_vendor_invoice(vendor_gstin=vendor_gstin, invoice_no=invoice_no, vendor_name=vendor_name, invoice_fy=invoice_fy, total_amount=total_amount, company_id=company_id)
    def record_gmail_synced_attachment(self, *, gmail_message_id: str, gmail_attachment_id: str, sender: str, subject: str, filename: str, bill_id: str, account_id: str='', company_id: str | None=None, actor: str='gmail_connector') -> None:
        return self.integrations.record_gmail_synced_attachment(gmail_message_id=gmail_message_id, gmail_attachment_id=gmail_attachment_id, sender=sender, subject=subject, filename=filename, bill_id=bill_id, account_id=account_id, company_id=company_id, actor=actor)
    def get_gmail_sync_stats(self, *, company_id: str | None=None) -> tuple[int, str]:
        return self.integrations.get_gmail_sync_stats(company_id=company_id)
    def save_browser_session(self, state: BrowserSessionState, *, company_id: str | None=None, action: str='session_updated', actor: str='founder') -> BrowserSessionState:
        return self.integrations.save_browser_session(state, company_id=company_id, action=action, actor=actor)
    def get_browser_session(self, session_id: str, *, company_id: str | None=None) -> BrowserSessionState | None:
        return self.integrations.get_browser_session(session_id, company_id=company_id)
    def list_browser_sessions(self, limit: int=15, *, company_id: str | None=None) -> list[BrowserSessionState]:
        return self.integrations.list_browser_sessions(limit, company_id=company_id)
    def get_saved_drafts(self, *, company_id: str | None=None, return_period: str | None=None) -> list[PurchaseBillDraft]:
        return self.bills.get_saved_drafts(company_id=company_id, return_period=return_period)
    def _read_workspace_state_conn(self, conn: sqlite3.Connection, *, company_id: str, return_period: str='') -> WorkspaceStateResponse:
        return self.workspace.read_workspace_state_conn(conn, company_id=company_id, return_period=return_period)
    def get_workspace_state(self, *, company_id: str | None=None, return_period: str | None=None) -> WorkspaceStateResponse:
        return self.workspace.get_workspace_state(company_id=company_id, return_period=return_period)
    def _collect_db_counts(self, conn: sqlite3.Connection) -> dict[str, int]:
        counts = self.workspace._collect_db_counts(conn)
        counts.update(self.filing.collect_aux_table_counts(conn))
        return counts
    def create_backup_zip(self, destination_zip: Path | None=None, *, actor: str='founder') -> tuple[bytes, dict[str, Any]]:
        return self.workspace.create_backup_zip(destination_zip, actor=actor)
    def restore_from_backup_zip(self, zip_bytes: bytes, *, expected_sha256: str='', actor: str='founder') -> dict[str, Any]:
        return self.workspace.restore_from_backup_zip(zip_bytes, expected_sha256=expected_sha256, actor=actor)
    def upsert_sales_invoice_mappings(self, mappings: Sequence[ExternalInvoiceMapping], *, company_id: str | None=None, actor: str='founder') -> tuple[int, list[str]]:
        return self.productivity.upsert_sales_invoice_mappings(mappings, company_id=company_id, actor=actor)
    def list_sales_invoice_mappings(self, *, company_id: str | None=None, limit: int=500) -> list[ExternalInvoiceMapping]:
        return self.productivity.list_sales_invoice_mappings(company_id=company_id, limit=limit)
    def get_sales_invoice_mapping_map(self, *, company_id: str | None=None) -> dict[str, ExternalInvoiceMapping]:
        return self.productivity.get_sales_invoice_mapping_map(company_id=company_id)
    def delete_sales_invoice_mappings(self, *, source_app: str='', company_id: str | None=None, actor: str='founder') -> tuple[int, list[str]]:
        return self.productivity.delete_sales_invoice_mappings(source_app=source_app, company_id=company_id, actor=actor)
    def upsert_vendor_memory(self, req: VendorMemoryUpsertRequest, *, source: str='manual', last_bill_id: str='', actor: str='founder') -> VendorMemoryRecord:
        return self.productivity.upsert_vendor_memory(req, source=source, last_bill_id=last_bill_id, actor=actor)
    def list_vendor_memory(self, *, company_id: str | None=None, query: str='') -> list[VendorMemoryRecord]:
        return self.productivity.list_vendor_memory(company_id=company_id, query=query)
    def match_vendor_memory(self, *, vendor_name: str='', vendor_gstin: str='', company_id: str | None=None) -> tuple[VendorMemoryRecord | None, str]:
        return self.productivity.match_vendor_memory(vendor_name=vendor_name, vendor_gstin=vendor_gstin, company_id=company_id)
    def increment_vendor_memory_applied(self, memory_id: str, *, company_id: str | None=None) -> None:
        return self.productivity.increment_vendor_memory_applied(memory_id, company_id=company_id)
    def delete_vendor_memory(self, memory_id: str, *, company_id: str | None=None, actor: str='founder') -> bool:
        return self.productivity.delete_vendor_memory(memory_id, company_id=company_id, actor=actor)
    def record_vendor_nudges(self, items: Sequence[VendorNudgeLogItemRequest], *, company_id: str | None=None, actor: str='founder') -> list[VendorNudgeLogRecord]:
        return self.productivity.record_vendor_nudges(items, company_id=company_id, actor=actor)
    def list_vendor_nudge_logs(self, *, company_id: str | None=None, return_period: str='', limit: int=500) -> list[VendorNudgeLogRecord]:
        return self.productivity.list_vendor_nudge_logs(company_id=company_id, return_period=return_period, limit=limit)
    def delete_vendor_nudge_log(self, nudge_id: str, *, company_id: str | None=None) -> bool:
        return self.productivity.delete_vendor_nudge_log(nudge_id, company_id=company_id)
    def dismiss_deadline_nudge(self, nudge_key: str, *, mode: str='snooze_1d', as_of: date | None=None, company_id: str | None=None) -> str:
        return self.productivity.dismiss_deadline_nudge(nudge_key, mode=mode, as_of=as_of, company_id=company_id)
    def list_deadline_nudge_dismissals(self, *, company_id: str | None=None) -> dict[str, str]:
        return self.productivity.list_deadline_nudge_dismissals(company_id=company_id)
