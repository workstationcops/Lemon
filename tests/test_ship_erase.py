"""Erase everything: a new company starts with nothing of the old one, and the old one can come back."""

from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

from src import secrets as secret_store
from src.api.main import app, set_workspace_store
from src.db.auto_backups import list_auto_backups
from src.db.store import WorkspaceStore
from tests.test_ship_safety import (
    OTHER_GSTIN,
    REAL_GSTIN,
    REAL_NAME,
    real_bill,
    save_sales,
    scalar,
)

NEW_NAME = "Fresh Start LLP"


def every_row(db_path: Path) -> dict[str, list[tuple[object, ...]]]:
    conn = sqlite3.connect(str(db_path))
    try:
        tables = [
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
            )
        ]
        return {t: conn.execute(f'SELECT * FROM "{t}"').fetchall() for t in tables}  # noqa: S608
    finally:
        conn.close()


class TestEraseEverything(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        env = mock.patch.dict(
            os.environ, {"LEMON_CONFIG_PATH": str(self.folder / "config.json")}
        )
        env.start()
        self.addCleanup(env.stop)
        self.db = self.folder / "books.db"
        self.store = WorkspaceStore(self.db)
        set_workspace_store(self.store)
        self.addCleanup(set_workspace_store, None)
        self.client = TestClient(app)
        token = self.client.get("/api/v1/security/csrf").json()["csrf_token"]
        self.client.headers.update({"X-Lemon-CSRF": token})

    def make_old_business(self) -> None:
        self.post("/api/v1/workspace/profile", self.profile(REAL_NAME, REAL_GSTIN, "KA"))
        self.store.save_purchase_bill(real_bill(1), booking_date=date(2026, 12, 15))
        save_sales(self.store)
        self.store.append_chat_exchange("How much GST?", "Nothing yet.")
        self.post(
            "/api/v1/workspace/companies",
            {"company_id": "second", "brand_name": "Second Co", "gstin": OTHER_GSTIN},
        )
        self.post("/api/v1/workspace/seed-sample", {})
        secret_store.set_config_value("SHOPIFY_SHOP_DOMAIN", "old-shop.myshopify.com")
        secret_store.set_config_value("SHIPROCKET_EMAIL", "old@example.com")
        secret_store.set_config_value("LEMON_AI_ENABLED", "1")

    def profile(self, name: str, gstin: str, state: str) -> dict[str, str]:
        return {
            "brand_name": name,
            "brand_gstin": gstin,
            "brand_state": state,
            "entity_type": "llp",
            "prior_fy_turnover_inr": "1200000.00",
        }

    def post(self, path: str, body: object) -> dict:
        response = self.client.post(path, json=body)
        self.assertEqual(response.status_code, 200, f"{path}: {response.text}")
        return response.json()

    def test_needs_a_clear_yes(self) -> None:
        self.make_old_business()
        before = every_row(self.db)
        for body in (None, {}, {"confirm": False}, {"confirm": "true"}):
            response = (
                self.client.post("/api/v1/workspace/erase", json=body)
                if body is not None
                else self.client.post("/api/v1/workspace/erase")
            )
            self.assertEqual(response.status_code, 422, f"{body}: {response.text}")
        self.assertEqual(every_row(self.db), before)
        self.assertIn("Shopify", self.client.get("/api/v1/workspace/erase-preview").json()["logins"])

    def test_preview_names_what_will_go(self) -> None:
        self.make_old_business()
        preview = self.client.get("/api/v1/workspace/erase-preview").json()
        self.assertEqual(preview["company_names"], [REAL_NAME, "Second Co"])
        # The sample brand is loaded too, and none of its entries are counted.
        self.assertEqual(preview["bills"], 1)
        self.assertEqual(preview["sales_months"], 1)
        self.assertEqual(preview["logins"], ["Shopify", "Shiprocket"])

    def test_leaves_the_books_exactly_like_a_new_install(self) -> None:
        self.make_old_business()
        result = self.post("/api/v1/workspace/erase", {"confirm": True})
        self.assertEqual(result["still_connected"], [])

        WorkspaceStore(self.folder / "new.db")
        new, erased = every_row(self.folder / "new.db"), every_row(self.db)
        self.assertEqual(set(new), set(erased))
        for table in new:
            if table == "schema_migrations":
                continue
            if table == "audit_events":
                self.assertEqual(len(erased[table]), 1)
                continue
            # Timestamps differ; everything else must be what a new install has.
            strip = lambda rows: [
                tuple(v for v in row if not (isinstance(v, str) and v[:2] == "20" and "T" in v))
                for row in rows
            ]
            self.assertEqual(strip(erased[table]), strip(new[table]), table)

        self.assertTrue(self.client.get("/api/v1/founder/inbox").json()["needs_onboarding"])
        self.assertEqual(secret_store.get_setting("SHOPIFY_SHOP_DOMAIN", ""), "")
        self.assertEqual(secret_store.get_setting("SHIPROCKET_EMAIL", ""), "")
        self.assertEqual(secret_store.get_setting("LEMON_AI_ENABLED", ""), "1")

    def test_a_new_company_can_be_set_up_and_sees_none_of_the_old(self) -> None:
        self.make_old_business()
        self.post("/api/v1/workspace/erase", {"confirm": True})
        state = self.post("/api/v1/workspace/profile", self.profile(NEW_NAME, OTHER_GSTIN, "MH"))
        self.assertEqual(state["brand_profile"]["brand_name"], NEW_NAME)
        self.assertEqual(state["brand_profile"]["brand_gstin"], OTHER_GSTIN)
        self.assertEqual(state["total_bills"], 0)
        self.assertIsNone(state["latest_sales_recon"])
        self.assertIsNone(state["latest_gstr2b_recon"])
        self.assertEqual(state["chat_messages"], [])
        self.assertEqual(state["available_return_periods"], [])

    def test_the_safety_copy_brings_the_old_company_back(self) -> None:
        self.make_old_business()
        name = self.post("/api/v1/workspace/erase", {"confirm": True})["backup_name"]
        listed = self.client.get("/api/v1/workspace/backups").json()["backups"]
        self.assertEqual(listed[0]["name"], name)
        self.assertEqual(listed[0]["reason"], "Before erasing everything")
        self.post(f"/api/v1/workspace/backups/{name}/restore", {"confirm": True})
        self.assertEqual(
            scalar(self.db, "SELECT COUNT(*) FROM companies WHERE brand_name = ?", (REAL_NAME,)), 1
        )
        self.assertGreaterEqual(scalar(self.db, "SELECT COUNT(*) FROM purchase_bills"), 1)

    def test_a_login_that_will_not_delete_is_reported_not_hidden(self) -> None:
        self.make_old_business()
        with mock.patch(
            "src.api.routers.workspace.forget_business_logins", side_effect=OSError("read only")
        ):
            result = self.post("/api/v1/workspace/erase", {"confirm": True})
        self.assertEqual(result["status"], "erased")
        self.assertEqual(result["still_connected"], ["Shopify", "Shiprocket"])

    def test_erases_nothing_if_the_safety_copy_cannot_be_saved(self) -> None:
        self.make_old_business()
        before = every_row(self.db)
        with mock.patch("src.db.workspace_repo.create_db_snapshot", side_effect=OSError("disk full")):
            response = self.client.post("/api/v1/workspace/erase", json={"confirm": True})
        self.assertEqual(response.status_code, 422, response.text)
        self.assertIn("Nothing was changed", response.json()["error"])
        self.assertEqual(every_row(self.db), before)
        self.assertEqual(list_auto_backups(self.db), [])
        self.assertEqual(
            secret_store.get_setting("SHOPIFY_SHOP_DOMAIN", ""), "old-shop.myshopify.com"
        )


if __name__ == "__main__":
    unittest.main()
