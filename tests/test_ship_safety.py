"""Ship readiness: one click must never delete the books.

Covers the separate sample company, safe reset, restorable automatic backups, empty new
companies, password-protected backups and the version 6 -> 7 upgrade.
"""

from __future__ import annotations

import io
import os
import sqlite3
import tempfile
import unittest
import zipfile
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest import mock

from fastapi.testclient import TestClient

from src.api.deps import SAMPLE_DIR
from src.api.main import app, set_workspace_store
from src.db.auto_backups import list_auto_backups, prune_auto_backups
from src.db.migrations import MIGRATIONS, LATEST_SCHEMA_VERSION, get_schema_version
from src.db.store import WorkspaceStore
from src.engine.reconcile_sales import reconcile_d2c_sales
from src.ingest.razorpay_csv import parse_razorpay_settlement_csv
from src.ingest.shiprocket_csv import parse_shiprocket_csv
from src.ingest.shopify_csv import parse_shopify_orders
from src.schema import CompanyCreateRequest, CompanyGSTINCreateRequest, PurchaseBillDraft

REAL_NAME = "Kaveri Threads Pvt. Ltd."
REAL_GSTIN = "29AAGCB1234D1Z3"
OTHER_GSTIN = "27AABCP3322K1ZI"
DEMO_NAME = "Lemon Apparel Studio Pvt. Ltd."
DEMO_GSTIN = "27AABCL1234C1Z4"
PASSWORD = "correct horse battery"

# Every table that holds per-company rows, with the query that reads one company's rows.
COMPANY_QUERIES: dict[str, str] = {
    "audit_events": "SELECT * FROM audit_events WHERE company_id = ? ORDER BY rowid",
    "bill_documents": "SELECT * FROM bill_documents WHERE company_id = ? ORDER BY rowid",
    "browser_sessions": "SELECT * FROM browser_sessions WHERE company_id = ? ORDER BY rowid",
    "chat_messages": "SELECT * FROM chat_messages WHERE company_id = ? ORDER BY rowid",
    "companies": "SELECT * FROM companies WHERE company_id = ? ORDER BY rowid",
    "company_gstins": "SELECT * FROM company_gstins WHERE company_id = ? ORDER BY rowid",
    "credit_note_sequences": "SELECT * FROM credit_note_sequences WHERE company_id = ? ORDER BY rowid",
    "electronic_credit_ledger_opening": (
        "SELECT * FROM electronic_credit_ledger_opening WHERE company_id = ? ORDER BY rowid"
    ),
    "gmail_synced_attachments": (
        "SELECT * FROM gmail_synced_attachments WHERE company_id = ? ORDER BY rowid"
    ),
    "gstr2b_recon_runs": "SELECT * FROM gstr2b_recon_runs WHERE company_id = ? ORDER BY rowid",
    "purchase_bills": "SELECT * FROM purchase_bills WHERE company_id = ? ORDER BY rowid",
    "sales_recon_runs": "SELECT * FROM sales_recon_runs WHERE company_id = ? ORDER BY rowid",
    "sku_hsn_overrides": "SELECT * FROM sku_hsn_overrides WHERE company_id = ? ORDER BY rowid",
    "tds_register_entries": "SELECT * FROM tds_register_entries WHERE company_id = ? ORDER BY rowid",
    "tds_vendor_fy_totals": "SELECT * FROM tds_vendor_fy_totals WHERE company_id = ? ORDER BY rowid",
    "brand_profile": "SELECT * FROM brand_profile WHERE brand_id = ? ORDER BY rowid",
}


def company_rows(db_path: Path, company_id: str) -> dict[str, list[tuple[Any, ...]]]:
    conn = sqlite3.connect(str(db_path))
    try:
        rows = {
            table: conn.execute(query, (company_id,)).fetchall()
            for table, query in COMPANY_QUERIES.items()
        }
        key = "sample_mode" if company_id == "default" else f"sample_mode:{company_id}"
        rows["workspace_meta"] = conn.execute(
            "SELECT * FROM workspace_meta WHERE meta_key = ?", (key,)
        ).fetchall()
        return rows
    finally:
        conn.close()


def scalar(db_path: Path, query: str, params: tuple[Any, ...] = ()) -> Any:
    conn = sqlite3.connect(str(db_path))
    try:
        row = conn.execute(query, params).fetchone()
        return None if row is None else row[0]
    finally:
        conn.close()


def real_bill(number: int, bill_id: str = "") -> PurchaseBillDraft:
    return PurchaseBillDraft(
        bill_id=bill_id or f"REAL-{number}",
        vendor_name="Surat Looms",
        vendor_gstin="24AABCK5678D1ZL",
        invoice_no=f"SL-REAL-{number}",
        invoice_date=date(2026, 12, 10),
        hsn_or_sac="610910",
        taxable_value=Decimal("10000.00"),
        igst=Decimal("500.00"),
        total_amount=Decimal("10500.00"),
        confidence=Decimal("0.98"),
    )


