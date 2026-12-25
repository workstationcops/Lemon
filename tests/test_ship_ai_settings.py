"""Ship readiness: AI can be switched on, uses Hydrogen, has a monthly budget and is honest.

All HTTP traffic is served through ``httpx.MockTransport`` (zero network calls).
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx

from src import secrets as secret_store
from src.ai import guard
from src.ai.decisions import DecisionsClient, build_noul_question, build_text_block
from src.ai.gateway import AIGateway, compute_cost_inr, resolve_model_pricing

KEY = "dummy-test-key-only"
BUDGET_LINE = (
    "AI reading is paused: this month's AI budget of Rs 1,000 is used up. "
    "Raise it in Setup, or check this bill yourself."
)

_BLANK = (
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "LEMON_OFFLINE_MODE",
    "LEMON_AI_ENABLED",
    "LEMON_AI_MONTHLY_BUDGET_INR",
    "AI_MODEL_CHAT",
    "AI_MODEL_DECISIONS",
    "AI_THINKING_LEVEL",
    "AI_FALLBACK_BASE_URL",
    "AI_FALLBACK_API_KEY",
    "AI_FALLBACK_MODEL",
    "USD_TO_INR_RATE",
    "LEMON_DECISIONS_BUDGET_INR",
    "LEMON_DECISIONS_LEDGER",
    "LEMON_DB_PATH",
)


def answer(
    text: str = "ok",
    *,
    finish: str | None = "STOP",
    prompt: int = 10,
    output: int = 5,
    thoughts: int = 0,
) -> httpx.Response:
    candidate: dict[str, Any] = {"content": {"parts": [{"text": text}]}}
    if finish is not None:
        candidate["finishReason"] = finish
    return httpx.Response(
        200,
        json={
            "candidates": [candidate],
            "usageMetadata": {
                "promptTokenCount": prompt,
                "candidatesTokenCount": output,
                "thoughtsTokenCount": thoughts,
            },
        },
    )


class AICase(unittest.TestCase):
    """Isolated config, data folder, .env (cwd) and keyring for every test."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        env = {name: "" for name in _BLANK}
        env["LEMON_DATA_DIR"] = str(self.tmp / "data")
        env["LEMON_CONFIG_PATH"] = str(self.tmp / "config.json")
        patcher = patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        no_ring = patch("src.secrets.is_keyring_available", return_value=False)
        no_ring.start()
        self.addCleanup(no_ring.stop)
        cwd = os.getcwd()
        os.chdir(self.tmp)
        self.addCleanup(os.chdir, cwd)
        self.requests: list[httpx.Request] = []
        self.sleeps: list[float] = []

    def switch_on(self) -> None:
        secret_store.set_secret("GEMINI_API_KEY", KEY)
        secret_store.update_ai_settings(consent=True, enabled=True)

    def transport(self, *responses: Any) -> httpx.MockTransport:
        queue = list(responses)

        def handler(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            item = queue.pop(0) if len(queue) > 1 else queue[0]
            if isinstance(item, Exception):
                raise item
            return httpx.Response(item.status_code, headers=item.headers, content=item.content)

        return httpx.MockTransport(handler)

    def gateway(self, *responses: Any) -> AIGateway:
        return AIGateway(
            http_transport=self.transport(*(responses or (answer(),))),
            sleep_fn=self.sleeps.append,
            jitter_fn=lambda: Decimal("0"),
        )

    def rows(self) -> list[dict[str, Any]]:
        path = guard.default_ai_ledger_path()
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]

    def spend(self, amount: str, *, ts: datetime | None, feature: str = "chat") -> None:
        row: dict[str, Any] = {"feature": feature, "cost_inr": amount, "offline": False}
        if ts is not None:
            row["ts"] = ts.isoformat()
        guard.append_row(guard.default_ai_ledger_path(), row)


