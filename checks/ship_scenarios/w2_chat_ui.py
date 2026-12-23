"""Ship-readiness acceptance scenarios for Sprint W2-Chat-UI (grounded chat, routing & UI)."""

from __future__ import annotations

import os
import re
import tempfile
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import patch

from fastapi.testclient import TestClient

from checks.scenario_types import ScenarioOutcome
from src.ai.founder_chat import answer_founder_question
from src.ai.gateway import AIGateway, AIGatewayResponse
from src.ai.gmail_connector import GMAIL_SETUP_STEPS
from src.ai.intent_decisions import FounderIntentRoute
from src.api.main import app, set_workspace_store
from src.db.store import WorkspaceStore

ROOT = Path(__file__).resolve().parents[2]
FRONTEND_SRC = ROOT / "frontend" / "src"


def _offline_env() -> dict[str, str]:
    return {
        "LEMON_OFFLINE_MODE": "1",
        "GEMINI_API_KEY": "",
        "GOOGLE_API_KEY": "",
    }


def _outcome(
    scenario_id: str,
    title: str,
    passed: bool,
    detail: str,
    metrics: dict[str, Any],
) -> ScenarioOutcome:
    return ScenarioOutcome(
        feature_id="F13",
        scenario_id=scenario_id,
        title=title,
        passed=passed,
        safe_end_state="auto_verified" if passed else "hard_integrity_block",
        books_balanced=True,
        metrics=metrics,
        alerts=(),
        detail=detail,
    )


def _scenario_w2_grounded_chat_and_routing() -> ScenarioOutcome:
    scenario_id = "W2-CHAT-UI-ASK-LEMON"
    title = "Ask Lemon quotes real GST payable vs total sales, routes concrete questions and honest GSTIN copy"
    metrics: dict[str, Any] = {}
    try:
        with tempfile.TemporaryDirectory() as tmp:
            store = WorkspaceStore(Path(tmp) / "w2_ship.db")
            set_workspace_store(store)
            try:
                with patch.dict(os.environ, _offline_env()):
                    client = TestClient(app)
                    seed = client.post("/api/v1/workspace/seed-sample")
                    ask = lambda q: client.post(
                        "/api/v1/founder/assist", json={"question": q}
                    )
                    gst_body = ask("How much GST do I owe this month?").json()
                    gst_reply = str(gst_body.get("reply") or "")
                    gst_ok = (
                        gst_body.get("mode") == "deterministic_gst_to_pay"
                        and "435.48" in gst_reply
                        and "GST on your sales: Rs 435.48" in gst_reply
                        and "Net GST Sales Payable" not in gst_reply
                    )

                    payouts = str(
                        ask("What are my bank payouts and pending COD?").json().get("reply")
                        or ""
                    )
                    payouts_ok = (
                        "7,524.41" in payouts
                        and "5,025.41" in payouts
                        and "1,499.00" in payouts
                    )

                    concrete_questions = (
                        "can I claim GST on a new MacBook?",
                        "Do I have to pay GST on my warehouse rent? landlord has no GST number",
                        "What is the composition scheme limit?",
                        "My GSTIN got suspended what do I do",
                        "how do I file income tax return for my pvt ltd",
                        "Can I claim GST on my lawyer bill?",
                        "What is the TDS on my Rs 40,000 shop rent?",
                    )
                    concrete_ok = True
                    for question in concrete_questions:
                        body = ask(question).json()
                        reply = str(body.get("reply") or "")
                        if (
                            body.get("mode") == "decisions_clarify"
                            or body.get("card_type") == "hsn_lookup"
                            or "Sugar confectionery" in reply
                            or "Shaving cream" in reply
                        ):
                            concrete_ok = False

                    vague = ask("fix everything").json()
                    vague_ok = vague.get("mode") == "decisions_clarify"

                    due_reply = str(
                        ask("When is my GSTR-3B due this month?").json().get("reply") or ""
                    )
                    due_ok = bool(
                        re.match(r"GSTR-3B for \w+ \d{4} (?:is|was) due on 20 \w+ \d{4}\.", due_reply)
                    ) and all(token in due_reply for token in ("GSTR-1", "13th", "22nd or 24th"))

                    fake_gstin = str(
                        ask("Is 27AABCF1234C1ZA a valid GSTIN?").json().get("reply") or ""
                    )
                    valid_gstin = str(
                        ask("Is 27AABCL1234C1Z4 a valid GSTIN?").json().get("reply") or ""
                    )
                    gstin_ok = (
                        "GSTIN format looks right" in fake_gstin
                        and "check gst.gov.in" in fake_gstin
                        and "Maharashtra" in fake_gstin
                        and "NOT a valid GSTIN" not in fake_gstin
                        and "registered in Maharashtra" not in fake_gstin
                        and "GSTIN format looks right" in valid_gstin
                        and "check gst.gov.in" in valid_gstin
                        and "registered in Maharashtra" not in valid_gstin
                        and fake_gstin.replace("27AABCF1234C1ZA", "GSTIN")
                        == valid_gstin.replace("27AABCL1234C1Z4", "GSTIN")
                    )

                    vendor_reply = str(
                        ask("Which vendors are holding up my money?").json().get("reply")
                        or ""
                    )
                    codes_ok = (
                        "GSTR-2B Credit Check (F05)" not in vendor_reply
                        and re.search(r"\bF0[1-9]\b|\bF1[0-3]\b", vendor_reply) is None
                        and "Money & Tax" in vendor_reply
                    )

                    files_ok = (
                        seed.status_code == 200
                        and bool(gst_body.get("reply"))
                        and bool(payouts)
                    )
                    passed = (
                        files_ok
                        and gst_ok
                        and payouts_ok
                        and concrete_ok
                        and vague_ok
                        and due_ok
                        and gstin_ok
                        and codes_ok
                    )
                    metrics = {
                        "gst_payable_quote": "435.48" in gst_reply,
                        "gst_on_sales_quoted": "GST on your sales: Rs 435.48"
                        in gst_reply,
                        "sales_never_labeled_payable": "Net GST Sales Payable"
                        not in gst_reply,
                        "payouts_reported": payouts_ok,
                        "concrete_questions_routed": concrete_ok,
                        "vague_still_clarifies": vague_ok,
                        "due_dates_real": due_ok,
                        "gstin_honest": gstin_ok,
                        "zero_dead_f_codes": codes_ok,
                    }
            finally:
                set_workspace_store(None)
    except Exception as exc:
        return _outcome(
            scenario_id,
            title,
            False,
            f"{type(exc).__name__}: {exc}",
            {"error": f"{type(exc).__name__}: {exc}"},
        )
    return _outcome(
        scenario_id,
        title,
        passed,
        (
            "Seeded SQLite workspace: Ask Lemon quoted the Rs 435.48 GST payable on sales "
            "with the amount to pay first, reported Razorpay payouts, routed concrete tax "
            "questions without dead-end clarify, kept vague prompts clarifying, gave "
            "real due dates, honest format-only GSTIN wording and zero F05 tab references."
            if passed
            else "One or more W2 chat grounding/routing assertions failed."
        ),
        metrics,
    )


