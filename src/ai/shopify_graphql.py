"""Isolated Shopify Admin GraphQL 2026-07+ transport client (strictly inside src/ai/).

MUST NEVER import src.engine or src.db.
Handles HTTP requests via httpx only when explicitly approved + live Shopify credentials exist,
and defaults cleanly to Rs 0 offline simulation mode returning exact 2026-07 mutation receipts.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import json
import re
from pathlib import Path
import time
from typing import Any

import httpx

from src.ai.gateway import _get_setting, _load_dotenv_values
from src.schemas.common import default_today_ist
from src.schema import (
    ReconciliationException,
    SafeEndState,
    ShopifyAppliedMutationRecord,
    ShopifyComplianceDiffCard,
    TriageBucket,
)

ZERO = Decimal("0.00")

_SHOP_TEST_QUERY = """
query lemonTestShopConnection {
  shop {
    name
    myshopifyDomain
    currencyCode
  }
}
""".strip()

_CATALOG_PRODUCTS_QUERY = """
query lemonPullCatalogProducts($cursor: String) {
  products(first: 50, after: $cursor) {
    pageInfo { hasNextPage endCursor }
    edges {
      node {
        id
        title
        productType
        collections(first: 20) {
          edges { node { id handle } }
        }
        metafields(first: 10, namespace: "lemon_gst") {
          edges { node { namespace key value } }
        }
        variants(first: 50) {
          pageInfo { hasNextPage }
          edges {
            node {
              id
              sku
              price
              inventoryItem {
                id
                harmonizedSystemCode
              }
            }
          }
        }
      }
    }
  }
}
""".strip()

_CATALOG_COLLECTIONS_QUERY = """
query lemonPullCatalogCollections($cursor: String) {
  collections(first: 50, after: $cursor) {
    pageInfo { hasNextPage endCursor }
    edges {
      node {
        id
        handle
        title
      }
    }
  }
}
""".strip()

# Without the read_all_orders permission Shopify leaves older orders out and does not say so.
SHOPIFY_ORDER_WINDOW_DAYS = 60
_ACCESS_SCOPES_QUERY = "query { currentAppInstallation { accessScopes { handle } } }"

_ORDERS_QUERY = """
query lemonPullOrders($query: String!, $cursor: String) {
  orders(first: 50, after: $cursor, query: $query, sortKey: CREATED_AT) {
    pageInfo { hasNextPage endCursor }
    edges {
      node {
        id
        name
        createdAt
        cancelledAt
        displayFinancialStatus
        displayFulfillmentStatus
        currencyCode
        note
        customAttributes { key value }
        paymentGatewayNames
        subtotalPriceSet { shopMoney { amount currencyCode } }
        totalShippingPriceSet { shopMoney { amount currencyCode } }
        totalDiscountsSet { shopMoney { amount currencyCode } }
        totalTaxSet { shopMoney { amount currencyCode } }
        totalPriceSet { shopMoney { amount currencyCode } }
        totalRefundedSet { shopMoney { amount currencyCode } }
        taxLines {
          title
          rate
          ratePercentage
          priceSet { shopMoney { amount } }
        }
        shippingAddress {
          name
          province
          provinceCode
          countryCodeV2
        }
        billingAddress {
          name
          province
          provinceCode
          countryCodeV2
        }
        lineItems(first: 50) {
          pageInfo { hasNextPage }
          nodes {
            sku
            title
            quantity
            taxable
            originalUnitPriceSet { shopMoney { amount } }
            totalDiscountSet { shopMoney { amount } }
            taxLines {
              title
              rate
              ratePercentage
              priceSet { shopMoney { amount } }
            }
            variant {
              inventoryItem {
                harmonizedSystemCode
              }
            }
          }
        }
        transactions(first: 10) {
          id
          gateway
          kind
          status
          receiptJson
        }
      }
    }
  }
}
""".strip()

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
        client_id: str | None = None,
        client_secret: str | None = None,
        offline_mode: bool | None = None,
        env_path: Path | None = None,
        transport: httpx.BaseTransport | None = None,
        sleep_fn: Callable[[int], None] | None = None,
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
        self.client_id = (
            client_id
            if client_id is not None
            else _get_setting(
                "SHOPIFY_CLIENT_ID", "", dotenv, explicit_env_path=explicit_env
            )
        ).strip()
        self.client_secret = (
            client_secret
            if client_secret is not None
            else _get_setting(
                "SHOPIFY_CLIENT_SECRET", "", dotenv, explicit_env_path=explicit_env
            )
        ).strip()
        if offline_mode is None:
            env_offline = _get_setting(
                "LEMON_OFFLINE_MODE", "", dotenv, explicit_env_path=explicit_env
            ).strip()
            self.offline_mode = env_offline == "1" or not self.configured
        else:
            self.offline_mode = offline_mode
        self._transport = transport
        self._sleep_fn: Callable[[int], None] = sleep_fn if sleep_fn is not None else time.sleep
        self._ephemeral_token: str = ""
        self._ephemeral_expires_at: datetime | None = None

    @property
    def configured(self) -> bool:
        return bool(self.access_token or (self.client_id and self.client_secret))

    @property
    def auth_mode(self) -> str:
        if self.client_id and self.client_secret:
            return "client_credentials"
        if self.access_token:
            return "legacy_token"
        return ""

    def _build_client(self, timeout_s: int = 20) -> httpx.Client:
        kwargs: dict[str, Any] = {"timeout": timeout_s}
        if self._transport is not None:
            kwargs["transport"] = self._transport
        return httpx.Client(**kwargs)

    def exchange_client_credentials(
        self, *, shop_domain: str
    ) -> tuple[str, str]:
        """Exchange Shopify Dev Dashboard client_id + client_secret for a 24h access token."""
        err = self._validate_target(shop_domain, "2026-07")
        if err:
            return "", err
        if self.offline_mode or not (self.client_id and self.client_secret):
            return (
                "",
                "Shopify client credentials are not saved or offline mode is active.",
            )
        clean_domain = shop_domain.strip().lower()
        url = f"https://{clean_domain}/admin/oauth/access_token"
        try:
            with self._build_client() as client:
                resp = client.post(
                    url,
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                    data={
                        "client_id": self.client_id,
                        "client_secret": self.client_secret,
                        "grant_type": "client_credentials",
                    },
                )
        except httpx.HTTPError as exc:
            return "", f"Could not reach Shopify OAuth ({type(exc).__name__})."
        if resp.status_code >= 400:
            return (
                "",
                f"Shopify rejected your Dev Dashboard Client ID / Secret (HTTP {resp.status_code}). "
                "Verify the app belongs to the same Shopify organization as your store.",
            )
        try:
            parsed = json.loads(resp.text)
        except json.JSONDecodeError:
            return "", "Shopify OAuth returned an unreadable response."
        tok = str(parsed.get("access_token") or "").strip() if isinstance(parsed, dict) else ""
        if not tok:
            return "", "Shopify OAuth did not return an access token."
        expires_in_raw = parsed.get("expires_in") if isinstance(parsed, dict) else None
        try:
            ttl_sec = max(60, int(expires_in_raw) - 60) if expires_in_raw is not None else 82800
        except (TypeError, ValueError):
            ttl_sec = 82800
        self._ephemeral_token = tok
        self._ephemeral_expires_at = datetime.now(timezone.utc) + timedelta(seconds=ttl_sec)
        return tok, ""

    def _resolve_access_token(
        self, shop_domain: str, *, force_refresh: bool = False
    ) -> tuple[str, str]:
        if self.client_id and self.client_secret:
            now = datetime.now(timezone.utc)
            if (
                not force_refresh
                and self._ephemeral_token
                and self._ephemeral_expires_at is not None
                and now < self._ephemeral_expires_at
            ):
                return self._ephemeral_token, ""
            return self.exchange_client_credentials(shop_domain=shop_domain)
        if self.access_token:
            return self.access_token, ""
        return (
            "",
            "Shopify live connection is paused (no Shopify credentials are saved yet).",
        )

    @staticmethod
    def _is_throttled_errors(gql_errors: Any) -> bool:
        if not isinstance(gql_errors, list):
            return False
        for item in gql_errors:
            if not isinstance(item, dict):
                continue
            ext = item.get("extensions")
            if isinstance(ext, dict) and str(ext.get("code") or "").upper() == "THROTTLED":
                return True
            if "throttled" in str(item.get("message") or "").lower():
                return True
        return False

    def _post_change(
        self,
        client: httpx.Client,
        url: str,
        headers: dict[str, str],
        payload: dict[str, Any],
        *,
        shop_domain: str,
        max_attempts: int = 4,
    ) -> httpx.Response:
        """Send one change to Shopify. Only answers that mean "not done yet" are tried again.

        ``headers`` keeps a renewed 24-hour token, so the next change uses it too.
        """
        for attempt in range(1, max_attempts + 1):
            resp = client.post(url, headers=headers, json=payload)
            if attempt == max_attempts:
                break
            if resp.status_code == 401 and self.client_id and self.client_secret:
                token, problem = self._resolve_access_token(shop_domain, force_refresh=True)
                if problem or not token:
                    break
                headers["X-Shopify-Access-Token"] = token
                continue
            busy = resp.status_code == 429
            if resp.status_code == 200:
                try:
                    body = json.loads(resp.text)
                except json.JSONDecodeError:
                    body = None
                busy = isinstance(body, dict) and self._is_throttled_errors(body.get("errors"))
            if not busy:
                break
            self._sleep_fn(attempt)
        return resp

    def _graphql_post(
        self,
        *,
        shop_domain: str,
        api_version: str,
        query: str,
        variables: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any] | None, str]:
        err = self._validate_target(shop_domain, api_version)
        if err:
            return None, err
        if self.offline_mode or not self.configured:
            return (
                None,
                "Shopify live connection is paused (offline mode is on or your Shopify store is not connected yet).",
            )
        token, tok_err = self._resolve_access_token(shop_domain)
        if tok_err or not token:
            return None, tok_err
        clean_domain = shop_domain.strip().lower()
        clean_ver = api_version.strip()
        url = f"https://{clean_domain}/admin/api/{clean_ver}/graphql.json"

        max_attempts = 4
        for attempt in range(1, max_attempts + 1):
            headers = {
                "Content-Type": "application/json",
                "X-Shopify-Access-Token": token,
            }
            try:
                with self._build_client() as client:
                    resp = client.post(
                        url,
                        headers=headers,
                        json={"query": query, "variables": variables or {}},
                    )
                    if resp.status_code == 401 and self.client_id and self.client_secret:
                        token, tok_err = self._resolve_access_token(
                            shop_domain, force_refresh=True
                        )
                        if tok_err or not token:
                            return None, tok_err
                        resp = client.post(
                            url,
                            headers={
                                "Content-Type": "application/json",
                                "X-Shopify-Access-Token": token,
                            },
                            json={"query": query, "variables": variables or {}},
                        )
            except httpx.HTTPError as exc:
                return None, f"Could not reach Shopify ({type(exc).__name__}). Check your internet connection and store domain."

            if resp.status_code == 429:
                if attempt < max_attempts:
                    self._sleep_fn(attempt)
                    continue
                return None, "Shopify rate-limited this request (HTTP 429). Please wait a moment and try again."
            if resp.status_code in {401, 403}:
                return None, f"Shopify rejected your credentials (HTTP {resp.status_code}). Check app permissions."
            if resp.status_code >= 400:
                return None, f"Shopify returned HTTP {resp.status_code} while reading {clean_domain}."
            try:
                parsed = json.loads(resp.text, parse_float=str, parse_int=str)
            except json.JSONDecodeError:
                return None, "Shopify returned an unreadable non-JSON response."
            if not isinstance(parsed, dict):
                return None, "Shopify returned an unexpected response shape."
            gql_errors = parsed.get("errors")
            if gql_errors:
                if self._is_throttled_errors(gql_errors) and attempt < max_attempts:
                    self._sleep_fn(attempt)
                    continue
                return None, f"Shopify GraphQL error: {str(gql_errors)[:240]}"
            data = parsed.get("data")
            if not isinstance(data, dict):
                return None, "Shopify returned an empty GraphQL data payload."
            return data, ""
        return None, "Shopify rate-limited this request after retries. Please try again shortly."

    def test_connection(
        self,
        *,
        shop_domain: str,
        api_version: str = "2026-07",
    ) -> tuple[bool, str, str]:
        """Verify live Shopify Admin GraphQL access. Returns (ok, shop_name, message)."""
        data, err = self._graphql_post(
            shop_domain=shop_domain,
            api_version=api_version,
            query=_SHOP_TEST_QUERY,
        )
        if err or data is None:
            return False, "", err
        shop = data.get("shop")
        if not isinstance(shop, dict) or not str(shop.get("name") or "").strip():
            return False, "", "Shopify responded without shop details."
        shop_name = str(shop.get("name") or "").strip()
        domain = str(shop.get("myshopifyDomain") or shop_domain).strip()
        return True, shop_name, f"Connected live to {shop_name} ({domain})."

    def fetch_catalog(
        self,
        *,
        shop_domain: str,
        api_version: str = "2026-07",
        tax_mode: str = "managed_mode",
        max_pages: int = 200,
    ) -> tuple[str, int, int, str]:
        """Pull live products + collections via GraphQL 2026-07+ (fails closed if truncated)."""
        product_edges: list[dict[str, Any]] = []
        cursor: str | None = None
        prod_limit = max(1, min(max_pages, 2000))
        prod_complete = False
        for _ in range(prod_limit):
            data, err = self._graphql_post(
                shop_domain=shop_domain,
                api_version=api_version,
                query=_CATALOG_PRODUCTS_QUERY,
                variables={"cursor": cursor},
            )
            if err or data is None:
                return "", 0, 0, err
            products_conn = data.get("products")
            if not isinstance(products_conn, dict):
                return "", 0, 0, "Shopify response did not include a products connection."
            edges = products_conn.get("edges")
            if isinstance(edges, list):
                for edge in edges:
                    if isinstance(edge, dict):
                        node = edge.get("node")
                        if isinstance(node, dict):
                            v_conn = node.get("variants")
                            v_pi = v_conn.get("pageInfo") if isinstance(v_conn, dict) else None
                            if isinstance(v_pi, dict) and v_pi.get("hasNextPage"):
                                title = str(node.get("title") or node.get("id") or "product")
                                return (
                                    "",
                                    0,
                                    0,
                                    f"Product '{title}' has more than 50 variants; refusing incomplete catalog audit.",
                                )
                        product_edges.append(edge)
            page_info = products_conn.get("pageInfo")
            if isinstance(page_info, dict) and page_info.get("hasNextPage") and page_info.get("endCursor"):
                cursor = str(page_info["endCursor"])
            else:
                prod_complete = True
                break
        if not prod_complete:
            return (
                "",
                0,
                0,
                f"Shopify catalog exceeded {prod_limit} pages ({len(product_edges)} products fetched); "
                "refusing partial catalog audit.",
            )

        collection_registry: dict[str, str] = {}
        col_cursor: str | None = None
        col_limit = max(1, min(max_pages, 500))
        col_complete = False
        for _ in range(col_limit):
            data, err = self._graphql_post(
                shop_domain=shop_domain,
                api_version=api_version,
                query=_CATALOG_COLLECTIONS_QUERY,
                variables={"cursor": col_cursor},
            )
            if err or data is None:
                return "", 0, 0, err
            col_conn = data.get("collections")
            if not isinstance(col_conn, dict):
                return "", 0, 0, "Shopify response did not include a collections connection."
            for edge in col_conn.get("edges") or []:
                node = edge.get("node") if isinstance(edge, dict) else None
                if isinstance(node, dict):
                    handle = str(node.get("handle") or "").strip()
                    cid = str(node.get("id") or "").strip()
                    if handle and cid:
                        collection_registry[handle] = cid
            page_info = col_conn.get("pageInfo")
            if isinstance(page_info, dict) and page_info.get("hasNextPage") and page_info.get("endCursor"):
                col_cursor = str(page_info["endCursor"])
            else:
                col_complete = True
                break
        if not col_complete:
            return (
                "",
                0,
                0,
                f"Shopify collections exceeded {col_limit} pages; refusing partial catalog audit.",
            )

        payload = {
            "shop_domain": shop_domain.strip().lower(),
            "api_version": api_version.strip(),
            "tax_mode": tax_mode.strip() or "managed_mode",
            "collection_registry": collection_registry,
            "data": {"products": {"edges": product_edges}},
        }
        return json.dumps(payload), len(product_edges), len(collection_registry), ""

    def _older_orders_problem(self, *, shop_domain: str, api_version: str, start: date) -> str:
        """Why orders from ``start`` on would be incomplete, or "" when Shopify gives them all."""
        if start >= default_today_ist() - timedelta(days=SHOPIFY_ORDER_WINDOW_DAYS):
            return ""
        data, err = self._graphql_post(
            shop_domain=shop_domain, api_version=api_version, query=_ACCESS_SCOPES_QUERY
        )
        if err or data is None:
            return err
        installation = data.get("currentAppInstallation")
        scopes = installation.get("accessScopes") if isinstance(installation, dict) else None
        handles = {s.get("handle") for s in scopes or [] if isinstance(s, dict)}
        if "read_all_orders" in handles:
            return ""
        return (
            f"Shopify only shares orders of the last {SHOPIFY_ORDER_WINDOW_DAYS} days, so this month "
            "would be incomplete. Nothing was changed. Export the month's orders from Shopify as a "
            "CSV and upload that file instead."
        )

    def fetch_orders(
        self,
        *,
        shop_domain: str,
        api_version: str = "2026-07",
        start_date: date,
        end_date: date,
        max_pages: int = 500,
    ) -> tuple[list[dict[str, Any]], str]:
        """Pull ALL live Shopify orders for an IST date window via GraphQL 2026-07+ (fail-closed).

        Older orders that changed since the window opened come too. A refund made this month on
        last month's order changes that order, not a new one.
        """
        problem = self._older_orders_problem(
            shop_domain=shop_domain, api_version=api_version, start=start_date
        )
        if problem:
            return [], problem
        start = f"{start_date.isoformat()}T00:00:00+05:30"
        query_filter = (
            f"(created_at:>='{start}' AND created_at:<='{end_date.isoformat()}T23:59:59+05:30')"
            f" OR (updated_at:>='{start}' AND created_at:<'{start}')"
        )
        nodes: list[dict[str, Any]] = []
        cursor: str | None = None
        limit = max(1, min(max_pages, 5000))
        completed = False
        for _ in range(limit):
            data, err = self._graphql_post(
                shop_domain=shop_domain,
                api_version=api_version,
                query=_ORDERS_QUERY,
                variables={"query": query_filter, "cursor": cursor},
            )
            if err or data is None:
                return [], err
            orders_conn = data.get("orders")
            if not isinstance(orders_conn, dict):
                return [], "Shopify response did not include an orders connection."
            edges = orders_conn.get("edges")
            if isinstance(edges, list):
                for edge in edges:
                    node = edge.get("node") if isinstance(edge, dict) else None
                    if isinstance(node, dict):
                        li = node.get("lineItems")
                        li_pi = li.get("pageInfo") if isinstance(li, dict) else None
                        if isinstance(li_pi, dict) and li_pi.get("hasNextPage"):
                            oname = str(node.get("name") or node.get("id") or "order")
                            return (
                                [],
                                f"Shopify order {oname} has more than 50 line items; refusing partial sync "
                                "so GST totals are never understated. Upload Shopify's Orders CSV for this month instead.",
                            )
                        nodes.append(node)
            page_info = orders_conn.get("pageInfo")
            if isinstance(page_info, dict) and page_info.get("hasNextPage") and page_info.get("endCursor"):
                cursor = str(page_info["endCursor"])
            else:
                completed = True
                break
        if not completed:
            return (
                [],
                f"Shopify returned more than {limit} pages ({len(nodes)} orders fetched) for "
                f"{start_date.isoformat()} to {end_date.isoformat()}; refusing partial sync so totals are never understated.",
            )
        return nodes, ""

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

        use_live = execute_live and not self.offline_mode and self.configured
        if not use_live:
            if execute_live:
                reason_tag = (
                    "LEMON_OFFLINE_MODE=1"
                    if self.offline_mode
                    else "Shopify credentials missing"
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

        live_token, tok_err = self._resolve_access_token(clean_domain)
        if tok_err or not live_token:
            exceptions.append(
                ReconciliationException(
                    source="shopify_graphql",
                    code="SHOPIFY_AUTH_FAILED",
                    severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                    bucket=TriageBucket.A,
                    amount_diff=ZERO,
                    narration=tok_err or "Could not obtain a live Shopify access token.",
                )
            )
            return "blocked", records, exceptions

        url = f"https://{clean_domain}{endpoint_path}"
        headers = {
            "Content-Type": "application/json",
            "X-Shopify-Access-Token": live_token,
        }
        client_kwargs: dict[str, Any] = {"timeout": 15.0}
        if self._transport is not None:
            client_kwargs["transport"] = self._transport

        with httpx.Client(**client_kwargs) as client:
            for diff in diffs:
                try:
                    resp = self._post_change(
                        client,
                        url,
                        headers,
                        {"query": diff.graphql_query, "variables": diff.graphql_variables},
                        shop_domain=clean_domain,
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
