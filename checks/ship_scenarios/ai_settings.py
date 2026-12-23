"""Ship-readiness acceptance scenarios for AI switch, consent, pricing, retries & budget.

Every scenario uses isolated temporary config/data folders and ``httpx.MockTransport``
for all Gemini traffic (zero real network calls).
"""

from __future__ import annotations

import os
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx

from checks.scenario_types import ScenarioOutcome
from src import secrets as secret_store
from src.ai import guard
from src.ai.gateway import AIGateway, compute_cost_inr, resolve_model_pricing

KEY = "dummy-ship-scenario-key"
BUDGET_LINE = (
    "AI reading is paused: this month's AI budget of Rs 1,000 is used up. "
    "Raise it in Setup, or check this bill yourself."
)

_BLANK_ENV = (
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "AI_MODEL_CHAT",
    "AI_MODEL_DECISIONS",
    "AI_THINKING_LEVEL",
    "LEMON_OFFLINE_MODE",
    "LEMON_AI_ENABLED",
    "LEMON_AI_CONSENT_VERSION",
    "LEMON_AI_CONSENT_AT",
    "LEMON_AI_MONTHLY_BUDGET_INR",
    "LEMON_DECISIONS_BUDGET_INR",
    "LEMON_DECISIONS_LEDGER",
    "LEMON_DECISIONS_CACHE_DIR",
    "LEMON_DECISIONS_RETRY_SLEEP_S",
    "USD_TO_INR_RATE",
    "AI_FALLBACK_BASE_URL",
    "AI_FALLBACK_API_KEY",
    "AI_FALLBACK_MODEL",
    "LEMON_DB_PATH",
)


@contextmanager
def _isolated_ai_env() -> Iterator[Path]:
    with tempfile.TemporaryDirectory() as tmp_name:
        tmp = Path(tmp_name)
        env = {name: "" for name in _BLANK_ENV}
        env["LEMON_DATA_DIR"] = str(tmp / "data")
        env["LEMON_CONFIG_PATH"] = str(tmp / "config.json")
        env["LEMON_DB_PATH"] = str(tmp / "books.db")
        env_patch = patch.dict(os.environ, env)
        keyring_patch = patch("src.secrets.is_keyring_available", return_value=False)
        cwd = os.getcwd()
        env_patch.start()
        keyring_patch.start()
        os.chdir(tmp)
        try:
            yield tmp
        finally:
            os.chdir(cwd)
            keyring_patch.stop()
            env_patch.stop()


def _answer(
    text: str = "ok",
    *,
    finish: str = "STOP",
    prompt: int = 10,
    output: int = 5,
    thoughts: int = 0,
) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "candidates": [
                {
                    "content": {"parts": [{"text": text}]},
                    "finishReason": finish,
                }
            ],
            "usageMetadata": {
                "promptTokenCount": prompt,
                "candidatesTokenCount": output,
                "thoughtsTokenCount": thoughts,
            },
        },
    )


def _transport(
    *responses: Any,
) -> tuple[httpx.MockTransport, list[httpx.Request]]:
    queue = list(responses)
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        item = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(item, Exception):
            raise item
        return httpx.Response(
            item.status_code, headers=item.headers, content=item.content
        )

    return httpx.MockTransport(handler), requests


def _turn_on() -> None:
    secret_store.set_secret("GEMINI_API_KEY", KEY)
    secret_store.update_ai_settings(consent=True, enabled=True)


def _gateway(
    transport: httpx.BaseTransport, sleeps: list[float] | None = None
) -> AIGateway:
    sink = sleeps if sleeps is not None else []
    return AIGateway(
        http_transport=transport,
        sleep_fn=sink.append,
        jitter_fn=lambda: Decimal("0"),
    )


