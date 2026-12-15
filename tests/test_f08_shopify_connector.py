"""Tests for F08: Two-Way Shopify GraphQL 2026-07+ Compliance Connector."""

from __future__ import annotations

import json
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

import httpx
from fastapi.testclient import TestClient

from src.ai.shopify_graphql import ShopifyGraphQLClient
from src.api.main import app, set_workspace_store
from src.db.store import WorkspaceStore
from src.engine.shopify_sync import (
    audit_shopify_catalog,
    load_sample_shopify_catalog_json,
    validate_approved_diffs,
)
from src.schema import (
    SafeEndState,
    ShopifyAuditRequest,
    ShopifySyncActionType,
    ShopifyTaxMode,
)


class F08ShopifyConnectorTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "lemon_f08_test.db"
        self.store = WorkspaceStore(self.db_path)
        set_workspace_store(self.store)
        self.client = TestClient(app)

    def tearDown(self) -> None:
        set_workspace_store(None)
        self._tmp.cleanup()

    def test_sample_catalog_audit_gst2_diffs_and_no_deprecated_mutation(self) -> None:
        raw = load_sample_shopify_catalog_json()
        res = audit_shopify_catalog(ShopifyAuditRequest(catalog_json=raw))

        self.assertEqual(res.safe_end_state, SafeEndState.NEEDS_REVIEW)
        self.assertEqual(res.products_scanned, 6)
        self.assertEqual(res.clean_skus_count, 1)
        self.assertEqual(res.clean_skus, ("LMN-PERF-05",))
        self.assertEqual(res.executable_diffs_count, 8)
        self.assertEqual(res.advisory_or_hold_count, 3)
        self.assertEqual(res.total_monthly_coupon_cliff_leak, Decimal("26746.00"))
        self.assertTrue(res.managed_mode_tax_api_blocked)

        mutations = {d.graphql_mutation_name for d in res.diffs if d.graphql_mutation_name}
        self.assertNotIn("collectionAddProducts", mutations)
        self.assertNotIn("collectionRemoveProducts", mutations)
        self.assertEqual(
            mutations,
            {
                "inventoryItemUpdate",
                "metafieldsSet",
                "collectionUpdate",
            },
        )
        # Verify 2026-07 collectionUpdate uses non-destructive sourcesToUpdate, never CollectionInput.products
        for d in res.diffs:
            if d.graphql_mutation_name == "collectionUpdate":
                self.assertIn("collection", d.graphql_variables)
                self.assertIn("sourcesToUpdate", d.graphql_variables["collection"])
                self.assertNotIn("products", d.graphql_variables.get("input", {}))

        # Unlisted 6-digit sibling 340130 MUST be held for CA review (never auto-synced!)
        wash_holds = [d for d in res.diffs if d.sku == "LMN-WASH-06"]
        self.assertEqual(len(wash_holds), 1)
        self.assertFalse(wash_holds[0].can_apply_via_api)
        self.assertEqual(wash_holds[0].action_type, ShopifySyncActionType.HSN_MANUAL_REVIEW)

        # Soap 340111 moved from gst-18-standard -> gst-5-essentials via non-deprecated collectionUpdate
        soap_actions = {d.action_type for d in res.diffs if d.sku == "LMN-SOAP-04"}
        self.assertEqual(
            soap_actions,
            {
                ShopifySyncActionType.METAFIELDS_GST,
                ShopifySyncActionType.COLLECTION_ADD,
                ShopifySyncActionType.COLLECTION_REMOVE,
            },
        )

    def test_custom_store_missing_registry_never_leaks_sample_gids_and_mixed_variants_hold(self) -> None:
        custom_catalog = {
            "products": {
                "edges": [
                    {
                        "node": {
                            "id": "gid://shopify/Product/888001",
                            "title": "Signature Cotton Tee",
                            "productType": "Apparel",
                            "collections": {"edges": []},
                            "metafields": {"edges": []},
                            "variants": {
                                "edges": [
                                    {
                                        "node": {
                                            "id": "gid://shopify/ProductVariant/988001",
                                            "sku": "MIX-TEE-S",
                                            "price": "1999.00",
                                            "inventoryItem": {
                                                "id": "gid://shopify/InventoryItem/788001",
                                                "harmonizedSystemCode": "",
                                            },
                                        }
                                    },
                                    {
                                        "node": {
                                            "id": "gid://shopify/ProductVariant/988002",
                                            "sku": "MIX-TEE-XL",
                                            "price": "2999.00",
                                            "inventoryItem": {
                                                "id": "gid://shopify/InventoryItem/788002",
                                                "harmonizedSystemCode": "610910",
                                            },
                                        }
                                    },
                                ]
                            },
                        }
                    },
                    {
                        "node": {
                            "id": "gid://shopify/Product/888002",
                            "title": "Botanical Soap Body Wash",
                            "productType": "Personal Care",
                            "collections": {"edges": []},
                            "metafields": {"edges": []},
                            "variants": {
                                "edges": [
                                    {
                                        "node": {
                                            "id": "gid://shopify/ProductVariant/988003",
                                            "sku": "WASH-NO-HSN",
                                            "price": "599.00",
                                            "inventoryItem": {
                                                "id": "gid://shopify/InventoryItem/788003",
                                                "harmonizedSystemCode": "",
                                            },
                                        }
                                    }
                                ]
                            },
                        }
                    },
                ]
            }
        }
        res = audit_shopify_catalog(
            ShopifyAuditRequest(
                shop_domain="real-custom-brand.myshopify.com",
                catalog_json=json.dumps(custom_catalog),
            )
        )
        # Mixed-slab variants on Product 888001 MUST hold product-level writes!
        self.assertTrue(
            any(ex.code == "MIXED_SLAB_VARIANTS_CONFLICT" for ex in res.exceptions)
        )
        # "Botanical Soap Body Wash" without HSN MUST route to manual hold, never bar soap 340111
        self.assertTrue(
            any(
                ex.code == "MISSING_HSN_MANUAL_HOLD"
                and ex.metadata.get("sku") == "WASH-NO-HSN"
                for ex in res.exceptions
            )
        )
        # Single-slab custom store without collection_registry MUST NOT emit sample 500001 GIDs
        single_tee = dict(custom_catalog)
        single_tee["products"]["edges"] = [
            {
                "node": {
                    "id": "gid://shopify/Product/888009",
                    "title": "Single Organic Tee",
                    "productType": "Apparel",
                    "collections": {"edges": []},
                    "metafields": {"edges": []},
                    "variants": {
                        "edges": [
                            {
                                "node": {
                                    "id": "gid://shopify/ProductVariant/988009",
                                    "sku": "SINGLE-TEE",
                                    "price": "1499.00",
                                    "inventoryItem": {
                                        "id": "gid://shopify/InventoryItem/788009",
                                        "harmonizedSystemCode": "610910",
                                    },
                                }
                            }
                        ]
                    },
                }
            }
        ]
        res_single = audit_shopify_catalog(
            ShopifyAuditRequest(
                shop_domain="real-custom-brand.myshopify.com",
                catalog_json=json.dumps(single_tee),
            )
        )
        col_adds = [
            d
            for d in res_single.diffs
            if d.action_type == ShopifySyncActionType.COLLECTION_ADD
        ]
        self.assertEqual(len(col_adds), 1)
        self.assertFalse(col_adds[0].can_apply_via_api)
        self.assertEqual(col_adds[0].graphql_variables, {})

    def test_mixed_valid_and_broken_catalog_and_extreme_discount_block(self) -> None:
        raw = load_sample_shopify_catalog_json()
        payload = json.loads(raw)
        # Add broken negative-price variant to otherwise valid catalog
        payload["products"]["edges"].append(
            {
                "node": {
                    "id": "gid://shopify/Product/810999",
                    "title": "Broken Price Jacket",
                    "productType": "Apparel",
                    "collections": {"edges": []},
                    "metafields": {"edges": []},
                    "variants": {
                        "edges": [
                            {
                                "node": {
                                    "id": "gid://shopify/ProductVariant/910999",
                                    "sku": "BRK-01",
                                    "price": "-10.00",
                                    "inventoryItem": {
                                        "id": "gid://shopify/InventoryItem/710999",
                                        "harmonizedSystemCode": "620442",
                                    },
                                }
                            }
                        ]
                    },
                }
            }
        )
        mixed_audit = audit_shopify_catalog(ShopifyAuditRequest(catalog_json=json.dumps(payload)))
        self.assertEqual(mixed_audit.safe_end_state, SafeEndState.HARD_INTEGRITY_BLOCK)
        exec_ids = [d.diff_id for d in mixed_audit.diffs if d.can_apply_via_api]
        approved, _, exs = validate_approved_diffs(mixed_audit, exec_ids, True)
        self.assertEqual(approved, [])
        self.assertTrue(any(ex.code == "INVALID_VARIANT_PRICE" for ex in exs))

        # Extreme 99.99% discount on Rs 1.00 apparel must block cleanly
        disc_payload = {
            "products": {
                "edges": [
                    {
                        "node": {
                            "id": "gid://shopify/Product/810888",
                            "title": "Zero Price Discount Tee",
                            "productType": "Apparel",
                            "collections": {"edges": []},
                            "metafields": {"edges": []},
                            "variants": {
                                "edges": [
                                    {
                                        "node": {
                                            "id": "gid://shopify/ProductVariant/910888",
                                            "sku": "DISC-ERR-01",
                                            "price": "1.00",
                                            "planned_discount_pct": "99.99",
                                            "inventoryItem": {
                                                "id": "gid://shopify/InventoryItem/710888",
                                                "harmonizedSystemCode": "610910",
                                            },
                                        }
                                    }
                                ]
                            },
                        }
                    }
                ]
            }
        }
        disc_audit = audit_shopify_catalog(
            ShopifyAuditRequest(catalog_json=json.dumps(disc_payload))
        )
        self.assertEqual(disc_audit.safe_end_state, SafeEndState.HARD_INTEGRITY_BLOCK)
        self.assertTrue(
            any(ex.code == "INVALID_PLANNED_DISCOUNT" for ex in disc_audit.exceptions)
        )

    def test_4digit_hsn_upgrade_above_5cr_and_unlisted_hold(self) -> None:
        raw = load_sample_shopify_catalog_json()
        payload = json.loads(raw)
        # Set LMN-TEE-01 HSN to uniform 4-digit "6109" under AATO > Rs 5 Cr
        payload["products"]["edges"][0]["node"]["variants"]["edges"][0]["node"][
            "inventoryItem"
        ]["harmonizedSystemCode"] = "6109"
        res = audit_shopify_catalog(
            ShopifyAuditRequest(
                aato_inr=Decimal("65000000.00"),
                catalog_json=json.dumps(payload),
            )
        )
        tee_hsn = [
            d
            for d in res.diffs
            if d.sku == "LMN-TEE-01" and d.action_type == ShopifySyncActionType.INVENTORY_ITEM_HSN
        ]
        self.assertEqual(len(tee_hsn), 1)
        self.assertEqual(tee_hsn[0].proposed_hsn, "610910")
        self.assertTrue(tee_hsn[0].can_apply_via_api)

    def test_api_version_below_2026_07_and_ssrf_domains_blocked(self) -> None:
        raw = load_sample_shopify_catalog_json()
        old_ver = audit_shopify_catalog(
            ShopifyAuditRequest(api_version="2025-10", catalog_json=raw)
        )
        self.assertEqual(old_ver.safe_end_state, SafeEndState.HARD_INTEGRITY_BLOCK)
        self.assertTrue(
            any(ex.code == "UNSUPPORTED_SHOPIFY_API_VERSION" for ex in old_ver.exceptions)
        )

        for bad_domain in (
            "https://evil.com/admin",
            "127.0.0.1:8000",
            "169.254.169.254",
            "store.myshopify.com.evil.org",
            "-bad.myshopify.com",
        ):
            bad_res = audit_shopify_catalog(
                ShopifyAuditRequest(shop_domain=bad_domain, catalog_json=raw)
            )
            self.assertEqual(bad_res.safe_end_state, SafeEndState.HARD_INTEGRITY_BLOCK)
            self.assertTrue(
                any(ex.code == "INVALID_SHOP_DOMAIN" for ex in bad_res.exceptions)
            )

    def test_apply_gate_requires_human_approval_and_blocks_holds(self) -> None:
        raw = load_sample_shopify_catalog_json()
        audit = audit_shopify_catalog(ShopifyAuditRequest(catalog_json=raw))
        exec_ids = [d.diff_id for d in audit.diffs if d.can_apply_via_api]

        # Must block when explicit_founder_approval is False
        approved, _, exs = validate_approved_diffs(audit, exec_ids, False)
        self.assertEqual(approved, [])
        self.assertTrue(any(ex.code == "HUMAN_APPROVAL_REQUIRED" for ex in exs))

        # Must block trying to apply non-executable price advisory or CA hold card
        hold_ids = [d.diff_id for d in audit.diffs if not d.can_apply_via_api]
        approved2, rejected2, exs2 = validate_approved_diffs(audit, hold_ids[:1], True)
        self.assertEqual(approved2, [])
        self.assertEqual(len(rejected2), 1)
        self.assertTrue(any(ex.code == "NON_EXECUTABLE_DIFF_BLOCKED" for ex in exs2))

        # Must block unknown diff IDs
        approved3, _, exs3 = validate_approved_diffs(audit, ["SHP-FAKE-999"], True)
        self.assertEqual(approved3, [])
        self.assertTrue(any(ex.code == "UNKNOWN_DIFF_ID" for ex in exs3))

        # Global bad domain even with valid catalog MUST block apply gate
        bad_audit = audit_shopify_catalog(
            ShopifyAuditRequest(shop_domain="evil.com", catalog_json=raw)
        )
        approved4, _, exs4 = validate_approved_diffs(bad_audit, exec_ids[:1], True)
        self.assertEqual(approved4, [])
        self.assertTrue(any(ex.code == "INVALID_SHOP_DOMAIN" for ex in exs4))

    def test_live_mock_transport_2026_07_and_token_secrecy(self) -> None:
        raw = load_sample_shopify_catalog_json()
        audit = audit_shopify_catalog(
            ShopifyAuditRequest(catalog_json=raw, tax_mode=ShopifyTaxMode.MANAGED_MODE)
        )
        exec_cards = [d for d in audit.diffs if d.can_apply_via_api][:3]

        captured_urls: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            captured_urls.append(str(request.url))
            payload = json.loads(request.content.decode("utf-8"))
            query = payload.get("query", "")
            self.assertNotIn("collectionAddProducts", query)
            if "inventoryItemUpdate" in query:
                return httpx.Response(
                    200,
                    json={"data": {"inventoryItemUpdate": {"userErrors": []}}},
                )
            if "metafieldsSet" in query:
                return httpx.Response(
                    200,
                    json={"data": {"metafieldsSet": {"userErrors": []}}},
                )
            return httpx.Response(
                200,
                json={"data": {"collectionUpdate": {"userErrors": []}}},
            )

        secret = "shpat_super_secret_test_token_do_not_leak"
        gql = ShopifyGraphQLClient(
            access_token=secret,
            offline_mode=False,
            transport=httpx.MockTransport(handler),
        )
        mode, records, exs = gql.execute_mutations(
            shop_domain="lemon-apparel-studio.myshopify.com",
            api_version="2026-07",
            diffs=exec_cards,
            execute_live=True,
        )
        self.assertEqual(mode, "live_shopify_2026_07")
        self.assertEqual(exs, [])
        self.assertEqual(len(records), 3)
        self.assertTrue(all(r.status == "applied_live" for r in records))
        self.assertTrue(
            all(
                u == "https://lemon-apparel-studio.myshopify.com/admin/api/2026-07/graphql.json"
                for u in captured_urls
            )
        )
        serialized = json.dumps([r.model_dump(mode="json") for r in records])
        self.assertNotIn(secret, serialized)

    def test_malformed_http_200_null_response_and_live_offline_fallback_and_partial_variants(self) -> None:
        raw = load_sample_shopify_catalog_json()
        audit = audit_shopify_catalog(ShopifyAuditRequest(catalog_json=raw))
        exec_cards = [d for d in audit.diffs if d.can_apply_via_api][:2]

        # 1. Malformed HTML / null GraphQL data on HTTP 200 MUST fail closed (never applied_live!)
        def bad_200_handler(request: httpx.Request) -> httpx.Response:
            payload = json.loads(request.content.decode("utf-8"))
            if "inventoryItemUpdate" in payload.get("query", ""):
                return httpx.Response(200, text="<html>502 Bad Gateway</html>")
            return httpx.Response(200, json={"data": {"metafieldsSet": None}})

        gql_bad = ShopifyGraphQLClient(
            access_token="shpat_fake",
            offline_mode=False,
            transport=httpx.MockTransport(bad_200_handler),
        )
        _, bad_records, bad_exs = gql_bad.execute_mutations(
            shop_domain="lemon-apparel-studio.myshopify.com",
            api_version="2026-07",
            diffs=exec_cards,
            execute_live=True,
        )
        self.assertEqual(len(bad_records), 2)
        self.assertTrue(all(r.status == "failed" for r in bad_records))
        self.assertTrue(
            all(ex.code == "SHOPIFY_GRAPHQL_MALFORMED_RESPONSE" for ex in bad_exs)
        )

        # 2. Requesting execute_live=True while offline/no-token MUST surface NEEDS_REVIEW warning (HTTP 422)
        exec_ids = [d.diff_id for d in exec_cards]
        r_live_skip = self.client.post(
            "/api/v1/shopify/apply-diffs",
            json={
                "shop_domain": "lemon-apparel-studio.myshopify.com",
                "api_version": "2026-07",
                "catalog_json": raw,
                "approved_diff_ids": exec_ids,
                "explicit_founder_approval": True,
                "execute_live": True,
                "persist_audit": False,
            },
        )
        self.assertEqual(r_live_skip.status_code, 422)
        live_body = r_live_skip.json()
        self.assertEqual(live_body["safe_end_state"], "needs_review")
        self.assertTrue(
            any(
                ex["code"] == "LIVE_SHOPIFY_CREDENTIALS_MISSING"
                for ex in live_body["result"]["exceptions"]
            )
        )

        # 3. Partially-resolved multi-variant product (1 valid + 1 unlisted 340130 on same Product)
        # MUST NOT emit product-level collectionUpdate or metafieldsSet!
        partial_catalog = {
            "collection_registry": {
                "gst-5-essentials": {
                    "id": "gid://shopify/Collection/500005",
                    "source_id": "gid://shopify/CollectionConditionsSource/600005",
                }
            },
            "products": {
                "edges": [
                    {
                        "node": {
                            "id": "gid://shopify/Product/889001",
                            "title": "Bath Combo Pack",
                            "productType": "Personal Care",
                            "collections": {"edges": []},
                            "metafields": {"edges": []},
                            "variants": {
                                "edges": [
                                    {
                                        "node": {
                                            "id": "gid://shopify/ProductVariant/989001",
                                            "sku": "BATH-SOAP",
                                            "price": "399.00",
                                            "inventoryItem": {
                                                "id": "gid://shopify/InventoryItem/789001",
                                                "harmonizedSystemCode": "340111",
                                            },
                                        }
                                    },
                                    {
                                        "node": {
                                            "id": "gid://shopify/ProductVariant/989002",
                                            "sku": "BATH-WASH",
                                            "price": "549.00",
                                            "inventoryItem": {
                                                "id": "gid://shopify/InventoryItem/789002",
                                                "harmonizedSystemCode": "340130",
                                            },
                                        }
                                    },
                                ]
                            },
                        }
                    }
                ]
            },
        }
        p_audit = audit_shopify_catalog(
            ShopifyAuditRequest(
                shop_domain="lemon-apparel-studio.myshopify.com",
                catalog_json=json.dumps(partial_catalog),
            )
        )
        self.assertTrue(
            any(ex.code == "PARTIAL_VARIANT_PRODUCT_HOLD" for ex in p_audit.exceptions)
        )
        self.assertFalse(
            any(
                d.action_type
                in {
                    ShopifySyncActionType.METAFIELDS_GST,
                    ShopifySyncActionType.COLLECTION_ADD,
                    ShopifySyncActionType.COLLECTION_REMOVE,
                }
                for d in p_audit.diffs
            )
        )

    def test_api_roundtrip_audit_apply_and_sqlite_audit_log(self) -> None:
        r_sample = self.client.get("/api/v1/shopify/sample-catalog")
        self.assertEqual(r_sample.status_code, 200)
        sample_data = r_sample.json()

        r_audit = self.client.post(
            "/api/v1/shopify/audit",
            json={
                "shop_domain": sample_data["shop_domain"],
                "api_version": sample_data["api_version"],
                "tax_mode": sample_data["tax_mode"],
                "aato_inr": sample_data["aato_inr"],
                "catalog_json": sample_data["catalog_json"],
            },
        )
        self.assertEqual(r_audit.status_code, 422)
        audit_body = r_audit.json()["result"]
        exec_ids = [d["diff_id"] for d in audit_body["diffs"] if d["can_apply_via_api"]]
        self.assertEqual(len(exec_ids), 8)

        # Unapproved apply MUST return 422
        r_no = self.client.post(
            "/api/v1/shopify/apply-diffs",
            json={
                "shop_domain": sample_data["shop_domain"],
                "api_version": sample_data["api_version"],
                "catalog_json": sample_data["catalog_json"],
                "approved_diff_ids": exec_ids,
                "explicit_founder_approval": False,
            },
        )
        self.assertEqual(r_no.status_code, 422)

        # Explicitly approved offline sync MUST return 200 and log audit event in SQLite
        r_yes = self.client.post(
            "/api/v1/shopify/apply-diffs",
            json={
                "shop_domain": sample_data["shop_domain"],
                "api_version": sample_data["api_version"],
                "catalog_json": sample_data["catalog_json"],
                "approved_diff_ids": exec_ids,
                "explicit_founder_approval": True,
                "execute_live": False,
                "persist_audit": True,
            },
        )
        self.assertEqual(r_yes.status_code, 200)
        yes_body = r_yes.json()
        self.assertEqual(yes_body["mode"], "offline_simulation")
        self.assertEqual(yes_body["applied_count"], 8)
        self.assertEqual(Decimal(yes_body["cost_inr"]), Decimal("0.00"))
        self.assertIn("Policy 1.2.1", yes_body["policy_1_2_1_notice"])

        ws = self.store.get_workspace_state()
        self.assertTrue(
            any(e.action == "shopify_sync_applied" for e in ws.audit_events)
        )

        # Verify frontend serves Astryx app and Shopify module has zero razorpay references (Policy 1.2.1)
        r_home = self.client.get("/")
        self.assertEqual(r_home.status_code, 200)
        self.assertIn('id="root"', r_home.text)
        shopify_tsx = (
            Path(__file__).resolve().parents[1]
            / "frontend"
            / "src"
            / "features"
            / "setup"
            / "ShopifyConnectSection.tsx"
        )
        self.assertTrue(shopify_tsx.exists())
        self.assertNotIn("razorpay", shopify_tsx.read_text(encoding="utf-8").lower())


if __name__ == "__main__":
    unittest.main()
