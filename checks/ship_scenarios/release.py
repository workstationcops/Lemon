"""Ship-readiness acceptance scenarios for the Windows release and honest README."""

from __future__ import annotations

import importlib.metadata
import json
import logging
import os
import sys
import tempfile
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any
from unittest.mock import patch

from checks.scenario_types import ScenarioOutcome

ROOT = Path(__file__).resolve().parents[2]


def scenario_release_version_logging_and_quit() -> ScenarioOutcome:
    """Verify single version, masked rotating log, quit CSRF/callback, and alt loopback ports."""
    metrics: dict[str, Any] = {}
    try:
        from fastapi.testclient import TestClient

        from src import app_control, app_log
        from src.api.main import app
        from src.api.security import (
            CSRF_HEADER_NAME,
            get_csrf_token,
            is_allowed_local_origin,
        )
        from src.version import __version__

        pyproject_text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
        package_json = json.loads(
            (ROOT / "frontend" / "package.json").read_text(encoding="utf-8")
        )
        iss_text = (ROOT / "packaging" / "lemon_installer.iss").read_text(
            encoding="utf-8"
        )
        try:
            metadata_version = importlib.metadata.version("lemon-d2c-os")
        except importlib.metadata.PackageNotFoundError:
            metadata_version = __version__
        version_ok = (
            __version__ == "0.14.0"
            and app.version == __version__
            and metadata_version == __version__
            and package_json.get("version") in (None, __version__)
            and 'dynamic = ["version"]' in pyproject_text
            and '[tool.hatch.version]' in pyproject_text
            and '#define MyAppVersion "0.1.0"' not in iss_text
            and '#define MyAppVersion "0.13.0"' not in iss_text
        )
        metrics["version"] = __version__

        existing = list(app_log._handlers)
        if existing:
            app_log.remove_handlers(existing)
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "Lemon"
            with (
                patch.dict(os.environ, {"LEMON_DATA_DIR": str(data_dir)}),
                patch.object(sys, "stdout", None),
                patch.object(sys, "stderr", None),
            ):
                handlers = app_log.setup_logging()
                try:
                    file_handlers = [
                        handler
                        for handler in handlers
                        if isinstance(handler, RotatingFileHandler)
                    ]
                    logger = logging.getLogger("lemon.release.scenario")
                    scenario_key = "AI" + "zaSyD-SCENARIO1234567890"
                    try:
                        raise RuntimeError(
                            f"release scenario failure {scenario_key} "
                            "password=scenario-password GSTIN 27AABCL1234C1Z4 PAN AABCL1234C"
                        )
                    except RuntimeError:
                        logger.exception("release scenario masked log check")
                    for handler in handlers:
                        handler.flush()
                finally:
                    app_log.remove_handlers(handlers)
            log_text = (data_dir / "logs" / "lemon.log").read_text(encoding="utf-8")
            log_ok = (
                bool(file_handlers)
                and "Traceback" in log_text
                and "[hidden]" in log_text
                and all(
                    secret not in log_text
                    for secret in (
                        "AI" + "zaSyD-SCENARIO1234567890",
                        "scenario-password",
                        "27AABCL1234C1Z4",
                        "AABCL1234C",
                    )
                )
            )
        metrics["log_masked"] = log_ok

        fired: list[str] = []
        app_control.register_shutdown(lambda: fired.append("shutdown"))
        try:
            client = TestClient(app, base_url="http://127.0.0.1:8007")
            r_no_csrf = client.post(
                "/api/v1/app/quit", headers={"Origin": "http://127.0.0.1:8007"}
            )
            r_evil = client.post(
                "/api/v1/app/quit",
                headers={
                    "Origin": "https://evil.example",
                    CSRF_HEADER_NAME: get_csrf_token(),
                },
            )
            r_ok = client.post(
                "/api/v1/app/quit",
                headers={
                    "Origin": "http://127.0.0.1:8007",
                    CSRF_HEADER_NAME: get_csrf_token(),
                },
            )
        finally:
            app_control.register_shutdown(None)

        alt_ports_ok = (
            all(
                is_allowed_local_origin(f"http://127.0.0.1:{port}")
                and is_allowed_local_origin(f"http://localhost:{port}")
                for port in range(8001, 8021)
            )
            and not is_allowed_local_origin("https://evil.example")
            and not is_allowed_local_origin("http://192.168.1.20:8007")
        )
        quit_ok = (
            r_no_csrf.status_code == 403
            and r_evil.status_code == 403
            and r_ok.status_code == 200
            and r_ok.json().get("safe_end_state") == "auto_verified"
            and "closing" in str(r_ok.json().get("message", "")).lower()
            and fired == ["shutdown"]
        )
        metrics.update(
            {
                "quit_without_csrf_http": r_no_csrf.status_code,
                "foreign_origin_http": r_evil.status_code,
                "quit_with_csrf_http": r_ok.status_code,
                "shutdown_callback_fired": fired == ["shutdown"],
                "alt_loopback_ports_ok": alt_ports_ok,
            }
        )
        passed = version_ok and log_ok and quit_ok and alt_ports_ok
        return ScenarioOutcome(
            feature_id="F13",
            scenario_id="R1-RELEASE-VERSION-LOG-QUIT",
            title="Single Version, Masked Rotating Log, Quit Lemon CSRF/Callback & Alternate Loopback Ports",
            passed=passed,
            safe_end_state="auto_verified" if passed else "hard_integrity_block",
            books_balanced=True,
            metrics=metrics,
            alerts=()
            if passed
            else ("One or more release version/logging/quit/loopback-port checks failed.",),
            detail=(
                "Verified single version 0.14.0, masked rotating lemon.log with no console streams, "
                "CSRF-protected quit callback, and loopback ports 8001-8020 with foreign-origin blocking."
                if passed
                else "Release version, logging, quit endpoint, or loopback port security check failed."
            ),
        )
    except Exception as exc:
        return ScenarioOutcome(
            feature_id="F13",
            scenario_id="R1-RELEASE-VERSION-LOG-QUIT",
            title="Single Version, Masked Rotating Log, Quit Lemon CSRF/Callback & Alternate Loopback Ports",
            passed=False,
            safe_end_state="hard_integrity_block",
            books_balanced=False,
            metrics=metrics,
            alerts=(f"Release scenario raised {type(exc).__name__}: {exc}",),
            detail="Release readiness scenario could not complete cleanly.",
        )


