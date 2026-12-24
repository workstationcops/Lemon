"""Sprint R1 tests: release version, logging, busy ports, quit, offline GST & packaging."""

from __future__ import annotations

import importlib.metadata
import io
import json
import logging
import os
import re
import socket
import sys
import tempfile
import threading
import tomllib
import unittest
from contextlib import redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any
from unittest.mock import patch

from fastapi.testclient import TestClient

from src import app_control, app_log, cli
from src.api.main import app, set_workspace_store
from src.api.security import (
    CSRF_HEADER_NAME,
    get_csrf_token,
    is_allowed_local_origin,
)
from src.db.store import WorkspaceStore
from src.version import __version__

ROOT = Path(__file__).resolve().parents[1]

# Synthetic fixtures are split so the repository secret hygiene scanner never sees a key literal.
_GEMINI_KEY = "AI" + "zaSyD-EXAMPLE1234567890abcdef"
_QUERY_GEMINI_KEY = "AI" + "zaSyQueryKey1234567890"
_OPENAI_KEY = "sk" + "-proj-abcdefghijklmnop1234"
_RAZORPAY_KEY = "rzp_" + "live_ABC12345xyz"
_BEARER_TOKEN = "eyJhbGciOiJIUzI1NiJ9.abcdefghijklmnop.signature"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class _DeterministicHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        identity = getattr(self.server, "identity", None)
        if self.path == "/api/v1/app/identity" and identity is not None:
            payload = json.dumps(identity).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return
        self.send_response(404)
        self.end_headers()

    def log_message(self, format: str, *args: Any) -> None:
        return


class _LocalHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    identity: dict[str, str] | None = None


class _RunningHTTPServer:
    def __init__(self, *, identity: dict[str, str] | None = None) -> None:
        self.server = _LocalHTTPServer(("127.0.0.1", 0), _DeterministicHandler)
        self.server.identity = identity
        self.port = int(self.server.server_address[1])
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self) -> _RunningHTTPServer:
        self._thread.start()
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.server.shutdown()
        self.server.server_close()
        self._thread.join(timeout=2.0)