def save_sales(store: WorkspaceStore) -> None:
    day = date(2026, 12, 14)
    summary = reconcile_d2c_sales(
        orders=parse_shopify_orders(
            (SAMPLE_DIR / "shopify_orders.csv").read_text(encoding="utf-8"), default_date=day
        ),
        shipments=parse_shiprocket_csv(
            (SAMPLE_DIR / "shiprocket_shipments.csv").read_text(encoding="utf-8"), default_date=day
        ),
        settlements=parse_razorpay_settlement_csv(
            (SAMPLE_DIR / "razorpay_settlements.csv").read_text(encoding="utf-8"), default_date=day
        ),
        seller_state="KA",
        recon_date=day,
    )
    store.save_sales_recon(summary, seller_state="KA", recon_date=day)


class SafetyCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db = Path(self._tmp.name) / "books.db"
        self.store = WorkspaceStore(self.db)
        set_workspace_store(self.store)
        self.addCleanup(set_workspace_store, None)
        self.client = TestClient(app)

    # -- helpers -----------------------------------------------------------
    def post_json(self, path: str, body: Any = None, expect: int = 200) -> dict[str, Any]:
        response = self.client.post(path, json=body) if body is not None else self.client.post(path)
        self.assertEqual(response.status_code, expect, response.text)
        return response.json()

    def get_json(self, path: str) -> dict[str, Any]:
        response = self.client.get(path)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def save_profile(self, name: str = REAL_NAME, gstin: str = REAL_GSTIN) -> dict[str, Any]:
        return self.post_json(
            "/api/v1/workspace/profile",
            {
                "brand_name": name,
                "brand_gstin": gstin,
                "brand_state": "KA",
                "entity_type": "private_limited",
                "prior_fy_turnover_inr": "4000000.00",
            },
        )

    def make_real_business(self) -> str:
        """Three bills, a month of sales, a bill file, a chat and audit events."""
        self.save_profile()
        for number in (1, 2, 3):
            self.store.save_purchase_bill(real_bill(number), booking_date=date(2026, 12, 15))
        self.store.save_bill_document(
            "REAL-1", filename="sl1.pdf", mime_type="application/pdf", file_bytes=b"%PDF-real"
        )
        save_sales(self.store)
        self.store.append_chat_exchange("How much GST?", "Here is your saved total.")
        return self.store.get_active_company_id()

    def sample_company_ids(self) -> list[str]:
        return [
            c["company_id"]
            for c in self.get_json("/api/v1/workspace/companies")["companies"]
            if c["is_sample"]
        ]

    def gstins(self, company_id: str) -> list[str]:
        return [g.gstin for g in self.store.list_company_gstins(company_id)]

    def assert_real_books(self, state: dict[str, Any]) -> None:
        self.assertEqual(state["total_bills"], 3)
        self.assertEqual(state["brand_profile"]["brand_name"], REAL_NAME)
        self.assertEqual(state["brand_profile"]["brand_gstin"], REAL_GSTIN)
        self.assertIsNotNone(state["latest_sales_recon"])


class TestEmptyCompanies(SafetyCase):
    def test_fresh_install_has_no_demo_identity_and_shows_the_welcome_wizard(self) -> None:
        companies = self.get_json("/api/v1/workspace/companies")
        self.assertEqual(len(companies["companies"]), 1)
        only = companies["companies"][0]
        self.assertEqual((only["brand_name"], only["gstin"], only["is_sample"]), ("", "", False))
        self.assertEqual(companies["gstins_by_company"]["default"], [])
        self.assertTrue(self.get_json("/api/v1/founder/inbox")["needs_onboarding"])
        state = self.get_json("/api/v1/workspace/state")
        self.assertEqual(state["brand_profile"]["brand_name"], "")
        self.assertEqual(state["brand_profile"]["brand_gstin"], "")
        self.assertFalse(state["is_sample_company"])

    def test_new_company_has_exactly_the_gstin_that_was_typed(self) -> None:
        self.post_json(
            "/api/v1/workspace/companies",
            {"company_id": "second", "brand_name": "Second Co", "state_code": "KA", "gstin": REAL_GSTIN},
        )
        self.assertEqual(self.gstins("second"), [REAL_GSTIN])
        self.assertEqual(self.gstins("default"), [])
        self.post_json(
            "/api/v1/workspace/companies",
            {"company_id": "third", "brand_name": "Third Co", "state_code": "MH"},
        )
        self.assertEqual(self.gstins("third"), [])
        self.store.add_company_gstin(
            "third", CompanyGSTINCreateRequest(gstin=OTHER_GSTIN, state_code="MH")
        )
        self.assertEqual(self.gstins("third"), [OTHER_GSTIN])

    def test_first_business_save_registers_only_that_gstin(self) -> None:
        self.save_profile()
        self.assertEqual(self.gstins("default"), [REAL_GSTIN])
        self.assertFalse(self.get_json("/api/v1/founder/inbox")["needs_onboarding"])