def _outcome(
    *,
    feature_id: str,
    scenario_id: str,
    title: str,
    passed: bool,
    metrics: dict[str, Any],
    detail: str,
    alerts: tuple[str, ...] = (),
) -> ScenarioOutcome:
    return ScenarioOutcome(
        feature_id=feature_id,
        scenario_id=scenario_id,
        title=title,
        passed=passed,
        safe_end_state="auto_verified" if passed else "hard_integrity_block",
        books_balanced=True,
        metrics=metrics,
        alerts=alerts,
        detail=detail if passed else f"Scenario failed: {detail}",
    )


def _scenario_switch_consent_on() -> ScenarioOutcome:
    try:
        with _isolated_ai_env():
            from fastapi.testclient import TestClient

            from src.api.main import app
            from src.api.security import CSRF_HEADER_NAME, get_csrf_token

            secret_store.set_secret("GEMINI_API_KEY", KEY)
            client = TestClient(app, base_url="http://127.0.0.1:8000")
            headers = {
                "Origin": "http://127.0.0.1:8000",
                CSRF_HEADER_NAME: get_csrf_token(),
            }
            refused = client.post(
                "/api/v1/ai/settings", json={"enabled": True}, headers=headers
            )
            status_off = client.get("/api/v1/ai/status", headers=headers).json()
            off_transport, off_requests = _transport(_answer())
            off_gateway = _gateway(off_transport)
            off_reply = off_gateway.complete("hello")
            off_stayed_off = (
                off_gateway.offline_mode
                and off_requests == []
                and off_reply.offline is True
            )
            allowed = client.post(
                "/api/v1/ai/settings",
                json={"enabled": True, "consent": True},
                headers=headers,
            )
            on_transport, requests = _transport(_answer("live answer"))
            on_gateway = _gateway(on_transport)
            reply = on_gateway.complete("hello")
            passed = (
                refused.status_code == 422
                and "agree" in str(refused.json().get("error", "")).lower()
                and status_off.get("enabled") is False
                and off_stayed_off
                and allowed.status_code == 200
                and allowed.json().get("enabled") is True
                and len(requests) == 1
                and reply.text == "live answer"
            )
            metrics = {
                "refused_status": str(refused.status_code),
                "consent_required": str("agree" in str(refused.json().get("error", "")).lower()),
                "offline_stayed_off": str(off_stayed_off),
                "enabled_after_consent": str(allowed.json().get("enabled")),
                "mock_calls": str(len(requests)),
            }
            return _outcome(
                feature_id="F04",
                scenario_id="AI-SWITCH-CONSENT-ON",
                title="AI stays off without consent and really calls Gemini only after consent + switch on",
                passed=passed,
                metrics=metrics,
                detail=(
                    "Without consent the settings API returned HTTP 422 and the gateway stayed "
                    "offline; with saved key + consent + on, the next gateway call hit the mock "
                    "transport exactly once."
                ),
            )
    except Exception as exc:
        return _outcome(
            feature_id="F04",
            scenario_id="AI-SWITCH-CONSENT-ON",
            title="AI stays off without consent and really calls Gemini only after consent + switch on",
            passed=False,
            metrics={"error": f"{type(exc).__name__}: {exc}"},
            detail=f"{type(exc).__name__}: {exc}",
        )


