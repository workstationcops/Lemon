"""Ship-readiness scenario: a skincare brand follows the website guide cleanly."""

from __future__ import annotations

import tempfile
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from checks.scenario_types import ScenarioOutcome
from src.api.main import app, set_browser_runtime, set_workspace_store
from src.db.store import WorkspaceStore
from src.engine.gst import validate_gstin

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


def _valid_gstin() -> str:
    base = "29AABCP3322K1Z"
    for last in "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ":
        candidate = f"{base}{last}"
        if validate_gstin(candidate).valid:
            return candidate
    raise RuntimeError("Could not build a valid GSTIN")


def _field_value(session: dict[str, Any], field_key: str) -> str:
    for step in session.get("steps", []):
        for field in step.get("fields_to_fill", []):
            if field.get("field_key") == field_key:
                return str(field.get("value", ""))
    return ""


def _dumped(session: dict[str, Any]) -> str:
    return str(session)


def scenario_skincare_brand_web_guide() -> ScenarioOutcome:
    scenario_id = "F07-S7"
    title = "Website guide: skincare brand derives PAN/NIC and opens GSTR-2B for February 2027"
    gstin = _valid_gstin()
    metrics: dict[str, Any] = {}
    try:
        with tempfile.TemporaryDirectory() as tmp:
            store = WorkspaceStore(Path(tmp) / "web_guide_ship.db")
            set_workspace_store(store)
            set_browser_runtime(None)
            try:
                api = TestClient(app)
                start_udyam = api.post(
                    "/api/v1/browser/sessions/start",
                    json={
                        "portal_type": "udyam_msme",
                        "brand_name": "Glow Labs",
                        "brand_gstin": gstin,
                        "category": "skincare_cosmetics",
                        "activity_model": "contract_job_work_own_design",
                    },
                )
                self_ok = start_udyam.status_code == 422
                state = start_udyam.json().get("result", {})
                sid = str(state.get("session_id", ""))
                pan_value = _field_value(state, "pan_number")
                nic_value = _field_value(state, "primary_nic_code")
                pan_ok = pan_value == gstin[2:12]
                nic_ok = bool(nic_value) and nic_value.startswith("20237") and "14101" not in nic_value
                summaries: list[str] = [str(state.get("plain_english_summary", ""))]

                r = api.post(
                    f"/api/v1/browser/sessions/{sid}/advance",
                    json={"human_gate_confirmed": True},
                )
                state_next = r.json().get("result", {})
                summaries.append(str(state_next.get("plain_english_summary", "")))
                r = api.post(f"/api/v1/browser/sessions/{sid}/advance", json={})
                state_next = r.json().get("result", {})
                summaries.append(str(state_next.get("plain_english_summary", "")))
                r = api.post(f"/api/v1/browser/sessions/{sid}/advance", json={})
                state_next = r.json().get("result", {})
                summaries.append(str(state_next.get("plain_english_summary", "")))
                r_done = api.post(
                    f"/api/v1/browser/sessions/{sid}/advance",
                    json={"human_gate_confirmed": True},
                )
                done_state = r_done.json()
                summaries_ok = summaries == [
                    "Free Udyam registration: step 1 of 4.",
                    "Free Udyam registration: step 2 of 4.",
                    "Free Udyam registration: step 3 of 4.",
                    "Free Udyam registration: step 4 of 4.",
                ]
                completion_ok = (
                    r_done.status_code == 200
                    and done_state.get("session_status") == "completed"
                    and done_state.get("safe_end_state") == "auto_verified"
                    and done_state.get("plain_english_summary")
                    == "All done: Free Udyam registration."
                )
                dumped_udyam = _dumped(state) + _dumped(done_state) + " ".join(summaries)

                g2b_start = api.post(
                    "/api/v1/browser/sessions/start",
                    json={
                        "portal_type": "gst_gstr2b_download",
                        "brand_name": "Glow Labs",
                        "brand_gstin": gstin,
                        "return_period": "022027",
                    },
                )
                g2b_state = g2b_start.json().get("result", {})
                g2b_dump = str(g2b_state)
                g2b_ok = (
                    g2b_start.status_code == 422
                    and "February 2027" in g2b_dump
                    and "14 March 2027" in g2b_dump
                    and "2026-27" in g2b_dump
                    and "Jan-Mar" in g2b_dump
                )
                combined = dumped_udyam + g2b_dump
                clean_ok = all(bad not in combined for bad in SAMPLE_STRINGS)

                passed = (
                    self_ok
                    and pan_ok
                    and nic_ok
                    and summaries_ok
                    and completion_ok
                    and g2b_ok
                    and clean_ok
                )
                metrics = {
                    "pan_matches_gstin": pan_ok,
                    "skincare_nic_ok": nic_ok,
                    "udyam_step_summaries_ok": summaries_ok,
                    "udyam_completed": completion_ok,
                    "gstr2b_period_ok": g2b_ok,
                    "no_sample_values": clean_ok,
                }
            finally:
                set_workspace_store(None)
    except Exception as exc:
        return ScenarioOutcome(
            feature_id="F07",
            scenario_id=scenario_id,
            title=title,
            passed=False,
            safe_end_state="hard_integrity_block",
            books_balanced=True,
            metrics={"error": f"{type(exc).__name__}: {exc}"},
            alerts=(),
            detail=f"{type(exc).__name__}: {exc}",
        )
    return ScenarioOutcome(
        feature_id="F07",
        scenario_id=scenario_id,
        title=title,
        passed=passed,
        safe_end_state="auto_verified" if passed else "hard_integrity_block",
        books_balanced=True,
        metrics=metrics,
        alerts=(),
        detail=(
            "Skincare brand derived PAN from GSTIN, got NIC 20237, walked the Udyam guide to "
            "completion and opened the GSTR-2B guide for February 2027 with no sample values."
            if passed
            else "Website guide scenario failed one or more PAN/NIC/period/cleanliness checks."
        ),
    )


SCENARIOS = [
    ("F07", scenario_skincare_brand_web_guide),
]
