"""Loaded first by test discovery, so every test runs away from the founder's real data."""

from __future__ import annotations

import os
import socket
import unittest
from pathlib import Path

import keyring
from keyring.backend import KeyringBackend

import tests  # noqa: F401  # importing the package enters the sandbox
from checks import sandbox
from src import secrets as secret_store
from src.ai import guard
from src.api.routers.live_sync import forget_business_logins
from src.db.store import resolve_default_db_path


class TestSandbox(unittest.TestCase):
    def test_books_ledgers_and_keys_are_not_the_real_ones(self) -> None:
        folder = Path(os.environ[sandbox.MARKER]).resolve()
        for path in (
            resolve_default_db_path(),
            guard.default_ai_ledger_path(),
            guard.default_decisions_ledger_path(),
        ):
            with self.subTest(path=path.name):
                self.assertTrue(Path(path).resolve().is_relative_to(folder), path)
        self.assertFalse(secret_store.is_keyring_available())
        self.assertEqual(os.environ["LEMON_OFFLINE_MODE"], "1")

    def test_nothing_outside_this_computer_can_be_reached(self) -> None:
        with self.assertRaises(socket.gaierror):
            socket.create_connection(("example.com", 443), timeout=2)

    def test_settings_come_back_after_a_block(self) -> None:
        before = dict(os.environ)
        with sandbox.sandbox() as folder:
            self.assertEqual(os.environ["LEMON_DATA_DIR"], str(folder))
        self.assertEqual(dict(os.environ), before)

    def test_erasing_everything_in_a_block_leaves_the_saved_keys_alone(self) -> None:
        """The quality gate once deleted the founder's real Gmail connection this way."""
        saved = {
            (secret_store.KEYRING_SERVICE_NAME, "COMPOSIO_API_KEY"): "the-founders-key",
            (secret_store.KEYRING_SERVICE_NAME, "SHOPIFY_ADMIN_TOKEN"): "the-shopify-key",
        }

        class ComputerKeys(KeyringBackend):
            priority = 9  # type: ignore[assignment]

            def get_password(self, service: str, username: str) -> str | None:
                return saved.get((service, username))

            def set_password(self, service: str, username: str, password: str) -> None:
                saved[(service, username)] = password

            def delete_password(self, service: str, username: str) -> None:
                del saved[(service, username)]

        before = keyring.get_keyring()
        self.addCleanup(keyring.set_keyring, before)
        keyring.set_keyring(ComputerKeys())
        with sandbox.sandbox():
            self.assertFalse(secret_store.is_keyring_available())
            secret_store.set_secret("COMPOSIO_API_KEY", "a-test-key-of-some-length")
            secret_store.set_secret("SHOPIFY_ADMIN_TOKEN", "a-shopify-test-token")
            forget_business_logins()
            secret_store.delete_secret("COMPOSIO_API_KEY")
        self.assertEqual(
            saved,
            {
                (secret_store.KEYRING_SERVICE_NAME, "COMPOSIO_API_KEY"): "the-founders-key",
                (secret_store.KEYRING_SERVICE_NAME, "SHOPIFY_ADMIN_TOKEN"): "the-shopify-key",
            },
        )
        self.assertEqual(secret_store.get_secret("COMPOSIO_API_KEY")[0], "the-founders-key")
        self.assertEqual(secret_store.get_secret("SHOPIFY_ADMIN_TOKEN")[0], "the-shopify-key")


if __name__ == "__main__":
    unittest.main()
