"""Offline tests for per-model pricing, thinking-token billing, and Gemini 4 default.

All HTTP traffic is served through ``httpx.MockTransport`` (zero network calls).
"""

from __future__ import annotations

import inspect
import json
import os
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx

from src.ai import guard
from src.ai.gateway import (
    DEFAULT_CHAT_MODEL,
    DEFAULT_USD_TO_INR_RATE,
    MODEL_PRICING_USD_PER_1M,
    AIGateway,
    _extract_gemini_text,
    _extract_gemini_usage,
    compute_cost_inr,
    get_model_pricing_usd_per_1m,
    resolve_model_pricing,
)

_ENV_BLANKS = {
    "AI_MODEL_CHAT": "",
    "AI_MODEL_DECISIONS": "",
    "AI_THINKING_LEVEL": "",
    "LEMON_OFFLINE_MODE": "",
    "GEMINI_API_KEY": "",
    "USD_TO_INR_RATE": "",
    "AI_FALLBACK_BASE_URL": "",
    "AI_FALLBACK_API_KEY": "",
    "AI_FALLBACK_MODEL": "",
}

_DUMMY_KEY = "dummy-test-key-only"


def _gemini_response(
    parts: list[dict[str, Any]],
    *,
    usage: Any = None,
    finish_reason: str = "STOP",
) -> httpx.Response:
    payload: dict[str, Any] = {
        "candidates": [
            {
                "content": {"parts": parts},
                "finishReason": finish_reason,
            }
        ],
    }
    if usage is not None:
        payload["usageMetadata"] = usage
    return httpx.Response(200, json=payload)


def _make_live_gateway(
    tmp: str,
    transport: httpx.BaseTransport,
    *,
    ledger_name: str = "ai_cost_ledger.jsonl",
    env_path: Path | None = None,
) -> AIGateway:
    gw = AIGateway(
        ledger_path=Path(tmp) / ledger_name,
        offline_mode=False,
        env_path=env_path or (Path(tmp) / ".env.missing"),
        http_transport=transport,
    )
    if not gw.api_key:
        gw.api_key = _DUMMY_KEY
    return gw


