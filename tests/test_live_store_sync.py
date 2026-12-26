"""Unit & API tests for Live 1-Click Store & Payout Sync (Shopify, Razorpay, Shiprocket).

All HTTP traffic is handled deterministically via httpx.MockTransport; zero real network calls.
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

from checks.fixed_day import hold_december_2026 as setUpModule  # noqa: F401

from src.ai.razorpay_client import RazorpayClient
from src.ai.shiprocket_client import ShiprocketClient
from src.ai.shopify_graphql import ShopifyGraphQLClient
from src.api.deps import (
    set_razorpay_client,
    set_shiprocket_client,
    set_shopify_client,
    set_workspace_store,
)
from src.api.main import app
from src.db.store import WorkspaceStore
from src.ingest.live_adapters import (
    parse_shiprocket_api_orders,
    parse_shopify_graphql_orders,
)
from src.schema import BrandProfileUpdateRequest, PaymentMode, SafeEndState, ShipmentStatus

BRAND_GSTIN = "27AABCL1234C1Z4"
SHOP_DOMAIN = "demo-d2c-brand.myshopify.com"


def _csrf_headers(client: TestClient) -> dict[str, str]:
    resp = client.get("/api/v1/health")
    token = resp.cookies.get("lemon_csrf", "")
    return {"X-Lemon-CSRF": token} if token else {}


def _make_shopify_transport() -> tuple[httpx.MockTransport, list[str]]:
    seen_queries: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == SHOP_DOMAIN
        body = json.loads(request.content.decode("utf-8"))
        q = str(body.get("query") or "")
        seen_queries.append(q)
        if "myshopifyDomain" in q and "products(" not in q and "orders(" not in q:
            return httpx.Response(
                200,
                json={
                    "data": {
                        "shop": {
                            "name": "Demo D2C Brand",
                            "myshopifyDomain": SHOP_DOMAIN,
                            "currencyCode": "INR",
                        }
                    }
                },
            )
        if "products(" in q:
            return httpx.Response(
                200,
                json={
                    "data": {
                        "products": {
                            "pageInfo": {"hasNextPage": False, "endCursor": None},
                            "edges": [
                                {
                                    "node": {
                                        "id": "gid://shopify/Product/1001",
                                        "title": "Cotton Kurta Set",
                                        "productType": "Apparel",
                                        "category": {
                                            "id": "gid://shopify/TaxonomyCategory/aa-1",
                                            "name": "Kurtas",
                                        },
                                        "variants": {
                                            "edges": [
                                                {
                                                    "node": {
                                                        "id": "gid://shopify/ProductVariant/2001",
                                                        "sku": "KURTA-2600",
                                                        "price": "2600.00",
                                                        "taxable": True,
                                                        "inventoryItem": {
                                                            "id": "gid://shopify/InventoryItem/3001",
                                                            "harmonizedSystemCode": "",
                                                        },
                                                    }
                                                }
                                            ]
                                        },
                                    }
                                }
                            ],
                        }
                    }
                },
            )
        if "collections(" in q:
            return httpx.Response(
                200,
                json={
                    "data": {
                        "collections": {
                            "pageInfo": {"hasNextPage": False, "endCursor": None},
                            "edges": [
                                {
                                    "node": {
                                        "id": "gid://shopify/Collection/5001",
                                        "title": "Apparel GST 18%",
                                        "handle": "apparel-gst-18",
                                    }
                                }
                            ],
                        }
                    }
                },
            )
        if "orders(" in q:
            return httpx.Response(
                200,
                json={
                    "data": {
                        "orders": {
                            "pageInfo": {"hasNextPage": False, "endCursor": None},
                            "edges": [
                                {"node": {
                                    "id": "gid://shopify/Order/9001",
                                    "name": "#1001",
                                    "createdAt": "2026-12-05T10:15:00+05:30",
                                    "cancelledAt": None,
                                    "displayFinancialStatus": "PAID",
                                    "displayFulfillmentStatus": "FULFILLED",
                                    "currencyCode": "INR",
                                    "paymentGatewayNames": ["razorpay"],
                                    "note": "",
                                    "customAttributes": [],
                                    "shippingAddress": {
                                        "name": "Asha Nair",
                                        "provinceCode": "MH",
                                        "province": "Maharashtra",
                                        "countryCodeV2": "IN",
                                    },
                                    "billingAddress": {
                                        "name": "Asha Nair",
                                        "provinceCode": "MH",
                                        "province": "Maharashtra",
                                        "countryCodeV2": "IN",
                                    },
                                    "subtotalPriceSet": {"shopMoney": {"amount": "1000.00"}},
                                    "totalShippingPriceSet": {"shopMoney": {"amount": "0.00"}},
                                    "totalDiscountsSet": {"shopMoney": {"amount": "0.00"}},
                                    "totalTaxSet": {"shopMoney": {"amount": "50.00"}},
                                    "totalPriceSet": {"shopMoney": {"amount": "1050.00"}},
                                    "totalRefundedSet": {"shopMoney": {"amount": "0.00"}},
                                    "taxLines": [
                                        {
                                            "title": "CGST 2.5%",
                                            "rate": "0.025",
                                            "ratePercentage": "2.5",
                                            "priceSet": {"shopMoney": {"amount": "25.00"}},
                                        },
                                        {
                                            "title": "SGST 2.5%",
                                            "rate": "0.025",
                                            "ratePercentage": "2.5",
                                            "priceSet": {"shopMoney": {"amount": "25.00"}},
                                        },
                                    ],
                                    "lineItems": {
                                        "nodes": [
                                            {
                                                "title": "Organic Cotton Tee",
                                                "sku": "TEE-1000",
                                                "quantity": 1,
                                                "taxable": True,
                                                "originalUnitPriceSet": {
                                                    "shopMoney": {"amount": "1000.00"}
                                                },
                                                "totalDiscountSet": {
                                                    "shopMoney": {"amount": "0.00"}
                                                },
                                                "variant": {
                                                    "inventoryItem": {
                                                        "harmonizedSystemCode": "61091000"
                                                    }
                                                },
                                                "taxLines": [
                                                    {
                                                        "title": "CGST 2.5%",
                                                        "ratePercentage": "2.5",
                                                        "priceSet": {
                                                            "shopMoney": {"amount": "25.00"}
                                                        },
                                                    },
                                                    {
                                                        "title": "SGST 2.5%",
                                                        "ratePercentage": "2.5",
                                                        "priceSet": {
                                                            "shopMoney": {"amount": "25.00"}
                                                        },
                                                    },
                                                ],
                                            }
                                        ]
                                    },
                                    "transactions": [
                                        {
                                            "id": "gid://shopify/OrderTransaction/7771",
                                            "gateway": "razorpay",
                                            "kind": "CAPTURE",
                                            "status": "SUCCESS",
                                            "receiptJson": json.dumps(
                                                {"payment_id": "pay_demo_1001"}
                                            ),
                                        }
                                    ],
                                }},
                                {"node": {
                                    "id": "gid://shopify/Order/9002",
                                    "name": "#1002",
                                    "createdAt": "2026-12-06T12:00:00+05:30",
                                    "cancelledAt": None,
                                    "displayFinancialStatus": "PENDING",
                                    "displayFulfillmentStatus": "FULFILLED",
                                    "currencyCode": "INR",
                                    "paymentGatewayNames": ["Cash on Delivery (COD)"],
                                    "note": "",
                                    "customAttributes": [],
                                    "shippingAddress": {
                                        "name": "Rohan Verma",
                                        "provinceCode": "KA",
                                        "province": "Karnataka",
                                        "countryCodeV2": "IN",
                                    },
                                    "billingAddress": {
                                        "name": "Rohan Verma",
                                        "provinceCode": "KA",
                                        "province": "Karnataka",
                                        "countryCodeV2": "IN",
                                    },
                                    "subtotalPriceSet": {"shopMoney": {"amount": "1000.00"}},
                                    "totalShippingPriceSet": {"shopMoney": {"amount": "0.00"}},
                                    "totalDiscountsSet": {"shopMoney": {"amount": "0.00"}},
                                    "totalTaxSet": {"shopMoney": {"amount": "50.00"}},
                                    "totalPriceSet": {"shopMoney": {"amount": "1050.00"}},
                                    "totalRefundedSet": {"shopMoney": {"amount": "0.00"}},
                                    "taxLines": [
                                        {
                                            "title": "IGST 5%",
                                            "rate": "0.05",
                                            "ratePercentage": "5",
                                            "priceSet": {"shopMoney": {"amount": "50.00"}},
                                        }
                                    ],
                                    "lineItems": {
                                        "nodes": [
                                            {
                                                "title": "Organic Cotton Tee",
                                                "sku": "TEE-1000",
                                                "quantity": 1,
                                                "taxable": True,
                                                "originalUnitPriceSet": {
                                                    "shopMoney": {"amount": "1000.00"}
                                                },
                                                "totalDiscountSet": {
                                                    "shopMoney": {"amount": "0.00"}
                                                },
                                                "variant": {
                                                    "inventoryItem": {
                                                        "harmonizedSystemCode": "61091000"
                                                    }
                                                },
                                                "taxLines": [
                                                    {
                                                        "title": "IGST 5%",
                                                        "ratePercentage": "5",
                                                        "priceSet": {
                                                            "shopMoney": {"amount": "50.00"}
                                                        },
                                                    }
                                                ],
                                            }
                                        ]
                                    },
                                    "transactions": [],
                                }},
                            ],
                        }
                    }
                },
            )
        if "inventoryItemUpdate" in q:
            return httpx.Response(
                200,
                json={
                    "data": {
                        "inventoryItemUpdate": {
                            "inventoryItem": {
                                "id": "gid://shopify/InventoryItem/3001",
                                "harmonizedSystemCode": "6204",
                            },
                            "userErrors": [],
                        }
                    }
                },
            )
        if "metafieldsSet" in q:
            return httpx.Response(
                200,
                json={"data": {"metafieldsSet": {"metafields": [], "userErrors": []}}},
            )
        return httpx.Response(400, json={"errors": [{"message": f"Unexpected query: {q[:80]}"}]})

    return httpx.MockTransport(handler), seen_queries


def _make_razorpay_transport() -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "api.razorpay.com"
        if request.url.path == "/v1/settlements":
            return httpx.Response(200, json={"entity": "collection", "count": 1, "items": []})
        if request.url.path == "/v1/settlements/recon/combined":
            return httpx.Response(
                200,
                json={
                    "entity": "collection",
                    "count": 1,
                    "items": [
                        {
                            "entity_id": "pay_demo_1001",
                            "type": "payment",
                            "debit": 0,
                            "credit": 102640,
                            "amount": 105000,
                            "fee": 2000,
                            "tax": 360,
                            "settled": True,
                            "settled_at": 1796601600,
                            "settlement_id": "setl_demo_1",
                            "settlement_utr": "HDFC2612070001",
                            "order_id": "#1001",
                            "order_receipt": "#1001",
                            "notes": {"shopify_order_id": "#1001"},
                        }
                    ],
                },
            )
        return httpx.Response(404, json={"error": {"description": "not found"}})

    return httpx.MockTransport(handler)


def _make_shiprocket_transport() -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "apiv2.shiprocket.in"
        if request.url.path == "/v1/external/auth/login":
            return httpx.Response(200, json={"token": "demo-sr-jwt-token"})
        if request.url.path == "/v1/external/orders":
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "id": 5001,
                            "channel_order_id": "#1001",
                            "status": "DELIVERED",
                            "payment_method": "Prepaid",
                            "total": "1050.00",
                            "shipments": [
                                {
                                    "awb": "AWB-PREPAID-1001",
                                    "courier": "Delhivery",
                                    "freight_charges": "55.00",
                                    "shipped_date": "2026-12-05",
                                }
                            ],
                        },
                        {
                            "id": 5002,
                            "channel_order_id": "#1002",
                            "status": "DELIVERED",
                            "payment_method": "COD",
                            "total": "1050.00",
                            "cod_amount": "1050.00",
                            "cod_remitted_amount": "1050.00",
                            "remittance_utr": "SRUTR2612090002",
                            "remittance_date": "2026-12-09",
                            "shipments": [
                                {
                                    "awb": "AWB-COD-1002",
                                    "courier": "BlueDart",
                                    "freight_charges": "65.00",
                                    "shipped_date": "2026-12-06",
                                }
                            ],
                        },
                    ],
                    "meta": {"pagination": {"total_pages": 1, "current_page": 1}},
                },
            )
        return httpx.Response(404, json={"message": "not found"})

    return httpx.MockTransport(handler)


class LiveStoreSyncTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.store = WorkspaceStore(self.tmp_path / "live_sync.db")
        self.store.update_brand_profile(
            BrandProfileUpdateRequest(
                brand_name="Demo D2C Brand",
                brand_state="MH",
                brand_gstin=BRAND_GSTIN,
                prior_fy_turnover_inr=Decimal("25000000.00"),
            )
        )
        set_workspace_store(self.store)

        self._env_patch = patch.dict(
            os.environ,
            {
                "LEMON_DATA_DIR": str(self.tmp_path / "data"),
                "LEMON_CONFIG_PATH": str(self.tmp_path / "config.json"),
                "LEMON_OFFLINE_MODE": "0",
                "SHOPIFY_ADMIN_TOKEN": "",
                "SHOPIFY_SHOP_DOMAIN": "",
                "RAZORPAY_KEY_ID": "",
                "RAZORPAY_KEY_SECRET": "",
                "SHIPROCKET_EMAIL": "",
                "SHIPROCKET_PASSWORD": "",
            },
            clear=False,
        )
        self._keyring_patch = patch("src.secrets.is_keyring_available", return_value=False)
        self._env_patch.start()
        self._keyring_patch.start()
        set_shopify_client(None)
        set_razorpay_client(None)
        set_shiprocket_client(None)
        self.client = TestClient(app)
        self.headers = _csrf_headers(self.client)

    def tearDown(self) -> None:
        set_shopify_client(None)
        set_razorpay_client(None)
        set_shiprocket_client(None)
        self._keyring_patch.stop()
        self._env_patch.stop()
        self._tmp.cleanup()

    def test_01_live_adapters_parse_exact_decimal(self) -> None:
        shop_transport, _ = _make_shopify_transport()
        shop_client = ShopifyGraphQLClient(
            access_token="demo-token-1234",
            offline_mode=False,
            transport=shop_transport,
        )
        nodes, err = shop_client.fetch_orders(
            shop_domain=SHOP_DOMAIN,
            api_version="2026-07",
            start_date=date(2026, 12, 1),
            end_date=date(2026, 12, 31),
        )
        self.assertEqual(err, "")
        orders = parse_shopify_graphql_orders(nodes)
        self.assertEqual(len(orders), 2)
        self.assertEqual(orders[0].order_id, "#1001")
        self.assertEqual(orders[0].total, Decimal("1050.00"))
        self.assertEqual(orders[0].taxes, Decimal("50.00"))
        self.assertEqual(orders[0].payment_mode, PaymentMode.PREPAID)
        self.assertIn("pay_demo_1001", orders[0].payment_references)
        self.assertEqual(orders[1].payment_mode, PaymentMode.COD)
        self.assertEqual(orders[1].buyer_state, "KA")

        sr_client = ShiprocketClient(
            email="ops@demod2c.in",
            password="demo-sr-password",
            offline_mode=False,
            transport=_make_shiprocket_transport(),
        )
        sr_payload, sr_err = sr_client.fetch_orders(
            start_date=date(2026, 12, 1),
            end_date=date(2026, 12, 31),
        )
        self.assertEqual(sr_err, "")
        shipments = parse_shiprocket_api_orders(sr_payload)
        self.assertEqual(len(shipments), 2)
        self.assertEqual(shipments[1].status, ShipmentStatus.DELIVERED)
        self.assertEqual(shipments[1].cod_remitted_amount, Decimal("1050.00"))
        self.assertEqual(shipments[1].remittance_utr, "SRUTR2612090002")

    def test_02_ssrf_and_offline_guards_fail_closed(self) -> None:
        shop_transport, _ = _make_shopify_transport()
        live_client = ShopifyGraphQLClient(
            access_token="demo-token-1234",
            offline_mode=False,
            transport=shop_transport,
        )
        ok, _, msg = live_client.test_connection(shop_domain="evil.example.com")
        self.assertFalse(ok)
        self.assertIn("SSRF", msg)

        offline_shop = ShopifyGraphQLClient(
            access_token="demo-token-1234",
            offline_mode=True,
            transport=shop_transport,
        )
        ok_off, _, msg_off = offline_shop.test_connection(shop_domain=SHOP_DOMAIN)
        self.assertFalse(ok_off)
        self.assertIn("paused", msg_off.lower())

        offline_rzp = RazorpayClient(
            key_id="demo_rzp_id",
            key_secret="demo_rzp_sec",
            offline_mode=True,
            transport=_make_razorpay_transport(),
        )
        rzp_ok, rzp_msg = offline_rzp.test_connection()
        self.assertFalse(rzp_ok)
        self.assertIn("paused", rzp_msg.lower())

    def test_03_credentials_crud_never_leaks_secrets_and_tests_live(self) -> None:
        shop_transport, _ = _make_shopify_transport()
        set_shopify_client(
            ShopifyGraphQLClient(
                access_token="demo-shopify-secret-token-xyz",
                offline_mode=False,
                transport=shop_transport,
            )
        )
        set_razorpay_client(
            RazorpayClient(
                key_id="demo_rzp_key_id_9999",
                key_secret="demo_rzp_secret_9999",
                offline_mode=False,
                transport=_make_razorpay_transport(),
            )
        )
        set_shiprocket_client(
            ShiprocketClient(
                email="ops@demod2c.in",
                password="demo-sr-secret-password",
                offline_mode=False,
                transport=_make_shiprocket_transport(),
            )
        )

        # Save all 3 credentials via API
        r1 = self.client.post(
            "/api/v1/live-sync/credentials",
            json={
                "provider": "shopify",
                "shop_domain": SHOP_DOMAIN,
                "access_token": "demo-shopify-secret-token-xyz",
            },
            headers=self.headers,
        )
        self.assertEqual(r1.status_code, 200, r1.text)
        self.assertNotIn("demo-shopify-secret-token-xyz", r1.text)

        r2 = self.client.post(
            "/api/v1/live-sync/credentials",
            json={
                "provider": "razorpay",
                "key_id": "demo_rzp_key_id_9999",
                "key_secret": "demo_rzp_secret_9999",
            },
            headers=self.headers,
        )
        self.assertEqual(r2.status_code, 200, r2.text)
        self.assertNotIn("demo_rzp_secret_9999", r2.text)

        r3 = self.client.post(
            "/api/v1/live-sync/credentials",
            json={
                "provider": "shiprocket",
                "email": "ops@demod2c.in",
                "password": "demo-sr-secret-password",
            },
            headers=self.headers,
        )
        self.assertEqual(r3.status_code, 200, r3.text)
        self.assertNotIn("demo-sr-secret-password", r3.text)

        # Status shows all 3 connected with masked secrets only
        st = self.client.get("/api/v1/live-sync/status")
        self.assertEqual(st.status_code, 200)
        body = st.json()
        self.assertTrue(body["all_connected"])
        self.assertNotIn("demo-shopify-secret-token-xyz", st.text)
        self.assertNotIn("demo_rzp_secret_9999", st.text)
        self.assertNotIn("demo-sr-secret-password", st.text)

        # Test all 3 providers live
        for provider in ("shopify", "razorpay", "shiprocket"):
            t = self.client.post(f"/api/v1/live-sync/test/{provider}", headers=self.headers)
            self.assertEqual(t.status_code, 200, t.text)
            self.assertTrue(t.json()["connected"])

        # Disconnect Shiprocket
        d = self.client.delete("/api/v1/live-sync/credentials/shiprocket", headers=self.headers)
        self.assertEqual(d.status_code, 200)
        self.assertFalse(d.json()["sync_status"]["all_connected"])

    def test_04_one_click_sync_month_and_live_catalog_push(self) -> None:
        shop_transport, seen_queries = _make_shopify_transport()
        set_shopify_client(
            ShopifyGraphQLClient(
                access_token="demo-shopify-secret-token-xyz",
                offline_mode=False,
                transport=shop_transport,
            )
        )
        set_razorpay_client(
            RazorpayClient(
                key_id="demo_rzp_key_id_9999",
                key_secret="demo_rzp_secret_9999",
                offline_mode=False,
                transport=_make_razorpay_transport(),
            )
        )
        set_shiprocket_client(
            ShiprocketClient(
                email="ops@demod2c.in",
                password="demo-sr-secret-password",
                offline_mode=False,
                transport=_make_shiprocket_transport(),
            )
        )

        # Save Shopify domain so router knows target domain
        self.client.post(
            "/api/v1/live-sync/credentials",
            json={
                "provider": "shopify",
                "shop_domain": SHOP_DOMAIN,
                "access_token": "demo-shopify-secret-token-xyz",
            },
            headers=self.headers,
        )

        # 1-Click Live Monthly Sync across all 3 platforms
        sync_resp = self.client.post(
            "/api/v1/live-sync/sync-month",
            json={"return_period": "122026", "seller_state": "MH"},
            headers=self.headers,
        )
        self.assertEqual(sync_resp.status_code, 200, sync_resp.text)
        sync_data = sync_resp.json().get("result") or sync_resp.json()
        self.assertEqual(sync_data["orders_pulled"], 2)
        self.assertEqual(sync_data["shipments_pulled"], 2)
        self.assertEqual(sync_data["settlements_pulled"], 1)
        self.assertEqual(sync_data["safe_end_state"], SafeEndState.AUTO_VERIFIED.value)
        self.assertEqual(Decimal(sync_data["summary"]["net_gst_sales_total"]), Decimal("2100.00"))
        self.assertEqual(Decimal(sync_data["summary"]["cod_pending_total"]), Decimal("0.00"))
        self.assertEqual(
            Decimal(sync_data["summary"]["prepaid_settled_net_total"])
            + Decimal(sync_data["summary"]["cod_remitted_total"]),
            Decimal("2076.40"),
        )

        # Pull Live Shopify Catalog
        pull_resp = self.client.post(
            "/api/v1/live-sync/shopify/pull-catalog",
            json={"shop_domain": SHOP_DOMAIN, "seller_state": "MH"},
            headers=self.headers,
        )
        self.assertEqual(pull_resp.status_code, 200, pull_resp.text)
        pull_data = pull_resp.json()
        self.assertEqual(pull_data["products_pulled"], 1)
        self.assertEqual(pull_data["collections_pulled"], 1)
        diff_cards = pull_data["audit"]["diffs"]
        self.assertTrue(diff_cards)

        # Push approved tax fix LIVE via /api/v1/shopify/apply-diffs with execute_live=True
        live_apply_client = ShopifyGraphQLClient(
            access_token="demo-shopify-secret-token-xyz",
            offline_mode=False,
            transport=shop_transport,
        )
        with patch("src.api.routers.sales.ShopifyGraphQLClient", return_value=live_apply_client):
            apply_resp = self.client.post(
                "/api/v1/shopify/apply-diffs",
                json={
                    "shop_domain": SHOP_DOMAIN,
                    "api_version": "2026-07",
                    "tax_mode": "managed_mode",
                    "seller_state": "MH",
                    "catalog_json": pull_data["catalog_json"],
                    "approved_diff_ids": [diff_cards[0]["diff_id"]],
                    "explicit_founder_approval": True,
                    "execute_live": True,
                },
                headers=self.headers,
            )
        self.assertEqual(apply_resp.status_code, 200, apply_resp.text)
        apply_body = apply_resp.json().get("result") or apply_resp.json()
        self.assertEqual(apply_body["mode"], "live_shopify_2026_07")
        self.assertEqual(apply_body["applied_count"], 1)
        self.assertTrue(
            any("inventoryItemUpdate" in q or "metafieldsSet" in q for q in seen_queries)
        )

    def test_05_shopify_2026_client_credentials_oauth_exchange(self) -> None:
        oauth_calls: list[str] = []

        def cc_handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/admin/oauth/access_token":
                oauth_calls.append(request.content.decode("utf-8"))
                return httpx.Response(
                    200,
                    json={"access_token": "ephemeral-24h-token", "expires_in": 86399},
                )
            assert request.headers.get("X-Shopify-Access-Token") == "ephemeral-24h-token"
            return httpx.Response(
                200,
                json={
                    "data": {
                        "shop": {
                            "name": "New 2026 Brand",
                            "myshopifyDomain": SHOP_DOMAIN,
                            "currencyCode": "INR",
                        }
                    }
                },
            )

        set_shopify_client(
            ShopifyGraphQLClient(
                client_id="demo-client-id-2026",
                client_secret="demo-client-secret-2026",
                offline_mode=False,
                transport=httpx.MockTransport(cc_handler),
            )
        )
        # Save via Dev Dashboard Client ID + Secret (no legacy Admin token!)
        save_resp = self.client.post(
            "/api/v1/live-sync/credentials",
            json={
                "provider": "shopify",
                "shop_domain": SHOP_DOMAIN,
                "client_id": "demo-client-id-2026",
                "client_secret": "demo-client-secret-2026",
            },
            headers=self.headers,
        )
        self.assertEqual(save_resp.status_code, 200, save_resp.text)
        self.assertNotIn("demo-client-secret-2026", save_resp.text)
        shop_status = next(
            p
            for p in save_resp.json()["sync_status"]["providers"]
            if p["provider"] == "shopify"
        )
        self.assertTrue(shop_status["connected"])
        self.assertEqual(shop_status["auth_mode"], "client_credentials")

        self.assertEqual(len(oauth_calls), 1)  # the login was tried before it was saved
        oauth_calls.clear()

        cc_client = ShopifyGraphQLClient(
            client_id="demo-client-id-2026",
            client_secret="demo-client-secret-2026",
            offline_mode=False,
            transport=httpx.MockTransport(cc_handler),
        )
        ok, shop_name, msg = cc_client.test_connection(shop_domain=SHOP_DOMAIN)
        self.assertTrue(ok, msg)
        self.assertEqual(shop_name, "New 2026 Brand")
        self.assertEqual(len(oauth_calls), 1)
        self.assertIn("grant_type=client_credentials", oauth_calls[0])

    def test_06_pagination_cap_and_nested_has_next_page_fail_closed(self) -> None:
        # 1. Shopify orders truncated at max_pages=1 -> must fail closed (non-empty error, empty list)
        def shop_trunc_handler(_req: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={
                    "data": {
                        "orders": {
                            "pageInfo": {"hasNextPage": True, "endCursor": "cur_2"},
                            "edges": [{"node": {"id": "gid://shopify/Order/1", "name": "#1"}}],
                        }
                    }
                },
            )

        shop_c = ShopifyGraphQLClient(
            access_token="demo-tok",
            offline_mode=False,
            transport=httpx.MockTransport(shop_trunc_handler),
        )
        nodes, err = shop_c.fetch_orders(
            shop_domain=SHOP_DOMAIN,
            start_date=date(2026, 12, 1),
            end_date=date(2026, 12, 31),
            max_pages=1,
        )
        self.assertEqual(nodes, [])
        self.assertIn("refusing partial sync", err.lower())

        # 2. Shopify order with >50 lineItems (lineItems.pageInfo.hasNextPage=True) -> fail closed
        def shop_li_trunc(_req: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={
                    "data": {
                        "orders": {
                            "pageInfo": {"hasNextPage": False, "endCursor": None},
                            "edges": [
                                {
                                    "node": {
                                        "id": "gid://shopify/Order/55",
                                        "name": "#55",
                                        "lineItems": {
                                            "pageInfo": {"hasNextPage": True},
                                            "nodes": [],
                                        },
                                    }
                                }
                            ],
                        }
                    }
                },
            )

        nodes2, err2 = ShopifyGraphQLClient(
            access_token="demo-tok",
            offline_mode=False,
            transport=httpx.MockTransport(shop_li_trunc),
        ).fetch_orders(
            shop_domain=SHOP_DOMAIN,
            start_date=date(2026, 12, 1),
            end_date=date(2026, 12, 31),
        )
        self.assertEqual(nodes2, [])
        self.assertIn("more than 50 line items", err2.lower())

        # 3. Shiprocket truncated at max_pages=1 -> fail closed
        def sr_trunc(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/auth/login"):
                return httpx.Response(200, json={"token": "demo-jwt"})
            return httpx.Response(
                200,
                json={
                    "data": [{"id": 1, "channel_order_id": "#1", "status": "DELIVERED"}],
                    "meta": {"pagination": {"total_pages": 5, "current_page": 1}},
                },
            )

        sr_payload, sr_err = ShiprocketClient(
            email="ops@demod2c.in",
            password="demo-sr-password",
            offline_mode=False,
            transport=httpx.MockTransport(sr_trunc),
        ).fetch_orders(
            start_date=date(2026, 12, 1),
            end_date=date(2026, 12, 31),
            max_pages=1,
            enrich_cod_details=False,
        )
        self.assertEqual(sr_payload["data"], [])
        self.assertIn("refusing partial sync", sr_err.lower())

        # 4. Razorpay full page hitting max_pages=1 -> fail closed
        def rzp_trunc(_req: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"items": [{"entity_id": "pay_1"}]})

        rzp_payload, rzp_err = RazorpayClient(
            key_id="demo_id",
            key_secret="demo_sec",
            offline_mode=False,
            transport=httpx.MockTransport(rzp_trunc),
        ).fetch_recon_month(year=2026, month=12, page_size=1, max_pages=1)
        self.assertEqual(rzp_payload["items"], [])
        self.assertIn("refusing partial sync", rzp_err.lower())

    def test_07_shiprocket_documented_list_orders_dates_and_show_enrichment(self) -> None:
        # Exact documented Shiprocket listOrders date formats + /orders/show/{id} enrichment
        def sr_doc_handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/auth/login"):
                return httpx.Response(200, json={"token": "demo-jwt"})
            if request.url.path == "/v1/external/orders":
                return httpx.Response(
                    200,
                    json={
                        "data": [
                            {
                                "id": 16167171,
                                "channel_order_id": "#DOC-1",
                                "created_at": "31 Jul 2019, 03:03 PM",
                                "status": "DELIVERED",
                                "payment_method": "cod",
                                "total": "1050.00",
                                "cod_recieved_hover_text": "Payment received successfully on 09 Dec 2026",
                                "shipments": [
                                    {
                                        "awb": "AWB-DOC-1",
                                        "courier": "BlueDart",
                                        "rto_delivered_date": "0000-00-00 00:00:00",
                                    }
                                ],
                            }
                        ],
                        "meta": {"pagination": {"total_pages": 1, "current_page": 1}},
                    },
                )
            if request.url.path == "/v1/external/orders/show/16167171":
                return httpx.Response(
                    200,
                    json={
                        "data": {
                            "id": 16167171,
                            "remittance_utr": "SRUTR999888",
                            "remittance_date": "2026-12-09",
                            "remittance_status": "Remitted",
                            "freight_charges": "70.00",
                        }
                    },
                )
            return httpx.Response(404, json={})

        sr_c = ShiprocketClient(
            email="ops@demod2c.in",
            password="demo-sr-password",
            offline_mode=False,
            transport=httpx.MockTransport(sr_doc_handler),
        )
        raw, err = sr_c.fetch_orders(
            start_date=date(2026, 12, 1),
            end_date=date(2026, 12, 31),
        )
        self.assertEqual(err, "")
        shipments = parse_shiprocket_api_orders(raw)
        self.assertEqual(len(shipments), 1)
        sh = shipments[0]
        self.assertEqual(sh.date_parse_errors, ())
        self.assertEqual(sh.dispatch_date, date(2019, 7, 31))
        self.assertIsNone(sh.rto_delivered_date)
        self.assertEqual(sh.cod_remitted_amount, Decimal("1050.00"))
        self.assertEqual(sh.remittance_utr, "SRUTR999888")
        self.assertEqual(sh.remittance_date, date(2026, 12, 9))
        self.assertEqual(sh.forward_freight, Decimal("70.00"))

    def test_08_live_sync_preserves_saved_csv_cod_remittance_and_freight(self) -> None:
        from tests.ship_builders import shipment, shiprocket_csv, shopify_csv, shopify_order

        # 1. Upload CSV with COD Rs 1050 remitted + Rs 70 freight -> auto_verified
        orders_csv = shopify_csv(
            shopify_order(
                "#1002",
                "2026-12-06 12:00:00 +0530",
                total="1050.00",
                taxes="50.00",
                state="KA",
                method="Cash on Delivery (COD)",
                status="pending",
            )
        )
        ships_csv = shiprocket_csv(
            [
                shipment(
                    "#1002",
                    "1050.00",
                    status="Delivered",
                    mode="COD",
                    cod="1050.00",
                    shipped="2026-12-06",
                    Remitted_Amount="1050.00",
                    Remittance_UTR="CSVUTR1002",
                    Remittance_Date="2026-12-09",
                    Forward_Freight="70.00",
                )
            ]
        )
        save_res = self.client.post(
            "/api/v1/workspace/sales/save",
            json={
                "shopify_csv": orders_csv,
                "shiprocket_csv": ships_csv,
                "seller_state": "MH",
                "return_period": "122026",
            },
            headers=self.headers,
        )
        self.assertEqual(save_res.status_code, 200, save_res.text)

        # 2. Now live sync Shiprocket where GET /orders AND /show/{id} omit remittance & freight
        def sr_no_remit(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/auth/login"):
                return httpx.Response(200, json={"token": "demo-jwt"})
            if request.url.path == "/v1/external/orders":
                return httpx.Response(
                    200,
                    json={
                        "data": [
                            {
                                "id": 777,
                                "channel_order_id": "#1002",
                                "created_at": "06 Dec 2026, 12:05 PM",
                                "status": "DELIVERED",
                                "payment_method": "cod",
                                "total": "1050.00",
                                "shipments": [{"awb": "AWB1002", "courier": "BlueDart"}],
                            }
                        ],
                        "meta": {"pagination": {"total_pages": 1, "current_page": 1}},
                    },
                )
            return httpx.Response(404, json={})

        set_shiprocket_client(
            ShiprocketClient(
                email="ops@demod2c.in",
                password="demo-sr-password",
                offline_mode=False,
                transport=httpx.MockTransport(sr_no_remit),
            )
        )
        sync_res = self.client.post(
            "/api/v1/live-sync/sync-month",
            json={
                "return_period": "122026",
                "seller_state": "MH",
                "providers": ["shiprocket"],
            },
            headers=self.headers,
        )
        self.assertIn(sync_res.status_code, (200, 422), sync_res.text)
        summary = (sync_res.json().get("result") or sync_res.json())["summary"]
        # Saved Rs 1050 remitted & Rs 70 freight MUST be preserved!
        self.assertEqual(Decimal(summary["cod_remitted_total"]), Decimal("1050.00"))
        self.assertEqual(Decimal(summary["cod_pending_total"]), Decimal("0.00"))
        self.assertEqual(Decimal(summary["freight_and_rto_charges_total"]), Decimal("70.00"))
        self.assertEqual(summary["safe_end_state"], SafeEndState.AUTO_VERIFIED.value)

    def test_09_last_synced_at_newest_and_never_stamps_skipped_providers(self) -> None:
        shop_transport, _ = _make_shopify_transport()
        set_shopify_client(
            ShopifyGraphQLClient(
                access_token="demo-tok",
                offline_mode=False,
                transport=shop_transport,
            )
        )
        self.client.post(
            "/api/v1/live-sync/credentials",
            json={
                "provider": "shopify",
                "shop_domain": SHOP_DOMAIN,
                "access_token": "demo-tok",
            },
            headers=self.headers,
        )
        # Sync Shopify ONLY; Razorpay & Shiprocket are not connected (skipped)
        self.client.post(
            "/api/v1/live-sync/sync-month",
            json={"return_period": "122026", "seller_state": "MH"},
            headers=self.headers,
        )
        st1 = self.client.get("/api/v1/live-sync/status").json()["providers"]
        by_p1 = {p["provider"]: p for p in st1}
        self.assertTrue(by_p1["shopify"]["last_synced_at"])
        self.assertEqual(by_p1["razorpay"]["last_synced_at"], "")
        self.assertEqual(by_p1["shiprocket"]["last_synced_at"], "")

        # Record a newer shopify event and confirm newest timestamp wins (not oldest!)
        first_ts = by_p1["shopify"]["last_synced_at"]
        self.store.record_audit_event(
            entity_type="live_sync",
            entity_id="shopify",
            action="live_provider_synced",
            actor="founder",
            detail="Newer sync",
        )
        st2 = self.client.get("/api/v1/live-sync/status").json()["providers"]
        by_p2 = {p["provider"]: p for p in st2}
        self.assertGreaterEqual(by_p2["shopify"]["last_synced_at"], first_ts)

    def test_10_multi_month_date_range_fetches_every_razorpay_month(self) -> None:
        seen_months: list[tuple[str, str]] = []

        def rzp_multi(request: httpx.Request) -> httpx.Response:
            seen_months.append(
                (request.url.params.get("year", ""), request.url.params.get("month", ""))
            )
            return httpx.Response(200, json={"items": []})

        set_razorpay_client(
            RazorpayClient(
                key_id="demo_id",
                key_secret="demo_sec",
                offline_mode=False,
                transport=httpx.MockTransport(rzp_multi),
            )
        )
        self.client.post(
            "/api/v1/live-sync/sync-month",
            json={
                "return_period": "122026",
                "start_date": "2026-11-28",
                "end_date": "2026-12-03",
                "providers": ["razorpay"],
            },
            headers=self.headers,
        )
        self.assertEqual(seen_months, [("2026", "11"), ("2026", "12")])

    def test_11_shopify_throttled_graphql_and_429_retry_with_backoff(self) -> None:
        attempts = {"n": 0}
        sleeps: list[int] = []

        def throttled_handler(_req: httpx.Request) -> httpx.Response:
            attempts["n"] += 1
            if attempts["n"] == 1:
                return httpx.Response(
                    200,
                    json={
                        "errors": [
                            {"message": "Throttled", "extensions": {"code": "THROTTLED"}}
                        ]
                    },
                )
            if attempts["n"] == 2:
                return httpx.Response(429, json={"errors": "Too Many Requests"})
            return httpx.Response(
                200,
                json={
                    "data": {
                        "shop": {
                            "name": "Throttled Recovered Brand",
                            "myshopifyDomain": SHOP_DOMAIN,
                            "currencyCode": "INR",
                        }
                    }
                },
            )

        client = ShopifyGraphQLClient(
            access_token="demo-tok",
            offline_mode=False,
            transport=httpx.MockTransport(throttled_handler),
            sleep_fn=sleeps.append,
        )
        ok, name, msg = client.test_connection(shop_domain=SHOP_DOMAIN)
        self.assertTrue(ok, msg)
        self.assertEqual(name, "Throttled Recovered Brand")
        self.assertEqual(attempts["n"], 3)
        self.assertEqual(sleeps, [1, 2])


if __name__ == "__main__":
    unittest.main()
