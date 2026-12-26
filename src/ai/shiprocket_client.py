"""Isolated Shiprocket External API REST client (strictly inside src/ai/).

MUST NEVER import src.engine or src.db.
Pinned exclusively to https://apiv2.shiprocket.in with short-lived in-memory bearer auth
and fail-closed offline protection.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import date
import json
from pathlib import Path
import time
from typing import Any

import httpx

from src.ai.gateway import _get_setting, _load_dotenv_values

SHIPROCKET_API_BASE = "https://apiv2.shiprocket.in"


class ShiprocketClient:
    """Fail-closed Shiprocket REST client for live orders, shipments, and COD remittances."""

    def __init__(
        self,
        *,
        email: str | None = None,
        password: str | None = None,
        offline_mode: bool | None = None,
        env_path: Path | None = None,
        transport: httpx.BaseTransport | None = None,
        sleep_fn: Callable[[int], None] | None = None,
    ) -> None:
        dotenv = _load_dotenv_values(env_path)
        explicit_env = env_path is not None
        self.email = (
            email
            if email is not None
            else _get_setting("SHIPROCKET_EMAIL", "", dotenv, explicit_env_path=explicit_env)
        ).strip()
        self.password = (
            password
            if password is not None
            else _get_setting("SHIPROCKET_PASSWORD", "", dotenv, explicit_env_path=explicit_env)
        ).strip()
        if offline_mode is None:
            env_offline = _get_setting(
                "LEMON_OFFLINE_MODE", "", dotenv, explicit_env_path=explicit_env
            ).strip()
            self.offline_mode = env_offline == "1" or not (self.email and self.password)
        else:
            self.offline_mode = offline_mode
        self._transport = transport
        self._sleep_fn: Callable[[int], None] = sleep_fn if sleep_fn is not None else time.sleep
        self._token: str = ""

    @property
    def configured(self) -> bool:
        return bool(self.email and self.password)

    def _build_client(self, timeout_s: int = 20) -> httpx.Client:
        kwargs: dict[str, Any] = {"timeout": timeout_s}
        if self._transport is not None:
            kwargs["transport"] = self._transport
        return httpx.Client(**kwargs)

    def authenticate(self) -> tuple[str, str]:
        """Exchange Shiprocket API user email & password for a bearer token held in memory only."""
        if self.offline_mode or not self.configured:
            return (
                "",
                "Shiprocket live connection is paused (offline mode is on or your Shiprocket API login is not saved yet).",
            )
        url = f"{SHIPROCKET_API_BASE}/v1/external/auth/login"
        try:
            with self._build_client() as client:
                resp = client.post(
                    url,
                    json={"email": self.email, "password": self.password},
                )
        except httpx.HTTPError as exc:
            return "", f"Could not reach Shiprocket ({type(exc).__name__}). Check your internet connection."
        if resp.status_code in {401, 403, 422}:
            return "", f"Shiprocket rejected your API email/password (HTTP {resp.status_code})."
        if resp.status_code >= 400:
            return "", f"Shiprocket login returned HTTP {resp.status_code}."
        try:
            parsed = json.loads(resp.text)
        except json.JSONDecodeError:
            return "", "Shiprocket login returned an unreadable non-JSON response."
        token = str(parsed.get("token") or "").strip() if isinstance(parsed, dict) else ""
        if not token:
            return "", "Shiprocket login succeeded without returning an access token."
        self._token = token
        return token, ""

    def _get_json(self, path: str, params: dict[str, Any] | None = None) -> tuple[dict[str, Any] | None, str]:
        token = self._token
        if not token:
            token, auth_err = self.authenticate()
            if auth_err or not token:
                return None, auth_err
        url = f"{SHIPROCKET_API_BASE}{path}"
        headers = {"Authorization": f"Bearer {token}"}
        try:
            with self._build_client() as client:
                resp = client.get(url, headers=headers, params=params or {})
                if resp.status_code == 401:
                    token, auth_err = self.authenticate()
                    if auth_err or not token:
                        return None, auth_err
                    resp = client.get(
                        url,
                        headers={"Authorization": f"Bearer {token}"},
                        params=params or {},
                    )
                for attempt in (1, 2, 3):
                    if resp.status_code != 429:
                        break
                    self._sleep_fn(attempt)
                    resp = client.get(
                        url,
                        headers={"Authorization": f"Bearer {token}"},
                        params=params or {},
                    )
        except httpx.HTTPError as exc:
            return None, f"Could not reach Shiprocket ({type(exc).__name__})."
        if resp.status_code in {401, 403}:
            return None, f"Shiprocket denied access (HTTP {resp.status_code})."
        if resp.status_code >= 400:
            return None, f"Shiprocket returned HTTP {resp.status_code}."
        try:
            parsed = json.loads(resp.text, parse_float=str)
        except json.JSONDecodeError:
            return None, "Shiprocket returned an unreadable non-JSON response."
        if not isinstance(parsed, dict):
            return None, "Shiprocket returned an unexpected payload shape."
        return parsed, ""

    def test_connection(self) -> tuple[bool, str]:
        """Verify Shiprocket API user login and order read access."""
        data, err = self._get_json("/v1/external/orders", {"per_page": 1, "page": 1})
        if err or data is None:
            return False, err
        return True, f"Connected live to Shiprocket ({self.email})."

    def fetch_order_detail(self, order_id: str | int) -> tuple[dict[str, Any] | None, str]:
        """Fetch single Shiprocket order detail (/v1/external/orders/show/{id}) for COD remittance."""
        clean_id = str(order_id or "").strip()
        if not clean_id:
            return None, "Missing Shiprocket order id."
        data, err = self._get_json(f"/v1/external/orders/show/{clean_id}")
        if err or data is None:
            return None, err
        inner = data.get("data")
        if isinstance(inner, dict):
            return inner, ""
        return data, ""

    def fetch_orders(
        self,
        *,
        start_date: date,
        end_date: date,
        per_page: int = 100,
        max_pages: int = 500,
        enrich_cod_details: bool = True,
    ) -> tuple[dict[str, Any], str]:
        """Fetch ALL Shiprocket orders for the requested date window (fail-closed if truncated)."""
        rows: list[dict[str, Any]] = []
        size = max(1, min(per_page, 100))
        limit = max(1, min(max_pages, 2000))
        completed = False
        for page in range(1, limit + 1):
            data, err = self._get_json(
                "/v1/external/orders",
                {
                    "from": start_date.isoformat(),
                    "to": end_date.isoformat(),
                    "per_page": size,
                    "page": page,
                },
            )
            if err or data is None:
                return {"data": []}, err
            batch = data.get("data")
            if not isinstance(batch, list):
                completed = True
                break
            valid_rows = [item for item in batch if isinstance(item, dict)]
            rows.extend(valid_rows)
            meta = data.get("meta")
            pagination = meta.get("pagination") if isinstance(meta, dict) else None
            total_pages = int(pagination.get("total_pages") or 0) if isinstance(pagination, dict) else 0
            if total_pages > 0:
                if page >= total_pages:
                    completed = True
                    break
            elif len(valid_rows) < size:
                completed = True
                break
        if not completed:
            return (
                {"data": []},
                f"Shiprocket returned more than {limit} pages ({len(rows)} orders fetched) for "
                f"{start_date.isoformat()} to {end_date.isoformat()}; refusing partial sync so totals are never understated.",
            )

        # Shiprocket's list endpoint omits remittance_utr / remittance_date; enrich COD rows via /show/{id}
        if enrich_cod_details:
            for row in rows:
                pm = str(row.get("payment_method") or row.get("payment_mode") or "").lower()
                is_cod = "cod" in pm or "cash" in pm
                has_remit = bool(
                    row.get("remittance_utr")
                    or row.get("cod_remitted_amount")
                    or row.get("remitted_amount")
                )
                sr_id = row.get("id")
                # The courier can only pay out what it delivered. Asking one by one about every
                # other order would take a big store minutes.
                is_delivered = "delivered" in str(row.get("status") or "").lower()
                if not (is_cod and is_delivered and not has_remit and sr_id):
                    continue
                detail, d_err = self.fetch_order_detail(sr_id)
                if d_err or not detail:
                    continue
                for field in (
                    "remittance_date",
                    "remittance_utr",
                    "remittance_status",
                    "cod_remitted_amount",
                    "remitted_amount",
                    "applied_weight_amount",
                    "freight_charges",
                ):
                    if detail.get(field) and not row.get(field):
                        row[field] = detail[field]
        return {"data": rows}, ""