class TestGatewayPricing(unittest.TestCase):
    def setUp(self) -> None:
        self._env_patch = patch.dict(os.environ, _ENV_BLANKS, clear=False)
        self._env_patch.start()
        self.addCleanup(self._env_patch.stop)

    def test_clear_model_pricing_catalog_and_resolver(self) -> None:
        expected = {
            "gemini-helium": (Decimal("1.50"), Decimal("7.50")),
            "gemini-2.5-flash-lite": (Decimal("0.10"), Decimal("0.40")),
            "gemini-2.5-flash": (Decimal("0.30"), Decimal("2.50")),
            "gemini-3.5-flash-lite": (Decimal("0.30"), Decimal("2.50")),
            "gemini-3.5-flash": (Decimal("1.50"), Decimal("9.00")),
            "gemini-3.6-flash": (Decimal("1.50"), Decimal("9.00")),
            "gemini-3.8-flash": (Decimal("1.50"), Decimal("7.50")),
            "gemini-3.1-pro": (Decimal("2.00"), Decimal("12.00")),
            "gemini-4-hydrogen": (Decimal("1.50"), Decimal("7.50")),
            "gemini-4-neon": (Decimal("3.00"), Decimal("15.00")),
            "gemini-4-carbon": (Decimal("4.00"), Decimal("20.00")),
            "gemini-decision-1": (Decimal("0.10"), Decimal("0.00")),
            "gemini-decision-2": (Decimal("0.10"), Decimal("0.00")),
        }
        self.assertEqual(MODEL_PRICING_USD_PER_1M, expected)

        for model, (inp, outp) in expected.items():
            with self.subTest(model=model):
                self.assertEqual(resolve_model_pricing(model), (inp, outp, True))
                self.assertEqual(get_model_pricing_usd_per_1m(model), (inp, outp))

        self.assertEqual(
            resolve_model_pricing("gemini-helium"),
            (Decimal("1.50"), Decimal("7.50"), True),
        )

    def test_edge_model_normalization_and_longest_prefix_matching(self) -> None:
        self.assertEqual(
            resolve_model_pricing("models/gemini-4-hydrogen"),
            (Decimal("1.50"), Decimal("7.50"), True),
        )
        self.assertEqual(
            resolve_model_pricing(" GEMINI-4-HYDROGEN-PREVIEW "),
            (Decimal("1.50"), Decimal("7.50"), True),
        )
        # Must resolve to 3.5-flash-lite (0.30 / 2.50), never 3.5-flash (1.50 / 9.00).
        self.assertEqual(
            resolve_model_pricing("gemini-3.5-flash-lite-001"),
            (Decimal("0.30"), Decimal("2.50"), True),
        )
        self.assertEqual(
            resolve_model_pricing("models/gemini-3.5-flash-lite-001"),
            (Decimal("0.30"), Decimal("2.50"), True),
        )
        self.assertEqual(
            resolve_model_pricing("gemini-3.5-flash-001"),
            (Decimal("1.50"), Decimal("9.00"), True),
        )

    def test_edge_unknown_models_fall_back_without_crashing(self) -> None:
        # An unknown model is charged at the most expensive known price, never cheaper.
        max_pricing = (Decimal("4.00"), Decimal("20.00"), False)
        for model in ("command-a-03-2025", "unknown-custom-model", "", "   "):
            with self.subTest(model=model):
                self.assertEqual(resolve_model_pricing(model), max_pricing)
                self.assertEqual(
                    get_model_pricing_usd_per_1m(model),
                    (Decimal("4.00"), Decimal("20.00")),
                )

    def test_clear_exact_decimal_inr_cost_calculation(self) -> None:
        self.assertEqual(
            compute_cost_inr(
                "gemini-4-hydrogen", 1_000_000, 1_000_000, Decimal("85.00")
            ),
            765.0,
        )
        self.assertEqual(
            compute_cost_inr(
                "gemini-3.5-flash-lite", 1_000_000, 1_000_000, Decimal("85.00")
            ),
            238.0,
        )
        self.assertEqual(
            compute_cost_inr("gemini-4-hydrogen", 1000, 500, Decimal("85.00")),
            0.44625,
        )
        # Negative token counts clamp to zero.
        self.assertEqual(
            compute_cost_inr("gemini-4-hydrogen", -100, -50, Decimal("85.00")),
            0.0,
        )
        # Invalid/non-finite/non-positive FX rates fall back to 85.00.
        for bad_rate in (
            Decimal("-10"),
            Decimal("0"),
            Decimal("NaN"),
            Decimal("Infinity"),
            0.0,
            -5.0,
            float("nan"),
            float("inf"),
        ):
            with self.subTest(bad_rate=bad_rate):
                self.assertEqual(
                    compute_cost_inr("gemini-4-hydrogen", 1000, 500, bad_rate),
                    0.44625,
                )

    def test_clear_default_hydrogen_bills_thinking_tokens_and_logs_pricing(self) -> None:
        requests: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return _gemini_response(
                [{"text": "Hello founder"}],
                usage={
                    "promptTokenCount": 1000,
                    "candidatesTokenCount": 200,
                    "thoughtsTokenCount": 300,
                },
            )

        with tempfile.TemporaryDirectory() as tmp:
            ledger = Path(tmp) / "ai_cost_ledger.jsonl"
            gw = AIGateway(
                ledger_path=ledger,
                offline_mode=False,
                env_path=Path(tmp) / ".env.missing",
                http_transport=httpx.MockTransport(handler),
            )
            gw.api_key = _DUMMY_KEY
            self.assertEqual(DEFAULT_CHAT_MODEL, "gemini-4-hydrogen")
            self.assertEqual(gw.model, "gemini-4-hydrogen")

            resp = gw.complete("Hello", json_mode=True)

            self.assertEqual(len(requests), 1)
            self.assertIn(
                "/models/gemini-4-hydrogen:generateContent",
                str(requests[0].url),
            )
            self.assertEqual(
                json.loads(requests[0].content)["generationConfig"]["thinkingConfig"],
                {"thinkingLevel": "LOW"},
            )
            self.assertEqual(resp.model, "gemini-4-hydrogen")
            self.assertEqual(resp.text, "Hello founder")
            self.assertEqual(resp.prompt_tokens, 1000)
            self.assertEqual(resp.output_tokens, 500)
            self.assertEqual(resp.cost_inr, 0.44625)
            self.assertFalse(resp.offline)

            records = [
                json.loads(line)
                for line in ledger.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            self.assertEqual(len(records), 1)
            rec = records[0]
            self.assertEqual(rec["model"], "gemini-4-hydrogen")
            self.assertEqual(rec["prompt_tokens"], 1000)
            self.assertEqual(rec["output_tokens"], 500)
            self.assertEqual(rec["cost_inr"], 0.44625)
            self.assertEqual(rec["input_usd_per_1m"], 1.5)
            self.assertEqual(rec["output_usd_per_1m"], 7.5)
            self.assertIs(rec["pricing_known"], True)
            self.assertFalse(rec["offline"])
            self.assertIn("latency_s", rec)

    def test_clear_multimodal_filters_thought_parts_and_bills_thinking_tokens(self) -> None:
        requests: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return _gemini_response(
                [
                    {"thought": True, "text": "Let me reason silently about the bill..."},
                    {"text": '{"vendor": "Acme"}'},
                ],
                usage={
                    "promptTokenCount": 2000,
                    "candidatesTokenCount": 400,
                    "thoughtsTokenCount": 600,
                },
            )

        with tempfile.TemporaryDirectory() as tmp:
            ledger = Path(tmp) / "multimodal_ledger.jsonl"
            gw = _make_live_gateway(tmp, httpx.MockTransport(handler), ledger_name=ledger.name)
            resp = gw.complete_multimodal(
                "Read this bill",
                inline_bytes=b"\x89PNG\r\n\x1a\nfake-png",
                mime_type="image/png",
                json_mode=True,
            )

            self.assertEqual(len(requests), 1)
            sent = json.loads(requests[0].content.decode("utf-8"))
            parts = sent["contents"][0]["parts"]
            self.assertEqual(parts[0]["inlineData"]["mimeType"], "image/png")
            self.assertEqual(resp.model, "gemini-4-hydrogen")
            self.assertEqual(resp.text, '{"vendor": "Acme"}')
            self.assertNotIn("reason silently", resp.text)
            self.assertEqual(json.loads(resp.text), {"vendor": "Acme"})
            self.assertEqual(resp.prompt_tokens, 2000)
            self.assertEqual(resp.output_tokens, 1000)
            self.assertEqual(resp.cost_inr, 0.8925)

            record = json.loads(
                ledger.read_text(encoding="utf-8").splitlines()[0]
            )
            self.assertEqual(record["model"], "gemini-4-hydrogen")
            self.assertEqual(record["output_tokens"], 1000)
            self.assertEqual(record["cost_inr"], 0.8925)
            self.assertIs(record["pricing_known"], True)

    def test_edge_harness_judge_ignores_thought_trace_and_uses_hydrogen_cost(self) -> None:
        def handler(_request: httpx.Request) -> httpx.Response:
            return _gemini_response(
                [
                    {"thought": True, "text": "Let me analyze the dossier carefully..."},
                    {
                        "text": json.dumps(
                            {
                                "verdict": "PASS",
                                "summary": "Clean",
                                "findings": [],
                            }
                        )
                    },
                ],
                usage={
                    "promptTokenCount": 1000,
                    "candidatesTokenCount": 200,
                    "thoughtsTokenCount": 300,
                },
            )

        dossier = {
            "scenarios": [
                {
                    "scenario_id": "SYNTH-PASS",
                    "passed": True,
                    "safe_end_state": "auto_verified",
                    "books_balanced": True,
                    "alerts": ["All clear"],
                }
            ]
        }
        with tempfile.TemporaryDirectory() as tmp:
            gw = _make_live_gateway(tmp, httpx.MockTransport(handler))
            verdict = gw.review_harness_dossier(dossier)
            self.assertEqual(verdict.verdict, "PASS")
            self.assertEqual(verdict.mode, "live_gemini-4-hydrogen")
            self.assertEqual(verdict.summary, "Clean")
            self.assertEqual(verdict.findings, ())
            self.assertEqual(verdict.cost_inr, 0.44625)

    def test_edge_complete_failover_bills_fallback_model_and_marks_unknown_pricing(self) -> None:
        requests: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            if "generativelanguage.googleapis.com" in str(request.url):
                return httpx.Response(503, json={"error": {"message": "unavailable"}})
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {"content": "Fallback answer"},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {"prompt_tokens": 10000, "completion_tokens": 2000},
                },
            )

        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / ".env"
            env_file.write_text(
                "\n".join(
                    [
                        f"GEMINI_API_KEY={_DUMMY_KEY}",
                        "AI_MODEL_CHAT=gemini-4-hydrogen",
                        "AI_FALLBACK_BASE_URL=https://fallback.invalid/v1",
                        "AI_FALLBACK_API_KEY=dummy-fallback-key",
                        "AI_FALLBACK_MODEL=command-a-03-2025",
                        "LEMON_OFFLINE_MODE=0",
                        "USD_TO_INR_RATE=85.00",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            ledger = Path(tmp) / "failover_ledger.jsonl"
            gw = AIGateway(
                ledger_path=ledger,
                offline_mode=False,
                env_path=env_file,
                http_transport=httpx.MockTransport(handler),
            )
            self.assertEqual(gw.model, "gemini-4-hydrogen")

            resp = gw.complete("Hello fallback")

            # Gemini 503 is retried up to 3 tries, then the typed fallback is called once.
            self.assertEqual(len(requests), 4)
            self.assertEqual(
                str(requests[-1].url),
                "https://fallback.invalid/v1/chat/completions",
            )
            self.assertEqual(
                requests[-1].headers.get("authorization"),
                "Bearer dummy-fallback-key",
            )
            self.assertEqual(resp.model, "command-a-03-2025")
            self.assertEqual(resp.text, "Fallback answer")
            self.assertEqual(resp.prompt_tokens, 10000)
            self.assertEqual(resp.output_tokens, 2000)
            # Unknown fallback model is charged at the most expensive known price.
            self.assertEqual(resp.cost_inr, 6.8)

            record = json.loads(ledger.read_text(encoding="utf-8").splitlines()[0])
            self.assertEqual(record["model"], "command-a-03-2025")
            self.assertEqual(record["cost_inr"], 6.8)
            self.assertEqual(record["input_usd_per_1m"], 4.0)
            self.assertEqual(record["output_usd_per_1m"], 20.0)
            self.assertEqual(record["price"], "unknown")
            self.assertIs(record["pricing_known"], False)

    def test_adversarial_malformed_usage_thought_only_and_invalid_fx(self) -> None:
        # Direct helper resilience checks.
        self.assertEqual(_extract_gemini_usage({"usageMetadata": None}), (0, 0))
        self.assertEqual(_extract_gemini_usage({"usageMetadata": "bad"}), (0, 0))
        self.assertEqual(_extract_gemini_usage({}), (0, 0))
        self.assertEqual(
            _extract_gemini_usage(
                {
                    "usageMetadata": {
                        "promptTokenCount": -50,
                        "candidatesTokenCount": -10,
                        "thoughtsTokenCount": -20,
                    }
                }
            ),
            (0, 0),
        )
        self.assertEqual(
            _extract_gemini_usage(
                {
                    "usageMetadata": {
                        "promptTokenCount": "bad",
                        "candidatesTokenCount": "bad",
                        "thoughtsTokenCount": "bad",
                    }
                }
            ),
            (0, 0),
        )
        self.assertEqual(
            _extract_gemini_usage(
                {
                    "usageMetadata": {
                        "promptTokenCount": 100,
                        "candidatesTokenCount": 20,
                        "thoughtsTokenCount": 30,
                    }
                }
            ),
            (100, 50),
        )
        self.assertEqual(
            _extract_gemini_text(
                {
                    "candidates": [
                        {"content": {"parts": [{"thought": True, "text": "secret"}]}}
                    ]
                }
            ),
            "",
        )
        self.assertEqual(_extract_gemini_text({}), "")
        self.assertEqual(
            _extract_gemini_text(
                {
                    "candidates": [
                        {"content": {"parts": [{"text": None}, {"text": "ok"}]}}
                    ]
                }
            ),
            "ok",
        )

        payloads: list[httpx.Response] = [
            _gemini_response(
                [{"thought": True, "text": "secret thought only"}],
                usage=None,
            ),
            _gemini_response(
                [{"text": "negative usage"}],
                usage={
                    "promptTokenCount": -50,
                    "candidatesTokenCount": -10,
                    "thoughtsTokenCount": -20,
                },
            ),
            _gemini_response(
                [{"text": "string usage"}],
                usage={
                    "promptTokenCount": "bad",
                    "candidatesTokenCount": "bad",
                    "thoughtsTokenCount": "bad",
                },
            ),
        ]

        def handler(_request: httpx.Request) -> httpx.Response:
            return payloads.pop(0)

        with tempfile.TemporaryDirectory() as tmp:
            gw = _make_live_gateway(
                tmp,
                httpx.MockTransport(handler),
                ledger_name="adversarial_ledger.jsonl",
            )
            with self.assertRaises(guard.AIError) as thought_ctx:
                gw.complete("thought only")
            self.assertEqual(thought_ctx.exception.reason, guard.FAILED)
            second = gw.complete("negative usage")
            third = gw.complete("string usage")

            self.assertEqual(second.prompt_tokens, 0)
            self.assertEqual(second.output_tokens, 0)
            self.assertEqual(second.cost_inr, 0.0)
            self.assertEqual(third.prompt_tokens, 0)
            self.assertEqual(third.output_tokens, 0)
            self.assertEqual(third.cost_inr, 0.0)

            records = [
                json.loads(line)
                for line in (Path(tmp) / "adversarial_ledger.jsonl")
                .read_text(encoding="utf-8")
                .splitlines()
                if line.strip()
            ]
            self.assertEqual(len(records), 3)
            self.assertEqual(records[0]["status"], guard.FAILED)
            self.assertTrue(all(r["pricing_known"] is True for r in records))

            # Invalid FX strings never crash __init__ and fall back to 85.00.
            for idx, bad_rate in enumerate(("not-a-number", "-10")):
                env_file = Path(tmp) / f".env.bad_fx_{idx}"
                env_file.write_text(
                    "\n".join(
                        [
                            f"USD_TO_INR_RATE={bad_rate}",
                            "AI_MODEL_CHAT=gemini-4-hydrogen",
                            f"GEMINI_API_KEY={_DUMMY_KEY}",
                            "LEMON_OFFLINE_MODE=0",
                        ]
                    )
                    + "\n",
                    encoding="utf-8",
                )
                fx_gw = AIGateway(
                    ledger_path=Path(tmp) / f"fx_ledger_{idx}.jsonl",
                    offline_mode=False,
                    env_path=env_file,
                    http_transport=httpx.MockTransport(
                        lambda _request: _gemini_response(
                            [{"text": "ok"}],
                            usage={
                                "promptTokenCount": 1000,
                                "candidatesTokenCount": 500,
                            },
                        )
                    ),
                )
                self.assertEqual(fx_gw.usd_to_inr, 85.0)
                self.assertEqual(fx_gw._usd_to_inr_rate, DEFAULT_USD_TO_INR_RATE)
                fx_resp = fx_gw.complete("fx fallback")
                self.assertEqual(fx_resp.cost_inr, 0.44625)

            # .env override switches model and pricing cleanly.
            env_override = Path(tmp) / ".env.override"
            env_override.write_text(
                "\n".join(
                    [
                        f"GEMINI_API_KEY={_DUMMY_KEY}",
                        "LEMON_OFFLINE_MODE=0",
                        "AI_MODEL_CHAT=gemini-3.8-flash",
                        "USD_TO_INR_RATE=85.00",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            override_ledger = Path(tmp) / "override_ledger.jsonl"
            override_gw = AIGateway(
                ledger_path=override_ledger,
                offline_mode=False,
                env_path=env_override,
                http_transport=httpx.MockTransport(
                    lambda _request: _gemini_response(
                        [{"text": "override"}],
                        usage={
                            "promptTokenCount": 1000,
                            "candidatesTokenCount": 200,
                            "thoughtsTokenCount": 300,
                        },
                    )
                ),
            )
            self.assertEqual(override_gw.model, "gemini-3.8-flash")
            override_resp = override_gw.complete("hello")
            self.assertEqual(override_resp.model, "gemini-3.8-flash")
            self.assertEqual(override_resp.output_tokens, 500)
            self.assertEqual(override_resp.cost_inr, 0.44625)
            override_rec = json.loads(
                override_ledger.read_text(encoding="utf-8").splitlines()[0]
            )
            self.assertEqual(override_rec["model"], "gemini-3.8-flash")
            self.assertEqual(override_rec["input_usd_per_1m"], 1.5)
            self.assertEqual(override_rec["output_usd_per_1m"], 7.5)
            self.assertIs(override_rec["pricing_known"], True)

            # A different override proves pricing follows the overridden model.
            env_override_2 = Path(tmp) / ".env.override2"
            env_override_2.write_text(
                "\n".join(
                    [
                        f"GEMINI_API_KEY={_DUMMY_KEY}",
                        "LEMON_OFFLINE_MODE=0",
                        "AI_MODEL_CHAT=gemini-3.5-flash-lite",
                        "USD_TO_INR_RATE=85.00",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            override_gw_2 = AIGateway(
                ledger_path=Path(tmp) / "override_ledger2.jsonl",
                offline_mode=False,
                env_path=env_override_2,
                http_transport=httpx.MockTransport(
                    lambda _request: _gemini_response(
                        [{"text": "cheap"}],
                        usage={
                            "promptTokenCount": 1000,
                            "candidatesTokenCount": 500,
                        },
                    )
                ),
            )
            resp_2 = override_gw_2.complete("hello")
            self.assertEqual(resp_2.model, "gemini-3.5-flash-lite")
            self.assertEqual(resp_2.cost_inr, 0.13175)

    def test_gemini4_default_generation_config_for_complete_and_multimodal(self) -> None:
        requests: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return _gemini_response(
                [{"text": "ok"}],
                usage={"promptTokenCount": 10, "candidatesTokenCount": 5},
            )

        with tempfile.TemporaryDirectory() as tmp:
            gw = _make_live_gateway(tmp, httpx.MockTransport(handler))
            self.assertEqual(gw.model, "gemini-4-hydrogen")
            self.assertEqual(gw.thinking_level, "")

            gw.complete("hello")
            gw.complete_multimodal(
                "read",
                inline_bytes=b"\x89PNG\r\n\x1a\nfake-png",
                mime_type="image/png",
            )

            self.assertEqual(len(requests), 2)
            for req in requests:
                sent = json.loads(req.content.decode("utf-8"))
                gen_cfg = sent["generationConfig"]
                self.assertNotIn("temperature", gen_cfg)
                self.assertEqual(
                    gen_cfg.get("thinkingConfig"), {"thinkingLevel": "LOW"}
                )
            first_sent = json.loads(requests[0].content.decode("utf-8"))
            self.assertNotIn(
                "responseMimeType", first_sent["generationConfig"]
            )
            second_sent = json.loads(requests[1].content.decode("utf-8"))
            self.assertEqual(
                second_sent["generationConfig"].get("responseMimeType"),
                "application/json",
            )

    def test_gemini4_thinking_level_overrides_and_invalid_fallback(self) -> None:
        cases = [
            ("HIGH", {"thinkingLevel": "HIGH"}),
            ("OFF", None),
            ("NONE", None),
            ("MINIMAL", {"thinkingLevel": "LOW"}),
        ]
        captured: list[dict[str, Any]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            captured.append(json.loads(request.content.decode("utf-8")))
            return _gemini_response(
                [{"text": "ok"}],
                usage={"promptTokenCount": 10, "candidatesTokenCount": 5},
            )

        for raw_level, expected_thinking in cases:
            with self.subTest(raw_level=raw_level):
                with tempfile.TemporaryDirectory() as tmp:
                    env_path = Path(tmp) / ".env"
                    env_path.write_text(
                        "\n".join(
                            [
                                f"GEMINI_API_KEY={_DUMMY_KEY}",
                                "LEMON_OFFLINE_MODE=0",
                                "AI_MODEL_CHAT=gemini-4-hydrogen",
                                f"AI_THINKING_LEVEL={raw_level}",
                                "USD_TO_INR_RATE=85.00",
                            ]
                        )
                        + "\n",
                        encoding="utf-8",
                    )
                    gw = AIGateway(
                        ledger_path=Path(tmp) / "ledger.jsonl",
                        offline_mode=False,
                        env_path=env_path,
                        http_transport=httpx.MockTransport(handler),
                    )
                    self.assertEqual(gw.thinking_level, raw_level)
                    before = len(captured)
                    gw.complete("hello")
                    self.assertEqual(len(captured), before + 1)
                    gen_cfg = captured[-1]["generationConfig"]
                    self.assertNotIn("temperature", gen_cfg)
                    if expected_thinking is None:
                        self.assertNotIn("thinkingConfig", gen_cfg)
                    else:
                        self.assertEqual(
                            gen_cfg.get("thinkingConfig"), expected_thinking
                        )

    def test_non_gemini4_generation_config_keeps_temperature_zero(self) -> None:
        captured: list[dict[str, Any]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            captured.append(json.loads(request.content.decode("utf-8")))
            return _gemini_response(
                [{"text": "ok"}],
                usage={"promptTokenCount": 10, "candidatesTokenCount": 5},
            )

        with tempfile.TemporaryDirectory() as tmp:
            env_path = Path(tmp) / ".env"
            env_path.write_text(
                "\n".join(
                    [
                        f"GEMINI_API_KEY={_DUMMY_KEY}",
                        "LEMON_OFFLINE_MODE=0",
                        "AI_MODEL_CHAT=gemini-3.5-flash-lite",
                        "USD_TO_INR_RATE=85.00",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            gw = AIGateway(
                ledger_path=Path(tmp) / "ledger.jsonl",
                offline_mode=False,
                env_path=env_path,
                http_transport=httpx.MockTransport(handler),
            )
            self.assertEqual(gw.model, "gemini-3.5-flash-lite")
            gw.complete("hello")
            self.assertEqual(len(captured), 1)
            gen_cfg = captured[0]["generationConfig"]
            self.assertEqual(gen_cfg.get("temperature"), 0.0)
            self.assertNotIn("thinkingConfig", gen_cfg)

            env_path_high = Path(tmp) / ".env.high"
            env_path_high.write_text(
                "\n".join(
                    [
                        f"GEMINI_API_KEY={_DUMMY_KEY}",
                        "LEMON_OFFLINE_MODE=0",
                        "AI_MODEL_CHAT=gemini-3.5-flash-lite",
                        "AI_THINKING_LEVEL=HIGH",
                        "USD_TO_INR_RATE=85.00",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            gw_high = AIGateway(
                ledger_path=Path(tmp) / "ledger_high.jsonl",
                offline_mode=False,
                env_path=env_path_high,
                http_transport=httpx.MockTransport(handler),
            )
            gw_high.complete("hello")
            self.assertEqual(len(captured), 2)
            high_cfg = captured[1]["generationConfig"]
            self.assertEqual(high_cfg.get("temperature"), 0.0)
            self.assertEqual(
                high_cfg.get("thinkingConfig"), {"thinkingLevel": "HIGH"}
            )

    def test_default_timeout_signatures(self) -> None:
        complete_sig = inspect.signature(AIGateway.complete)
        self.assertEqual(complete_sig.parameters["timeout_s"].default, 90.0)
        multimodal_sig = inspect.signature(AIGateway.complete_multimodal)
        self.assertEqual(multimodal_sig.parameters["timeout_s"].default, 120.0)

    def test_env_example_defaults_to_gemini_hydrogen_with_ai_budgets(self) -> None:
        env_example = Path(__file__).resolve().parents[1] / ".env.example"
        lines = env_example.read_text(encoding="utf-8").splitlines()
        self.assertIn("AI_MODEL_CHAT=gemini-4-hydrogen", lines)
        self.assertNotIn("AI_MODEL_CHAT=gemini-3.5-flash-lite", lines)
        self.assertIn("AI_THINKING_LEVEL=LOW", lines)
        self.assertIn("LEMON_AI_MONTHLY_BUDGET_INR=1000.00", lines)
        self.assertIn("LEMON_DECISIONS_BUDGET_INR=50.00", lines)
        model_idx = lines.index("AI_MODEL_CHAT=gemini-4-hydrogen")
        self.assertEqual(lines[model_idx + 1], "AI_THINKING_LEVEL=LOW")


if __name__ == "__main__":
    unittest.main()
