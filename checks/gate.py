"""Unified quality gate executing lint, AST sensors, handoff invariants, tests, evals, and judge."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main() -> int:
    steps: list[tuple[str, list[str]]] = [
        ("ruff lint", [sys.executable, "-m", "ruff", "check", "src", "checks", "tests"]),
        ("ai boundary sensor", [sys.executable, "-m", "checks.lint_ai_boundary"]),
        ("decimal money sensor", [sys.executable, "-m", "checks.lint_decimal_money"]),
        ("secret hygiene sensor", [sys.executable, "-m", "checks.lint_secret_hygiene"]),
        ("handoff state & invariants", [sys.executable, "-m", "checks.validate_handoff_state"]),
        (
            "unit tests",
            [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-p", "test_*.py"],
        ),
        (
            "offline evals (k=3 + regression lock)",
            [sys.executable, "-m", "checks.evals", "--k", "3", "--regression-lock"],
        ),
        (
            "feature acceptance & LLM judge",
            [sys.executable, "-m", "checks.feature_acceptance"],
        ),
    ]

    results: list[tuple[str, bool, int]] = []
    overall_ok = True

    for label, cmd in steps:
        print(f"\n=== [{label}] ===")
        proc = subprocess.run(cmd, cwd=ROOT)
        passed = proc.returncode == 0
        results.append((label, passed, proc.returncode))
        if not passed:
            overall_ok = False

    print("\n=== QUALITY GATE SUMMARY ===")
    for label, passed, rc in results:
        status = "PASS" if passed else f"FAIL (rc={rc})"
        print(f"  {label:<40} {status}")

    return 0 if overall_ok else 1


if __name__ == "__main__":
    sys.exit(main())
