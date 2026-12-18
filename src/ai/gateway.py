"""Isolated AI gateway for Lemon.

This is the ONLY module in src/ permitted to import HTTP or LLM provider clients.
It must NEVER import src.engine (deterministic tax/ledger code stays AI-free).
"""

from __future__ import annotations

import base64
import json
import math
import re
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
from typing import Any

import httpx

from src import secrets as secret_store
from src.ai.decisions import (
    DEFAULT_DECISIONS_MODEL,
    DecisionsClient,
    DecisionsResult,
    NoulDecision,
    ScoreDecision,
)
from src.paths import get_user_data_dir, is_frozen

GEMINI_ENDPOINT_TEMPLATE = (
    "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
)

DEFAULT_CHAT_MODEL = "gemini-4-hydrogen"
DEFAULT_USD_TO_INR_RATE = Decimal("85.00")
DEFAULT_GEMINI4_THINKING_LEVEL = "LOW"
ALLOWED_THINKING_LEVELS = frozenset({"LOW", "MEDIUM", "HIGH", "XHIGH"})

# Backward-compatible fallback rates (USD per 1M tokens) for unrecognized/custom models.
INPUT_USD_PER_1M = 0.30
OUTPUT_USD_PER_1M = 2.50

# Official standard Gemini API pricing (USD per 1M input / output tokens).
# Thinking tokens are billed at the output token rate.
MODEL_PRICING_USD_PER_1M: dict[str, tuple[Decimal, Decimal]] = {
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

ALLOWED_MULTIMODAL_MIMES = frozenset(
    {"image/jpeg", "image/png", "image/webp", "application/pdf"}
)
MAX_INLINE_BYTES = 10 * 1024 * 1024


def _parse_positive_rate(value: Decimal | float | str | None, default: Decimal) -> Decimal:
    """Parse an FX rate safely, falling back on invalid or non-positive values."""
    if value is None or isinstance(value, bool):
        return default
    try:
        if isinstance(value, Decimal):
            parsed = value
        else:
            raw = str(value).strip()
            if not raw:
                return default
            parsed = Decimal(raw)
    except (InvalidOperation, ValueError, TypeError):
        return default
    if not parsed.is_finite() or parsed <= Decimal("0"):
        return default
    return parsed


def _safe_nonneg_int(value: Any) -> int:
    """Convert a token-count value to a non-negative int without raising."""
    if value is None or isinstance(value, bool):
        return 0
    try:
        if isinstance(value, float):
            if not math.isfinite(value):
                return 0
            parsed = int(value)
        else:
            parsed = int(value)
    except (TypeError, ValueError, OverflowError):
        return 0
    return parsed if parsed > 0 else 0


def _is_gemini_4_model(model_name: str) -> bool:
    """Return True for gemini-4 and gemini-4-* model identifiers."""
    cleaned = (model_name if isinstance(model_name, str) else "").strip().lower()
    if cleaned.startswith("models/"):
        cleaned = cleaned[len("models/") :]
    return cleaned == "gemini-4" or cleaned.startswith("gemini-4-")


def resolve_model_pricing(model_name: str) -> tuple[Decimal, Decimal, bool]:
    """Resolve (input_usd_per_1m, output_usd_per_1m, pricing_known) for a model name."""
    cleaned = (model_name if isinstance(model_name, str) else "").strip().lower()
    if cleaned.startswith("models/"):
        cleaned = cleaned[len("models/") :]
    exact = MODEL_PRICING_USD_PER_1M.get(cleaned)
    if exact is not None:
        return exact[0], exact[1], True
    candidates = [
        key for key in MODEL_PRICING_USD_PER_1M if cleaned.startswith(f"{key}-")
    ]
    if candidates:
        matched = MODEL_PRICING_USD_PER_1M[max(candidates, key=len)]
        return matched[0], matched[1], True
    return (
        Decimal(str(INPUT_USD_PER_1M)),
        Decimal(str(OUTPUT_USD_PER_1M)),
        False,
    )


def get_model_pricing_usd_per_1m(model_name: str) -> tuple[Decimal, Decimal]:
    """Return (input_usd_per_1m, output_usd_per_1m) for a model name."""
    input_usd, output_usd, _known = resolve_model_pricing(model_name)
    return input_usd, output_usd


def compute_cost_inr(
    model_name: str,
    prompt_tokens: int,
    output_tokens: int,
    usd_to_inr: Decimal | float,
) -> float:
    """Compute exact-Decimal cost in INR and return it as the legacy float field."""
    safe_prompt = _safe_nonneg_int(prompt_tokens)
    safe_output = _safe_nonneg_int(output_tokens)
    rate = _parse_positive_rate(usd_to_inr, DEFAULT_USD_TO_INR_RATE)
    input_usd, output_usd, _known = resolve_model_pricing(model_name)
    cost_usd = (
        (Decimal(safe_prompt) * input_usd) + (Decimal(safe_output) * output_usd)
    ) / Decimal("1000000")
    cost_inr = (cost_usd * rate).quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)
    return float(cost_inr)


