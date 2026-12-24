"""Unit & API tests for Batch Vendor Reminders, 5-Day Local Deadline Nudges & v9->v10 Migration."""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from datetime import date
from decimal import Decimal
from pathlib import Path

from fastapi.testclient import TestClient

from checks.fixed_day import today_is
from src.api.deps import set_workspace_store
from src.api.main import app
from src.db.migrations import LATEST_SCHEMA_VERSION, MIGRATIONS, get_schema_version
from src.db.store import WorkspaceStore
from src.engine.gst import compute_gstin_checksum_char
from src.schema import BrandProfileUpdateRequest, PurchaseBillDraft


def _gstin(state: str, pan: str, entity: str = "1") -> str:
    prefix = f"{state}{pan}{entity}Z"
    return prefix + compute_gstin_checksum_char(prefix)


BRAND_GSTIN = "27AABCL1234C1Z4"
SUPPLIER_A_GSTIN = _gstin("27", "AABCA1111A", "1")
SUPPLIER_B_GSTIN = _gstin("29", "AABCB2222B", "1")


def _csrf_headers(client: TestClient) -> dict[str, str]:
    resp = client.get("/api/v1/health")
    token = resp.cookies.get("lemon_csrf", "")
    return {"X-Lemon-CSRF": token} if token else {}


class RemindersAndDeadlineNudgesTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.store = WorkspaceStore(self.tmp_path / "reminders.db")
        self.store.update_brand_profile(
            BrandProfileUpdateRequest(
                brand_name="Kaya Glow D2C",
                brand_state="MH",
                brand_gstin=BRAND_GSTIN,
                prior_fy_turnover_inr=Decimal("30000000.00"),
            )
        )
        set_workspace_store(self.store)
        self.client = TestClient(app)
        self.headers = _csrf_headers(self.client)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _seed_missing_gstr2b_bills(self) -> None:
        bills = [
            PurchaseBillDraft(
                vendor_name="Apex Packaging Pvt Ltd",
                vendor_gstin=SUPPLIER_A_GSTIN,
                invoice_no="APX-101",
                invoice_date=date(2026, 12, 4),
                place_of_supply="27",
                taxable_value=Decimal("10000.00"),
                cgst=Decimal("900.00"),
                sgst=Decimal("900.00"),
                igst=Decimal("0.00"),
                total_amount=Decimal("11800.00"),
                buyer_gstin_on_bill=True,
                founder_approved=True,
            ),
            PurchaseBillDraft(
                vendor_name="Apex Packaging Pvt Ltd",
                vendor_gstin=SUPPLIER_A_GSTIN,
                invoice_no="APX-102",
                invoice_date=date(2026, 12, 9),
                place_of_supply="27",
                taxable_value=Decimal("5000.00"),
                cgst=Decimal("450.00"),
                sgst=Decimal("450.00"),
                igst=Decimal("0.00"),
                total_amount=Decimal("5900.00"),
                buyer_gstin_on_bill=True,
                founder_approved=True,
            ),
            PurchaseBillDraft(
                vendor_name="Bright Print Media",
                vendor_gstin=SUPPLIER_B_GSTIN,
                invoice_no="BPM-201",
                invoice_date=date(2026, 12, 11),
                place_of_supply="27",
                taxable_value=Decimal("8000.00"),
                cgst=Decimal("0.00"),
                sgst=Decimal("0.00"),
                igst=Decimal("1440.00"),
                total_amount=Decimal("9440.00"),
                buyer_gstin_on_bill=True,
                founder_approved=True,
            ),
        ]
        for b in bills:
            self.store.save_purchase_bill(b)

        # Empty GSTR-2B for 122026 saved to workspace -> all 3 bills are missing_in_gstr2b
        g2b_resp = self.client.post(
            "/api/v1/workspace/gstr2b/save",
            json={
                "brand_gstin": BRAND_GSTIN,
                "brand_state": "MH",
                "gstr2b_json": json.dumps(
                    {
                        "data": {
                            "rtnprd": "122026",
                            "gstin": BRAND_GSTIN,
                            "docdata": {"b2b": []},
                        }
                    }
                ),
            },
            headers=self.headers,
        )
        self.assertIn(g2b_resp.status_code, (200, 422), g2b_resp.text)

    def test_01_batch_vendor_reminders_grouping_tracking_and_followup(self) -> None:
        self._seed_missing_gstr2b_bills()

        with today_is(date(2027, 1, 15)):
            r1 = self.client.get("/api/v1/workspace/reminders/vendors")
            self.assertEqual(r1.status_code, 200, r1.text)
            body = r1.json()
            # 3 invoices grouped into 2 suppliers (Apex has 2 invoices = Rs 2700 stuck)
            self.assertEqual(body["total_suppliers"], 2)
            self.assertEqual(body["total_invoices"], 3)
            self.assertEqual(body["not_nudged_count"], 2)
            self.assertEqual(Decimal(body["total_stuck_itc_inr"]), Decimal("4140.00"))
            self.assertTrue(body["combined_batch_copy_text"])

            apex = next(s for s in body["suppliers"] if s["vendor_gstin"] == SUPPLIER_A_GSTIN)
            self.assertEqual(apex["invoice_count"], 2)
            self.assertIn("wa.me", apex["wa_me_url"])
            self.assertIn("mailto:", apex["mailto_url"])

            # Mark Apex nudged via WhatsApp on Jan 15
            log_resp = self.client.post(
                "/api/v1/workspace/reminders/vendors/log",
                json={
                    "items": [
                        {
                            "return_period": "122026",
                            "vendor_gstin": SUPPLIER_A_GSTIN,
                            "vendor_name": "Apex Packaging Pvt Ltd",
                            "invoice_no": "APX-101",
                            "channel": "whatsapp",
                            "stuck_itc": "1800.00",
                        },
                        {
                            "return_period": "122026",
                            "vendor_gstin": SUPPLIER_A_GSTIN,
                            "vendor_name": "Apex Packaging Pvt Ltd",
                            "invoice_no": "APX-102",
                            "channel": "whatsapp",
                            "stuck_itc": "900.00",
                        },
                    ]
                },
                headers=self.headers,
            )
            self.assertEqual(log_resp.status_code, 200, log_resp.text)
            after_log = log_resp.json()["reminders"]
            self.assertEqual(after_log["already_nudged_count"], 1)
            self.assertEqual(after_log["not_nudged_count"], 1)

            # Founder inbox also surfaces nudge_status & lowers urgency for already-nudged supplier
            inbox_resp = self.client.get("/api/v1/founder/inbox")
            self.assertEqual(inbox_resp.status_code, 200)
            wa_cards = [
                it for it in inbox_resp.json()["items"] if it["action_kind"] == "copy_whatsapp"
            ]
            apex_cards = [c for c in wa_cards if c["action_payload"].get("vendor_gstin") == SUPPLIER_A_GSTIN]
            self.assertTrue(apex_cards)
            self.assertEqual(apex_cards[0]["action_payload"]["nudge_status"], "nudged")
            self.assertEqual(apex_cards[0]["urgency"], "normal")

        # 4 days later (Jan 19) -> Apex transitions from nudged -> needs_followup!
        r_later = self.client.get(
            "/api/v1/workspace/reminders/vendors",
            params={"as_of": "2027-01-19"},
        )
        self.assertEqual(r_later.status_code, 200)
        self.assertEqual(r_later.json()["followup_due_count"], 1)

    def test_02_proactive_five_day_deadline_nudges_and_snooze_dismiss(self) -> None:
        # 1. Jan 2 -> 5 days before Jan 7 (TDS 7th)
        r_tds = self.client.get(
            "/api/v1/workspace/reminders/deadlines",
            params={"as_of": "2027-01-02"},
        )
        self.assertEqual(r_tds.status_code, 200, r_tds.text)
        kinds_jan2 = {n["kind"] for n in r_tds.json()["active_nudges"]}
        self.assertEqual(kinds_jan2, {"tds_7th"})

        # 2. Jan 6 -> 1 day before TDS 7th AND 5 days before GSTR-1 11th
        r_both = self.client.get(
            "/api/v1/workspace/reminders/deadlines",
            params={"as_of": "2027-01-06"},
        )
        kinds_jan6 = {n["kind"] for n in r_both.json()["active_nudges"]}
        self.assertEqual(kinds_jan6, {"tds_7th", "gstr1_11th"})

        # 3. Jan 10 -> 1 day before GSTR-1 11th AND 4 days before GSTR-2B 14th
        r_g2b = self.client.get(
            "/api/v1/workspace/reminders/deadlines",
            params={"as_of": "2027-01-10"},
        )
        kinds_jan10 = {n["kind"] for n in r_g2b.json()["active_nudges"]}
        self.assertEqual(kinds_jan10, {"gstr1_11th", "gstr2b_14th"})

        # 4. Jan 15 -> 5 days before GSTR-3B 20th
        r_g3b = self.client.get(
            "/api/v1/workspace/reminders/deadlines",
            params={"as_of": "2027-01-15"},
        )
        kinds_jan15 = {n["kind"] for n in r_g3b.json()["active_nudges"]}
        self.assertEqual(kinds_jan15, {"gstr3b_20th"})

        # 5. Jan 25 -> outside all 5-day windows -> quiet (0 active nudges)
        r_quiet = self.client.get(
            "/api/v1/workspace/reminders/deadlines",
            params={"as_of": "2027-01-25"},
        )
        self.assertEqual(r_quiet.json()["active_count"], 0)

        # 6. April 26 -> March TDS special Rule 30 April 30 deadline (4 days away!)
        r_mar_tds = self.client.get(
            "/api/v1/workspace/reminders/deadlines",
            params={"as_of": "2027-04-26"},
        )
        mar_nudges = r_mar_tds.json()["active_nudges"]
        self.assertEqual(len(mar_nudges), 1)
        self.assertEqual(mar_nudges[0]["kind"], "tds_7th")
        self.assertEqual(mar_nudges[0]["due_date"], "2027-04-30")

        # 7. Snooze 1 day hides nudge today (Jan 15) and brings it back tomorrow (Jan 16)
        nudge_key = r_g3b.json()["active_nudges"][0]["nudge_key"]
        sn = self.client.post(
            f"/api/v1/workspace/reminders/deadlines/{nudge_key}/dismiss",
            json={"mode": "snooze_1d", "as_of_date": "2027-01-15"},
            headers=self.headers,
        )
        self.assertEqual(sn.status_code, 200, sn.text)
        self.assertEqual(
            self.client.get(
                "/api/v1/workspace/reminders/deadlines", params={"as_of": "2027-01-15"}
            ).json()["active_count"],
            0,
        )
        self.assertEqual(
            self.client.get(
                "/api/v1/workspace/reminders/deadlines", params={"as_of": "2027-01-16"}
            ).json()["active_count"],
            1,
        )

        # 8. Done for month hides it through due date
        dn = self.client.post(
            f"/api/v1/workspace/reminders/deadlines/{nudge_key}/dismiss",
            json={"mode": "done_for_month", "as_of_date": "2027-01-16"},
            headers=self.headers,
        )
        self.assertEqual(dn.status_code, 200)
        self.assertEqual(
            self.client.get(
                "/api/v1/workspace/reminders/deadlines", params={"as_of": "2027-01-20"}
            ).json()["active_count"],
            0,
        )

    def test_03_migration_v9_to_v10_creates_productivity_tables(self) -> None:
        db = self.tmp_path / "v9_upgrade.db"
        conn = sqlite3.connect(str(db))
        try:
            conn.execute(
                "CREATE TABLE schema_migrations ("
                "version INTEGER PRIMARY KEY, name TEXT NOT NULL, "
                "applied_at TEXT NOT NULL, pre_migration_snapshot TEXT NOT NULL DEFAULT '')"
            )
            for spec in MIGRATIONS:
                if spec.version > 9:
                    continue
                conn.execute("BEGIN")
                spec.apply(conn)
                conn.execute(
                    "INSERT INTO schema_migrations (version, name, applied_at, pre_migration_snapshot) "
                    "VALUES (?, ?, '2026-12-01T00:00:00+00:00', '')",
                    (spec.version, spec.name),
                )
                conn.execute("COMMIT")
            conn.execute("PRAGMA user_version = 9")
        finally:
            conn.close()
        self.assertEqual(get_schema_version(db), 9)

        upgraded = WorkspaceStore(db)
        self.assertEqual(upgraded.schema_version, LATEST_SCHEMA_VERSION)
        self.assertEqual(LATEST_SCHEMA_VERSION, 10)
        conn = sqlite3.connect(str(db))
        try:
            tables = {
                str(r[0])
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(integrity, "ok")
        for expected in (
            "sales_invoice_mappings",
            "vendor_memory",
            "vendor_nudge_log",
            "deadline_nudge_dismissals",
        ):
            self.assertIn(expected, tables)


if __name__ == "__main__":
    unittest.main()
