"""Frozen Windows launcher for Lemon D2C Tax & Books OS.

Builds both programs: ``Lemon.exe`` (no console window) and ``lemon-cli.exe``.
It sets up the log file before anything else is imported, so a start-up failure is
written to ``%LOCALAPPDATA%\\Lemon\\logs\\lemon.log`` with its traceback (secrets
masked) and, in the windowed app, shown in a message box.
"""

from __future__ import annotations

import logging
import multiprocessing
import sys

from src import app_log


def _report_fatal() -> None:
    logging.getLogger("lemon.launcher").critical("Lemon could not start", exc_info=True)
    message = (
        "Lemon could not start.\n\n"
        f"What went wrong is saved in this file:\n{app_log.get_log_path()}\n\n"
        "Open Lemon again. If it still fails, send that file to whoever helps you."
    )
    if app_log.is_windowed():
        app_log.show_error_box(message)
    else:
        print(message, file=sys.stderr)


def run() -> int:
    multiprocessing.freeze_support()
    windowed = app_log.redirect_missing_streams()
    app_log.setup_logging()
    app_log.install_crash_hooks()
    argv = sys.argv[1:]
    try:
        if windowed and argv and not argv[0].startswith("-"):
            app_log.show_error_box(
                f"'{argv[0]}' needs a command window.\n\n"
                "Use lemon-cli.exe, in the same folder as Lemon.exe."
            )
            return 2
        if not windowed and hasattr(sys.stdout, "reconfigure"):
            # A Windows console that cannot show a character must not crash the command.
            sys.stdout.reconfigure(errors="replace")

        from src.cli import main

        return main(argv)
    except SystemExit as exc:
        code = exc.code
        if isinstance(code, int):
            return code
        return 0 if code is None else 1
    except KeyboardInterrupt:
        return 130
    except Exception:
        _report_fatal()
        return 1


if __name__ == "__main__":
    sys.exit(run())
