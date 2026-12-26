"""Connect Gmail with one button: approve Lemon in Composio once, then add several inboxes."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

from src import secrets as secret_store
from src.ai import gmail_connector
from src.ai.gmail_connector import ComposioGmailClient
from src.ai.gmail_signin import GmailSignIn
from src.api.deps import set_gmail_client, set_gmail_sign_in
from src.api.main import app, set_workspace_store
from src.db.store import WorkspaceStore

KEY = "made-up-for-this-test"


class FakeComposio:
    """Composio as the documentation describes it, with a founder who presses the buttons."""

    def __init__(self) -> None:
        self.approved = False
        self.key_handed_out = False
        self.challenge = ""
        self.accounts: dict[str, dict[str, object]] = {}
        self.emails: dict[str, str] = {}
        self.unreadable: set[str] = set()
        self.reject_key = False
        self.protects_sessions = True
        self.session_answer = 0
        self.transient_failures = 0
        self.calls: list[str] = []

    def choose_account(self, email: str) -> None:
        """The founder picks this Gmail account on the Google page that was opened last."""
        account_id = list(self.accounts)[-1]
        self.accounts[account_id]["status"] = "ACTIVE"
        self.emails[account_id] = email

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/api/v3.1")
        self.calls.append(f"{request.method} {path}")
        body = json.loads(request.content) if request.content else {}
        if path == "/cli/create-session":
            self.challenge = body["code_challenge"]
            made = {"id": "11111111-2222-4333-8444-555555555555", "code": "A1B2C3", "status": "pending"}
            if self.protects_sessions:
                made["code_challenge_method"] = "S256"
            return httpx.Response(201, json=made)
        if path == "/cli/get-session":
            if self.session_answer:
                return httpx.Response(self.session_answer, json={"error": {"message": "over"}})
            secret = request.headers.get("x-cli-session-secret", "")
            digest = hashlib.sha256(secret.encode()).digest()
            if base64.urlsafe_b64encode(digest).decode().rstrip("=") != self.challenge:
                return httpx.Response(401, json={})
            if not self.approved:
                return httpx.Response(200, json={"status": "pending", "api_key": None})
            if self.key_handed_out:
                return httpx.Response(409, json={})
            self.key_handed_out = True
            return httpx.Response(200, json={"status": "linked", "api_key": KEY})
        if self.reject_key or request.headers.get("x-api-key") != KEY:
            return httpx.Response(401, json={"error": {"message": "Invalid API key"}})
        if path == "/auth_configs":
            if request.method == "POST":
                return httpx.Response(201, json={"auth_config": {"id": "ac_lemon"}})
            return httpx.Response(200, json={"items": []})
        if path == "/connected_accounts/link":
            account_id = f"ca_inbox_{len(self.accounts) + 1}"
            self.accounts[account_id] = {
                "id": account_id,
                "status": "INITIATED",
                "user_id": body.get("user_id", ""),
            }
            url = f"https://connect.composio.dev/link/{account_id}"
            return httpx.Response(
                201, json={"redirect_url": url, "connected_account_id": account_id}
            )
        if path == "/connected_accounts":
            if self.transient_failures > 0:
                self.transient_failures -= 1
                return httpx.Response(503, json={"error": {"message": "temporary outage"}})
            wanted = request.url.params.get_list("statuses")
            wanted_uids = request.url.params.get_list("user_ids")
            items = [
                a
                for a in self.accounts.values()
                if (not wanted or a["status"] in wanted)
                and (not wanted_uids or a.get("user_id") in wanted_uids)
            ]
            return httpx.Response(200, json={"items": items})
        if path.startswith("/connected_accounts/"):
            account = self.accounts.get(path.rsplit("/", 1)[-1])
            if account is None:
                return httpx.Response(404, json={})
            if request.method == "DELETE":
                del self.accounts[str(account["id"])]
                return httpx.Response(200, json={"success": True})
            if request.method == "PATCH":
                account.update(body)
            return httpx.Response(200, json=account)
        account_id = body.get("connected_account_id", "")
        if path == "/tools/execute/GMAIL_GET_PROFILE":
            return httpx.Response(
                200, json={"successful": True, "data": {"emailAddress": self.emails[account_id]}}
            )
        if path == "/tools/execute/GMAIL_FETCH_EMAILS":
            if account_id in self.unreadable:
                return httpx.Response(200, json={"successful": False, "error": "token expired"})
            return httpx.Response(200, json={"successful": True, "data": {"messages": []}})
        return httpx.Response(404, json={"error": path})


class GmailSignInTest(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        settings = {"LEMON_CONFIG_PATH": str(Path(folder.name) / "config.json")}
        env = patch.dict(os.environ, settings)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("COMPOSIO_API_KEY", None)
        gmail_connector._EMAIL_BY_ACCOUNT.clear()

        self.composio = FakeComposio()
        transport = httpx.MockTransport(self.composio)
        clients = patch(
            "src.api.routers.bills.get_gmail_client",
            lambda: ComposioGmailClient(transport=transport),
        )
        clients.start()
        self.addCleanup(clients.stop)
        set_gmail_client(None)
        set_gmail_sign_in(GmailSignIn(transport=transport))
        self.addCleanup(set_gmail_sign_in, None)
        set_workspace_store(WorkspaceStore(Path(folder.name) / "lemon.db"))
        self.addCleanup(set_workspace_store, None)
        self.api = TestClient(app)

    def start(self) -> dict[str, str]:
        return self.api.post("/api/v1/gmail/signin", json={}).json()

    def check(self, state: dict[str, str]) -> dict[str, str]:
        answer = self.api.post(
            "/api/v1/gmail/signin/check", json={"signin_id": state["signin_id"]}
        )
        self.assertNotIn(KEY, answer.text)
        return answer.json()

    def connect(self, email: str) -> dict[str, str]:
        state = self.start()
        if state["step"] == "approve":
            self.composio.approved = True
            state = self.check(state)
        self.assertEqual(state["step"], "google")
        self.composio.choose_account(email)
        return self.check(state)

    def test_first_time_needs_one_approval_and_no_key_on_screen(self) -> None:
        state = self.start()
        self.assertEqual((state["step"], state["code"]), ("approve", "A1B2C3"))
        self.assertTrue(state["url"].startswith("https://dashboard.composio.dev/?cliKey=1111"))
        self.assertEqual(self.check(state)["step"], "approve")

        self.composio.approved = True
        google = self.check(state)
        self.assertEqual(google["step"], "google")
        self.assertEqual(google["url"], "https://connect.composio.dev/link/ca_inbox_1")
        self.assertEqual(secret_store.get_secret("COMPOSIO_API_KEY")[0], KEY)
        self.assertEqual(self.check(google)["step"], "google")

        self.composio.choose_account("founder@brand.in")
        done = self.check(google)
        self.assertEqual((done["step"], done["email_address"]), ("done", "founder@brand.in"))

    def test_several_inboxes_are_connected_together(self) -> None:
        for email in ("founder@brand.in", "accounts@brand.in", "ads@brand.in"):
            self.assertEqual(self.connect(email)["email_address"], email)
        self.assertEqual(self.composio.calls.count("POST /cli/create-session"), 1)

        status = self.api.get("/api/v1/gmail/status").json()
        self.assertEqual(
            [account["email_address"] for account in status["connected_accounts"]],
            ["founder@brand.in", "accounts@brand.in", "ads@brand.in"],
        )
        synced = self.api.post("/api/v1/gmail/sync", json={"provider": "composio"}).json()
        self.assertEqual(synced["accounts_synced"], 3)

    def test_two_sign_ins_can_be_open_at_the_same_time(self) -> None:
        self.connect("founder@brand.in")
        first, second = self.start(), self.start()
        self.assertNotEqual(first["url"], second["url"])
        self.composio.choose_account("second@brand.in")
        self.assertEqual(self.check(second)["email_address"], "second@brand.in")
        self.assertEqual(self.check(first)["step"], "google")

    def test_the_same_inbox_twice_is_listed_and_removed_as_one(self) -> None:
        self.connect("founder@brand.in")
        self.connect("Founder@brand.in")
        status = self.api.get("/api/v1/gmail/status").json()
        self.assertEqual(status["connected_accounts_count"], 1)
        account_id = status["connected_accounts"][0]["connected_account_id"]
        self.assertTrue(self.api.delete(f"/api/v1/gmail/accounts/{account_id}").json()["disconnected"])
        self.assertEqual(self.composio.accounts, {})

    def test_one_inbox_that_cannot_be_read_does_not_hide_the_others(self) -> None:
        self.connect("founder@brand.in")
        self.connect("accounts@brand.in")
        self.composio.unreadable = {"ca_inbox_1"}
        answer = self.api.post("/api/v1/gmail/sync", json={"provider": "composio"})
        result = answer.json()["result"]
        self.assertEqual((answer.status_code, result["accounts_synced"]), (422, 1))
        self.assertIn("could not read founder@brand.in", result["plain_english_summary"])

        self.composio.unreadable = {"ca_inbox_1", "ca_inbox_2"}
        answer = self.api.post("/api/v1/gmail/sync", json={"provider": "composio"})
        self.assertEqual(answer.json()["result"]["mode"], "sync_error")

    def test_an_inbox_google_signed_out_is_shown_but_an_unfinished_one_is_not(self) -> None:
        self.connect("founder@brand.in")
        self.connect("accounts@brand.in")
        self.api.get("/api/v1/gmail/status")
        self.start()
        self.composio.accounts["ca_inbox_1"]["status"] = "EXPIRED"
        self.composio.accounts["ca_inbox_3"]["status"] = "EXPIRED"
        gmail_connector._EMAIL_BY_ACCOUNT.clear()  # as after a restart of Lemon
        status = self.api.get("/api/v1/gmail/status").json()
        self.assertEqual(
            [account["email_address"] for account in status["needs_sign_in"]], ["founder@brand.in"]
        )
        self.assertEqual(status["connected_accounts_count"], 1)

    def test_a_key_that_stopped_working_asks_for_approval_again(self) -> None:
        self.connect("founder@brand.in")
        self.composio.reject_key = True
        status = self.api.get("/api/v1/gmail/status").json()
        self.assertEqual((status["configured"], status["mode"]), (False, "composio_key_rejected"))
        self.assertEqual(self.start()["step"], "approve")

    def test_an_approval_that_ended_says_what_to_do(self) -> None:
        for answer, words in ((404, "ran out of time"), (403, "Ask the owner"), (401, "did not match")):
            with self.subTest(answer=answer):
                self.composio.session_answer = 0
                state = self.start()
                self.composio.session_answer = answer
                ended = self.check(state)
                self.assertEqual(ended["step"], "stopped")
                self.assertIn(words, ended["plain_english_message"])
        self.assertEqual(secret_store.get_secret("COMPOSIO_API_KEY")[0], "")

    def test_a_missed_answer_does_not_end_the_sign_in(self) -> None:
        state = self.start()
        self.composio.session_answer = 503
        self.assertEqual(self.check(state)["step"], "approve")

    def test_an_unprotected_approval_is_refused(self) -> None:
        self.composio.protects_sessions = False
        self.assertEqual(self.start()["step"], "stopped")

    def test_unknown_or_cancelled_sign_in_stops(self) -> None:
        self.connect("founder@brand.in")
        state = self.start()
        self.api.post("/api/v1/gmail/signin/cancel", json={"signin_id": state["signin_id"]})
        self.assertEqual(self.check(state)["step"], "stopped")

    def test_erasing_everything_keeps_composio_and_gmail_connected(self) -> None:
        self.connect("founder@brand.in")
        self.connect("accounts@brand.in")
        self.assertNotIn("Gmail", self.api.get("/api/v1/workspace/erase-preview").json()["logins"])
        old_user = secret_store.get_setting("COMPOSIO_USER_ID")
        erased = self.api.post("/api/v1/workspace/erase", json={"confirm": True}).json()
        self.assertEqual(erased["still_connected"], [])
        self.assertEqual(len(self.composio.accounts), 2)
        self.assertEqual(secret_store.get_secret("COMPOSIO_API_KEY")[0], KEY)
        self.assertTrue(old_user.startswith("lemon-"))
        self.assertEqual(secret_store.get_setting("COMPOSIO_USER_ID"), old_user)
        status = self.api.get("/api/v1/gmail/status").json()
        self.assertTrue(status["connected"])
        self.assertEqual(status["connected_accounts_count"], 2)

    def test_composio_recovers_user_id_when_config_is_fresh(self) -> None:
        self.connect("founder@brand.in")
        old_user = secret_store.get_setting("COMPOSIO_USER_ID")
        secret_store.delete_config_value("COMPOSIO_USER_ID")
        status = self.api.get("/api/v1/gmail/status").json()
        self.assertTrue(status["connected"])
        self.assertEqual(status["connected_accounts"][0]["email_address"], "founder@brand.in")
        self.assertEqual(secret_store.get_setting("COMPOSIO_USER_ID"), old_user)

    def test_composio_retries_transient_503_and_stays_connected(self) -> None:
        self.connect("founder@brand.in")
        self.composio.transient_failures = 1
        with patch("src.ai.gmail_connector.time.sleep"):
            status = self.api.get("/api/v1/gmail/status").json()
        self.assertTrue(status["connected"])
        self.assertEqual(status["connected_accounts_count"], 1)


if __name__ == "__main__":
    unittest.main()
