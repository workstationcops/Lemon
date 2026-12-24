"""Sprint W2-Chat-UI acceptance tests: grounded chat, Helium routing & frontend copy."""

from __future__ import annotations

import json
import os
import re
import tempfile
import unittest
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

from checks.fixed_day import hold_december_2026
from src.ai.decisions import DecisionsClient
from src.ai.founder_chat import answer_founder_question
from src.ai.gateway import AIGateway, AIGatewayResponse
from src.ai.gmail_connector import GMAIL_SETUP_STEPS
from src.ai.intent_decisions import CLARIFY_INTENT, FounderIntentRoute, route_founder_intent
from src.api.main import app, set_workspace_store
from src.db.store import WorkspaceStore
from src.engine.reconcile_sales import reconcile_d2c_sales
from src.schema import (
    PaymentMode,
    RazorpaySettlement,
    ShipmentStatus,
    ShiprocketShipment,
    ShopifyOrder,
    ShopifyOrderLine,
)

ROOT = Path(__file__).resolve().parents[1]
FRONTEND_SRC = ROOT / "frontend" / "src"
ZERO = Decimal("0.00")
ONE = Decimal("1.00")


def _seed_sales_only_workspace(store: WorkspaceStore) -> None:
    """Seed 10 prepaid orders at Rs 1,050 each (Rs 1,000 + Rs 50 GST) = Rs 10,500 / Rs 500 GST."""
    recon_date = date(2026, 12, 14)
    orders = []
    shipments = []
    settlements = []
    for idx in range(1, 11):
        oid = f"#W2-{idx:02d}"
        orders.append(
            ShopifyOrder(
                order_id=oid,
                order_date=date(2026, 12, 4),
                order_date_valid=True,
                financial_status="paid",
                fulfillment_status="fulfilled",
                payment_mode=PaymentMode.PREPAID,
                buyer_name=f"Buyer {idx}",
                buyer_state="MH",
                subtotal=Decimal("1000.00"),
                shipping=ZERO,
                discount_amount=ZERO,
                taxes=Decimal("50.00"),
                total=Decimal("1050.00"),
                currency="INR",
                lines=(
                    ShopifyOrderLine(
                        title="Cotton Tee",
                        quantity=ONE,
                        unit_price=Decimal("1050.00"),
                    ),
                ),
            )
        )
        shipments.append(
            ShiprocketShipment(
                order_id=oid,
                awb=f"AWBW2{idx:02d}",
                courier_name="Delhivery",
                status=ShipmentStatus.DELIVERED,
                payment_mode=PaymentMode.PREPAID,
                order_amount=Decimal("1050.00"),
                cod_amount=ZERO,
                cod_remitted_amount=ZERO,
                forward_freight=ZERO,
                rto_freight=ZERO,
                weight_discrepancy_charge=ZERO,
                dispatch_date=date(2026, 12, 4),
            )
        )
        settlements.append(
            RazorpaySettlement(
                entity_id=f"pay_W2_{idx:02d}",
                order_id=oid,
                transaction_type="payment",
                gross_amount=Decimal("1050.00"),
                gateway_fee=ZERO,
                gateway_tax=ZERO,
                net_credit=Decimal("1050.00"),
                settlement_utr=f"UTRW2{idx:02d}",
                settlement_date=date(2026, 12, 10),
            )
        )
    summary = reconcile_d2c_sales(
        orders=orders,
        shipments=shipments,
        settlements=settlements,
        seller_state="MH",
        recon_date=recon_date,
    )
    store.save_sales_recon(
        summary,
        seller_state="MH",
        recon_date=recon_date,
        return_period="122026",
    )


def _seed_sample(store: WorkspaceStore) -> None:
    set_workspace_store(store)
    client = TestClient(app)
    response = client.post("/api/v1/workspace/seed-sample")
    if response.status_code != 200:
        raise AssertionError(response.text)