class ModelAndPriceTests(AICase):
    def test_default_model_is_hydrogen_with_light_thinking_and_no_temperature(self) -> None:
        self.switch_on()
        gw = self.gateway()
        gw.complete("hello")
        self.assertIn("/models/gemini-4-hydrogen:generateContent", str(self.requests[0].url))
        config = json.loads(self.requests[0].content)["generationConfig"]
        self.assertEqual(config, {"thinkingConfig": {"thinkingLevel": "LOW"}})

    def test_helium_price_counts_thinking_as_output(self) -> None:
        self.assertEqual(
            resolve_model_pricing("gemini-helium"),
            (Decimal("1.50"), Decimal("7.50"), True),
        )
        self.switch_on()
        resp = self.gateway(answer(prompt=10_000, output=1_000, thoughts=4_000)).complete("x")
        self.assertEqual(resp.output_tokens, 5_000)
        self.assertEqual(resp.cost_inr, 4.4625)
        self.assertEqual(Decimal(str(resp.cost_inr)).quantize(Decimal("0.01")), Decimal("4.46"))

    def test_unknown_model_is_price_unknown_and_charged_at_the_highest_price(self) -> None:
        self.assertEqual(
            resolve_model_pricing("some-new-model"),
            (Decimal("4.00"), Decimal("20.00"), False),
        )
        self.assertEqual(compute_cost_inr("some-new-model", 1000, 1000, Decimal("85")), 2.04)
        self.switch_on()
        os.environ["AI_MODEL_CHAT"] = "some-new-model"
        self.gateway(answer(prompt=1000, output=1000)).complete("x")
        row = self.rows()[-1]
        self.assertEqual(row["price"], "unknown")
        self.assertEqual(row["cost_inr"], 2.04)
        self.assertEqual(row["feature"], "chat")
        self.assertIn("ts", row)


class RetryTests(AICase):
    def setUp(self) -> None:
        super().setUp()
        self.switch_on()

    def test_busy_then_ok_retries_once(self) -> None:
        resp = self.gateway(httpx.Response(503), answer("fine")).complete("x")
        self.assertEqual(resp.text, "fine")
        self.assertEqual(len(self.requests), 2)
        self.assertEqual(self.sleeps, [1.0])

    def test_retry_after_is_respected(self) -> None:
        self.gateway(httpx.Response(429, headers={"Retry-After": "7"}), answer()).complete("x")
        self.assertEqual(self.sleeps, [7.0])

    def test_three_tries_then_busy_with_backoff(self) -> None:
        for status in (429, 500, 502, 503, 504):
            with self.subTest(status=status):
                self.requests.clear()
                self.sleeps.clear()
                with self.assertRaises(guard.AIError) as ctx:
                    self.gateway(httpx.Response(status)).complete("x")
                self.assertEqual(ctx.exception.reason, "busy")
                self.assertEqual(len(self.requests), 3)
                self.assertEqual(self.sleeps, [1.0, 2.0])

    def test_network_trouble_is_retried_then_offline(self) -> None:
        for error in (httpx.ConnectError("no route"), httpx.ReadTimeout("slow")):
            with self.subTest(error=type(error).__name__):
                self.requests.clear()
                with self.assertRaises(guard.AIError) as ctx:
                    self.gateway(error).complete("x")
                self.assertEqual(ctx.exception.reason, "offline")
                self.assertEqual(len(self.requests), 3)

    def test_bad_requests_are_not_retried_and_wrong_key_is_plain(self) -> None:
        bad_key = httpx.Response(
            400, json={"error": {"message": "API key not valid. Please pass a valid API key."}}
        )
        cases = (
            (bad_key, "wrong_key"),
            (httpx.Response(401), "wrong_key"),
            (httpx.Response(403), "wrong_key"),
            (httpx.Response(400), "failed"),
            (httpx.Response(404), "failed"),
        )
        for response, reason in cases:
            with self.subTest(status=response.status_code, reason=reason):
                self.requests.clear()
                with self.assertRaises(guard.AIError) as ctx:
                    self.gateway(response).complete("x")
                self.assertEqual(ctx.exception.reason, reason)
                self.assertEqual(len(self.requests), 1)
                self.assertEqual(self.sleeps, [])
                if reason == "wrong_key":
                    self.assertIn("Google did not accept your Gemini key", str(ctx.exception))

    def test_total_time_limit_stops_retrying(self) -> None:
        with patch.object(guard, "RETRY_TOTAL_LIMIT_S", 5.0):
            with self.assertRaises(guard.AIError):
                self.gateway(httpx.Response(429, headers={"Retry-After": "60"})).complete("x")
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(self.sleeps, [])


