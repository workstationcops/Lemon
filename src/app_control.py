"""Small shared state between the launcher and the running server: how to stop it.

Standard library only. ``src.cli`` registers the running server here, and the
"Quit Lemon" API asks for it to stop.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from pathlib import Path

APP_ID = "lemon-d2c-os"

_shutdown: Callable[[], None] | None = None


def register_shutdown(callback: Callable[[], None] | None) -> None:
    global _shutdown
    _shutdown = callback


def can_shutdown() -> bool:
    return _shutdown is not None


def request_shutdown() -> None:
    if _shutdown is not None:
        _shutdown()


def instance_id(db_path: Path) -> str:
    """Tell apart two Lemons on one computer (another Windows user, a test copy).

    Two processes with the same books file share an id; the path itself is not exposed.
    """
    resolved = str(db_path.expanduser().resolve())
    return hashlib.sha256(resolved.encode("utf-8")).hexdigest()[:16]