class TestSeparateSampleCompany(SafetyCase):
    def test_sample_and_back_leaves_every_row_of_the_real_company_untouched(self) -> None:
        real_id = self.make_real_business()
        before = company_rows(self.db, real_id)
        self.assertEqual(len(before["purchase_bills"]), 3)
        self.assertEqual(len(before["sales_recon_runs"]), 1)
        self.assertGreater(len(before["audit_events"]), 3)

        sample = self.post_json("/api/v1/workspace/seed-sample")
        self.assertNotEqual(sample["active_company_id"], real_id)
        self.assertTrue(sample["is_sample_company"])
        self.assertTrue(sample["seeded"])
        self.assertEqual(sample["total_bills"], 6)
        self.assertEqual(sample["brand_profile"]["brand_gstin"], DEMO_GSTIN)
        self.assertEqual(company_rows(self.db, real_id), before)

        again = self.post_json("/api/v1/workspace/seed-sample")
        self.assertEqual(again["active_company_id"], sample["active_company_id"])
        self.assertEqual(again["total_bills"], 6)
        self.assertEqual(self.sample_company_ids(), [sample["active_company_id"]])
        self.assertEqual(company_rows(self.db, real_id), before)

        back = self.post_json("/api/v1/workspace/leave-sample")
        self.assertEqual(back["active_company_id"], real_id)
        self.assertFalse(back["is_sample_company"])
        self.assert_real_books(back)
        self.assertEqual(company_rows(self.db, real_id), before)
        # Nothing was deleted: the sample company is still there for next time.
        self.assertEqual(
            scalar(self.db, "SELECT COUNT(*) FROM purchase_bills WHERE company_id = ?",
                   (sample["active_company_id"],)),
            6,
        )

    def test_leave_sample_returns_to_the_company_that_was_open_before(self) -> None:
        self.make_real_business()
        self.post_json(
            "/api/v1/workspace/companies",
            {"company_id": "second", "brand_name": "Second Co", "gstin": OTHER_GSTIN},
        )
        self.post_json("/api/v1/workspace/companies/second/activate")
        self.post_json("/api/v1/workspace/seed-sample")
        self.assertEqual(self.post_json("/api/v1/workspace/leave-sample")["active_company_id"], "second")

    def test_leave_sample_without_a_real_business_lands_in_first_run_setup(self) -> None:
        sample = self.post_json("/api/v1/workspace/seed-sample")
        back = self.post_json("/api/v1/workspace/leave-sample")
        self.assertNotEqual(back["active_company_id"], sample["active_company_id"])
        self.assertEqual(back["brand_profile"]["brand_name"], "")
        self.assertEqual(back["total_bills"], 0)
        self.assertTrue(self.get_json("/api/v1/founder/inbox")["needs_onboarding"])
        self.assertEqual(len(self.sample_company_ids()), 1)

    def test_reloading_the_sample_backs_up_anything_typed_into_it(self) -> None:
        sample_id = self.post_json("/api/v1/workspace/seed-sample")["active_company_id"]
        self.store.save_purchase_bill(real_bill(9), booking_date=date(2026, 12, 15))
        refreshed = self.post_json("/api/v1/workspace/seed-sample")
        self.assertEqual(refreshed["total_bills"], 6)
        backups = [b for b in list_auto_backups(self.db) if b.reason == "before_sample_refresh"]
        self.assertEqual(len(backups), 1)
        self.assertEqual(
            scalar(backups[0].path,
                   "SELECT COUNT(*) FROM purchase_bills WHERE company_id = ? AND bill_id = 'REAL-9'",
                   (sample_id,)),
            1,
        )

    def test_real_details_typed_while_sample_is_open_go_to_an_empty_own_company(self) -> None:
        sample_id = self.post_json("/api/v1/workspace/seed-sample")["active_company_id"]
        sample_before = company_rows(self.db, sample_id)
        state = self.save_profile()
        own_id = state["active_company_id"]
        self.assertNotEqual(own_id, sample_id)
        self.assertFalse(state["is_sample_company"])
        self.assertFalse(state["seeded"])
        self.assertEqual(state["total_bills"], 0)
        self.assertEqual(state["sample_entries_count"], 0)
        self.assertIsNone(state["latest_sales_recon"])
        self.assertIsNone(state["latest_gstr2b_recon"])
        self.assertEqual(state["brand_profile"]["brand_gstin"], REAL_GSTIN)
        self.assertEqual(self.gstins(own_id), [REAL_GSTIN])
        self.assertIn("sample", state["notice"].lower())
        self.assertEqual(company_rows(self.db, sample_id), sample_before)
        self.assertEqual(self.store.get_brand_profile(company_id=sample_id).brand_gstin, DEMO_GSTIN)

    def test_a_third_brand_typed_in_the_sample_never_overwrites_an_existing_business(self) -> None:
        real_id = self.make_real_business()
        before = company_rows(self.db, real_id)
        sample_id = self.post_json("/api/v1/workspace/seed-sample")["active_company_id"]
        state = self.save_profile(name="Brand New Brand", gstin=OTHER_GSTIN)
        self.assertNotIn(state["active_company_id"], {real_id, sample_id})
        self.assertEqual(state["total_bills"], 0)
        self.assertEqual(company_rows(self.db, real_id), before)

    def test_typing_your_own_gstin_again_in_the_sample_opens_your_books_unchanged(self) -> None:
        real_id = self.make_real_business()
        before = company_rows(self.db, real_id)
        self.post_json("/api/v1/workspace/seed-sample")
        state = self.save_profile(name="Some Other Spelling")
        self.assertEqual(state["active_company_id"], real_id)
        self.assert_real_books(state)
        self.assertEqual(company_rows(self.db, real_id), before)

    def test_sample_company_keeps_its_demo_identity(self) -> None:
        sample_id = self.post_json("/api/v1/workspace/seed-sample")["active_company_id"]
        with self.assertRaises(ValueError):
            self.store.add_company_gstin(
                sample_id, CompanyGSTINCreateRequest(gstin=REAL_GSTIN, state_code="KA")
            )
        rejected = self.client.post(
            f"/api/v1/workspace/companies/{sample_id}/gstins",
            json={"gstin": REAL_GSTIN, "state_code": "KA"},
        )
        self.assertEqual(rejected.status_code, 422)
        self.assertEqual(self.gstins(sample_id), [DEMO_GSTIN])

    def test_a_real_upload_is_never_blocked_by_a_sample_bill_id(self) -> None:
        sample_id = self.post_json("/api/v1/workspace/seed-sample")["active_company_id"]
        self.post_json("/api/v1/workspace/leave-sample")
        self.save_profile()
        self.store.save_purchase_bill(real_bill(1, bill_id="BILL-01"), booking_date=date(2026, 12, 15))
        real_id = self.store.get_active_company_id()
        self.assertEqual(
            scalar(self.db, "SELECT company_id FROM purchase_bills WHERE bill_id = 'BILL-01'"), real_id
        )
        self.assertEqual(
            scalar(self.db, "SELECT COUNT(*) FROM purchase_bills WHERE company_id = ?", (sample_id,)), 6
        )
        # And loading the sample again must not take the id back from the real company.
        self.post_json("/api/v1/workspace/seed-sample")
        self.assertEqual(
            scalar(self.db, "SELECT company_id FROM purchase_bills WHERE bill_id = 'BILL-01'"), real_id
        )
        self.assertEqual(
            scalar(self.db, "SELECT COUNT(*) FROM purchase_bills WHERE company_id = ?", (sample_id,)), 6
        )

    def test_seeding_refuses_to_write_over_a_real_company(self) -> None:
        from src.db.sample_company import sample_brand_profile

        real_id = self.make_real_business()
        before = company_rows(self.db, real_id)
        summary, recon_date, _ = self.store.get_latest_sales_summary(return_period="122026")
        with self.assertRaises(ValueError):
            self.store.seed_workspace(
                brand_profile=sample_brand_profile(),
                bills=[real_bill(7)],
                sales_summary=summary,
                sales_recon_date=recon_date,
                gstr2b_json="{}",
                company_id=real_id,
            )
        self.assertEqual(company_rows(self.db, real_id), before)