class CutOffTests(AICase):
    def setUp(self) -> None:
        super().setUp()
        self.switch_on()

    def test_only_a_normal_finish_is_accepted_and_cost_is_still_recorded(self) -> None:
        empty = httpx.Response(200, json={"usageMetadata": {"promptTokenCount": 10_000}})
        blocked = httpx.Response(
            200,
            json={
                "promptFeedback": {"blockReason": "SAFETY"},
                "usageMetadata": {"promptTokenCount": 10_000},
            },
        )
        usage = {"prompt": 10_000, "output": 5_000}
        cases = (
            (answer("half", finish="MAX_TOKENS", **usage), "cut_off"),
            (answer("x", finish="SAFETY", **usage), "blocked"),
            (answer("x", finish="RECITATION", **usage), "blocked"),
            (answer("x", finish=None, **usage), "failed"),
            (answer("", **usage), "failed"),
            (empty, "failed"),
            (blocked, "blocked"),
        )
        for response, reason in cases:
            with self.subTest(reason=reason, body=response.content[:60]):
                before = len(self.rows())
                with self.assertRaises(guard.AIError) as ctx:
                    self.gateway(response).complete("x")
                self.assertEqual(ctx.exception.reason, reason)
                self.assertEqual(len(self.rows()), before + 1)
                self.assertGreater(self.rows()[-1]["cost_inr"], 0)
                self.assertEqual(self.rows()[-1]["status"], reason)


