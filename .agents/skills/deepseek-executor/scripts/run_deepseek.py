"""Token-lean wrapper to invoke OpenCode Go (DeepSeek V4.1 Flash) as Lemon's executor.

Writes all raw JSONL events from `opencode-cli.exe` to `.lemon_loop/last_run.jsonl`
and prints ONLY a concise summary to stdout so the Antigravity Neon planner/auditor
context stays lean and preserves ~80-90% of Google AI Ultra 5x quota.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

DEFAULT_MODEL = "opencode-go/deepseek-v4.1-flash"
ALLOWED_MODEL_PREFIX = "opencode-go/deepseek-v4.1-flash"


def find_opencode_cli() -> Path:
    """Locate the installed OpenCode CLI binary on Windows or Unix."""
    for name in ("opencode-cli", "opencode"):
        found = shutil.which(name)
        if found:
            return Path(found)

    local_app_data = os.environ.get("LOCALAPPDATA", "")
    user_profile = os.environ.get("USERPROFILE", "")
    candidates = [
        Path(local_app_data)
        / "Programs"
        / "ai.opencode.desktop"
        / "resources"
        / "opencode-cli.exe",
        Path(user_profile)
        / "AppData"
        / "Local"
        / "Programs"
        / "ai.opencode.desktop"
        / "resources"
        / "opencode-cli.exe",
        Path(user_profile) / ".opencode" / "bin" / "opencode.exe",
    ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate

    raise FileNotFoundError(
        "Could not find opencode-cli.exe. Ensure OpenCode Desktop or OpenCode CLI is installed."
    )


def validate_model(model: str) -> str:
    """Enforce paid OpenCode Go DeepSeek V4.1 Flash (never free tier)."""
    cleaned = model.strip()
    if "free" in cleaned.lower():
        raise ValueError(
            f"Refusing free model '{cleaned}'. Use '{DEFAULT_MODEL}' on the OpenCode Go plan."
        )
    if not cleaned.startswith(ALLOWED_MODEL_PREFIX):
        raise ValueError(
            f"Model '{cleaned}' is not allowed. Must start with '{ALLOWED_MODEL_PREFIX}'."
        )
    return cleaned


def build_executor_prompt(plan_path: Path, is_fix_round: bool) -> str:
    """Build the standardized instruction sent to DeepSeek V4.1 Flash."""
    rel_plan = plan_path.as_posix()
    if is_fix_round:
        return (
            f"Read `AGENTS.md` and `{rel_plan}`. Fix EVERY issue listed in `{rel_plan}` cleanly, "
            "keeping strict Decimal-only money math (zero floats) and zero AI/HTTP imports in "
            "`src/engine/`, `src/export/`, or `src/db/`. Re-run `uv run python -m checks.gate` "
            "and every verification command in `.lemon_loop/CURRENT_SPRINT_PLAN.md` until 100% green. "
            "Do NOT run `git commit` and do NOT delete files inside `.lemon_loop/`. "
            "Reply with a concise summary of what you fixed and exact pass/fail results."
        )
    return (
        f"Read `AGENTS.md`, the last 40 lines of `progress.txt`, and `{rel_plan}`. "
        f"Implement EVERY step in `{rel_plan}` cleanly with strict Decimal-only money math "
        "(zero floats in `src/schema.py`, `src/engine/`, `src/export/`, `src/db/`) and strict "
        "neuro-symbolic separation (zero AI/HTTP clients outside `src/ai/`). "
        "Add all required unit and acceptance tests, run `uv run python -m checks.gate` and every "
        f"stress test or frontend build command listed in `{rel_plan}`, and fix all errors until "
        "100% green. Append a concise 5-bullet sprint summary to `progress.txt`. "
        "Do NOT run `git commit` and do NOT delete files inside `.lemon_loop/`. "
        "Reply with a concise plain-English summary of changed files and verification results."
    )


def parse_jsonl_events(log_path: Path) -> dict[str, object]:
    """Extract session ID, token stats, tool count, and trimmed final reply from JSONL."""
    session_id = ""
    steps = 0
    tool_calls = 0
    input_tokens = 0
    cache_read_tokens = 0
    output_tokens = 0
    reasoning_tokens = 0
    text_chunks: list[str] = []
    errors: list[str] = []

    if not log_path.is_file():
        return {
            "session_id": "",
            "steps": 0,
            "tool_calls": 0,
            "tokens": {},
            "final_reply": "",
            "errors": ["Log file was not created."],
        }

    for raw_line in log_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line or not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue

        if not session_id and isinstance(event.get("sessionID"), str):
            session_id = event["sessionID"]

        etype = event.get("type", "")
        part = event.get("part") if isinstance(event.get("part"), dict) else {}

        if etype == "step_start":
            steps += 1
        elif etype == "tool_use":
            tool_calls += 1
        elif etype == "text":
            txt = part.get("text")
            if isinstance(txt, str) and txt.strip():
                text_chunks.append(txt.strip())
        elif etype == "error":
            err = event.get("error") or part.get("error") or line
            errors.append(str(err)[:400])
        elif etype == "step_finish":
            tokens = part.get("tokens")
            if isinstance(tokens, dict):
                input_tokens += int(tokens.get("input", 0) or 0)
                output_tokens += int(tokens.get("output", 0) or 0)
                reasoning_tokens += int(tokens.get("reasoning", 0) or 0)
                cache = tokens.get("cache")
                if isinstance(cache, dict):
                    cache_read_tokens += int(cache.get("read", 0) or 0)

    final_reply = text_chunks[-1] if text_chunks else ""
    if len(final_reply) > 1800:
        final_reply = final_reply[:1800] + "\n...[truncated; see .lemon_loop/last_run.jsonl]"

    return {
        "session_id": session_id,
        "steps": steps,
        "tool_calls": tool_calls,
        "tokens": {
            "input": input_tokens,
            "cache_read": cache_read_tokens,
            "output": output_tokens,
            "reasoning": reasoning_tokens,
        },
        "final_reply": final_reply,
        "errors": errors[:5],
    }


def git_short_status(cwd: Path) -> list[str]:
    """Return short git status lines (bounded to 40 lines to protect context)."""
    proc = subprocess.run(
        ["git", "status", "--short"],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=False,
    )
    lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
    if len(lines) > 40:
        return [*lines[:40], f"... (+{len(lines) - 40} more files)"]
    return lines


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Run OpenCode Go DeepSeek V4.1 Flash on a Lemon sprint plan or fix list."
    )
    parser.add_argument(
        "--plan",
        required=True,
        help="Path to plan or fix-list markdown file (e.g. .lemon_loop/CURRENT_SPRINT_PLAN.md).",
    )
    parser.add_argument(
        "--session",
        default="",
        help="Optional OpenCode session ID to continue (keeps DeepSeek prompt cache on fix rounds).",
    )
    parser.add_argument(
        "--fix",
        action="store_true",
        help="Treat --plan as a fix list generated by the Neon auditor.",
    )
    parser.add_argument(
        "--model",
        default=DEFAULT_MODEL,
        help=f"OpenCode Go model ID (default: {DEFAULT_MODEL}).",
    )
    parser.add_argument(
        "--prompt",
        default="",
        help="Optional explicit prompt override (used for smoke tests).",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=1200,
        help="Maximum execution time in seconds (default: 1200).",
    )
    args = parser.parse_args()

    repo_root = Path.cwd()
    plan_path = Path(args.plan)
    if not args.prompt and not plan_path.is_file():
        print(json.dumps({"status": "error", "error": f"Plan file not found: {plan_path}"}))
        return 2

    try:
        cli_path = find_opencode_cli()
        model = validate_model(args.model)
    except (FileNotFoundError, ValueError) as exc:
        print(json.dumps({"status": "error", "error": str(exc)}))
        return 2

    loop_dir = repo_root / ".lemon_loop"
    loop_dir.mkdir(parents=True, exist_ok=True)
    log_path = loop_dir / "last_run.jsonl"
    err_path = loop_dir / "last_run.stderr.log"

    message = args.prompt.strip() or build_executor_prompt(plan_path, is_fix_round=args.fix)

    session_title = f"Lemon ({'Fix' if args.fix else 'Sprint'}): {plan_path.stem}"
    cmd = [
        str(cli_path),
        "run",
        "--standalone",
        "-m",
        model,
        "--agent",
        "build",
        "--auto",
        "--title",
        session_title,
        "--format",
        "json",
    ]
    if args.session.strip():
        cmd.extend(["--session", args.session.strip()])
    if not args.prompt:
        cmd.extend(["--file", str(plan_path.resolve())])
    cmd.append(message)

    start = time.monotonic()
    timed_out = False
    exit_code = -1

    with (
        log_path.open("w", encoding="utf-8") as stdout_f,
        err_path.open("w", encoding="utf-8") as stderr_f,
    ):
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(repo_root),
                stdin=subprocess.DEVNULL,
                stdout=stdout_f,
                stderr=stderr_f,
                timeout=args.timeout,
                check=False,
            )
            exit_code = proc.returncode
        except subprocess.TimeoutExpired:
            timed_out = True
            exit_code = 124

    elapsed_sec = int(time.monotonic() - start)
    parsed = parse_jsonl_events(log_path)
    stderr_tail = ""
    if err_path.is_file():
        stderr_lines = [
            ln for ln in err_path.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()
        ]
        if stderr_lines:
            stderr_tail = "\n".join(stderr_lines[-10:])[:800]

    summary = {
        "status": "timeout" if timed_out else ("ok" if exit_code == 0 else "error"),
        "exit_code": exit_code,
        "model": model,
        "duration_sec": elapsed_sec,
        "session_id": parsed["session_id"],
        "steps": parsed["steps"],
        "tool_calls": parsed["tool_calls"],
        "tokens": parsed["tokens"],
        "final_reply": parsed["final_reply"],
        "errors": parsed["errors"],
        "stderr_tail": stderr_tail,
        "git_changed_files": git_short_status(repo_root),
        "raw_log": str(log_path.as_posix()),
    }
    print(json.dumps(summary, indent=2))
    return 0 if exit_code == 0 and not timed_out else 1


if __name__ == "__main__":
    sys.exit(main())