def _scenario_w2_helium_grounding_and_frontend_ui() -> ScenarioOutcome:
    scenario_id = "W2-CHAT-UI-FRONTEND-POLISH"
    title = "Helium grounding preserves founder amounts and frontend copy/navigation/scroll fixes hold"
    metrics: dict[str, Any] = {}
    try:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            store = WorkspaceStore(tmp_path / "w2_ship_ground.db")
            ws = store.get_workspace_state()
            live_gw = AIGateway(offline_mode=False, ledger_path=tmp_path / "cost.jsonl")
            live_gw.api_key = "ship-w2-dummy-key"
            grounded_text = "On your Rs 40,000 monthly shop rent, TDS under Section 194-I is 10%."
            route = FounderIntentRoute(
                intent="gst_credit_and_payable",
                accepted=True,
                fast_path=False,
                used_decisions=True,
                needs_clarification=False,
                clarifying_question="",
                winning_probability=Decimal("0.94"),
                runner_up_probability=Decimal("0.04"),
                margin=Decimal("0.90"),
                reason="decisions_accepted",
                ai_cost_inr=Decimal("0.01"),
                cache_hit=False,
                probabilities=(),
            )
            with patch.object(
                live_gw,
                "complete",
                return_value=AIGatewayResponse(
                    text=grounded_text,
                    model="gemini-helium",
                    prompt_tokens=100,
                    output_tokens=20,
                    cost_inr=0.05,
                    latency_s=0.1,
                    offline=False,
                ),
            ):
                reply = answer_founder_question(
                    ws,
                    "What is the TDS on my Rs 40,000 shop rent?",
                    gateway=live_gw,
                    precomputed_route=route,
                )
            grounded_ok = (
                reply.mode == "gemini_grounded"
                and reply.content == grounded_text
            )

        gmail_source = (
            FRONTEND_SRC / "features" / "setup" / "GmailConnectSection.tsx"
        ).read_text(encoding="utf-8")
        wizard_source = (FRONTEND_SRC / "components" / "WelcomeWizard.tsx").read_text(
            encoding="utf-8"
        )
        switcher_source = (
            FRONTEND_SRC / "components" / "CompanySwitcherDialog.tsx"
        ).read_text(encoding="utf-8")
        setup_source = (FRONTEND_SRC / "pages" / "SetupPage.tsx").read_text(
            encoding="utf-8"
        )
        app_source = (FRONTEND_SRC / "App.tsx").read_text(encoding="utf-8")
        router_source = (FRONTEND_SRC / "lib" / "fileRouter.ts").read_text(encoding="utf-8")
        chat_source = (FRONTEND_SRC / "pages" / "AskLemonPage.tsx").read_text(
            encoding="utf-8"
        )
        money_source = (FRONTEND_SRC / "pages" / "MoneyAndTaxPage.tsx").read_text(
            encoding="utf-8"
        )
        gmail_ok = (
            "BODY.PEEK[]" not in gmail_source
            and ".env" not in gmail_source
            and "secrets set COMPOSIO_API_KEY" in " ".join(GMAIL_SETUP_STEPS)
            and "never deletes or marks" in gmail_source
        )
        gstin_copy_ok = all(
            "Verified GST number" not in src and "Valid GSTIN" not in src
            for src in (wizard_source, switcher_source, setup_source)
        ) and all(
            "GSTIN format looks right" in src
            for src in (wizard_source, switcher_source, setup_source)
        )
        history_ok = (
            "pushState" in app_source
            and "popstate" in app_source
            and "window.history" in app_source
        )
        upload_scroll_ok = (
            "scrollIntoView" in chat_source
            and "behavior: 'smooth'" in chat_source
            and "File checked" not in chat_source
            and "File checked" not in wizard_source
            and "describeUpload(outcome)" in app_source
            and "describeUpload(outcome)" in wizard_source
            and "Could not read file" in router_source
            and "Bill needs attention" in router_source
        )
        layout_ok = (
            "max: 3" in money_source
            and 'align="stretch"' in money_source
            and money_source.count('height="100%"') >= 3
            and 'hAlign="center"' in setup_source
            and "maxWidth={720}" in setup_source
        )

        static_dir = ROOT / "src" / "api" / "static"
        js_files = sorted((static_dir / "assets").glob("*.js"))
        bundle = "\n".join(
            path.read_text(encoding="utf-8", errors="replace") for path in js_files
        )
        bundle_ok = bool(js_files) and (
            "BODY.PEEK[]" not in bundle
            and ".env file" not in bundle
            and "Verified GST number" not in bundle
            and "GSTIN format looks right" in bundle
            and "popstate" in bundle
            and "scrollIntoView" in bundle
        )

        passed = (
            grounded_ok
            and gmail_ok
            and gstin_copy_ok
            and history_ok
            and upload_scroll_ok
            and layout_ok
            and bundle_ok
        )
        metrics = {
            "helium_grounded_question_amount": grounded_ok,
            "gmail_panel_plain_copy": gmail_ok,
            "honest_gstin_wording": gstin_copy_ok,
            "history_back_forward": history_ok,
            "upload_error_tone_and_scroll": upload_scroll_ok,
            "summary_cards_and_setup_alignment": layout_ok,
            "built_bundle_copy": bundle_ok,
        }
    except Exception as exc:
        return _outcome(
            scenario_id,
            title,
            False,
            f"{type(exc).__name__}: {exc}",
            {"error": f"{type(exc).__name__}: {exc}"},
        )
    return _outcome(
        scenario_id,
        title,
        passed,
        (
            "Mocked live Helium reply quoting the founder's Rs 40,000 question was returned "
            "verbatim as gemini_grounded; Gmail/GSTIN copy, upload error tone, auto-scroll, "
            "summary grid, Setup centring, history navigation and rebuilt static bundle all verified."
            if passed
            else "One or more W2 Helium grounding/frontend UI assertions failed."
        ),
        metrics,
    )


SCENARIOS = [
    ("F13", _scenario_w2_grounded_chat_and_routing),
    ("F13", _scenario_w2_helium_grounding_and_frontend_ui),
]
