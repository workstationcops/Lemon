"""DeepSeek Executor v2 — Pro two-model execution engine for OpenCode Go.

Designed for a Planner/Auditor (Gemini 4 Neon in Antigravity) delegating coding,
refactoring, and test loops to DeepSeek V4.1 Flash on the paid OpenCode Go plan:
- Paid OpenCode Go profiles (`deep`, `fast`, `balanced`) with strict free-tier block
- Cross-platform (macOS, Windows, Linux) & project-agnostic (`.agents/executor.json` or auto-detect)
- Streaming Popen execution with idle-stall watchdog + transient auto-retry
- Lightweight git checkpoint (`checkpoint.json`) + safe `--rollback`
- Built-in Tier 1 fast checks + targeted tests + automatic self-repair loop (0 Neon tokens)
- Deterministic Cheat & Regression Detector (lint suppressions, test weakening, scope violations)
- Compact structured Audit Dossier (`AUDIT_DOSSIER.md`) + JSON summary for Neon
- Self-updating Institutional Memory (`gotchas.md`) auto-injected into every run
- Optional isolated git worktree execution (`--worktree <slice>`) for safe parallel fan-out
"""

from __future__ import annotations

import argparse
import ast
import fnmatch
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

PROFILES: dict[str, str] = {
    "deep": "opencode-go/deepseek-v4.1-flash#max",
    "fast": "opencode-go/deepseek-v4.1-flash-fast#max",
    "balanced": "opencode-go/deepseek-v4.1-flash",
}
DEFAULT_PROFILE = "deep"
DEFAULT_MODEL = PROFILES[DEFAULT_PROFILE]
ALLOWED_MODEL_PREFIX = "opencode-go/deepseek-v4.1-flash"

LINT_SUPPRESSION_RE = re.compile(
    r"(#\s*noqa\b|#\s*type:\s*ignore\b|#\s*pylint:\s*disable\b|"
    r"//\s*@ts-ignore\b|//\s*@ts-expect-error\b|eslint-disable\b)",
    re.IGNORECASE,
)
TEST_SKIP_RE = re.compile(
    r"(@unittest\.skip|@pytest\.mark\.skip|@pytest\.mark\.xfail|"
    r"\.skip\(|skipTest\()",
    re.IGNORECASE,
)
ASSERT_RE = re.compile(r"\b(assert\b|self\.assert[A-Z]\w*\s*\(|expect\s*\()")
FLOAT_CALL_RE = re.compile(r"\bfloat\s*\(")
TRANSIENT_ERR_RE = re.compile(
    r"(429|rate.?limit|too many requests|econnreset|etimedout|connection reset|"
    r"temporarily unavailable|502|503|504|gateway timeout|socket hang up)",
    re.IGNORECASE,
)

