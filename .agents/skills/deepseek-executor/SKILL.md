---
name: deepseek-executor
description: >-
  Use when executing Lemon sprint or coding tasks via the automated Option A
  two-model loop: Gemini 4 Neon (AGY) plans and adversarially audits while
  OpenCode Go DeepSeek V4.1 Flash (`opencode-go/deepseek-v4.1-flash`) executes
  file edits, tests, and fixes. Trigger when the user mentions DeepSeek,
  OpenCode, Option A loop, or asks to run a Lemon audit sprint with DeepSeek.
---

# DeepSeek V4.1 Flash (OpenCode Go) Executor Loop

This workflow keeps **Gemini 4 Neon** focused on planning, statutory GST/accounting
judgment, and adversarial diff review (burning only 2-3 turns of Google AI Ultra 5x
quota per sprint) while delegating all multi-step code edits and test loops to
**DeepSeek V4.1 Flash on the paid OpenCode Go plan** (`opencode-go/deepseek-v4.1-flash`).

## Non-Negotiable Rules

1. **Paid OpenCode Go Model ONLY**: Always use `opencode-go/deepseek-v4.1-flash`
   (1214 on the Go plan). **Never** use any `-free` model. The wrapper script
   enforces this automatically.
2. **Preserve Repo Harness 100%**: Every sprint MUST pass `uv run python -m checks.gate`
   (ruff, AST AI-boundary sensor, AST zero-float Decimal sensor, secret hygiene,
   handoff validator, unit tests, 56+ golden evals, feature acceptance + LLM QA
   judge) PLUS the sprint's stress tests before committing.
3. **Protect Neon's Context Window**: Always invoke DeepSeek through
   [run_deepseek.py](./scripts/run_deepseek.py) (never stream raw OpenCode output
   directly to stdout). Raw logs are stored in `.lemon_loop/last_run.jsonl`
   (gitignored) and only a concise JSON summary is printed.
4. **Max 3 Fix Rounds**: If DeepSeek still has blockers after 3 fix rounds, stop
   and either resolve the final subtle edge case directly or report clearly to
   the user.

---

## Step-by-Step Loop Procedure

### Phase 1 — Plan (Neon, Read-Only)
1. Read ONLY the requested sprint section(s) of the audit/spec plus the last 40
   lines of `progress.txt` and only the source files needed to plan cleanly.
2. Write a complete, exact execution blueprint to `.lemon_loop/CURRENT_SPRINT_PLAN.md`
   containing:
   - Exact findings/IDs in scope and explicit out-of-scope boundaries.
   - Exact files to create/modify and exact function/schema signatures.
   - Non-negotiable Lemon invariants (`Decimal` string literals only, zero floats
     in money paths, zero AI/HTTP imports outside `src/ai/`, PowerShell 5.1 syntax).
   - Edge cases and Indian GST/TDS/accounting rules to enforce.
   - Exact unit + acceptance tests to add (`tests/` and `checks/feature_acceptance.py`).
   - Exact verification commands (`uv run python -m checks.gate`, frontend build
     if UI touched, and exact stress tests from `stress_test_lemon.py`).
   - Exact `git commit` message to use once audited and green.

### Phase 2 — Execute (DeepSeek V4.1 Flash via OpenCode Go)
Run the wrapper script with `BypassSandbox: true` (required because OpenCode
needs network access to the OpenCode Go API and writes to
`%USERPROFILE%\.local\share\opencode`):

```powershell
uv run python .agents/skills/deepseek-executor/scripts/run_deepseek.py --plan .lemon_loop/CURRENT_SPRINT_PLAN.md
```

- Wait for it to finish cleanly (`WaitMsBeforeAsync: 500`, `NotificationTimeoutSeconds: 600`
  so the system notifies you automatically when done—do not poll in a loop).
- Note the returned `session_id` from the JSON output so any fix round reuses
  DeepSeek's prompt cache.

### Phase 3 — Adversarial Audit & Auto-Fix Loop (Neon)
1. Inspect `git status --short` and `git diff --stat` first. Then review ONLY
   real code diffs—skipping giant data/compiled/lock files so Neon's context
   stays lean (< ~30%):

   ```powershell
   git diff -- . ':!src/api/static/*' ':!datasets/*.json' ':!*.lock' ':!frontend/package-lock.json'
   ```

   *(Let `checks.gate`, unit/stress tests, and `npm run build` verify JSON
   datasets and compiled frontend bundles instead of dumping them into chat
   context.)*
2. Independently run `uv run python -m checks.gate` (sandboxed) and the sprint's
   stress-test / frontend build commands listed in `.lemon_loop/CURRENT_SPRINT_PLAN.md`.
   *(Note: If Step 8 `checks.feature_acceptance` fails with HTTP 403 inside the sandbox
   because its live Gemini judge requires network access, re-run only
   `uv run python -m checks.feature_acceptance` with `BypassSandbox: true`.)*
3. Audit adversarially against:
   - Exact `Decimal` math (zero floats, `CGST == SGST`, `Dr == Cr`).
   - Neuro-symbolic AI isolation (`src/ai/` only).
   - Indian statutory edge cases & silent-failure traps.
   - Real acceptance test strength (no tautological/weak assertions).
4. **If ANY issue is found (rounds 1 to 3):**
   - Write concrete, file-and-line fix instructions to `.lemon_loop/FIX_LIST.md`.
   - Re-run DeepSeek on the SAME OpenCode session (`BypassSandbox: true`):

     ```powershell
     uv run python .agents/skills/deepseek-executor/scripts/run_deepseek.py --plan .lemon_loop/FIX_LIST.md --fix --session <session_id>
     ```

   - Repeat Phase 3 verification until 100% green.

### Phase 4 — Clean Commit & Plain-English Handoff
Once `uv run python -m checks.gate` and all sprint stress tests pass **100% green**
with zero audit blockers:
1. Delete `.lemon_loop/CURRENT_SPRINT_PLAN.md` and `.lemon_loop/FIX_LIST.md`
   (the `.lemon_loop/` directory is gitignored).
2. Confirm `progress.txt` has a clean 5-bullet sprint summary.
3. Run:
   ```powershell
   git add -A; git commit -m "<exact commit message from plan>"
   ```
4. Reply to the user in **plain English** with:
   - What was fixed (3-5 short bullets, zero jargon),
   - Verification status (`checks.gate` + stress test pass count), and
   - **"SAFE TO START NEXT CHAT"**.
