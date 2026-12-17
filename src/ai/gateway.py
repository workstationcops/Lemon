"""Isolated AI gateway for Lemon.

This is the ONLY module in src/ permitted to import HTTP or LLM provider clients.
It must NEVER import src.engine (deterministic tax/ledger code stays AI-free).
"""

from __future__ import annotations

import base64
import json
import re
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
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

# Gemini 3.5 Flash Lite indicative pricing per 1M tokens (USD)
INPUT_USD_PER_1M = 0.30
OUTPUT_USD_PER_1M = 2.50

ALLOWED_MULTIMODAL_MIMES = frozenset(
    {"image/jpeg", "image/png", "image/webp", "application/pdf"}
)
MAX_INLINE_BYTES = 10 * 1024 * 1024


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
    """Thin gateway supporting offline mode, live Gemini 3.5 Flash Lite, fallback & JSONL cost logging."""

    def __init__(
        self,
        ledger_path: Path | None = None,
        offline_mode: bool | None = None,
        env_path: Path | None = None,
        *,
        decisions_cache_dir: Path | None = None,
        decisions_ledger_path: Path | None = None,
        decisions_transport: httpx.BaseTransport | None = None,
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
            "AI_MODEL_CHAT", "gemini-3.5-flash-lite", dotenv, explicit_env_path=explicit_env
        )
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
            "USD_TO_INR_RATE", "85.00", dotenv, explicit_env_path=explicit_env
        )
        self.usd_to_inr = float(raw_usd_to_inr)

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

    def complete(
        self,
        prompt: str,
        *,
        system: str = "",
        json_mode: bool = False,
        timeout_s: float = 30.0,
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
            "generationConfig": {"temperature": 0.0},
        }
        if system:
            body["systemInstruction"] = {"parts": [{"text": system}]}
        if json_mode:
            body["generationConfig"]["responseMimeType"] = "application/json"

        try:
            with httpx.Client(timeout=timeout_s) as client:
                http_resp = client.post(
                    url,
                    headers={"x-goog-api-key": self.api_key},
                    json=body,
                )
                http_resp.raise_for_status()
                data = http_resp.json()

            candidates = data.get("candidates") or []
            parts = (candidates[0].get("content") or {}).get("parts") or [] if candidates else []
            text = "".join(str(p.get("text", "")) for p in parts).strip()
            used_model = self.model

            usage = data.get("usageMetadata") or {}
            prompt_tokens = int(usage.get("promptTokenCount", 0))
            output_tokens = int(usage.get("candidatesTokenCount", 0))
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
            with httpx.Client(timeout=timeout_s) as client:
                fb_resp = client.post(
                    fb_url,
                    headers={"Authorization": f"Bearer {self.fallback_api_key}"},
                    json=fb_body,
                )
                fb_resp.raise_for_status()
                fb_data = fb_resp.json()

            choices = fb_data.get("choices") or []
            msg = choices[0].get("message") or {} if choices else {}
            text = str(msg.get("content") or "").strip()
            used_model = self.fallback_model
            fb_usage = fb_data.get("usage") or {}
            prompt_tokens = int(fb_usage.get("prompt_tokens", 0))
            output_tokens = int(fb_usage.get("completion_tokens", 0))

        cost_usd = (
            (prompt_tokens / 1_000_000) * INPUT_USD_PER_1M
            + (output_tokens / 1_000_000) * OUTPUT_USD_PER_1M
        )
        cost_inr = round(cost_usd * self.usd_to_inr, 6)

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
        timeout_s: float = 45.0,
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
            "generationConfig": {"temperature": 0.0},
        }
        if system:
            body["systemInstruction"] = {"parts": [{"text": system}]}
        if json_mode:
            body["generationConfig"]["responseMimeType"] = "application/json"

        with httpx.Client(timeout=timeout_s) as client:
            http_resp = client.post(
                url,
                headers={"x-goog-api-key": self.api_key},
                json=body,
            )
            http_resp.raise_for_status()
            data = http_resp.json()

        candidates = data.get("candidates") or []
        parts = (candidates[0].get("content") or {}).get("parts") or [] if candidates else []
        text = "".join(str(p.get("text", "")) for p in parts).strip()

        usage = data.get("usageMetadata") or {}
        prompt_tokens = int(usage.get("promptTokenCount", 0))
        output_tokens = int(usage.get("candidatesTokenCount", 0))
        cost_usd = (
            (prompt_tokens / 1_000_000) * INPUT_USD_PER_1M
            + (output_tokens / 1_000_000) * OUTPUT_USD_PER_1M
        )
        cost_inr = round(cost_usd * self.usd_to_inr, 6)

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
        gw_resp = self.complete(user_prompt, system=system_prompt, json_mode=True)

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
        record = {
            "model": resp.model,
            "prompt_tokens": resp.prompt_tokens,
            "output_tokens": resp.output_tokens,
            "cost_inr": resp.cost_inr,
            "latency_s": resp.latency_s,
            "offline": resp.offline,
        }
        with self.ledger_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record) + "\n")
