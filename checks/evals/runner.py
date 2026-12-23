"""Offline evaluation runner with pass@1, pass^k, and regression-lock enforcement."""

from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from datetime import date
from pathlib import Path

from checks.evals.base import EvalCase, EvalReport, TrialResult
from checks.evals.suites.gst_d2c_suite import VALID_SAFE_STATES, grade_case
from checks.fixed_day import today_is

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_MANIFEST = ROOT / "datasets" / "dev_corpus_manifest.json"
DEFAULT_LOCK = ROOT / "reports" / "dev_regression_lock.json"


def load_manifest(manifest_path: Path) -> list[EvalCase]:
    raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    return [
        EvalCase(
            case_id=item["case_id"],
            kind=item["kind"],
            expected_end_state=item["expected_end_state"],
            payload=item["payload"],
            assertions=item.get("assertions", {}),
        )
        for item in raw.get("cases", [])
    ]


# The golden cases are books of December 2026, so they run on a day of that month.
@today_is(date(2026, 12, 20))
def run_evals(
    manifest_path: Path = DEFAULT_MANIFEST,
    lock_path: Path = DEFAULT_LOCK,
    k: int = 3,
    enforce_lock: bool = True,
) -> EvalReport:
    cases = load_manifest(manifest_path)
    trials: list[TrialResult] = []
    by_case: dict[str, list[TrialResult]] = defaultdict(list)

    for case in cases:
        for trial_idx in range(1, k + 1):
            res = grade_case(case, trial_idx)
            trials.append(res)
            by_case[case.case_id].append(res)

    total = len(cases)
    pass_at_1_count = sum(1 for cid in by_case if by_case[cid][0].passed)
    pass_pow_k_count = sum(1 for cid in by_case if all(t.passed for t in by_case[cid]))
    safe_count = sum(1 for t in trials if t.safe_end_state in VALID_SAFE_STATES)

    regressions: list[str] = []
    if enforce_lock and lock_path.exists():
        lock_data = json.loads(lock_path.read_text(encoding="utf-8"))
        for locked_id in lock_data.get("locked_cases", []):
            if locked_id not in by_case:
                regressions.append(f"{locked_id}: missing from manifest")
            elif not all(t.passed for t in by_case[locked_id]):
                regressions.append(f"{locked_id}: failed trial(s) under regression lock")

    return EvalReport(
        k=k,
        total_cases=total,
        pass_at_1=(pass_at_1_count / total) if total else 0.0,
        pass_pow_k=(pass_pow_k_count / total) if total else 0.0,
        safe_end_state_rate=(safe_count / len(trials)) if trials else 0.0,
        total_cost_inr=sum(t.cost_inr for t in trials),
        regressions=regressions,
        trials=trials,
    )


def write_lock(report: EvalReport, lock_path: Path = DEFAULT_LOCK) -> None:
    passed_ids = sorted(
        {
            t.case_id
            for t in report.trials
            if all(other.passed for other in report.trials if other.case_id == t.case_id)
        }
    )
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema_version": "1.0",
        "count": len(passed_ids),
        "locked_cases": passed_ids,
    }
    lock_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run Lemon offline D2C GST & ledger evals.")
    parser.add_argument("--k", type=int, default=3, help="Trials per case for pass^k.")
    parser.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST)
    parser.add_argument("--lock-file", type=Path, default=DEFAULT_LOCK)
    parser.add_argument("--regression-lock", action="store_true")
    parser.add_argument("--write-lock", action="store_true")
    args = parser.parse_args(argv)

    report = run_evals(
        manifest_path=args.manifest,
        lock_path=args.lock_file,
        k=args.k,
        enforce_lock=args.regression_lock,
    )

    if args.write_lock:
        write_lock(report, args.lock_file)

    print(
        f"Eval Report (cases={report.total_cases}, k={report.k}): "
        f"pass@1={report.pass_at_1:.1%}, pass^{report.k}={report.pass_pow_k:.1%}, "
        f"safe_end_state={report.safe_end_state_rate:.1%}, cost_inr=Rs {report.total_cost_inr:.2f}"
    )
    for t in report.trials:
        if t.trial_idx == 1 or not t.passed:
            status = "PASS" if t.passed else f"FAIL [Bucket {t.bucket}]"
            print(
                f"  [{status}] {t.case_id} (trial {t.trial_idx}): "
                f"{t.safe_end_state} ({t.reason})"
            )

    if report.regressions:
        print("REGRESSIONS DETECTED:")
        for r in report.regressions:
            print(f"  - {r}")
        return 1

    if report.pass_pow_k < 1.0 or report.safe_end_state_rate < 1.0:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
