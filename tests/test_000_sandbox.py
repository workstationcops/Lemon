"""Loaded first by test discovery, so every test runs away from the founder's real data."""

from __future__ import annotations

import os
import socket
import unittest
from pathlib import Path

import tests  # noqa: F401  # importing the package enters the sandbox
from checks import sandbox
from src import secrets as secret_store
from src.ai import guard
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


if __name__ == "__main__":
    unittest.main()