class TestSafeReset(SafetyCase):
    def test_reset_without_confirmation_changes_nothing(self) -> None:
        real_id = self.make_real_business()
        before = company_rows(self.db, real_id)
        for body in (None, {}, {"confirm": False}, {"confirm": "true"}, {"confirm": 1}):
            response = (
                self.client.post("/api/v1/workspace/reset", json=body)
                if body is not None
                else self.client.post("/api/v1/workspace/reset")
            )
            self.assertEqual(response.status_code, 422, f"{body}: {response.text}")
            self.assertIn("Nothing was changed", response.json()["error"])
        self.assertEqual(company_rows(self.db, real_id), before)
        self.assertEqual(list_auto_backups(self.db), [])

    def test_reset_preview_counts_what_will_be_removed(self) -> None:
        self.make_real_business()
        preview = self.get_json("/api/v1/workspace/reset-preview")
        self.assertEqual(preview["company_name"], REAL_NAME)
        self.assertEqual(preview["bills"], 3)
        self.assertEqual(preview["bill_files"], 1)
        self.assertEqual(preview["sales_months"], 1)
        self.assertEqual(preview["chat_messages"], 2)

    def test_reset_backs_up_keeps_identity_and_history_and_restore_brings_it_back(self) -> None:
        real_id = self.make_real_business()
        self.post_json(
            "/api/v1/workspace/companies",
            {"company_id": "second", "brand_name": "Second Co", "gstin": OTHER_GSTIN},
        )
        self.store.save_purchase_bill(
            real_bill(50), booking_date=date(2026, 12, 15), company_id="second"
        )
        other_before = company_rows(self.db, "second")
        before = company_rows(self.db, real_id)

        state = self.post_json("/api/v1/workspace/reset", {"confirm": True})
        self.assertEqual(state["total_bills"], 0)
        self.assertIsNone(state["latest_sales_recon"])
        self.assertEqual(state["brand_profile"]["brand_name"], REAL_NAME)
        self.assertEqual(state["brand_profile"]["brand_gstin"], REAL_GSTIN)
        self.assertEqual(state["brand_profile"]["brand_state"], "KA")
        after = company_rows(self.db, real_id)
        for table in ("companies", "company_gstins", "brand_profile"):
            self.assertEqual(after[table], before[table], table)
        self.assertEqual(after["audit_events"][: len(before["audit_events"])], before["audit_events"])
        self.assertEqual(len(after["audit_events"]), len(before["audit_events"]) + 1)
        self.assertEqual(company_rows(self.db, "second"), other_before)

        listed = self.get_json("/api/v1/workspace/backups")["backups"]
        self.assertEqual([b["reason_code"] for b in listed], ["before_reset"])
        name = listed[0]["name"]
        self.assertEqual(listed[0]["reason"], "Before a reset")
        self.assertGreater(listed[0]["size_bytes"], 0)
        self.assertIn(name, state["audit_events"][-1]["detail"] + state["audit_events"][0]["detail"])
        backup_path = next(b.path for b in list_auto_backups(self.db) if b.name == name)
        self.assertEqual(
            scalar(backup_path, "SELECT COUNT(*) FROM purchase_bills WHERE company_id = ?", (real_id,)),
            3,
        )

        unconfirmed = self.client.post(f"/api/v1/workspace/backups/{name}/restore", json={})
        self.assertEqual(unconfirmed.status_code, 422)
        self.assertEqual(self.get_json("/api/v1/workspace/state")["total_bills"], 0)

        restored = self.post_json(f"/api/v1/workspace/backups/{name}/restore", {"confirm": True})
        self.assert_real_books(restored["workspace"])
        self.assertEqual(company_rows(self.db, real_id)["purchase_bills"], before["purchase_bills"])
        reasons = {b.reason for b in list_auto_backups(self.db)}
        self.assertIn("pre_restore", reasons)

    def test_reset_refuses_to_continue_when_the_backup_cannot_be_written(self) -> None:
        real_id = self.make_real_business()
        before = company_rows(self.db, real_id)
        with mock.patch(
            "src.db.workspace_repo.create_db_snapshot", side_effect=OSError("disk full")
        ):
            response = self.client.post("/api/v1/workspace/reset", json={"confirm": True})
        self.assertEqual(response.status_code, 422, response.text)
        self.assertIn("Nothing was changed", response.json()["error"])
        self.assertEqual(company_rows(self.db, real_id), before)

    def test_restore_by_name_cannot_leave_the_backup_folder_or_load_a_bad_file(self) -> None:
        real_id = self.make_real_business()
        before = company_rows(self.db, real_id)
        backups = self.db.parent / "backups"
        backups.mkdir(exist_ok=True)
        garbage = "books.before_reset_v7_to_v7_20261201T000000Z_abcdef.db"
        (backups / garbage).write_bytes(b"not a database")
        for name in ("..%2Fbooks.db", "%2Fetc%2Fpasswd", "books.db", "..", "nope.db"):
            response = self.client.post(
                f"/api/v1/workspace/backups/{name}/restore", json={"confirm": True}
            )
            self.assertIn(response.status_code, (404, 405), f"{name}: {response.text}")
        bad = self.client.post(
            f"/api/v1/workspace/backups/{garbage}/restore", json={"confirm": True}
        )
        self.assertEqual(bad.status_code, 422, bad.text)
        self.assertEqual(company_rows(self.db, real_id), before)

    def test_old_automatic_backups_are_pruned_but_recent_ones_are_kept(self) -> None:
        folder = self.db.parent / "backups"
        folder.mkdir(exist_ok=True)
        now = datetime.now(timezone.utc)

        def fake(reason: str, days_old: int, index: int) -> Path:
            stamp = now - timedelta(days=days_old, minutes=index)
            path = folder / (
                f"books.{reason}_v7_to_v7_{stamp.strftime('%Y%m%dT%H%M%SZ')}_{index:06x}.db"
            )
            path.write_bytes(b"x")
            os.utime(path, (stamp.timestamp(), stamp.timestamp()))
            return path

        old_resets = [fake("before_reset", 100 + i, i) for i in range(15)]
        recent_restores = [fake("pre_restore", 5, i) for i in range(15)]
        unrelated = folder / "my own copy.db"
        unrelated.write_bytes(b"keep")
        prune_auto_backups(self.db)
        self.assertEqual([p.exists() for p in old_resets], [True] * 10 + [False] * 5)
        self.assertTrue(all(p.exists() for p in recent_restores))
        self.assertTrue(unrelated.exists())


