"""Isolated Corporate Connected Banking API client (lives strictly in src/ai/).

Architecture rules:
- Zero imports from src.engine or src.db (enforced by checks/lint_ai_boundary.py).
- Only uses licensed corporate connected-banking middleware hosts (Decentro / RazorpayX / Perfios).
- Strictly blocks RBI Account Aggregator (AA) / Sahamati FIU roles for pure SaaS.
- Runs in Rs 0.00 offline simulation mode by default until live API keys are set in .env.
"""

from __future__ import annotations

import ipaddress
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

from src.ai.gateway import _get_setting, _load_dotenv_values
from src.schema import (
    ReconciliationException,
    SafeEndState,
    TriageBucket,
)

ROOT = Path(__file__).resolve().parents[2]

ALLOWED_BANKING_HOSTS = frozenset(
    {
        "api.decentro.tech",
        "in.staging.decentro.tech",
        "api.razorpay.com",
        "api.perfios.com",
    }
)
FORBIDDEN_AA_FRAGMENTS = ("rbi", "sahamati", "rebit", "aa.")


def _env_truthy(name: str, dotenv: dict[str, str], default: bool = False) -> bool:
    raw = _get_setting(name, "", dotenv).strip().lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


class BankingFeedClient:
    """Fail-closed HTTPS adapter for licensed Indian corporate connected banking feeds."""

    def __init__(
        self,
        *,
        base_url: str | None = None,
        offline_mode: bool | None = None,
    ) -> None:
        dotenv = _load_dotenv_values()
        env_offline = _env_truthy("LEMON_OFFLINE_MODE", dotenv, default=True)
        self.offline_mode = env_offline if offline_mode is None else offline_mode
        self.api_key = _get_setting("LEMON_BANKING_API_KEY", "", dotenv).strip()
        self.api_secret = _get_setting("LEMON_BANKING_API_SECRET", "", dotenv).strip()
        raw_url = (base_url or _get_setting("LEMON_BANKING_BASE_URL", "", dotenv)).strip()
        self.base_url = raw_url or "https://api.decentro.tech"

    @property
    def is_live_configured(self) -> bool:
        return (
            not self.offline_mode
            and bool(self.api_key)
            and bool(self.api_secret)
            and self.validate_base_url()[1] is None
        )

    def validate_base_url(self) -> tuple[str, str | None]:
        """Enforce HTTPS, allowlisted connected-banking hosts, and block RBI AA / SSRF targets."""
        url_str = (
            self.base_url
            if "://" in self.base_url
            else f"https://{self.base_url}"
        )
        parsed = urlparse(url_str)
        host = (parsed.hostname or "").strip().lower()
        if (
            parsed.scheme != "https"
            or not host
            or parsed.username is not None
            or parsed.password is not None
            or parsed.port is not None
            or parsed.params
            or parsed.query
            or parsed.fragment
            or (parsed.path and parsed.path != "/")
        ):
            return host, (
                f"Connected banking endpoint '{self.base_url}' must be a clean HTTPS host origin with zero path/port/query."
            )
        try:
            ipaddress.ip_address(host)
            return host, f"Direct IP address '{host}' is blocked for SSRF safety."
        except ValueError:
            pass

        if any(frag in host for frag in FORBIDDEN_AA_FRAGMENTS):
            return host, (
                f"Host '{host}' appears to be an RBI Account Aggregator / FIU endpoint, which is restricted to regulated FIUs."
            )

        if host not in ALLOWED_BANKING_HOSTS:
            return host, (
                f"Banking host '{host}' is not an allowlisted corporate connected-banking provider."
            )
        return host, None

    def fetch_statement_or_simulate(
        self,
        *,
        account_masked: str,
        execute_live: bool = False,
    ) -> tuple[str, str, list[ReconciliationException]]:
        """Validate provider host cleanly and return execution mode without leaking secrets."""
        host, err = self.validate_base_url()
        if err:
            return (
                "blocked",
                host,
                [
                    ReconciliationException(
                        source="banking_feed",
                        code="INVALID_BANKING_PROVIDER_HOST",
                        severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                        bucket=TriageBucket.A,
                        amount_diff="0.00",
                        narration=err,
                        metadata={"host": host},
                    )
                ],
            )

        if not execute_live or not self.is_live_configured:
            warnings: list[ReconciliationException] = []
            if execute_live and not self.is_live_configured:
                warnings.append(
                    ReconciliationException(
                        source="banking_feed",
                        code="LIVE_BANKING_CREDENTIALS_MISSING",
                        severity=SafeEndState.NEEDS_REVIEW,
                        bucket=TriageBucket.C,
                        amount_diff="0.00",
                        narration=(
                            "Live connected-banking keys are not configured in .env; fell back safely to Rs 0.00 offline sandbox mode."
                        ),
                        metadata={"host": host, "account": account_masked},
                    )
                )
            return "offline_corporate_banking_sandbox", host, warnings

        # Live HTTPS handshake (fail-closed on HTTP/JSON errors)
        try:
            with httpx.Client(timeout=15.0) as client:
                resp = client.get(
                    f"https://{host}/v2/banking/account/statement",
                    headers={
                        "client_id": self.api_key,
                        "client_secret": self.api_secret,
                    },
                    params={"account_number": account_masked},
                )
            if resp.status_code >= 400:
                return (
                    "blocked",
                    host,
                    [
                        ReconciliationException(
                            source="banking_feed",
                            code="BANKING_API_HTTP_ERROR",
                            severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                            bucket=TriageBucket.A,
                            amount_diff="0.00",
                            narration=f"Connected banking provider returned HTTP {resp.status_code}.",
                            metadata={"host": host},
                        )
                    ],
                )
            data: Any = resp.json()
            if not isinstance(data, dict):
                raise ValueError("Invalid JSON object from connected banking endpoint")
        except Exception as exc:
            return (
                "blocked",
                host,
                [
                    ReconciliationException(
                        source="banking_feed",
                        code="BANKING_API_MALFORMED_RESPONSE",
                        severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                        bucket=TriageBucket.A,
                        amount_diff="0.00",
                        narration=f"Connected banking fetch failed cleanly: {str(exc)[:180]}",
                        metadata={"host": host},
                    )
                ],
            )

        return "live_corporate_banking", host, []
