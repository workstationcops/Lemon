---
name: deepseek-executor
description: >-
  Pro two-model engineering workflow (v2): Gemini 4 Neon (AGY) plans and
  adversarially audits while paid OpenCode Go DeepSeek V4.1 Flash
  (`opencode-go/deepseek-v4.1-flash#max` / `-fast#max`) executes edits, TDD
  tests, and self-repair loops. Works cross-platform (macOS/Windows/Linux) on
  any repository, with built-in Tier-1 auto-repair, cheat/scope red-flag
  detection, stall watchdog, git checkpoint/rollback, institutional gotchas
  memory, and isolated git worktree parallel execution. Trigger whenever the
  user mentions DeepSeek, OpenCode, two-model executor, or asks to delegate
  coding/sprint execution to DeepSeek.
---

# DeepSeek Executor v2 — Pro Two-Model Engineering Engine

**Division of labor (maximum accuracy, ~80–90% Gemini quota savings):**
- **Planner & Adversarial Auditor (Gemini 4 Neon / AGY):** Reads only targeted context, writes a surgical TDD blueprint with exact Read Manifest & scope boundaries, and audits an **already-green** Audit Dossier + lean code diff (typically **2 Neon turns per sprint**).
- **Executor & Self-Repair Builder (Paid OpenCode Go DeepSeek V4.1 Flash):** Runs inside [run_deepseek.py](./scripts/run_deepseek.py) with built-in Tier-1 fast checks, automatic self-repair (0 Neon tokens), idle-stall watchdog, cheat/regression scanning, and git checkpointing.

---

## Non-Negotiable Rules

1. **Paid OpenCode Go Models ONLY (Never Free Tier):**
   `run_deepseek.py` hard-blocks any `-free` model and enforces three profiles:
   - `--profile deep` *(default)* → `opencode-go/deepseek-v4.1-flash#max` (complex math, tax/compliance, security, subtle bugs, architecture)
   - `--profile fast` → `opencode-go/deepseek-v4.1-flash-fast#max` (2–3x faster decode at `#max` reasoning for big multi-file refactors, boilerplate, UI wiring, parsers)
   - `--profile balanced` → `opencode-go/deepseek-v4.1-flash` (routine small edits when stretching OpenCode Go quota)
2. **Always Invoke via `run_deepseek.py`:** Never run raw `opencode` directly into AGY stdout. Raw JSONL streams live to `<loop_dir>/last_run.jsonl` (watchable live via [watch_deepseek.py](./scripts/watch_deepseek.py) at 0 Neon tokens), and only a compact JSON summary + `<loop_dir>/AUDIT_DOSSIER.md` enters Neon's context.
3. **Zero Silent Shortcuts:** Every run scans `git diff` for newly added `# noqa`, `# type: ignore`, `@unittest.skip`, weakened/deleted test assertions, forbidden-path edits, and `float(` in money paths. Blocking red flags automatically trigger DeepSeek self-repair before Neon wakes up.
4. **Repo-Agnostic & Cross-Platform:** Works on macOS, Windows, and Linux. Reads `.agents/executor.json` if present (otherwise auto-detects Python/`uv`, Node/`npm`, Go, or Rust and auto-ignores `.executor_loop/` via `.git/info/exclude`).
5. **Max 3 Neon Fix Rounds:** After the wrapper's built-in `--auto-repair` (2 free rounds inside DeepSeek), Neon allows at most 3 audit fix rounds. If still blocked, either fix the final subtle edge case directly or roll back cleanly (`--rollback`) and report clearly.

---

## Step-by-Step Pro Loop

### Phase 1 — Surgical Plan (Neon, Read-Only)
1. Read ONLY the task spec / audit findings, the last 40 lines of `progress.txt` (if present), and the exact files needed to design cleanly.
2. Write `<loop_dir>/CURRENT_SPRINT_PLAN.md` (`.lemon_loop/CURRENT_SPRINT_PLAN.md` in Lemon, `.executor_loop/CURRENT_SPRINT_PLAN.md` elsewhere) following [plan_template.md](./references/plan_template.md):
   - **`executor-config` JSON block** with `profile` (`deep`/`fast`/`balanced`), `allowed_paths`, `forbidden_paths`, `fast_checks`, `full_gate`, and `max_files_changed`.
   - **Exact Read Manifest:** File paths + line numbers + existing helper/schema signatures to reuse (eliminates blind repo grepping).
   - **Red → Green TDD Table:** Exact `(input → expected output)` + adversarial/boundary cases DeepSeek must write as failing tests *first*.
   - **Exact Verification & Commit Message** once audited and green.

