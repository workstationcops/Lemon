"""Runtime path helpers supporting source checkouts and frozen Windows bundles.

Pure Python standard library only: zero AI/HTTP imports, zero floats, and zero
imports from ``src.engine`` or ``src.ai``.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path


def is_frozen() -> bool:
    """Return True when running inside a PyInstaller frozen bundle."""
    return bool(getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"))


def cli_name() -> str:
    """The program a founder types in a terminal to run one of Lemon's commands."""
    return "lemon-cli.exe" if is_frozen() else "lemon"


def get_resource_root() -> Path:
    """Return the directory holding bundled read-only resources (UI, datasets)."""
    if is_frozen():
        bundled = getattr(sys, "_MEIPASS", "")
        if bundled:
            return Path(str(bundled))
    return Path(__file__).resolve().parents[1]


def get_user_data_dir() -> Path:
    """Return the per-user writable data directory (strictly outside the repo)."""
    override = os.getenv("LEMON_DATA_DIR", "").strip()
    if override:
        return Path(override).expanduser()
    local_app_data = os.getenv("LOCALAPPDATA", "").strip()
    if local_app_data:
        return Path(local_app_data) / "Lemon"
    return Path.home() / ".local" / "share" / "Lemon"
