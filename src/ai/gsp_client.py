"""Isolated Official GSTN GSP API HTTPS Client (strictly inside src/ai/).

MUST NEVER import src.engine or src.db.
Never automates gst.gov.in UI, CAPTCHAs, or consumer portals. Only communicates with
strictly allowlisted licensed GSP HTTPS API hosts when live credentials exist; defaults
to Rs 0 offline GSP Sandbox simulation.
"""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

from src.ai.gateway import _get_setting, _load_dotenv_values
from src.schema import (
    GSPAuthMode,
    GSPReturnType,
    ReconciliationException,
    SafeEndState,
    TriageBucket,
)

ZERO = Decimal("0.00")

ALLOWED_GSP_HOSTS = frozenset(
    {
        "api.sandbox.co.in",
        "test-api.sandbox.co.in",
        "gstsandbox.charteredinfo.com",
        "api.mastersindia.co",
        "gsp.cleartax.in",
        "api.taxpro.co.in",
    }
)

GSP_OPERATION_PATHS: dict[GSPReturnType, str] = {
    GSPReturnType.IMS_SAVE: "/gst/compliance/tax-payer/ims/save",
    GSPReturnType.GSTR1: "/gst/compliance/tax-payer/gstrs/gstr-1/save",
    GSPReturnType.GSTR1A: "/gst/compliance/tax-payer/gstrs/gstr-1a/save",
    GSPReturnType.GSTR3B: "/gst/compliance/tax-payer/gstrs/gstr-3b/save",
}