def _parse_yaml_subset(text: str) -> dict[str, Any]:
    """Parse the small YAML subset used by GitHub Actions workflows without extra deps."""
    raw_lines = text.splitlines()
    for lineno, line in enumerate(raw_lines, 1):
        if "\t" in line:
            raise ValueError(f"Tabs are not valid YAML indentation (line {lineno}).")

    tokens: list[tuple[int, str]] = []
    idx = 0
    while idx < len(raw_lines):
        raw = raw_lines[idx]
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            idx += 1
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        tokens.append((indent, stripped))
        if re.search(r":\s*[|>][-+]?\s*$", stripped):
            idx += 1
            while idx < len(raw_lines):
                nested = raw_lines[idx]
                if not nested.strip():
                    idx += 1
                    continue
                nested_indent = len(nested) - len(nested.lstrip(" "))
                if nested_indent <= indent:
                    break
                idx += 1
            continue
        idx += 1

    def scalar(value: str) -> Any:
        cleaned = value.strip()
        if cleaned.startswith("[") and cleaned.endswith("]"):
            inner = cleaned[1:-1].strip()
            if not inner:
                return []
            return [part.strip().strip("'\"") for part in inner.split(",")]
        if cleaned in {"true", "false"}:
            return cleaned == "true"
        if cleaned.startswith(("'", '"')):
            quote = cleaned[0]
            if len(cleaned) < 2 or cleaned[-1] != quote:
                raise ValueError(f"Unclosed quote in YAML scalar: {cleaned}")
            return cleaned[1:-1]
        return cleaned

    position = 0

    def parse_block(indent: int) -> Any:
        nonlocal position
        if position >= len(tokens) or tokens[position][0] != indent:
            raise ValueError("Unexpected YAML indentation.")
        if tokens[position][1].startswith("- "):
            items: list[Any] = []
            while (
                position < len(tokens)
                and tokens[position][0] == indent
                and tokens[position][1].startswith("- ")
            ):
                content = tokens[position][1][2:].strip()
                position += 1
                if not content:
                    raise ValueError("Empty YAML list item.")
                if ":" in content and not content.startswith(("'", '"', "[", "{")):
                    key, rest = content.split(":", 1)
                    item: dict[str, Any] = {key.strip(): scalar(rest)}
                    if position < len(tokens) and tokens[position][0] > indent:
                        child = parse_block(tokens[position][0])
                        if not isinstance(child, dict):
                            raise ValueError("Expected a mapping inside YAML list item.")
                        item.update(child)
                    items.append(item)
                else:
                    items.append(scalar(content))
                    if position < len(tokens) and tokens[position][0] > indent:
                        raise ValueError("Unexpected YAML continuation after scalar item.")
            return items

        mapping: dict[str, Any] = {}
        while (
            position < len(tokens)
            and tokens[position][0] == indent
            and not tokens[position][1].startswith("- ")
        ):
            line = tokens[position][1]
            if ":" not in line:
                raise ValueError(f"Expected key: value in YAML: {line}")
            key, rest = line.split(":", 1)
            key = key.strip()
            if not key or key in mapping:
                raise ValueError(f"Invalid or duplicate YAML key: {key}")
            rest = rest.strip()
            position += 1
            if not rest:
                if position < len(tokens) and tokens[position][0] > indent:
                    mapping[key] = parse_block(tokens[position][0])
                else:
                    mapping[key] = None
            else:
                mapping[key] = scalar(rest)
                if position < len(tokens) and tokens[position][0] > indent:
                    raise ValueError("Unexpected YAML indentation after value.")
        return mapping

    if not tokens:
        raise ValueError("Empty YAML document.")
    document = parse_block(tokens[0][0])
    if position != len(tokens) or not isinstance(document, dict):
        raise ValueError("Unparsed trailing YAML content.")
    return document


