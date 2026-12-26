"""Isolated AI gateway for Lemon.

This is the ONLY module in src/ permitted to import HTTP or LLM provider clients.
It must NEVER import src.engine (deterministic tax/ledger code stays AI-free).
"""

from __future__ import annotations

import base64
import json
import logging
import math
import random
import re
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
from typing import Any

import httpx

from src import secrets as secret_store
from src.ai import datalab_reader, guard
from src.ai.decisions import (
    DEFAULT_DECISIONS_MODEL,
    DecisionsClient,
    DecisionsResult,
    NoulDecision,
    ScoreDecision,
)
from src.ai.models import (
    DEFAULT_CHAT_MODEL,
    MODEL_PRICING_USD_PER_1M as MODEL_PRICING_USD_PER_1M,
)
from src.ai.models import (
    get_model_pricing_usd_per_1m as get_model_pricing_usd_per_1m,
)
from src.ai.models import (
    resolve_model_pricing,
    thinking_level_for,
    uses_temperature_zero,
)

logger = logging.getLogger(__name__)

GEMINI_ENDPOINT_TEMPLATE = (
    "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
)

DEFAULT_USD_TO_INR_RATE = Decimal("85.00")

# Candidate finish reasons that mean Google refused, as opposed to a broken answer.
_BLOCKED_FINISH_REASONS = frozenset(
    {
        "SAFETY",
        "RECITATION",
        "BLOCKLIST",
        "PROHIBITED_CONTENT",
        "SPII",
        "IMAGE_SAFETY",
        "IMAGE_PROHIBITED_CONTENT",
        "IMAGE_RECITATION",
    }
)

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


