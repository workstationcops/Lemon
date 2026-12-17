"""Frozen Windows launcher for Lemon D2C Tax & Books OS.

Starts the loopback-only local server via ``src.cli.main`` and writes a
secret-safe startup log (exception class + timestamp only, never environment
variables or secret values) if an unexpected fatal error occurs.
"""

from __future__ import annotations

import logging
import multiprocessing
import sys
from datetime import datetime, timezone

from src.cli import main
from src.paths import get_user_data_dir

logger = logging.getLogger(__name__)


def _write_startup_error_log(exc: BaseException) -> None:
    try:
        log_dir = get_user_data_dir()
        log_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
        log_path = log_dir / "startup.log"
        with log_path.open("a", encoding="utf-8") as handle:
            handle.write(f"[{stamp}] startup_error={type(exc).__name__}\n")
    except Exception as log_exc:
        logger.debug("Could not write startup log: %s", type(log_exc).__name__)


def run() -> int:
    multiprocessing.freeze_support()
    try:
        result = main()
        return int(result) if isinstance(result, int) else 0
    except SystemExit as exc:
        code = exc.code
        if isinstance(code, int):
            return code
        return 0 if code is None else 1
    except KeyboardInterrupt:
        return 130
    except Exception as exc:
        _write_startup_error_log(exc)
        print(
            "Lemon could not start. Please check "
            "%LOCALAPPDATA%\\Lemon\\startup.log and try again."
        )
        return 1


if __name__ == "__main__":
    sys.exit(run())