def _extract_gemini_text(data: Mapping[str, Any]) -> str:
    """Extract non-thought candidate text from a Gemini generateContent response."""
    if not isinstance(data, Mapping):
        return ""
    candidates = data.get("candidates") or []
    if (
        not isinstance(candidates, Sequence)
        or isinstance(candidates, (str, bytes))
        or not candidates
    ):
        return ""
    first = candidates[0]
    if not isinstance(first, Mapping):
        return ""
    content = first.get("content") or {}
    if not isinstance(content, Mapping):
        return ""
    parts = content.get("parts") or []
    if (
        not isinstance(parts, Sequence)
        or isinstance(parts, (str, bytes))
    ):
        return ""
    chunks: list[str] = []
    for part in parts:
        if not isinstance(part, Mapping):
            continue
        if bool(part.get("thought")):
            continue
        text = part.get("text")
        if text is None:
            continue
        chunks.append(str(text))
    return "".join(chunks).strip()


def _extract_gemini_usage(data: Mapping[str, Any]) -> tuple[int, int]:
    """Return (prompt_tokens, billed_output_tokens) including thinking tokens."""
    if not isinstance(data, Mapping):
        return 0, 0
    usage = data.get("usageMetadata") or {}
    if not isinstance(usage, Mapping):
        return 0, 0
    prompt_tokens = _safe_nonneg_int(usage.get("promptTokenCount"))
    candidates_tokens = _safe_nonneg_int(usage.get("candidatesTokenCount"))
    thoughts_tokens = _safe_nonneg_int(usage.get("thoughtsTokenCount"))
    return prompt_tokens, candidates_tokens + thoughts_tokens


def _strip_json_fences(raw_text: str) -> str:
    text = raw_text.strip()
    fence_match = re.match(r"^```(?:json)?\s*\n?(.*?)\n?```$", text, re.DOTALL | re.IGNORECASE)
    if fence_match:
        return fence_match.group(1).strip()
    return text


def _load_dotenv_values(env_path: Path | None = None) -> dict[str, str]:
    """Read key=value pairs from local .env without modifying global os.environ."""
    path = env_path or Path(".env")
    if not path.exists():
        return {}
    values: dict[str, str] = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        values[key.strip()] = val.strip().strip('"').strip("'")
    return values


def _get_setting(
    key: str,
    default: str,
    dotenv: dict[str, str],
    *,
    explicit_env_path: bool = False,
) -> str:
    return secret_store.get_setting(
        key,
        default,
        dotenv,
        explicit_env_path=explicit_env_path,
    )


@dataclass(frozen=True)
class AIGatewayResponse:
    text: str
    model: str
    prompt_tokens: int
    output_tokens: int
    cost_inr: float
    latency_s: float
    offline: bool


@dataclass(frozen=True)
class HarnessJudgeVerdict:
    verdict: str  # "PASS" or "FAIL"
    mode: str  # "live_gemini_2.5_flash" or "offline_rubric_judge"
    summary: str
    findings: tuple[str, ...]
    cost_inr: float
    latency_s: float