def _gemini_rejection(data: Mapping[str, Any], text: str) -> str:
    """Return "" for a normal finished answer, else the reason it must not be used."""
    feedback = data.get("promptFeedback")
    if isinstance(feedback, Mapping) and feedback.get("blockReason"):
        return guard.BLOCKED
    candidates = data.get("candidates")
    if not isinstance(candidates, list) or not candidates or not isinstance(candidates[0], Mapping):
        return guard.FAILED
    finish = str(candidates[0].get("finishReason") or "")
    if finish == "STOP":
        return "" if text else guard.FAILED
    if finish == "MAX_TOKENS":
        return guard.CUT_OFF
    return guard.BLOCKED if finish in _BLOCKED_FINISH_REASONS else guard.FAILED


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
        sleep_fn: Callable[[float], None] | None = None,
        jitter_fn: Callable[[], float | Decimal] | None = None,
    ) -> None:
        dotenv = _load_dotenv_values(env_path)
        explicit_env = env_path is not None
        self._dotenv = dotenv
        self._explicit_env = explicit_env
        self._sleep = sleep_fn or time.sleep
        self._jitter = jitter_fn or random.random
        self.ledger_path = ledger_path or guard.default_ai_ledger_path()
        ai_state = secret_store.read_ai_state(dotenv, explicit_env_path=explicit_env)
        self.api_key = ai_state.key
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
        self._datalab_key = ai_state.datalab_key
        self.reader_failed = False  # Datalab is set up but did not read a file
        self.usd_to_inr = float(self._usd_to_inr_rate)
        self._http_transport = http_transport

        # Gemini and Datalab start ON natively whenever their keys are saved.
        self.offline_mode = not ai_state.enabled if offline_mode is None else offline_mode
        self._initial_offline_mode = self.offline_mode
        self._datalab_enabled = (
            (not offline_mode) if offline_mode is not None else ai_state.datalab_enabled
        )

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
            other_ledgers=(self.ledger_path,),
            sleep_fn=sleep_fn,
            jitter_fn=jitter_fn,
        )

    def _make_http_client(self, timeout_s: float) -> httpx.Client:
        transport = self._http_transport
        if transport is not None:
            return httpx.Client(timeout=timeout_s, transport=transport)
        return httpx.Client(timeout=timeout_s)

    def _build_gemini_generation_config(self, *, json_mode: bool) -> dict[str, Any]:
        config: dict[str, Any] = {}
        if uses_temperature_zero(self.model):
            config["temperature"] = 0.0
        level = thinking_level_for(self.model, self.thinking_level)
        if level:
            config["thinkingConfig"] = {"thinkingLevel": level}
        if json_mode:
            config["responseMimeType"] = "application/json"
        return config

    def _post_json(
        self, url: str, headers: dict[str, str], body: dict[str, Any], timeout_s: float
    ) -> Mapping[str, Any]:
        with self._make_http_client(timeout_s) as client:
            http_resp = guard.send_with_retries(
                lambda timeout: client.post(url, headers=headers, json=body, timeout=timeout),
                timeout_s=timeout_s,
                sleep_fn=self._sleep,
                jitter_fn=self._jitter,
            )
        try:
            data = http_resp.json()
        except ValueError as exc:
            raise guard.AIError(guard.FAILED) from exc
        return data if isinstance(data, Mapping) else {}

    def _reserve(
        self, text_chars: int, media_tokens: int = 0
    ) -> AbstractContextManager[None]:
        """Check this month's budget, including this call, before anything is sent."""
        estimate = guard.estimate_call_inr(
            self.model,
            self.thinking_level,
            text_chars // 3 + 1 + media_tokens,
            self._usd_to_inr_rate,
        )
        budget = secret_store.read_ai_budget(
            self._dotenv, explicit_env_path=self._explicit_env
        )
        return guard.reserve(
            (self.ledger_path, self._decisions.ledger_path), budget, estimate
        )

    def _finish(
        self,
        *,
        model: str,
        text: str,
        prompt_tokens: int,
        output_tokens: int,
        rejection: str,
        feature: str,
        start: float,
    ) -> AIGatewayResponse:
        """Record the cost first, then refuse an answer that did not finish normally."""
        resp = AIGatewayResponse(
            text=text,
            model=model,
            prompt_tokens=prompt_tokens,
            output_tokens=output_tokens,
            cost_inr=compute_cost_inr(
                model, prompt_tokens, output_tokens, self._usd_to_inr_rate
            ),
            latency_s=round(time.perf_counter() - start, 6),
            offline=False,
        )
        self._log_usage(resp, feature=feature, status=rejection or "ok")
        if rejection:
            raise guard.AIError(rejection)
        return resp

    def _generate(
        self,
        parts: list[dict[str, Any]],
        *,
        system: str,
        json_mode: bool,
        timeout_s: float,
        feature: str,
        start: float,
    ) -> AIGatewayResponse:
        body: dict[str, Any] = {
            "contents": [{"role": "user", "parts": parts}],
            "generationConfig": self._build_gemini_generation_config(json_mode=json_mode),
        }
        if system:
            body["systemInstruction"] = {"parts": [{"text": system}]}
        data = self._post_json(
            GEMINI_ENDPOINT_TEMPLATE.format(model=self.model),
            {"x-goog-api-key": self.api_key},
            body,
            timeout_s,
        )
        text = _extract_gemini_text(data)
        prompt_tokens, output_tokens = _extract_gemini_usage(data)
        return self._finish(
            model=self.model,
            text=text,
            prompt_tokens=prompt_tokens,
            output_tokens=output_tokens,
            rejection=_gemini_rejection(data, text),
            feature=feature,
            start=start,
        )

    def _complete_fallback(
        self,
        prompt: str,
        *,
        system: str,
        json_mode: bool,
        timeout_s: float,
        feature: str,
        start: float,
    ) -> AIGatewayResponse:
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
        fb_data = self._post_json(
            self.fallback_base_url.rstrip("/") + "/chat/completions",
            {"Authorization": f"Bearer {self.fallback_api_key}"},
            fb_body,
            timeout_s,
        )
        choices = fb_data.get("choices")
        choice = choices[0] if isinstance(choices, list) and choices else {}
        if not isinstance(choice, Mapping):
            choice = {}
        msg = choice.get("message")
        text = str((msg if isinstance(msg, Mapping) else {}).get("content") or "").strip()
        finish = str(choice.get("finish_reason") or "")
        rejection = "" if finish == "stop" and text else guard.FAILED
        if finish == "length":
            rejection = guard.CUT_OFF
        fb_usage = fb_data.get("usage")
        if not isinstance(fb_usage, Mapping):
            fb_usage = {}
        return self._finish(
            model=self.fallback_model,
            text=text,
            prompt_tokens=_safe_nonneg_int(fb_usage.get("prompt_tokens")),
            output_tokens=_safe_nonneg_int(fb_usage.get("completion_tokens")),
            rejection=rejection,
            feature=feature,
            start=start,
        )

    def complete(
        self,
        prompt: str,
        *,
        system: str = "",
        json_mode: bool = False,
        timeout_s: float = 90.0,
        feature: str = "chat",
    ) -> AIGatewayResponse:
        """One text answer. Raises ``guard.AIError`` (with a reason) when there is none."""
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
            self._log_usage(resp, feature=feature)
            return resp

        if not self.api_key:
            raise guard.AIError(guard.NO_KEY)

        with self._reserve(len(prompt) + len(system)):
            try:
                return self._generate(
                    [{"text": prompt}],
                    system=system,
                    json_mode=json_mode,
                    timeout_s=timeout_s,
                    feature=feature,
                    start=start,
                )
            except guard.AIError as exc:
                has_fallback = (
                    self.fallback_base_url and self.fallback_api_key and self.fallback_model
                )
                if exc.reason not in {guard.BUSY, guard.OFFLINE} or not has_fallback:
                    raise
            return self._complete_fallback(
                prompt,
                system=system,
                json_mode=json_mode,
                timeout_s=timeout_s,
                feature=feature,
                start=start,
            )

    def complete_multimodal(
        self,
        prompt: str,
        *,
        inline_bytes: bytes | None = None,
        mime_type: str = "",
        system: str = "",
        json_mode: bool = True,
        timeout_s: float = 120.0,
        feature: str = "bill_reading",
    ) -> AIGatewayResponse:
        """Send text + optional image/PDF bytes to Gemini with cost tracking."""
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
            self._log_usage(resp, feature=feature)
            return resp

        if not self.api_key:
            raise guard.AIError(guard.NO_KEY)

        parts_payload: list[dict[str, Any]] = []
        media_tokens = 0
        if inline_bytes is not None:
            parts_payload.append(
                {
                    "inlineData": {
                        "mimeType": norm_mime,
                        "data": base64.b64encode(inline_bytes).decode("ascii"),
                    }
                }
            )
            media_tokens = 2_000
            if norm_mime == "application/pdf":
                media_tokens = max(2_000, min(len(inline_bytes) // 100, 300_000))
        parts_payload.append({"text": prompt})

        with self._reserve(len(prompt) + len(system), media_tokens):
            return self._generate(
                parts_payload,
                system=system,
                json_mode=json_mode,
                timeout_s=timeout_s,
                feature=feature,
                start=start,
            )

    def read_bill_file(
        self, file_bytes: bytes, *, mode: str, filename: str, mime_type: str
    ) -> tuple[datalab_reader.BillReading, Decimal] | None:
        """One Datalab reading of a bill and its cost in rupees. None without Datalab."""
        if (
            not self._datalab_enabled
            or (self.offline_mode and not self._initial_offline_mode)
            or not self._datalab_key
            or mime_type not in datalab_reader.READABLE_MIMES
        ):
            return None
        start = time.perf_counter()
        page_inr = datalab_reader.USD_PER_PAGE[mode] * self._usd_to_inr_rate
        budget = secret_store.read_ai_budget(
            self._dotenv, explicit_env_path=self._explicit_env
        )
        most_pages = datalab_reader.MAX_PAGES if mime_type == "application/pdf" else 1
        try:
            with guard.reserve(
                (self.ledger_path, self._decisions.ledger_path), budget, page_inr * most_pages
            ):
                reading = datalab_reader.read_bill(
                    file_bytes,
                    mode=mode,
                    filename=filename,
                    mime_type=mime_type,
                    api_key=self._datalab_key,
                    transport=self._http_transport,
                    sleep_fn=self._sleep,
                )
                cost = page_inr * reading.pages
                guard.append_row(
                    self.ledger_path,
                    {
                        "ts": datetime.now(timezone.utc).isoformat(),
                        "feature": "bill_reading",
                        "status": "ok" if reading.fields else "empty",
                        "model": datalab_reader.reader_name(mode),
                        "pages": reading.pages,
                        "cost_inr": str(cost),
                        "latency_s": round(time.perf_counter() - start, 6),
                        "offline": False,
                    },
                )
        except guard.AIError as exc:
            if exc.reason == guard.BUDGET_REACHED:
                raise
            logger.warning("Datalab did not read a file: %s", exc.reason)
            self.reader_failed = True
            return None
        return reading, cost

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
                "with 0 defects (the live Gemini judge runs automatically once AI is switched on "
                "with `lemon ai on`)."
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

        # Live Gemini review on top of hard rubric findings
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
            feature="harness_review",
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

    def _log_usage(
        self, resp: AIGatewayResponse, *, feature: str = "chat", status: str = "ok"
    ) -> None:
        input_usd, output_usd, pricing_known = resolve_model_pricing(resp.model)
        record = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "feature": feature,
            "status": status,
            "model": resp.model,
            "prompt_tokens": resp.prompt_tokens,
            "output_tokens": resp.output_tokens,
            "cost_inr": resp.cost_inr,
            "latency_s": resp.latency_s,
            "offline": resp.offline,
            "input_usd_per_1m": float(input_usd),
            "output_usd_per_1m": float(output_usd),
            "pricing_known": pricing_known,
            "price": "known" if pricing_known else "unknown",
        }
        guard.append_row(self.ledger_path, record)
