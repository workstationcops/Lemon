"""Ship-readiness scenarios: several Gmail inboxes with one button, and websites from Ask Lemon."""

from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

from checks.sandbox import sandbox
from checks.scenario_types import ScenarioOutcome
from src.ai import gmail_connector
from src.ai.browser_agent import BrowserAgent
from src.ai.browser_window import PageElement, PageView
from src.ai.gmail_connector import ComposioGmailClient
from src.ai.gmail_signin import GmailSignIn
from src.api.deps import set_browser_agent, set_gmail_sign_in
from src.api.main import app, set_workspace_store
from src.db.store import WorkspaceStore
from src.schema import BrandProfileUpdateRequest
from tests.test_gmail_intake import BRAND, GSTIN, FakeGmail, attached, bill_text, mail, picture
from tests.test_ship_browser_agent import FakeGateway, FakeWindow
from tests.test_ship_gmail_signin import KEY, FakeComposio

SHOP = "https://boxes.example.com"
THANKS = f"{SHOP}/thanks"
WAIT_S = 20


def _outcome(
    feature_id: str, scenario_id: str, title: str, checks: dict[str, bool], detail: str
) -> ScenarioOutcome:
    failed = [name for name, is_right in checks.items() if not is_right]
    return ScenarioOutcome(
        feature_id=feature_id,
        scenario_id=scenario_id,
        title=title,
        passed=not failed,
        safe_end_state="hard_integrity_block" if failed else "auto_verified",
        books_balanced=True,
        metrics=dict(checks),
        alerts=tuple(failed),
        detail=f"Failed: {', '.join(failed)}." if failed else detail,
    )


def scenario_two_gmail_inboxes_with_one_button() -> ScenarioOutcome:
    composio = FakeComposio()
    transport = httpx.MockTransport(composio)
    with sandbox() as folder:
        settings = {"LEMON_CONFIG_PATH": str(Path(folder) / "gmail-config.json")}
        with (
            patch.dict(os.environ, settings),
            patch(
                "src.api.routers.bills.get_gmail_client",
                lambda: ComposioGmailClient(transport=transport),
            ),
        ):
            os.environ.pop("COMPOSIO_API_KEY", None)
            gmail_connector._EMAIL_BY_ACCOUNT.clear()
            set_gmail_sign_in(GmailSignIn(transport=transport))
            set_workspace_store(WorkspaceStore(Path(folder) / "gmail.db"))
            try:
                api = TestClient(app)
                shown: list[str] = []

                def press(path: str, body: dict[str, str]) -> dict[str, Any]:
                    answer = api.post(f"/api/v1/gmail/signin{path}", json=body)
                    shown.append(answer.text)
                    state: dict[str, Any] = answer.json()
                    return state

                first = press("", {})
                composio.approved = True
                first_google = press("/check", {"signin_id": first["signin_id"]})
                composio.choose_account("bills@kaveri.example")
                first_done = press("/check", {"signin_id": first["signin_id"]})
                second = press("", {})
                composio.choose_account("founder@kaveri.example")
                second_done = press("/check", {"signin_id": second["signin_id"]})
                status = api.get("/api/v1/gmail/status")
                shown.append(status.text)
                inboxes = {a["email_address"] for a in status.json()["connected_accounts"]}
            finally:
                set_gmail_sign_in(None)
                set_workspace_store(None)
                gmail_connector._EMAIL_BY_ACCOUNT.clear()
    return _outcome(
        "F04",
        "GMAIL-1",
        "Connect Gmail: approve once, then two inboxes with one button each",
        {
            "approval_page_only_the_first_time": first["step"] == "approve"
            and second["step"] == "google",
            "google_page_follows_the_approval": first_google["step"] == "google",
            "both_sign_ins_finished": first_done["step"] == second_done["step"] == "done",
            "both_inboxes_listed": inboxes == {"bills@kaveri.example", "founder@kaveri.example"},
            "no_key_on_any_screen": not any(KEY in text for text in shown),
        },
        "One approval in Composio, then each inbox took one button and Google's own page. Both "
        "inboxes are listed, and the access key never reached the screen.",
    )


def _wait(api: TestClient, link: str, *statuses: str) -> dict[str, Any]:
    deadline = time.monotonic() + WAIT_S
    while True:
        view: dict[str, Any] = api.get(link).json()
        if view["status"] in statuses or time.monotonic() > deadline:
            return view
        time.sleep(0.01)


