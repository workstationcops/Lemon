"""Lemon's error log: a small rotating file that never holds secrets.

``<user data>/logs/lemon.log`` (``%LOCALAPPDATA%\\Lemon\\logs\\lemon.log`` on Windows),
about 1 MB per file with 5 older copies. Every line, tracebacks included, is passed
through :func:`mask_sensitive` before it is written. Standard library only, so the
launcher can use it before anything else is imported.
"""

from __future__ import annotations

import ctypes
import io
import logging
import os
import re
import sys
import threading
from collections.abc import Buffer
from logging.handlers import RotatingFileHandler
from pathlib import Path
from types import TracebackType
from typing import TextIO

from src.paths import get_user_data_dir

MAX_LOG_BYTES = 1_048_576
LOG_BACKUP_COUNT = 5
MASK = "[hidden]"
LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"

# Values that are secrets by their shape alone.
_SHAPED_SECRETS = re.compile(
    r"(?:AIza|AQ\.)[0-9A-Za-z_\-]{10,}"
    r"|(?<![A-Za-z0-9])sk-[A-Za-z0-9_\-]{12,}"
    r"|rzp_(?:live|test)_[A-Za-z0-9]{6,}"
    r"|(?<![A-Za-z0-9])(?:cohere_|llx-|ak_|shp(?:at|ss|ca|pa)_|GOCSPX-)[0-9A-Za-z_\-]{10,}"
    r"|ya29\.[0-9A-Za-z_\-]{10,}"
    r"|eyJ[A-Za-z0-9_\-]{6,}\.[A-Za-z0-9_\-]{6,}\.[A-Za-z0-9_\-]+"
)
_BEARER = re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._~+/=\-]{8,}")
_URL_LOGIN = re.compile(r"(?<=://)[^/\s:@]+:[^/\s@]+(?=@)")
_URL_QUERY = re.compile(r"(?i)([?&](?:key|code|access_token|token)=)[^&\s\"']+")
# name=value / "name": "value" for anything whose name says it is secret.
_NAMED_SECRET = re.compile(
    r"(?i)([A-Za-z0-9_\-]*"
    r"(?:api[_\-]?key|secret|token|passw(?:or)?d|pwd|authorization|cookie|csrf|\botp)"
    r"[A-Za-z0-9_\-]*[\"']?\s*[:=]\s*)"
    r"(\"[^\"\n]*\"|'[^'\n]*'"
    r"|(?:[a-z]{4} ){3}[a-z]{4}"
    r"|(?:(?:bearer|basic)\s+)?[^\s,;&\"'}\])]+)"
)
_GSTIN = re.compile(
    r"(?i)(?<![A-Z0-9])\d{2}[A-Z]{5}\d{4}[A-Z][A-Z0-9]Z[A-Z0-9](?![A-Z0-9])"
)
_PAN = re.compile(r"(?i)(?<![A-Z0-9])[A-Z]{5}\d{4}[A-Z](?![A-Z0-9])")

_handlers: list[logging.Handler] = []
_windowed = False


def mask_sensitive(text: str) -> str:
    """Return text with keys, tokens, passwords, GSTINs and PANs replaced."""
    text = _URL_LOGIN.sub(MASK, text)
    text = _NAMED_SECRET.sub(rf"\1{MASK}", text)
    text = _BEARER.sub(rf"\1 {MASK}", text)
    text = _URL_QUERY.sub(rf"\1{MASK}", text)
    text = _SHAPED_SECRETS.sub(MASK, text)
    text = _GSTIN.sub(MASK, text)
    return _PAN.sub(MASK, text)


class MaskingFormatter(logging.Formatter):
    """Mask the finished line, so messages and tracebacks are both covered."""

    def format(self, record: logging.LogRecord) -> str:
        return mask_sensitive(super().format(record))


def get_log_path() -> Path:
    return get_user_data_dir() / "logs" / "lemon.log"