class TestSampleEntriesLeftByOlderVersions(SafetyCase):
    def _mix_sample_rows_into_the_real_company(self) -> str:
        """What the old 'change the GSTIN while the sample is loaded' flow left behind."""
        sample_id = self.post_json("/api/v1/workspace/seed-sample")["active_company_id"]
        self.post_json("/api/v1/workspace/leave-sample")
        self.save_profile()
        own_id = self.store.get_active_company_id()
        conn = sqlite3.connect(str(self.db))
        try:
            for query in (
                "UPDATE purchase_bills SET company_id = ? WHERE company_id = ?",
                "UPDATE sales_recon_runs SET company_id = ? WHERE company_id = ?",
                "UPDATE gstr2b_recon_runs SET company_id = ? WHERE company_id = ?",
                "UPDATE chat_messages SET company_id = ? WHERE company_id = ?",
                "UPDATE audit_events SET company_id = ? WHERE company_id = ?",
            ):
                conn.execute(query, (own_id, sample_id))
            conn.commit()
        finally:
            conn.close()
        self.store.save_purchase_bill(real_bill(1), booking_date=date(2026, 12, 15))
        return own_id

    def test_sample_entries_are_reported_and_removed_without_touching_founder_rows(self) -> None:
        own_id = self._mix_sample_rows_into_the_real_company()
        state = self.get_json("/api/v1/workspace/state")
        self.assertEqual(state["total_bills"], 7)
        self.assertEqual(state["sample_entries_count"], 8)  # 6 bills, 1 sales month, 1 GSTR-2B

        refused = self.client.post("/api/v1/workspace/sample-entries/remove", json={})
        self.assertEqual(refused.status_code, 422)
        self.assertEqual(self.get_json("/api/v1/workspace/state")["total_bills"], 7)

        founder_bill = scalar(
            self.db, "SELECT draft_json FROM purchase_bills WHERE bill_id = 'REAL-1'"
        )
        cleaned = self.post_json("/api/v1/workspace/sample-entries/remove", {"confirm": True})
        self.assertEqual(cleaned["active_company_id"], own_id)
        self.assertEqual(cleaned["total_bills"], 1)
        self.assertEqual(cleaned["sample_entries_count"], 0)
        self.assertIsNone(cleaned["latest_sales_recon"])
        self.assertIsNone(cleaned["latest_gstr2b_recon"])
        self.assertEqual(cleaned["brand_profile"]["brand_gstin"], REAL_GSTIN)
        self.assertEqual(
            scalar(self.db, "SELECT draft_json FROM purchase_bills WHERE bill_id = 'REAL-1'"),
            founder_bill,
        )
        backups = [b for b in list_auto_backups(self.db) if b.reason == "before_remove_sample"]
        self.assertEqual(len(backups), 1)
        self.assertEqual(
            scalar(backups[0].path, "SELECT COUNT(*) FROM purchase_bills WHERE company_id = ?",
                   (own_id,)),
            7,
        )


