"""One press of "Connect Gmail": approve Lemon in Composio once, then choose a Gmail account.

Composio is the outside service that runs the Google sign-in. The first time, the founder
approves Lemon on Composio's own page and Lemon picks up a key for their account. The key goes
straight into the saved secrets: it is never shown, logged or sent to the page. Only this
computer can pick it up, because only it holds the secret the sign-in was started with (PKCE).
"""

from __future__ import annotations

import base64
import hashlib
import logging
import secrets as random_secrets
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote, urlparse

import httpx

from src import secrets as secret_store
from src.ai.gmail_connector import (
    COMPOSIO_API_PATH,
    DEFAULT_COMPOSIO_BASE_URL,
    ComposioGmailClient,
)
from src.schema import GmailSignInState, SafeEndState

logger = logging.getLogger(__name__)

APPROVE_PAGE = "https://dashboard.composio.dev/?cliKey="
_APPROVE_LASTS_S = 9 * 60.0  # Composio itself gives ten minutes
_GOOGLE_LASTS_S = 15 * 60.0
_MAX_OPEN = 20

_TRY_AGAIN = 'Press "Connect Gmail" to try again.'
_NO_ANSWER = (
    "Lemon could not reach Composio, the service that runs the Google sign-in. Check your "
    "internet connection and try again."
)
# What Composio's final answers mean: the approval cannot go through any more.
_APPROVAL_ENDED = {
    401: f"The approval did not match this computer. {_TRY_AGAIN}",
    403: (
        "This Composio account may not give Lemon access. Ask the owner of the account, or use "
        "another one."
    ),
    404: f"The approval ran out of time. {_TRY_AGAIN}",
    409: f"The approval was already used. {_TRY_AGAIN}",
    410: "Composio changed how this sign-in works. Please update Lemon.",
}


@dataclass
class _Approval:
    session_id: str
    verifier: str
    code: str
    expires_at: float

    @property
    def url(self) -> str:
        return f"{APPROVE_PAGE}{quote(self.session_id, safe='')}"


@dataclass
class _SignIn:
    signin_id: str
    callback_url: str
    expires_at: float
    google_url: str = ""
    account_id: str = ""


class _ApprovalEnded(Exception):
    """The approval is over. The message is for the founder."""


def _stopped(message: str, signin_id: str = "") -> GmailSignInState:
    return GmailSignInState(
        signin_id=signin_id,
        step="stopped",
        safe_end_state=SafeEndState.NEEDS_REVIEW,
        plain_english_message=message,
    )