def setup_logging() -> list[logging.Handler]:
    """Send the app's log records to the log file (and the console when there is one).

    Returns the handlers added by this call, for :func:`remove_handlers`; an empty
    list means logging was already set up.
    """
    if _handlers:
        return []
    added: list[logging.Handler] = []
    path = get_log_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        added.append(
            RotatingFileHandler(
                path,
                maxBytes=MAX_LOG_BYTES,
                backupCount=LOG_BACKUP_COUNT,
                encoding="utf-8",
                delay=True,
            )
        )
    except OSError as exc:
        print(f"Lemon could not open its log file: {exc}", file=sys.stderr)
    if sys.stderr is not None and not _windowed:
        added.append(logging.StreamHandler(sys.stderr))
    formatter = MaskingFormatter(LOG_FORMAT)
    root = logging.getLogger()
    for handler in added:
        handler.setFormatter(formatter)
        root.addHandler(handler)
    _handlers.extend(added)
    root.setLevel(logging.INFO)
    # These log full request URLs at INFO; they add noise and risk.
    for noisy in ("httpx", "httpcore"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    return added


def remove_handlers(handlers: list[logging.Handler]) -> None:
    root = logging.getLogger()
    for handler in handlers:
        root.removeHandler(handler)
        handler.close()
        if handler in _handlers:
            _handlers.remove(handler)


def install_crash_hooks() -> None:
    """Write uncaught errors, from any thread, to the log with their traceback."""
    logger = logging.getLogger("lemon.crash")

    def _hook(
        exc_type: type[BaseException], exc: BaseException, tb: TracebackType | None
    ) -> None:
        logger.critical("Lemon stopped on an error", exc_info=(exc_type, exc, tb))

    def _thread_hook(args: threading.ExceptHookArgs) -> None:
        if args.exc_value is not None:
            _hook(args.exc_type, args.exc_value, args.exc_traceback)

    sys.excepthook = _hook
    threading.excepthook = _thread_hook


class _LogWriter(io.RawIOBase):
    """Byte sink behind stdout/stderr in the no-console app: whole lines go to the log."""

    def __init__(self, logger_name: str, level: int) -> None:
        super().__init__()
        self._logger = logging.getLogger(logger_name)
        self._level = level
        self._pending = b""
        self._busy = False

    def writable(self) -> bool:
        return True

    def write(self, data: Buffer) -> int:
        chunk = bytes(data)
        *lines, self._pending = (self._pending + chunk).split(b"\n")
        # A failing log handler reports to stderr, which is this object: do not loop.
        if not self._busy:
            self._busy = True
            try:
                for line in lines:
                    text = line.decode("utf-8", errors="replace").rstrip("\r")
                    if text.strip():
                        self._logger.log(self._level, text)
            finally:
                self._busy = False
        return len(chunk)


def _log_stream(logger_name: str, level: int) -> TextIO:
    return io.TextIOWrapper(
        io.BufferedWriter(_LogWriter(logger_name, level)),
        encoding="utf-8",
        errors="replace",
        line_buffering=True,
    )


def redirect_missing_streams() -> bool:
    """Replace ``None`` stdout/stderr (no console window). True if the app is windowed."""
    global _windowed
    if sys.stdout is not None and sys.stderr is not None:
        return _windowed
    _windowed = True
    if sys.stdout is None:
        sys.stdout = _log_stream("lemon.stdout", logging.INFO)
    if sys.stderr is None:
        sys.stderr = _log_stream("lemon.stderr", logging.WARNING)
    return True


def is_windowed() -> bool:
    return _windowed


def show_error_box(message: str) -> None:
    """Show a small Windows message box; does nothing elsewhere or when turned off."""
    windll = getattr(ctypes, "windll", None)
    if windll is None or os.environ.get("LEMON_NO_DIALOG", "") == "1":
        return
    mb_icon_error_set_foreground = 0x10 | 0x10000
    windll.user32.MessageBoxW(None, message, "Lemon", mb_icon_error_set_foreground)
