"""Sprint B3 tests: frontend reliability, dynamic filing periods, switcher & backup/restore."""

from __future__ import annotations

import hashlib
import io
import json
import re
import sqlite3
import tempfile
import unittest
import zipfile
from datetime import date
from pathlib import Path

from fastapi.testclient import TestClient

from checks.fixed_day import hold_december_2026
from src.api.main import app, set_workspace_store
from src.db.store import WorkspaceStore
from src.schema import (
    BrowserPortalType,
    BrowserSessionStartRequest,
    CAPackExportRequest,
    CAPackFormat,
    ComplianceProfileRequest,
    Dir3KycRequest,
    EInvoicePreFlightRequest,
    EntityType,
    GSPFilingPrepareRequest,
    IMSRecomputeRequest,
    ISDGstr6Request,
    MarketplaceCSVImportRequest,
    MultiChannelReconRequest,
    ROCComplianceRequest,
    SalesChannel,
    TDSCheckRequest,
    default_return_period,
    default_today_ist,
)

ROOT = Path(__file__).resolve().parents[1]
FRONTEND_SRC = ROOT / "frontend" / "src"


def _function_body(source: str, start_marker: str) -> str:
    start = source.index(start_marker)
    rest = source[start + len(start_marker) :]
    next_export = re.search(r"\nexport (?:async )?function ", rest)
    return source[start : start + len(start_marker) + (next_export.start() if next_export else len(rest))]


setUpModule = hold_december_2026


class TestB3DynamicDatesAndSchemaDefaults(unittest.TestCase):
    def test_dynamic_ist_date_and_return_period_defaults(self) -> None:
        today = default_today_ist()
        self.assertIsInstance(today, date)
        self.assertEqual(default_return_period(), f"{today.month:02d}{today.year:04d}")
        self.assertEqual(default_return_period(date(2027, 1, 15)), "012027")

        tds = TDSCheckRequest(entity_type=EntityType.PRIVATE_LIMITED)
        self.assertEqual(tds.invoice_date, today)

        ca_pack = CAPackExportRequest(export_format=CAPackFormat.TALLY_XML)
        self.assertEqual(ca_pack.return_period, default_return_period())

        ims = IMSRecomputeRequest(
            recipient_gstin="27AABCL1234C1Z4",
            return_period="122026",
        )
        self.assertEqual(ims.as_of_date, today)

        gsp = GSPFilingPrepareRequest()
        self.assertEqual(gsp.return_period, default_return_period())
        self.assertEqual(gsp.as_of_date, today)

        profile = ComplianceProfileRequest()
        self.assertEqual(profile.as_of_date, today)

        multi = MultiChannelReconRequest()
        self.assertEqual(multi.return_period, default_return_period())
        self.assertEqual(multi.recon_date, today)

        isd = ISDGstr6Request()
        self.assertEqual(isd.return_period, default_return_period())
        self.assertEqual(isd.as_of_date, today)

        einvoice = EInvoicePreFlightRequest(buyer_name="Buyer", doc_no="INV-1")
        self.assertEqual(einvoice.doc_date, today)
        self.assertEqual(einvoice.as_of_date, today)

        marketplace = MarketplaceCSVImportRequest(
            channel=SalesChannel.AMAZON_IN,
            tax_report_csv="a,b\n1,2",
        )
        self.assertIsNone(marketplace.return_period)
        self.assertEqual(marketplace.recon_date, today)

        roc = ROCComplianceRequest()
        self.assertEqual(roc.as_of_date, today)

        dir3 = Dir3KycRequest()
        self.assertEqual(dir3.as_of_date, today)

        browser = BrowserSessionStartRequest(
            portal_type=BrowserPortalType.GST_GSTR2B_DOWNLOAD,
            brand_name="Test Brand",
        )
        self.assertEqual(browser.return_period, default_return_period())

    def test_frontend_source_has_zero_hardcoded_sample_period_or_dates(self) -> None:
        ts_files = [
            *FRONTEND_SRC.rglob("*.ts"),
            *FRONTEND_SRC.rglob("*.tsx"),
        ]
        self.assertTrue(ts_files)
        for path in ts_files:
            source = path.read_text(encoding="utf-8")
            rel = path.relative_to(ROOT).as_posix()
            self.assertNotIn("122026", source, rel)
            self.assertNotIn("2026-12-14", source, rel)
            self.assertNotIn("2026-12-15", source, rel)

        schema_source = (ROOT / "src" / "schema.py").read_text(encoding="utf-8")
        self.assertNotIn("122026", schema_source)
        self.assertNotIn("date(2026, 12, 14)", schema_source)
        self.assertNotIn("date(2026, 12, 15)", schema_source)


