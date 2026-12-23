"""Ship-readiness tests for the plain-English government website guide."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from typing import Any, cast
from unittest.mock import patch

from fastapi.testclient import TestClient

from src.ai.browser_copilot import BrowserCopilotRuntime, answer_portal_step_question
from src.ai.gateway import AIGateway
from src.api.main import app, set_browser_runtime, set_workspace_store
from src.db.store import WorkspaceStore
from src.engine.browser_playbooks import (
    advance_portal_session,
    build_portal_session_plan,
    list_portal_playbooks,
)
from src.engine.gst import validate_gstin
from src.schema import (
    BrowserPortalType,
    BrowserPrefillField,
    BrowserSessionStartRequest,
    BrowserSessionState,
    BrowserStepAdvanceRequest,
    EntityType,
)

ROOT = Path(__file__).resolve().parents[1]

SAMPLE_STRINGS = (
    "AABCL1234C",
    "lemonapparel",
    "9820012345",
    "Mumbai",
    "Lemon Apparel",
    "Human Gate",
    "Pre-Flight",
    "Pre-Fill",
    "Co-Pilot",
    "Rs ",
)


def _valid_gstin(state: str = "29", pan: str = "AABCP3322K") -> str:
    base = f"{state}{pan}1Z"
    for last in "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ":
        candidate = f"{base}{last}"
        if validate_gstin(candidate).valid:
            return candidate
    raise RuntimeError("Could not build a valid GSTIN")


def _plan(request: BrowserSessionStartRequest) -> BrowserSessionState:
    return build_portal_session_plan(
        request,
        session_id="TEST-WEB-GUIDE",
        now_iso="2026-12-23T00:00:00Z",
    )


def _field(plan: BrowserSessionState, field_key: str) -> BrowserPrefillField:
    for step in plan.steps:
        for field in step.fields_to_fill:
            if field.field_key == field_key:
                return field
    raise AssertionError(f"Field {field_key} not found")


def _step(plan: BrowserSessionState, step_id: str):
    for step in plan.steps:
        if step.step_id == step_id:
            return step
    raise AssertionError(f"Step {step_id} not found")


def _string_values(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [s for item in value.values() for s in _string_values(item)]
    if isinstance(value, list):
        return [s for item in value for s in _string_values(item)]
    return []


class TestShipWebGuide(unittest.TestCase):
    def test_1_udyam_derives_pan_from_valid_gstin_and_real_nic(self) -> None:
        gstin = _valid_gstin("29", "AABCP3322K")
        plan = _plan(
            BrowserSessionStartRequest(
                portal_type=BrowserPortalType.UDYAM_MSME,
                brand_name="Glow Labs",
                brand_gstin=gstin,
                category="skincare_cosmetics",
                activity_model="in_house_manufacturing",
            )
        )
        self.assertEqual(_field(plan, "pan_number").value, gstin[2:12])
        nic_field = _field(plan, "primary_nic_code")
        self.assertNotIn("14101", nic_field.value)
        self.assertTrue(nic_field.value.startswith("20237"))
        dumped = plan.model_dump_json()
        for bad in SAMPLE_STRINGS:
            self.assertNotIn(bad, dumped)

    def test_2_every_portal_with_minimal_fields_has_no_sample_data_or_jargon(self) -> None:
        for ptype in BrowserPortalType:
            kwargs: dict[str, object] = {
                "portal_type": ptype,
                "brand_name": "Plain Brand",
            }
            if ptype == BrowserPortalType.CUSTOM_WEBSITE:
                kwargs["custom_url"] = "https://admin.shopify.com"
            plan = _plan(BrowserSessionStartRequest(**kwargs))
            dumped = plan.model_dump_json()
            for bad in SAMPLE_STRINGS:
                self.assertNotIn(bad, dumped, f"{ptype.value} leaked {bad!r}")

    def test_3_reg01_nothing_asked_lists_papers_without_false_claims(self) -> None:
        plan = _plan(
            BrowserSessionStartRequest(
                portal_type=BrowserPortalType.GST_REG01,
                brand_name="Plain Brand",
                state_code="KL",
            )
        )
        self.assertEqual(plan.session_status, "ready_to_prefill")
        first = plan.steps[0]
        self.assertEqual(first.title, "Have these papers ready")
        self.assertIn("PAN and Aadhaar", first.plain_english_instruction)
        lowered = plan.model_dump_json().lower()
        self.assertNotIn("passed", lowered)
        self.assertNotIn("confirmed", lowered)
        self.assertNotIn("clean", lowered)

    def test_4_reg01_owner_mismatch_blocks_before_website(self) -> None:
        plan = _plan(
            BrowserSessionStartRequest(
                portal_type=BrowserPortalType.GST_REG01,
                brand_name="Plain Brand",
                state_code="KL",
                owner_name_matches_electricity_bill=False,
            )
        )
        self.assertEqual(plan.session_status, "preflight_blocked")
        self.assertEqual(plan.safe_end_state.value, "hard_integrity_block")
        self.assertTrue(plan.plain_english_summary.startswith("Fix this first:"))
        codes = {e.code for e in plan.exceptions}
        self.assertIn("OWNER_NAME_MISMATCH_REG03_RISK", codes)

    def test_5_gstr2b_february_2027_dates_fy_and_quarter(self) -> None:
        gstin = _valid_gstin()
        plan = _plan(
            BrowserSessionStartRequest(
                portal_type=BrowserPortalType.GST_GSTR2B_DOWNLOAD,
                brand_name="Plain Brand",
                brand_gstin=gstin,
                return_period="022027",
            )
        )
        dumped = plan.model_dump_json()
        for expected in ("February 2027", "14 March 2027", "2026-27", "Jan-Mar"):
            self.assertIn(expected, dumped)

    def test_6_gstr2b_april_and_december_periods(self) -> None:
        gstin = _valid_gstin()
        april = _plan(
            BrowserSessionStartRequest(
                portal_type=BrowserPortalType.GST_GSTR2B_DOWNLOAD,
                brand_name="Plain Brand",
                brand_gstin=gstin,
                return_period="042026",
            )
        )
        april_dump = april.model_dump_json()
        self.assertIn("2026-27", april_dump)
        self.assertIn("Apr-Jun", april_dump)

        december = _plan(
            BrowserSessionStartRequest(
                portal_type=BrowserPortalType.GST_GSTR2B_DOWNLOAD,
                brand_name="Plain Brand",
                brand_gstin=gstin,
                return_period="122026",
            )
        )
        dec_dump = december.model_dump_json()
        self.assertIn("14 January 2027", dec_dump)
        self.assertIn("Oct-Dec", dec_dump)

    def test_7_gstr2b_empty_gstin_blocks_with_setup_hint(self) -> None:
        plan = _plan(
            BrowserSessionStartRequest(
                portal_type=BrowserPortalType.GST_GSTR2B_DOWNLOAD,
                brand_name="Plain Brand",
            )
        )
        self.assertEqual(plan.session_status, "preflight_blocked")
        self.assertEqual(plan.safe_end_state.value, "hard_integrity_block")
        self.assertEqual(plan.plain_english_summary, "Add your GST number in Setup first.")

    def test_8_trademark_unknown_and_known_category(self) -> None:
        unknown = _plan(
            BrowserSessionStartRequest(
                portal_type=BrowserPortalType.TRADEMARK_SEARCH,
                brand_name="Glow Labs",
            )
        )
        self.assertEqual(_field(unknown, "tm_class").value, "")
        unknown_dump = unknown.model_dump_json()
        self.assertIn("Clothing is class 25, cosmetics class 3, food classes 29 and 30.", unknown_dump)
        self.assertIn("₹4,500", unknown_dump)
        self.assertIn("₹9,000", unknown_dump)

        known = _plan(
            BrowserSessionStartRequest(
                portal_type=BrowserPortalType.TRADEMARK_SEARCH,
                brand_name="Glow Labs",
                category="skincare_cosmetics",
            )
        )
        self.assertEqual(_field(known, "tm_class").value, "3")
        known_dump = known.model_dump_json()
        self.assertIn("Class 3", known_dump)
        self.assertIn("₹4,500", known_dump)
        self.assertIn("₹9,000", known_dump)

    def test_9_walk_udyam_over_api_summaries_and_completion(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = WorkspaceStore(Path(tmp) / "web_guide_walk.db")
            set_workspace_store(store)
            set_browser_runtime(None)
            try:
                api = TestClient(app)
                r_start = api.post(
                    "/api/v1/browser/sessions/start",
                    json={"portal_type": "udyam_msme", "brand_name": "Glow Labs"},
                )
                self.assertEqual(r_start.status_code, 422)
                started = r_start.json()["result"]
                sid = started["session_id"]
                self.assertEqual(started["plain_english_summary"], "Free Udyam registration: step 1 of 4.")

                r_pause = api.post(
                    f"/api/v1/browser/sessions/{sid}/advance",
                    json={"human_gate_confirmed": False},
                )
                self.assertEqual(r_pause.status_code, 422)
                self.assertEqual(
                    r_pause.json()["result"]["plain_english_summary"],
                    'Finish this step on the website, then press "I completed this step".',
                )

                r_step3 = api.post(
                    f"/api/v1/browser/sessions/{sid}/advance",
                    json={"human_gate_confirmed": True},
                )
                self.assertEqual(r_step3.status_code, 422)
                self.assertEqual(
                    r_step3.json()["result"]["plain_english_summary"],
                    "Free Udyam registration: step 2 of 4.",
                )

                r_step4 = api.post(f"/api/v1/browser/sessions/{sid}/advance", json={})
                self.assertEqual(r_step4.status_code, 422)
                self.assertEqual(
                    r_step4.json()["result"]["plain_english_summary"],
                    "Free Udyam registration: step 3 of 4.",
                )

                r_step5 = api.post(f"/api/v1/browser/sessions/{sid}/advance", json={})
                self.assertEqual(r_step5.status_code, 422)
                self.assertEqual(
                    r_step5.json()["result"]["plain_english_summary"],
                    "Free Udyam registration: step 4 of 4.",
                )

                r_done = api.post(
                    f"/api/v1/browser/sessions/{sid}/advance",
                    json={"human_gate_confirmed": True},
                )
                self.assertEqual(r_done.status_code, 200)
                done = r_done.json()
                self.assertEqual(done["safe_end_state"], "auto_verified")
                self.assertEqual(done["session_status"], "completed")
                self.assertEqual(done["plain_english_summary"], "All done: Free Udyam registration.")
            finally:
                set_workspace_store(None)

    def test_10_prefill_skips_empty_values_and_does_not_report_filled(self) -> None:
        runtime = BrowserCopilotRuntime()
        received: list[tuple[BrowserPrefillField, ...]] = []

        class _FakeWorker:
            def prefill(self, fields: tuple[BrowserPrefillField, ...]):
                received.append(fields)
                return {f.field_key for f in fields}, "filled"

        runtime._workers["sid-empty-test"] = cast(Any, _FakeWorker())
        filled, note = runtime.prefill_step_fields(
            "sid-empty-test",
            (
                BrowserPrefillField(
                    field_key="pan_number",
                    label="PAN Number",
                    value="",
                    selector_hints=("input[name*='pan']",),
                ),
                BrowserPrefillField(
                    field_key="legal_name",
                    label="Name as per PAN",
                    value="Glow Labs Private Limited",
                    selector_hints=("input[name*='NamePan']",),
                ),
            ),
        )
        self.assertEqual(filled, {"legal_name"})
        self.assertEqual(len(received), 1)
        self.assertEqual([f.field_key for f in received[0]], ["legal_name"])
        self.assertEqual(note, "filled")

        filled_empty, note_empty = runtime.prefill_step_fields(
            "sid-empty-test",
            (
                BrowserPrefillField(
                    field_key="pan_number",
                    label="PAN Number",
                    value="",
                    selector_hints=("input[name*='pan']",),
                ),
            ),
        )
        self.assertEqual(filled_empty, set())
        self.assertEqual(note_empty, "")
        self.assertEqual(len(received), 1)

    def test_11_offline_helper_answer_on_udyam_step_3(self) -> None:
        plan = _plan(
            BrowserSessionStartRequest(
                portal_type=BrowserPortalType.UDYAM_MSME,
                brand_name="Glow Labs",
                pan="AABCP3322K",
                legal_name_pan="Glow Labs Private Limited",
            )
        )
        step3_state = advance_portal_session(
            plan,
            BrowserStepAdvanceRequest(human_gate_confirmed=True),
            now_iso="2026-12-23T00:01:00Z",
        )
        with patch.dict(os.environ, {"LEMON_OFFLINE_MODE": "1"}):
            resp = answer_portal_step_question(
                step3_state,
                "What PAN details should I verify here?",
                gateway=AIGateway(offline_mode=True),
            )
        self.assertEqual(resp.mode, "offline_grounded_guide")
        current = step3_state.steps[step3_state.current_step_index]
        self.assertIn(current.plain_english_instruction, resp.answer)
        self.assertIn(current.dead_end_tip, resp.answer)
        self.assertIn("AABCP3322K", resp.answer)
        self.assertNotIn("Verified values", resp.answer)
        self.assertIn("Details for this step:", resp.answer)

    def test_12_missing_brand_name_is_http_422(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            set_workspace_store(WorkspaceStore(Path(tmp) / "missing_brand.db"))
            try:
                api = TestClient(app)
                resp = api.post(
                    "/api/v1/browser/sessions/start",
                    json={"portal_type": "udyam_msme"},
                )
            finally:
                set_workspace_store(None)
        self.assertEqual(resp.status_code, 422)
        body = resp.json()
        self.assertIn("detail", body)
        self.assertNotIn("session_id", body)

    def test_playbooks_have_plain_titles_and_no_forbidden_jargon(self) -> None:
        playbooks = list_portal_playbooks()
        titles = {p.portal_type: p.title for p in playbooks}
        self.assertEqual(titles[BrowserPortalType.UDYAM_MSME], "Free Udyam registration")
        self.assertEqual(titles[BrowserPortalType.GST_REG01], "GST registration")
        self.assertEqual(titles[BrowserPortalType.TRADEMARK_SEARCH], "Trademark search")
        self.assertEqual(
            titles[BrowserPortalType.GST_GSTR2B_DOWNLOAD], "Download your GST credit file"
        )
        self.assertEqual(titles[BrowserPortalType.CUSTOM_WEBSITE], "Another website")
        dumped = "\n".join(p.model_dump_json() for p in playbooks)
        for bad in SAMPLE_STRINGS:
            self.assertNotIn(bad, dumped)

    def test_13_custom_website_does_not_promise_a_typed_address_is_safe(self) -> None:
        plan = _plan(
            BrowserSessionStartRequest(
                portal_type=BrowserPortalType.CUSTOM_WEBSITE,
                brand_name="Glow Labs",
                custom_url="https://gst-gov-login.example.com",
            )
        )
        strings = _string_values(plan.model_dump(mode="json"))
        self.assertTrue(strings)
        for text in strings:
            self.assertNotIn("secure", text.lower())
            self.assertNotIn("safe", text.lower())
        preflight = plan.steps[0]
        self.assertEqual(
            preflight.plain_english_instruction,
            "The guide opens gst-gov-login.example.com. Go on only if this is the right address.",
        )
        self.assertEqual(preflight.dead_end_tip, "Government websites end in .gov.in.")

    def test_14_state_names_validation_and_other_guides(self) -> None:
        kerala = _plan(
            BrowserSessionStartRequest(
                portal_type=BrowserPortalType.GST_REG01,
                brand_name="Glow Labs",
                state_code="KL",
            )
        )
        self.assertEqual(kerala.session_status, "ready_to_prefill")
        self.assertEqual(_field(kerala, "state").value, "Kerala")

        for bad_state in ("", "ZZ"):
            with self.subTest(bad_state=bad_state):
                blocked = _plan(
                    BrowserSessionStartRequest(
                        portal_type=BrowserPortalType.GST_REG01,
                        brand_name="Glow Labs",
                        state_code=bad_state,
                    )
                )
                self.assertEqual(blocked.session_status, "preflight_blocked")
                self.assertEqual(blocked.safe_end_state.value, "hard_integrity_block")
                self.assertEqual(blocked.plain_english_summary, "Choose your state in Setup first.")
                self.assertIn("MISSING_STATE", {e.code for e in blocked.exceptions})

        udyam = _plan(
            BrowserSessionStartRequest(
                portal_type=BrowserPortalType.UDYAM_MSME,
                brand_name="Glow Labs",
                state_code="",
            )
        )
        self.assertNotEqual(udyam.session_status, "preflight_blocked")
        self.assertEqual(udyam.total_steps, 5)

    def test_15_playbook_official_urls_exact(self) -> None:
        playbooks = list_portal_playbooks()
        urls = {
            p.portal_url
            for p in playbooks
            if p.portal_type != BrowserPortalType.CUSTOM_WEBSITE
        }
        self.assertEqual(
            urls,
            {
                "https://udyamregistration.gov.in/",
                "https://reg.gst.gov.in/registration/",
                "https://tmrsearch.ipindia.gov.in/tmrpublicsearch/",
                "https://services.gst.gov.in/services/login",
            },
        )
        udyam = _plan(
            BrowserSessionStartRequest(
                portal_type=BrowserPortalType.UDYAM_MSME,
                brand_name="Glow Labs",
            )
        )
        self.assertEqual(udyam.portal_url, "https://udyamregistration.gov.in/")
        trademark = _plan(
            BrowserSessionStartRequest(
                portal_type=BrowserPortalType.TRADEMARK_SEARCH,
                brand_name="Glow Labs",
            )
        )
        self.assertEqual(
            trademark.portal_url, "https://tmrsearch.ipindia.gov.in/tmrpublicsearch/"
        )

    def test_16_udyam_official_page_step_texts(self) -> None:
        expected_tips = {
            EntityType.PROPRIETORSHIP: "Use the owner's Aadhaar. The phone must be linked to it.",
            EntityType.PARTNERSHIP: (
                "Use the Aadhaar of the managing partner. The phone must be linked to it."
            ),
            EntityType.PRIVATE_LIMITED: (
                "Use the Aadhaar of the person who signs for the company. "
                "The company's GST number is needed too."
            ),
            EntityType.OPC: (
                "Use the Aadhaar of the person who signs for the company. "
                "The company's GST number is needed too."
            ),
            EntityType.LLP: (
                "Use the Aadhaar of the person who signs for the company. "
                "The company's GST number is needed too."
            ),
        }
        for entity_type, expected_tip in expected_tips.items():
            with self.subTest(entity_type=entity_type.value):
                plan = _plan(
                    BrowserSessionStartRequest(
                        portal_type=BrowserPortalType.UDYAM_MSME,
                        brand_name="Glow Labs",
                        entity_type=entity_type,
                    )
                )
                gate = _step(plan, "udyam_aadhaar_gate")
                self.assertEqual(
                    gate.plain_english_instruction,
                    "Open the website and choose New Registration. Type your Aadhaar number "
                    "and your name as printed on it, ask for the OTP and type it in.",
                )
                self.assertEqual(gate.dead_end_tip, expected_tip)
        nic_step = _step(
            _plan(
                BrowserSessionStartRequest(
                    portal_type=BrowserPortalType.UDYAM_MSME,
                    brand_name="Glow Labs",
                )
            ),
            "udyam_nic_prefill",
        )
        self.assertEqual(
            nic_step.plain_english_instruction,
            "Copy these details into the form and answer the other questions there: "
            "address, bank account and how many people work for you.",
        )

    def test_17_trademark_official_page_step_texts(self) -> None:
        playbook = next(
            p for p in list_portal_playbooks() if p.portal_type == BrowserPortalType.TRADEMARK_SEARCH
        )
        self.assertEqual(
            playbook.hard_human_gates[0],
            "Logging in with an OTP to your e-mail or phone",
        )
        plan = _plan(
            BrowserSessionStartRequest(
                portal_type=BrowserPortalType.TRADEMARK_SEARCH,
                brand_name="Glow Labs",
                category="skincare_cosmetics",
            )
        )
        prefill = _step(plan, "tm_search_prefill")
        self.assertEqual(
            prefill.plain_english_instruction,
            "Open the search page and log in with an OTP to your e-mail or phone. "
            "Then choose the Phonetic search and copy these details.",
        )
        results = _step(plan, "tm_search_captcha_gate")
        self.assertEqual(results.human_gate_reason, "Only you can do this step.")
        self.assertEqual(
            results.plain_english_instruction,
            "Press Search. Look for names that look or sound like yours.",
        )
        texts = _string_values(plan.model_dump(mode="json")) + _string_values(
            playbook.model_dump(mode="json")
        )
        for text in texts:
            self.assertNotIn("picture code", text.lower())

    def test_18_gst_registration_papers_allow_later_bank_proof(self) -> None:
        for entity_type in (EntityType.PROPRIETORSHIP, EntityType.PRIVATE_LIMITED):
            with self.subTest(entity_type=entity_type.value):
                plan = _plan(
                    BrowserSessionStartRequest(
                        portal_type=BrowserPortalType.GST_REG01,
                        brand_name="Glow Labs",
                        state_code="KL",
                        entity_type=entity_type,
                    )
                )
                papers = plan.steps[0].plain_english_instruction
                self.assertIn(
                    "a bank statement or cancelled cheque (you can add it later)", papers
                )

    def test_19_walk_all_five_guides_over_api(self) -> None:
        gstin = _valid_gstin("32", "AABPP3322K")
        base_payload: dict[str, Any] = {
            "brand_name": "Glow Labs",
            "brand_gstin": gstin,
            "state_code": "KL",
            "entity_type": "proprietorship",
            "category": "skincare_cosmetics",
            "activity_model": "in_house_manufacturing",
            "district": "Ernakulam",
            "legal_name_pan": "GLOW LABS",
            "email": "founder@glowlabs.in",
            "mobile": "9847012345",
        }
        forbidden = ("undefined", "None", "Human Gate", "Pre-", "portal")
        with tempfile.TemporaryDirectory() as tmp:
            store = WorkspaceStore(Path(tmp) / "walk_all_guides.db")
            set_workspace_store(store)
            set_browser_runtime(None)
            try:
                api = TestClient(app)
                for ptype in BrowserPortalType:
                    with self.subTest(portal_type=ptype.value):
                        payload = dict(base_payload)
                        payload["portal_type"] = ptype.value
                        if ptype == BrowserPortalType.CUSTOM_WEBSITE:
                            payload["custom_url"] = "https://example.com"
                            payload["custom_goal"] = "Check my bills"
                        if ptype == BrowserPortalType.GST_GSTR2B_DOWNLOAD:
                            payload["return_period"] = "022027"

                        collected: list[Any] = []
                        response = api.post("/api/v1/browser/sessions/start", json=payload)
                        self.assertIn(response.status_code, (200, 422))
                        body = response.json()
                        collected.append(body)
                        state = body.get("result", body)
                        sid = state["session_id"]
                        self.assertNotEqual(state["session_status"], "preflight_blocked")
                        guard = 0
                        while state["session_status"] != "completed" and guard < 10:
                            guard += 1
                            current = state["steps"][state["current_step_index"]]
                            confirmed = current["kind"] == "human_gate"
                            response = api.post(
                                f"/api/v1/browser/sessions/{sid}/advance",
                                json={"human_gate_confirmed": confirmed},
                            )
                            self.assertIn(response.status_code, (200, 422))
                            body = response.json()
                            collected.append(body)
                            state = body.get("result", body)
                        self.assertEqual(state["session_status"], "completed")
                        self.assertEqual(state["safe_end_state"], "auto_verified")
                        self.assertEqual(
                            state["plain_english_summary"],
                            f"All done: {state['portal_title']}.",
                        )
                        strings = _string_values(collected)
                        self.assertTrue(strings)
                        for text in strings:
                            for bad in forbidden:
                                self.assertNotIn(bad, text, f"{ptype.value} leaked {bad!r}")
            finally:
                set_workspace_store(None)

    def test_20_frontend_panel_source_requirements(self) -> None:
        panel = (
            ROOT / "frontend" / "src" / "components" / "BrowserCopilotPanel.tsx"
        ).read_text(encoding="utf-8")
        self.assertIn("session.steps[0]", panel)
        self.assertIn("session.current_step_index === 1", panel)
        self.assertIn("Step {activeStep.step_index} of {session.total_steps - 1}", panel)
        self.assertNotIn("{session.total_steps}", panel)
        self.assertIn("Let Lemon open the website and type your details", panel)
        self.assertIn(
            "You watch every step. You log in, type OTPs and submit yourself.", panel
        )
        self.assertIn('HStack hAlign="between" vAlign="center" wrap="wrap"', panel)
        self.assertIn("Copied", panel)
        self.assertIn("clearTimeout", panel)
        self.assertIn("Lemon could not open a browser window", panel)
        self.assertIn(
            "Open the website yourself and follow the steps here.", panel
        )
        self.assertIn("live_browser_active", panel)


if __name__ == "__main__":
    unittest.main()