MONEY_PATH_PREFIXES = (
    "src/schema.py",
    "src/schemas/",
    "src/engine/",
    "src/export/",
    "src/db/",
)
CODE_EXTENSIONS = frozenset({".py", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"})
DEFAULT_DIFF_EXCLUDES = [
    "src/api/static/*",
    "datasets/*.json",
    "*.lock",
    "package-lock.json",
    "frontend/package-lock.json",
    "pnpm-lock.yaml",
    "yarn.lock",
    "uv.lock",
]
MAX_GOTCHA_BULLETS = 25
MAX_GOTCHA_CHARS = 3000


@dataclass
class RepoConfig:
    loop_dir: str = ".executor_loop"
    fast_checks: list[str] = field(default_factory=list)
    targeted_test_cmd: str = ""
    full_gate_cmd: str = ""
    diff_excludes: list[str] = field(default_factory=lambda: list(DEFAULT_DIFF_EXCLUDES))
    project_invariants: list[str] = field(default_factory=list)
    default_forbidden_paths: list[str] = field(default_factory=list)
    no_float_paths: list[str] = field(default_factory=list)


@dataclass
class PlanMeta:
    allowed_paths: list[str] = field(default_factory=list)
    forbidden_paths: list[str] = field(default_factory=list)
    fast_checks: list[str] = field(default_factory=list)
    full_gate: str = ""
    max_files_changed: int = 30
    profile: str = ""


def _resolve_git() -> str:
    found = shutil.which("git")
    if not found:
        raise FileNotFoundError("git executable not found in PATH.")
    return found


def _run_git(cwd: Path, args: list[str], *, timeout: int = 60) -> subprocess.CompletedProcess[str]:
    git_bin = _resolve_git()
    return subprocess.run(  # noqa: S603
        [git_bin, *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def find_opencode_cli() -> Path:
    """Locate the installed OpenCode CLI binary on macOS, Linux, or Windows."""
    for name in ("opencode-cli", "opencode"):
        found = shutil.which(name)
        if found:
            return Path(found)

    home = Path.home()
    local_app_data = os.environ.get("LOCALAPPDATA", "")
    user_profile = os.environ.get("USERPROFILE", "")
    candidates = [
        home / ".local" / "bin" / "opencode-cli",
        home / ".local" / "bin" / "opencode",
        home / ".opencode" / "bin" / "opencode",
        Path("/Applications/OpenCode.app/Contents/Resources/opencode-cli"),
        Path("/usr/local/bin/opencode-cli"),
        Path("/opt/homebrew/bin/opencode-cli"),
    ]
    if local_app_data:
        candidates.append(
            Path(local_app_data)
            / "Programs"
            / "ai.opencode.desktop"
            / "resources"
            / "opencode-cli.exe"
        )
    if user_profile:
        candidates.extend(
            [
                Path(user_profile)
                / "AppData"
                / "Local"
                / "Programs"
                / "ai.opencode.desktop"
                / "resources"
                / "opencode-cli.exe",
                Path(user_profile) / ".opencode" / "bin" / "opencode.exe",
            ]
        )

    for candidate in candidates:
        if candidate.is_file():
            return candidate

    raise FileNotFoundError(
        "Could not find opencode-cli / opencode binary. Ensure OpenCode CLI or Desktop is installed."
    )


def resolve_model(profile: str, explicit_model: str) -> str:
    """Resolve and strictly validate paid OpenCode Go DeepSeek V4.1 Flash model."""
    chosen = explicit_model.strip() or PROFILES.get(profile.strip().lower(), "")
    if not chosen:
        valid = ", ".join(sorted(PROFILES))
        raise ValueError(f"Unknown profile '{profile}'. Valid profiles: {valid}")
    return validate_model(chosen)


def validate_model(model: str) -> str:
    """Enforce paid OpenCode Go DeepSeek V4.1 Flash (never free tier)."""
    cleaned = model.strip()
    if "free" in cleaned.lower():
        raise ValueError(
            f"Refusing free model '{cleaned}'. Use '{DEFAULT_MODEL}' on the paid OpenCode Go plan."
        )
    if not cleaned.startswith(ALLOWED_MODEL_PREFIX):
        raise ValueError(
            f"Model '{cleaned}' is not allowed. Must start with '{ALLOWED_MODEL_PREFIX}'."
        )
    return cleaned


def load_repo_config(repo_root: Path) -> RepoConfig:
    """Load `.agents/executor.json` if present, otherwise auto-detect repo stack."""
    cfg_path = repo_root / ".agents" / "executor.json"
    if cfg_path.is_file():
        try:
            raw = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                return RepoConfig(
                    loop_dir=str(raw.get("loop_dir") or ".executor_loop"),
                    fast_checks=[str(c) for c in raw.get("fast_checks", []) if str(c).strip()],
                    targeted_test_cmd=str(raw.get("targeted_test_cmd") or ""),
                    full_gate_cmd=str(raw.get("full_gate_cmd") or ""),
                    diff_excludes=[
                        str(p) for p in raw.get("diff_excludes", DEFAULT_DIFF_EXCLUDES) if str(p).strip()
                    ],
                    project_invariants=[
                        str(i) for i in raw.get("project_invariants", []) if str(i).strip()
                    ],
                    default_forbidden_paths=[
                        str(p) for p in raw.get("default_forbidden_paths", []) if str(p).strip()
                    ],
                    no_float_paths=[
                        str(p) for p in raw.get("no_float_paths", []) if str(p).strip()
                    ],
                )
        except (OSError, json.JSONDecodeError):
            pass

    cfg = RepoConfig()
    # Keep backward compatibility if repo already uses .lemon_loop/
    if (repo_root / ".lemon_loop").is_dir() or (repo_root / "checks" / "gate.py").is_file():
        cfg.loop_dir = ".lemon_loop"

    if (repo_root / "pyproject.toml").is_file():
        runner = "uv run " if shutil.which("uv") else ""
        if (repo_root / "checks" / "gate.py").is_file():
            cfg.full_gate_cmd = f"{runner}python -m checks.gate".strip()
        elif (repo_root / "tests").is_dir():
            cfg.full_gate_cmd = f"{runner}pytest -q".strip() if shutil.which("pytest") else f"{runner}python -m unittest discover -s tests".strip()
        if shutil.which("ruff") or shutil.which("uv"):
            cfg.fast_checks.append(f"{runner}ruff check .".strip())
        cfg.targeted_test_cmd = f"{runner}python -m unittest {{test_files}}".strip()
    elif (repo_root / "package.json").is_file():
        cfg.fast_checks.append("npm run build")
        cfg.full_gate_cmd = "npm test"
    elif (repo_root / "go.mod").is_file():
        cfg.fast_checks.append("go vet ./...")
        cfg.full_gate_cmd = "go test ./..."
    elif (repo_root / "Cargo.toml").is_file():
        cfg.fast_checks.append("cargo check")
        cfg.full_gate_cmd = "cargo test"
    return cfg


def _is_git_repo(work_dir: Path) -> bool:
    if not shutil.which("git"):
        return False
    return _run_git(work_dir, ["rev-parse", "--is-inside-work-tree"]).returncode == 0


def _has_git_head(work_dir: Path) -> bool:
    return _is_git_repo(work_dir) and _run_git(work_dir, ["rev-parse", "--verify", "HEAD"]).returncode == 0


def ensure_loop_dir_excluded(repo_root: Path, loop_dir_name: str) -> None:
    """Ensure loop_dir is ignored by git without modifying the repo's `.gitignore`."""
    if not _is_git_repo(repo_root):
        return
    pattern = loop_dir_name.rstrip("/") + "/"
    chk = _run_git(repo_root, ["check-ignore", "-q", pattern])
    if chk.returncode == 0:
        return
    git_dir_proc = _run_git(repo_root, ["rev-parse", "--git-common-dir"])
    if git_dir_proc.returncode != 0:
        return
    common_dir = Path(git_dir_proc.stdout.strip())
    if not common_dir.is_absolute():
        common_dir = (repo_root / common_dir).resolve()
    exclude_file = common_dir / "info" / "exclude"
    try:
        exclude_file.parent.mkdir(parents=True, exist_ok=True)
        existing = exclude_file.read_text(encoding="utf-8") if exclude_file.is_file() else ""
        if pattern not in existing.splitlines():
            sep = "" if not existing or existing.endswith("\n") else "\n"
            exclude_file.write_text(f"{existing}{sep}{pattern}\n", encoding="utf-8")
    except OSError:
        pass


def parse_plan_metadata(plan_text: str) -> PlanMeta:
    """Extract optional ```executor-config { ... } ``` JSON metadata from a sprint plan."""
    meta = PlanMeta()
    match = re.search(
        r"```executor-config\s*\n(.*?)\n```|<!--\s*executor-config\s*\n(.*?)\n\s*-->",
        plan_text,
        re.DOTALL | re.IGNORECASE,
    )
    if not match:
        return meta
    raw_json = (match.group(1) or match.group(2) or "").strip()
    try:
        data = json.loads(raw_json)
    except json.JSONDecodeError:
        return meta
    if not isinstance(data, dict):
        return meta

    meta.allowed_paths = [str(p).strip() for p in data.get("allowed_paths", []) if str(p).strip()]
    meta.forbidden_paths = [str(p).strip() for p in data.get("forbidden_paths", []) if str(p).strip()]
    meta.fast_checks = [str(c).strip() for c in data.get("fast_checks", []) if str(c).strip()]
    meta.full_gate = str(data.get("full_gate") or "").strip()
    if isinstance(data.get("max_files_changed"), int) and data["max_files_changed"] > 0:
        meta.max_files_changed = int(data["max_files_changed"])
    meta.profile = str(data.get("profile") or "").strip().lower()
    return meta


def load_gotchas(repo_root: Path) -> list[str]:
    """Load deduplicated institutional gotcha bullets from skill + repo memory."""
    skill_gotchas = Path(__file__).resolve().parents[1] / "references" / "gotchas.md"
    repo_gotchas = repo_root / ".agents" / "gotchas.md"
    seen: set[str] = set()
    bullets: list[str] = []
    total_chars = 0

    for path in (repo_gotchas, skill_gotchas):
        if not path.is_file():
            continue
        for raw_line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            stripped = raw_line.strip()
            if not stripped.startswith("- "):
                continue
            rule = stripped[2:].strip()
            key = rule.lower()
            if not rule or key in seen:
                continue
            if len(bullets) >= MAX_GOTCHA_BULLETS or total_chars + len(rule) > MAX_GOTCHA_CHARS:
                break
            seen.add(key)
            bullets.append(rule)
            total_chars += len(rule)
    return bullets


def append_gotcha(repo_root: Path, rule: str) -> Path:
    """Append a repeatable audit lesson to `.agents/gotchas.md` (deduplicated)."""
    cleaned = " ".join(rule.strip().splitlines()).lstrip("- ").strip()
    if not cleaned:
        raise ValueError("Gotcha rule cannot be empty.")
    target = repo_root / ".agents" / "gotchas.md"
    target.parent.mkdir(parents=True, exist_ok=True)
    if not target.is_file():
        target.write_text(
            "# Repo Executor Gotchas (Auto-Injected into DeepSeek)\n\n"
            "Keep this list under 25 high-signal bullets learned from real audit catches.\n\n",
            encoding="utf-8",
        )
    existing_lines = target.read_text(encoding="utf-8").splitlines()
    existing_lower = {ln.strip()[2:].strip().lower() for ln in existing_lines if ln.strip().startswith("- ")}
    if cleaned.lower() not in existing_lower:
        with target.open("a", encoding="utf-8") as fh:
            if existing_lines and existing_lines[-1].strip():
                fh.write("\n")
            fh.write(f"- {cleaned}\n")
    return target


def build_executor_prompt(
    plan_path: Path,
    *,
    is_fix_round: bool,
    repo_cfg: RepoConfig,
    plan_meta: PlanMeta,
    gotchas: list[str],
    work_dir: Path,
) -> str:
    """Build a crisp, TDD-first, two-tier verification prompt for DeepSeek V4.1 Flash."""
    try:
        rel_plan = plan_path.resolve().relative_to(work_dir.resolve()).as_posix()
    except ValueError:
        rel_plan = plan_path.as_posix()

    sections: list[str] = []
    if is_fix_round:
        sections.append(
            f"Read `{rel_plan}` and fix EVERY listed issue cleanly and surgically."
        )
    else:
        sections.append(
            f"Read `AGENTS.md` (if present), the last 40 lines of `progress.txt` (if present), "
            f"and `{rel_plan}`. Implement EVERY requirement in `{rel_plan}` cleanly."
        )
        sections.append(
            "EXECUTION DISCIPLINE (RED -> GREEN -> VERIFY):\n"
            "1. Start from the plan's Read Manifest first—avoid blind repo-wide searching.\n"
            "2. Write or update the sprint's unit/acceptance tests FIRST (including edge & adversarial cases) "
            "and confirm they fail for the expected reason before implementing.\n"
            "3. Implement the clean minimal production fix until your fast inner loop passes.\n"
            "4. NEVER add `# noqa`, `# type: ignore`, `@unittest.skip`, `@pytest.mark.skip`, or weaken "
            "existing assertions to force green checks."
        )

    if repo_cfg.project_invariants:
        inv_text = "\n".join(f"- {item}" for item in repo_cfg.project_invariants)
        sections.append(f"NON-NEGOTIABLE PROJECT INVARIANTS:\n{inv_text}")

    if plan_meta.allowed_paths:
        sections.append("ALLOWED PATHS ONLY: " + ", ".join(plan_meta.allowed_paths))
    forbidden = [*repo_cfg.default_forbidden_paths, *plan_meta.forbidden_paths]
    if forbidden:
        sections.append("FORBIDDEN PATHS (DO NOT EDIT): " + ", ".join(dict.fromkeys(forbidden)))

    fast_cmds = plan_meta.fast_checks or repo_cfg.fast_checks
    full_cmd = plan_meta.full_gate or repo_cfg.full_gate_cmd
    verify_lines: list[str] = ["TWO-TIER VERIFICATION:"]
    if fast_cmds:
        verify_lines.append(
            "- Inner edit loop (run fast while coding): " + " ; ".join(fast_cmds)
        )
    if full_cmd:
        verify_lines.append(
            f"- Outer full gate (run ONCE after inner loop is green): `{full_cmd}`"
        )
    sections.append("\n".join(verify_lines))

    if gotchas:
        gotcha_text = "\n".join(f"- {g}" for g in gotchas)
        sections.append(f"MANDATORY REPO GOTCHAS (DO NOT REPEAT PAST BUGS):\n{gotcha_text}")

    sections.append(
        f"HARD RULES: Do NOT run `git commit`, do NOT run `git push`, and do NOT delete files inside "
        f"`{repo_cfg.loop_dir}/`. Append a concise 5-bullet summary to `progress.txt` if requested by the plan. "
        "Reply concisely with changed files and exact verification results."
    )
    return "\n\n".join(sections)


def _file_sha256(path: Path) -> str:
    if not path.is_file():
        return ""
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def capture_checkpoint(work_dir: Path, loop_dir: Path) -> dict[str, Any]:
    """Record a lightweight pre-run git checkpoint for exact diffing and safe rollback."""
    if not _is_git_repo(work_dir):
        checkpoint: dict[str, Any] = {
            "captured_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "is_git": False,
            "base_head": "",
            "tree_sha": "",
            "pre_modified_tracked": [],
            "pre_staged": [],
            "pre_untracked": [],
            "pre_hashes": {},
        }
        (loop_dir / "checkpoint.json").write_text(json.dumps(checkpoint, indent=2), encoding="utf-8")
        return checkpoint
    head = _run_git(work_dir, ["rev-parse", "HEAD"]).stdout.strip() if _has_git_head(work_dir) else ""
    mod_tracked = [
        ln.strip()
        for ln in _run_git(work_dir, ["diff", "--name-only"]).stdout.splitlines()
        if ln.strip()
    ]
    staged = [
        ln.strip()
        for ln in _run_git(work_dir, ["diff", "--cached", "--name-only"]).stdout.splitlines()
        if ln.strip()
    ]
    untracked = [
        ln.strip()
        for ln in _run_git(work_dir, ["ls-files", "--others", "--exclude-standard"]).stdout.splitlines()
        if ln.strip()
    ]
    pre_dirty = sorted(set(mod_tracked) | set(staged) | set(untracked))
    pre_hashes = {rel: _file_sha256(work_dir / rel) for rel in pre_dirty}
    tree_sha = _run_git(work_dir, ["write-tree"]).stdout.strip()
    checkpoint = {
        "captured_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "is_git": True,
        "base_head": head,
        "tree_sha": tree_sha,
        "pre_modified_tracked": sorted(set(mod_tracked)),
        "pre_staged": sorted(set(staged)),
        "pre_untracked": sorted(set(untracked)),
        "pre_hashes": pre_hashes,
    }
    (loop_dir / "checkpoint.json").write_text(json.dumps(checkpoint, indent=2), encoding="utf-8")
    return checkpoint


def rollback_checkpoint(work_dir: Path, loop_dir: Path, *, rollback_all: bool = False) -> dict[str, Any]:
    """Revert files touched since the last checkpoint without harming pre-existing edits."""
    cp_path = loop_dir / "checkpoint.json"
    if not cp_path.is_file():
        return {"status": "error", "error": f"No checkpoint found at {cp_path}"}

    cp = json.loads(cp_path.read_text(encoding="utf-8"))
    pre_tracked = set(cp.get("pre_modified_tracked", [])) | set(cp.get("pre_staged", []))
    pre_untracked = set(cp.get("pre_untracked", []))

    cur_tracked = set(
        ln.strip()
        for ln in _run_git(work_dir, ["diff", "--name-only"]).stdout.splitlines()
        if ln.strip()
    ) | set(
        ln.strip()
        for ln in _run_git(work_dir, ["diff", "--cached", "--name-only"]).stdout.splitlines()
        if ln.strip()
    )
    cur_untracked = set(
        ln.strip()
        for ln in _run_git(work_dir, ["ls-files", "--others", "--exclude-standard"]).stdout.splitlines()
        if ln.strip()
    )

    to_revert = sorted(cur_tracked if rollback_all else (cur_tracked - pre_tracked))
    loop_prefix = loop_dir.name.rstrip("/") + "/"
    to_remove = sorted(
        f
        for f in (cur_untracked if rollback_all else (cur_untracked - pre_untracked))
        if not f.startswith(loop_prefix)
    )

    reverted: list[str] = []
    if to_revert:
        _run_git(work_dir, ["checkout", "HEAD", "--", *to_revert])
        reverted = to_revert

    removed: list[str] = []
    for rel in to_remove:
        target = (work_dir / rel).resolve()
        try:
            target.relative_to(work_dir.resolve())
        except ValueError:
            continue
        if target.is_file() or target.is_symlink():
            target.unlink(missing_ok=True)
            removed.append(rel)

    return {
        "status": "ok",
        "reverted_tracked": reverted,
        "removed_untracked": removed,
        "preserved_preexisting": sorted(pre_tracked & cur_tracked) if not rollback_all else [],
    }


def parse_jsonl_events(log_path: Path) -> dict[str, Any]:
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
    if len(final_reply) > 1600:
        final_reply = final_reply[:1600] + "\n...[truncated; see last_run.jsonl]"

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


def _merge_parsed_stats(base: dict[str, Any], nxt: dict[str, Any]) -> dict[str, Any]:
    """Aggregate token, step, and tool metrics across retry/auto-repair rounds."""
    if not base:
        return dict(nxt)
    bt = base.get("tokens") or {}
    nt = nxt.get("tokens") or {}
    return {
        "session_id": nxt.get("session_id") or base.get("session_id") or "",
        "steps": int(base.get("steps", 0)) + int(nxt.get("steps", 0)),
        "tool_calls": int(base.get("tool_calls", 0)) + int(nxt.get("tool_calls", 0)),
        "tokens": {
            "input": int(bt.get("input", 0)) + int(nt.get("input", 0)),
            "cache_read": int(bt.get("cache_read", 0)) + int(nt.get("cache_read", 0)),
            "output": int(bt.get("output", 0)) + int(nt.get("output", 0)),
            "reasoning": int(bt.get("reasoning", 0)) + int(nt.get("reasoning", 0)),
        },
        "final_reply": nxt.get("final_reply") or base.get("final_reply") or "",
        "errors": list(dict.fromkeys([*(base.get("errors") or []), *(nxt.get("errors") or [])]))[:8],
    }


def run_opencode_streaming(
    cmd: list[str],
    *,
    cwd: Path,
    log_path: Path,
    err_path: Path,
    timeout: int,
    stall_timeout: int,
    append_log: bool = False,
) -> tuple[int, str, str]:
    """Stream OpenCode CLI output live with wall-clock + idle-stall watchdog.

    Returns (exit_code, outcome_tag, session_id_seen_live).
    outcome_tag is one of: "ok", "error", "timeout", "stalled".
    """
    mode = "a" if append_log else "w"
    last_activity = [time.monotonic()]
    live_session_id = [""]
    lock = threading.Lock()

    proc = subprocess.Popen(  # noqa: S603
        cmd,
        cwd=str(cwd),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
    )

    def _pump_stdout() -> None:
        if proc.stdout is None:
            return
        with log_path.open(mode, encoding="utf-8") as out_f:
            for line in proc.stdout:
                out_f.write(line)
                out_f.flush()
                with lock:
                    last_activity[0] = time.monotonic()
                    if not live_session_id[0] and '"sessionID"' in line:
                        try:
                            evt = json.loads(line)
                            sid = evt.get("sessionID")
                            if isinstance(sid, str) and sid:
                                live_session_id[0] = sid
                        except json.JSONDecodeError:
                            pass

    def _pump_stderr() -> None:
        if proc.stderr is None:
            return
        with err_path.open(mode, encoding="utf-8") as err_f:
            for line in proc.stderr:
                err_f.write(line)
                err_f.flush()
                with lock:
                    last_activity[0] = time.monotonic()

    t_out = threading.Thread(target=_pump_stdout, daemon=True)
    t_err = threading.Thread(target=_pump_stderr, daemon=True)
    t_out.start()
    t_err.start()

    start = time.monotonic()
    outcome = "ok"
    while proc.poll() is None:
        now = time.monotonic()
        with lock:
            idle_for = now - last_activity[0]
        if now - start > timeout:
            outcome = "timeout"
            proc.terminate()
            break
        if stall_timeout > 0 and idle_for > stall_timeout:
            outcome = "stalled"
            proc.terminate()
            break
        time.sleep(0.25)

    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)

    t_out.join(timeout=3)
    t_err.join(timeout=3)
    if proc.stdout is not None:
        proc.stdout.close()
    if proc.stderr is not None:
        proc.stderr.close()

    rc = proc.returncode if proc.returncode is not None else -1
    if outcome == "ok" and rc != 0:
        outcome = "error"
    if outcome == "timeout":
        rc = 124
    elif outcome == "stalled":
        rc = 125
    return rc, outcome, live_session_id[0]


def _is_transient_failure(outcome: str, parsed: dict[str, Any], stderr_tail: str) -> bool:
    if outcome == "stalled":
        return True
    if outcome == "error":
        combined = "\n".join([*(parsed.get("errors") or []), stderr_tail])
        if TRANSIENT_ERR_RE.search(combined):
            return True
        if int(parsed.get("steps", 0)) == 0 and not parsed.get("final_reply"):
            return True
    return False


def _matches_any_glob(rel_path: str, patterns: list[str]) -> bool:
    norm = rel_path.replace("\\", "/").lstrip("./")
    for raw_pat in patterns:
        pat = raw_pat.replace("\\", "/").lstrip("./")
        if not pat:
            continue
        if pat.endswith("/") and (norm.startswith(pat) or norm == pat.rstrip("/")):
            return True
        if fnmatch.fnmatch(norm, pat) or norm == pat or norm.startswith(pat + "/"):
            return True
    return False


def get_changed_files_since_checkpoint(work_dir: Path, checkpoint: dict[str, Any], loop_dir_name: str) -> list[str]:
    """Return exact paths created or modified during this DeepSeek run (hash-accurate)."""
    if not _is_git_repo(work_dir):
        return []
    pre_hashes: dict[str, str] = dict(checkpoint.get("pre_hashes") or {})
    cur_tracked = set(
        ln.strip()
        for ln in _run_git(work_dir, ["diff", "--name-only"]).stdout.splitlines()
        if ln.strip()
    ) | set(
        ln.strip()
        for ln in _run_git(work_dir, ["diff", "--cached", "--name-only"]).stdout.splitlines()
        if ln.strip()
    )
    cur_untracked = set(
        ln.strip()
        for ln in _run_git(work_dir, ["ls-files", "--others", "--exclude-standard"]).stdout.splitlines()
        if ln.strip()
    )
    loop_prefix = loop_dir_name.rstrip("/") + "/"
    changed: list[str] = []
    for rel in sorted(cur_tracked | cur_untracked):
        if rel.startswith(loop_prefix):
            continue
        if rel not in pre_hashes:
            changed.append(rel)
        elif _file_sha256(work_dir / rel) != pre_hashes[rel]:
            changed.append(rel)
    return changed


def scan_diff_red_flags(
    work_dir: Path,
    changed_files: list[str],
    *,
    allowed_paths: list[str],
    forbidden_paths: list[str],
    diff_excludes: list[str],
    max_files_changed: int,
    no_float_paths: list[str] | None = None,
) -> dict[str, Any]:
    """Deterministic Cheat, Scope & Regression Detector over current git diff."""
    forbidden_hits: list[str] = []
    outside_allowed: list[str] = []
    lint_suppressions: list[str] = []
    test_weakening: list[str] = []
    float_in_money: list[str] = []
    large_deletions: list[str] = []
    money_patterns = list(no_float_paths) if no_float_paths is not None else []

    for path in changed_files:
        if forbidden_paths and _matches_any_glob(path, forbidden_paths):
            forbidden_hits.append(path)
        if allowed_paths and not _matches_any_glob(path, allowed_paths):
            outside_allowed.append(path)

    changed_set = set(changed_files)
    diff_text = (
        _run_git(work_dir, ["diff", "--unified=0", "HEAD"]).stdout
        if (changed_set and _has_git_head(work_dir))
        else ""
    )
    current_file = ""
    is_new_file = False
    is_test_file = False
    is_code_file = False
    added_asserts = 0
    removed_asserts = 0
    deletions_in_file = 0

    def _flush_file_checks() -> None:
        if not current_file or current_file not in changed_set or _matches_any_glob(current_file, diff_excludes):
            return
        if is_test_file and not is_new_file and removed_asserts > added_asserts:
            test_weakening.append(
                f"{current_file}: removed {removed_asserts} assertion(s), added only {added_asserts}"
            )
        if deletions_in_file > 150:
            large_deletions.append(f"{current_file}: -{deletions_in_file} lines deleted")

    for line in diff_text.splitlines():
        if line.startswith("diff --git "):
            _flush_file_checks()
            parts = line.split(" b/", 1)
            current_file = parts[1].strip() if len(parts) == 2 else ""
            is_new_file = False
            is_code_file = Path(current_file).suffix.lower() in CODE_EXTENSIONS
            is_test_file = is_code_file and (
                current_file.startswith("tests/")
                or "/tests/" in current_file
                or Path(current_file).name.startswith("test_")
            )
            added_asserts = 0
            removed_asserts = 0
            deletions_in_file = 0
            continue
        if line.startswith("new file mode"):
            is_new_file = True
            continue
        if not current_file or current_file not in changed_set or _matches_any_glob(current_file, diff_excludes):
            continue
        if line.startswith("+++") or line.startswith("---"):
            continue
        if line.startswith("+"):
            body = line[1:]
            if is_code_file and LINT_SUPPRESSION_RE.search(body):
                lint_suppressions.append(f"{current_file}: {body.strip()[:120]}")
            if is_test_file and TEST_SKIP_RE.search(body):
                test_weakening.append(f"{current_file}: added skip/xfail -> {body.strip()[:120]}")
            if is_test_file and ASSERT_RE.search(body):
                added_asserts += 1
            if (
                is_code_file
                and money_patterns
                and _matches_any_glob(current_file, money_patterns)
                and FLOAT_CALL_RE.search(body)
            ):
                float_in_money.append(f"{current_file}: {body.strip()[:120]}")
        elif line.startswith("-"):
            body = line[1:]
            deletions_in_file += 1
            if is_test_file and ASSERT_RE.search(body):
                removed_asserts += 1
    _flush_file_checks()

    # Also scan newly created untracked code files for lint suppressions & skip markers
    untracked_set = (
        set(
            ln.strip()
            for ln in _run_git(work_dir, ["ls-files", "--others", "--exclude-standard"]).stdout.splitlines()
            if ln.strip()
        )
        if _is_git_repo(work_dir)
        else set()
    )
    for rel in changed_files:
        if rel not in untracked_set or _matches_any_glob(rel, diff_excludes):
            continue
        if Path(rel).suffix.lower() not in CODE_EXTENSIONS:
            continue
        fp = work_dir / rel
        if not fp.is_file() or fp.stat().st_size > 250_000:
            continue
        is_tf = rel.startswith("tests/") or Path(rel).name.startswith("test_")
        for idx, body in enumerate(fp.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
            if LINT_SUPPRESSION_RE.search(body):
                lint_suppressions.append(f"{rel}:{idx}: {body.strip()[:120]}")
            if is_tf and TEST_SKIP_RE.search(body):
                test_weakening.append(f"{rel}:{idx}: added skip/xfail -> {body.strip()[:120]}")
            if money_patterns and _matches_any_glob(rel, money_patterns) and FLOAT_CALL_RE.search(body):
                float_in_money.append(f"{rel}:{idx}: {body.strip()[:120]}")

    file_count_warning = (
        [f"Changed {len(changed_files)} files (plan max_files_changed={max_files_changed})"]
        if len(changed_files) > max_files_changed
        else []
    )

    flags: dict[str, Any] = {
        "forbidden_path_violations": forbidden_hits[:20],
        "outside_allowed_paths": outside_allowed[:20],
        "lint_suppressions_added": lint_suppressions[:20],
        "test_weakening_detected": test_weakening[:20],
        "float_in_money_diff": float_in_money[:20],
        "large_deletion_warnings": large_deletions[:10],
        "file_count_warnings": file_count_warning,
    }
    blocking_count = (
        len(flags["forbidden_path_violations"])
        + len(flags["lint_suppressions_added"])
        + len(flags["test_weakening_detected"])
        + len(flags["float_in_money_diff"])
    )
    flags["has_blocking_flags"] = blocking_count > 0
    flags["total_flags"] = blocking_count + len(outside_allowed) + len(large_deletions) + len(file_count_warning)
    return flags


def _run_shell_check(command: str, cwd: Path, timeout: int = 300) -> dict[str, Any]:
    """Run a configured verification command without shell injection via shlex split."""
    start = time.monotonic()
    argv = shlex.split(command, posix=(os.name != "nt"))
    if not argv:
        return {"command": command, "passed": True, "exit_code": 0, "duration_sec": 0, "tail": ""}
    resolved = shutil.which(argv[0])
    if resolved:
        argv[0] = resolved
    try:
        proc = subprocess.run(  # noqa: S603
            argv,
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        combined = (proc.stdout + "\n" + proc.stderr).strip()
        tail_lines = combined.splitlines()[-40:]
        return {
            "command": command,
            "passed": proc.returncode == 0,
            "exit_code": proc.returncode,
            "duration_sec": round(time.monotonic() - start, 2),
            "tail": "\n".join(tail_lines)[-2000:],
        }
    except subprocess.TimeoutExpired:
        return {
            "command": command,
            "passed": False,
            "exit_code": 124,
            "duration_sec": round(time.monotonic() - start, 2),
            "tail": f"Check timed out after {timeout}s.",
        }
    except OSError as exc:
        return {
            "command": command,
            "passed": False,
            "exit_code": 127,
            "duration_sec": round(time.monotonic() - start, 2),
            "tail": str(exc),
        }


def run_tier1_checks(
    work_dir: Path,
    changed_files: list[str],
    repo_cfg: RepoConfig,
    plan_meta: PlanMeta,
) -> list[dict[str, Any]]:
    """Run fast local checks + targeted tests on modified/added test files."""
    cmds = list(dict.fromkeys([*repo_cfg.fast_checks, *plan_meta.fast_checks]))
    changed_tests = [
        p
        for p in changed_files
        if p.endswith(".py")
        and (p.startswith("tests/") or Path(p).name.startswith("test_"))
        and (work_dir / p).is_file()
    ]
    if changed_tests and repo_cfg.targeted_test_cmd and "{test_files}" in repo_cfg.targeted_test_cmd:
        joined = " ".join(changed_tests[:10])
        cmds.append(repo_cfg.targeted_test_cmd.replace("{test_files}", joined))

    results: list[dict[str, Any]] = []
    for cmd in cmds:
        results.append(_run_shell_check(cmd, work_dir, timeout=180))
    return results


def summarize_changed_python_symbols(work_dir: Path, changed_files: list[str]) -> list[str]:
    """Summarize top-level functions & classes in changed Python files via stdlib AST."""
    summary: list[str] = []
    for rel in changed_files[:20]:
        if not rel.endswith(".py"):
            continue
        fp = work_dir / rel
        if not fp.is_file() or fp.stat().st_size > 300_000:
            continue
        try:
            tree = ast.parse(fp.read_text(encoding="utf-8", errors="replace"))
        except SyntaxError:
            summary.append(f"- `{rel}`: [SyntaxError while parsing AST]")
            continue
        syms = [
            f"{'class' if isinstance(n, ast.ClassDef) else 'def'} {n.name}"
            for n in tree.body
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
        ]
        if syms:
            preview = ", ".join(syms[:10]) + (f" (+{len(syms) - 10} more)" if len(syms) > 10 else "")
            summary.append(f"- `{rel}`: {preview}")
    return summary


def write_audit_dossier(
    loop_dir: Path,
    work_dir: Path,
    *,
    model: str,
    profile: str,
    session_id: str,
    elapsed_sec: int,
    repair_rounds_used: int,
    parsed: dict[str, Any],
    changed_files: list[str],
    tier1_results: list[dict[str, Any]],
    tier2_result: dict[str, Any] | None,
    red_flags: dict[str, Any],
    diff_excludes: list[str],
) -> Path:
    """Write a compact, high-signal Markdown Audit Dossier for Neon's Phase 3 review."""
    exclude_specs = [f":!{pat}" for pat in diff_excludes]
    diff_stat = (
        _run_git(work_dir, ["diff", "--stat", "HEAD", "--", ".", *exclude_specs]).stdout.strip()
        if _has_git_head(work_dir)
        else ""
    )
    symbols = summarize_changed_python_symbols(work_dir, changed_files)

    lines: list[str] = [
        "# DeepSeek Executor v2 — Audit Dossier",
        "",
        f"- **Model:** `{model}` (profile: `{profile}`)",
        f"- **Session ID:** `{session_id}`",
        f"- **Duration:** {elapsed_sec}s | **Auto-Repair Rounds:** {repair_rounds_used}",
        f"- **Steps / Tool Calls:** {parsed.get('steps', 0)} / {parsed.get('tool_calls', 0)}",
        f"- **Tokens:** `{json.dumps(parsed.get('tokens', {}))}`",
        "",
        "## 1. Automated Verification Scorecard",
    ]
    if tier1_results:
        for res in tier1_results:
            badge = "PASS" if res["passed"] else f"FAIL (exit {res['exit_code']})"
            lines.append(f"- **[{badge}]** `{res['command']}` ({res['duration_sec']}s)")
    else:
        lines.append("- *(Tier 1 verification skipped)*")

    if tier2_result is not None:
        badge = "PASS" if tier2_result["passed"] else f"FAIL (exit {tier2_result['exit_code']})"
        lines.append(f"- **[FULL GATE: {badge}]** `{tier2_result['command']}` ({tier2_result['duration_sec']}s)")

    lines.extend(["", "## 2. Cheat, Scope & Regression Red Flags"])
    if red_flags["total_flags"] == 0:
        lines.append("- **CLEAN — 0 red flags detected.**")
    else:
        for key in (
            "forbidden_path_violations",
            "outside_allowed_paths",
            "lint_suppressions_added",
            "test_weakening_detected",
            "float_in_money_diff",
            "large_deletion_warnings",
            "file_count_warnings",
        ):
            items = red_flags.get(key) or []
            if items:
                lines.append(f"- **{key} ({len(items)}):**")
                for item in items:
                    lines.append(f"  - `{item}`")

    lines.extend(["", "## 3. Code Diff Stat (Excluding Static Bundles & JSON Datasets)", "```text"])
    lines.append(diff_stat or "(no tracked diff)")
    lines.append("```")

    if symbols:
        lines.extend(["", "## 4. Changed Python Symbols", *symbols])

    dossier_path = loop_dir / "AUDIT_DOSSIER.md"
    dossier_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return dossier_path


def create_worktree(repo_root: Path, loop_dir: Path, slice_name: str) -> tuple[Path, str]:
    """Create an isolated git worktree under `<loop_dir>/worktrees/<slice_name>`."""
    safe = re.sub(r"[^a-zA-Z0-9._-]+", "-", slice_name.strip()).strip("-")
    if not safe:
        raise ValueError("Invalid worktree slice name.")
    branch = f"executor/{safe}"
    wt_path = loop_dir / "worktrees" / safe
    wt_path.parent.mkdir(parents=True, exist_ok=True)
    if wt_path.exists():
        return wt_path, branch
    proc = _run_git(repo_root, ["worktree", "add", "-B", branch, str(wt_path), "HEAD"])
    if proc.returncode != 0:
        raise RuntimeError(f"Failed to create git worktree: {proc.stderr.strip()}")
    return wt_path, branch


def cleanup_worktree(repo_root: Path, loop_dir: Path, slice_name: str) -> dict[str, Any]:
    """Remove an isolated git worktree and its temporary executor branch."""
    safe = re.sub(r"[^a-zA-Z0-9._-]+", "-", slice_name.strip()).strip("-")
    branch = f"executor/{safe}"
    wt_path = loop_dir / "worktrees" / safe
    rm_proc = _run_git(repo_root, ["worktree", "remove", "--force", str(wt_path)])
    br_proc = _run_git(repo_root, ["branch", "-D", branch])
    return {
        "status": "ok" if rm_proc.returncode == 0 else "error",
        "worktree": str(wt_path),
        "branch": branch,
        "worktree_msg": (rm_proc.stdout + rm_proc.stderr).strip(),
        "branch_msg": (br_proc.stdout + br_proc.stderr).strip(),
    }


def _write_auto_repair_plan(
    loop_dir: Path,
    *,
    round_num: int,
    failed_checks: list[dict[str, Any]],
    red_flags: dict[str, Any],
) -> Path:
    """Write a surgical repair brief fed back into DeepSeek's cached session."""
    lines = [
        f"# Auto-Repair Round {round_num}",
        "",
        "Fix EVERY automated failure and red flag below cleanly without weakening tests or adding lint suppressions:",
        "",
    ]
    for chk in failed_checks:
        lines.append(f"## Failed Check: `{chk['command']}` (exit {chk['exit_code']})")
        lines.append("```text")
        lines.append(chk["tail"] or "(no output)")
        lines.append("```")
        lines.append("")

    if red_flags.get("has_blocking_flags"):
        lines.append("## Blocking Red Flags (MUST FIX)")
        for key in (
            "forbidden_path_violations",
            "lint_suppressions_added",
            "test_weakening_detected",
            "float_in_money_diff",
        ):
            for item in red_flags.get(key) or []:
                lines.append(f"- `{key}`: {item}")
        lines.append("")

    repair_path = loop_dir / "AUTO_REPAIR.md"
    repair_path.write_text("\n".join(lines), encoding="utf-8")
    return repair_path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="DeepSeek Executor v2 — Pro OpenCode Go runner with auto-repair & audit dossier."
    )
    parser.add_argument("--plan", default="", help="Path to sprint plan or fix-list markdown file.")
    parser.add_argument(
        "--profile",
        default="",
        choices=("", "deep", "fast", "balanced"),
        help="Execution profile: deep (flash#max), fast (flash-fast#max), balanced (flash).",
    )
    parser.add_argument("--model", default="", help="Explicit OpenCode Go model override.")
    parser.add_argument("--session", default="", help="Existing OpenCode session ID to resume.")
    parser.add_argument("--fix", action="store_true", help="Treat --plan as a Neon audit fix list.")
    parser.add_argument("--prompt", default="", help="Optional explicit prompt override (smoke test).")
    parser.add_argument("--timeout", type=int, default=1200, help="Max total seconds per run (default: 1200).")
    parser.add_argument(
        "--stall-timeout",
        type=int,
        default=240,
        help="Idle-stall watchdog seconds with 0 output (default: 240; 0 disables).",
    )
    parser.add_argument("--retries", type=int, default=1, help="Auto-retries on transient/stall errors.")
    parser.add_argument(
        "--auto-repair",
        type=int,
        default=2,
        help="Max Tier-1 auto-repair loops inside DeepSeek before waking Neon (default: 2; 0 disables).",
    )
    parser.add_argument(
        "--no-verify",
        action="store_true",
        help="Skip post-run Tier 1 verification and auto-repair (useful for quick smoke tests).",
    )
    parser.add_argument(
        "--run-full-gate",
        action="store_true",
        help="After Tier 1 passes, also run the repo's full gate command once inside the wrapper.",
    )
    parser.add_argument("--rollback", action="store_true", help="Roll back edits since last checkpoint.")
    parser.add_argument("--rollback-all", action="store_true", help="Roll back ALL tracked/untracked changes.")
    parser.add_argument("--add-gotcha", default="", help="Append a repeatable rule to `.agents/gotchas.md`.")
    parser.add_argument("--worktree", default="", help="Run inside an isolated git worktree slice.")
    parser.add_argument("--cleanup-worktree", default="", help="Remove a finished git worktree slice.")
    args = parser.parse_args(argv)

    repo_root = Path.cwd()
    repo_cfg = load_repo_config(repo_root)
    loop_dir = repo_root / repo_cfg.loop_dir
    loop_dir.mkdir(parents=True, exist_ok=True)
    ensure_loop_dir_excluded(repo_root, repo_cfg.loop_dir)

    if args.add_gotcha.strip():
        target = append_gotcha(repo_root, args.add_gotcha)
        print(json.dumps({"status": "ok", "gotchas_file": str(target), "added": args.add_gotcha.strip()}, indent=2))
        return 0

    if args.cleanup_worktree.strip():
        res = cleanup_worktree(repo_root, loop_dir, args.cleanup_worktree)
        print(json.dumps(res, indent=2))
        return 0 if res["status"] == "ok" else 1

    if args.rollback or args.rollback_all:
        res = rollback_checkpoint(repo_root, loop_dir, rollback_all=args.rollback_all)
        print(json.dumps(res, indent=2))
        return 0 if res["status"] == "ok" else 1

    if not args.plan and not args.prompt:
        print(json.dumps({"status": "error", "error": "Either --plan or --prompt is required."}))
        return 2

    plan_path = Path(args.plan) if args.plan else (loop_dir / "PROMPT_ONLY.md")
    if not args.prompt and not plan_path.is_file():
        print(json.dumps({"status": "error", "error": f"Plan file not found: {plan_path}"}))
        return 2

    plan_text = plan_path.read_text(encoding="utf-8", errors="replace") if plan_path.is_file() else ""
    plan_meta = parse_plan_metadata(plan_text)
    chosen_profile = args.profile or plan_meta.profile or DEFAULT_PROFILE

    try:
        cli_path = find_opencode_cli()
        model = resolve_model(chosen_profile, args.model)
    except (FileNotFoundError, ValueError) as exc:
        print(json.dumps({"status": "error", "error": str(exc)}))
        return 2

    work_dir = repo_root
    worktree_branch = ""
    if args.worktree.strip():
        try:
            work_dir, worktree_branch = create_worktree(repo_root, loop_dir, args.worktree)
        except (ValueError, RuntimeError) as exc:
            print(json.dumps({"status": "error", "error": str(exc)}))
            return 2

    log_path = loop_dir / "last_run.jsonl"
    err_path = loop_dir / "last_run.stderr.log"
    checkpoint = capture_checkpoint(work_dir, loop_dir)
    gotchas = load_gotchas(repo_root)

    def _invoke_once(
        message: str,
        *,
        attach_file: Path | None,
        session_id: str,
        title_tag: str,
        append_log: bool,
    ) -> tuple[int, str, dict[str, Any], str]:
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
            title_tag,
            "--format",
            "json",
        ]
        if session_id:
            cmd.extend(["--session", session_id])
        if attach_file and attach_file.is_file():
            cmd.extend(["--file", str(attach_file.resolve())])
        cmd.append(message)

        rc, outcome, live_sid = run_opencode_streaming(
            cmd,
            cwd=work_dir,
            log_path=log_path,
            err_path=err_path,
            timeout=args.timeout,
            stall_timeout=args.stall_timeout,
            append_log=append_log,
        )
        parsed = parse_jsonl_events(log_path)
        if not parsed.get("session_id") and live_sid:
            parsed["session_id"] = live_sid
        stderr_tail = ""
        if err_path.is_file():
            err_lines = [ln for ln in err_path.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]
            if err_lines:
                stderr_tail = "\n".join(err_lines[-10:])[:800]
        return rc, outcome, parsed, stderr_tail

    start_total = time.monotonic()
    base_message = args.prompt.strip() or build_executor_prompt(
        plan_path,
        is_fix_round=args.fix,
        repo_cfg=repo_cfg,
        plan_meta=plan_meta,
        gotchas=gotchas,
        work_dir=work_dir,
    )
    title_tag = f"{repo_root.name} ({'Fix' if args.fix else 'Sprint'}): {plan_path.stem}"

    active_session = args.session.strip()
    rc = 1
    outcome = "error"
    parsed_total: dict[str, Any] = {}
    stderr_tail = ""

    for attempt in range(max(0, args.retries) + 1):
        rc, outcome, parsed_one, stderr_tail = _invoke_once(
            base_message if attempt == 0 else "Continue from where you stopped and finish all remaining steps cleanly.",
            attach_file=None if (args.prompt or attempt > 0) else plan_path,
            session_id=active_session,
            title_tag=title_tag,
            append_log=(attempt > 0),
        )
        parsed_total = _merge_parsed_stats(parsed_total, parsed_one)
        active_session = str(parsed_total.get("session_id") or active_session)
        if outcome == "ok":
            break
        if attempt < args.retries and _is_transient_failure(outcome, parsed_one, stderr_tail):
            time.sleep(5)
            continue
        break

    changed_files = get_changed_files_since_checkpoint(work_dir, checkpoint, repo_cfg.loop_dir)
    forbidden_all = list(dict.fromkeys([*repo_cfg.default_forbidden_paths, *plan_meta.forbidden_paths]))
    tier1_results: list[dict[str, Any]] = []
    tier2_result: dict[str, Any] | None = None
    red_flags = scan_diff_red_flags(
        work_dir,
        changed_files,
        allowed_paths=plan_meta.allowed_paths,
        forbidden_paths=forbidden_all,
        diff_excludes=repo_cfg.diff_excludes,
        max_files_changed=plan_meta.max_files_changed,
        no_float_paths=repo_cfg.no_float_paths,
    )
    repair_rounds_used = 0

    should_verify = not args.no_verify and not args.prompt and outcome == "ok"
    if should_verify:
        for repair_round in range(max(0, args.auto_repair) + 1):
            tier1_results = run_tier1_checks(work_dir, changed_files, repo_cfg, plan_meta)
            red_flags = scan_diff_red_flags(
                work_dir,
                changed_files,
                allowed_paths=plan_meta.allowed_paths,
                forbidden_paths=forbidden_all,
                diff_excludes=repo_cfg.diff_excludes,
                max_files_changed=plan_meta.max_files_changed,
                no_float_paths=repo_cfg.no_float_paths,
            )
            failed_tier1 = [c for c in tier1_results if not c["passed"]]
            needs_repair = bool(failed_tier1) or bool(red_flags["has_blocking_flags"])

            full_cmd = plan_meta.full_gate or repo_cfg.full_gate_cmd
            if not needs_repair and args.run_full_gate and full_cmd:
                tier2_result = _run_shell_check(full_cmd, work_dir, timeout=600)
                if not tier2_result["passed"]:
                    failed_tier1 = [tier2_result]
                    needs_repair = True

            if not needs_repair:
                break
            if repair_round >= args.auto_repair or not active_session:
                break

            repair_rounds_used += 1
            repair_plan = _write_auto_repair_plan(
                loop_dir,
                round_num=repair_rounds_used,
                failed_checks=failed_tier1,
                red_flags=red_flags,
            )
            repair_msg = build_executor_prompt(
                repair_plan,
                is_fix_round=True,
                repo_cfg=repo_cfg,
                plan_meta=plan_meta,
                gotchas=gotchas,
                work_dir=work_dir,
            )
            rc, outcome, parsed_fix, stderr_tail = _invoke_once(
                repair_msg,
                attach_file=repair_plan,
                session_id=active_session,
                title_tag=f"{title_tag} [Auto-Repair {repair_rounds_used}]",
                append_log=True,
            )
            parsed_total = _merge_parsed_stats(parsed_total, parsed_fix)
            active_session = str(parsed_total.get("session_id") or active_session)
            changed_files = get_changed_files_since_checkpoint(work_dir, checkpoint, repo_cfg.loop_dir)
            if outcome != "ok":
                break

    elapsed_sec = int(time.monotonic() - start_total)
    dossier_path = write_audit_dossier(
        loop_dir,
        work_dir,
        model=model,
        profile=chosen_profile,
        session_id=active_session,
        elapsed_sec=elapsed_sec,
        repair_rounds_used=repair_rounds_used,
        parsed=parsed_total,
        changed_files=changed_files,
        tier1_results=tier1_results,
        tier2_result=tier2_result,
        red_flags=red_flags,
        diff_excludes=repo_cfg.diff_excludes,
    )

    tier1_ok = all(c["passed"] for c in tier1_results) if tier1_results else True
    tier2_ok = tier2_result["passed"] if tier2_result is not None else True
    overall_ok = outcome == "ok" and tier1_ok and tier2_ok and not red_flags["has_blocking_flags"]

    summary: dict[str, Any] = {
        "status": "ok" if overall_ok else (outcome if outcome != "ok" else "needs_audit_fix"),
        "exit_code": rc,
        "profile": chosen_profile,
        "model": model,
        "duration_sec": elapsed_sec,
        "session_id": active_session,
        "auto_repair_rounds": repair_rounds_used,
        "steps": parsed_total.get("steps", 0),
        "tool_calls": parsed_total.get("tool_calls", 0),
        "tokens": parsed_total.get("tokens", {}),
        "tier1_checks": [
            {"command": c["command"], "passed": c["passed"], "duration_sec": c["duration_sec"]}
            for c in tier1_results
        ],
        "tier2_full_gate": (
            {
                "command": tier2_result["command"],
                "passed": tier2_result["passed"],
                "duration_sec": tier2_result["duration_sec"],
            }
            if tier2_result is not None
            else None
        ),
        "red_flags": red_flags,
        "changed_files": changed_files[:40],
        "audit_dossier": dossier_path.as_posix(),
        "raw_log": log_path.as_posix(),
        "final_reply": parsed_total.get("final_reply", ""),
        "errors": parsed_total.get("errors", []),
        "stderr_tail": stderr_tail,
    }
    if worktree_branch:
        script_self = Path(__file__).resolve().as_posix()
        summary["worktree"] = {
            "path": work_dir.as_posix(),
            "branch": worktree_branch,
            "merge_hint": f"git merge --no-ff {worktree_branch}",
            "cleanup_hint": f"python3 {script_self} --cleanup-worktree {args.worktree}",
        }

    print(json.dumps(summary, indent=2))
    return 0 if overall_ok else 1


if __name__ == "__main__":
    sys.exit(main())