class AIGateway:
    """Thin gateway supporting offline mode, live Gemini, fallback & JSONL cost logging."""

    def __init__(
        self,
        ledger_path: Path | None = None,
        offline_mode: bool | None = None,
        env_path: Path | None = None,
        *,
        decisions_cache_dir: Path | None = None,
        decisions_ledger_path: Path | None = None,
        decisions_transport: httpx.BaseTransport | None = None,
        http_transport: httpx.BaseTransport | None = None,
    ) -> None:
        dotenv = _load_dotenv_values(env_path)
        explicit_env = env_path is not None
        if ledger_path is None and is_frozen():
            self.ledger_path = get_user_data_dir() / "reports" / "ai_cost_ledger.jsonl"
        else:
            self.ledger_path = ledger_path or Path("reports/ai_cost_ledger.jsonl")
        self.api_key = _get_setting(
            "GEMINI_API_KEY", "", dotenv, explicit_env_path=explicit_env
        )
        self.model = _get_setting(
            "AI_MODEL_CHAT", DEFAULT_CHAT_MODEL, dotenv, explicit_env_path=explicit_env
        )
        raw_thinking = _get_setting(
            "AI_THINKING_LEVEL", "", dotenv, explicit_env_path=explicit_env
        ).strip().upper()
        self.thinking_level: str = raw_thinking
        self.fallback_base_url = _get_setting(
            "AI_FALLBACK_BASE_URL", "", dotenv, explicit_env_path=explicit_env
        )
        self.fallback_api_key = _get_setting(
            "AI_FALLBACK_API_KEY", "", dotenv, explicit_env_path=explicit_env
        )
        self.fallback_model = _get_setting(
            "AI_FALLBACK_MODEL", "", dotenv, explicit_env_path=explicit_env
        )
        raw_usd_to_inr = _get_setting(
            "USD_TO_INR_RATE",
            str(DEFAULT_USD_TO_INR_RATE),
            dotenv,
            explicit_env_path=explicit_env,
        )
        self._usd_to_inr_rate = _parse_positive_rate(
            raw_usd_to_inr, DEFAULT_USD_TO_INR_RATE
        )
        self.usd_to_inr = float(self._usd_to_inr_rate)
        self._http_transport = http_transport

        if offline_mode is None:
            env_offline = _get_setting(
                "LEMON_OFFLINE_MODE", "1", dotenv, explicit_env_path=explicit_env
            )
            self.offline_mode = env_offline == "1" or not bool(self.api_key)
        else:
            self.offline_mode = offline_mode

        self.decisions_model = _get_setting(
            "AI_MODEL_DECISIONS",
            DEFAULT_DECISIONS_MODEL,
            dotenv,
            explicit_env_path=explicit_env,
        )
        decisions_rate: Decimal | None
        try:
            parsed_rate = Decimal(raw_usd_to_inr.strip())
        except InvalidOperation:
            decisions_rate = None
        else:
            decisions_rate = (
                parsed_rate
                if parsed_rate.is_finite() and parsed_rate > Decimal("0")
                else None
            )
        self._decisions = DecisionsClient(
            api_key=self.api_key or None,
            model_name=self.decisions_model,
            offline_mode=self.offline_mode,
            env_path=env_path,
            cache_dir=decisions_cache_dir,
            ledger_path=decisions_ledger_path,
            usd_to_inr_rate=decisions_rate,
            transport=decisions_transport,
        )

    def _make_http_client(self, timeout_s: float) -> httpx.Client:
        transport = self._http_transport
        if transport is not None:
            return httpx.Client(timeout=timeout_s, transport=transport)
        return httpx.Client(timeout=timeout_s)

    def _build_gemini_generation_config(self, *, json_mode: bool) -> dict[str, Any]:
        config: dict[str, Any] = {}
        if _is_gemini_4_model(self.model):
            if self.thinking_level not in {"OFF", "NONE"}:
                level = (
                    self.thinking_level
                    if self.thinking_level in ALLOWED_THINKING_LEVELS
                    else DEFAULT_GEMINI4_THINKING_LEVEL
                )
                config["thinkingConfig"] = {"thinkingLevel": level}
        else:
            config["temperature"] = 0.0
            if self.thinking_level in ALLOWED_THINKING_LEVELS:
                config["thinkingConfig"] = {"thinkingLevel": self.thinking_level}
        if json_mode:
            config["responseMimeType"] = "application/json"
        return config

    def complete(
        self,
        prompt: str,
        *,
        system: str = "",
        json_mode: bool = False,
        timeout_s: float = 90.0,
    ) -> AIGatewayResponse:
        start = time.perf_counter()
        if self.offline_mode:
            text = f"[OFFLINE_STUB] Received prompt ({len(prompt)} chars)."
            resp = AIGatewayResponse(
                text=text,
                model=self.model,
                prompt_tokens=0,
                output_tokens=0,
                cost_inr=0.0,
                latency_s=round(time.perf_counter() - start, 6),
                offline=True,
            )
            self._log_usage(resp)
            return resp

        if not self.api_key:
            raise RuntimeError(
                "Live Gemini API mode requires GEMINI_API_KEY in environment or .env."
            )

        url = GEMINI_ENDPOINT_TEMPLATE.format(model=self.model)
        body: dict[str, Any] = {
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": self._build_gemini_generation_config(
                json_mode=json_mode
            ),
        }
        if system:
            body["systemInstruction"] = {"parts": [{"text": system}]}

        try:
            with self._make_http_client(timeout_s) as client:
                http_resp = client.post(
                    url,
                    headers={"x-goog-api-key": self.api_key},
                    json=body,
                )
                http_resp.raise_for_status()
                data = http_resp.json()

            text = _extract_gemini_text(data)
            used_model = self.model
            prompt_tokens, output_tokens = _extract_gemini_usage(data)
        except httpx.HTTPError:
            if not (self.fallback_base_url and self.fallback_api_key and self.fallback_model):
                raise
            fb_url = self.fallback_base_url.rstrip("/") + "/chat/completions"
            fb_messages: list[dict[str, str]] = []
            if system:
                fb_messages.append({"role": "system", "content": system})
            fb_messages.append({"role": "user", "content": prompt})
            fb_body: dict[str, Any] = {
                "model": self.fallback_model,
                "messages": fb_messages,
                "temperature": 0.0,
            }
            if json_mode:
                fb_body["response_format"] = {"type": "json_object"}
            with self._make_http_client(timeout_s) as client:
                fb_resp = client.post(
                    fb_url,
                    headers={"Authorization": f"Bearer {self.fallback_api_key}"},
                    json=fb_body,
                )
                fb_resp.raise_for_status()
                fb_data = fb_resp.json()

            if not isinstance(fb_data, Mapping):
                fb_data = {}
            choices = fb_data.get("choices") or []
            if (
                not isinstance(choices, Sequence)
                or isinstance(choices, (str, bytes))
                or not choices
                or not isinstance(choices[0], Mapping)
            ):
                choices = []
            msg = (choices[0].get("message") or {}) if choices else {}
            if not isinstance(msg, Mapping):
                msg = {}
            text = str(msg.get("content") or "").strip()
            used_model = self.fallback_model
            fb_usage = fb_data.get("usage") or {}
            if not isinstance(fb_usage, Mapping):
                fb_usage = {}
            prompt_tokens = _safe_nonneg_int(fb_usage.get("prompt_tokens"))
            output_tokens = _safe_nonneg_int(fb_usage.get("completion_tokens"))

        cost_inr = compute_cost_inr(
            used_model, prompt_tokens, output_tokens, self._usd_to_inr_rate
        )

        resp = AIGatewayResponse(
            text=text,
            model=used_model,
            prompt_tokens=prompt_tokens,
            output_tokens=output_tokens,
            cost_inr=cost_inr,
            latency_s=round(time.perf_counter() - start, 6),
            offline=False,
        )
        self._log_usage(resp)
        return resp

    def complete_multimodal(
        self,
        prompt: str,
        *,
        inline_bytes: bytes | None = None,
        mime_type: str = "",
        system: str = "",
        json_mode: bool = True,
        timeout_s: float = 120.0,
    ) -> AIGatewayResponse:
        """Send text + optional image/PDF bytes to Gemini 2.5 Flash with cost tracking."""
        start = time.perf_counter()
        norm_mime = mime_type.strip().lower()
        if inline_bytes is not None:
            if len(inline_bytes) > MAX_INLINE_BYTES:
                raise ValueError(
                    f"Attachment exceeds maximum allowed {MAX_INLINE_BYTES} bytes."
                )
            if norm_mime not in ALLOWED_MULTIMODAL_MIMES:
                raise ValueError(
                    f"Unsupported attachment MIME type: {mime_type!r}. "
                    f"Allowed: {sorted(ALLOWED_MULTIMODAL_MIMES)}"
                )

        if self.offline_mode:
            resp = AIGatewayResponse(
                text="{}",
                model=self.model,
                prompt_tokens=0,
                output_tokens=0,
                cost_inr=0.0,
                latency_s=round(time.perf_counter() - start, 6),
                offline=True,
            )
            self._log_usage(resp)
            return resp

        if not self.api_key:
            raise RuntimeError(
                "Live Gemini API mode requires GEMINI_API_KEY in environment or .env."
            )

        parts_payload: list[dict[str, Any]] = []
        if inline_bytes is not None:
            parts_payload.append(
                {
                    "inlineData": {
                        "mimeType": norm_mime,
                        "data": base64.b64encode(inline_bytes).decode("ascii"),
                    }
                }
            )
        parts_payload.append({"text": prompt})

        url = GEMINI_ENDPOINT_TEMPLATE.format(model=self.model)
        body: dict[str, Any] = {
            "contents": [{"role": "user", "parts": parts_payload}],
            "generationConfig": self._build_gemini_generation_config(
                json_mode=json_mode
            ),
        }
        if system:
            body["systemInstruction"] = {"parts": [{"text": system}]}

        with self._make_http_client(timeout_s) as client:
            http_resp = client.post(
                url,
                headers={"x-goog-api-key": self.api_key},
                json=body,
            )
            http_resp.raise_for_status()
            data = http_resp.json()

        text = _extract_gemini_text(data)
        prompt_tokens, output_tokens = _extract_gemini_usage(data)
        cost_inr = compute_cost_inr(
            self.model, prompt_tokens, output_tokens, self._usd_to_inr_rate
        )

        resp = AIGatewayResponse(
            text=text,
            model=self.model,
            prompt_tokens=prompt_tokens,
            output_tokens=output_tokens,
            cost_inr=cost_inr,
            latency_s=round(time.perf_counter() - start, 6),
            offline=False,
        )
        self._log_usage(resp)
        return resp

    def review_harness_dossier(self, dossier: dict[str, Any]) -> HarnessJudgeVerdict:
        """Audit a feature acceptance dossier using live Gemini Flash or offline rubric fallback.

        Deterministic math is NEVER delegated to the LLM; the judge audits end-to-end
        scenario completeness, safe end-states, balanced books, and founder-readable alerts.
        """
        start = time.perf_counter()
        scenarios = dossier.get("scenarios", [])
        rubric_findings: list[str] = []

        if not scenarios:
            rubric_findings.append("No feature acceptance scenarios were executed.")
        for sc in scenarios:
            sc_id = str(sc.get("scenario_id", "unknown"))
            if not sc.get("passed", False):
                rubric_findings.append(
                    f"Scenario {sc_id} FAILED: {sc.get('detail', 'no detail provided')}"
                )
            if sc.get("safe_end_state") not in {
                "auto_verified",
                "needs_review",
                "hard_integrity_block",
            }:
                rubric_findings.append(
                    f"Scenario {sc_id} produced invalid end-state: {sc.get('safe_end_state')}"
                )
            if sc.get("books_balanced") is False:
                rubric_findings.append(f"Scenario {sc_id} has unbalanced Debit/Credit books.")
            for alert_msg in sc.get("alerts", []):
                if not str(alert_msg).strip():
                    rubric_findings.append(f"Scenario {sc_id} emitted an empty alert message.")

        if self.offline_mode:
            verdict = "PASS" if not rubric_findings else "FAIL"
            summary = (
                f"Offline rubric audit verified {len(scenarios)} end-to-end feature scenario(s) "
                "with 0 defects (live Gemini 2.5 Flash judge activates automatically when "
                "GEMINI_API_KEY is set and LEMON_OFFLINE_MODE=0)."
                if verdict == "PASS"
                else f"Offline rubric audit caught {len(rubric_findings)} defect(s)."
            )
            return HarnessJudgeVerdict(
                verdict=verdict,
                mode="offline_rubric_judge",
                summary=summary,
                findings=tuple(rubric_findings),
                cost_inr=0.0,
                latency_s=round(time.perf_counter() - start, 6),
            )

        # Live Gemini 2.5 Flash review on top of hard rubric findings
        system_prompt = (
            "You are an independent QA auditor for Lemon, an Indian D2C GST & bookkeeping OS. "
            "Review the feature acceptance test dossier and check: (1) every scenario passed, "
            "(2) books stay balanced (Dr == Cr), (3) safe end-states are strictly respected, "
            "and (4) founder alert messages are crystal clear and actionable in plain English. "
            'Respond ONLY as JSON: {"verdict": "PASS" or "FAIL", "summary": "...", "findings": [...]}'
        )
        user_prompt = json.dumps(dossier, indent=2)
        gw_resp = self.complete(
            user_prompt,
            system=system_prompt,
            json_mode=True,
            timeout_s=180.0,
        )

        try:
            parsed = json.loads(_strip_json_fences(gw_resp.text))
            llm_verdict = str(parsed.get("verdict", "FAIL")).upper()
            llm_summary = str(parsed.get("summary", "")).strip()
            llm_findings = [str(f) for f in parsed.get("findings", []) if str(f).strip()]
        except json.JSONDecodeError:
            llm_verdict = "FAIL"
            llm_summary = "Live LLM judge returned malformed JSON."
            llm_findings = [gw_resp.text[:300]]

        combined_findings = tuple(rubric_findings + llm_findings)
        final_verdict = "PASS" if (not rubric_findings and llm_verdict == "PASS") else "FAIL"
        return HarnessJudgeVerdict(
            verdict=final_verdict,
            mode=f"live_{self.model}",
            summary=llm_summary or f"Live {self.model} judge verdict: {final_verdict}.",
            findings=combined_findings,
            cost_inr=gw_resp.cost_inr,
            latency_s=gw_resp.latency_s,
        )

    def decide(
        self,
        *,
        input_blocks: list[dict[str, Any]],
        questions: dict[str, Any],
        feature: str,
        source_doc_id: str = "",
        schema_version: str = "v1",
        estimated_input_tokens: int = 0,
        model_name: str | None = None,
        budget_inr: Decimal | None = None,
        no_cache: bool = False,
        timeout_s: float = 60.0,
    ) -> DecisionsResult | None:
        return self._decisions.call_decisions(
            input_blocks=input_blocks,
            questions=questions,
            feature=feature,
            source_doc_id=source_doc_id,
            schema_version=schema_version,
            estimated_input_tokens=estimated_input_tokens,
            model_name=model_name,
            budget_inr=budget_inr,
            no_cache=no_cache,
            timeout_s=timeout_s,
        )

    def decide_noul(
        self,
        input_blocks: list[dict[str, Any]],
        *,
        instructions: str,
        feature: str,
        source_doc_id: str = "",
        schema_version: str = "v1",
        budget_inr: Decimal | None = None,
        no_cache: bool = False,
        question_id: str = "decision",
        timeout_s: float = 60.0,
    ) -> NoulDecision | None:
        return self._decisions.decide_noul(
            input_blocks,
            instructions=instructions,
            feature=feature,
            source_doc_id=source_doc_id,
            schema_version=schema_version,
            budget_inr=budget_inr,
            no_cache=no_cache,
            question_id=question_id,
            timeout_s=timeout_s,
        )

    def decide_choice(
        self,
        input_blocks: list[dict[str, Any]],
        *,
        instructions: str,
        criteria: Mapping[str, str],
        feature: str,
        source_doc_id: str = "",
        schema_version: str = "v1",
        budget_inr: Decimal | None = None,
        no_cache: bool = False,
        question_id: str = "decision",
        timeout_s: float = 60.0,
    ) -> list[tuple[str, Decimal]] | None:
        return self._decisions.decide_choice(
            input_blocks,
            instructions=instructions,
            criteria=criteria,
            feature=feature,
            source_doc_id=source_doc_id,
            schema_version=schema_version,
            budget_inr=budget_inr,
            no_cache=no_cache,
            question_id=question_id,
            timeout_s=timeout_s,
        )

    def decide_score(
        self,
        input_blocks: list[dict[str, Any]],
        *,
        instructions: str,
        criteria: Sequence[str],
        feature: str,
        source_doc_id: str = "",
        schema_version: str = "v1",
        budget_inr: Decimal | None = None,
        no_cache: bool = False,
        question_id: str = "decision",
        timeout_s: float = 60.0,
    ) -> ScoreDecision | None:
        return self._decisions.decide_score(
            input_blocks,
            instructions=instructions,
            criteria=criteria,
            feature=feature,
            source_doc_id=source_doc_id,
            schema_version=schema_version,
            budget_inr=budget_inr,
            no_cache=no_cache,
            question_id=question_id,
            timeout_s=timeout_s,
        )

    def decisions_spent_inr(self, *, feature: str | None = None) -> Decimal:
        return self._decisions.spent_inr(feature=feature)

    def _log_usage(self, resp: AIGatewayResponse) -> None:
        self.ledger_path.parent.mkdir(parents=True, exist_ok=True)
        input_usd, output_usd, pricing_known = resolve_model_pricing(resp.model)
        record = {
            "model": resp.model,
            "prompt_tokens": resp.prompt_tokens,
            "output_tokens": resp.output_tokens,
            "cost_inr": resp.cost_inr,
            "latency_s": resp.latency_s,
            "offline": resp.offline,
            "input_usd_per_1m": float(input_usd),
            "output_usd_per_1m": float(output_usd),
            "pricing_known": pricing_known,
        }
        with self.ledger_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record) + "\n")