def _scenario_helium_exact_cost() -> ScenarioOutcome:
    try:
        with _isolated_ai_env():
            _turn_on()
            pricing = resolve_model_pricing("gemini-helium")
            direct_cost = compute_cost_inr(
                "gemini-helium", 10_000, 5_000, Decimal("85.00")
            )
            transport, requests = _transport(
                _answer(prompt=10_000, output=1_000, thoughts=4_000)
            )
            gateway = _gateway(transport)
            reply = gateway.complete("hello")
            rows = guard.read_rows(guard.default_ai_ledger_path())
            direct_exact = Decimal(str(direct_cost)) == Decimal("4.4625")
            rounded = Decimal(str(reply.cost_inr)).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
            passed = (
                pricing == (Decimal("1.50"), Decimal("7.50"), True)
                and direct_exact
                and len(requests) == 1
                and reply.prompt_tokens == 10_000
                and reply.output_tokens == 5_000
                and Decimal(str(reply.cost_inr)) == Decimal("4.4625")
                and rounded == Decimal("4.46")
                and len(rows) == 1
                and Decimal(str(rows[0].get("cost_inr"))) == Decimal("4.4625")
            )
            metrics = {
                "pricing": str(pricing),
                "direct_cost_inr": str(direct_cost),
                "gateway_cost_inr": str(reply.cost_inr),
                "rounded_inr": str(rounded),
                "ledger_rows": str(len(rows)),
            }
            return _outcome(
                feature_id="F04",
                scenario_id="AI-HELIUM-EXACT-COST",
                title="Gemini Helium 10k input + 5k output tokens at Rs 85/USD costs Rs 4.4625 (Rs 4.46)",
                passed=passed,
                metrics=metrics,
                detail=(
                    "Verified Gemini Helium USD 1.50/7.50 per 1M tokens with thinking tokens "
                    "billed as output: 10,000 input + 5,000 output = USD 0.0525 = Rs 4.4625, "
                    "which rounds to Rs 4.46, logged to the monthly ledger."
                ),
            )
    except Exception as exc:
        return _outcome(
            feature_id="F04",
            scenario_id="AI-HELIUM-EXACT-COST",
            title="Gemini Helium 10k input + 5k output tokens at Rs 85/USD costs Rs 4.4625 (Rs 4.46)",
            passed=False,
            metrics={"error": f"{type(exc).__name__}: {exc}"},
            detail=f"{type(exc).__name__}: {exc}",
        )


def _scenario_retry_503_then_200() -> ScenarioOutcome:
    try:
        with _isolated_ai_env():
            _turn_on()
            sleeps: list[float] = []
            transport, requests = _transport(
                httpx.Response(503, text="busy"), _answer("recovered")
            )
            reply = _gateway(transport, sleeps).complete("hello")
            passed = (
                reply.text == "recovered"
                and len(requests) == 2
                and len(sleeps) == 1
                and Decimal(str(sleeps[0])) == Decimal("1.0")
            )
            metrics = {
                "http_calls": str(len(requests)),
                "injected_sleeps": str(len(sleeps)),
                "first_delay_s": str(sleeps[0]) if sleeps else "",
                "reply": reply.text,
            }
            return _outcome(
                feature_id="F04",
                scenario_id="AI-RETRY-503-THEN-200",
                title="A busy 503 response is retried once and succeeds with injectable sleep",
                passed=passed,
                metrics=metrics,
                detail=(
                    "Mock Gemini returned HTTP 503 once then HTTP 200; the gateway retried "
                    "after one injectable backoff sleep and returned the recovered answer."
                ),
            )
    except Exception as exc:
        return _outcome(
            feature_id="F04",
            scenario_id="AI-RETRY-503-THEN-200",
            title="A busy 503 response is retried once and succeeds with injectable sleep",
            passed=False,
            metrics={"error": f"{type(exc).__name__}: {exc}"},
            detail=f"{type(exc).__name__}: {exc}",
        )