def scenario_website_task_asks_before_it_sends() -> ScenarioOutcome:
    send = PageElement(id=1, kind="button", name="Send enquiry")
    window = FakeWindow(
        {
            SHOP: PageView(SHOP, "Box Bazaar", "Medium box ₹18", (send,)),
            THANKS: PageView(THANKS, "Thanks", "Reference BX-771"),
        },
        {"Send enquiry": THANKS},
    )
    gateway = FakeGateway(
        {"action": "press", "id": 1, "text": "Sending the enquiry"},
        {"action": "done", "text": "Sent. The reference is BX-771."},
    )
    with sandbox() as folder:
        agent = BrowserAgent(
            make_window=lambda: window,  # type: ignore[arg-type, return-value]
            make_gateway=lambda: gateway,  # type: ignore[arg-type, return-value]
            make_decisions=lambda: None,  # type: ignore[arg-type, return-value]
        )
        set_browser_agent(agent)
        set_workspace_store(WorkspaceStore(Path(folder) / "websites.db"))
        try:
            api = TestClient(app)
            ai_off = api.post("/api/v1/browser/tasks", json={"goal": "open boxes.example.com"})
            with patch("src.api.routers.browser.why_no_browser", return_value=("", "")):
                chat = api.post(
                    "/api/v1/founder/assist",
                    json={"question": "open boxes.example.com and send them an enquiry"},
                ).json()
                started = api.post("/api/v1/browser/tasks", json={"goal": chat["card_data"]["goal"]})
            link = f"/api/v1/browser/tasks/{started.json()['task_id']}"
            asking = _wait(api, link, "waiting", "done", "failed")
            pressed_too_early = "press Send enquiry" in window.done
            question = asking["question"] or {"question_id": "", "kind": ""}
            api.post(
                f"{link}/reply", json={"question_id": question["question_id"], "choice": "allow"}
            )
            ended = _wait(api, link, "done", "failed", "stopped")
            messages = api.get("/api/v1/workspace/state").json()["chat_messages"]
        finally:
            agent.close()
            set_browser_agent(None)
            set_workspace_store(None)
    return _outcome(
        "F07",
        "WEB-1",
        "Ask Lemon uses a website, and asks before it sends anything",
        {
            "ai_off_explains_itself": ai_off.status_code == 422
            and ai_off.json()["reason"] == "ai_off",
            "chat_recognises_a_website_request": chat["card_type"] == "browser_task",
            "asks_before_sending": question["kind"] == "action" and not pressed_too_early,
            "sends_after_a_yes": "press Send enquiry" in window.done,
            "answer_is_kept_in_the_chat": ended["status"] == "done"
            and bool(messages)
            and messages[-1]["content"] == "Sent. The reference is BX-771.",
        },
        "The request started from Ask Lemon, waited for a yes before pressing Send enquiry, then "
        "reported the reference and kept the answer in the chat.",
    )


def scenario_only_real_bills_enter_the_books() -> ScenarioOutcome:
    """Bills, logos, a newsletter banner, an unread photo, another company and another month."""
    gmail = FakeGmail(
        mail(
            1,
            attached("logo.png", picture(380, 120), "image/png"),
            attached("banner.png", picture(1072, 376), "image/png"),
            subject="GST made easy",
        ),
        mail(2, attached("photo.jpg", picture(940, 1256, "JPEG"), "image/jpeg")),
        mail(3, attached("other.txt", bill_text("OTH/1", buyer="29AABCA1122K1ZZ").encode())),
        mail(4, attached("november.txt", bill_text("SGP/NOV", "2026-11-20").encode())),
        *(mail(10 + n, attached(f"{n}.txt", bill_text(f"SGP/{n}").encode())) for n in range(30)),
    )
    with sandbox() as folder:
        store = WorkspaceStore(Path(folder) / "intake.db")
        store.update_brand_profile(
            BrandProfileUpdateRequest(brand_name=BRAND, brand_gstin=GSTIN, brand_state="MH")
        )
        client = ComposioGmailClient(api_key="test", transport=httpx.MockTransport(gmail))
        set_workspace_store(store)
        try:
            with patch("src.api.routers.bills.get_gmail_client", lambda: client):
                answer = TestClient(app).post(
                    "/api/v1/gmail/sync", json={"days_back": 90, "return_period": "122026"}
                )
            body = answer.json().get("result") or answer.json()
            state = store.get_workspace_state()
        finally:
            set_workspace_store(None)
    return _outcome(
        "F04",
        "GMAIL-2",
        "A Gmail fetch adds only this company's bills of the month asked for",
        {
            "all_30_bills_over_two_pages_added": body["imported_count"] == state.total_bills == 30,
            "logos_and_banners_ignored": body["pictures_left_out_count"] == 2,
            "unread_photo_not_saved_as_a_zero_bill": body["not_read_count"] == 1,
            "other_company_left_out": body["filtered_out_count"] == 1,
            "other_month_left_out": body["other_month_count"] == 1,
            "says_that_ai_is_off": "AI reading is off" in body["plain_english_summary"],
            "books_balance": state.books_balanced,
        },
        "30 bills were added. Two logos, a photo nobody had read, another company's bill and a "
        "November bill stayed out of the December books, each with its reason.",
    )


SCENARIOS = [
    ("F04", scenario_two_gmail_inboxes_with_one_button),
    ("F04", scenario_only_real_bills_enter_the_books),
    ("F07", scenario_website_task_asks_before_it_sends),
]