class GmailSignIn:
    """Keeps the sign-ins that are open right now. Several can run at the same time."""

    def __init__(self, transport: httpx.BaseTransport | None = None) -> None:
        self._transport = transport
        self._lock = threading.RLock()
        self._approval: _Approval | None = None
        self._open: dict[str, _SignIn] = {}

    def start(
        self, make_client: Callable[[], ComposioGmailClient], callback_url: str
    ) -> GmailSignInState:
        """Open the next page the founder needs: Composio's the first time, else Google's."""
        with self._lock:
            self._forget_old()
            entry = _SignIn(
                signin_id=random_secrets.token_urlsafe(16),
                callback_url=callback_url,
                expires_at=time.monotonic() + _GOOGLE_LASTS_S,
            )
            self._open[entry.signin_id] = entry
            client = make_client()
            if client.is_configured:
                state, key_works = self._open_google(entry, client)
                if key_works:
                    return state
            try:
                return self._approve_state(entry, self._ask_for_approval())
            except (httpx.HTTPError, ValueError, KeyError) as exc:
                logger.warning("Composio sign-in did not start: %s", type(exc).__name__)
                self._open.pop(entry.signin_id, None)
                return _stopped(_NO_ANSWER)

    def check(
        self, make_client: Callable[[], ComposioGmailClient], signin_id: str
    ) -> GmailSignInState:
        """Where this sign-in stands now. Moves it on when the founder has done their part."""
        with self._lock:
            self._forget_old()
            entry = self._open.get(signin_id)
            if entry is None:
                return _stopped(f"This sign-in ran out of time. {_TRY_AGAIN}")
            if not entry.account_id:
                if self._approval is not None:
                    try:
                        if not self._approved(self._approval):
                            return self._approve_state(entry, self._approval)
                    except _ApprovalEnded as exc:
                        self._approval = None
                        self._open.pop(signin_id, None)
                        return _stopped(str(exc))
                    self._approval = None
                client = make_client()
                if not client.is_configured:
                    self._open.pop(signin_id, None)
                    return _stopped(f"The approval ran out of time. {_TRY_AGAIN}")
                return self._open_google(entry, client)[0]
        return self._check_google(make_client(), entry)

    def cancel(self, signin_id: str) -> None:
        with self._lock:
            self._open.pop(signin_id, None)

    def _forget_old(self) -> None:
        now = time.monotonic()
        if self._approval is not None and self._approval.expires_at < now:
            self._approval = None
        self._open = {key: item for key, item in self._open.items() if item.expires_at > now}
        for key in list(self._open)[: max(0, len(self._open) - _MAX_OPEN + 1)]:
            del self._open[key]

    # -- step 1: the founder approves Lemon in Composio ------------------------------------

    def _http(self) -> httpx.Client:
        if self._transport is not None:
            return httpx.Client(timeout=10.0, transport=self._transport)
        return httpx.Client(timeout=10.0)

    def _ask_for_approval(self) -> _Approval:
        if self._approval is not None:
            return self._approval  # the tab that is already open still works
        verifier = random_secrets.token_urlsafe(32)
        digest = hashlib.sha256(verifier.encode("ascii")).digest()
        with self._http() as http:
            resp = http.post(
                f"{DEFAULT_COMPOSIO_BASE_URL}{COMPOSIO_API_PATH}/cli/create-session",
                json={
                    "scope": "project",
                    "source": "Lemon",
                    "code_challenge": base64.urlsafe_b64encode(digest).decode("ascii").rstrip("="),
                    "code_challenge_method": "S256",
                },
            )
            resp.raise_for_status()
            made: dict[str, Any] = resp.json()
        # Without this, anyone who sees the page address could pick up the key.
        if made.get("code_challenge_method") != "S256":
            raise ValueError("The sign-in is not protected.")
        self._approval = _Approval(
            session_id=str(made["id"]),
            verifier=verifier,
            code=str(made["code"]),
            expires_at=time.monotonic() + _APPROVE_LASTS_S,
        )
        return self._approval

    def _approve_state(self, entry: _SignIn, approval: _Approval) -> GmailSignInState:
        return GmailSignInState(
            signin_id=entry.signin_id,
            step="approve",
            url=approval.url,
            code=approval.code,
            safe_end_state=SafeEndState.NEEDS_REVIEW,
            plain_english_message=(
                f"Sign in to Composio and approve Lemon. Check that the page shows {approval.code}."
            ),
        )

    def _approved(self, approval: _Approval) -> bool:
        """True once approved, with the key saved. Composio hands the key out only once."""
        try:
            with self._http() as http:
                resp = http.get(
                    f"{DEFAULT_COMPOSIO_BASE_URL}{COMPOSIO_API_PATH}/cli/get-session",
                    params={"id": approval.session_id},
                    headers={"x-cli-session-secret": approval.verifier},
                )
            if resp.status_code in _APPROVAL_ENDED:
                raise _ApprovalEnded(_APPROVAL_ENDED[resp.status_code])
            resp.raise_for_status()
            answer = resp.json()
        except (httpx.HTTPError, ValueError):
            return False  # a short break in the connection; the page asks again
        key = str(answer.get("api_key") or "").strip()
        if answer.get("status") != "linked":
            return False
        if not key:
            raise _ApprovalEnded(_APPROVAL_ENDED[409])
        try:
            secret_store.set_secret("COMPOSIO_API_KEY", key)
            # An entry of an older account does not work with the new key.
            secret_store.delete_config_value("COMPOSIO_AUTH_CONFIG_ID")
            if not secret_store.get_setting("COMPOSIO_USER_ID"):
                secret_store.set_config_value(
                    "COMPOSIO_USER_ID", f"lemon-{random_secrets.token_hex(8)}"
                )
        except (OSError, ValueError) as exc:
            logger.warning("The Composio sign-in could not be saved: %s", type(exc).__name__)
            raise _ApprovalEnded(
                f"Lemon could not save the sign-in on this computer. {_TRY_AGAIN}"
            ) from exc
        return True

    # -- step 2: the founder chooses a Gmail account ---------------------------------------

    def _open_google(
        self, entry: _SignIn, client: ComposioGmailClient
    ) -> tuple[GmailSignInState, bool]:
        """The Google page, and False when Composio no longer accepts the saved key."""
        link = client.create_connect_link(callback_url=entry.callback_url)
        if (
            urlparse(link.redirect_url).scheme != "https"
            or not link.connected_account_id
        ):
            state = _stopped(link.plain_english_message)
            if link.mode != "composio_key_rejected":
                self._open.pop(entry.signin_id, None)
            return state, link.mode != "composio_key_rejected"
        entry.google_url = link.redirect_url
        entry.account_id = link.connected_account_id
        entry.expires_at = time.monotonic() + _GOOGLE_LASTS_S
        return self._google_state(entry), True

    def _google_state(self, entry: _SignIn) -> GmailSignInState:
        return GmailSignInState(
            signin_id=entry.signin_id,
            step="google",
            url=entry.google_url,
            safe_end_state=SafeEndState.NEEDS_REVIEW,
            plain_english_message="Choose your Gmail account and allow access.",
        )

    def _check_google(self, client: ComposioGmailClient, entry: _SignIn) -> GmailSignInState:
        account = client.account_state(entry.account_id)
        if account in {"FAILED", "EXPIRED", "REVOKED", "INACTIVE"}:
            self.cancel(entry.signin_id)
            return _stopped(f"The Google sign-in was not finished. {_TRY_AGAIN}")
        if account != "ACTIVE":
            return self._google_state(entry)
        email = client.email_of(entry.account_id)
        self.cancel(entry.signin_id)
        return GmailSignInState(
            signin_id=entry.signin_id,
            step="done",
            email_address=email,
            safe_end_state=SafeEndState.AUTO_VERIFIED,
            plain_english_message=f"{email or 'Your Gmail inbox'} is connected.",
        )
