"""Validate handoff_state.json, regression lock file, feature_list.json, and invariants."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REQUIRED_KEYS = {
    "schema_version",
    "autonomy_level",
    "global_invariants",
    "regression_locks",
    "active_stage",
    "graduation_policy",
}


def validate_handoff(root: Path = ROOT) -> list[str]:
    errors: list[str] = []
    handoff_path = root / "handoff_state.json"
    if not handoff_path.exists():
        return ["Missing handoff_state.json"]

    try:
        state = json.loads(handoff_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        return [f"Invalid handoff_state.json: {exc}"]

    missing = REQUIRED_KEYS - set(state.keys())
    if missing:
        errors.append(f"handoff_state.json missing required keys: {sorted(missing)}")

    # Verify feature_list.json is valid JSON.
    feature_path = root / "feature_list.json"
    if not feature_path.exists():
        errors.append("Missing feature_list.json")
    else:
        try:
            features = json.loads(feature_path.read_text(encoding="utf-8"))
            if not isinstance(features, dict) or "features" not in features:
                errors.append("feature_list.json must contain a 'features' list")
        except json.JSONDecodeError as exc:
            errors.append(f"Invalid feature_list.json: {exc}")

    # Verify regression lock file exists and satisfies min_locked_cases.
    reg_locks = state.get("regression_locks", {})
    lock_rel = reg_locks.get("lock_file", "reports/dev_regression_lock.json")
    min_cases = int(reg_locks.get("min_locked_cases", 1))
    lock_path = root / lock_rel
    if not lock_path.exists():
        errors.append(f"Missing regression lock file: {lock_rel}")
    else:
        try:
            lock_data = json.loads(lock_path.read_text(encoding="utf-8"))
            if int(lock_data.get("count", 0)) < min_cases:
                errors.append(
                    f"Regression lock {lock_rel} has count={lock_data.get('count')}, expected >= {min_cases}"
                )
        except json.JSONDecodeError as exc:
            errors.append(f"Invalid regression lock JSON {lock_rel}: {exc}")

    # Execute declared global invariants.
    for inv in state.get("global_invariants", []):
        name = inv.get("name", "<unnamed>")
        cmd_template = inv.get("command", [])
        if not cmd_template:
            errors.append(f"Invariant '{name}' has empty command")
            continue
        cmd = [part.replace("{python}", sys.executable) for part in cmd_template]
        proc = subprocess.run(cmd, cwd=root, capture_output=True, encoding="utf-8", errors="replace")  # noqa: S603  # trusted static command list
        if proc.returncode != 0:
            detail = (proc.stdout + proc.stderr).strip()
            errors.append(f"Invariant '{name}' failed (rc={proc.returncode}): {detail}")

    return errors


def main() -> int:
    errors = validate_handoff(ROOT)
    if errors:
        print("Handoff state validation FAILED:")
        for e in errors:
            print(f"  - {e}")
        return 1
    print("Handoff state validation PASSED.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