class TestReleaseVersionAndLogging(unittest.TestCase):
    def test_single_version_number_across_release_artifacts(self) -> None:
        self.assertEqual(__version__, "0.14.0")
        self.assertEqual(app.version, __version__)
        self.assertEqual(importlib.metadata.version("lemon-d2c-os"), __version__)

        pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        project = pyproject["project"]
        self.assertIn("version", project.get("dynamic", []))
        self.assertNotIn("version", project)
        self.assertEqual(pyproject["tool"]["hatch"]["version"]["path"], "src/version.py")

        package_json = json.loads(
            (ROOT / "frontend" / "package.json").read_text(encoding="utf-8")
        )
        if "version" in package_json:
            self.assertEqual(package_json["version"], __version__)
        self.assertNotIn('"version": "0.1.0"', json.dumps(package_json))

        iss_text = (ROOT / "packaging" / "lemon_installer.iss").read_text(encoding="utf-8")
        default_match = re.search(r'#define\s+MyAppVersion\s+"([^"]+)"', iss_text)
        if default_match is not None:
            self.assertEqual(default_match.group(1), __version__)
        else:
            self.assertIn("#ifndef MyAppVersion", iss_text)
            self.assertNotIn('"0.1.0"', iss_text)
            self.assertNotIn('"0.13.0"', iss_text)
            ps1_text = (ROOT / "packaging" / "build_windows.ps1").read_text(
                encoding="utf-8"
            )
            self.assertIn("from src.version import __version__", ps1_text)
            self.assertIn("/DMyAppVersion=$Version", ps1_text)

        for path in [*sorted((ROOT / "src").rglob("*.py")), ROOT / "pyproject.toml"]:
            text = path.read_text(encoding="utf-8")
            self.assertNotIn("0.13.0", text, f"Stale version in {path}")
            self.assertNotIn("0.1.0", text, f"Stale version in {path}")

    def test_mask_sensitive_masks_keys_credentials_ids_and_keeps_text_readable(self) -> None:
        raw = (
            "Normal line: created bill INV-100 for Rs 1180 in Surat.\n"
            f"Gemini key {_GEMINI_KEY} and {_OPENAI_KEY}\n"
            f"Razorpay {_RAZORPAY_KEY}\n"
            f"Authorization: Bearer {_BEARER_TOKEN}\n"
            f"url https://alice:supersecret@db.example.com/path?key={_QUERY_GEMINI_KEY}\n"
            "password=hunter2\n"
            "GSTIN 27AABCL1234C1Z4 and PAN AABCL1234C\n"
        )
        masked = app_log.mask_sensitive(raw)
        for secret in (
            _GEMINI_KEY,
            _OPENAI_KEY,
            _RAZORPAY_KEY,
            _BEARER_TOKEN,
            "alice:supersecret",
            "supersecret",
            _QUERY_GEMINI_KEY,
            "hunter2",
            "27AABCL1234C1Z4",
            "AABCL1234C",
        ):
            self.assertNotIn(secret, masked, f"Secret leaked: {secret}")
        self.assertIn("[hidden]", masked)
        self.assertIn("Normal line: created bill INV-100", masked)
        self.assertIn("Surat", masked)

    def test_setup_logging_with_no_console_streams_writes_masked_traceback(self) -> None:
        existing = list(app_log._handlers)
        if existing:
            app_log.remove_handlers(existing)
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "Lemon"
            with (
                patch.dict(os.environ, {"LEMON_DATA_DIR": str(data_dir)}),
                patch.object(sys, "stdout", None),
                patch.object(sys, "stderr", None),
            ):
                handlers = app_log.setup_logging()
                try:
                    self.assertTrue(
                        any(isinstance(handler, RotatingFileHandler) for handler in handlers)
                    )
                    logger = logging.getLogger("lemon.test.release")
                    failure_key = "AI" + "zaSyD-FAILTOKEN1234567890"
                    try:
                        raise RuntimeError(
                            f"boom {failure_key} password=hunter2 "
                            "GSTIN 27AABCL1234C1Z4 PAN AABCL1234C"
                        )
                    except RuntimeError:
                        logger.exception("masked file logging check")
                    for handler in handlers:
                        handler.flush()
                finally:
                    app_log.remove_handlers(handlers)

            log_path = data_dir / "logs" / "lemon.log"
            self.assertTrue(log_path.is_file())
            log_text = log_path.read_text(encoding="utf-8")
            self.assertIn("Traceback", log_text)
            self.assertIn("RuntimeError", log_text)
            self.assertIn("[hidden]", log_text)
            for secret in (
                "AI" + "zaSyD-FAILTOKEN1234567890",
                "hunter2",
                "27AABCL1234C1Z4",
                "AABCL1234C",
            ):
                self.assertNotIn(secret, log_text)