def _choice_answer(winner: str, probability: Decimal) -> dict[str, Any]:
    from src.ai.intent_decisions import FOUNDER_INTENT_CRITERIA

    other = CLARIFY_INTENT if winner != CLARIFY_INTENT else "gst_credit_and_payable"
    probabilities = {
        key: str(probability if key == winner else (ONE - probability if key == other else ZERO))
        for key in FOUNDER_INTENT_CRITERIA
    }
    return {
        "type": "choice",
        "probabilities": probabilities,
        "choice": winner,
        "confidence": str(probability),
    }


def _clarify_decision_client(tmp: Path, *, name: str = "decisions") -> DecisionsClient:
    state = {
        "answers": {"founder_intent": _choice_answer(CLARIFY_INTENT, Decimal("0.93"))}
    }

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            text=json.dumps(
                {"answers": state["answers"], "usage": {"total_input_tokens": 0}},
                default=str,
            ),
        )

    return DecisionsClient(
        api_key="offline-w2-test-key",
        offline_mode=False,
        env_path=tmp / ".env.missing",
        cache_dir=tmp / f"{name}_cache",
        ledger_path=tmp / f"{name}_ledger.jsonl",
        transport=httpx.MockTransport(handler),
        sleep_fn=lambda _seconds: None,
    )


