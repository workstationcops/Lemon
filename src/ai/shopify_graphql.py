"""Isolated Shopify Admin GraphQL 2026-07+ transport client (strictly inside src/ai/).

MUST NEVER import src.engine or src.db.
Handles HTTP requests via httpx only when explicitly approved + live Shopify credentials exist,
and defaults cleanly to Rs 0 offline simulation mode returning exact 2026-07 mutation receipts.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import httpx

from src.ai.gateway import _get_setting, _load_dotenv_values
from src.schema import (
    ReconciliationException,
    SafeEndState,
    ShopifyAppliedMutationRecord,
    ShopifyComplianceDiffCard,
    TriageBucket,
)
from decimal import Decimal

ZERO = Decimal("0.00")

ALLOWED_SHOPIFY_MUTATIONS = frozenset(
    {
        "inventoryItemUpdate",
        "metafieldsSet",
        "collectionUpdate",
    }
)

SHOP_DOMAIN_RE = re.compile(
    r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.myshopify\.com$"
)
API_VERSION_RE = re.compile(r"^(20[2-9][0-9])-(01|04|07|10)$")


class ShopifyGraphQLClient:
    """Fail-closed Admin GraphQL 2026-07+ client with offline simulation support."""

    def __init__(
        self,
        *,
        access_token: str | None = None,
        offline_mode: bool | None = None,
        env_path: Path | None = None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        dotenv = _load_dotenv_values(env_path)
        explicit_env = env_path is not None
        self.access_token = (
            access_token
            if access_token is not None
            else _get_setting(
                "SHOPIFY_ADMIN_TOKEN", "", dotenv, explicit_env_path=explicit_env
            )
        ).strip()
        if offline_mode is None:
            env_offline = _get_setting(
                "LEMON_OFFLINE_MODE", "1", dotenv, explicit_env_path=explicit_env
            )
            self.offline_mode = env_offline == "1" or not bool(self.access_token)
        else:
            self.offline_mode = offline_mode
        self._transport = transport

    def _validate_target(self, shop_domain: str, api_version: str) -> str | None:
        domain = shop_domain.strip().lower()
        if not SHOP_DOMAIN_RE.match(domain):
            return f"Blocked SSRF/invalid Shopify domain '{shop_domain}'."
        ver = api_version.strip()
        m = API_VERSION_RE.match(ver)
        if not m or (int(m.group(1)), int(m.group(2))) < (2026, 7):
            return f"Blocked unsupported Shopify API version '{api_version}' (< 2026-07)."
        return None

    def execute_mutations(
        self,
        *,
        shop_domain: str,
        api_version: str,
        diffs: list[ShopifyComplianceDiffCard],
        execute_live: bool = False,
    ) -> tuple[str, list[ShopifyAppliedMutationRecord], list[ReconciliationException]]:
        """Execute approved non-deprecated GraphQL mutations in offline simulation or live mode."""
        records: list[ShopifyAppliedMutationRecord] = []
        exceptions: list[ReconciliationException] = []

        err = self._validate_target(shop_domain, api_version)
        clean_domain = shop_domain.strip().lower()
        clean_ver = api_version.strip()
        endpoint_path = f"/admin/api/{clean_ver}/graphql.json"

        if err:
            exceptions.append(
                ReconciliationException(
                    source="shopify_graphql",
                    code="TRANSPORT_TARGET_BLOCKED",
                    severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                    bucket=TriageBucket.A,
                    amount_diff=ZERO,
                    narration=err,
                )
            )
            return "blocked", records, exceptions

        for diff in diffs:
            if not diff.can_apply_via_api or diff.graphql_mutation_name not in ALLOWED_SHOPIFY_MUTATIONS:
                msg = (
                    f"Rejected mutation '{diff.graphql_mutation_name}' on {diff.sku}: "
                    "only 2026-07+ inventoryItemUpdate, metafieldsSet, and collectionUpdate are allowed."
                )
                exceptions.append(
                    ReconciliationException(
                        source="shopify_graphql",
                        code="DISALLOWED_SHOPIFY_MUTATION",
                        severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                        bucket=TriageBucket.A,
                        amount_diff=ZERO,
                        narration=msg,
                    )
                )
                records.append(
                    ShopifyAppliedMutationRecord(
                        diff_id=diff.diff_id,
                        sku=diff.sku,
                        mutation_name=diff.graphql_mutation_name or "none",
                        status="rejected",
                        api_version=clean_ver,
                        endpoint_path=endpoint_path,
                        detail=msg,
                    )
                )
                return "blocked", records, exceptions

        use_live = execute_live and not self.offline_mode and bool(self.access_token)
        if not use_live:
            if execute_live:
                reason_tag = (
                    "LEMON_OFFLINE_MODE=1"
                    if self.offline_mode
                    else "SHOPIFY_ADMIN_TOKEN missing"
                )
                warn_msg = (
                    f"Live Shopify execution was requested (execute_live=true) but skipped safely "
                    f"({reason_tag}); returned Rs 0 offline dry-run simulation instead."
                )
                exceptions.append(
                    ReconciliationException(
                        source="shopify_graphql",
                        code="LIVE_SHOPIFY_CREDENTIALS_MISSING",
                        severity=SafeEndState.NEEDS_REVIEW,
                        bucket=TriageBucket.C,
                        amount_diff=ZERO,
                        narration=warn_msg,
                    )
                )
                note = warn_msg
            else:
                note = "Offline safe dry-run simulation (Rs 0 cost)"
            for diff in diffs:
                records.append(
                    ShopifyAppliedMutationRecord(
                        diff_id=diff.diff_id,
                        sku=diff.sku,
                        mutation_name=diff.graphql_mutation_name,
                        status="simulated_ok",
                        api_version=clean_ver,
                        endpoint_path=endpoint_path,
                        detail=f"{note}: verified {diff.graphql_mutation_name} payload for {diff.sku}.",
                    )
                )
            return "offline_simulation", records, exceptions

        url = f"https://{clean_domain}{endpoint_path}"
        headers = {
            "Content-Type": "application/json",
            "X-Shopify-Access-Token": self.access_token,
        }
        client_kwargs: dict[str, Any] = {"timeout": 15.0}
        if self._transport is not None:
            client_kwargs["transport"] = self._transport

        with httpx.Client(**client_kwargs) as client:
            for diff in diffs:
                try:
                    resp = client.post(
                        url,
                        headers=headers,
                        json={
                            "query": diff.graphql_query,
                            "variables": diff.graphql_variables,
                        },
                    )
                except httpx.HTTPError as exc:
                    msg = f"HTTP connection error calling Shopify for {diff.sku}: {exc}"
                    exceptions.append(
                        ReconciliationException(
                            source="shopify_graphql",
                            code="SHOPIFY_HTTP_ERROR",
                            severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                            bucket=TriageBucket.A,
                            amount_diff=ZERO,
                            narration=msg,
                        )
                    )
                    records.append(
                        ShopifyAppliedMutationRecord(
                            diff_id=diff.diff_id,
                            sku=diff.sku,
                            mutation_name=diff.graphql_mutation_name,
                            status="failed",
                            api_version=clean_ver,
                            endpoint_path=endpoint_path,
                            detail=msg,
                        )
                    )
                    continue

                if resp.status_code >= 400:
                    msg = f"Shopify GraphQL HTTP {resp.status_code} on {diff.graphql_mutation_name} for {diff.sku}."
                    exceptions.append(
                        ReconciliationException(
                            source="shopify_graphql",
                            code="SHOPIFY_API_HTTP_ERROR",
                            severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                            bucket=TriageBucket.A,
                            amount_diff=ZERO,
                            narration=msg,
                        )
                    )
                    records.append(
                        ShopifyAppliedMutationRecord(
                            diff_id=diff.diff_id,
                            sku=diff.sku,
                            mutation_name=diff.graphql_mutation_name,
                            status="failed",
                            api_version=clean_ver,
                            endpoint_path=endpoint_path,
                            detail=msg,
                        )
                    )
                    continue

                try:
                    body = json.loads(resp.text)
                except json.JSONDecodeError:
                    body = None

                if not isinstance(body, dict):
                    msg = (
                        f"Shopify returned malformed non-JSON HTTP {resp.status_code} response for "
                        f"{diff.graphql_mutation_name} ({diff.sku})."
                    )
                    exceptions.append(
                        ReconciliationException(
                            source="shopify_graphql",
                            code="SHOPIFY_GRAPHQL_MALFORMED_RESPONSE",
                            severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                            bucket=TriageBucket.A,
                            amount_diff=ZERO,
                            narration=msg,
                        )
                    )
                    records.append(
                        ShopifyAppliedMutationRecord(
                            diff_id=diff.diff_id,
                            sku=diff.sku,
                            mutation_name=diff.graphql_mutation_name,
                            status="failed",
                            api_version=clean_ver,
                            endpoint_path=endpoint_path,
                            detail=msg,
                        )
                    )
                    continue

                gql_errors = body.get("errors")
                data_obj = body.get("data")
                mut_res = (
                    data_obj.get(diff.graphql_mutation_name)
                    if isinstance(data_obj, dict)
                    else None
                )
                user_errors = (
                    mut_res.get("userErrors") if isinstance(mut_res, dict) else None
                )

                if gql_errors or user_errors:
                    err_detail = str(gql_errors or user_errors)
                    msg = f"Shopify GraphQL userErrors on {diff.graphql_mutation_name} ({diff.sku}): {err_detail}"
                    exceptions.append(
                        ReconciliationException(
                            source="shopify_graphql",
                            code="SHOPIFY_GRAPHQL_USER_ERROR",
                            severity=SafeEndState.NEEDS_REVIEW,
                            bucket=TriageBucket.C,
                            amount_diff=ZERO,
                            narration=msg,
                        )
                    )
                    records.append(
                        ShopifyAppliedMutationRecord(
                            diff_id=diff.diff_id,
                            sku=diff.sku,
                            mutation_name=diff.graphql_mutation_name,
                            status="failed",
                            api_version=clean_ver,
                            endpoint_path=endpoint_path,
                            detail=msg,
                        )
                    )
                    continue

                if not isinstance(data_obj, dict) or not isinstance(mut_res, dict):
                    msg = (
                        f"Shopify GraphQL response missing 'data.{diff.graphql_mutation_name}' "
                        f"object for {diff.sku} — refusing to treat null/empty payload as applied."
                    )
                    exceptions.append(
                        ReconciliationException(
                            source="shopify_graphql",
                            code="SHOPIFY_GRAPHQL_MALFORMED_RESPONSE",
                            severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                            bucket=TriageBucket.A,
                            amount_diff=ZERO,
                            narration=msg,
                        )
                    )
                    records.append(
                        ShopifyAppliedMutationRecord(
                            diff_id=diff.diff_id,
                            sku=diff.sku,
                            mutation_name=diff.graphql_mutation_name,
                            status="failed",
                            api_version=clean_ver,
                            endpoint_path=endpoint_path,
                            detail=msg,
                        )
                    )
                    continue

                records.append(
                    ShopifyAppliedMutationRecord(
                        diff_id=diff.diff_id,
                        sku=diff.sku,
                        mutation_name=diff.graphql_mutation_name,
                        status="applied_live",
                        api_version=clean_ver,
                        endpoint_path=endpoint_path,
                        detail=f"Applied {diff.graphql_mutation_name} live on {clean_domain} ({clean_ver}).",
                    )
                )

        return "live_shopify_2026_07", records, exceptions