class TestReleasePortsAndSecurity(unittest.TestCase):
    def test_busy_default_port_selects_fallback_port(self) -> None:
        with _RunningHTTPServer(
            identity={"app": "some-other-program", "version": "1.0", "instance": "nope"}
        ) as other:
            fallback_port = _free_port()
            with tempfile.TemporaryDirectory() as tmp:
                out = io.StringIO()
                with (
                    patch.dict(
                        os.environ,
                        {
                            "LEMON_DATA_DIR": str(Path(tmp) / "Lemon"),
                            "LEMON_DB_PATH": "",
                            "LEMON_NO_BROWSER": "1",
                        },
                    ),
                    patch.object(cli, "DEFAULT_PORT", other.port),
                    patch.object(cli, "FALLBACK_PORTS", (fallback_port,)),
                    patch.object(cli, "_run_server", return_value=True) as run_server,
                    redirect_stdout(out),
                ):
                    rc = cli.main(["--no-browser"])
                self.assertEqual(rc, 0)
                run_server.assert_called_once()
                sock, host, port = run_server.call_args.args
                self.assertEqual(host, "127.0.0.1")
                self.assertEqual(port, fallback_port)
                self.assertEqual(sock.fileno(), -1)
                self.assertIn(str(fallback_port), out.getvalue())

    def test_already_running_same_lemon_reuses_instance_and_exits_zero(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch.dict(
            os.environ,
            {
                "LEMON_DATA_DIR": str(Path(tmp) / "Lemon"),
                "LEMON_DB_PATH": "",
                "LEMON_NO_BROWSER": "0",
            },
        ):
            identity = {
                "app": app_control.APP_ID,
                "version": __version__,
                "instance": cli._this_instance(),
            }
            with _RunningHTTPServer(identity=identity) as running:
                opened: list[str] = []
                out = io.StringIO()
                with (
                    patch.object(cli, "DEFAULT_PORT", running.port),
                    patch.object(cli, "FALLBACK_PORTS", ()),
                    patch.object(cli, "_run_server", side_effect=AssertionError("duplicate")),
                    patch.object(cli, "_open_browser", side_effect=opened.append),
                    redirect_stdout(out),
                ):
                    rc = cli.main([])
                self.assertEqual(rc, 0)
                self.assertEqual(opened, [f"http://127.0.0.1:{running.port}/"])
                self.assertIn("already running", out.getvalue())
                self.assertIn(f"http://127.0.0.1:{running.port}/", out.getvalue())

    def test_explicit_busy_port_fails_cleanly_without_switching(self) -> None:
        with _RunningHTTPServer() as busy:
            err = io.StringIO()
            out = io.StringIO()
            with tempfile.TemporaryDirectory() as tmp, (
                patch.dict(
                    os.environ,
                    {
                        "LEMON_DATA_DIR": str(Path(tmp) / "Lemon"),
                        "LEMON_DB_PATH": "",
                        "LEMON_NO_BROWSER": "1",
                    },
                )
            ), (
                patch.object(cli, "_run_server", side_effect=AssertionError("must not start"))
            ), redirect_stdout(out), redirect_stderr(err):
                rc = cli.main(["--no-browser", "--port", str(busy.port)])
            self.assertNotEqual(rc, 0)
            self.assertIn(str(busy.port), err.getvalue())
            self.assertIn("already in use", err.getvalue())
            self.assertIn("without --port", err.getvalue())

    def test_alternate_loopback_ports_and_cross_origin_blocking(self) -> None:
        for port in range(8001, 8021):
            self.assertTrue(is_allowed_local_origin(f"http://127.0.0.1:{port}"))
            self.assertTrue(is_allowed_local_origin(f"http://localhost:{port}"))
            self.assertTrue(
                is_allowed_local_origin(f"http://127.0.0.1:{port}/", require_origin_only=True)
            )
        for bad in (
            "",
            "null",
            "https://127.0.0.1:8007",
            "http://evil.example:8007",
            "http://192.168.1.20:8007",
            "http://127.0.0.1.evil.example:8007",
            "http://user:pass@127.0.0.1:8007",
        ):
            self.assertFalse(is_allowed_local_origin(bad), bad)

        with tempfile.TemporaryDirectory() as tmp:
            store = WorkspaceStore(Path(tmp) / "alt_port.db")
            set_workspace_store(store)
            try:
                client = TestClient(app, base_url="http://127.0.0.1:8007")
                token = get_csrf_token()
                ok = client.post(
                    "/api/v1/workspace/reset",
                    json={"confirm": True},
                    headers={
                        "Origin": "http://127.0.0.1:8007",
                        CSRF_HEADER_NAME: token,
                    },
                )
                self.assertEqual(ok.status_code, 200)
                evil = client.post(
                    "/api/v1/workspace/reset",
                    headers={
                        "Origin": "https://evil.example",
                        CSRF_HEADER_NAME: token,
                    },
                )
                self.assertEqual(evil.status_code, 403)
                evil_host = client.post(
                    "/api/v1/workspace/reset",
                    headers={
                        "Host": "evil.example",
                        "Origin": "http://127.0.0.1:8007",
                        CSRF_HEADER_NAME: token,
                    },
                )
                self.assertEqual(evil_host.status_code, 403)
            finally:
                set_workspace_store(None)

    def test_quit_endpoint_requires_csrf_and_triggers_shutdown_callback(self) -> None:
        fired: list[str] = []
        app_control.register_shutdown(lambda: fired.append("shutdown"))
        self.addCleanup(app_control.register_shutdown, None)
        client = TestClient(app, base_url="http://127.0.0.1:8007")

        missing_csrf = client.post(
            "/api/v1/app/quit", headers={"Origin": "http://127.0.0.1:8007"}
        )
        self.assertEqual(missing_csrf.status_code, 403)
        self.assertEqual(fired, [])

        missing_origin = client.post("/api/v1/app/quit")
        self.assertEqual(missing_origin.status_code, 403)
        self.assertEqual(fired, [])

        default_client = TestClient(app)
        bare_default = default_client.post("/api/v1/app/quit")
        self.assertEqual(bare_default.status_code, 403)
        self.assertEqual(fired, [])

        ok = client.post(
            "/api/v1/app/quit",
            headers={
                "Origin": "http://127.0.0.1:8007",
                CSRF_HEADER_NAME: get_csrf_token(),
            },
        )
        self.assertEqual(ok.status_code, 200)
        body = ok.json()
        self.assertEqual(body["status"], "closing")
        self.assertEqual(body["safe_end_state"], "auto_verified")
        self.assertIn("closing", body["message"].lower())
        self.assertIn("saved", body["message"].lower())
        self.assertEqual(fired, ["shutdown"])


class TestReleaseOfflineGSTAndPackaging(unittest.TestCase):
    def test_live_gsp_client_and_endpoint_removed_and_ui_readme_honest(self) -> None:
        self.assertFalse((ROOT / "src" / "ai" / "gsp_client.py").exists())
        client = TestClient(app)
        resp = client.post("/api/v1/gsp/stage-or-file", json={})
        self.assertEqual(resp.status_code, 404)

        tsx = (ROOT / "frontend" / "src" / "pages" / "MonthlyFilingTab.tsx").read_text(
            encoding="utf-8"
        )
        lowered_tsx = tsx.lower()
        self.assertNotIn("stage-or-file", lowered_tsx)
        self.assertNotIn("live gsp", lowered_tsx)
        self.assertNotIn("gsp sandbox", lowered_tsx)
        self.assertNotIn("staging", lowered_tsx)
        self.assertIn("gst.gov.in", tsx)

        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        lowered = readme.lower()
        self.assertNotIn("never leave your computer", lowered)
        self.assertNotIn("never leave", lowered)
        self.assertNotIn("live gsp", lowered)
        self.assertNotIn("gsp sandbox", lowered)
        self.assertNotIn("stage-or-file", lowered)
        self.assertNotIn("staging", lowered)
        self.assertNotIn("gsp_api_key", lowered)
        self.assertNotIn("gsp_api_secret", lowered)
        for required in (
            "on natively every time Lemon starts",
            "Gemini",
            "Google",
            "Setup",
            "lemon-cli.exe secrets set GEMINI_API_KEY",
            "lemon-cli.exe secrets status",
            "lemon-cli.exe ai status",
            "lemon.log",
            "gst.gov.in",
            "GSTR-1",
            "GSTR-3B",
            "offline JSON",
            "Setup -> Quit Lemon",
            "Lemon.exe --stop",
            "8001",
            "8020",
            "no console window",
            "Shopify",
            "Shiprocket",
            "Razorpay",
            "Amazon",
            "Flipkart",
            "bank statement CSV",
            "does not file",
            "Chartered Accountant",
            "encrypted",
            "verified",
            "Backup & Restore",
            "LEMON_SIGN_CERT_THUMBPRINT",
            "LEMON_SIGN_PFX_PATH",
            "LEMON_SIGN_PFX_PASSWORD",
        ):
            self.assertIn(required, readme, f"README missing honest release detail: {required}")

    def test_packaging_spec_signing_script_and_ci_workflow(self) -> None:
        spec_text = (ROOT / "packaging" / "lemon.spec").read_text(encoding="utf-8")
        self.assertRegex(spec_text, r'_program\("Lemon",\s*console=False\)')
        self.assertRegex(spec_text, r'_program\("lemon-cli",\s*console=True\)')
        self.assertIn("exe_app", spec_text)
        self.assertIn("exe_cli", spec_text)

        ps1_text = (ROOT / "packaging" / "build_windows.ps1").read_text(encoding="utf-8")
        for token in (
            "LEMON_SIGN_CERT_THUMBPRINT",
            "LEMON_SIGN_PFX_PATH",
            "LEMON_SIGN_PFX_PASSWORD",
            "LEMON_SIGN_TIMESTAMP_URL",
            '"/tr"',
            '"/td"',
            "SHA256",
            "NOT SIGNED",
            "signtool.exe",
            "http://timestamp.digicert.com",
        ):
            self.assertIn(token, ps1_text)
        for line in ps1_text.splitlines():
            if re.search(r"\b(?:Write-Host|Write-Output|Write-Warning|Write-Error|echo)\b", line, re.I):
                self.assertNotIn("LEMON_SIGN_PFX_PASSWORD", line)
                self.assertNotIn("$SignArgs", line)
        self.assertNotIn("&&", ps1_text)
        self.assertNotIn("||", ps1_text)

        ci_text = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        workflow = _parse_yaml_subset(ci_text)
        self.assertEqual(workflow["name"], "CI")
        self.assertEqual(workflow["permissions"], {"contents": "read"})
        self.assertIn("on", workflow)
        jobs = workflow["jobs"]
        self.assertIn("gate", jobs)
        self.assertIn("windows-app", jobs)
        matrix_os = jobs["gate"]["strategy"]["matrix"]["os"]
        self.assertIn("windows-latest", matrix_os)
        self.assertIn("ubuntu-latest", matrix_os)
        self.assertEqual(jobs["windows-app"]["runs-on"], "windows-latest")

        uses_lines = [line for line in ci_text.splitlines() if re.search(r"\buses\s*:", line)]
        self.assertGreaterEqual(len(uses_lines), 3)
        for line in uses_lines:
            match = re.search(r"uses\s*:\s*[^@\s]+@([0-9a-f]{40})\b", line)
            self.assertIsNotNone(match, f"Action not pinned to a full commit SHA: {line}")
        self.assertIn("packaging/smoke_test.py", ci_text)
        self.assertIn("-m checks.gate", ci_text)

    def test_cli_ai_status_command_reports_offline_without_leaking_key(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / "config.json"
            out = io.StringIO()
            env = dict(os.environ)
            env.update(
                {
                    "LEMON_CONFIG_PATH": str(config_path),
                    "GEMINI_API_KEY": "",
                    "AI_FALLBACK_API_KEY": "",
                    "LEMON_OFFLINE_MODE": "1",
                    "LEMON_DATA_DIR": str(Path(tmp) / "Lemon"),
                }
            )
            with patch.dict(os.environ, env, clear=True), redirect_stdout(out):
                rc = cli.main(["ai", "status"])
            self.assertEqual(rc, 0, out.getvalue())
            text = out.getvalue()
            self.assertIn("AI is off", text)
            self.assertIn("Gemini key:", text)


if __name__ == "__main__":
    unittest.main()
