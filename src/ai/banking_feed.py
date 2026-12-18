"""Isolated Corporate Connected Banking API client (lives strictly in src/ai/).

Architecture rules:
- Zero imports from src.engine or src.db (enforced by checks/lint_ai_boundary.py).
- Live connected-banking sync is intentionally disabled: Lemon reconciles uploaded bank
  statement CSV exports (HDFC, ICICI, SBI, Axis, Kotak, IDFC First) deterministically.
- Strictly blocks RBI Account Aggregator (AA) / Sahamati FIU roles for pure SaaS and
  enforces allowlisted HTTPS host validation for SSRF safety.
"""

from __future__ import annotations

import ipaddress
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlparse

from src.ai.gateway import _get_setting, _load_dotenv_values
from src.paths import get_resource_root
from src.schema import (
    ReconciliationException,
    SafeEndState,
    TriageBucket,
)

ROOT = get_resource_root()

LIVE_BANKING_FEED_ENABLED: bool = False

ALLOWED_BANKING_HOSTS = frozenset(
    {
        "api.decentro.tech",
        "in.staging.decentro.tech",
        "api.razorpay.com",
        "api.perfios.com",
    }
)
FORBIDDEN_AA_FRAGMENTS = ("rbi", "sahamati", "rebit", "aa.")


def _env_truthy(
    name: str,
    dotenv: dict[str, str],
    default: bool = False,
    *,
    explicit_env_path: bool = False,
) -> bool:
    raw = _get_setting(
        name, "", dotenv, explicit_env_path=explicit_env_path
    ).strip().lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


class BankingFeedClient:
    """Fail-closed HTTPS adapter; live sync is disabled and CSV-only reconciliation is used."""

    def __init__(
        self,
        *,
        base_url: str | None = None,
        offline_mode: bool | None = None,
        env_path: Path | None = None,
    ) -> None:
        dotenv = _load_dotenv_values(env_path)
        explicit_env = env_path is not None
        env_offline = _env_truthy(
            "LEMON_OFFLINE_MODE",
            dotenv,
            default=True,
            explicit_env_path=explicit_env,
        )
        self.offline_mode = env_offline if offline_mode is None else offline_mode
        self.api_key = _get_setting(
            "LEMON_BANKING_API_KEY", "", dotenv, explicit_env_path=explicit_env
        ).strip()
        self.api_secret = _get_setting(
            "LEMON_BANKING_API_SECRET", "", dotenv, explicit_env_path=explicit_env
        ).strip()
        raw_url = (
            base_url
            or _get_setting(
                "LEMON_BANKING_BASE_URL", "", dotenv, explicit_env_path=explicit_env
            )
        ).strip()
        self.base_url = raw_url or "https://api.decentro.tech"

    @property
    def is_live_configured(self) -> bool:
        return False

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
        """Validate provider host cleanly and always hard-block disabled live banking sync."""
        _ = execute_live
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
                        amount_diff=Decimal("0.00"),
                        narration=err,
                        metadata={"host": host},
                    )
                ],
            )

        return (
            "disabled",
            host,
            [
                ReconciliationException(
                    source="banking_feed",
                    code="LIVE_BANKING_SYNC_DISABLED",
                    severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                    bucket=TriageBucket.A,
                    amount_diff=Decimal("0.00"),
                    narration=(
                        "Live connected-banking sync is disabled. Upload your bank statement CSV "
                        "(HDFC, ICICI, SBI, Axis, Kotak, IDFC First) for exact reconciliation."
                    ),
                    metadata={"host": host, "account": account_masked},
                )
            ],
        )