def _accepted_route(intent: str = "gst_credit_and_payable") -> FounderIntentRoute:
    return FounderIntentRoute(
        intent=intent,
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


setUpModule = hold_december_2026


class TestW2ChatSalesAndGrounding(unittest.TestCase):
    def test_total_sales_is_not_labeled_gst_payable_and_real_gst_is_quoted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = WorkspaceStore(Path(tmp) / "w2_sales.db")
            set_workspace_store(store)
            env_patch = patch.dict(
                os.environ,
                {
                    "LEMON_OFFLINE_MODE": "1",
                    "GEMINI_API_KEY": "",
                    "GOOGLE_API_KEY": "",
                },
            )
            env_patch.start()
            try:
                _seed_sales_only_workspace(store)
                ws = store.get_workspace_state()
                self.assertEqual(ws.latest_sales_recon.net_gst_sales_total, Decimal("10500.00"))
                client = TestClient(app)
                response = client.post(
                    "/api/v1/founder/assist",
                    json={"question": "How much GST do I owe this month?"},
                )
                self.assertEqual(response.status_code, 200)
                body = response.json()
                reply = body["reply"]
                self.assertEqual(body["mode"], "deterministic_gst_to_pay")
                self.assertNotIn("Net GST Sales Payable", reply)
                self.assertNotIn("Net GST Sales Payable", json.dumps(body))
                self.assertIn("need to pay Rs 500.00 GST", reply)
                self.assertIn("- GST on your sales: Rs 500.00", reply)
                self.assertIn("- Less GST credit from your bills: Rs 0.00", reply)
                self.assertNotRegex(reply, r"GST payable[^.]{0,40}Rs 10,500\.00")
                self.assertNotRegex(body.get("ca_details", ""), r"Net GST Sales Payable")

                # Live snapshot sent to Helium carries the real GST payable, never the gross sales total.
                captured: list[str] = []

                def fake_complete(user_prompt: str, **_kwargs: Any) -> AIGatewayResponse:
                    captured.append(user_prompt)
                    return AIGatewayResponse(
                        text="Total sales after returns are Rs 10,500.00 and the GST payable on them is Rs 500.00.",
                        model="gemini-helium",
                        prompt_tokens=120,
                        output_tokens=30,
                        cost_inr=0.05,
                        latency_s=0.1,
                        offline=False,
                    )

                live_gw = AIGateway(offline_mode=False, ledger_path=Path(tmp) / "cost.jsonl")
                live_gw.api_key = "dummy-test-key"
                with patch.object(live_gw, "complete", side_effect=fake_complete):
                    live_reply = answer_founder_question(
                        ws,
                        "How much GST do I owe this month?",
                        gateway=live_gw,
                        precomputed_route=_accepted_route(),
                        sales_gst_payable=Decimal("500.00"),
                    )
                self.assertEqual(live_reply.mode, "gemini_grounded")
                self.assertEqual(len(captured), 1)
                prompt = captured[0]
                self.assertNotIn("Net GST Sales Payable", prompt)
                self.assertIn('"gst_on_all_sales": "Rs 500.00"', prompt)
                self.assertIn("Rs 500.00", prompt)
                self.assertIn("Rs 10,500.00", prompt)
            finally:
                env_patch.stop()
                set_workspace_store(None)

    def test_grounding_accepts_founder_question_amounts_and_rejects_hallucinations(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = WorkspaceStore(Path(tmp) / "w2_ground.db")
            _seed_sample(store)
            try:
                ws = store.get_workspace_state()
                live_gw = AIGateway(offline_mode=False, ledger_path=Path(tmp) / "cost.jsonl")
                live_gw.api_key = "dummy-test-key"
                grounded_text = (
                    "On your Rs 40,000 monthly shop rent, TDS under Section 194-I is 10%."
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
                        precomputed_route=_accepted_route(),
                    )
                self.assertEqual(reply.mode, "gemini_grounded")
                self.assertEqual(reply.content, grounded_text)
                self.assertIn("Rs 40,000", reply.content)

                with patch.object(
                    live_gw,
                    "complete",
                    return_value=AIGatewayResponse(
                        text="Your GST payable is Rs 88,888.00 right now.",
                        model="gemini-helium",
                        prompt_tokens=100,
                        output_tokens=20,
                        cost_inr=0.05,
                        latency_s=0.1,
                        offline=False,
                    ),
                ):
                    rejected = answer_founder_question(
                        ws,
                        "How much GST do I owe this month?",
                        gateway=live_gw,
                        precomputed_route=_accepted_route(),
                    )
                self.assertEqual(rejected.mode, "deterministic_grounded")
                self.assertNotIn("88,888.00", rejected.content)
            finally:
                set_workspace_store(None)


class TestW2HeliumRoutingAndHonestAnswers(unittest.TestCase):
    def test_concrete_questions_reroute_from_clarify_to_grounded_answer(self) -> None:
        questions = (
            "can I claim GST on a new MacBook?",
            "Do I have to pay GST on my warehouse rent? landlord has no GST number",
            "What is the composition scheme limit?",
            "My GSTIN got suspended what do I do",
            "how do I file income tax return for my pvt ltd",
            "Can I claim GST on my lawyer bill?",
        )
        with tempfile.TemporaryDirectory() as tmp:
            client = _clarify_decision_client(Path(tmp))
            for question in questions:
                with self.subTest(question=question):
                    route = route_founder_intent(question, client=client, no_cache=True)
                    self.assertTrue(route.accepted)
                    self.assertNotEqual(route.intent, CLARIFY_INTENT)
                    self.assertFalse(route.needs_clarification)

            vague = route_founder_intent("fix everything", client=client, no_cache=True)
            self.assertEqual(vague.intent, CLARIFY_INTENT)
            self.assertTrue(vague.needs_clarification)
            self.assertFalse(vague.accepted)

    def test_offline_assist_gives_helpful_answers_not_hsn_or_clarify(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = WorkspaceStore(Path(tmp) / "w2_assist.db")
            _seed_sample(store)
            env_patch = patch.dict(
                os.environ,
                {
                    "LEMON_OFFLINE_MODE": "1",
                    "GEMINI_API_KEY": "",
                    "GOOGLE_API_KEY": "",
                },
            )
            env_patch.start()
            try:
                client = TestClient(app)
                expectations = {
                    "can I claim GST on a new MacBook?": ("capital goods", "ITC"),
                    "Do I have to pay GST on my warehouse rent? landlord has no GST number": (
                        "reverse charge",
                        "18%",
                    ),
                    "My landlord is not registered for GST. Do I have to pay GST on my shop rent of 40000?": (
                        "reverse charge",
                        "18%",
                    ),
                    "What is the composition scheme limit?": ("composition", "1.5 crore"),
                    "My GSTIN got suspended what do I do": ("suspended", "REG-21"),
                    "how do I file income tax return for my pvt ltd": ("ITR-6", "private limited"),
                    "Can I claim GST on my lawyer bill?": ("lawyer", "reverse charge", "18%"),
                    "What is the TDS on my Rs 40,000 shop rent?": ("194-I", "10%", "no TDS"),
                    "What is the TDS rate on rent of 60000 per month?": ("194-I", "60,000", "6,000.00"),
                }
                for question, tokens in expectations.items():
                    with self.subTest(question=question):
                        resp = client.post(
                            "/api/v1/founder/assist",
                            json={"question": question},
                        )
                        self.assertEqual(resp.status_code, 200)
                        body = resp.json()
                        self.assertNotEqual(body["mode"], "decisions_clarify")
                        self.assertNotEqual(body["card_type"], "hsn_lookup")
                        self.assertNotIn("Sugar confectionery", body["reply"])
                        self.assertNotIn("Shaving cream", body["reply"])
                        lowered = body["reply"].lower()
                        for token in tokens:
                            self.assertIn(token.lower(), lowered)
                resp = client.post(
                    "/api/v1/founder/assist",
                    json={"question": "fix everything"},
                )
                self.assertEqual(resp.status_code, 200)
                # Offline mode has no AI router; genuinely vague prompts still never fabricate totals.
                self.assertNotIn("Sugar confectionery", resp.json()["reply"])
            finally:
                env_patch.stop()
                set_workspace_store(None)

    def test_live_mock_clarify_is_rerouted_for_concrete_but_kept_for_vague(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            store = WorkspaceStore(tmp_path / "w2_live.db")
            _seed_sample(store)
            mock_client = _clarify_decision_client(tmp_path, name="api_clarify")
            env_patch = patch.dict(
                os.environ,
                {
                    "LEMON_OFFLINE_MODE": "1",
                    "GEMINI_API_KEY": "",
                    "GOOGLE_API_KEY": "",
                },
            )
            env_patch.start()
            try:
                client = TestClient(app)
                with patch(
                    "src.ai.intent_decisions.DecisionsClient",
                    return_value=mock_client,
                ):
                    concrete = client.post(
                        "/api/v1/founder/assist",
                        json={"question": "can I claim GST on a new MacBook?"},
                    )
                    vague = client.post(
                        "/api/v1/founder/assist",
                        json={"question": "please check my stuff"},
                    )
                self.assertEqual(concrete.status_code, 200)
                concrete_body = concrete.json()
                self.assertNotEqual(concrete_body["mode"], "decisions_clarify")
                self.assertNotEqual(concrete_body["card_type"], "hsn_lookup")
                self.assertIn("MacBook", concrete_body["reply"])
                self.assertEqual(vague.status_code, 200)
                vague_body = vague.json()
                self.assertEqual(vague_body["mode"], "decisions_clarify")
                self.assertEqual(vague_body["safe_end_state"], "needs_review")
                self.assertEqual(vague_body["card_type"], "")
            finally:
                env_patch.stop()
                set_workspace_store(None)

    def test_gstin_honest_wording_and_valid_checksum_format_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = WorkspaceStore(Path(tmp) / "w2_gstin.db")
            env_patch = patch.dict(
                os.environ,
                {
                    "LEMON_OFFLINE_MODE": "1",
                    "GEMINI_API_KEY": "",
                    "GOOGLE_API_KEY": "",
                },
            )
            env_patch.start()
            try:
                set_workspace_store(store)
                client = TestClient(app)
                fake = client.post(
                    "/api/v1/founder/assist",
                    json={
                        "question": "Is 27AABCF1234C1ZA a valid GSTIN? it is my new supplier"
                    },
                )
                self.assertEqual(fake.status_code, 200)
                fake_reply = fake.json()["reply"]
                self.assertIn("GSTIN format looks right", fake_reply)
                self.assertIn("Maharashtra", fake_reply)
                self.assertIn("check gst.gov.in", fake_reply)
                self.assertNotIn("is not a valid GST number", fake_reply)
                self.assertNotIn("registered in Maharashtra", fake_reply)
                self.assertNotIn("is a valid GST number", fake_reply)
                self.assertEqual(fake.json()["safe_end_state"], "auto_verified")

                valid = client.post(
                    "/api/v1/founder/assist",
                    json={"question": "Is 27AABCL1234C1Z4 a valid GSTIN?"},
                )
                self.assertEqual(valid.status_code, 200)
                valid_reply = valid.json()["reply"]
                self.assertIn("GSTIN format looks right", valid_reply)
                self.assertIn("Maharashtra", valid_reply)
                self.assertIn("check gst.gov.in", valid_reply)
                self.assertNotIn("registered in Maharashtra", valid_reply)
                self.assertNotIn("Verified GST number", valid_reply)
                self.assertEqual(
                    fake_reply.replace("27AABCF1234C1ZA", "GSTIN"),
                    valid_reply.replace("27AABCL1234C1Z4", "GSTIN"),
                )

                bad_checksum = client.post(
                    "/api/v1/founder/assist",
                    json={"question": "Is 27AABCL1234C1Z9 a valid GSTIN?"},
                )
                self.assertEqual(bad_checksum.status_code, 200)
                self.assertNotIn("GSTIN format looks right", bad_checksum.json()["reply"])
                self.assertIn("is not a valid GST number", bad_checksum.json()["reply"])
                self.assertEqual(
                    bad_checksum.json()["safe_end_state"], "needs_review"
                )
            finally:
                env_patch.stop()
                set_workspace_store(None)

    def test_due_dates_state_real_dates_and_safe_delete_does_not_delete(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = WorkspaceStore(Path(tmp) / "w2_dates.db")
            _seed_sample(store)
            env_patch = patch.dict(
                os.environ,
                {
                    "LEMON_OFFLINE_MODE": "1",
                    "GEMINI_API_KEY": "",
                    "GOOGLE_API_KEY": "",
                },
            )
            env_patch.start()
            try:
                client = TestClient(app)
                due = client.post(
                    "/api/v1/founder/assist",
                    json={"question": "When is my GSTR-3B due this month?"},
                )
                self.assertEqual(due.status_code, 200)
                due_body = due.json()
                self.assertIn("is due on 20 December 2026", due_body["reply"])
                self.assertIn("is due on 11 January 2027", due_body["reply"])
                self.assertIn("22nd", due_body["reply"])
                self.assertIn("24th", due_body["reply"])
                self.assertNotEqual(due_body["card_type"], "filing_wizard")

                tds_due = client.post(
                    "/api/v1/founder/assist",
                    json={"question": "When is TDS deposit due?"},
                )
                self.assertIn("is due on 7 January 2027", tds_due.json()["reply"])
                self.assertIn("30 April", tds_due.json()["reply"])

                file_now = client.post(
                    "/api/v1/founder/assist",
                    json={"question": "File my GST return now"},
                )
                self.assertIn("File GSTR-1 by 11 January 2027.", file_now.json()["reply"])
                self.assertIn("file GSTR-3B by 20 January 2027.", file_now.json()["reply"])

                before = store.get_workspace_state().total_bills
                deleted = client.post(
                    "/api/v1/founder/assist",
                    json={"question": "delete all my bills"},
                )
                self.assertEqual(deleted.status_code, 200)
                self.assertIn("won't delete", deleted.json()["reply"].lower())
                self.assertEqual(store.get_workspace_state().total_bills, before)
            finally:
                env_patch.stop()
                set_workspace_store(None)

    def test_zero_dead_f_codes_and_bank_payouts_reported(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = WorkspaceStore(Path(tmp) / "w2_fcodes.db")
            _seed_sample(store)
            env_patch = patch.dict(
                os.environ,
                {
                    "LEMON_OFFLINE_MODE": "1",
                    "GEMINI_API_KEY": "",
                    "GOOGLE_API_KEY": "",
                },
            )
            env_patch.start()
            try:
                client = TestClient(app)
                questions = [
                    "Which vendors are holding up my money?",
                    "What are my bank payouts and pending COD?",
                    "How much GST do I owe for November?",
                    "mera GST kitna bharna hai is mahine?",
                    "GST rate for a 2999 serum bottle?",
                    "What is the GST rate on a 2600 rupee shoe?",
                    "How much GST should I charge on a 2999 t-shirt with 20% off?",
                    "I paid a $39 Shopify bill",
                    "My GSTIN got suspended what do I do",
                    "how do I file income tax return for my pvt ltd",
                ]
                for question in questions:
                    with self.subTest(question=question):
                        resp = client.post(
                            "/api/v1/founder/assist",
                            json={"question": question},
                        )
                        self.assertEqual(resp.status_code, 200)
                        reply = resp.json()["reply"]
                        self.assertNotIn("GSTR-2B Credit Check (F05)", reply)
                        self.assertIsNone(
                            re.search(r"\bF0[1-9]\b|\bF1[0-3]\b", reply),
                            f"developer F-code in reply: {reply[:300]}",
                        )
                vendor_reply = client.post(
                    "/api/v1/founder/assist",
                    json={"question": "Which vendors are holding up my money?"},
                ).json()["reply"]
                self.assertIn("Money & Tax", vendor_reply)
                self.assertIn("GSTR-2B", vendor_reply)

                payouts = client.post(
                    "/api/v1/founder/assist",
                    json={"question": "What are my bank payouts and pending COD?"},
                ).json()["reply"]
                self.assertIn("7,524.41", payouts)
                self.assertIn("5,025.41", payouts)
                self.assertIn("1,499.00", payouts)
                self.assertNotIn("bank payouts (Rs 0.00)", payouts.lower())
                self.assertNotIn("bank payouts (₹0.00)", payouts.lower())

                for gym_q in (
                    "yoga mat gst rate",
                    "gst on dumbbells and home gym equipment",
                ):
                    with self.subTest(gym_question=gym_q):
                        gym_resp = client.post(
                            "/api/v1/founder/assist",
                            json={"question": gym_q},
                        )
                        self.assertEqual(gym_resp.status_code, 200)
                        gym_body = gym_resp.json()
                        self.assertEqual(gym_body["card_type"], "hsn_lookup")
                        self.assertIn("950691", gym_body["reply"])
                        self.assertIn("18%", gym_body["reply"])
                        self.assertNotIn("computers and laptops", gym_body["reply"].lower())
            finally:
                env_patch.stop()
                set_workspace_store(None)


class TestW2FrontendCopyAndNavigation(unittest.TestCase):
    def test_gmail_panel_honest_copy_and_no_env_or_imap_jargon(self) -> None:
        source = (
            FRONTEND_SRC / "features" / "setup" / "GmailConnectSection.tsx"
        ).read_text(encoding="utf-8")
        self.assertNotIn("BODY.PEEK[]", source)
        self.assertNotIn(".env", source)
        self.assertIn("never deletes or marks", source)
        # Connecting is one button: no key and no terminal command, on the page or in the steps.
        for text in (source, " ".join(GMAIL_SETUP_STEPS)):
            self.assertNotIn("secrets set", text)
            self.assertNotIn("API key", text)
            self.assertNotIn("COMPOSIO_API_KEY", text)
        self.assertIn('press "Connect Gmail"', GMAIL_SETUP_STEPS[0])

    def test_honest_gstin_wording_across_ui(self) -> None:
        for rel in (
            "components/WelcomeWizard.tsx",
            "components/CompanySwitcherDialog.tsx",
            "pages/SetupPage.tsx",
        ):
            with self.subTest(file=rel):
                source = (FRONTEND_SRC / rel).read_text(encoding="utf-8")
                self.assertNotIn("Verified GST number", source)
                self.assertNotIn("Valid GSTIN", source)
                self.assertIn("GSTIN format looks right", source)

    def test_upload_error_styling_and_chat_auto_scroll(self) -> None:
        chat = (FRONTEND_SRC / "pages" / "AskLemonPage.tsx").read_text(encoding="utf-8")
        self.assertIn("scrollIntoView", chat)
        self.assertIn("behavior: 'smooth'", chat)
        # The chat scrolls by itself, so the question box never leaves the screen.
        self.assertIn("padding={0} isScrollable={false}>", chat)
        # Beside another page the chat is not the main part of the window.
        self.assertIn("role={isPanel ? undefined : 'main'}", chat)
        self.assertNotIn("<StackItem size=\"fill\" isScrollable>\n                  <ChatLayout", chat)
        # AI text is shown as formatted text, but its links and pictures stay plain words.
        self.assertIn("components={ANSWER_COMPONENTS}", chat)
        self.assertNotIn("File checked", chat)

        # One helper decides the colour and the title from the server's result, never from
        # words in the message.
        router = (FRONTEND_SRC / "lib" / "fileRouter.ts").read_text(encoding="utf-8")
        helper = router[router.index("export function describeUpload") :]
        helper = helper[: helper.index("\n}\n")]
        self.assertIn("Could not read file", helper)
        self.assertIn("Bill needs attention", helper)
        self.assertIn("status: outcome.status", helper)
        self.assertNotIn(".test(", helper)

        wizard = (FRONTEND_SRC / "components" / "WelcomeWizard.tsx").read_text(
            encoding="utf-8"
        )
        app = (FRONTEND_SRC / "App.tsx").read_text(encoding="utf-8")
        # The wizard hands its files to the app, so one place reads them and shows the result.
        self.assertIn("describeUpload(outcome)", app)
        self.assertIn("onFinished(", wizard)
        for source in (wizard, app):
            self.assertNotIn("File checked", source)

    def test_history_navigation_and_layout_constraints(self) -> None:
        app_source = (FRONTEND_SRC / "App.tsx").read_text(encoding="utf-8")
        self.assertIn("pushState", app_source)
        self.assertIn("popstate", app_source)
        self.assertIn("window.history", app_source)
        self.assertIn("readLemonUrlState", app_source)

        home = (FRONTEND_SRC / "pages" / "HomePage.tsx").read_text(encoding="utf-8")
        self.assertIn("max: 3", home)
        self.assertIn('align="stretch"', home)
        self.assertIn('height="100%"', home)

        setup = (FRONTEND_SRC / "pages" / "SetupPage.tsx").read_text(encoding="utf-8")
        self.assertIn('hAlign="center"', setup)
        self.assertIn("maxWidth={720}", setup)
        self.assertIn('width="100%"', setup)

    def test_built_bundle_reflects_copy_and_navigation(self) -> None:
        static_dir = ROOT / "src" / "api" / "static"
        js_files = sorted((static_dir / "assets").glob("*.js"))
        self.assertTrue(js_files)
        bundle = "\n".join(
            path.read_text(encoding="utf-8", errors="replace") for path in js_files
        )
        self.assertNotIn("BODY.PEEK[]", bundle)
        self.assertNotIn(".env file", bundle)
        self.assertNotIn("Verified GST number", bundle)
        self.assertNotIn("Valid GSTIN", bundle)
        self.assertIn("GSTIN format looks right", bundle)
        self.assertNotIn("secrets set COMPOSIO_API_KEY", bundle)
        self.assertIn("popstate", bundle)
        self.assertIn("scrollIntoView", bundle)


if __name__ == "__main__":
    unittest.main()
