"""Live terminal watcher for OpenCode Go (DeepSeek V4.1 Flash) runs in Lemon.

Tails `.lemon_loop/last_run.jsonl` in real time and prints clean, plain-English
progress (files read/edited, commands run, DeepSeek replies, and token counts)
with ZERO extra tokens burned in Antigravity Neon.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime
from pathlib import Path


def _short_path(raw: str, repo_root: Path) -> str:
    text = raw.strip()
    if not text:
        return ""
    try:
        rel = Path(text).resolve().relative_to(repo_root.resolve())
        return rel.as_posix()
    except Exception:
        return text


def _format_tool_use(part: dict[str, object], repo_root: Path) -> str:
    tool = str(part.get("tool") or "tool").upper()
    state = part.get("state") if isinstance(part.get("state"), dict) else {}
    inp = state.get("input") if isinstance(state.get("input"), dict) else {}
    status = str(state.get("status") or "")

    detail = ""
    for key in ("path", "filePath", "file_path"):
        val = inp.get(key)
        if isinstance(val, str) and val.strip():
            detail = _short_path(val, repo_root)
            break
    if not detail and isinstance(inp.get("command"), str):
        cmd = " ".join(inp["command"].split())
        detail = cmd[:120] + ("..." if len(cmd) > 120 else "")
    if not detail and isinstance(inp.get("pattern"), str):
        detail = f"pattern={inp['pattern']}"
    if not detail and isinstance(inp.get("description"), str):
        detail = inp["description"][:100]
    if not detail:
        title = state.get("title")
        if isinstance(title, str) and title.strip():
            detail = title.strip()

    status_tag = f" [{status}]" if status and status != "completed" else ""
    return f"  [{tool:<6}] {detail}{status_tag}"


def _format_event(raw_line: str, repo_root: Path, state: dict[str, object]) -> list[str]:
    line = raw_line.strip()
    if not line or not line.startswith("{"):
        return []
    try:
        event = json.loads(line)
    except json.JSONDecodeError:
        return []

    out: list[str] = []
    ts_ms = event.get("timestamp")
    ts = (
        datetime.fromtimestamp(ts_ms / 1000).strftime("%H:%M:%S")
        if isinstance(ts_ms, (int, float))
        else datetime.now().strftime("%H:%M:%S")
    )

    sid = event.get("sessionID")
    if isinstance(sid, str) and sid and sid != state.get("session_id"):
        state["session_id"] = sid
        state["step"] = 0
        out.append(f"\n=== DeepSeek V4.1 Flash Session: {sid} ({ts}) ===")

    etype = event.get("type", "")
    part = event.get("part") if isinstance(event.get("part"), dict) else {}

    if etype == "step_start":
        step_num = int(state.get("step", 0)) + 1
        state["step"] = step_num
        out.append(f"[{ts}] Step {step_num} started...")
    elif etype == "tool_use":
        out.append(f"[{ts}]{_format_tool_use(part, repo_root)}")
    elif etype == "text":
        txt = part.get("text")
        if isinstance(txt, str) and txt.strip():
            preview = txt.strip()
            if len(preview) > 500:
                preview = preview[:500] + "\n  ... [trimmed for readability]"
            out.append(f"[{ts}] DeepSeek:\n  " + preview.replace("\n", "\n  "))
    elif etype == "error":
        err = event.get("error") or part.get("error") or line
        out.append(f"[{ts}] [ERROR] {str(err)[:300]}")
    elif etype == "step_finish":
        reason = str(part.get("reason") or "")
        tokens = part.get("tokens") if isinstance(part.get("tokens"), dict) else {}
        t_in = int(tokens.get("input", 0) or 0)
        t_out = int(tokens.get("output", 0) or 0)
        cache = tokens.get("cache") if isinstance(tokens.get("cache"), dict) else {}
        t_cache = int(cache.get("read", 0) or 0)
        out.append(
            f"[{ts}] Step finished ({reason}) | in={t_in:,} cache={t_cache:,} out={t_out:,}"
        )

    return out


def watch(log_path: Path, repo_root: Path, once: bool = False) -> int:
    print("============================================================")
    print("  Lemon — Live DeepSeek V4.1 Flash Watcher (0 Neon tokens)  ")
    print(f"  Watching: {log_path}")
    print("  Press Ctrl+C to close.")
    print("============================================================")
    sys.stdout.flush()

    offset = 0
    state: dict[str, object] = {"session_id": "", "step": 0}
    waiting_printed = False

    while True:
        if not log_path.is_file():
            if not waiting_printed:
                print("Waiting for AGY to start a DeepSeek V4.1 Flash run...")
                sys.stdout.flush()
                waiting_printed = True
            if once:
                return 0
            time.sleep(0.5)
            continue

        waiting_printed = False
        size = log_path.stat().st_size
        if size < offset:
            # New sprint run started and truncated last_run.jsonl
            offset = 0
            state = {"session_id": "", "step": 0}
            print("\n--- New DeepSeek V4.1 Flash run detected ---")
            sys.stdout.flush()

        if size > offset:
            with log_path.open("r", encoding="utf-8", errors="replace") as fh:
                fh.seek(offset)
                chunk = fh.read()
                offset = fh.tell()
            for raw_line in chunk.splitlines():
                for rendered in _format_event(raw_line, repo_root, state):
                    print(rendered)
            sys.stdout.flush()

        if once:
            return 0
        time.sleep(0.4)


def main() -> int:
    parser = argparse.ArgumentParser(description="Live tailer for Lemon DeepSeek V4.1 Flash runs.")
    parser.add_argument(
        "--log",
        default=".lemon_loop/last_run.jsonl",
        help="Path to JSONL log file (default: .lemon_loop/last_run.jsonl).",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Print current log contents and exit (for testing).",
    )
    args = parser.parse_args()
    repo_root = Path.cwd()
    try:
        return watch(repo_root / args.log, repo_root, once=args.once)
    except KeyboardInterrupt:
        print("\nWatcher closed.")
        return 0


if __name__ == "__main__":
    sys.exit(main())
