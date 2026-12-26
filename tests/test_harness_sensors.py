"""Tests for AST harness sensors, secret hygiene, handoff state, and offline evals."""

import json
import tempfile
import unittest
from pathlib import Path

from checks.evals.runner import run_evals
from checks.feature_acceptance import run_feature_acceptance
from checks.lint_ai_boundary import find_ai_boundary_violations
from checks.lint_decimal_money import find_decimal_money_violations
from checks.lint_secret_hygiene import find_secret_violations
from checks.validate_handoff_state import validate_handoff
from src.ai.gateway import AIGateway


class TestHarnessSensors(unittest.TestCase):
    def test_repo_sensors_clean(self) -> None:
        root = Path(__file__).resolve().parents[1]
        self.assertEqual(find_ai_boundary_violations(root / "src"), [])
        self.assertEqual(find_decimal_money_violations(root), [])
        self.assertEqual(find_secret_violations(root), [])
        self.assertEqual(validate_handoff(root), [])

    def test_ai_boundary_sensor_catches_synthetic_violations(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src_root = Path(tmp) / "src"
            (src_root / "engine").mkdir(parents=True)
            (src_root / "ai").mkdir(parents=True)
            (src_root / "db").mkdir(parents=True)
            (src_root / "schemas").mkdir(parents=True)
            (src_root / "db" / "repos").mkdir(parents=True)
            (src_root / "engine" / "bad_tax.py").write_text(
                "import httpx\nfrom src.ai import gateway\n", encoding="utf-8"
            )
            (src_root / "ai" / "bad_ai.py").write_text(
                "from src.engine import gst\n", encoding="utf-8"
            )
            (src_root / "db" / "bad_db.py").write_text(
                "from src.ai import founder_chat\n", encoding="utf-8"
            )
            (src_root / "schemas" / "bad_schema.py").write_text(
                "from src.ai import gateway\nimport httpx\n", encoding="utf-8"
            )
            (src_root / "schema.py").write_text(
                "from src.ai import founder_chat\n", encoding="utf-8"
            )
            (src_root / "db" / "repos" / "bad_nested.py").write_text(
                "from ...ai import gateway\n", encoding="utf-8"
            )
            violations = find_ai_boundary_violations(src_root)
            self.assertEqual(len(violations), 8)

    def test_ai_boundary_sensor_catches_network_and_browser_clients(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src_root = Path(tmp) / "src"
            (src_root / "engine").mkdir(parents=True)
            (src_root / "api").mkdir(parents=True)
            (src_root / "ai").mkdir(parents=True)
            (src_root / "ingest").mkdir(parents=True)
            (src_root / "engine" / "bad_net.py").write_text(
                "import urllib\n"
                "import urllib.request\n"
                "from urllib.request import urlopen\n"
                "from urllib import request\n"
                "import urllib3\n"
                "import playwright\n"
                "from playwright.sync_api import sync_playwright\n"
                "from http import client\n"
                "import aiohttp\n",
                encoding="utf-8",
            )
            (src_root / "api" / "bad_api.py").write_text(
                "from urllib.parse import urlparse, quote\n"
                "import urllib.parse\n",
                encoding="utf-8",
            )
            (src_root / "ai" / "ok_ai.py").write_text(
                "from playwright.sync_api import sync_playwright\n"
                "from urllib.request import urlopen\n",
                encoding="utf-8",
            )
            (src_root / "ingest" / "bad_ingest.py").write_text(
                "from src.ai import bill_extractor\n", encoding="utf-8"
            )
            violations = find_ai_boundary_violations(src_root)
            forbidden_lines = [v for v in violations if "bad_net.py" in v]
            self.assertEqual(len(forbidden_lines), 9)
            self.assertEqual([v for v in violations if "bad_api.py" in v], [])
            self.assertEqual([v for v in violations if "ok_ai.py" in v], [])
            ingest_violations = [v for v in violations if "bad_ingest.py" in v]
            self.assertEqual(len(ingest_violations), 1)
            self.assertIn("forbidden in engine/export/db/schemas/ingest", ingest_violations[0])

    def test_decimal_money_sensor_catches_synthetic_floats(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "src" / "engine").mkdir(parents=True)
            (root / "src" / "db").mkdir(parents=True)
            (root / "src" / "schemas").mkdir(parents=True)
            (root / "src" / "db" / "repos").mkdir(parents=True)
            (root / "src" / "ingest").mkdir(parents=True)
            (root / "src" / "api" / "routers").mkdir(parents=True)
            (root / "src" / "engine" / "bad_math.py").write_text(
                "x = float('1.5')\ny = 0.18\n", encoding="utf-8"
            )
            (root / "src" / "db" / "bad_db.py").write_text(
                "timeout = 10.0\n", encoding="utf-8"
            )
            (root / "src" / "schemas" / "bad_schema.py").write_text(
                "x = float('2.5')\ny = 0.05\n", encoding="utf-8"
            )
            (root / "src" / "schema.py").write_text(
                "rate = 0.18\n", encoding="utf-8"
            )
            (root / "src" / "db" / "repos" / "bad_nested.py").write_text(
                "ratio = float('1.0')\n", encoding="utf-8"
            )
            (root / "src" / "ingest" / "bad_ingest.py").write_text(
                "qty = float('1.0')\n", encoding="utf-8"
            )
            (root / "src" / "api" / "routers" / "bad_api.py").write_text(
                "timeout = 15.0\n", encoding="utf-8"
            )
            violations = find_decimal_money_violations(root)
            self.assertEqual(len(violations), 9)

    def test_evals_pass_pow_3_zero_regressions(self) -> None:
        root = Path(__file__).resolve().parents[1]
        handoff = json.loads((root / "handoff_state.json").read_text(encoding="utf-8"))
        min_cases = int(handoff["regression_locks"]["min_locked_cases"])
        report = run_evals(k=3, enforce_lock=True)
        self.assertGreaterEqual(report.total_cases, min_cases)
        self.assertEqual(report.pass_at_1, 1.0)
        self.assertEqual(report.pass_pow_k, 1.0)
        self.assertEqual(report.safe_end_state_rate, 1.0)
        self.assertEqual(report.regressions, [])

    def test_feature_acceptance_and_judge_pass_and_catch_defects(self) -> None:
        gateway = AIGateway(offline_mode=True)
        outcomes, verdict = run_feature_acceptance(gateway=gateway, write_report=False)
        self.assertGreaterEqual(len(outcomes), 4)
        self.assertEqual([(o.scenario_id, o.detail) for o in outcomes if not o.passed], [])
        self.assertEqual(verdict.verdict, "PASS")

        bad_dossier = {
            "scenarios": [
                {
                    "scenario_id": "SYNTH-FAIL",
                    "passed": False,
                    "safe_end_state": "invalid_state",
                    "books_balanced": False,
                    "alerts": [""],
                    "detail": "Synthetic broken scenario",
                }
            ]
        }
        bad_verdict = gateway.review_harness_dossier(bad_dossier)
        self.assertEqual(bad_verdict.verdict, "FAIL")
        self.assertGreaterEqual(len(bad_verdict.findings), 4)


if __name__ == "__main__":
    unittest.main()