def _scenario_max_tokens_cutoff() -> ScenarioOutcome:
    try:
        with _isolated_ai_env():
            _turn_on()
            transport, _requests = _transport(
                _answer(
                    "half an answer",
                    finish="MAX_TOKENS",
                    prompt=10_000,
                    output=1_000,
                    thoughts=4_000,
                )
            )
            gateway = _gateway(transport)
            raised_reason = ""
            try:
                gateway.complete("write a long answer")
            except guard.AIError as exc:
                raised_reason = exc.reason
            rows = guard.read_rows(guard.default_ai_ledger_path())
            row_cost = Decimal(str(rows[-1].get("cost_inr"))) if rows else Decimal("0")
            passed = (
                raised_reason == guard.CUT_OFF
                and len(rows) == 1
                and rows[0].get("status") == guard.CUT_OFF
                and row_cost.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                == Decimal("4.46")
            )
            metrics = {
                "reason": raised_reason,
                "ledger_status": str(rows[0].get("status")) if rows else "",
                "logged_cost_inr": str(row_cost),
                "ledger_rows": str(len(rows)),
            }
            return _outcome(
                feature_id="F04",
                scenario_id="AI-MAX-TOKENS-CUTOFF",
                title="A MAX_TOKENS partial answer is refused as cut_off and its cost is still logged",
                passed=passed,
                metrics=metrics,
                detail=(
                    "A MAX_TOKENS response raised the typed cut_off error instead of reaching "
                    "the founder, and its Rs 4.46 (exact Rs 4.4625) cost was still recorded."
                ),
            )
    except Exception as exc:
        return _outcome(
            feature_id="F04",
            scenario_id="AI-MAX-TOKENS-CUTOFF",
            title="A MAX_TOKENS partial answer is refused as cut_off and its cost is still logged",
            passed=False,
            metrics={"error": f"{type(exc).__name__}: {exc}"},
            detail=f"{type(exc).__name__}: {exc}",
        )


def _scenario_monthly_budget_ist() -> ScenarioOutcome:
    try:
        with _isolated_ai_env():
            _turn_on()
            now = datetime.now(timezone.utc)
            last_month = (now - timedelta(days=40)).isoformat()
            guard.append_row(
                guard.default_ai_ledger_path(),
                {
                    "ts": last_month,
                    "feature": "chat",
                    "cost_inr": "5000.00",
                    "offline": False,
                },
            )
            transport, requests = _transport(_answer("allowed"), _answer("blocked"))
            gateway = _gateway(transport)
            first = gateway.complete("first call this month")
            guard.append_row(
                guard.default_ai_ledger_path(),
                {
                    "ts": now.isoformat(),
                    "feature": "chat",
                    "cost_inr": "1000.00",
                    "offline": False,
                },
            )
            blocked_reason = ""
            blocked_message = ""
            try:
                gateway.complete("blocked call this month")
            except guard.AIError as exc:
                blocked_reason = exc.reason
                blocked_message = exc.message_for("bill")
            status = guard.ai_status(now)
            passed = (
                first.text == "allowed"
                and len(requests) == 1
                and blocked_reason == guard.BUDGET_REACHED
                and blocked_message == BUDGET_LINE
                and status.get("paused") is True
                and status.get("remaining_inr") == "0.00"
                and status.get("pause_reason") == BUDGET_LINE
            )
            metrics = {
                "last_month_ignored": str(len(requests) == 1 and first.text == "allowed"),
                "blocked_reason": blocked_reason,
                "budget_message": blocked_message,
                "status_paused": str(status.get("paused")),
                "remaining_inr": str(status.get("remaining_inr")),
            }
            return _outcome(
                feature_id="F06",
                scenario_id="AI-MONTHLY-BUDGET-IST",
                title="Last month's AI spend does not count and reaching this month's budget gives the plain message",
                passed=passed,
                metrics=metrics,
                detail=(
                    "Rs 5,000 spent 40 days ago did not count toward this Indian calendar month; "
                    "after this month's Rs 1,000 budget was used, the next call made no network "
                    f"request and returned: {BUDGET_LINE}"
                ),
                alerts=(BUDGET_LINE,),
            )
    except Exception as exc:
        return _outcome(
            feature_id="F06",
            scenario_id="AI-MONTHLY-BUDGET-IST",
            title="Last month's AI spend does not count and reaching this month's budget gives the plain message",
            passed=False,
            metrics={"error": f"{type(exc).__name__}: {exc}"},
            detail=f"{type(exc).__name__}: {exc}",
        )


SCENARIOS = [
    ("F04", _scenario_switch_consent_on),
    ("F04", _scenario_helium_exact_cost),
    ("F04", _scenario_retry_503_then_200),
    ("F04", _scenario_max_tokens_cutoff),
    ("F06", _scenario_monthly_budget_ist),
]