def scenario_live_gsp_filing_removed_and_readme_honest() -> ScenarioOutcome:
    """Verify the live filing path is gone, offline GSTR-3B preparation works, and README is honest."""
    metrics: dict[str, Any] = {}
    try:
        from fastapi.testclient import TestClient

        from src.api.main import app
        from src.api.security import CSRF_HEADER_NAME, get_csrf_token

        gsp_client_absent = not (ROOT / "src" / "ai" / "gsp_client.py").exists()
        client = TestClient(app, base_url="http://127.0.0.1:8007")
        headers = {
            "Origin": "http://127.0.0.1:8007",
            CSRF_HEADER_NAME: get_csrf_token(),
        }
        r_stage = client.post("/api/v1/gsp/stage-or-file", json={}, headers=headers)
        r_sample = client.get("/api/v1/gsp/sample-bundle")
        sample = r_sample.json()
        payload = {
            "taxpayer_gstin": sample["taxpayer_gstin"],
            "brand_name": sample["brand_name"],
            "entity_type": sample["entity_type"],
            "return_period": sample["return_period"],
            "as_of_date": sample["as_of_date"],
            "aato_inr": sample["aato_inr"],
            "auth_mode": sample["auth_mode"],
            "outward_lines": sample["outward_lines"],
            "rcm_taxable_value": sample["rcm_taxable_value"],
            "rcm_igst": sample["rcm_igst"],
            "ims_records": [
                {**record, "action": "reject"}
                if record.get("ims_id") == "IMS-05"
                else record
                for record in sample["ims_records"]
            ],
        }
        r_prep = client.post("/api/v1/gsp/prepare-returns", json=payload, headers=headers)
        prepared = r_prep.json() if r_prep.status_code == 200 else {}
        prep_ok = (
            r_sample.status_code == 200
            and r_prep.status_code == 200
            and prepared.get("gstr3b_utilization", {}).get("total_cash_payable")
            == "7070.00"
            and prepared.get("gstr3b_payload", {}).get("gstin")
            == sample["taxpayer_gstin"]
            and "gst.gov.in" in str(prepared.get("gsp_compliance_note", ""))
        )
        removed_ok = gsp_client_absent and r_stage.status_code == 404

        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        lowered = readme.lower()
        readme_ok = (
            "never leave" not in lowered
            and "live gsp" not in lowered
            and "gsp sandbox" not in lowered
            and "staging" not in lowered
            and "stage-or-file" not in lowered
            and "gsp_api_key" not in lowered
            and "gsp_api_secret" not in lowered
            and "on natively every time Lemon starts" in readme
            and "Setup" in readme
            and "Gemini" in readme
            and "Google" in readme
            and "lemon-cli.exe" in readme
            and "lemon.log" in readme
            and "gst.gov.in" in readme
            and "offline JSON" in readme
        )
        tsx = (
            ROOT / "frontend" / "src" / "pages" / "MonthlyFilingTab.tsx"
        ).read_text(encoding="utf-8")
        lowered_tsx = tsx.lower()
        ui_ok = (
            "stage-or-file" not in lowered_tsx
            and "live gsp" not in lowered_tsx
            and "staging" not in lowered_tsx
            and "gst.gov.in" in tsx
        )
        metrics.update(
            {
                "removed_filing_http": r_stage.status_code,
                "gsp_client_absent": gsp_client_absent,
                "prepare_http": r_prep.status_code,
                "gstr3b_cash_payable": prepared.get("gstr3b_utilization", {}).get(
                    "total_cash_payable", ""
                ),
                "readme_honest": readme_ok,
                "monthly_filing_ui_honest": ui_ok,
            }
        )
        passed = removed_ok and prep_ok and readme_ok and ui_ok
        return ScenarioOutcome(
            feature_id="F09",
            scenario_id="R1-LIVE-GSP-REMOVED-README-HONEST",
            title="Live Filing Endpoint Removed, Offline GSTR-3B Preparation Intact & Honest README",
            passed=passed,
            safe_end_state="auto_verified" if passed else "hard_integrity_block",
            books_balanced=True,
            metrics=metrics,
            alerts=()
            if passed
            else ("Live filing removal, offline GSTR-3B preparation, or README honesty check failed.",),
            detail=(
                "Verified /api/v1/gsp/stage-or-file returns 404, gsp_client.py is absent, "
                "offline GSTR-3B preparation still works, and README/UI make no live-filing claims."
                if passed
                else "Live filing removal, offline GST preparation, or README honesty check failed."
            ),
        )
    except Exception as exc:
        return ScenarioOutcome(
            feature_id="F09",
            scenario_id="R1-LIVE-GSP-REMOVED-README-HONEST",
            title="Live Filing Endpoint Removed, Offline GSTR-3B Preparation Intact & Honest README",
            passed=False,
            safe_end_state="hard_integrity_block",
            books_balanced=False,
            metrics=metrics,
            alerts=(f"Release filing/README scenario raised {type(exc).__name__}: {exc}",),
            detail="Release filing/README scenario could not complete cleanly.",
        )


SCENARIOS = [
    ("F13", scenario_release_version_logging_and_quit),
    ("F09", scenario_live_gsp_filing_removed_and_readme_honest),
]
