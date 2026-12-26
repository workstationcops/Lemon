"""Local CLI entrypoint for Lemon D2C Tax & Books OS (loopback-only)."""

from __future__ import annotations

import argparse
import getpass
import json
import logging
import os
import socket
import sys
import threading
import time
import webbrowser
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import uvicorn

from src import app_control, app_log
from src import secrets as secret_store
from src.ai import local_client
from src.api.security import CSRF_HEADER_NAME
from src.db.store import resolve_default_db_path
from src.paths import cli_name, get_user_data_dir
from src.version import __version__

logger = logging.getLogger("lemon.cli")

ALLOWED_BIND_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
DEFAULT_PORT = 8000
FALLBACK_PORTS: tuple[int, ...] = tuple(range(8001, 8021))
# Long enough for a second double-click to wait while the first copy is still loading.
ALREADY_RUNNING_WAIT_S = 10.0
SHUTDOWN_WAIT_S = 20.0


class PortUnavailableError(Exception):
    """No usable port; the message is plain English for the founder."""


class AlreadyRunningError(Exception):
    def __init__(self, port: int) -> None:
        super().__init__(port)
        self.port = port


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
        prog=cli_name(),
        description="Start Lemon D2C Tax & Books OS locally on 127.0.0.1.",
        epilog=f"Other commands: {', '.join(sorted(SUBCOMMANDS))}.",
    )
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="Loopback host to bind (127.0.0.1, localhost, or ::1). Default: 127.0.0.1",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help=(
            "TCP port to use (1024-65535). Without it Lemon takes 8000, "
            "or the next free port up to 8020."
        ),
    )
    parser.add_argument(
        "--no-browser",
        action="store_true",
        help="Do not automatically open the browser after startup.",
    )
    parser.add_argument(
        "--stop",
        action="store_true",
        help="Close the Lemon that is running on this computer.",
    )
    parser.add_argument("--version", action="version", version=f"Lemon {__version__}")
    return parser


