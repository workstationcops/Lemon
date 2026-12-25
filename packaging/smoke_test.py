"""Start the packed app for real, use it, stop it. Run after PyInstaller:

    python packaging/smoke_test.py dist/Lemon

Uses a throwaway data folder, so the books on this computer are never touched.
Standard library only; works for the Windows build and for a local macOS/Linux build.
"""

from __future__ import annotations

import http.client
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

START_TIMEOUT_S = 90


class SmokeFailure(Exception):
    pass


def _program(folder: Path, name: str) -> Path:
    path = folder / (f"{name}.exe" if os.name == "nt" else name)
    if not path.is_file():
        raise SmokeFailure(f"Missing program: {path}")
    return path


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _fetch(
    port: int, path: str, *, body: bytes | None = None, headers: dict[str, str] | None = None
) -> str:
    """One request to the app on this computer (GET, or POST when a body is given)."""
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
    try:
        connection.request("GET" if body is None else "POST", path, body=body, headers=headers or {})
        response = connection.getresponse()
        if response.status != 200:
            raise SmokeFailure(f"{path} answered HTTP {response.status}")
        return response.read().decode("utf-8")
    finally:
        connection.close()


def _wait_for_health(port: int, server: subprocess.Popen[bytes]) -> None:
    deadline = time.monotonic() + START_TIMEOUT_S
    while time.monotonic() < deadline:
        if server.poll() is not None:
            raise SmokeFailure(f"Lemon exited early with code {server.returncode}")
        try:
            if json.loads(_fetch(port, "/health"))["status"] == "ok":
                return
        except (http.client.HTTPException, OSError):
            time.sleep(0.5)
    raise SmokeFailure(f"No answer on port {port} in {START_TIMEOUT_S} seconds")


def _check_browser_parts(folder: Path, port: int) -> None:
    """Ask Lemon works on websites through Playwright, which starts its own helper program."""
    runtime = json.loads(_fetch(port, "/api/v1/browser/playbooks"))["runtime"]
    if not runtime["playwright_installed"]:
        raise SmokeFailure("The packed app cannot use websites: Playwright is missing")
    helpers = [
        path
        for name in ("node.exe", "node")
        for path in folder.rglob(name)
        if path.is_file() and path.parent.name == "driver"
    ]
    if not helpers:
        raise SmokeFailure("The packed app cannot use websites: Playwright's helper is missing")
    subprocess.run([str(helpers[0]), "--version"], check=True, timeout=60)  # noqa: S603


def _use_app(port: int) -> None:
    identity = json.loads(_fetch(port, "/api/v1/app/identity"))
    home = _fetch(port, "/")
    token = re.search(r'name="lemon-csrf-token" content="([^"]+)"', home)
    asset = re.search(r'src="(/static/assets/[^"]+)"', home)
    if token is None or asset is None:
        raise SmokeFailure("The home page is missing the screens or the security token")
    _fetch(port, asset.group(1))
    # Loading the sample brand reads the bundled datasets and writes the database.
    _fetch(
        port,
        "/api/v1/workspace/seed-sample",
        body=b"{}",
        headers={
            "Content-Type": "application/json",
            "Origin": f"http://127.0.0.1:{port}",
            "X-Lemon-CSRF": token.group(1),
        },
    )
    state = json.loads(_fetch(port, "/api/v1/workspace/state"))
    if not state.get("total_bills"):
        raise SmokeFailure("The sample brand loaded no bills")
    print(f"  Lemon {identity['version']} answered; sample brand has {state['total_bills']} bills")


def run(folder: Path) -> None:
    app = _program(folder, "Lemon")
    cli = _program(folder, "lemon-cli")
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        env = dict(
            os.environ,
            LOCALAPPDATA=tmp,
            LEMON_CONFIG_PATH=str(Path(tmp) / "config.json"),
            LEMON_OFFLINE_MODE="1",
            LEMON_NO_BROWSER="1",
            LEMON_NO_DIALOG="1",
        )
        env.pop("LEMON_DATA_DIR", None)
        env.pop("LEMON_DB_PATH", None)
        log_path = Path(tmp) / "Lemon" / "logs" / "lemon.log"
        port = _free_port()
        server = subprocess.Popen(  # noqa: S603  # the program that was just built
            [str(app), "--no-browser", "--port", str(port)], env=env
        )
        try:
            _wait_for_health(port, server)
            _use_app(port)
            _check_browser_parts(folder, port)
            if not log_path.is_file() or "starting at" not in log_path.read_text(encoding="utf-8"):
                raise SmokeFailure(f"No log file written at {log_path}")
            subprocess.run(  # noqa: S603
                [str(cli), "--stop", "--port", str(port)], env=env, check=True, timeout=60
            )
            if server.wait(timeout=30) != 0:
                raise SmokeFailure(f"Lemon closed with exit code {server.returncode}")
            status = subprocess.run(  # noqa: S603
                [str(cli), "secrets", "status", "--no-keyring"],
                env=env,
                check=True,
                timeout=60,
                capture_output=True,
            )
            if b"GEMINI_API_KEY" not in status.stdout:
                raise SmokeFailure("lemon-cli secrets status printed no keys")
            # Without its model files the free reader would leave every photo to the founder.
            subprocess.run([str(cli), "reader-check"], env=env, check=True, timeout=120)  # noqa: S603
            # Once more with the Windows credential store, which the packed app must load.
            subprocess.run(  # noqa: S603
                [str(cli), "secrets", "status"],
                env=env,
                check=True,
                timeout=60,
                capture_output=True,
            )
        except Exception:
            if log_path.is_file():
                print("--- lemon.log ---")
                print(log_path.read_text(encoding="utf-8", errors="replace")[-6000:])
            raise
        finally:
            if server.poll() is None:
                server.kill()
                server.wait(timeout=30)


def main() -> int:
    if len(sys.argv) != 2:
        print("Usage: python packaging/smoke_test.py <folder with the built app>")
        return 2
    try:
        run(Path(sys.argv[1]).resolve())
    except (SmokeFailure, subprocess.SubprocessError, OSError) as exc:
        print(f"Smoke test FAILED: {exc}")
        return 1
    print("Smoke test PASSED (start, use, log file, stop, secrets status).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
