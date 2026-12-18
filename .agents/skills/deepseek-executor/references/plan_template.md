# Sprint Plan Template (DeepSeek Executor v2)

```executor-config
{
  "profile": "deep",
  "allowed_paths": [
    "src/target_module.py",
    "tests/test_target_module.py"
  ],
  "forbidden_paths": [
    "frontend/",
    "datasets/sample_*"
  ],
  "fast_checks": [
    "uv run ruff check src checks tests",
    "uv run python -m unittest tests/test_target_module.py"
  ],
  "full_gate": "uv run python -m checks.gate",
  "max_files_changed": 10
}
```

## 1. Objective & Explicit Out-of-Scope
- **In scope:** Exact task/finding IDs and user-visible behavior.
- **Out of scope:** Files and features NOT to touch in this sprint.

## 2. Read Manifest (Start Here — Zero Blind Grepping)
List exact file paths, line ranges, and existing helpers/types to reuse:
- `src/example.py` (L1–L80): reuse `existing_helper(...)` and `ExistingModel`.
- `tests/test_example.py` (L1–L50): follow fixture pattern here.

## 3. Exact Design & Signatures
- Exact files to create/modify.
- Exact function/class/endpoint/schema signatures and return contracts.
- Edge cases, concurrency, error handling, and fail-closed defaults.

## 4. Red -> Green TDD Contract (Write Failing Tests FIRST)
| Case | Type (`clear` / `edge` / `adversarial`) | Input | Exact Expected Output / Behavior |
|---|---|---|---|
| 1 | `clear` | ... | ... |
| 2 | `edge` | ... | ... |
| 3 | `adversarial` | ... | ... |

## 5. Verification & Commit
- **Tier 1 (inner loop):** Listed in `executor-config.fast_checks`.
- **Tier 2 (outer gate, once):** Listed in `executor-config.full_gate` (+ any sprint stress/eval commands).
- **Commit message (Neon runs after audit):** `feat(scope): concise summary`