class GSPClient:
    """Fail-closed licensed GSP HTTPS transport with offline Rs 0 Sandbox mode."""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        api_secret: str | None = None,
        base_url: str | None = None,
        offline_mode: bool | None = None,
        env_path: Path | None = None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        dotenv = _load_dotenv_values(env_path)
        explicit_env = env_path is not None
        self.api_key = (
            api_key
            if api_key is not None
            else _get_setting("GSP_API_KEY", "", dotenv, explicit_env_path=explicit_env)
        ).strip()
        self.api_secret = (
            api_secret
            if api_secret is not None
            else _get_setting(
                "GSP_API_SECRET", "", dotenv, explicit_env_path=explicit_env
            )
        ).strip()
        self.base_url = (
            base_url
            if base_url is not None
            else _get_setting(
                "GSP_BASE_URL",
                "https://test-api.sandbox.co.in",
                dotenv,
                explicit_env_path=explicit_env,
            )
        ).strip().rstrip("/")

        if offline_mode is None:
            env_offline = _get_setting(
                "LEMON_OFFLINE_MODE", "1", dotenv, explicit_env_path=explicit_env
            )
            self.offline_mode = env_offline == "1" or not bool(self.api_key)
        else:
            self.offline_mode = offline_mode
        self._transport = transport

    def _validate_base_url(self) -> tuple[str, str | None]:
        parsed = urlparse(self.base_url)
        host = (parsed.hostname or "").lower()
        if parsed.scheme != "https" or parsed.username or parsed.password or parsed.port is not None:
            return host, f"Blocked insecure or malformed GSP base URL '{self.base_url}'."
        if host not in ALLOWED_GSP_HOSTS:
            return host, (
                f"Blocked non-allowlisted GSP host '{host}'. Only licensed GSTN GSP hosts are permitted."
            )
        if parsed.path not in {"", "/"} or parsed.params or parsed.query or parsed.fragment:
            return host, f"Blocked unexpected path/query on GSP base URL '{self.base_url}'."
        return host, None

    def submit_return(
        self,
        *,
        return_type: GSPReturnType,
        taxpayer_gstin: str,
        return_period: str,
        auth_mode: GSPAuthMode,
        payload: dict[str, Any],
        execute_live: bool = False,
    ) -> tuple[str, str, str, list[ReconciliationException]]:
        """Submit or stage an IMS/GSTR-1/1A/3B payload via official GSP HTTPS API.

        Returns: (mode, gsp_host, reference_id, exceptions)
        """
        host, host_err = self._validate_base_url()
        exceptions: list[ReconciliationException] = []
        if host_err:
            exceptions.append(
                ReconciliationException(
                    source="gsp_client",
                    code="GSP_HOST_BLOCKED",
                    severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                    bucket=TriageBucket.A,
                    amount_diff=ZERO,
                    narration=host_err,
                )
            )
            return "blocked", host or "invalid", "", exceptions

        op_path = GSP_OPERATION_PATHS.get(return_type)
        if op_path is None:
            exceptions.append(
                ReconciliationException(
                    source="gsp_client",
                    code="UNSUPPORTED_GSP_OPERATION",
                    severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                    bucket=TriageBucket.A,
                    amount_diff=ZERO,
                    narration=f"Unsupported GSP operation '{return_type}'.",
                )
            )
            return "blocked", host, "", exceptions

        use_live = execute_live and not self.offline_mode and bool(self.api_key)
        if not use_live:
            sim_ref = f"ARN-SIM-{return_type.value.upper()}-{return_period}-{taxpayer_gstin[-4:]}"
            if execute_live:
                reason = "LEMON_OFFLINE_MODE=1" if self.offline_mode else "GSP_API_KEY missing"
                exceptions.append(
                    ReconciliationException(
                        source="gsp_client",
                        code="LIVE_GSP_CREDENTIALS_MISSING",
                        severity=SafeEndState.NEEDS_REVIEW,
                        bucket=TriageBucket.C,
                        amount_diff=ZERO,
                        narration=(
                            f"Live GSP submission was requested (execute_live=true) but skipped safely ({reason}); "
                            "returned Rs 0 offline GSP Sandbox simulation instead."
                        ),
                    )
                )
            return "offline_gsp_sandbox", host, sim_ref, exceptions

        url = f"https://{host}{op_path}"
        headers = {
            "Content-Type": "application/json",
            "x-api-key": self.api_key,
            "x-api-version": "2.0",
        }
        if self.api_secret:
            headers["x-api-secret"] = self.api_secret

        client_kwargs: dict[str, Any] = {"timeout": 15.0}
        if self._transport is not None:
            client_kwargs["transport"] = self._transport

        req_body = {
            "gstin": taxpayer_gstin,
            "ret_period": return_period,
            "auth_mode": auth_mode.value,
            "return_type": return_type.value,
            "data": payload,
        }

        with httpx.Client(**client_kwargs) as client:
            try:
                resp = client.post(url, headers=headers, json=req_body)
            except httpx.HTTPError as exc:
                exceptions.append(
                    ReconciliationException(
                        source="gsp_client",
                        code="GSP_HTTP_ERROR",
                        severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                        bucket=TriageBucket.A,
                        amount_diff=ZERO,
                        narration=f"HTTP connection error calling GSP {host}: {exc}",
                    )
                )
                return "blocked", host, "", exceptions

        if resp.status_code >= 400:
            exceptions.append(
                ReconciliationException(
                    source="gsp_client",
                    code="GSP_API_HTTP_ERROR",
                    severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                    bucket=TriageBucket.A,
                    amount_diff=ZERO,
                    narration=f"GSP {host} returned HTTP {resp.status_code} for {return_type.value}.",
                )
            )
            return "blocked", host, "", exceptions

        try:
            body = json.loads(resp.text)
        except json.JSONDecodeError:
            body = None

        if not isinstance(body, dict):
            exceptions.append(
                ReconciliationException(
                    source="gsp_client",
                    code="GSP_MALFORMED_RESPONSE",
                    severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                    bucket=TriageBucket.A,
                    amount_diff=ZERO,
                    narration=f"GSP {host} returned non-JSON HTTP {resp.status_code} response.",
                )
            )
            return "blocked", host, "", exceptions

        gsp_err = body.get("error") or body.get("errors")
        if gsp_err:
            exceptions.append(
                ReconciliationException(
                    source="gsp_client",
                    code="GSP_RETURN_REJECTED",
                    severity=SafeEndState.NEEDS_REVIEW,
                    bucket=TriageBucket.C,
                    amount_diff=ZERO,
                    narration=f"GSP {host} rejected {return_type.value}: {gsp_err}",
                )
            )
            return "blocked", host, "", exceptions

        data_obj = body.get("data")
        if not isinstance(data_obj, dict):
            exceptions.append(
                ReconciliationException(
                    source="gsp_client",
                    code="GSP_MALFORMED_RESPONSE",
                    severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                    bucket=TriageBucket.A,
                    amount_diff=ZERO,
                    narration=f"GSP {host} response missing valid 'data' object.",
                )
            )
            return "blocked", host, "", exceptions

        ref_id = str(
            data_obj.get("arn")
            or data_obj.get("reference_id")
            or body.get("transaction_id")
            or ""
        ).strip()
        if not ref_id:
            exceptions.append(
                ReconciliationException(
                    source="gsp_client",
                    code="GSP_MALFORMED_RESPONSE",
                    severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                    bucket=TriageBucket.A,
                    amount_diff=ZERO,
                    narration=f"GSP {host} response did not return an ARN or reference_id.",
                )
            )
            return "blocked", host, "", exceptions

        return "live_gsp_api", host, ref_id, exceptions
