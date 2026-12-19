"""Self-contained unit tests for DeepSeek Executor v2 (0 live API calls)."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import run_deepseek as rd  # noqa: E402


def _git(cwd: Path, *args: str) -> None:
    git_bin = shutil.which("git")
    if not git_bin:
        raise RuntimeError("git not found")
    subprocess.run(  # noqa: S603
        [git_bin, *args],
        cwd=str(cwd),
        check=True,
        capture_output=True,
        text=True,
    )


def _init_temp_repo(root: Path) -> None:
    _git(root, "init")
    _git(root, "config", "user.email", "test@example.com")
    _git(root, "config", "user.name", "Test User")
    (root / "src" / "engine").mkdir(parents=True)
    (root / "tests").mkdir(parents=True)
    (root / "frontend").mkdir(parents=True)
    (root / "src" / "engine" / "tax.py").write_text(
        'from decimal import Decimal\n\ndef add_tax(x: Decimal) -> Decimal:\n    return x * Decimal("1.05")\n',
        encoding="utf-8",
    )
    (root / "tests" / "test_tax.py").write_text(
        "import unittest\n\nclass T(unittest.TestCase):\n    def test_one(self):\n        self.assertEqual(1, 1)\n        self.assertTrue(True)\n",
        encoding="utf-8",
    )
    (root / "frontend" / "App.tsx").write_text("export const App = () => null;\n", encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "initial")


class TestDeepSeekExecutorV2(unittest.TestCase):
    def test_profile_resolution_and_free_tier_block(self) -> None:
        self.assertEqual(rd.resolve_model("deep", ""), "opencode-go/deepseek-v4.1-flash#max")
        self.assertEqual(rd.resolve_model("fast", ""), "opencode-go/deepseek-v4.1-flash-fast#max")
        self.assertEqual(rd.resolve_model("balanced", ""), "opencode-go/deepseek-v4.1-flash")
        with self.assertRaises(ValueError):
            rd.resolve_model("deep", "opencode/deepseek-v4.1-flash-free")
        with self.assertRaises(ValueError):
            rd.resolve_model("deep", "opencode-go/glm-5.4")
        with self.assertRaises(ValueError):
            rd.resolve_model("unknown_profile", "")

    def test_parse_plan_metadata(self) -> None:
        plan = (
            "# Sprint\n\n"
            "```executor-config\n"
            '{"profile": "fast", "allowed_paths": ["src/engine/"], '
            '"forbidden_paths": ["frontend/"], "fast_checks": ["ruff check src"], '
            '"full_gate": "pytest", "max_files_changed": 5}\n'
            "```\n"
        )
        meta = rd.parse_plan_metadata(plan)
        self.assertEqual(meta.profile, "fast")
        self.assertEqual(meta.allowed_paths, ["src/engine/"])
        self.assertEqual(meta.forbidden_paths, ["frontend/"])
        self.assertEqual(meta.fast_checks, ["ruff check src"])
        self.assertEqual(meta.full_gate, "pytest")
        self.assertEqual(meta.max_files_changed, 5)

    def test_repo_config_auto_detect_and_exclude(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_temp_repo(root)
            (root / "package.json").write_text('{"name": "demo"}\n', encoding="utf-8")
            cfg = rd.load_repo_config(root)
            self.assertEqual(cfg.loop_dir, ".executor_loop")
            self.assertEqual(cfg.full_gate_cmd, "npm test")

            rd.ensure_loop_dir_excluded(root, cfg.loop_dir)
            exclude_txt = (root / ".git" / "info" / "exclude").read_text(encoding="utf-8")
            self.assertIn(".executor_loop/", exclude_txt)

    def test_gotchas_append_and_dedup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rd.append_gotcha(root, "Always use Decimal strings for INR math.")
            rd.append_gotcha(root, "Always use Decimal strings for INR math.")
            gotchas = rd.load_gotchas(root)
            matches = [g for g in gotchas if "Decimal strings for INR math" in g]
            self.assertEqual(len(matches), 1)

    def test_checkpoint_and_surgical_rollback_preserves_preexisting_work(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_temp_repo(root)
            loop_dir = root / ".executor_loop"
            loop_dir.mkdir()

            # Pre-existing dirty file before DeepSeek runs
            (root / "frontend" / "App.tsx").write_text("export const App = () => 'kept';\n", encoding="utf-8")
            rd.capture_checkpoint(root, loop_dir)

            # Simulated DeepSeek edits + new untracked file
            (root / "src" / "engine" / "tax.py").write_text("# broken edit\n", encoding="utf-8")
            (root / "src" / "engine" / "extra.py").write_text("x = 1\n", encoding="utf-8")

            res = rd.rollback_checkpoint(root, loop_dir, rollback_all=False)
            self.assertEqual(res["status"], "ok")
            self.assertIn("src/engine/tax.py", res["reverted_tracked"])
            self.assertIn("src/engine/extra.py", res["removed_untracked"])
            self.assertFalse((root / "src" / "engine" / "extra.py").exists())
            self.assertIn("Decimal", (root / "src" / "engine" / "tax.py").read_text(encoding="utf-8"))
            self.assertIn("kept", (root / "frontend" / "App.tsx").read_text(encoding="utf-8"))

    def test_cheat_and_scope_red_flag_detector(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_temp_repo(root)
            loop_dir = root / ".executor_loop"
            loop_dir.mkdir()
            cp = rd.capture_checkpoint(root, loop_dir)

            # Introduce sneaky shortcuts & forbidden file edit
            (root / "src" / "engine" / "tax.py").write_text(
                "def add_tax(x):  # type: ignore\n    return float(x) * 1.05  # noqa: E501\n",
                encoding="utf-8",
            )
            (root / "tests" / "test_tax.py").write_text(
                "import unittest\n\nclass T(unittest.TestCase):\n    @unittest.skip('flaky')\n    def test_one(self):\n        pass\n",
                encoding="utf-8",
            )
            (root / "frontend" / "App.tsx").write_text("export const App = () => 'bad';\n", encoding="utf-8")

            changed = rd.get_changed_files_since_checkpoint(root, cp, ".executor_loop")
            flags = rd.scan_diff_red_flags(
                root,
                changed,
                allowed_paths=["src/engine/", "tests/"],
                forbidden_paths=["frontend/"],
                diff_excludes=rd.DEFAULT_DIFF_EXCLUDES,
                max_files_changed=2,
                no_float_paths=["src/engine/"],
            )
            self.assertTrue(flags["has_blocking_flags"])
            self.assertIn("frontend/App.tsx", flags["forbidden_path_violations"])
            self.assertIn("frontend/App.tsx", flags["outside_allowed_paths"])
            self.assertTrue(flags["lint_suppressions_added"])
            self.assertTrue(flags["test_weakening_detected"])
            self.assertTrue(flags["float_in_money_diff"])
            self.assertTrue(flags["file_count_warnings"])

            # Verify Audit Dossier writes cleanly with AST symbols
            dossier = rd.write_audit_dossier(
                loop_dir,
                root,
                model=rd.DEFAULT_MODEL,
                profile="deep",
                session_id="ses_test_123",
                elapsed_sec=12,
                repair_rounds_used=1,
                parsed={"steps": 2, "tool_calls": 4, "tokens": {"input": 100}},
                changed_files=changed,
                tier1_results=[{"command": "ruff check", "passed": True, "exit_code": 0, "duration_sec": 0.4}],
                tier2_result=None,
                red_flags=flags,
                diff_excludes=rd.DEFAULT_DIFF_EXCLUDES,
            )
            dossier_txt = dossier.read_text(encoding="utf-8")
            self.assertIn("def add_tax", dossier_txt)
            self.assertIn("forbidden_path_violations", dossier_txt)

    def test_streaming_stall_watchdog_and_session_capture(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            log_path = root / "last_run.jsonl"
            err_path = root / "last_run.stderr.log"

            # Emit 1 JSONL line with sessionID then hang forever -> watchdog must kill in ~1s
            script = (
                'import sys, time; '
                'print(\'{"type":"step_start","sessionID":"ses_watchdog_99"}\', flush=True); '
                'time.sleep(30)'
            )
            rc, outcome, sid = rd.run_opencode_streaming(
                [sys.executable, "-c", script],
                cwd=root,
                log_path=log_path,
                err_path=err_path,
                timeout=10,
                stall_timeout=1,
            )
            self.assertEqual(outcome, "stalled")
            self.assertEqual(rc, 125)
            self.assertEqual(sid, "ses_watchdog_99")
            parsed = rd.parse_jsonl_events(log_path)
            self.assertEqual(parsed["session_id"], "ses_watchdog_99")
            self.assertEqual(parsed["steps"], 1)

    def test_isolated_worktree_create_and_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_temp_repo(root)
            loop_dir = root / ".executor_loop"
            loop_dir.mkdir()

            wt_path, branch = rd.create_worktree(root, loop_dir, "parser-slice")
            self.assertTrue(wt_path.is_dir())
            self.assertEqual(branch, "executor/parser-slice")
            self.assertTrue((wt_path / "src" / "engine" / "tax.py").is_file())

            clean = rd.cleanup_worktree(root, loop_dir, "parser-slice")
            self.assertEqual(clean["status"], "ok")
            self.assertFalse(wt_path.exists())

    def test_preexisting_dirty_and_markdown_not_falsely_flagged(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_temp_repo(root)
            loop_dir = root / ".executor_loop"
            loop_dir.mkdir()

            # Pre-existing dirty file before run (must NOT be blamed on DeepSeek)
            (root / "frontend" / "App.tsx").write_text("// eslint-disable\nexport const App = () => null;\n", encoding="utf-8")
            cp = rd.capture_checkpoint(root, loop_dir)

            # DeepSeek writes only a Markdown doc mentioning lint suppression -> must NOT trigger code lint flag
            (root / "README.md").write_text("Never add `" + "# " + "noqa` in Python.\n", encoding="utf-8")
            changed = rd.get_changed_files_since_checkpoint(root, cp, ".executor_loop")
            self.assertEqual(changed, ["README.md"])
            flags = rd.scan_diff_red_flags(
                root,
                changed,
                allowed_paths=[],
                forbidden_paths=["frontend/"],
                diff_excludes=rd.DEFAULT_DIFF_EXCLUDES,
                max_files_changed=10,
            )
            self.assertFalse(flags["has_blocking_flags"])
            self.assertEqual(flags["total_flags"], 0)

    def test_non_lemon_repo_allows_floats_and_no_git_graceful(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Non-git directory with float math (e.g., ML/graphics project) must not crash or false-flag
            loop_dir = root / ".executor_loop"
            loop_dir.mkdir()
            cp = rd.capture_checkpoint(root, loop_dir)
            self.assertFalse(cp["is_git"])
            self.assertEqual(rd.get_changed_files_since_checkpoint(root, cp, ".executor_loop"), [])

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_temp_repo(root)
            loop_dir = root / ".executor_loop"
            loop_dir.mkdir()
            cp = rd.capture_checkpoint(root, loop_dir)
            (root / "src" / "engine" / "physics.py").write_text("def gravity(m):\n    return float(m) * 9.81\n", encoding="utf-8")
            changed = rd.get_changed_files_since_checkpoint(root, cp, ".executor_loop")
            # Without no_float_paths configured, ordinary repos can freely use float()!
            flags = rd.scan_diff_red_flags(
                root,
                changed,
                allowed_paths=[],
                forbidden_paths=[],
                diff_excludes=rd.DEFAULT_DIFF_EXCLUDES,
                max_files_changed=10,
                no_float_paths=[],
            )
            self.assertFalse(flags["has_blocking_flags"])
            self.assertEqual(flags["float_in_money_diff"], [])

    def test_repo_executor_json_when_present(self) -> None:
        repo_root = Path(__file__).resolve().parents[4]
        if not (repo_root / ".agents" / "executor.json").is_file():
            return
        cfg = rd.load_repo_config(repo_root)
        self.assertEqual(cfg.loop_dir, ".lemon_loop")
        self.assertIn("checks.gate", cfg.full_gate_cmd)
        self.assertTrue(any("lint_decimal_money" in c for c in cfg.fast_checks))
        self.assertTrue(json.dumps(cfg.project_invariants))


if __name__ == "__main__":
    unittest.main()
