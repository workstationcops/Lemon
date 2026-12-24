"""Keep tests away from the founder's real books, saved keys and paid AI calls.

Without this, a test that opens the default store writes into the real books on this computer,
and a chat test with AI switched on spends the founder's own Gemini budget.
"""

from __future__ import annotations

import atexit
import os
import shutil
import socket
import tempfile
from collections.abc import Iterator, MutableMapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from unittest.mock import patch

MARKER = "LEMON_TEST_SANDBOX"
NO_KEYRING = "keyring.backends.null.Keyring"
_THIS_COMPUTER = {"", "localhost", "127.0.0.1", "::1", "testserver"}
_real_lookup = socket.getaddrinfo


def _only_this_computer(host: Any, *args: Any, **kwargs: Any) -> Any:
    """Look up an address like a computer without internet: only its own name works."""
    name = host.decode() if isinstance(host, bytes) else str(host or "")
    if name.lower() not in _THIS_COMPUTER:
        raise socket.gaierror(socket.EAI_NONAME, f"Tests may not reach {name}. Use a fake transport.")
    return _real_lookup(host, *args, **kwargs)


def sandbox_settings(folder: Path) -> dict[str, str]:
    return {
        MARKER: str(folder),
        "LEMON_DATA_DIR": str(folder),
        "LEMON_DB_PATH": str(folder / "lemon.db"),
        "LEMON_DECISIONS_LEDGER": str(folder / "reports" / "decisions_ledger.jsonl"),
        "LEMON_OFFLINE_MODE": "1",
    }


@contextmanager
def _saved_keys_out_of_reach() -> Iterator[None]:
    """Swap the computer's own key store for an empty one, then put the real one back.

    A scenario that erases everything also deletes the saved logins. Without this swap it deletes
    the founder's real ones.
    """
    try:
        import keyring
        from keyring.backends import null
    except ImportError:
        yield
        return
    real = keyring.get_keyring()
    keyring.set_keyring(null.Keyring())
    try:
        yield
    finally:
        keyring.set_keyring(real)


def enter(environ: MutableMapping[str, str] = os.environ) -> Path:
    """Point this process, and the ones it starts, at a throwaway folder. Safe to call twice.

    This process also loses the internet, so a forgotten fake cannot send anything out.
    """
    socket.getaddrinfo = _only_this_computer
    if environ.get(MARKER):
        return Path(environ[MARKER])
    folder = Path(tempfile.mkdtemp(prefix="lemon-tests-"))
    atexit.register(shutil.rmtree, folder, ignore_errors=True)
    environ.update(sandbox_settings(folder))
    # Read once, when keyring is first imported. The keys saved on this computer stay unseen.
    environ["PYTHON_KEYRING_BACKEND"] = NO_KEYRING
    return folder


@contextmanager
def sandbox() -> Iterator[Path]:
    """The same for one block of code. The settings from before come back afterwards."""
    with tempfile.TemporaryDirectory(prefix="lemon-checks-", ignore_cleanup_errors=True) as tmp:
        folder = Path(tmp)
        settings = {**sandbox_settings(folder), "PYTHON_KEYRING_BACKEND": NO_KEYRING}
        before = {name: os.environ.get(name) for name in settings}
        try:
            # The real key store is looked up first, while the settings still name it.
            with _saved_keys_out_of_reach():
                os.environ.update(settings)
                with patch.object(socket, "getaddrinfo", _only_this_computer):
                    yield folder
        finally:
            for name, value in before.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value
