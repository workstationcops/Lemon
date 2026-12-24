"""Isolated Razorpay Settlement Recon REST client (strictly inside src/ai/).

MUST NEVER import src.engine or src.db.
Pinned exclusively to https://api.razorpay.com with HTTP Basic Auth (Key ID + Key Secret)
and fail-closed offline protection.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx

from src.ai.gateway import _get_setting, _load_dotenv_values

RAZORPAY_API_BASE = "https://api.razorpay.com"


class RazorpayClient:
    """Fail-closed Razorpay REST client for live Settlement Reconciliation."""

    def __init__(
        self,
        *,
        key_id: str | None = None,
        key_secret: str | None = None,
        offline_mode: bool | None = None,
        env_path: Path | None = None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        dotenv = _load_dotenv_values(env_path)
        explicit_env = env_path is not None
        self.key_id = (
            key_id
            if key_id is not None
            else _get_setting("RAZORPAY_KEY_ID", "", dotenv, explicit_env_path=explicit_env)
        ).strip()
        self.key_secret = (
            key_secret
            if key_secret is not None
            else _get_setting("RAZORPAY_KEY_SECRET", "", dotenv, explicit_env_path=explicit_env)
        ).strip()
        if offline_mode is None:
            env_offline = _get_setting(
                "LEMON_OFFLINE_MODE", "", dotenv, explicit_env_path=explicit_env
            ).strip()
            self.offline_mode = env_offline == "1" or not (self.key_id and self.key_secret)
        else:
            self.offline_mode = offline_mode
        self._transport = transport

    @property
    def configured(self) -> bool:
        return bool(self.key_id and self.key_secret)

    def _build_client(self, timeout_s: int = 20) -> httpx.Client:
        kwargs: dict[str, Any] = {
            "timeout": timeout_s,
            "auth": (self.key_id, self.key_secret),
        }
        if self._transport is not None:
            kwargs["transport"] = self._transport
        return httpx.Client(**kwargs)

    def _get_json(self, path: str, params: dict[str, Any] | None = None) -> tuple[dict[str, Any] | None, str]:
        if self.offline_mode or not self.configured:
            return (
                None,
                "Razorpay live connection is paused (offline mode is on or your Razorpay API keys are not saved yet).",
            )
        url = f"{RAZORPAY_API_BASE}{path}"
        try:
            with self._build_client() as client:
                resp = client.get(url, params=params or {})
        except httpx.HTTPError as exc:
            return None, f"Could not reach Razorpay ({type(exc).__name__}). Check your internet connection."
        if resp.status_code in {401, 403}:
            return None, f"Razorpay rejected your Key ID / Secret (HTTP {resp.status_code})."
        if resp.status_code >= 400:
            return None, f"Razorpay returned HTTP {resp.status_code}."
        try:
            parsed = json.loads(resp.text, parse_float=str)
        except json.JSONDecodeError:
            return None, "Razorpay returned an unreadable non-JSON response."
        if not isinstance(parsed, dict):
            return None, "Razorpay returned an unexpected payload shape."
        return parsed, ""

    def test_connection(self) -> tuple[bool, str]:
        """Verify Razorpay API keys via lightweight GET /v1/settlements?count=1."""
        data, err = self._get_json("/v1/settlements", {"count": 1})
        if err or data is None:
            return False, err
        return True, f"Connected live to Razorpay ({self.key_id[:8]}…)."

    def fetch_recon_month(
        self,
        *,
        year: int,
        month: int,
        page_size: int = 1000,
        max_pages: int = 200,
    ) -> tuple[dict[str, Any], str]:
        """Fetch ALL settlement recon items for a given YYYY/M month (fail-closed if truncated)."""
        if not (2017 <= year <= 2100 and 1 <= month <= 12):
            return {"items": []}, f"Invalid Razorpay reconciliation period {month:02d}/{year}."
        items: list[dict[str, Any]] = []
        skip = 0
        count = max(1, min(page_size, 1000))
        limit = max(1, min(max_pages, 1000))
        completed = False
        for _ in range(limit):
            data, err = self._get_json(
                "/v1/settlements/recon/combined",
                {"year": year, "month": month, "count": count, "skip": skip},
            )
            if err or data is None:
                return {"items": []}, err
            batch = data.get("items")
            if not isinstance(batch, list):
                completed = True
                break
            valid_rows = [row for row in batch if isinstance(row, dict)]
            items.extend(valid_rows)
            if len(valid_rows) < count:
                completed = True
                break
            skip += len(valid_rows)
        if not completed:
            return (
                {"items": []},
                f"Razorpay returned more than {limit} pages ({len(items)} items) for "
                f"{month:02d}/{year}; refusing partial sync so payouts are never understated.",
            )
        return {"entity": "collection", "count": len(items), "items": items}, ""