### Phase 2 — Execute + Self-Repair (DeepSeek V4.1 Flash)
Run `run_deepseek.py` using the script path in this skill's directory (`~/.agents/skills/deepseek-executor/scripts/run_deepseek.py` globally, or `.agents/skills/deepseek-executor/scripts/run_deepseek.py` when vendored in a repo). On sandboxed environments requiring network for OpenCode Go, enable unsandboxed execution:

```bash
python3 ~/.agents/skills/deepseek-executor/scripts/run_deepseek.py \
  --plan .executor_loop/CURRENT_SPRINT_PLAN.md \
  --profile deep \
  --auto-repair 2 \
  --run-full-gate
```

*(If the repo defines `.agents/executor.json` with a custom `loop_dir` like `.lemon_loop`, write plans there instead of `.executor_loop/`. On Windows use `python` and `;` instead of `&&`.)*

- Set `WaitMsBeforeAsync: 500`, `NotificationTimeoutSeconds: 600` (let the system notify you automatically—never poll in a loop).
- The wrapper automatically:
  1. Captures a lightweight git checkpoint (`checkpoint.json`) for instant `--rollback`.
  2. Injects project invariants + `gotchas.md` institutional memory into DeepSeek's prompt.
  3. Streams output live with an idle-stall watchdog (240s) + automatic transient retry (resuming `--session`).
  4. Runs **Tier 1 fast checks + targeted changed tests + Cheat/Scope Detector**, automatically looping DeepSeek on the **same cached session** (up to `--auto-repair 2`) if anything fails—at **0 Neon tokens**.
  5. Runs the **full gate once** (`--run-full-gate`) after Tier 1 is green and writes `<loop_dir>/AUDIT_DOSSIER.md`.

### Phase 3 — Adversarial Audit (Neon — Lean Context)
1. Read `<loop_dir>/AUDIT_DOSSIER.md` first (checks scorecard, `red_flags`, changed symbols, and code-only diff stat).
2. Review ONLY real code diffs (skipping static bundles, giant JSON datasets, and lockfiles):
   ```bash
   git diff -- . ':!src/api/static/*' ':!datasets/*.json' ':!*.lock' ':!frontend/package-lock.json'
   ```
3. Independently verify the final gate / sprint stress tests / live evals if not already verified cleanly by Tier 2 (if a live network judge or live Gemini Decision eval requires network access outside sandbox, run that step unsandboxed).
4. Audit adversarially for:
   - Domain correctness, edge cases, silent-failure traps, and concurrency/security holes.
   - Real test strength (no tautological assertions; verify every red flag is 0).
5. **If ANY audit issue remains (rounds 1–3):**
   - Write concrete, file-and-line fix instructions to `<loop_dir>/FIX_LIST.md`.
   - Re-run DeepSeek on the **SAME cached `session_id`**:
     ```bash
     python3 ~/.agents/skills/deepseek-executor/scripts/run_deepseek.py \
       --plan <loop_dir>/FIX_LIST.md --fix --session <session_id> --auto-repair 2
     ```
   - **If edits ever get messy or broken beyond a quick fix:** run `--rollback` to cleanly restore the pre-run checkpoint without losing pre-existing work!

### Phase 4 — Institutional Memory, Clean Commit & Plain-English Handoff
Once every check and red-flag scan is **100% green**:
1. **Capture repeatable lessons:** If Neon caught a subtle, repeatable bug during audit, record it in 1 line so DeepSeek never repeats it:
   ```bash
   python3 ~/.agents/skills/deepseek-executor/scripts/run_deepseek.py \
     --add-gotcha "<concise 1-line engineering rule>"
   ```
2. Clean up temporary plan/fix files inside `<loop_dir>/` (`CURRENT_SPRINT_PLAN.md`, `FIX_LIST.md`, `AUTO_REPAIR.md`).
3. Confirm `progress.txt` (if used by the repo) has a concise 5-bullet summary.
4. Commit cleanly using the exact commit message from the plan.
5. Reply to the user in **plain English** with: what changed (3–5 short bullets, zero jargon), verification status, and **"SAFE TO START NEXT CHAT"**.

---

## Optional: Safe Parallel Fan-Out (`--worktree`)
When a large task splits cleanly into **2–3 truly independent slices with zero overlapping files** (e.g., separate parsers, separate eval suites, or independent UI tabs):
1. Write `<loop_dir>/PLAN_<slice>.md` for each slice with non-overlapping `allowed_paths`.
2. Launch each slice in parallel with `--worktree <slice>` (runs in isolated `<loop_dir>/worktrees/<slice>` on branch `executor/<slice>`).
3. Inspect each slice's `AUDIT_DOSSIER.md` and diff, merge sequentially (`git merge --no-ff executor/<slice>`), run the full gate once on the merged tree, and clean up via `--cleanup-worktree <slice>`.