class TestB3BackendSwitcherAndBackup(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = WorkspaceStore(Path(self._tmp.name) / "lemon_b3_test.db")
        set_workspace_store(self.store)
        self.client = TestClient(app)
        token_resp = self.client.get("/api/v1/security/csrf")
        self.assertEqual(token_resp.status_code, 200)
        self.headers = {"X-Lemon-CSRF": token_resp.json()["csrf_token"]}

    def tearDown(self) -> None:
        set_workspace_store(None)
        self._tmp.cleanup()

    def test_multicompany_multigstin_switcher_inbox_and_period_scoping(self) -> None:
        r_create = self.client.post(
            "/api/v1/workspace/companies",
            headers=self.headers,
            json={
                "company_id": "co-hr",
                "brand_name": "Haryana Threads LLP",
                "state_code": "MH",
                "gstin": "27AABCL1234C1Z4",
                "entity_type": "llp",
                "prior_fy_turnover_inr": "5000000.00",
            },
        )
        self.assertEqual(r_create.status_code, 200, r_create.text)
        self.assertEqual(r_create.json()["company"]["company_id"], "co-hr")

        r_activate = self.client.post(
            "/api/v1/workspace/companies/co-hr/activate",
            headers=self.headers,
        )
        self.assertEqual(r_activate.status_code, 200, r_activate.text)
        self.assertEqual(r_activate.json()["active_company_id"], "co-hr")

        r_inbox = self.client.get("/api/v1/founder/inbox")
        self.assertEqual(r_inbox.status_code, 200, r_inbox.text)
        inbox_body = r_inbox.json()
        self.assertIs(inbox_body["needs_onboarding"], False)
        self.assertEqual(inbox_body["brand_profile"]["brand_name"], "Haryana Threads LLP")

        r_inbox_company = self.client.get(
            "/api/v1/founder/inbox", params={"company_id": "co-hr"}
        )
        self.assertEqual(r_inbox_company.status_code, 200, r_inbox_company.text)
        self.assertIs(r_inbox_company.json()["needs_onboarding"], False)

        r_add_gstin = self.client.post(
            "/api/v1/workspace/companies/co-hr/gstins",
            headers=self.headers,
            json={
                "gstin": "06AABCG1234R1ZI",
                "state_code": "HR",
                "label": "Gurgaon Warehouse",
                "is_primary": False,
            },
        )
        self.assertEqual(r_add_gstin.status_code, 200, r_add_gstin.text)
        added = r_add_gstin.json()["gstin"]
        self.assertEqual(added["state_code"], "HR")
        self.assertIs(added["is_primary"], False)
        gstin_id = added["gstin_id"]

        r_before = self.client.get("/api/v1/workspace/companies")
        self.assertEqual(r_before.status_code, 200, r_before.text)
        before_body = r_before.json()
        self.assertEqual(before_body["active_company_id"], "co-hr")
        self.assertEqual(len(before_body["companies"]), 2)
        before_gstins = before_body["gstins_by_company"]["co-hr"]
        self.assertEqual(len(before_gstins), 2)
        before_primary = [g for g in before_gstins if g["is_primary"]]
        self.assertEqual(len(before_primary), 1)
        self.assertEqual(before_primary[0]["gstin"], "27AABCL1234C1Z4")

        r_switch_gstin = self.client.post(
            f"/api/v1/workspace/companies/co-hr/gstins/{gstin_id}/activate",
            headers=self.headers,
        )
        self.assertEqual(r_switch_gstin.status_code, 200, r_switch_gstin.text)
        switch_body = r_switch_gstin.json()
        self.assertEqual(switch_body["status"], "activated")
        self.assertIs(switch_body["gstin"]["is_primary"], True)
        self.assertEqual(switch_body["gstin"]["gstin"], "06AABCG1234R1ZI")
        self.assertEqual(
            switch_body["workspace"]["brand_profile"]["brand_gstin"],
            "06AABCG1234R1ZI",
        )
        self.assertEqual(switch_body["workspace"]["brand_profile"]["brand_state"], "HR")

        r_state = self.client.get("/api/v1/workspace/state")
        self.assertEqual(r_state.status_code, 200, r_state.text)
        state_profile = r_state.json()["brand_profile"]
        self.assertEqual(state_profile["brand_gstin"], "06AABCG1234R1ZI")
        self.assertEqual(state_profile["brand_state"], "HR")

        r_after = self.client.get("/api/v1/workspace/companies")
        self.assertEqual(r_after.status_code, 200, r_after.text)
        after_body = r_after.json()
        self.assertEqual(after_body["active_company_id"], "co-hr")
        co_hr = next(
            c for c in after_body["companies"] if c["company_id"] == "co-hr"
        )
        self.assertEqual(co_hr["gstin"], "06AABCG1234R1ZI")
        self.assertEqual(co_hr["state_code"], "HR")
        self.assertIs(co_hr["is_active"], True)
        after_gstins = after_body["gstins_by_company"]["co-hr"]
        primary = [g for g in after_gstins if g["is_primary"]]
        self.assertEqual(len(primary), 1)
        self.assertEqual(primary[0]["gstin"], "06AABCG1234R1ZI")
        old_primary = next(
            g for g in after_gstins if g["gstin"] == "27AABCL1234C1Z4"
        )
        self.assertIs(old_primary["is_primary"], False)

        r_missing = self.client.post(
            "/api/v1/workspace/companies/co-hr/gstins/gstin-does-not-exist/activate",
            headers=self.headers,
        )
        self.assertEqual(r_missing.status_code, 404, r_missing.text)

        r_period_ok = self.client.get(
            "/api/v1/founder/inbox", params={"return_period": "122026"}
        )
        self.assertEqual(r_period_ok.status_code, 200, r_period_ok.text)
        r_period_bad = self.client.get(
            "/api/v1/founder/inbox", params={"return_period": "bad"}
        )
        self.assertEqual(r_period_bad.status_code, 422, r_period_bad.text)

    def test_gstin_add_preserves_original_and_switch_reverifies_bills(self) -> None:
        # Company starts without GSTIN so update profile writes companies.gstin
        # without a company_gstins row (the legacy gap this fix closes).
        r_create = self.client.post(
            "/api/v1/workspace/companies",
            headers=self.headers,
            json={
                "company_id": "co-legacy",
                "brand_name": "Legacy Threads Co",
                "state_code": "MH",
                "entity_type": "proprietorship",
                "prior_fy_turnover_inr": "5000000.00",
            },
        )
        self.assertEqual(r_create.status_code, 200, r_create.text)
        r_activate_company = self.client.post(
            "/api/v1/workspace/companies/co-legacy/activate",
            headers=self.headers,
        )
        self.assertEqual(r_activate_company.status_code, 200, r_activate_company.text)

        r_profile = self.client.post(
            "/api/v1/workspace/profile",
            headers=self.headers,
            json={
                "brand_name": "Legacy Threads Co",
                "brand_state": "MH",
                "brand_gstin": "27AABCL1234C1Z4",
                "entity_type": "proprietorship",
                "prior_fy_turnover_inr": "5000000.00",
            },
        )
        self.assertEqual(r_profile.status_code, 200, r_profile.text)
        # Simulate a legacy database row where companies.gstin holds the
        # original GSTIN but company_gstins has no matching row yet.
        legacy_conn = sqlite3.connect(str(self.store.db_path))
        try:
            legacy_conn.execute(
                "DELETE FROM company_gstins WHERE company_id = ?", ("co-legacy",)
            )
            legacy_conn.commit()
        finally:
            legacy_conn.close()
        r_before_add = self.client.get("/api/v1/workspace/companies")
        self.assertEqual(
            len(r_before_add.json()["gstins_by_company"]["co-legacy"]), 0
        )

        r_bill = self.client.post(
            "/api/v1/workspace/bills/save",
            headers=self.headers,
            json={
                "draft": {
                    "bill_id": "",
                    "vendor_name": "Mumbai Looms",
                    "vendor_gstin": "27AABCP3322K1ZI",
                    "invoice_no": "B3-ORIG-STATE-01",
                    "invoice_date": "2026-12-10",
                    "hsn_or_sac": "5208",
                    "description": "Cotton fabric",
                    "taxable_value": "4000.00",
                    "cgst": "100.00",
                    "sgst": "100.00",
                    "igst": "0.00",
                    "total_amount": "4200.00",
                    "confidence": "0.98",
                    "founder_approved": True,
                },
                "booking_date": "2026-12-14",
                "return_period": "122026",
                "company_id": "co-legacy",
            },
        )
        self.assertEqual(r_bill.status_code, 200, r_bill.text)
        bill_id = r_bill.json()["bill"]["bill_id"]
        self.assertEqual(r_bill.json()["safe_end_state"], "auto_verified")
        self.assertEqual(r_bill.json()["bill"]["blocked_itc"], "0.00")

        # Adding a second primary GSTIN must first preserve the original GSTIN.
        r_add_primary = self.client.post(
            "/api/v1/workspace/companies/co-legacy/gstins",
            headers=self.headers,
            json={
                "gstin": "06AABCG1234R1ZI",
                "state_code": "HR",
                "label": "Gurgaon Warehouse",
                "is_primary": True,
            },
        )
        self.assertEqual(r_add_primary.status_code, 200, r_add_primary.text)
        new_gstin_id = r_add_primary.json()["gstin"]["gstin_id"]

        r_companies = self.client.get("/api/v1/workspace/companies")
        self.assertEqual(r_companies.status_code, 200, r_companies.text)
        company_gstins = r_companies.json()["gstins_by_company"]["co-legacy"]
        self.assertEqual(len(company_gstins), 2)
        original = next(g for g in company_gstins if g["gstin"] == "27AABCL1234C1Z4")
        new_primary = next(g for g in company_gstins if g["gstin"] == "06AABCG1234R1ZI")
        self.assertEqual(original["label"], "Primary")
        self.assertIs(original["is_primary"], False)
        self.assertIs(new_primary["is_primary"], True)
        original_gstin_id = original["gstin_id"]

        # Adding as primary immediately re-verifies the MH CGST/SGST bill
        # against the newly active Haryana state/GSTIN.
        r_ws_hr = self.client.get("/api/v1/workspace/state")
        self.assertEqual(r_ws_hr.status_code, 200, r_ws_hr.text)
        hr_bills = (
            r_ws_hr.json()["verified_bills"] + r_ws_hr.json()["pending_bills"]
        )
        hr_bill = next(b for b in hr_bills if b["bill_id"] == bill_id)
        self.assertEqual(hr_bill["result"]["safe_end_state"], "auto_verified")
        self.assertEqual(hr_bill["result"]["blocked_itc"], "200.00")

        # Both GSTINs are switchable and each switch re-verifies saved bills.
        r_switch_orig = self.client.post(
            f"/api/v1/workspace/companies/co-legacy/gstins/{original_gstin_id}/activate",
            headers=self.headers,
        )
        self.assertEqual(r_switch_orig.status_code, 200, r_switch_orig.text)
        self.assertEqual(
            r_switch_orig.json()["workspace"]["brand_profile"]["brand_gstin"],
            "27AABCL1234C1Z4",
        )
        self.assertEqual(
            r_switch_orig.json()["workspace"]["brand_profile"]["brand_state"], "MH"
        )
        ws_mh = r_switch_orig.json()["workspace"]
        mh_bills = ws_mh["verified_bills"] + ws_mh["pending_bills"]
        mh_bill = next(b for b in mh_bills if b["bill_id"] == bill_id)
        self.assertEqual(mh_bill["result"]["safe_end_state"], "auto_verified")
        self.assertEqual(mh_bill["result"]["blocked_itc"], "0.00")

        r_switch_hr = self.client.post(
            f"/api/v1/workspace/companies/co-legacy/gstins/{new_gstin_id}/activate",
            headers=self.headers,
        )
        self.assertEqual(r_switch_hr.status_code, 200, r_switch_hr.text)
        ws_hr2 = r_switch_hr.json()["workspace"]
        self.assertEqual(ws_hr2["brand_profile"]["brand_gstin"], "06AABCG1234R1ZI")
        self.assertEqual(ws_hr2["brand_profile"]["brand_state"], "HR")
        hr2_bills = ws_hr2["verified_bills"] + ws_hr2["pending_bills"]
        hr2_bill = next(b for b in hr2_bills if b["bill_id"] == bill_id)
        self.assertEqual(hr2_bill["result"]["safe_end_state"], "auto_verified")
        self.assertEqual(hr2_bill["result"]["blocked_itc"], "200.00")

    def test_backup_and_restore_round_trip_with_integrity_guards(self) -> None:
        r_create = self.client.post(
            "/api/v1/workspace/companies",
            headers=self.headers,
            json={
                "company_id": "co-hr",
                "brand_name": "Haryana Threads LLP",
                "state_code": "HR",
                "gstin": "06AABCG1234R1ZI",
                "entity_type": "llp",
                "prior_fy_turnover_inr": "5000000.00",
            },
        )
        self.assertEqual(r_create.status_code, 200, r_create.text)
        self.client.post(
            "/api/v1/workspace/companies/co-hr/activate", headers=self.headers
        )

        r_backup = self.client.post("/api/v1/workspace/backup", headers=self.headers)
        self.assertEqual(r_backup.status_code, 200, r_backup.text[:200])
        self.assertEqual(r_backup.headers["content-type"].split(";")[0], "application/zip")
        zip_bytes = r_backup.content
        zip_sha = r_backup.headers["x-lemon-backup-sha256"]
        db_sha = r_backup.headers["x-lemon-db-sha256"]
        schema_version = r_backup.headers["x-lemon-schema-version"]
        self.assertEqual(hashlib.sha256(zip_bytes).hexdigest(), zip_sha)
        with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
            self.assertIn("lemon.db", zf.namelist())
            self.assertIn("manifest.json", zf.namelist())
            manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
        self.assertEqual(manifest["format"], "lemon_workspace_backup_v1")
        self.assertEqual(manifest["db_sha256"], db_sha)
        self.assertEqual(manifest["integrity_check"], "ok")
        self.assertEqual(int(schema_version), manifest["schema_version"])
        manifest_counts = manifest["counts"]
        self.assertEqual(manifest_counts["companies"], 2)

        # Alter the live workspace after the backup so restore has work to do.
        r_extra = self.client.post(
            "/api/v1/workspace/companies",
            headers=self.headers,
            json={
                "company_id": "co-temp",
                "brand_name": "Temporary Alter Co",
                "state_code": "MH",
                "entity_type": "proprietorship",
            },
        )
        self.assertEqual(r_extra.status_code, 200, r_extra.text)
        self.client.post(
            "/api/v1/workspace/companies/co-temp/activate", headers=self.headers
        )
        r_altered = self.client.get("/api/v1/workspace/companies")
        self.assertEqual(len(r_altered.json()["companies"]), 3)

        # Corrupted ZIP and mismatched SHA-256 are rejected fail-closed with 422.
        r_bad_zip = self.client.post(
            "/api/v1/workspace/restore",
            headers=self.headers,
            files={"file": ("broken.zip", b"not a real zip file", "application/zip")},
        )
        self.assertEqual(r_bad_zip.status_code, 422, r_bad_zip.text)
        r_bad_sha = self.client.post(
            "/api/v1/workspace/restore",
            headers=self.headers,
            files={"file": ("backup.zip", zip_bytes, "application/zip")},
            data={"expected_sha256": "0" * 64},
        )
        self.assertEqual(r_bad_sha.status_code, 422, r_bad_sha.text)

        r_restore = self.client.post(
            "/api/v1/workspace/restore",
            headers=self.headers,
            files={"file": ("backup.zip", zip_bytes, "application/zip")},
            data={"expected_sha256": zip_sha},
        )
        self.assertEqual(r_restore.status_code, 200, r_restore.text[:400])
        restore_body = r_restore.json()
        self.assertEqual(restore_body["status"], "restored")
        self.assertEqual(restore_body["integrity_check"], "ok")
        self.assertEqual(restore_body["zip_sha256"], zip_sha)
        self.assertEqual(restore_body["counts"], manifest_counts)

        r_restored = self.client.get("/api/v1/workspace/companies")
        self.assertEqual(r_restored.status_code, 200, r_restored.text)
        restored_body = r_restored.json()
        self.assertEqual(restored_body["active_company_id"], "co-hr")
        company_ids = [c["company_id"] for c in restored_body["companies"]]
        self.assertEqual(company_ids, ["default", "co-hr"])
        restored_gstins = restored_body["gstins_by_company"]["co-hr"]
        self.assertEqual(len(restored_gstins), 1)
        self.assertEqual(restored_gstins[0]["gstin"], "06AABCG1234R1ZI")
        self.assertIs(restored_gstins[0]["is_primary"], True)


class TestB3FrontendReliabilityAndWiring(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = WorkspaceStore(Path(self._tmp.name) / "lemon_b3_ui_test.db")
        set_workspace_store(self.store)
        self.client = TestClient(app)

    def tearDown(self) -> None:
        set_workspace_store(None)
        self._tmp.cleanup()

    def test_error_boundary_and_app_reliability_wiring(self) -> None:
        app_source = (FRONTEND_SRC / "App.tsx").read_text(encoding="utf-8")
        main_source = (FRONTEND_SRC / "main.tsx").read_text(encoding="utf-8")
        boundary_path = FRONTEND_SRC / "components" / "AppErrorBoundary.tsx"
        self.assertTrue(boundary_path.exists())
        boundary_source = boundary_path.read_text(encoding="utf-8")

        self.assertIn("chatHydratedRef", app_source)
        self.assertNotIn("setChatHydrated", app_source)
        self.assertNotIn("[chatHydrated]", app_source)
        self.assertIn("bootError", app_source)
        self.assertIn("Try again", app_source)
        self.assertIn("Couldn't open Lemon", app_source)
        self.assertIn("CompanySwitcherDialog", app_source)
        self.assertIn("activeReturnPeriod", app_source)
        self.assertIn("buildFilingPeriodOptions", app_source)

        self.assertIn("AppErrorBoundary", main_source)
        self.assertIn("<AppErrorBoundary>", main_source)
        self.assertIn("Something unexpected happened", boundary_source)
        self.assertIn("Reload Lemon", boundary_source)
        self.assertIn("Your books are safely stored locally", boundary_source)

    def test_api_stream_never_retries_post_and_network_calls_are_safe(self) -> None:
        api_source = (FRONTEND_SRC / "lib" / "api.ts").read_text(encoding="utf-8")
        self.assertNotIn("/api/v1/founder/assist", api_source)
        self.assertNotIn("await apiPost<T>('/api/v1/founder/assist'", api_source)
        self.assertIn("networkErrorResult", api_source)

        stream_body = _function_body(api_source, "export async function apiPostStream")
        self.assertIn("handlers.onError", stream_body)
        self.assertIn("Check your workspace before resending", stream_body)
        self.assertNotIn("apiPost<T>", stream_body)

        for func in ("apiGet", "apiPost", "apiPut", "apiPostRaw", "apiDelete", "apiUpload"):
            body = _function_body(api_source, f"export async function {func}")
            self.assertIn("try {", body, func)
            self.assertIn("catch", body, func)
            self.assertIn("networkErrorResult", body, func)

        for name in (
            "listWorkspaceCompanies",
            "createWorkspaceCompany",
            "activateWorkspaceCompany",
            "addCompanyGstin",
            "activateCompanyGstin",
            "downloadWorkspaceBackup",
            "restoreWorkspaceBackup",
        ):
            self.assertIn(f"export async function {name}", api_source)

        self.assertIn("/api/v1/workspace/companies", api_source)
        self.assertIn("/api/v1/workspace/backup", api_source)
        self.assertIn("/api/v1/workspace/restore", api_source)

    def test_astryx_neutral_hygiene_on_modified_tsx_files(self) -> None:
        tsx_files = [
            "App.tsx",
            "layout/LemonShell.tsx",
            "pages/SetupPage.tsx",
            "pages/MonthlyFilingTab.tsx",
            "pages/MoneyAndTaxPage.tsx",
            "pages/HelpersTab.tsx",
            "features/helpers/AdsSoftwareHelper.tsx",
            "features/helpers/DeadlinesHelper.tsx",
            "features/helpers/InvoiceHelper.tsx",
            "features/helpers/LaunchHelper.tsx",
            "features/helpers/PriceHelper.tsx",
            "features/helpers/ProductCodesHelper.tsx",
            "components/ProductTypePicker.tsx",
            "pages/AskLemonPage.tsx",
            "pages/HomePage.tsx",
            "pages/TodoInboxPage.tsx",
            "components/AppErrorBoundary.tsx",
            "components/CompanySwitcherDialog.tsx",
        ]
        for rel in tsx_files:
            path = FRONTEND_SRC / rel
            source = path.read_text(encoding="utf-8")
            self.assertIsNone(
                re.search(r"<div[\s>]", source, flags=re.IGNORECASE), f"raw div in {rel}"
            )
            self.assertIsNone(
                re.search(r"<span[\s>]", source, flags=re.IGNORECASE), f"raw span in {rel}"
            )
            self.assertNotIn("className=", source, rel)
            self.assertNotIn("style={{", source, rel)
            self.assertIsNone(
                re.search(r"\bF0[1-9]\b|\bF1[0-3]\b", source), f"developer code in {rel}"
            )

        monthly_source = (
            FRONTEND_SRC / "pages" / "MonthlyFilingTab.tsx"
        ).read_text(encoding="utf-8")
        self.assertNotIn("JSON.stringify(", monthly_source)
        for token in (
            "prepareMonthlyFiling",
            "getOpeningCreditLedger",
            "saveOpeningCreditLedger",
            "saveCreditChoice",
            "GSTR-1 Offline JSON",
            "GSTR-3B Offline JSON",
            "Tally Prime XML",
            "gstr1_offline_json_text",
            "gstr3b_offline_json_text",
            "lemon_gstr1_offline_",
            "lemon_gstr3b_offline_",
        ):
            self.assertIn(token, monthly_source)

        setup_source = (FRONTEND_SRC / "pages" / "SetupPage.tsx").read_text(encoding="utf-8")
        helper_source = (FRONTEND_SRC / "features" / "helpers" / "DeadlinesHelper.tsx").read_text(
            encoding="utf-8"
        )
        self.assertIn("Download Complete CA Audit Pack (.zip)", helper_source)
        self.assertIn(
            "Yearly deadlines and CA pack",
            (FRONTEND_SRC / "pages" / "HelpersTab.tsx").read_text(encoding="utf-8"),
        )
        for source in (setup_source, monthly_source):
            self.assertIn("Download Complete CA Audit Pack (.zip)", source)
            self.assertIn("ROC Deadline Tracker & CA Audit Data Room", source)
        self.assertIn("does not file forms directly on the MCA portal", setup_source)
        self.assertIn("Companies & State GSTINs", setup_source)
        self.assertIn("Switch or manage companies & GSTINs", setup_source)
        self.assertIn("Backup & Restore Workspace", setup_source)
        self.assertIn("Download Backup (.zip)", setup_source)
        self.assertIn("Restore from Backup (.zip)", setup_source)
        self.assertIn("Restore workspace", setup_source)

        switcher_source = (
            FRONTEND_SRC / "components" / "CompanySwitcherDialog.tsx"
        ).read_text(encoding="utf-8")
        for token in (
            "Switch company",
            "Add state GSTIN",
            "Add & use this GSTIN",
            "Add another company",
            "Edit active business details",
            "Primary",
            "Active",
        ):
            self.assertIn(token, switcher_source)

    def test_setup_page_backup_nav_and_active_return_period_wiring(self) -> None:
        setup_source = (FRONTEND_SRC / "pages" / "SetupPage.tsx").read_text(encoding="utf-8")
        self.assertIn("'Backup, Appearance & Sample'", setup_source)
        self.assertIn("<Heading level={2}>Backup, Appearance & Sample</Heading>", setup_source)
        # The month is chosen in the menu on the left only, so two pages never show two months.
        self.assertIn(
            "const auditPeriod = activeReturnPeriod || getCurrentReturnPeriod();",
            setup_source,
        )
        self.assertNotIn("setAuditPeriod", setup_source)
        self.assertIn(
            "const result = await downloadCaFile(format, activeReturnPeriod);",
            setup_source,
        )
        self.assertGreaterEqual(setup_source.count("await onWorkspaceReplaced();"), 3)

    def test_rebuilt_static_bundle_wiring_and_asset_serving(self) -> None:
        static_dir = ROOT / "src" / "api" / "static"
        index_html = (static_dir / "index.html").read_text(encoding="utf-8")
        self.assertIn('id="root"', index_html)
        js_files = list((static_dir / "assets").glob("*.js"))
        self.assertTrue(js_files)
        bundle_text = "\n".join(
            p.read_text(encoding="utf-8", errors="replace") for p in js_files
        )
        self.assertIn("/api/v1/workspace/companies", bundle_text)
        self.assertIn("/api/v1/workspace/backup", bundle_text)
        self.assertIn("/api/v1/workspace/restore", bundle_text)
        self.assertIn("/api/v1/workspace/companies/", bundle_text)
        self.assertNotIn(
            "/api/v1/founder/assist",
            bundle_text.replace("/api/v1/founder/assist/stream", ""),
        )

        r_home = self.client.get("/")
        self.assertEqual(r_home.status_code, 200)
        self.assertIn('id="root"', r_home.text)
        assets = re.findall(r'(?:src|href)="(/static/assets/[^"]+)"', r_home.text)
        self.assertGreaterEqual(len(assets), 2)
        for asset_path in assets:
            self.assertEqual(self.client.get(asset_path).status_code, 200)


if __name__ == "__main__":
    unittest.main()