def _build_secrets_parser() -> argparse.ArgumentParser:
    """Build the `lemon secrets` subcommand parser (never prints raw values)."""
    parser = argparse.ArgumentParser(
        prog=f"{cli_name()} secrets",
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
            if entry.retired:
                print(
                    f"  {entry.key}: no longer used. Remove it with: lemon secrets delete "
                    f"{entry.key}"
                )
            elif entry.configured:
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
        if result.key == "GEMINI_API_KEY":
            if secret_store.read_ai_state().enabled:
                print("Gemini AI is on and stays on every time Lemon starts.")
            else:
                print(
                    f"AI is still off. To switch it on, run: {cli_name()} ai on "
                    "(or open Setup in Lemon)."
                )
        elif result.key == "DATALAB_API_KEY" and secret_store.read_ai_state().datalab_enabled:
            print("Datalab bill reading is on and stays on every time Lemon starts.")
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


def _build_ai_parser() -> argparse.ArgumentParser:
    """Build the `lemon ai` subcommand parser."""
    parser = argparse.ArgumentParser(
        prog=f"{cli_name()} ai",
        description="Switch Lemon's AI reading on or off and set its monthly budget.",
    )
    subparsers = parser.add_subparsers(dest="ai_command")
    subparsers.add_parser("status", help="Show whether AI is on and this month's spend.")
    on_parser = subparsers.add_parser("on", help="Switch AI on after reading what is sent.")
    on_parser.add_argument(
        "--yes", action="store_true", help="Agree to the notice without being asked."
    )
    subparsers.add_parser("off", help="Switch AI off. Lemon then works fully by hand.")
    budget_parser = subparsers.add_parser("budget", help="Set the monthly AI budget.")
    budget_parser.add_argument("rupees", help="Monthly budget in rupees, e.g. 1000.")
    return parser


def _print_ai_status() -> None:
    from src.ai import guard

    status = guard.ai_status()
    if status["enabled"]:
        print("AI is on.")
    elif status["datalab_enabled"]:
        print("AI is on (Datalab bill reading).")
    else:
        print("AI is off: Lemon works fully by hand.")
    key = f"saved {status['key_preview']}" if status["key_saved"] else "not saved"
    print(f"Gemini key: {key}")
    datalab = (
        f"saved {status['datalab_key_preview']} ({'on' if status['datalab_enabled'] else 'off'})"
        if status["datalab_key_saved"]
        else "not saved"
    )
    print(f"Datalab key: {datalab}")
    print(f"Model: {status['model_label']}")
    print(
        f"{status['month_label']}: Rs {status['spent_this_month_inr']} spent of "
        f"Rs {status['monthly_budget_inr']} ({status['calls_this_month']} AI calls)."
    )
    if status["paused"]:
        print(status["pause_reason"])


def _run_ai_cli(argv: Sequence[str]) -> int:
    """Execute `lemon ai ...` subcommands."""
    parser = _build_ai_parser()
    args = parser.parse_args(list(argv))
    command = getattr(args, "ai_command", None)
    if not command:
        parser.print_help()
        return 2

    try:
        if command == "status":
            _print_ai_status()
        elif command == "off":
            secret_store.update_ai_settings(enabled=False)
            print("AI is off. Lemon works fully by hand.")
        elif command == "budget":
            secret_store.update_ai_settings(monthly_budget_inr=str(args.rupees))
            print(f"Monthly AI budget saved: Rs {secret_store.read_ai_budget()}.")
        else:
            state = secret_store.read_ai_state()
            if not (state.key_saved or state.datalab_saved):
                print(
                    f"Save your Gemini key first: {cli_name()} secrets set GEMINI_API_KEY",
                    file=sys.stderr,
                )
                return 2
            secret_store.update_ai_settings(consent=True, enabled=True)
            print("AI is on and stays on every time Lemon starts.")
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    return 0


# Commands after the program name. A new one is a parser plus one entry here.
def _run_reader_check(argv: Sequence[str]) -> int:
    """Whether the free reader for photos works in this copy of Lemon."""
    from src.ingest import invoice_qr, page_reader

    is_working = page_reader.works() and invoice_qr.works()
    print(f"The free photo reader {'works' if is_working else 'does not work'}.")
    return 0 if is_working else 1


SUBCOMMANDS: dict[str, Callable[[Sequence[str]], int]] = {
    "secrets": _run_secrets_cli,
    "ai": _run_ai_cli,
    "reader-check": _run_reader_check,
}


def _bind_host(host: str) -> str:
    return "::1" if host == "::1" else "127.0.0.1"


def _has_listener(host: str, port: int) -> bool:
    try:
        with socket.create_connection((_bind_host(host), port), timeout=0.3):
            return True
    except OSError:
        return False


def _claim_socket(host: str, port: int) -> socket.socket | None:
    """Reserve the port for this process, or return None if something else has it."""
    # Windows lets a second program bind 127.0.0.1 beside a 0.0.0.0 listener, so ask first.
    if _has_listener(host, port):
        return None
    family = socket.AF_INET6 if host == "::1" else socket.AF_INET
    sock = socket.socket(family, socket.SOCK_STREAM)
    try:
        exclusive = getattr(socket, "SO_EXCLUSIVEADDRUSE", None)
        if exclusive is not None:
            sock.setsockopt(socket.SOL_SOCKET, exclusive, 1)
        else:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((_bind_host(host), port))
        sock.listen(128)
    except OSError:
        sock.close()
        return None
    return sock


def _this_instance() -> str:
    return app_control.instance_id(resolve_default_db_path())


def _is_this_lemon(host: str, port: int, *, timeout_s: float = ALREADY_RUNNING_WAIT_S) -> bool:
    """True if the program on this port is Lemon, working on the same books."""
    identity = local_client.read_lemon_identity(host, port, timeout_s=timeout_s)
    return bool(
        identity
        and identity.get("app") == app_control.APP_ID
        and identity.get("instance") == _this_instance()
    )


def _run_file() -> Path:
    return get_user_data_dir() / "running.json"


def _read_recorded_port() -> int | None:
    try:
        port = json.loads(_run_file().read_text(encoding="utf-8"))["port"]
        return port if isinstance(port, int) and 1024 <= port <= 65535 else None
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _record_port(port: int) -> None:
    try:
        _run_file().parent.mkdir(parents=True, exist_ok=True)
        _run_file().write_text(json.dumps({"port": port}), encoding="utf-8")
    except OSError as exc:
        logger.warning("Could not note the port Lemon is using: %s", exc)


def _forget_port(port: int) -> None:
    if _read_recorded_port() == port:
        _run_file().unlink(missing_ok=True)


def _choose_socket(host: str, requested: int | None) -> tuple[socket.socket, int]:
    """Reserve the port to serve on.

    Raises AlreadyRunningError if this Lemon is already open, PortUnavailableError if
    no port can be used.
    """
    if requested is not None:
        sock = _claim_socket(host, requested)
        if sock is None:
            raise PortUnavailableError(
                f"Port {requested} is already in use by another program. "
                "Close that program, or start Lemon without --port to let it pick a free one."
            )
        return sock, requested

    recorded = _read_recorded_port()
    if recorded is not None and _has_listener(host, recorded) and _is_this_lemon(host, recorded):
        raise AlreadyRunningError(recorded)
    for port in (DEFAULT_PORT, *FALLBACK_PORTS):
        sock = _claim_socket(host, port)
        if sock is not None:
            return sock, port
        if _is_this_lemon(host, port):
            raise AlreadyRunningError(port)
    raise PortUnavailableError(
        f"Ports {DEFAULT_PORT} to {FALLBACK_PORTS[-1]} are all in use. "
        "Close other programs, or restart the computer, and open Lemon again."
    )


def _url(host: str, port: int) -> str:
    url_host = f"[{host}]" if ":" in host else host
    return f"http://{url_host}:{port}/"


def _open_browser(url: str) -> None:
    try:
        webbrowser.open(url)
    except Exception as exc:
        logger.warning("Could not open the browser (%s). Open %s yourself.", type(exc).__name__, url)


def _open_browser_when_ready(host: str, port: int, url: str, timeout_s: float = 30.0) -> None:
    """Wait until Lemon answers, then open the browser."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if local_client.read_lemon_identity(host, port, timeout_s=2.0):
            break
        time.sleep(0.15)
    _open_browser(url)


def _fail(message: str, code: int) -> int:
    print(f"Error: {message}", file=sys.stderr)
    if app_log.is_windowed():
        app_log.show_error_box(f"{message}\n\nDetails: {app_log.get_log_path()}")
    return code


def _run_server(sock: socket.socket, host: str, port: int) -> bool:
    """Serve until asked to stop. False if Lemon could not start."""
    from src.api.main import app as fastapi_app

    # log_config=None keeps uvicorn's messages and tracebacks going to Lemon's log.
    server = uvicorn.Server(
        uvicorn.Config(
            fastapi_app,
            host=host,
            port=port,
            log_config=None,
            access_log=False,
            timeout_graceful_shutdown=10,
        )
    )
    app_control.register_shutdown(lambda: setattr(server, "should_exit", True))
    try:
        server.run(sockets=[sock])
    except SystemExit:
        return False  # uvicorn exits this way when startup fails; the cause is in the log
    finally:
        app_control.register_shutdown(None)
    return server.started


def _serve(host: str, requested_port: int | None, *, open_browser: bool) -> int:
    added_handlers = app_log.setup_logging()
    try:
        try:
            sock, port = _choose_socket(host, requested_port)
        except AlreadyRunningError as running:
            url = _url(host, running.port)
            print(f"Lemon is already running at {url}")
            if open_browser:
                _open_browser(url)
            return 0
        except PortUnavailableError as exc:
            return _fail(str(exc), 1)

        url = _url(host, port)
        if requested_port is None and port != DEFAULT_PORT:
            print(f"Port {DEFAULT_PORT} is busy, so Lemon is using port {port}.")
        print(f"Lemon D2C Tax & Books OS running locally at {url}")
        print("To close it: Setup > Quit Lemon, or press Ctrl+C in this window.")
        logger.info("Lemon %s starting at %s", __version__, url)
        _record_port(port)
        if open_browser:
            threading.Thread(
                target=_open_browser_when_ready, args=(host, port, url), daemon=True
            ).start()
        try:
            started = _run_server(sock, host, port)
        finally:
            sock.close()
            _forget_port(port)
        if not started:
            return _fail("Lemon could not start. The details are in the log file.", 1)
        logger.info("Lemon closed")
        return 0
    finally:
        app_log.remove_handlers(added_handlers)


def _stop_lemon(host: str, requested_port: int | None) -> int:
    """Close the running Lemon (same books only) and wait until it has stopped."""
    if requested_port is not None:
        ports = [requested_port]
    else:
        recorded = _read_recorded_port()
        ports = list(
            dict.fromkeys(
                port for port in (recorded, DEFAULT_PORT, *FALLBACK_PORTS) if port is not None
            )
        )
    with ThreadPoolExecutor(max_workers=len(ports)) as pool:
        ours = pool.map(lambda port: _is_this_lemon(host, port, timeout_s=3.0), ports)
        running = [port for port, mine in zip(ports, ours, strict=True) if mine]
    if not running:
        print("Lemon is not running.")
        return 0
    for port in running:
        if not local_client.request_lemon_quit(host, port, csrf_header=CSRF_HEADER_NAME):
            return _fail(f"Lemon on port {port} did not agree to close.", 1)
        deadline = time.monotonic() + SHUTDOWN_WAIT_S
        while _has_listener(host, port):
            if time.monotonic() > deadline:
                return _fail(f"Lemon on port {port} is taking too long to close.", 1)
            time.sleep(0.2)
        print(f"Lemon on port {port} is closed.")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    """Start Lemon's FastAPI server bound strictly to loopback and open the UI."""
    raw_argv = list(argv) if argv is not None else sys.argv[1:]
    if raw_argv and raw_argv[0] in SUBCOMMANDS:
        return SUBCOMMANDS[raw_argv[0]](raw_argv[1:])

    parser = build_parser()
    args = parser.parse_args(raw_argv)

    try:
        host = validate_bind_host(args.host)
    except ValueError as exc:
        return _fail(str(exc), 2)

    if args.port is not None and not 1024 <= args.port <= 65535:
        return _fail(f"Port {args.port} out of range (expected 1024-65535).", 2)

    if args.stop:
        return _stop_lemon(host, args.port)

    open_browser = not args.no_browser and os.environ.get("LEMON_NO_BROWSER", "") != "1"
    return _serve(host, args.port, open_browser=open_browser)


if __name__ == "__main__":
    raise SystemExit(main())