class TestPasswordBackups(SafetyCase):
    def _download(self, password: str | None) -> bytes:
        response = (
            self.client.post("/api/v1/workspace/backup", json={"password": password})
            if password is not None
            else self.client.post("/api/v1/workspace/backup")
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.content

    def _restore(self, data: bytes, password: str = "") -> Any:
        return self.client.post(
            "/api/v1/workspace/restore",
            files={"file": ("backup.lemonbak", io.BytesIO(data), "application/octet-stream")},
            data={"password": password} if password else {},
        )

    def test_protected_backup_hides_the_books_and_needs_the_right_password(self) -> None:
        real_id = self.make_real_business()
        data = self._download(PASSWORD)
        self.assertTrue(data.startswith(b"LEMONBKP"))
        self.assertNotIn(b"Kaveri", data)
        self.assertNotIn(b"SQLite format 3", data)
        self.assertFalse(zipfile.is_zipfile(io.BytesIO(data)))
        self.post_json("/api/v1/workspace/reset", {"confirm": True})
        empty = company_rows(self.db, real_id)

        missing = self._restore(data)
        self.assertEqual(missing.status_code, 422, missing.text)
        self.assertTrue(missing.json()["needs_password"])
        wrong = self._restore(data, "wrong password")
        self.assertEqual(wrong.status_code, 422, wrong.text)
        self.assertIn("nothing was changed", wrong.json()["error"].lower())
        for position in (12, len(data) // 2, len(data) - 1):
            tampered = bytearray(data)
            tampered[position] ^= 1
            response = self._restore(bytes(tampered), PASSWORD)
            self.assertEqual(response.status_code, 422, f"{position}: {response.text}")
        self.assertEqual(company_rows(self.db, real_id), empty)

        right = self._restore(data, PASSWORD)
        self.assertEqual(right.status_code, 200, right.text)
        self.assert_real_books(right.json()["workspace"])
        # The password is neither stored nor logged anywhere in the books.
        for path in self.db.parent.rglob("*"):
            if path.is_file():
                self.assertNotIn(PASSWORD.encode("utf-8"), path.read_bytes(), str(path))

    def test_backup_without_a_password_still_downloads_and_restores(self) -> None:
        self.make_real_business()
        data = self._download(None)
        self.assertTrue(zipfile.is_zipfile(io.BytesIO(data)))
        self.post_json("/api/v1/workspace/reset", {"confirm": True})
        restored = self._restore(data)
        self.assertEqual(restored.status_code, 200, restored.text)
        self.assert_real_books(restored.json()["workspace"])
        self.assertIn("pre_restore", {b.reason for b in list_auto_backups(self.db)})

    def test_password_is_not_accepted_in_the_address(self) -> None:
        response = self.client.post(f"/api/v1/workspace/backup?password={PASSWORD}")
        self.assertTrue(zipfile.is_zipfile(io.BytesIO(response.content)))


def build_version_6_database(path: Path) -> None:
    """Run the first six migrations only, exactly as an older Lemon would have."""
    conn = sqlite3.connect(str(path), isolation_level=None)
    try:
        for spec in MIGRATIONS[:6]:
            conn.execute("BEGIN IMMEDIATE")
            spec.apply(conn)
            conn.execute(f"PRAGMA user_version = {spec.version}")
            conn.execute("COMMIT")
    finally:
        conn.close()


# Copy statements from a current database into a version 6 one (static SQL only).
_COPY_STATEMENTS: tuple[str, ...] = (
    "DELETE FROM brand_profile",
    "DELETE FROM company_gstins",
    "DELETE FROM companies",
    "DELETE FROM workspace_meta",
    "INSERT INTO companies (company_id, brand_name, gstin, state_code, entity_type, "
    "prior_fy_turnover_inr, fy_start_month, is_active, created_at, updated_at) "
    "SELECT company_id, brand_name, gstin, state_code, entity_type, prior_fy_turnover_inr, "
    "fy_start_month, is_active, created_at, updated_at FROM src.companies",
    "INSERT INTO brand_profile SELECT * FROM src.brand_profile",
    "INSERT INTO company_gstins SELECT * FROM src.company_gstins",
    "INSERT INTO workspace_meta SELECT * FROM src.workspace_meta",
    "INSERT INTO purchase_bills SELECT * FROM src.purchase_bills",
    "INSERT INTO sales_recon_runs SELECT * FROM src.sales_recon_runs",
    "INSERT INTO gstr2b_recon_runs SELECT * FROM src.gstr2b_recon_runs",
    "INSERT INTO chat_messages SELECT * FROM src.chat_messages",
    "INSERT INTO audit_events SELECT * FROM src.audit_events",
)

_DEMO_IDENTITY_STATEMENTS: tuple[str, ...] = (
    "UPDATE companies SET brand_name = 'Lemon Apparel Studio Pvt. Ltd.', "
    "gstin = '27AABCL1234C1Z4' WHERE company_id = 'default'",
    "UPDATE brand_profile SET brand_name = 'Lemon Apparel Studio Pvt. Ltd.', "
    "brand_gstin = '27AABCL1234C1Z4' WHERE brand_id = 'default'",
    "INSERT OR IGNORE INTO company_gstins (gstin_id, company_id, gstin, state_code, label, "
    "is_primary, created_at) VALUES ('gstin_demo', 'default', '27AABCL1234C1Z4', 'MH', "
    "'Primary', 1, '2026-01-01T00:00:00+00:00')",
)

_BOOK_TOTALS = (
    "SELECT company_id, bill_id, total_amount, taxable_value, cgst, sgst, igst, safe_end_state "
    "FROM purchase_bills ORDER BY company_id, bill_id"
)


def rows_of(path: Path, query: str) -> list[tuple[Any, ...]]:
    conn = sqlite3.connect(str(path))
    try:
        return conn.execute(query).fetchall()
    finally:
        conn.close()


class TestUpgradeFromVersion6(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.old = self.tmp / "old.db"
        build_version_6_database(self.old)

    def _copy_from(self, source: Path) -> None:
        conn = sqlite3.connect(str(self.old), isolation_level=None)
        try:
            conn.execute("ATTACH DATABASE ? AS src", (str(source),))
            for statement in _COPY_STATEMENTS:
                conn.execute(statement)
        finally:
            conn.close()

    def _run(self, *statements: str) -> None:
        conn = sqlite3.connect(str(self.old), isolation_level=None)
        try:
            for statement in statements:
                conn.execute(statement)
        finally:
            conn.close()

    def _seeded_source(self) -> Path:
        """A current database whose default company holds the sample books."""
        source = self.tmp / "source.db"
        store = WorkspaceStore(source)
        set_workspace_store(store)
        self.addCleanup(set_workspace_store, None)
        summary_db = self.tmp / "sales.db"
        sales_store = WorkspaceStore(summary_db)
        save_sales(sales_store)
        from src.api.deps import _build_initial_sample_drafts
        from src.db.sample_company import sample_brand_profile
        from src.ingest.gstr2b_json import load_sample_gstr2b_json

        summary, recon_date, _ = sales_store.get_latest_sales_summary(return_period="122026")
        store.seed_workspace(
            brand_profile=sample_brand_profile(),
            bills=_build_initial_sample_drafts(brand_gstin=DEMO_GSTIN),
            sales_summary=summary,
            sales_recon_date=recon_date,
            gstr2b_json=load_sample_gstr2b_json(),
            booking_date=recon_date,
        )
        return source

    def test_old_sample_books_become_the_sample_company_with_the_same_totals(self) -> None:
        self._copy_from(self._seeded_source())
        self.assertEqual(get_schema_version(self.old), 6)
        bills = rows_of(self.old, _BOOK_TOTALS)
        audit = rows_of(self.old, "SELECT * FROM audit_events ORDER BY seq_order")
        self.assertEqual(len(bills), 6)

        store = WorkspaceStore(self.old)
        self.assertEqual(get_schema_version(self.old), LATEST_SCHEMA_VERSION)
        self.assertEqual(rows_of(self.old, _BOOK_TOTALS), bills)
        self.assertEqual(rows_of(self.old, "SELECT * FROM audit_events ORDER BY seq_order"), audit)
        state = store.get_workspace_state()
        self.assertTrue(state.is_sample_company)
        self.assertEqual(state.sample_entries_count, 0)
        assert store.last_migration_snapshot is not None
        self.assertEqual(get_schema_version(store.last_migration_snapshot), 6)

        set_workspace_store(store)
        client = TestClient(app)
        back = client.post("/api/v1/workspace/leave-sample").json()
        self.assertNotEqual(back["active_company_id"], "default")
        self.assertEqual(back["total_bills"], 0)
        self.assertEqual(rows_of(self.old, _BOOK_TOTALS), bills)

    def test_old_real_books_keep_every_row_and_lose_only_the_extra_demo_gstin(self) -> None:
        source = self.tmp / "source.db"
        store = WorkspaceStore(source)
        set_workspace_store(store)
        self.addCleanup(set_workspace_store, None)
        TestClient(app).post(
            "/api/v1/workspace/profile",
            json={"brand_name": REAL_NAME, "brand_gstin": REAL_GSTIN, "brand_state": "KA"},
        )
        for number in (1, 2, 3):
            store.save_purchase_bill(real_bill(number), booking_date=date(2026, 12, 15))
        store.create_company(
            CompanyCreateRequest(company_id="second", brand_name="Second Co", gstin=OTHER_GSTIN)
        )
        self._copy_from(source)
        self._run(
            "INSERT INTO company_gstins (gstin_id, company_id, gstin, state_code, label, "
            "is_primary, created_at) VALUES ('gstin_demo', 'default', '27AABCL1234C1Z4', 'MH', "
            "'Primary', 0, '2026-01-01T00:00:00+00:00')"
        )
        bills = rows_of(self.old, _BOOK_TOTALS)
        second_before = rows_of(
            self.old, "SELECT * FROM company_gstins WHERE company_id = 'second'"
        )
        upgraded = WorkspaceStore(self.old)
        self.assertEqual(rows_of(self.old, _BOOK_TOTALS), bills)
        self.assertEqual([g.gstin for g in upgraded.list_company_gstins("default")], [REAL_GSTIN])
        self.assertEqual(
            rows_of(self.old, "SELECT * FROM company_gstins WHERE company_id = 'second'"),
            second_before,
        )
        state = upgraded.get_workspace_state()
        self.assertFalse(state.is_sample_company)
        self.assertEqual(state.sample_entries_count, 0)

    def test_mixed_books_are_flagged_for_cleanup_instead_of_guessed(self) -> None:
        self._copy_from(self._seeded_source())
        self._run(
            "UPDATE companies SET brand_name = 'Kaveri Threads Pvt. Ltd.', "
            "gstin = '29AAGCB1234D1Z3', state_code = 'KA' WHERE company_id = 'default'",
            "UPDATE brand_profile SET brand_name = 'Kaveri Threads Pvt. Ltd.', "
            "brand_gstin = '29AAGCB1234D1Z3' WHERE brand_id = 'default'",
            "UPDATE company_gstins SET gstin = '29AAGCB1234D1Z3' WHERE company_id = 'default'",
            "UPDATE workspace_meta SET meta_value = '0' WHERE meta_key = 'sample_mode'",
        )
        bills = rows_of(self.old, _BOOK_TOTALS)
        upgraded = WorkspaceStore(self.old)
        self.assertEqual(rows_of(self.old, _BOOK_TOTALS), bills)
        state = upgraded.get_workspace_state()
        self.assertFalse(state.is_sample_company)
        self.assertEqual(state.sample_entries_count, 8)

    def test_untouched_old_install_starts_empty(self) -> None:
        self._run(*_DEMO_IDENTITY_STATEMENTS)
        store = WorkspaceStore(self.old)
        profile = store.get_brand_profile()
        self.assertEqual((profile.brand_name, profile.brand_gstin), ("", ""))
        self.assertEqual(store.list_company_gstins("default"), [])

    def test_old_books_under_the_demo_name_are_left_alone(self) -> None:
        """Books exist and nothing says they are sample rows, so nothing is guessed."""
        source = self.tmp / "source.db"
        WorkspaceStore(source).save_purchase_bill(real_bill(1), booking_date=date(2026, 12, 15))
        self._copy_from(source)
        self._run(*_DEMO_IDENTITY_STATEMENTS)
        store = WorkspaceStore(self.old)
        self.assertEqual(store.get_brand_profile().brand_gstin, DEMO_GSTIN)
        self.assertFalse(store.get_workspace_state().is_sample_company)
        self.assertEqual(store.get_workspace_state().total_bills, 1)


if __name__ == "__main__":
    unittest.main()
