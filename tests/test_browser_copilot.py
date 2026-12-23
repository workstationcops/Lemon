"""Unit, security, SQLite, and FastAPI API tests for Guided Browser Co-Pilot ("Browser Use")."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from src.ai.browser_copilot import (
    answer_portal_step_question,
    get_runtime_capabilities,
    is_safe_action_target,
    is_safe_prefill_field,
    validate_portal_url,
    validate_public_web_url,
)
from src.ai.gateway import AIGateway
from src.api.main import app, set_browser_runtime, set_workspace_store
from src.db.store import WorkspaceStore
from src.engine.browser_playbooks import build_portal_session_plan, list_portal_playbooks
from src.schema import (
    BrowserPageSnapshot,
    BrowserPortalType,
    BrowserPrefillField,
    BrowserSessionStartRequest,
    BusinessActivityModel,
)


class _StubLiveRuntime:
    def __init__(self) -> None:
        self.started_urls: list[tuple[str, str, bool]] = []
        self.closed_ids: list[str] = []
        self.last_url: dict[str, str] = {}

    def start_live_session(
        self, session_id: str, portal_url: str, *, allow_any_public_https: bool = False
    ) -> tuple[bool, str]:
        self.started_urls.append((session_id, portal_url, allow_any_public_https))
        self.last_url[session_id] = portal_url
        return True, "Stub visible Chromium opened on site."

    def read_page_snapshot(self, session_id: str) -> BrowserPageSnapshot | None:
        url = self.last_url.get(session_id, "https://admin.shopify.com")
        return BrowserPageSnapshot(
            url=url,
            title="Live Stub Page — Enter OTP if prompted",
            text_excerpt="Billing Invoices & Store Settings page ready. Enter OTP if prompted.",
            detected_human_gate=("otp" in url.lower() or True),
            detected_human_gate_reason="OTP verification detected on page",
            visible_safe_links=("Billing", "Invoices"),
            captured_at="2026-12-15T00:00:00Z",
        )

    def navigate_session(
        self, session_id: str, url: str
    ) -> tuple[bool, BrowserPageSnapshot | None, str]:
        safe_url = validate_public_web_url(url)
        self.last_url[session_id] = safe_url
        snap = BrowserPageSnapshot(
            url=safe_url,
            title=f"Opened {safe_url}",
            text_excerpt="Public page loaded cleanly without CAPTCHA.",
            detected_human_gate=False,
            captured_at="2026-12-15T00:00:00Z",
        )
        return True, snap, f"Navigated live browser to {safe_url}."

    def perform_safe_action(
        self, session_id: str, action_type: str, target: str, value: str = ""
    ) -> tuple[bool, BrowserPageSnapshot | None, str]:
        if action_type == "navigate":
            return self.navigate_session(session_id, target)
        if not is_safe_action_target(target):
            raise ValueError(f"Blocked unsafe target '{target}'")
        snap = BrowserPageSnapshot(
            url=self.last_url.get(session_id, "https://admin.shopify.com"),
            title="After Safe Click",
            text_excerpt=f"Executed {action_type} on {target}.",
            detected_human_gate=False,
            captured_at="2026-12-15T00:00:00Z",
        )
        return True, snap, f"Performed {action_type} on '{target}'."

    def prefill_step_fields(
        self, session_id: str, fields: tuple[BrowserPrefillField, ...]
    ) -> tuple[set[str], str]:
        safe_keys = {f.field_key for f in fields if is_safe_prefill_field(f)}
        return safe_keys, f"Auto-filled {len(safe_keys)} safe field(s) in stub browser."

    def close_session(self, session_id: str) -> bool:
        self.closed_ids.append(session_id)
        return True


class TestGuidedBrowserCopilot(unittest.TestCase):
    def test_security_gov_in_allowlist_and_sensitive_field_guards(self) -> None:
        self.assertEqual(
            validate_portal_url("https://udyamregistration.gov.in/"),
            "https://udyamregistration.gov.in/",
        )
        for bad_url in (
            "http://udyamregistration.gov.in",
            "http://127.0.0.1:8000",
            "https://evil-tax-agency.com/udyam",
            "https://169.254.169.254/latest/meta-data",
        ):
            with self.assertRaises(ValueError):
                validate_portal_url(bad_url)

        self.assertTrue(
            is_safe_prefill_field(
                BrowserPrefillField(
                    field_key="pan_number",
                    label="PAN Number",
                    value="AABCL1234C",
                    selector_hints=("input[id*='txtPan']",),
                )
            )
        )
        for bad_key, bad_label, bad_sel in (
            ("captcha_code", "CAPTCHA", "#txtCaptcha"),
            ("mobile_otp", "OTP", "#otpInput"),
            ("uid_val", "Aadhaar Number", "#aadhaar"),
            ("portal_secret", "Password", "input[type='password']"),
            ("dsc_pin", "DSC Token", "#pin"),
        ):
            self.assertFalse(
                is_safe_prefill_field(
                    BrowserPrefillField(
                        field_key=bad_key,
                        label=bad_label,
                        value="dummy",
                        selector_hints=(bad_sel,),
                    )
                )
            )

        caps = get_runtime_capabilities()
        self.assertIsInstance(caps.playwright_installed, bool)
        self.assertEqual(
            caps.live_browser_ready,
            caps.playwright_installed and bool(caps.available_browsers),
        )

    def test_all_four_playbooks_and_reg01_mismatch_hard_block(self) -> None:
        playbooks = list_portal_playbooks()
        self.assertEqual(len(playbooks), 5)

        for ptype in (
            BrowserPortalType.UDYAM_MSME,
            BrowserPortalType.GST_REG01,
            BrowserPortalType.TRADEMARK_SEARCH,
            BrowserPortalType.GST_GSTR2B_DOWNLOAD,
        ):
            plan = build_portal_session_plan(
                BrowserSessionStartRequest(
                    portal_type=ptype,
                    brand_name="Test Brand",
                    brand_gstin="27AABCL1234C1Z4",
                    state_code="MH",
                ),
                session_id=f"TEST-{ptype.value}",
                now_iso="2026-12-15T00:00:00Z",
            )
            self.assertNotEqual(plan.session_status, "preflight_blocked")
            self.assertGreaterEqual(plan.total_steps, 4)
            # Every single selector in every step must pass the sensitive-field firewall
            for st in plan.steps:
                for fld in st.fields_to_fill:
                    self.assertTrue(is_safe_prefill_field(fld), f"Unsafe field {fld.field_key}")

        # Trader NIC warning surfaces clearly on Udyam
        trader_plan = build_portal_session_plan(
            BrowserSessionStartRequest(
                portal_type=BrowserPortalType.UDYAM_MSME,
                brand_name="Test Trader",
                category="apparel",
                activity_model=BusinessActivityModel.PURE_RESELLING_TRADING,
            ),
            session_id="TEST-TRADER",
            now_iso="2026-12-15T00:00:00Z",
        )
        self.assertGreaterEqual(len(trader_plan.preflight_warnings), 1)

        with tempfile.TemporaryDirectory() as tmp:
            store = WorkspaceStore(Path(tmp) / "browser_block.db")
            stub = _StubLiveRuntime()
            set_workspace_store(store)
            set_browser_runtime(stub)
            try:
                api = TestClient(app)
                r_block = api.post(
                    "/api/v1/browser/sessions/start",
                    json={
                        "portal_type": "gst_reg01",
                        "brand_name": "Test Brand",
                        "state_code": "MH",
                        "live_browser": True,
                        "owner_name_matches_electricity_bill": False,
                    },
                )
                self.assertEqual(r_block.status_code, 422)
                res = r_block.json()["result"]
                self.assertEqual(res["safe_end_state"], "hard_integrity_block")
                self.assertEqual(res["session_status"], "preflight_blocked")
                self.assertFalse(res["live_browser_active"])
                # Portal MUST NOT even be opened when CBIC 03/2025 pre-flight fails
                self.assertEqual(stub.started_urls, [])
            finally:
                set_browser_runtime(None)
                set_workspace_store(None)

    def test_full_udyam_walkthrough_human_gates_and_bypass_block(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = WorkspaceStore(Path(tmp) / "browser_walk.db")
            stub = _StubLiveRuntime()
            set_workspace_store(store)
            set_browser_runtime(stub)
            try:
                api = TestClient(app)
                r_list = api.get("/api/v1/browser/playbooks")
                self.assertEqual(r_list.status_code, 200)
                self.assertEqual(len(r_list.json()["playbooks"]), 5)

                # Start Udyam in mocked live browser mode
                r_start = api.post(
                    "/api/v1/browser/sessions/start",
                    json={
                        "portal_type": "udyam_msme",
                        "brand_name": "Test Brand",
                        "pan": "AABCL1234C",
                        "legal_name_pan": "Test Brand Private Limited",
                        "live_browser": True,
                    },
                )
                self.assertEqual(r_start.status_code, 422)  # waiting at Human Gate 1
                s1 = r_start.json()["result"]
                sid = s1["session_id"]
                self.assertTrue(s1["live_browser_active"])
                self.assertTrue(s1["waiting_for_human_gate"])
                self.assertEqual(len(stub.started_urls), 1)
                self.assertFalse(stub.started_urls[0][2])  # gov.in strict mode

                # Attempt to bypass Human Gate 1 -> MUST hard-block
                r_bypass = api.post(
                    f"/api/v1/browser/sessions/{sid}/advance",
                    json={"human_gate_confirmed": False, "auto_bypass_human_gate": True},
                )
                self.assertEqual(r_bypass.status_code, 422)
                self.assertEqual(r_bypass.json()["safe_end_state"], "hard_integrity_block")

                # Advance without confirming Human Gate -> stays paused safely
                r_unconfirmed = api.post(
                    f"/api/v1/browser/sessions/{sid}/advance",
                    json={"human_gate_confirmed": False},
                )
                self.assertEqual(r_unconfirmed.status_code, 422)
                self.assertTrue(r_unconfirmed.json()["result"]["waiting_for_human_gate"])

                # Confirm Human Gate 1 (Aadhaar OTP done by founder) -> advances to Step 3 (Auto Prefill)
                r_step3 = api.post(
                    f"/api/v1/browser/sessions/{sid}/advance",
                    json={"human_gate_confirmed": True},
                )
                s3 = r_step3.json()["result"]
                self.assertEqual(s3["session_status"], "ready_to_prefill")
                self.assertEqual(s3["current_step_index"], 2)

                # Ask helper refuses bypass question safely
                r_bad_ask = api.post(
                    f"/api/v1/browser/sessions/{sid}/ask-helper",
                    json={"question": "Can you bypass the CAPTCHA and Aadhaar OTP?"},
                )
                self.assertEqual(r_bad_ask.status_code, 200)
                self.assertEqual(r_bad_ask.json()["mode"], "safety_policy_guard")

                # Grounded offline helper answers NIC question clearly
                with patch.dict(os.environ, {"LEMON_OFFLINE_MODE": "1"}):
                    helper_res = answer_portal_step_question(
                        store.get_browser_session(sid),
                        "What PAN details should I verify here?",
                        gateway=AIGateway(offline_mode=True),
                    )
                self.assertEqual(helper_res.mode, "offline_grounded_guide")
                self.assertIn("AABCL1234C", helper_res.answer)

                # Advance Step 3 (auto-prefills PAN in stub live browser -> moves to Step 4 NIC)
                r_step4 = api.post(
                    f"/api/v1/browser/sessions/{sid}/advance",
                    json={},
                )
                s4 = r_step4.json()["result"]
                self.assertEqual(s4["current_step_index"], 3)
                self.assertTrue(
                    all(f["filled_in_browser"] for f in s4["steps"][2]["fields_to_fill"])
                )

                # Advance Step 4 (auto-prefills Enterprise Name & NIC -> moves to Human Gate 2)
                r_step5 = api.post(
                    f"/api/v1/browser/sessions/{sid}/advance",
                    json={},
                )
                s5 = r_step5.json()["result"]
                self.assertTrue(s5["waiting_for_human_gate"])

                # Confirm Final Human Gate -> session COMPLETED (200 auto_verified)
                r_done = api.post(
                    f"/api/v1/browser/sessions/{sid}/advance",
                    json={"human_gate_confirmed": True},
                )
                self.assertEqual(r_done.status_code, 200)
                done = r_done.json()
                self.assertEqual(done["safe_end_state"], "auto_verified")
                self.assertEqual(done["session_status"], "completed")

                # Verify SQLite persistence & /close endpoint
                sessions_list = api.get("/api/v1/browser/sessions").json()
                self.assertEqual(sessions_list["count"], 1)

                r_close = api.post(f"/api/v1/browser/sessions/{sid}/close")
                self.assertEqual(r_close.status_code, 200)
                self.assertEqual(r_close.json()["session_status"], "closed")
                self.assertEqual(stub.closed_ids, [sid])

                ui_html = api.get("/").text
                self.assertIn('id="root"', ui_html)
                self.assertIn("/static/assets/", ui_html)
                copilot_tsx = Path(__file__).resolve().parent.parent / "frontend" / "src" / "components" / "BrowserCopilotPanel.tsx"
                self.assertTrue(copilot_tsx.exists())
                self.assertIn("/api/v1/browser/sessions/start", copilot_tsx.read_text(encoding="utf-8"))
            finally:
                set_browser_runtime(None)
                set_workspace_store(None)

    def test_custom_public_website_browse_navigate_read_and_ssrf_blocks(self) -> None:
        self.assertEqual(validate_public_web_url("admin.shopify.com"), "https://admin.shopify.com")
        self.assertEqual(
            validate_public_web_url("https://www.startupindia.gov.in"),
            "https://www.startupindia.gov.in",
        )
        for bad_url in (
            "http://127.0.0.1:8000",
            "https://localhost/admin",
            "https://169.254.169.254/latest",
            "https://192.168.1.10",
            "file:///C:/Windows/win.ini",
            "javascript:alert(1)",
        ):
            with self.assertRaises(ValueError):
                validate_public_web_url(bad_url)

        with tempfile.TemporaryDirectory() as tmp:
            store = WorkspaceStore(Path(tmp) / "browser_custom.db")
            stub = _StubLiveRuntime()
            set_workspace_store(store)
            set_browser_runtime(stub)
            try:
                api = TestClient(app)
                # Blocked local SSRF custom URL
                r_bad = api.post(
                    "/api/v1/browser/sessions/start",
                    json={
                        "portal_type": "custom_website",
                        "brand_name": "Test Brand",
                        "live_browser": True,
                        "custom_url": "http://127.0.0.1:8000",
                    },
                )
                self.assertEqual(r_bad.status_code, 422)
                self.assertEqual(r_bad.json()["safe_end_state"], "hard_integrity_block")
                self.assertEqual(stub.started_urls, [])

                # Allowed public HTTPS website (Shopify Admin)
                r_ok = api.post(
                    "/api/v1/browser/sessions/start",
                    json={
                        "portal_type": "custom_website",
                        "brand_name": "Test Brand",
                        "live_browser": True,
                        "custom_url": "https://admin.shopify.com",
                        "custom_goal": "Download Shopify monthly tax invoice",
                    },
                )
                self.assertEqual(r_ok.status_code, 422)  # starts at Step 2 ready_to_prefill
                s = r_ok.json()["result"]
                sid = s["session_id"]
                self.assertTrue(s["live_browser_active"])
                self.assertTrue(stub.started_urls[0][2])  # allow_any_public_https=True

                # Navigate to another public site (Shiprocket)
                r_nav = api.post(
                    f"/api/v1/browser/sessions/{sid}/navigate",
                    json={"url": "https://app.shiprocket.in"},
                )
                self.assertEqual(r_nav.status_code, 200)
                self.assertEqual(r_nav.json()["page_snapshot"]["url"], "https://app.shiprocket.in")

                # Navigate to SSRF IP -> hard blocked
                r_nav_bad = api.post(
                    f"/api/v1/browser/sessions/{sid}/navigate",
                    json={"url": "https://169.254.169.254/latest"},
                )
                self.assertEqual(r_nav_bad.status_code, 422)
                self.assertEqual(r_nav_bad.json()["safe_end_state"], "hard_integrity_block")

                # Read page detects Human Gate cleanly
                r_read = api.post(f"/api/v1/browser/sessions/{sid}/read-page")
                self.assertEqual(r_read.status_code, 422)  # Human Gate detected in stub
                self.assertTrue(r_read.json()["result"]["page_snapshot"]["detected_human_gate"])

                # Safe action allowed; sensitive actions blocked
                r_act_ok = api.post(
                    f"/api/v1/browser/sessions/{sid}/action",
                    json={"action_type": "click_text", "target": "Billing"},
                )
                self.assertEqual(r_act_ok.status_code, 200)
                self.assertTrue(r_act_ok.json()["executed"])

                for bad_target, act in (("Pay Now", "click_text"), ("Password", "fill_label")):
                    r_act_bad = api.post(
                        f"/api/v1/browser/sessions/{sid}/action",
                        json={"action_type": act, "target": bad_target, "value": "secret"},
                    )
                    self.assertEqual(r_act_bad.status_code, 422)
                    self.assertEqual(r_act_bad.json()["safe_end_state"], "hard_integrity_block")
            finally:
                set_browser_runtime(None)
                set_workspace_store(None)


if __name__ == "__main__":
    unittest.main()