class BudgetTests(AICase):
    def setUp(self) -> None:
        super().setUp()
        self.switch_on()
        self.now = datetime.now(timezone.utc)

    def test_budget_reached_gives_the_plain_message_and_calls_nobody(self) -> None:
        self.spend("999.99", ts=self.now)
        with self.assertRaises(guard.AIError) as ctx:
            self.gateway().complete("x")
        self.assertEqual(ctx.exception.reason, "budget_reached")
        self.assertEqual(ctx.exception.message_for("bill"), BUDGET_LINE)
        self.assertEqual(self.requests, [])

    def test_last_month_and_rows_without_a_time_do_not_count(self) -> None:
        self.spend("5000", ts=self.now - timedelta(days=40))
        self.spend("5000", ts=None)
        self.gateway().complete("x")
        self.assertEqual(len(self.requests), 1)

    def test_month_is_the_indian_calendar_month(self) -> None:
        late_utc = datetime(2026, 11, 30, 19, 0, tzinfo=timezone.utc)
        self.assertEqual(guard.month_key(late_utc), "2026-12")
        self.assertEqual(guard.month_key(late_utc - timedelta(hours=1)), "2026-11")

    def test_decisions_share_the_overall_budget(self) -> None:
        self.spend("1000", ts=self.now)
        client = DecisionsClient(transport=self.transport(httpx.Response(200)))
        result = client.call_decisions(
            input_blocks=[build_text_block("x")],
            questions={"q": build_noul_question("Yes?")},
            feature="BILL_GATEKEEPER",
        )
        self.assertIsNone(result)
        self.assertEqual(client.last_failure.reason, "budget_reached")
        self.assertEqual(client.last_failure.message_for("bill"), BUDGET_LINE)
        self.assertEqual(self.requests, [])

    def test_feature_allowance_is_monthly_and_says_which_limit(self) -> None:
        ok = httpx.Response(
            200,
            json={
                "answers": {"q": {"type": "noul", "noul": "0.9"}},
                "usage": {"total_input_tokens": 1000},
            },
        )
        path = guard.default_decisions_ledger_path()
        old = (self.now - timedelta(days=40)).isoformat()
        guard.append_row(path, {"ts": old, "feature": "F", "inr_cost": "500"})
        client = DecisionsClient(transport=self.transport(ok))
        ask = {
            "input_blocks": [build_text_block("x")],
            "questions": {"q": build_noul_question("Yes?")},
            "feature": "F",
            "no_cache": True,
        }
        self.assertIsNotNone(client.call_decisions(**ask))
        row = json.loads(path.read_text(encoding="utf-8").splitlines()[-1])
        self.assertEqual(row["feature"], "F")
        self.assertIn("ts", row)
        guard.append_row(path, {"ts": self.now.isoformat(), "feature": "F", "inr_cost": "50"})
        self.assertIsNone(client.call_decisions(**ask))
        self.assertIn("Rs 50 allowance", client.last_failure.message_for("bill"))

    def test_concurrent_appends_never_corrupt_the_ledger(self) -> None:
        path = guard.default_ai_ledger_path()

        def write() -> None:
            for index in range(50):
                guard.append_row(path, {"n": index, "pad": "y" * 500})

        threads = [threading.Thread(target=write) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(len(self.rows()), 400)

    def test_calls_in_flight_cannot_overshoot_the_budget_together(self) -> None:
        secret_store.update_ai_settings(monthly_budget_inr="15")
        paths = (guard.default_ai_ledger_path(),)
        with guard.reserve(paths, Decimal("15"), Decimal("10")):
            with self.assertRaises(guard.AIError):
                with guard.reserve(paths, Decimal("15"), Decimal("10")):
                    self.fail("second call must not be allowed")
        with guard.reserve(paths, Decimal("15"), Decimal("10")):
            pass


class SwitchTests(AICase):
    def test_no_key_stays_off_and_saved_gemini_starts_on_natively(self) -> None:
        self.assertTrue(self.gateway().offline_mode)
        self.assertFalse(DecisionsClient().is_enabled())
        secret_store.set_secret("GEMINI_API_KEY", KEY)
        state = secret_store.read_ai_state()
        self.assertTrue(state.enabled)
        self.assertFalse(self.gateway().offline_mode)
        self.assertTrue(DecisionsClient().is_enabled())

    def test_datalab_key_starts_on_independently_of_gemini(self) -> None:
        secret_store.set_secret("DATALAB_API_KEY", "dl-native-key-1234")
        state = secret_store.read_ai_state()
        self.assertFalse(state.enabled)
        self.assertTrue(state.datalab_saved)
        self.assertTrue(state.datalab_enabled)
        status = guard.ai_status()
        self.assertTrue(status["datalab_key_saved"])
        self.assertTrue(status["datalab_enabled"])
        self.assertTrue(status["datalab_key_preview"].endswith("1234"))

        def datalab_handler(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            if request.method == "POST":
                return httpx.Response(200, json={"success": True, "request_id": "req_1234"})
            if request.method == "GET":
                return httpx.Response(
                    200,
                    json={
                        "success": True,
                        "status": "complete",
                        "page_count": 1,
                        "markdown": "Total: 118.00",
                        "extraction_schema_json": json.dumps({"total_amount": 118.00}),
                    },
                )
            return httpx.Response(200, json={"ok": True})

        gw = AIGateway(
            http_transport=httpx.MockTransport(datalab_handler),
            sleep_fn=self.sleeps.append,
            jitter_fn=lambda: Decimal("0"),
        )
        result = gw.read_bill_file(
            b"\x89PNG\r\n\x1a\nphoto", mode="fast", filename="bill.png", mime_type="image/png"
        )
        self.assertIsNotNone(result)
        self.assertEqual(self.requests[0].headers["X-API-Key"], "dl-native-key-1234")

    def test_turning_on_needs_a_key_not_consent(self) -> None:
        with self.assertRaisesRegex(ValueError, "Save your Gemini key first"):
            secret_store.update_ai_settings(enabled=True, consent=True)
        secret_store.set_secret("GEMINI_API_KEY", KEY)
        secret_store.update_ai_settings(enabled=False)
        self.assertFalse(secret_store.read_ai_state().enabled)
        secret_store.update_ai_settings(enabled=True)
        state = secret_store.read_ai_state()
        self.assertTrue(state.enabled)
        self.assertTrue(state.consent_at)
        config = json.loads((self.tmp / "config.json").read_text(encoding="utf-8"))["config"]
        self.assertEqual(config["LEMON_AI_CONSENT_VERSION"], secret_store.AI_CONSENT_VERSION)
        self.assertFalse(self.gateway().offline_mode)

    def test_consent_version_change_never_turns_ai_off(self) -> None:
        secret_store.set_secret("GEMINI_API_KEY", KEY)
        secret_store.set_secret("DATALAB_API_KEY", "dl-consent-key-5678")
        with patch.object(secret_store, "AI_CONSENT_VERSION", "an older list"):
            secret_store.update_ai_settings(enabled=True, consent=True)
            self.assertTrue(secret_store.read_ai_state().enabled)
            self.assertFalse(guard.ai_status()["consent_outdated"])
        state = secret_store.read_ai_state()
        self.assertTrue(state.enabled)
        self.assertTrue(state.datalab_enabled)
        self.assertFalse(state.consent_outdated)
        self.assertFalse(guard.ai_status()["consent_outdated"])
        self.assertFalse(self.gateway().offline_mode)

    def test_env_file_or_environment_turns_ai_on_and_offline_wins(self) -> None:
        secret_store.set_secret("GEMINI_API_KEY", KEY)
        secret_store.set_secret("DATALAB_API_KEY", "dl-env-key-9999")
        (self.tmp / ".env").write_text("LEMON_OFFLINE_MODE=0\n", encoding="utf-8")
        self.assertFalse(self.gateway().offline_mode)
        os.environ["LEMON_OFFLINE_MODE"] = "0"
        self.assertFalse(self.gateway().offline_mode)
        os.environ["LEMON_OFFLINE_MODE"] = "1"
        state = secret_store.read_ai_state()
        self.assertFalse(state.enabled)
        self.assertFalse(state.datalab_enabled)
        self.assertTrue(self.gateway().offline_mode)

    def test_environment_beats_saved_setting_which_beats_env_file(self) -> None:
        (self.tmp / ".env").write_text("LEMON_OFFLINE_MODE=1\n", encoding="utf-8")
        self.switch_on()
        self.assertTrue(secret_store.read_ai_state().enabled)
        os.environ["LEMON_OFFLINE_MODE"] = "1"
        state = secret_store.read_ai_state()
        self.assertFalse(state.enabled)
        self.assertTrue(state.managed_by_environment)
        with self.assertRaisesRegex(ValueError, "start-up"):
            secret_store.update_ai_settings(enabled=True)

    def test_switching_ai_does_not_touch_other_connectors(self) -> None:
        self.switch_on()
        self.assertEqual(secret_store.get_setting("LEMON_OFFLINE_MODE", "1"), "1")

    def test_deleting_gemini_key_turns_off_only_until_readded(self) -> None:
        secret_store.set_secret("GEMINI_API_KEY", KEY)
        secret_store.set_secret("DATALAB_API_KEY", "dl-keep-key-1111")
        self.assertTrue(secret_store.read_ai_state().enabled)
        secret_store.delete_secret("GEMINI_API_KEY")
        state = secret_store.read_ai_state()
        self.assertFalse(state.enabled)
        self.assertTrue(state.datalab_enabled)
        secret_store.set_secret("GEMINI_API_KEY", KEY)
        self.assertTrue(secret_store.read_ai_state().enabled)

    def test_saving_key_clears_manual_off_flag(self) -> None:
        secret_store.set_secret("GEMINI_API_KEY", KEY)
        secret_store.update_ai_settings(enabled=False)
        self.assertFalse(secret_store.read_ai_state().enabled)
        secret_store.set_secret("DATALAB_API_KEY", "dl-reopen-key-2222")
        state = secret_store.read_ai_state()
        self.assertTrue(state.enabled)
        self.assertTrue(state.datalab_enabled)

    def test_retired_filing_keys_can_be_deleted_but_not_set(self) -> None:
        with self.assertRaisesRegex(ValueError, "no longer used"):
            secret_store.set_secret("GSP_API_KEY", "value")
        config = self.tmp / "config.json"
        config.write_text(json.dumps({"secrets": {"GSP_API_KEY": "old-value"}}), encoding="utf-8")
        listed = {entry.key: entry for entry in secret_store.list_secret_statuses()}
        self.assertTrue(listed["GSP_API_KEY"].retired)
        self.assertNotIn("GSP_API_SECRET", listed)
        self.assertTrue(secret_store.delete_secret("GSP_API_KEY"))


class ApiTests(AICase):
    def setUp(self) -> None:
        super().setUp()
        from fastapi.testclient import TestClient

        from src.api.main import app
        from src.api.routers.ai_settings import get_ai_transport
        from src.api.security import CSRF_HEADER_NAME, get_csrf_token

        self.app = app
        self.client = TestClient(app, base_url="http://127.0.0.1:8000")
        self.client.headers["Origin"] = "http://127.0.0.1:8000"
        self.client.headers[CSRF_HEADER_NAME] = get_csrf_token()
        app.dependency_overrides[get_ai_transport] = lambda: self.check_transport
        self.addCleanup(app.dependency_overrides.pop, get_ai_transport, None)
        self.check_transport = self.transport(httpx.Response(200, json={"name": "m"}))

    def test_status_settings_and_secret_delete(self) -> None:
        body = self.client.get("/api/v1/ai/status").json()
        self.assertEqual(
            set(body),
            {
                "key_saved", "key_preview", "enabled", "consent_given", "consent_at",
                "model_label", "monthly_budget_inr", "spent_this_month_inr",
                "remaining_inr", "month_label", "calls_this_month", "paused",
                "pause_reason", "managed_by_environment", "what_is_sent", "consent_outdated",
                "datalab_key_saved", "datalab_key_preview", "datalab_enabled",
            },
        )
        self.assertFalse(body["enabled"])
        self.assertEqual(body["monthly_budget_inr"], "1000.00")
        self.assertIn("Gemini 4 Hydrogen", body["model_label"])

        refused = self.client.post("/api/v1/ai/settings", json={"enabled": True})
        self.assertEqual(refused.status_code, 422)
        self.assertEqual(refused.json()["error"], "Save your Gemini key first, then switch AI on.")

        self.client.post(
            "/api/v1/workspace/secrets", json={"key": "GEMINI_API_KEY", "value": KEY}
        )
        self.assertTrue(self.client.get("/api/v1/ai/status").json()["enabled"])
        turned_off = self.client.post("/api/v1/ai/settings", json={"enabled": False})
        self.assertEqual(turned_off.status_code, 200)
        self.assertFalse(turned_off.json()["enabled"])
        turned_on = self.client.post("/api/v1/ai/settings", json={"enabled": True})
        self.assertEqual(turned_on.status_code, 200)
        self.assertTrue(turned_on.json()["enabled"])

        on = self.client.post(
            "/api/v1/ai/settings",
            json={"enabled": True, "consent": True, "monthly_budget_inr": "250"},
        ).json()
        self.assertTrue(on["enabled"])
        self.assertEqual(on["monthly_budget_inr"], "250.00")
        self.assertNotIn(KEY, json.dumps(on))
        self.assertTrue(on["key_preview"].endswith(KEY[-4:]))

        self.spend("250", ts=datetime.now(timezone.utc))
        paused = self.client.get("/api/v1/ai/status").json()
        self.assertTrue(paused["paused"])
        self.assertIn("budget of Rs 250 is used up", paused["pause_reason"])
        self.assertEqual(paused["remaining_inr"], "0.00")
        self.assertEqual(paused["calls_this_month"], 1)

        self.client.delete("/api/v1/workspace/secrets/GEMINI_API_KEY")
        self.assertFalse(self.client.get("/api/v1/ai/status").json()["enabled"])

    def test_bad_budget_is_a_plain_422(self) -> None:
        for value in ("abc", "-1", "NaN", "99999999", True):
            with self.subTest(value=value):
                resp = self.client.post(
                    "/api/v1/ai/settings", json={"monthly_budget_inr": value}
                )
                self.assertEqual(resp.status_code, 422)
                self.assertIn("rupees", resp.json()["error"])

    def test_check_key_makes_one_free_call(self) -> None:
        none = self.client.post("/api/v1/ai/check-key").json()
        self.assertEqual(none["reason"], "no_key")
        secret_store.set_secret("GEMINI_API_KEY", KEY)
        good = self.client.post("/api/v1/ai/check-key").json()
        self.assertTrue(good["ok"])
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(self.requests[0].method, "GET")
        self.assertTrue(str(self.requests[0].url).endswith("/v1beta/models/gemini-4-hydrogen"))
        self.check_transport = self.transport(httpx.Response(403))
        bad = self.client.post("/api/v1/ai/check-key").json()
        self.assertFalse(bad["ok"])
        self.assertEqual(bad["reason"], "wrong_key")

    def test_datalab_key_is_tried_first_and_kept_only_when_accepted(self) -> None:
        def save(value: str) -> dict[str, Any]:
            return self.client.post("/api/v1/ai/datalab-key", json={"value": value}).json()

        def is_saved() -> bool:
            return self.client.get("/api/v1/ai/status").json()["datalab_key_saved"]

        for answer, reason in ((httpx.Response(401), "wrong_key"), (httpx.Response(404), "failed")):
            with self.subTest(reason=reason):
                self.check_transport = self.transport(answer)
                body = save("dl-key-123456")
                self.assertEqual((body["ok"], body["reason"], is_saved()), (False, reason, False))
        self.assertFalse(save("two words")["ok"])

        self.requests.clear()
        self.check_transport = self.transport(httpx.Response(200, json={"status": "ok"}))
        good = save("  dl-key-123456 ")
        self.assertTrue(good["ok"] and is_saved())
        self.assertNotIn("dl-key-123456", json.dumps(good))
        self.assertEqual(
            [(r.method, str(r.url), r.headers["X-API-Key"]) for r in self.requests],
            [("GET", "https://www.datalab.to/api/v1/user_health", "dl-key-123456")],
        )
        sent = " ".join(self.client.get("/api/v1/ai/status").json()["what_is_sent"])
        self.assertIn("go to Datalab", sent)
        self.assertIn("first words and file names of emails", sent)


class CliTests(AICase):
    def run_cli(self, *argv: str, typed: str = "") -> tuple[int, str]:
        from src.cli import main

        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            with patch("builtins.input", lambda *_a: typed), patch("sys.stdin", io.StringIO(KEY)):
                code = main(list(argv))
        return code, out.getvalue()

    def test_save_key_then_switch_on_off_and_budget(self) -> None:
        code, text = self.run_cli("secrets", "set", "GEMINI_API_KEY", "--value-stdin")
        self.assertEqual(code, 0)
        self.assertIn("Gemini AI is on", text)
        self.assertTrue(secret_store.read_ai_state().enabled)

        code, text = self.run_cli("ai", "off")
        self.assertEqual(code, 0)
        self.assertFalse(secret_store.read_ai_state().enabled)

        code, text = self.run_cli("ai", "on")
        self.assertEqual(code, 0)
        self.assertTrue(secret_store.read_ai_state().enabled)

        self.assertEqual(self.run_cli("ai", "budget", "500")[0], 0)
        code, text = self.run_cli("ai", "status")
        self.assertIn("AI is on", text)
        self.assertIn("Datalab key:", text)
        self.assertIn("Rs 500", text)

        self.assertEqual(self.run_cli("ai", "off")[0], 0)
        self.assertFalse(secret_store.read_ai_state().enabled)
        self.assertEqual(self.run_cli("ai", "on", "--yes")[0], 0)
        self.assertTrue(secret_store.read_ai_state().enabled)
        self.assertEqual(self.run_cli("ai", "budget", "lots")[0], 2)

    def test_on_without_a_key_explains_what_to_do(self) -> None:
        code, text = self.run_cli("ai", "on", "--yes")
        self.assertEqual(code, 2)
        self.assertIn("lemon secrets set GEMINI_API_KEY", text)

    def test_the_windows_app_names_its_own_command(self) -> None:
        with patch("src.paths.is_frozen", return_value=True):
            _code, text = self.run_cli("ai", "on", "--yes")
        self.assertIn("lemon-cli.exe secrets set GEMINI_API_KEY", text)


class FounderMessageTests(AICase):
    """A used-up budget is said out loud on bills, the helper and chat."""

    def setUp(self) -> None:
        super().setUp()
        self.switch_on()
        self.spend("1000", ts=datetime.now(timezone.utc))

    def test_bill_photo_says_reading_is_paused(self) -> None:
        from src.ai.bill_extractor import extract_and_screen_purchase_bill
        from src.engine.purchase_bills import verify_and_book_purchase_bill

        draft, decision = extract_and_screen_purchase_bill(
            file_bytes=b"\x89PNG\r\n\x1a\nphoto",
            mime_type="image/png",
            filename="bill.png",
            gateway=self.gateway(),
        )
        self.assertEqual(self.requests, [])
        self.assertEqual(draft.ai_note, BUDGET_LINE)
        self.assertEqual(draft.raw_excerpt, BUDGET_LINE)
        self.assertEqual(decision.skip_reason, BUDGET_LINE)
        result = verify_and_book_purchase_bill(draft)
        self.assertTrue(result.plain_english_summary.startswith(BUDGET_LINE))
        self.assertNotEqual(result.safe_end_state.value, "auto_verified")

    def test_browser_helper_says_budget_not_captcha(self) -> None:
        from src.ai.intent_decisions import check_browser_safety

        verdict = check_browser_safety(question="what do I do on this page?")
        self.assertTrue(verdict.blocked)
        self.assertIn("budget of Rs 1,000 is used up", verdict.plain_english_message)
        self.assertNotIn("CAPTCHA", verdict.plain_english_message)

    def test_chat_says_help_is_paused(self) -> None:
        from src.ai.founder_chat import answer_founder_question
        from src.db.store import WorkspaceStore

        state = WorkspaceStore(self.tmp / "books.db").get_workspace_state()
        reply = answer_founder_question(state, "what should I do today?", gateway=self.gateway())
        self.assertIn("budget of Rs 1,000 is used up", reply.content)


if __name__ == "__main__":
    unittest.main()
