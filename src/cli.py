"""Local CLI entrypoint for Lemon D2C Tax & Books OS (loopback-only)."""

from __future__ import annotations

import argparse
import logging
import os
import socket
import sys
import threading
import time
import webbrowser
from collections.abc import Sequence

import uvicorn

logger = logging.getLogger(__name__)

ALLOWED_BIND_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def validate_bind_host(host: str) -> str:
    """Restrict Lemon server binding strictly to local loopback addresses."""
    cleaned = (host or "").strip()
    if cleaned not in ALLOWED_BIND_HOSTS:
        raise ValueError(
            f"Refusing to bind Lemon to non-loopback host '{host}'. "
            "Allowed hosts: 127.0.0.1, localhost, ::1."
        )
    return cleaned


def build_parser() -> argparse.ArgumentParser:
    """Build CLI argument parser for the local Lemon launcher."""
    parser = argparse.ArgumentParser(
        prog="lemon",
        description="Start Lemon D2C Tax & Books OS locally on 127.0.0.1.",
    )
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="Loopback host to bind (127.0.0.1, localhost, or ::1). Default: 127.0.0.1",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=8000,
        help="TCP port to listen on (1024-65535). Default: 8000",
    )
    parser.add_argument(
        "--no-browser",
        action="store_true",
        help="Do not automatically open the browser after startup.",
    )
    return parser


def _open_browser_when_ready(host: str, port: int, url: str, timeout_s: float = 10.0) -> None:
    """Wait until the local server socket accepts connections, then open the browser."""
    connect_host = "127.0.0.1" if host == "::1" else host
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            with socket.create_connection((connect_host, port), timeout=0.5):
                break
        except OSError:
            time.sleep(0.15)
    try:
        webbrowser.open(url)
    except Exception as exc:
        logger.debug("Could not auto-open browser: %s", type(exc).__name__)


def main(argv: Sequence[str] | None = None) -> int:
    """Start Lemon's FastAPI server bound strictly to loopback and open the UI."""
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    try:
        host = validate_bind_host(args.host)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    port = int(args.port)
    if port < 1024 or port > 65535:
        print(f"Error: Port {port} out of range (expected 1024-65535).", file=sys.stderr)
        return 2

    url_host = f"[{host}]" if ":" in host else host
    url = f"http://{url_host}:{port}/"
    print(f"Lemon D2C Tax & Books OS running locally at {url}")
    print("Press Ctrl+C to stop.")

    if not args.no_browser and os.environ.get("LEMON_NO_BROWSER", "") != "1":
        threading.Thread(
            target=_open_browser_when_ready,
            args=(host, port, url),
            daemon=True,
        ).start()

    uvicorn.run("src.api.main:app", host=host, port=port, reload=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
