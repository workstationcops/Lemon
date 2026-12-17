"""Local CLI entrypoint for Lemon D2C Tax & Books OS (loopback-only)."""

from __future__ import annotations

import argparse
import getpass
import logging
import os
import socket
import sys
import threading
import time
import webbrowser
from collections.abc import Sequence
from pathlib import Path

import uvicorn

from src import secrets as secret_store
from src.paths import is_frozen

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


def _build_secrets_parser() -> argparse.ArgumentParser:
    """Build the `lemon secrets` subcommand parser (never prints raw values)."""
    parser = argparse.ArgumentParser(
        prog="lemon secrets",
        description="Manage Lemon API keys and secrets securely on this computer.",
    )
    subparsers = parser.add_subparsers(dest="secrets_command")

    status_parser = subparsers.add_parser(
        "status", help="Show masked status for every supported secret."
    )
    status_parser.add_argument(
        "--no-keyring",
        action="store_true",
        help="Ignore Windows Credential Manager / OS keyring and inspect local config only.",
    )

    set_parser = subparsers.add_parser(
        "set", help="Store one supported API key securely."
    )
    set_parser.add_argument("key", help="Allowlisted secret key name, e.g. GEMINI_API_KEY.")
    set_parser.add_argument(
        "--value-stdin",
        action="store_true",
        help="Read the secret value from standard input instead of a hidden prompt.",
    )
    set_parser.add_argument(
        "--no-keyring",
        action="store_true",
        help="Store in the local config JSON fallback instead of the OS keyring.",
    )

    delete_parser = subparsers.add_parser("delete", help="Delete one stored secret.")
    delete_parser.add_argument("key", help="Allowlisted secret key name to delete.")
    delete_parser.add_argument(
        "--no-keyring",
        action="store_true",
        help="Only remove the local config JSON fallback entry.",
    )

    migrate_parser = subparsers.add_parser(
        "migrate-env", help="Move plaintext .env secrets into secure storage."
    )
    migrate_parser.add_argument(
        "--env-path", default=".env", help="Path to the .env file (default: .env)."
    )
    migrate_parser.add_argument(
        "--scrub",
        action="store_true",
        help="Blank migrated secret lines in the .env file after moving them.",
    )
    migrate_parser.add_argument(
        "--no-keyring",
        action="store_true",
        help="Store migrated secrets in local config JSON instead of the OS keyring.",
    )
    return parser


def _run_secrets_cli(argv: Sequence[str]) -> int:
    """Execute `lemon secrets ...` subcommands without ever echoing raw values."""
    parser = _build_secrets_parser()
    args = parser.parse_args(list(argv))
    command = getattr(args, "secrets_command", None)
    if not command:
        parser.print_help()
        return 2

    if command == "status":
        allow_keyring = not bool(args.no_keyring)
        available = secret_store.is_keyring_available() if allow_keyring else False
        backend = (
            secret_store.get_keyring_backend_name() if allow_keyring else "disabled"
        )
        print(f"Keyring: {'available' if available else 'unavailable'} ({backend})")
        print(f"Config file: {secret_store.resolve_user_config_path()}")
        statuses = secret_store.list_secret_statuses(allow_keyring=allow_keyring)
        for entry in statuses:
            if entry.configured:
                print(
                    f"  {entry.key}: configured ({entry.source}) {entry.masked_preview}"
                )
            else:
                print(f"  {entry.key}: not configured ({entry.source})")
        return 0

    if command == "set":
        key = str(args.key).strip()
        if args.value_stdin:
            value = sys.stdin.read()
        else:
            value = getpass.getpass(f"Enter value for {key} (hidden): ")
        try:
            result = secret_store.set_secret(
                key,
                value,
                prefer_keyring=not bool(args.no_keyring),
            )
        except ValueError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2
        print(
            f"Saved {result.key} in {result.backend} ({result.masked_preview})."
        )
        return 0

    if command == "delete":
        key = str(args.key).strip()
        try:
            removed = secret_store.delete_secret(
                key,
                allow_keyring=not bool(args.no_keyring),
            )
        except ValueError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2
        state = "removed" if removed else "not found"
        print(f"{key}: {state}.")
        return 0

    if command == "migrate-env":
        summary = secret_store.migrate_dotenv_secrets(
            Path(str(args.env_path)).expanduser(),
            prefer_keyring=not bool(args.no_keyring),
            scrub_dotenv=bool(args.scrub),
        )
        migrated = summary.get("migrated_keys", [])
        skipped = summary.get("skipped_keys", [])
        print(
            f"Migrated {len(migrated)} secret(s); {len(skipped)} key(s) had no value in the file."
        )
        for key in migrated:
            backend = summary.get("backend_by_key", {}).get(key, "local")
            print(f"  {key}: stored ({backend})")
        print(f"Scrubbed .env: {'yes' if summary.get('scrubbed') else 'no'}")
        return 0

    parser.print_help()
    return 2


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
    raw_argv = list(argv) if argv is not None else sys.argv[1:]
    if raw_argv and raw_argv[0] == "secrets":
        return _run_secrets_cli(raw_argv[1:])

    parser = build_parser()
    args = parser.parse_args(raw_argv)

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

    if is_frozen():
        from src.api.main import app as fastapi_app

        uvicorn.run(fastapi_app, host=host, port=port, reload=False)
    else:
        uvicorn.run("src.api.main:app", host=host, port=port, reload=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
