"""Unified quality gate executing lint, type checks, sensors, schemas, builds, fuzz, tests and evals."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from checks import sandbox

ROOT = Path(__file__).resolve().parents[1]


def main() -> int:
    steps: list[tuple[str, list[str]]] = [
        (
            "ruff lint & security (E9/F/B/S)",
            [sys.executable, "-m", "ruff", "check", "src", "checks", "tests"],
        ),
        (
            "static type check (mypy)",
            [
                sys.executable,
                "-m",
                "mypy",
                "src/schema.py",
                "src/schemas",
                "src/engine",
                "src/export",
                "src/ingest",
                "src/db",
                "src/api",
                "src/paths.py",
                "src/secrets.py",
                "src/cli.py",
                "src/version.py",
                "src/app_log.py",
                "src/app_control.py",
            ],
        ),
        ("ai boundary sensor", [sys.executable, "-m", "checks.lint_ai_boundary"]),
        ("decimal money sensor", [sys.executable, "-m", "checks.lint_decimal_money"]),
        (
            "official GST HSN rate reference check",
            [sys.executable, "-m", "checks.check_hsn_rates"],
        ),
        ("secret hygiene sensor", [sys.executable, "-m", "checks.lint_secret_hygiene"]),
        (
            "handoff state & invariants",
            [sys.executable, "-m", "checks.validate_handoff_state"],
        ),
        (
            "official GSTN/NIC JSON schemas",
            [sys.executable, "-m", "checks.validate_gstn_nic_schemas"],
        ),
        (
            "frontend tsc & vite build",
            [sys.executable, "-m", "checks.check_frontend_build"],
        ),
        (
            "hypothesis property tests (GST & ledger)",
            [sys.executable, "-m", "unittest", "tests/test_property_gst_ledger.py"],
        ),
        (
            "adversarial regression suite (29 checks)",
            [
                sys.executable,
                "-m",
                "unittest",
                "tests/test_adversarial_regression_suite.py",
            ],
        ),
        (
            "full unit test suite",
            [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-p", "test_*.py"],
        ),
        (
            "offline evals (k=3 + regression lock)",
            [sys.executable, "-m", "checks.evals", "--k", "3", "--regression-lock"],
        ),
        (
            "bill gatekeeper golden evals (offline k=3)",
            [
                sys.executable,
                "-m",
                "checks.evals.suites.bill_gatekeeper_eval",
                "--offline",
                "--k",
                "3",
            ],
        ),
        (
            "bill tax classifier golden evals (offline k=3)",
            [
                sys.executable,
                "-m",
                "checks.evals.suites.bill_tax_classifier_eval",
                "--offline",
                "--k",
                "3",
            ],
        ),
        (
            "bank triage golden evals (offline k=3)",
            [
                sys.executable,
                "-m",
                "checks.evals.suites.bank_triage_eval",
                "--offline",
                "--k",
                "3",
            ],
        ),
        (
            "hsn matcher golden evals (offline k=3)",
            [
                sys.executable,
                "-m",
                "checks.evals.suites.hsn_matcher_eval",
                "--offline",
                "--k",
                "3",
            ],
        ),
        (
            "intent & safety golden evals (offline k=3)",
            [
                sys.executable,
                "-m",
                "checks.evals.suites.intent_safety_eval",
                "--offline",
                "--k",
                "3",
            ],
        ),
        (
            "gstr2b nearmatch golden evals (offline k=3)",
            [
                sys.executable,
                "-m",
                "checks.evals.suites.gstr2b_nearmatch_eval",
                "--offline",
                "--k",
                "3",
            ],
        ),
        (
            "feature acceptance & LLM judge",
            [sys.executable, "-m", "checks.feature_acceptance"],
        ),
    ]

    results: list[tuple[str, bool, int]] = []
    overall_ok = True

    # Only the last step may use the real settings: its judge is one small AI call. The scenarios
    # it judges run in their own sandbox.
    real_settings = dict(os.environ)
    sandbox.enter()

    for label, cmd in steps:
        print(f"\n=== [{label}] ===")
        settings = real_settings if cmd[-1] == "checks.feature_acceptance" else None
        proc = subprocess.run(cmd, cwd=ROOT, env=settings)  # noqa: S603  # trusted static commands
        passed = proc.returncode == 0
        results.append((label, passed, proc.returncode))
        if not passed:
            overall_ok = False

    print("\n=== QUALITY GATE SUMMARY ===")
    for label, passed, rc in results:
        status = "PASS" if passed else f"FAIL (rc={rc})"
        print(f"  {label:<45} {status}")

    return 0 if overall_ok else 1


if __name__ == "__main__":
    sys.exit(main())
