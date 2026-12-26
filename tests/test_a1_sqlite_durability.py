"""Sprint A1 tests: SQLite migrations, multi-month isolation, vendor uniqueness, multi-company, concurrency & backup."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
import unittest
import zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from checks.fixed_day import hold_december_2026
from src.api.main import (
    app,
    clear_workspace_store_cache,
    get_workspace_store,
    set_workspace_store,
)
from src.db.migrations import LATEST_SCHEMA_VERSION, get_schema_version
from src.db.store import WorkspaceStore, resolve_default_db_path
from src.engine.gstr2b import reconcile_gstr2b
from src.ingest.gstr2b_json import parse_gstr2b_json
from src.schema import (
    EntityType,
    PurchaseBillDraft,
    SafeEndState,
    WorkspaceBillApproveRequest,
)


def _make_legacy_v0_db(db_path: Path) -> None:
    """Create a realistic legacy v0 SQLite DB (PRAGMA user_version = 0, old columns only)."""
    conn = sqlite3.connect(str(db_path))
    try:
        conn.executescript(
            """
            CREATE TABLE brand_profile (
                brand_id TEXT PRIMARY KEY,
                brand_name TEXT NOT NULL,
                brand_gstin TEXT NOT NULL,
                brand_state TEXT NOT NULL,
                entity_type TEXT NOT NULL,
                prior_fy_turnover_inr TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE purchase_bills (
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
            );
            CREATE TABLE sales_recon_runs (
                run_id TEXT PRIMARY KEY,
                recon_date TEXT NOT NULL,
                seller_state TEXT NOT NULL,
                safe_end_state TEXT NOT NULL,
                net_gst_sales_total TEXT NOT NULL,
                cod_pending_total TEXT NOT NULL,
                bank_received_total TEXT NOT NULL,
                summary_json TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE gstr2b_recon_runs (
                run_id TEXT PRIMARY KEY,
                return_period TEXT NOT NULL,
                recipient_gstin TEXT NOT NULL,
                safe_end_state TEXT NOT NULL,
                safe_claimable_itc TEXT NOT NULL,
                at_risk_itc TEXT NOT NULL,
                gstr2b_json TEXT NOT NULL,
                recon_json TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE chat_messages (
                msg_id TEXT PRIMARY KEY,
                seq_order INTEGER NOT NULL,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                mode TEXT NOT NULL,
                citations_json TEXT NOT NULL,
                ai_cost_inr TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE audit_events (
                event_id TEXT PRIMARY KEY,
                seq_order INTEGER NOT NULL,
                entity_type TEXT NOT NULL,
                entity_id TEXT NOT NULL,
                action TEXT NOT NULL,
                actor TEXT NOT NULL,
                detail TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE gmail_synced_attachments (
                sync_key TEXT PRIMARY KEY,
                gmail_message_id TEXT NOT NULL,
                gmail_attachment_id TEXT NOT NULL,
                sender TEXT NOT NULL,
                subject TEXT NOT NULL,
                filename TEXT NOT NULL,
                bill_id TEXT NOT NULL,
                synced_at TEXT NOT NULL
            );
            CREATE TABLE browser_sessions (
                session_id TEXT PRIMARY KEY,
                portal_type TEXT NOT NULL,
                session_status TEXT NOT NULL,
                safe_end_state TEXT NOT NULL,
                state_json TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE workspace_meta (
                meta_key TEXT PRIMARY KEY,
                meta_value TEXT NOT NULL
            );
            CREATE TABLE bill_documents (
                bill_id TEXT PRIMARY KEY,
                filename TEXT NOT NULL,
                mime_type TEXT NOT NULL,
                content_sha256 TEXT NOT NULL,
                file_bytes BLOB NOT NULL,
                created_at TEXT NOT NULL
            );
            """
        )
        conn.execute(
            """
            INSERT INTO brand_profile VALUES (
                'default', 'Legacy D2C Co', '27AABCL1234C1Z4', 'MH',
                'private_limited', '12000000.00', '2026-11-30T10:00:00+00:00'
            )
            """
        )
        legacy_draft = PurchaseBillDraft(
            bill_id="LEG-01",
            vendor_name="Surat Looms",
            vendor_gstin="24ABCDE1234F1Z6",
            invoice_no="SL-LEG-01",
            invoice_date=date(2026, 11, 15),
            hsn_or_sac="5208",
            taxable_value=Decimal("10000.00"),
            igst=Decimal("500.00"),
            total_amount=Decimal("10500.00"),
            confidence=Decimal("0.98"),
        )
        conn.execute(
            """
            INSERT INTO purchase_bills VALUES (
                'LEG-01', 1, ?, '{}', 'auto_verified', 1, 1,
                'Surat Looms', 'SL-LEG-01', '10500.00', '500.00', '0.00', '0.00',
                '2026-11-30T10:00:00+00:00'
            )
            """,
            (legacy_draft.model_dump_json(),),
        )
        conn.commit()
    finally:
        conn.close()


setUpModule = hold_december_2026


class TestA1SQLiteDurability(unittest.TestCase):
    def test_numbered_migrations_and_automatic_pre_migration_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "legacy_v0.db"
            _make_legacy_v0_db(db_path)
            self.assertEqual(get_schema_version(db_path), 0)

            store = WorkspaceStore(db_path)
            self.assertEqual(store.schema_version, LATEST_SCHEMA_VERSION)
            self.assertEqual(get_schema_version(db_path), LATEST_SCHEMA_VERSION)
            self.assertIsNotNone(store.last_migration_snapshot)
            assert store.last_migration_snapshot is not None
            self.assertTrue(store.last_migration_snapshot.exists())
            self.assertEqual(get_schema_version(store.last_migration_snapshot), 0)

            # Snapshot passes SQLite integrity_check
            snap_conn = sqlite3.connect(str(store.last_migration_snapshot))
            try:
                self.assertEqual(
                    snap_conn.execute("PRAGMA integrity_check").fetchone()[0], "ok"
                )
            finally:
                snap_conn.close()

            # Legacy bill is preserved and backfilled with period, vendor_gstin, and Indian FY
            ws = store.get_workspace_state()
            self.assertEqual(ws.brand_profile.brand_name, "Legacy D2C Co")
            self.assertEqual(ws.total_bills, 1)
            self.assertEqual(ws.verified_bills[0].return_period, "112026")
            self.assertEqual(ws.verified_bills[0].invoice_fy, "2026-27")
            self.assertEqual(ws.available_return_periods, ("112026",))

            # Re-opening at latest version is idempotent and creates no extra snapshot
            reopened = WorkspaceStore(db_path)
            self.assertIsNone(reopened.last_migration_snapshot)

    def test_multimonth_isolation_and_period_scoped_gstr2b(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = WorkspaceStore(Path(tmp) / "multimonth.db")
            nov_bill = PurchaseBillDraft(
                bill_id="NOV-01",
                vendor_name="Surat Looms",
                vendor_gstin="24ABCDE1234F1Z6",
                invoice_no="SL-NOV-01",
                invoice_date=date(2026, 11, 10),
                hsn_or_sac="5208",
                taxable_value=Decimal("10000.00"),
                igst=Decimal("500.00"),
                total_amount=Decimal("10500.00"),
                confidence=Decimal("0.98"),
            )
            dec_bill = PurchaseBillDraft(
                bill_id="DEC-01",
                vendor_name="Surat Looms",
                vendor_gstin="24ABCDE1234F1Z6",
                invoice_no="SL-DEC-01",
                invoice_date=date(2026, 12, 10),
                hsn_or_sac="5208",
                taxable_value=Decimal("20000.00"),
                igst=Decimal("1000.00"),
                total_amount=Decimal("21000.00"),
                confidence=Decimal("0.98"),
            )
            store.save_purchase_bill(nov_bill, booking_date=date(2026, 11, 30))
            store.save_purchase_bill(dec_bill, booking_date=date(2026, 12, 15))

            ws_nov = store.get_workspace_state(return_period="112026")
            ws_dec = store.get_workspace_state(return_period="122026")
            ws_all = store.get_workspace_state()
            self.assertEqual(ws_nov.total_bills, 1)
            self.assertEqual(ws_nov.verified_bills[0].bill_id, "NOV-01")
            self.assertEqual(ws_dec.total_bills, 1)
            self.assertEqual(ws_dec.verified_bills[0].bill_id, "DEC-01")
            self.assertEqual(ws_all.available_return_periods, ("122026", "112026"))

            dec_2b = json.dumps(
                {
                    "data": {
                        "gstin": "27AABCL1234C1Z4",
                        "rtnprd": "122026",
                        "docdata": {
                            "b2b": [
                                {
                                    "ctin": "24ABCDE1234F1Z6",
                                    "trdnm": "Surat Looms",
                                    "inv": [
                                        {
                                            "inum": "SL-DEC-01",
                                            "dt": "10-12-2026",
                                            "val": 21000,
                                            "txval": 20000,
                                            "igst": 1000,
                                            "itcavl": "Y",
                                        }
                                    ],
                                }
                            ]
                        },
                    }
                }
            )
            doc_dec = parse_gstr2b_json(dec_2b)
            all_drafts = store.get_saved_drafts()
            recon_dec = reconcile_gstr2b(
                doc_dec,
                all_drafts,
                brand_state="MH",
                brand_gstin="27AABCL1234C1Z4",
                booking_date=date(2026, 12, 15),
            )
            self.assertEqual(recon_dec.missing_in_2b_count, 0)
            self.assertEqual(recon_dec.at_risk_itc_missing_or_mismatch, Decimal("0.00"))
            self.assertEqual(recon_dec.safe_claimable_itc_table_4a5, Decimal("1000.00"))
            self.assertEqual(recon_dec.safe_end_state, SafeEndState.AUTO_VERIFIED)

            # Explicit carry-forward of prior month bill flags it when missing in Dec 2B
            recon_cf = reconcile_gstr2b(
                doc_dec,
                all_drafts,
                brand_state="MH",
                brand_gstin="27AABCL1234C1Z4",
                booking_date=date(2026, 12, 15),
                carry_forward_bill_ids={"NOV-01"},
            )
            self.assertEqual(recon_cf.missing_in_2b_count, 1)
            self.assertEqual(recon_cf.at_risk_itc_missing_or_mismatch, Decimal("500.00"))

            # Late-filed Nov invoice appearing inside Dec 2B DOES match and claim ITC
            dec_2b_with_late_nov = json.dumps(
                {
                    "data": {
                        "gstin": "27AABCL1234C1Z4",
                        "rtnprd": "122026",
                        "docdata": {
                            "b2b": [
                                {
                                    "ctin": "24ABCDE1234F1Z6",
                                    "trdnm": "Surat Looms",
                                    "inv": [
                                        {
                                            "inum": "SL-DEC-01",
                                            "dt": "10-12-2026",
                                            "val": 21000,
                                            "txval": 20000,
                                            "igst": 1000,
                                            "itcavl": "Y",
                                        },
                                        {
                                            "inum": "SL-NOV-01",
                                            "dt": "10-11-2026",
                                            "val": 10500,
                                            "txval": 10000,
                                            "igst": 500,
                                            "itcavl": "Y",
                                        },
                                    ],
                                }
                            ]
                        },
                    }
                }
            )
            recon_late = reconcile_gstr2b(
                parse_gstr2b_json(dec_2b_with_late_nov),
                all_drafts,
                brand_state="MH",
                brand_gstin="27AABCL1234C1Z4",
                booking_date=date(2026, 12, 15),
            )
            self.assertEqual(recon_late.matched_count, 2)
            self.assertEqual(recon_late.safe_claimable_itc_table_4a5, Decimal("1500.00"))

    def test_same_invoice_no_across_two_vendors_and_fy_uniqueness(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = WorkspaceStore(Path(tmp) / "vendor_collision.db")
            bill_alpha = PurchaseBillDraft(
                bill_id="",
                vendor_name="Vendor Alpha Fabrics",
                vendor_gstin="24ABCDE1234F1Z6",
                invoice_no="INV-001",
                invoice_date=date(2026, 12, 5),
                hsn_or_sac="5208",
                taxable_value=Decimal("10000.00"),
                igst=Decimal("500.00"),
                total_amount=Decimal("10500.00"),
                confidence=Decimal("0.98"),
            )
            bill_beta = PurchaseBillDraft(
                bill_id="",
                vendor_name="Vendor Beta Cartons",
                vendor_gstin="29ABCDE1234F1ZW",
                invoice_no="INV-001",
                invoice_date=date(2026, 12, 6),
                hsn_or_sac="4819",
                taxable_value=Decimal("20000.00"),
                igst=Decimal("1000.00"),
                total_amount=Decimal("21000.00"),
                confidence=Decimal("0.98"),
            )
            res_a, _ = store.save_purchase_bill(bill_alpha, booking_date=date(2026, 12, 14))
            res_b, ws_after = store.save_purchase_bill(bill_beta, booking_date=date(2026, 12, 14))

            self.assertTrue(res_a.bill_id.startswith("bill-"))
            self.assertTrue(res_b.bill_id.startswith("bill-"))
            self.assertNotEqual(res_a.bill_id, res_b.bill_id)
            self.assertEqual(ws_after.total_bills, 2)

            # Same vendor + same invoice_no + same FY under a new bill_id must fail cleanly
            dup_alpha = bill_alpha.model_copy(update={"bill_id": ""})
            with self.assertRaises(ValueError):
                store.save_purchase_bill(dup_alpha, booking_date=date(2026, 12, 14))

            # Same vendor + same invoice_no in PRIOR Indian FY (2025-26) is valid and kept separately
            prior_fy_alpha = bill_alpha.model_copy(
                update={"bill_id": "", "invoice_date": date(2026, 3, 15)}
            )
            res_prev, ws_fy = store.save_purchase_bill(prior_fy_alpha, booking_date=date(2026, 3, 20))
            self.assertEqual(ws_fy.total_bills, 3)
            self.assertEqual(ws_fy.auto_verified_bills_count, 2)
            self.assertNotEqual(res_prev.bill_id, res_a.bill_id)

    def test_24_thread_concurrent_bill_updates_lose_zero_fields(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "conc24.db"
            store = WorkspaceStore(db_path)
            store.save_purchase_bill(
                PurchaseBillDraft(
                    bill_id="CONC-TARGET",
                    vendor_name="Initial Vendor",
                    vendor_gstin="27AABCP3322K1ZI",
                    invoice_no="INIT-001",
                    invoice_date=date(2026, 12, 1),
                    hsn_or_sac="481910",
                    taxable_value=Decimal("1000.00"),
                    cgst=Decimal("25.00"),
                    sgst=Decimal("25.00"),
                    total_amount=Decimal("1050.00"),
                    confidence=Decimal("0.75"),
                )
            )

            field_updates: list[WorkspaceBillApproveRequest] = [
                WorkspaceBillApproveRequest(vendor_name="Concurrent Vendor Updated", founder_approved=True),
                WorkspaceBillApproveRequest(vendor_gstin="24ABCDE1234F1Z6", founder_approved=True),
                WorkspaceBillApproveRequest(invoice_no="INV-CONC-FINAL", founder_approved=True),
                WorkspaceBillApproveRequest(invoice_date=date(2026, 12, 8), founder_approved=True),
                WorkspaceBillApproveRequest(fx_rate_source="RBI Reference Rate", founder_approved=True),
                WorkspaceBillApproveRequest(fx_rate_date=date(2026, 12, 7), founder_approved=True),
                WorkspaceBillApproveRequest(taxable_value=Decimal("2000.00"), founder_approved=True),
                WorkspaceBillApproveRequest(cgst=Decimal("50.00"), founder_approved=True),
                WorkspaceBillApproveRequest(sgst=Decimal("50.00"), founder_approved=True),
                WorkspaceBillApproveRequest(total_amount=Decimal("2100.00"), founder_approved=True),
                WorkspaceBillApproveRequest(fx_rate=Decimal("85.50"), founder_approved=True),
                WorkspaceBillApproveRequest(igst=Decimal("0.00"), founder_approved=True),
            ]
            errors: list[str] = []

            def run_task(idx: int) -> None:
                try:
                    if idx < 12:
                        store.approve_or_update_bill("CONC-TARGET", field_updates[idx])
                    else:
                        n = idx - 12
                        store.save_purchase_bill(
                            PurchaseBillDraft(
                                bill_id="",
                                vendor_name=f"Parallel Vendor {n}",
                                vendor_gstin="27AABCP3322K1ZI",
                                invoice_no=f"PAR-{n:03d}",
                                invoice_date=date(2026, 12, 9),
                                hsn_or_sac="481910",
                                taxable_value=Decimal("500.00"),
                                cgst=Decimal("12.50"),
                                sgst=Decimal("12.50"),
                                total_amount=Decimal("525.00"),
                                confidence=Decimal("0.98"),
                            )
                        )
                except Exception as exc:
                    errors.append(f"worker-{idx}: {type(exc).__name__}: {exc}")

            with ThreadPoolExecutor(max_workers=12) as pool:
                list(pool.map(run_task, range(24)))

            self.assertEqual(errors, [])
            ws = store.get_workspace_state()
            self.assertEqual(ws.total_bills, 13)
            target = next(
                b for b in (*ws.verified_bills, *ws.pending_bills) if b.bill_id == "CONC-TARGET"
            )
            self.assertEqual(target.draft.vendor_name, "Concurrent Vendor Updated")
            self.assertEqual(target.draft.vendor_gstin, "24ABCDE1234F1Z6")
            self.assertEqual(target.draft.invoice_no, "INV-CONC-FINAL")
            self.assertEqual(target.draft.invoice_date, date(2026, 12, 8))
            self.assertEqual(target.draft.fx_rate_source, "RBI Reference Rate")
            self.assertEqual(target.draft.fx_rate_date, date(2026, 12, 7))
            self.assertEqual(target.draft.taxable_value, Decimal("2000.00"))
            self.assertEqual(target.draft.cgst, Decimal("50.00"))
            self.assertEqual(target.draft.sgst, Decimal("50.00"))
            self.assertEqual(target.draft.igst, Decimal("0.00"))
            self.assertEqual(target.draft.total_amount, Decimal("2100.00"))
            self.assertEqual(target.draft.fx_rate, Decimal("85.50"))
            self.assertTrue(target.draft.founder_approved)

            conn = sqlite3.connect(str(db_path))
            try:
                self.assertEqual(conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            finally:
                conn.close()

    def test_multi_company_multi_gstin_singleton_and_backup_restore_api(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            local_app = Path(tmpdir) / "LocalAppData"
            defaults = {"LEMON_DB_PATH": "", "LEMON_DATA_DIR": "", "LOCALAPPDATA": str(local_app)}
            with patch.dict(os.environ, defaults):
                self.assertEqual(resolve_default_db_path(), local_app / "Lemon" / "lemon.db")

            db_a = Path(tmpdir) / "primary" / "lemon.db"
            db_b = Path(tmpdir) / "clean_machine" / "lemon.db"

            set_workspace_store(None)
            clear_workspace_store_cache()
            try:
                with patch.dict(os.environ, {"LEMON_DB_PATH": str(db_a)}):
                    with TestClient(app) as client:
                        # Singleton via FastAPI lifespan returns identical cached instance
                        s1 = get_workspace_store()
                        s2 = get_workspace_store()
                        self.assertIs(s1, s2)
                        self.assertIs(app.state.workspace_store, s1)

                        # Save bill + PDF document in default company
                        r_bill_a = client.post(
                            "/api/v1/workspace/bills/save",
                            json={
                                "draft": {
                                    "bill_id": "",
                                    "vendor_name": "Surat Looms",
                                    "vendor_gstin": "24ABCDE1234F1Z6",
                                    "invoice_no": "CO-A-01",
                                    "invoice_date": "2026-12-05",
                                    "hsn_or_sac": "5208",
                                    "taxable_value": "10000.00",
                                    "igst": "500.00",
                                    "total_amount": "10500.00",
                                    "confidence": "0.98",
                                }
                            },
                        )
                        self.assertEqual(r_bill_a.status_code, 200)
                        bill_a_id = r_bill_a.json()["bill"]["bill_id"]
                        s1.save_bill_document(
                            bill_a_id,
                            filename="coa.pdf",
                            mime_type="application/pdf",
                            file_bytes=b"%PDF-1.4\nSample-A",
                        )

                        # Create Company B and add secondary HR GSTIN
                        r_comp = client.post(
                            "/api/v1/workspace/companies",
                            json={
                                "brand_name": "Aura Botanics Pvt. Ltd.",
                                "gstin": "29AABCR1122M1ZE",
                                "state_code": "KA",
                                "entity_type": EntityType.PRIVATE_LIMITED.value,
                            },
                        )
                        self.assertEqual(r_comp.status_code, 200)
                        comp_b_id = r_comp.json()["company"]["company_id"]

                        r_gstin = client.post(
                            f"/api/v1/workspace/companies/{comp_b_id}/gstins",
                            json={
                                "gstin": "06AABCG1234R1ZI",
                                "label": "Gurgaon FBA Warehouse",
                            },
                        )
                        self.assertEqual(r_gstin.status_code, 200)
                        self.assertEqual(r_gstin.json()["gstin"]["state_code"], "HR")

                        r_act = client.post(f"/api/v1/workspace/companies/{comp_b_id}/activate")
                        self.assertEqual(r_act.status_code, 200)
                        self.assertEqual(r_act.json()["workspace"]["total_bills"], 0)

                        # Save bill in Company B (same invoice_no as Company A allowed!)
                        r_bill_b = client.post(
                            "/api/v1/workspace/bills/save",
                            json={
                                "draft": {
                                    "bill_id": "",
                                    "vendor_name": "Surat Looms",
                                    "vendor_gstin": "24ABCDE1234F1Z6",
                                    "invoice_no": "CO-A-01",
                                    "invoice_date": "2026-12-06",
                                    "hsn_or_sac": "5208",
                                    "taxable_value": "4000.00",
                                    "igst": "200.00",
                                    "total_amount": "4200.00",
                                    "confidence": "0.98",
                                }
                            },
                        )
                        self.assertEqual(r_bill_b.status_code, 200)

                        # Reset Company B leaves Company A untouched
                        client.post("/api/v1/workspace/reset", json={"confirm": True})
                        r_ws_a = client.get("/api/v1/workspace/state", params={"company_id": "default"})
                        self.assertEqual(r_ws_a.status_code, 200)
                        self.assertEqual(r_ws_a.json()["total_bills"], 1)
                        self.assertEqual(r_ws_a.json()["verified_goods_itc"], "500.00")

                        # Backup ZIP + SHA-256
                        r_bak = client.post("/api/v1/workspace/backup")
                        self.assertEqual(r_bak.status_code, 200)
                        self.assertEqual(r_bak.headers["content-type"], "application/zip")
                        zip_bytes = r_bak.content
                        hdr_sha = r_bak.headers["x-lemon-backup-sha256"]
                        self.assertEqual(hashlib.sha256(zip_bytes).hexdigest(), hdr_sha)

                        with zipfile.ZipFile(BytesIO(zip_bytes), "r") as zf:
                            self.assertIn("lemon.db", zf.namelist())
                            self.assertIn("manifest.json", zf.namelist())
                            manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
                            self.assertEqual(manifest["format"], "lemon_workspace_backup_v1")

                # Restore on a brand-new clean directory
                clear_workspace_store_cache()
                with patch.dict(os.environ, {"LEMON_DB_PATH": str(db_b)}):
                    with TestClient(app) as client_b:
                        # Bad SHA-256 rejected cleanly with 422
                        r_bad_sha = client_b.post(
                            "/api/v1/workspace/restore",
                            files={"file": ("backup.zip", zip_bytes, "application/zip")},
                            data={"expected_sha256": "0" * 64},
                        )
                        self.assertEqual(r_bad_sha.status_code, 422)

                        r_restore = client_b.post(
                            "/api/v1/workspace/restore",
                            files={"file": ("backup.zip", zip_bytes, "application/zip")},
                            data={"expected_sha256": hdr_sha},
                        )
                        self.assertEqual(r_restore.status_code, 200)
                        self.assertEqual(r_restore.json()["integrity_check"], "ok")

                        r_restored_a = client_b.get(
                            "/api/v1/workspace/state", params={"company_id": "default"}
                        )
                        self.assertEqual(r_restored_a.status_code, 200)
                        self.assertEqual(r_restored_a.json()["total_bills"], 1)
                        self.assertEqual(r_restored_a.json()["verified_goods_itc"], "500.00")

                        r_comps = client_b.get("/api/v1/workspace/companies")
                        self.assertEqual(r_comps.status_code, 200)
                        self.assertEqual(len(r_comps.json()["companies"]), 2)
                        self.assertEqual(len(r_comps.json()["gstins_by_company"][comp_b_id]), 2)

                        restored_doc = get_workspace_store().get_bill_document(
                            bill_a_id, company_id="default"
                        )
                        self.assertIsNotNone(restored_doc)
                        assert restored_doc is not None
                        self.assertEqual(restored_doc[2], b"%PDF-1.4\nSample-A")
            finally:
                set_workspace_store(None)
                clear_workspace_store_cache()


if __name__ == "__main__":
    unittest.main()
