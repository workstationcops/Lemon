"""Sprint C3 tests: lazy frontend bundle, Windows keyring secrets, and desktop packaging."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from checks.check_frontend_build import (
    MAX_INITIAL_JS_BYTES,
    MIN_LAZY_JS_CHUNKS,
    _check_esm_no_tdz,
    validate_built_static_assets,
)
from src import cli
from src import secrets as secret_store
from src.ai.gateway import AIGateway
from src.api.main import app
from src.api.security import CSRF_HEADER_NAME, get_csrf_token
from src.paths import get_resource_root, is_frozen

ROOT = Path(__file__).resolve().parents[1]

_ENV_BLANK = {
    "GEMINI_API_KEY": "",
    "AI_FALLBACK_API_KEY": "",
    "COMPOSIO_API_KEY": "",
    "LEMON_IMAP_APP_PASSWORD": "",
    "GSP_API_KEY": "",
    "GSP_API_SECRET": "",
    "SHOPIFY_ADMIN_TOKEN": "",
    "LEMON_BANKING_API_KEY": "",
    "LEMON_BANKING_API_SECRET": "",
    "LEMON_OFFLINE_MODE": "",
}


class _FakeKeyringModule:
    def __init__(self) -> None:
        self.store: dict[tuple[str, str], str] = {}
        self.get_calls: list[tuple[str, str]] = []

    def get_password(self, service: str, key: str) -> str | None:
        self.get_calls.append((service, key))
        return self.store.get((service, key))

    def set_password(self, service: str, key: str, value: str) -> None:
        self.store[(service, key)] = value

    def delete_password(self, service: str, key: str) -> None:
        if (service, key) not in self.store:
            raise KeyError(key)
        del self.store[(service, key)]


class TestC3Secrets(unittest.TestCase):
    def test_secrets_keyring_set_get_delete_and_clears_config_fallback(self) -> None:
        fake_keyring = _FakeKeyringModule()
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / "config.json"
            config_path.write_text(
                json.dumps(
                    {
                        "secrets": {"GEMINI_API_KEY": "stale-plaintext-value"},
                        "config": {},
                    }
                ),
                encoding="utf-8",
            )
            env_patch = patch.dict(
                os.environ,
                {**_ENV_BLANK, "LEMON_CONFIG_PATH": str(config_path)},
            )
            with (
                env_patch,
                patch("src.secrets.is_keyring_available", return_value=True),
                patch("src.secrets._get_keyring_module", return_value=fake_keyring),
            ):
                result = secret_store.set_secret(
                    "GEMINI_API_KEY",
                    "test-gemini-token-001",
                    config_path=config_path,
                )
                self.assertTrue(result.stored_in_keyring)
                self.assertIn(
                    result.backend, {"windows_credential_manager", "keyring"}
                )
                self.assertEqual(result.masked_preview, "••••-001")
                self.assertNotIn("test-gemini-token-001", result.masked_preview)
                self.assertEqual(
                    fake_keyring.store[(secret_store.KEYRING_SERVICE_NAME, "GEMINI_API_KEY")],
                    "test-gemini-token-001",
                )
                stored_cfg = json.loads(config_path.read_text(encoding="utf-8"))
                self.assertNotIn("GEMINI_API_KEY", stored_cfg.get("secrets", {}))
                self.assertNotIn("GEMINI_API_KEY", stored_cfg.get("config", {}))

                value, source = secret_store.get_secret(
                    "GEMINI_API_KEY", config_path=config_path, allow_keyring=True
                )
                self.assertEqual(value, "test-gemini-token-001")
                self.assertIn(source, {"windows_credential_manager", "keyring"})

                removed = secret_store.delete_secret(
                    "GEMINI_API_KEY", config_path=config_path, allow_keyring=True
                )
                self.assertTrue(removed)
                self.assertEqual(fake_keyring.store, {})
                value_after, source_after = secret_store.get_secret(
                    "GEMINI_API_KEY", config_path=config_path, allow_keyring=True
                )
                self.assertEqual(value_after, "")
                self.assertEqual(source_after, "unset")

    def test_secrets_fallback_to_local_config_json_and_precedence(self) -> None:
        fake_keyring = _FakeKeyringModule()
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / "config.json"
            with patch.dict(
                os.environ,
                {**_ENV_BLANK, "LEMON_CONFIG_PATH": str(config_path)},
            ):
                with patch("src.secrets.is_keyring_available", return_value=False):
                    result = secret_store.set_secret(
                        "GEMINI_API_KEY",
                        "test-gemini-token-010",
                        config_path=config_path,
                        prefer_keyring=True,
                    )
                    self.assertFalse(result.stored_in_keyring)
                    self.assertEqual(result.backend, "local_config_json")
                    self.assertTrue(config_path.exists())
                cfg = json.loads(config_path.read_text(encoding="utf-8"))
                self.assertEqual(
                    cfg["secrets"]["GEMINI_API_KEY"], "test-gemini-token-010"
                )

                # Precedence: env > keyring > local_config_json > dotenv > default
                fake_keyring.store[
                    (secret_store.KEYRING_SERVICE_NAME, "GEMINI_API_KEY")
                ] = "test-keyring-token-020"
                with patch("src.secrets.is_keyring_available", return_value=True), patch(
                    "src.secrets._get_keyring_module", return_value=fake_keyring
                ):
                    value, source = secret_store.get_secret(
                        "GEMINI_API_KEY",
                        dotenv={"GEMINI_API_KEY": "test-dotenv-token-030"},
                        config_path=config_path,
                    )
                    self.assertEqual(value, "test-keyring-token-020")
                    self.assertIn(source, {"windows_credential_manager", "keyring"})

                with patch.dict(
                    os.environ, {**_ENV_BLANK, "GEMINI_API_KEY": "test-env-token-040"}
                ):
                    value_env, source_env = secret_store.get_secret(
                        "GEMINI_API_KEY", config_path=config_path
                    )
                    self.assertEqual(value_env, "test-env-token-040")
                    self.assertEqual(source_env, "env")

                fake_keyring.store.clear()
                with patch("src.secrets.is_keyring_available", return_value=True), patch(
                    "src.secrets._get_keyring_module", return_value=fake_keyring
                ):
                    value_cfg, source_cfg = secret_store.get_secret(
                        "GEMINI_API_KEY",
                        dotenv={"GEMINI_API_KEY": "test-dotenv-token-030"},
                        config_path=config_path,
                    )
                    self.assertEqual(value_cfg, "test-gemini-token-010")
                    self.assertEqual(source_cfg, "local_config_json")

                config_path.write_text(
                    json.dumps({"secrets": {}, "config": {}}), encoding="utf-8"
                )
                value_dot, source_dot = secret_store.get_secret(
                    "GEMINI_API_KEY",
                    dotenv={"GEMINI_API_KEY": "test-dotenv-token-030"},
                    config_path=config_path,
                    allow_keyring=False,
                )
                self.assertEqual(value_dot, "test-dotenv-token-030")
                self.assertEqual(source_dot, "dotenv")
                self.assertEqual(
                    secret_store.get_setting(
                        "GEMINI_API_KEY",
                        "fallback-default",
                        {},
                        config_path=config_path,
                        allow_keyring=False,
                    ),
                    "fallback-default",
                )

                # Masking and statuses never expose raw secret text.
                self.assertEqual(secret_store.mask_secret(""), "")
                self.assertEqual(secret_store.mask_secret("abcd"), "••••")
                masked = secret_store.mask_secret("test-gemini-token-010")
                self.assertNotIn("test-gemini-token-010", masked)
                self.assertTrue(masked.startswith("••••"))
                statuses = secret_store.list_secret_statuses(
                    dotenv={"LEMON_IMAP_APP_PASSWORD": "test-imap-app-pw-050"},
                    config_path=config_path,
                    allow_keyring=False,
                )
                for entry in statuses:
                    self.assertNotIn("test-gemini-token-010", str(entry))
                    self.assertNotIn("test-imap-app-pw-050", str(entry))
                by_key = {e.key: e for e in statuses}
                self.assertTrue(by_key["LEMON_IMAP_APP_PASSWORD"].configured)
                self.assertEqual(
                    by_key["LEMON_IMAP_APP_PASSWORD"].masked_preview, "••••-050"
                )

    def test_secrets_migrate_dotenv_with_scrub(self) -> None:
        fake_keyring = _FakeKeyringModule()
        with tempfile.TemporaryDirectory() as tmp:
            env_path = Path(tmp) / ".env"
            config_path = Path(tmp) / "config.json"
            env_path.write_text(
                "\n".join(
                    [
                        "# keep this comment",
                        "GEMINI_API_KEY=test-gemini-token-101",
                        "LEMON_IMAP_APP_PASSWORD=test-imap-app-pw-202",
                        "LEMON_OFFLINE_MODE=0",
                        "AI_MODEL_CHAT=gemini-3.5-flash-lite",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            with (
                patch.dict(os.environ, _ENV_BLANK),
                patch("src.secrets.is_keyring_available", return_value=True),
                patch("src.secrets._get_keyring_module", return_value=fake_keyring),
            ):
                summary = secret_store.migrate_dotenv_secrets(
                    env_path,
                    config_path=config_path,
                    prefer_keyring=True,
                    scrub_dotenv=True,
                )
            self.assertIn("GEMINI_API_KEY", summary["migrated_keys"])
            self.assertIn("LEMON_IMAP_APP_PASSWORD", summary["migrated_keys"])
            self.assertNotIn("LEMON_OFFLINE_MODE", summary["migrated_keys"])
            self.assertTrue(summary["scrubbed"])
            self.assertEqual(
                fake_keyring.store[
                    (secret_store.KEYRING_SERVICE_NAME, "GEMINI_API_KEY")
                ],
                "test-gemini-token-101",
            )
            self.assertEqual(
                fake_keyring.store[
                    (secret_store.KEYRING_SERVICE_NAME, "LEMON_IMAP_APP_PASSWORD")
                ],
                "test-imap-app-pw-202",
            )
            scrubbed_text = env_path.read_text(encoding="utf-8")
            self.assertIn("GEMINI_API_KEY=", scrubbed_text)
            self.assertIn("LEMON_IMAP_APP_PASSWORD=", scrubbed_text)
            self.assertIn("LEMON_OFFLINE_MODE=0", scrubbed_text)
            self.assertIn("AI_MODEL_CHAT=gemini-3.5-flash-lite", scrubbed_text)
            self.assertIn("# keep this comment", scrubbed_text)
            self.assertNotIn("test-gemini-token-101", scrubbed_text)
            self.assertNotIn("test-imap-app-pw-202", scrubbed_text)

    def test_explicit_env_path_isolates_tests_from_host_keyring(self) -> None:
        fake_keyring = _FakeKeyringModule()
        fake_keyring.store[
            (secret_store.KEYRING_SERVICE_NAME, "GEMINI_API_KEY")
        ] = "test-live-keyring-token-999"
        fake_keyring.store[
            (secret_store.KEYRING_SERVICE_NAME, "GSP_API_KEY")
        ] = "test-live-keyring-token-999"
        fake_keyring.store[
            (secret_store.KEYRING_SERVICE_NAME, "GSP_API_SECRET")
        ] = "test-live-keyring-token-998"
        with tempfile.TemporaryDirectory() as tmp:
            empty_env = Path(tmp) / "empty.env"
            empty_env.write_text("", encoding="utf-8")
            with (
                patch.dict(os.environ, _ENV_BLANK),
                patch("src.secrets.is_keyring_available", return_value=True),
                patch("src.secrets._get_keyring_module", return_value=fake_keyring),
            ):
                gw = AIGateway(
                    env_path=empty_env, ledger_path=Path(tmp) / "ai_cost.jsonl"
                )
                self.assertEqual(gw.api_key, "")
                self.assertTrue(gw.offline_mode)
                self.assertEqual(fake_keyring.get_calls, [])

    def test_cli_secrets_subcommands_status_set_delete_migrate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / "config.json"
            env_file = Path(tmp) / ".env"
            with (
                patch.dict(
                    os.environ,
                    {**_ENV_BLANK, "LEMON_CONFIG_PATH": str(config_path)},
                ),
                patch("src.secrets.is_keyring_available", return_value=False),
            ):
                out = io.StringIO()
                err = io.StringIO()
                with (
                    patch("sys.stdin", io.StringIO("test-gemini-token-555\n")),
                    redirect_stdout(out),
                    redirect_stderr(err),
                ):
                    rc = cli.main(
                        [
                            "secrets",
                            "set",
                            "GEMINI_API_KEY",
                            "--value-stdin",
                            "--no-keyring",
                        ]
                    )
                self.assertEqual(rc, 0, err.getvalue())
                self.assertNotIn("test-gemini-token-555", out.getvalue())
                cfg = json.loads(config_path.read_text(encoding="utf-8"))
                self.assertEqual(
                    cfg["secrets"]["GEMINI_API_KEY"], "test-gemini-token-555"
                )

                out_status = io.StringIO()
                with redirect_stdout(out_status):
                    rc_status = cli.main(["secrets", "status", "--no-keyring"])
                self.assertEqual(rc_status, 0)
                self.assertIn("GEMINI_API_KEY", out_status.getvalue())
                self.assertNotIn("test-gemini-token-555", out_status.getvalue())

                out_delete = io.StringIO()
                with redirect_stdout(out_delete):
                    rc_delete = cli.main(
                        ["secrets", "delete", "GEMINI_API_KEY", "--no-keyring"]
                    )
                self.assertEqual(rc_delete, 0)
                self.assertIn("removed", out_delete.getvalue())
                cfg_after = json.loads(config_path.read_text(encoding="utf-8"))
                self.assertNotIn("GEMINI_API_KEY", cfg_after.get("secrets", {}))

                env_file.write_text(
                    "GEMINI_API_KEY=test-gemini-token-666\nLEMON_OFFLINE_MODE=0\n",
                    encoding="utf-8",
                )
                out_migrate = io.StringIO()
                with redirect_stdout(out_migrate):
                    rc_migrate = cli.main(
                        [
                            "secrets",
                            "migrate-env",
                            "--env-path",
                            str(env_file),
                            "--scrub",
                            "--no-keyring",
                        ]
                    )
                self.assertEqual(rc_migrate, 0)
                self.assertNotIn("test-gemini-token-666", out_migrate.getvalue())
                cfg_migrated = json.loads(config_path.read_text(encoding="utf-8"))
                self.assertEqual(
                    cfg_migrated["secrets"]["GEMINI_API_KEY"],
                    "test-gemini-token-666",
                )
                env_text = env_file.read_text(encoding="utf-8")
                self.assertIn("GEMINI_API_KEY=\n", env_text)
                self.assertIn("LEMON_OFFLINE_MODE=0", env_text)
                self.assertNotIn("test-gemini-token-666", env_text)

    def test_api_secrets_status_save_delete_and_reject_unknown_key(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / "config.json"
            with (
                patch.dict(
                    os.environ,
                    {**_ENV_BLANK, "LEMON_CONFIG_PATH": str(config_path)},
                ),
                patch("src.secrets.is_keyring_available", return_value=False),
            ):
                client = TestClient(app, base_url="http://127.0.0.1:8000")
                csrf_headers = {
                    "Origin": "http://127.0.0.1:8000",
                    CSRF_HEADER_NAME: get_csrf_token(),
                }
                r_status = client.get(
                    "/api/v1/workspace/secrets/status", headers=csrf_headers
                )
                self.assertEqual(r_status.status_code, 200)
                self.assertEqual(r_status.headers.get("cache-control"), "no-store")
                body = r_status.json()
                self.assertFalse(body["keyring_available"])
                self.assertEqual(body["config_path"], str(config_path))
                listed_keys = {entry["key"] for entry in body["secrets"]}
                self.assertEqual(
                    listed_keys, set(secret_store.MANAGED_SECRET_KEYS)
                )
                self.assertEqual(len(listed_keys), len(secret_store.MANAGED_SECRET_KEYS))
                self.assertNotIn("GSP_API_KEY", listed_keys)
                self.assertNotIn("GSP_API_SECRET", listed_keys)

                raw_secret = "test-gemini-token-777"
                r_save = client.post(
                    "/api/v1/workspace/secrets",
                    json={"key": "GEMINI_API_KEY", "value": raw_secret},
                    headers=csrf_headers,
                )
                self.assertEqual(r_save.status_code, 200)
                self.assertEqual(r_save.headers.get("cache-control"), "no-store")
                save_body = r_save.json()
                self.assertEqual(save_body["status"], "saved")
                self.assertEqual(save_body["key"], "GEMINI_API_KEY")
                self.assertTrue(save_body["configured"])
                self.assertNotIn("value", save_body)
                self.assertNotIn(raw_secret, r_save.text)

                r_bad = client.post(
                    "/api/v1/workspace/secrets",
                    json={"key": "UNKNOWN_KEY", "value": "abc"},
                    headers=csrf_headers,
                )
                self.assertEqual(r_bad.status_code, 422)
                self.assertEqual(
                    r_bad.json().get("safe_end_state"), "hard_integrity_block"
                )
                r_blank = client.post(
                    "/api/v1/workspace/secrets",
                    json={"key": "GEMINI_API_KEY", "value": "   "},
                    headers=csrf_headers,
                )
                self.assertEqual(r_blank.status_code, 422)
                r_ctrl = client.post(
                    "/api/v1/workspace/secrets",
                    json={"key": "GEMINI_API_KEY", "value": "abc\ndef"},
                    headers=csrf_headers,
                )
                self.assertEqual(r_ctrl.status_code, 422)

                r_status2 = client.get(
                    "/api/v1/workspace/secrets/status", headers=csrf_headers
                )
                self.assertEqual(r_status2.status_code, 200)
                self.assertNotIn(raw_secret, r_status2.text)
                entries = {e["key"]: e for e in r_status2.json()["secrets"]}
                self.assertTrue(entries["GEMINI_API_KEY"]["configured"])
                self.assertEqual(
                    entries["GEMINI_API_KEY"]["masked_preview"], "••••-777"
                )

                r_del = client.delete(
                    "/api/v1/workspace/secrets/GEMINI_API_KEY", headers=csrf_headers
                )
                self.assertEqual(r_del.status_code, 200)
                self.assertEqual(r_del.headers.get("cache-control"), "no-store")
                self.assertEqual(r_del.json()["status"], "deleted")
                self.assertTrue(r_del.json()["removed"])
                r_del_bad = client.delete(
                    "/api/v1/workspace/secrets/UNKNOWN_KEY", headers=csrf_headers
                )
                self.assertEqual(r_del_bad.status_code, 422)
                self.assertEqual(
                    r_del_bad.json().get("safe_end_state"), "hard_integrity_block"
                )

    def test_env_example_clean_no_unused_keys_and_all_active_documented(self) -> None:
        text = (ROOT / ".env.example").read_text(encoding="utf-8")
        lines = text.splitlines()
        self.assertNotIn("LLAMA_CLOUD_API_KEY", text)
        for key in (
            "GEMINI_API_KEY",
            "LEMON_IMAP_EMAIL",
            "LEMON_IMAP_APP_PASSWORD",
            "COMPOSIO_API_KEY",
            "SHOPIFY_ADMIN_TOKEN",
            "LEMON_BANKING_API_KEY",
            "LEMON_BANKING_API_SECRET",
            "LEMON_OFFLINE_MODE",
            "LEMON_DB_PATH",
            "AI_FALLBACK_API_KEY",
            "LEMON_BANKING_BASE_URL",
            "AI_MODEL_CHAT=gemini-4-hydrogen",
            "AI_THINKING_LEVEL=LOW",
            "LEMON_AI_MONTHLY_BUDGET_INR=1000.00",
            "LEMON_DECISIONS_BUDGET_INR=50.00",
        ):
            self.assertIn(f"{key}" if "=" in key else f"{key}=", text, f"{key} should be documented in .env.example")
        # Retired GSP keys must never appear as active env assignments.
        active_lines = [
            line.strip() for line in lines if line.strip() and not line.strip().startswith("#")
        ]
        self.assertFalse(any(line.startswith("GSP_API_KEY=") for line in active_lines))
        self.assertFalse(any(line.startswith("GSP_API_SECRET=") for line in active_lines))


class TestC3BundleAndPackaging(unittest.TestCase):
    def test_frontend_bundle_lazy_split_under_400kb_and_gate_catches_bloat(self) -> None:
        static_dir = ROOT / "src" / "api" / "static"
        ok, errors, metrics = validate_built_static_assets(static_dir)
        self.assertTrue(ok, errors)
        self.assertEqual(errors, [])
        self.assertGreater(metrics["entry_js_bytes"], 0)
        self.assertLess(metrics["entry_js_bytes"], MAX_INITIAL_JS_BYTES)
        self.assertGreaterEqual(metrics["lazy_js_chunks"], MIN_LAZY_JS_CHUNKS)
        self.assertGreaterEqual(
            metrics["total_js_chunks"], MIN_LAZY_JS_CHUNKS + 1
        )
        assets_dir = static_dir / "assets"
        self.assertEqual(list(assets_dir.glob("*.map")), [])
        expected_lazy_chunks = (
            "HomePage",
            "AskLemonPage",
            "TodoInboxPage",
            "MoneyAndTaxPage",
            "MonthlyFilingTab",
            "TDSTab",
            "HelperDialogs",
            "SetupPage",
            "WelcomeWizard",
            "CompanySwitcherDialog",
            "SalesPairDialog",
            "GmailConnectSection",
            "ShopifyConnectSection",
            "BankingConnectSection",
            "MarketplacesConnectSection",
            "BrowserCopilotPanel",
        )
        for chunk_prefix in expected_lazy_chunks:
            matches = sorted(assets_dir.glob(f"{chunk_prefix}-*.js"))
            self.assertTrue(
                matches, f"Missing lazy route/page/tab/dialog chunk {chunk_prefix}"
            )
            for chunk in matches:
                self.assertLess(
                    chunk.stat().st_size,
                    MAX_INITIAL_JS_BYTES,
                    f"Lazy chunk {chunk.name} exceeds the 400 KB budget",
                )
        self.assertEqual(_check_esm_no_tdz(static_dir), [])

        with tempfile.TemporaryDirectory() as tmp:
            fake_static = Path(tmp) / "static"
            assets = fake_static / "assets"
            assets.mkdir(parents=True)
            (fake_static / "index.html").write_text(
                '<script type="module" crossorigin src="/static/assets/index-fake.js"></script>',
                encoding="utf-8",
            )
            (assets / "index-fake.js").write_text(
                "a" * (450 * 1024), encoding="utf-8"
            )
            for idx in range(MIN_LAZY_JS_CHUNKS):
                (assets / f"lazy-{idx}.js").write_text("export const x = 1;\n")
            bad_ok, bad_errors, _bad_metrics = validate_built_static_assets(
                fake_static
            )
            self.assertFalse(bad_ok)
            self.assertTrue(
                any("size limit" in err for err in bad_errors),
                bad_errors,
            )

    def test_frozen_resource_paths_and_packaging_artifacts_and_readme(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with (
                patch.object(sys, "frozen", True, create=True),
                patch.object(sys, "_MEIPASS", tmp, create=True),
            ):
                self.assertTrue(is_frozen())
                self.assertEqual(get_resource_root(), Path(tmp))
        self.assertFalse(is_frozen())
        self.assertEqual(get_resource_root(), ROOT)

        spec_path = ROOT / "packaging" / "lemon.spec"
        launcher_path = ROOT / "packaging" / "lemon_launcher.py"
        ps1_path = ROOT / "packaging" / "build_windows.ps1"
        iss_path = ROOT / "packaging" / "lemon_installer.iss"
        readme_path = ROOT / "README.md"
        for path in (spec_path, launcher_path, ps1_path, iss_path, readme_path):
            self.assertTrue(path.exists(), f"Missing packaging artifact {path}")

        spec_text = spec_path.read_text(encoding="utf-8")
        self.assertIn("src.api.main", spec_text)
        # Routers are discovered, so a new one cannot be left out of the app.
        self.assertIn('(ROOT / "src" / "api" / "routers").glob("*.py")', spec_text)
        self.assertIn("uvicorn.protocols.http.h11_impl", spec_text)
        self.assertIn("python_multipart", spec_text)
        self.assertIn("anyio._backends._asyncio", spec_text)
        self.assertIn("keyring.backends.Windows", spec_text)
        self.assertIn("src/api/static", spec_text)
        self.assertIn("datasets", spec_text)
        self.assertIn("feature_list.json", spec_text)
        self.assertIn("Lemon", spec_text)

        launcher_text = launcher_path.read_text(encoding="utf-8")
        self.assertIn("freeze_support", launcher_text)
        self.assertIn("app_log.setup_logging", launcher_text)
        self.assertIn("from src.cli import main", launcher_text)

        ps1_text = ps1_path.read_text(encoding="utf-8")
        self.assertNotIn("&&", ps1_text)
        self.assertNotIn("||", ps1_text)
        self.assertIn("$LASTEXITCODE", ps1_text)
        self.assertIn("pyinstaller", ps1_text)
        self.assertIn("packaging/lemon.spec", ps1_text)
        self.assertIn("Compress-Archive", ps1_text)
        self.assertIn("iscc", ps1_text.lower())
        self.assertIn("Lemon-SHA256.txt", ps1_text)

        iss_text = iss_path.read_text(encoding="utf-8")
        self.assertIn("PrivilegesRequired=lowest", iss_text)
        self.assertIn("DefaultDirName={localappdata}\\Programs\\Lemon", iss_text)
        self.assertIn("lemon.db", iss_text)
        self.assertIn("config.json", iss_text)
        self.assertIn("[Icons]", iss_text)
        self.assertIn("{autodesktop}", iss_text)

        readme_text = readme_path.read_text(encoding="utf-8")
        self.assertIn("What Lemon Does", readme_text)
        self.assertIn("1-Click Install & Startup", readme_text)
        self.assertIn("Start-Lemon.bat", readme_text)
        self.assertIn("LemonSetup.exe", readme_text)
        self.assertIn("Optional API Keys", readme_text)
        self.assertIn("Windows Credential Manager", readme_text)
        self.assertIn("Backup & Restore", readme_text)
        self.assertIn("lemon.db", readme_text)
        self.assertIn("Monthly Close Checklist", readme_text)
        self.assertIn("build_windows.ps1", readme_text)

    def test_lemon_opens_without_a_time_zone_list(self) -> None:
        """Windows has no time zone list of its own, so looking up Asia/Kolkata fails there."""
        code = "import sys; sys.modules['tzdata'] = None; import src.api.main"
        done = subprocess.run(  # noqa: S603  # fixed command, no outside input
            [sys.executable, "-c", code],
            cwd=ROOT,
            env={**os.environ, "PYTHONTZPATH": ""},
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
        )
        self.assertEqual(done.returncode, 0, done.stderr[-2000:])


if __name__ == "__main__":
    unittest.main()
