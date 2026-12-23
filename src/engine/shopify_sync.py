"""Deterministic Two-Way Shopify GraphQL 2026-07+ GST 2.0 Compliance Diff Engine.

Enforces:
- Admin GraphQL API version >= 2026-07 (rejects legacy versions).
- Strict *.myshopify.com SSRF domain validation.
- Non-deprecated GraphQL 2026-07+ composable mutations ONLY:
  inventoryItemUpdate, metafieldsSet, collectionUpdate (CollectionUpdateInput sourcesToUpdate).
- Multi-variant product-level slab conflict guard & fail-closed batch integrity.
- Managed Mode awareness: never attempts blocked India tax-override API writes.
- Zero AI/HTTP imports and zero floats (strict Decimal money & integer percentages).
"""

from __future__ import annotations

import json
import re
from collections import defaultdict
from decimal import Decimal, InvalidOperation
from functools import lru_cache
from src.paths import get_resource_root
from typing import Any

from src.engine.gst import (
    FIVE_CRORE_INR,
    UNIFORM_4DIGIT_HEADINGS,
    VALID_STATE_CODES,
    _q,
    compute_apparel_gst,
    lookup_hsn,
    validate_hsn_digits,
)
from src.ingest.shopify_csv import normalize_state_code
from src.schema import (
    HSNEntry,
    MAX_SAFE_MONEY,
    ReconciliationException,
    SafeEndState,
    ShopifyAppliedMutationRecord,
    ShopifyAuditRequest,
    ShopifyAuditResult,
    ShopifyComplianceDiffCard,
    ShopifySyncActionType,
    ShopifyTaxMode,
    ShopifyVariantSnapshot,
    TriageBucket,
)

ZERO = Decimal("0.00")
HUNDRED = Decimal("100")
MAX_CATALOG_BYTES = 5 * 1024 * 1024
DEFAULT_SAFE_APPAREL_MRP = Decimal("2625.00")
SAMPLE_SHOP_DOMAIN = "lemon-apparel-studio.myshopify.com"

SHOP_DOMAIN_RE = re.compile(
    r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.myshopify\.com$"
)
API_VERSION_RE = re.compile(r"^(20[2-9][0-9])-(01|04|07|10)$")

PRODUCT_GID_PREFIX = "gid://shopify/Product/"
VARIANT_GID_PREFIX = "gid://shopify/ProductVariant/"
INVENTORY_GID_PREFIX = "gid://shopify/InventoryItem/"
COLLECTION_GID_PREFIX = "gid://shopify/Collection/"
ANY_SHOPIFY_GID_PREFIX = "gid://shopify/"

ROOT = get_resource_root()
SAMPLE_CATALOG_PATH = ROOT / "datasets" / "sample_shopify_catalog" / "products_2026_07.json"

MANAGED_MODE_GUIDE_STEPS: tuple[str, ...] = (
    "In Shopify Admin, open Settings -> Taxes and duties -> India (Managed Mode).",
    "Do not try to edit GST rates via API — Shopify blocks programmatic India tax-override creation in Managed Mode.",
    "Create manual collections matching Lemon's handles (gst-5-apparel, gst-18-apparel, gst-5-essentials, gst-18-standard) and link each once under India Tax Overrides.",
    "Approve Lemon's sync cards below so Lemon updates collection membership via 2026-07 collectionUpdate (sourcesToUpdate) and stamps verified HSNs via inventoryItemUpdate + metafieldsSet.",
)

POLICY_1_2_1_NOTICE = (
    "Shopify Policy 1.2.1 Billing Isolation: Tier 1 Shopify App Store plan (Rs 1,499/mo) "
    "uses Shopify Billing API only — zero external Razorpay links appear inside Shopify views."
)

INVENTORY_ITEM_UPDATE_MUTATION = (
    "mutation lemonInventoryHsnUpdate($id: ID!, $input: InventoryItemInput!) {\n"
    "  inventoryItemUpdate(id: $id, input: $input) {\n"
    "    inventoryItem { id harmonizedSystemCode }\n"
    "    userErrors { field message }\n"
    "  }\n"
    "}"
)

METAFIELDS_SET_MUTATION = (
    "mutation lemonGstMetafieldsSet($metafields: [MetafieldsSetInput!]!) {\n"
    "  metafieldsSet(metafields: $metafields) {\n"
    "    metafields { id namespace key value }\n"
    "    userErrors { field message code }\n"
    "  }\n"
    "}"
)

# Shopify Admin GraphQL 2026-07 composable collections: non-destructive selectionsToAdd / selectionsToRemove
COLLECTION_UPDATE_2026_07_MUTATION = (
    "mutation lemonCollectionSourcesUpdate($collection: CollectionUpdateInput!) {\n"
    "  collectionUpdate(collection: $collection) {\n"
    "    collection { id handle }\n"
    "    userErrors { field message }\n"
    "  }\n"
    "}"
)

KEYWORD_HSN_RULES: tuple[tuple[tuple[str, ...], str], ...] = (
    (("t-shirt", "tshirt", "tee", "singlet", "vest"), "610910"),
    (("hoodie", "sweatshirt", "pullover", "fleece"), "611020"),
    (("trouser", "pant", "cargo", "chino", "shorts", "jeans"), "620342"),
    (("dress", "co-ord", "coord", "kurti", "kurta", "top"), "620442"),
    (("shirt",), "620520"),
    (("cap", "hat", "beanie"), "650500"),
    (("sneaker", "shoe", "footwear", "slide", "loafer"), "640411"),
    (("perfume", "eau de parfum", "fragrance", "mist"), "330300"),
    (("shampoo", "hair wash", "hairwash"), "330510"),
    (("serum", "moisturizer", "sunscreen", "cream", "lipstick", "face wash"), "330499"),
    (("soap", "bath bar"), "340111"),
    (("biscuit", "cookie"), "190531"),
    (("namkeen", "makhana", "trail mix", "chips"), "210690"),
    (("soda", "cola", "aerated", "energy drink"), "220210"),
    (("carton", "mailer box", "corrugated"), "481910"),
)

AMBIGUOUS_LIQUID_WASH_TERMS = ("body wash", "shower gel", "cleanser", "liquid wash", "liquid soap")


def load_sample_shopify_catalog_json() -> str:
    """Read the bundled realistic Shopify 2026-07 GraphQL product catalog JSON."""
    return SAMPLE_CATALOG_PATH.read_text(encoding="utf-8")


def validate_shop_domain(domain: str) -> tuple[str, str | None]:
    """Validate and normalize a *.myshopify.com domain without SSRF risks."""
    cleaned = domain.strip().lower()
    if not cleaned:
        return "", "Shop domain is required (e.g. your-brand.myshopify.com)."
    if not SHOP_DOMAIN_RE.match(cleaned):
        return (
            cleaned,
            f"Invalid Shopify domain '{domain}'. Only lowercase '<store>.myshopify.com' "
            "hostnames without http://, paths, ports, or IP addresses are allowed.",
        )
    return cleaned, None


def validate_shopify_api_version(version: str) -> tuple[bool, str | None]:
    """Enforce Shopify Admin GraphQL version >= 2026-07."""
    cleaned = version.strip()
    m = API_VERSION_RE.match(cleaned)
    if not m:
        return (
            False,
            f"Invalid Shopify API version '{version}'. Expected quarterly release format "
            "YYYY-MM (2026-07 or newer).",
        )
    year = int(m.group(1))
    month = int(m.group(2))
    if (year, month) < (2026, 7):
        return (
            False,
            f"Shopify API version '{cleaned}' is older than minimum required 2026-07 "
            "(deprecated collection mutations are blocked).",
        )
    return True, None


def _parse_decimal_str(raw: Any) -> Decimal | None:
    if raw is None or isinstance(raw, bool):
        return None
    text = str(raw).strip()
    if not text:
        return None
    try:
        val = Decimal(text)
    except InvalidOperation:
        return None
    if not val.is_finite() or abs(val) > MAX_SAFE_MONEY:
        return None
    return _q(val)


@lru_cache(maxsize=4096)
def _propose_hsn_from_product(title: str, product_type: str) -> str | None:
    """Propose a curated 6-digit HSN ONLY when exactly one unambiguous rule matches."""
    haystack = f" {title.lower()} {product_type.lower()} "
    if any(term in haystack for term in AMBIGUOUS_LIQUID_WASH_TERMS):
        return None
    matched_codes: set[str] = set()
    for keywords, code in KEYWORD_HSN_RULES:
        for kw in keywords:
            if re.search(rf"\b{re.escape(kw)}s?\b", haystack):
                matched_codes.add(code)
                break
    if len(matched_codes) == 1:
        return next(iter(matched_codes))
    return None


def _collection_handle_for_entry(entry: HSNEntry, legal_rate_pct: int) -> str:
    is_apparel_or_footwear = entry.category in {"apparel", "footwear"} or entry.chapter in {
        "61",
        "62",
        "64",
    }
    if is_apparel_or_footwear:
        return "gst-5-apparel" if legal_rate_pct == 5 else "gst-18-apparel"
    if legal_rate_pct == 5:
        return "gst-5-essentials"
    if legal_rate_pct == 40:
        return "gst-40-special"
    return "gst-18-standard"


def _extract_edges(container: Any) -> list[dict[str, Any]]:
    if not isinstance(container, dict):
        return []
    edges = container.get("edges")
    if isinstance(edges, list):
        out: list[dict[str, Any]] = []
        for edge in edges:
            if isinstance(edge, dict) and isinstance(edge.get("node"), dict):
                out.append(edge["node"])
            elif isinstance(edge, dict) and "id" in edge:
                out.append(edge)
        return out
    nodes = container.get("nodes")
    if isinstance(nodes, list):
        return [n for n in nodes if isinstance(n, dict)]
    return []


def _merge_collection_registry_entry(
    registry: dict[str, dict[str, str]],
    handle: str,
    raw_val: Any,
) -> None:
    clean_handle = handle.strip()
    if not clean_handle:
        return
    if isinstance(raw_val, str):
        cid = raw_val.strip()
        if cid.startswith(COLLECTION_GID_PREFIX):
            existing = registry.get(clean_handle, {})
            registry[clean_handle] = {"id": cid, "source_id": existing.get("source_id", "")}
    elif isinstance(raw_val, dict):
        cid = str(raw_val.get("id", "")).strip()
        sid = str(raw_val.get("source_id", "")).strip()
        if cid.startswith(COLLECTION_GID_PREFIX):
            entry = dict(registry.get(clean_handle, {}))
            entry["id"] = cid
            if sid.startswith(ANY_SHOPIFY_GID_PREFIX):
                entry["source_id"] = sid
            registry[clean_handle] = entry


def parse_shopify_catalog_json(
    raw_json: str,
    explicit_registry: dict[str, Any] | None = None,
) -> tuple[list[ShopifyVariantSnapshot], dict[str, dict[str, str]], list[ReconciliationException]]:
    """Parse Shopify Admin GraphQL 2026-07 catalog JSON into exact Decimal snapshots."""
    exceptions: list[ReconciliationException] = []
    registry: dict[str, dict[str, str]] = {}
    if explicit_registry:
        for k, v in explicit_registry.items():
            if isinstance(k, str):
                _merge_collection_registry_entry(registry, k, v)

    raw_bytes = raw_json.encode("utf-8", errors="replace")
    if not raw_json.strip():
        exceptions.append(
            ReconciliationException(
                source="shopify_sync",
                code="EMPTY_CATALOG_JSON",
                severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                bucket=TriageBucket.A,
                amount_diff=ZERO,
                narration="Shopify catalog JSON is empty. Scan the sample store or paste 2026-07 GraphQL product JSON.",
            )
        )
        return [], registry, exceptions

    if len(raw_bytes) > MAX_CATALOG_BYTES:
        exceptions.append(
            ReconciliationException(
                source="shopify_sync",
                code="CATALOG_TOO_LARGE",
                severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                bucket=TriageBucket.A,
                amount_diff=ZERO,
                narration="Shopify catalog JSON exceeds the 5 MB safety limit.",
            )
        )
        return [], registry, exceptions

    try:
        parsed = json.loads(raw_json, parse_float=str, parse_int=str)
    except json.JSONDecodeError as exc:
        exceptions.append(
            ReconciliationException(
                source="shopify_sync",
                code="INVALID_CATALOG_JSON",
                severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                bucket=TriageBucket.A,
                amount_diff=ZERO,
                narration=f"Invalid Shopify catalog JSON: {exc.msg}.",
            )
        )
        return [], registry, exceptions

    if not isinstance(parsed, dict):
        exceptions.append(
            ReconciliationException(
                source="shopify_sync",
                code="INVALID_CATALOG_SHAPE",
                severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                bucket=TriageBucket.A,
                amount_diff=ZERO,
                narration="Shopify catalog payload must be a JSON object.",
            )
        )
        return [], registry, exceptions

    embedded_reg = parsed.get("collection_registry")
    if isinstance(embedded_reg, dict):
        for k, v in embedded_reg.items():
            if isinstance(k, str):
                _merge_collection_registry_entry(registry, k, v)

    root_data = parsed.get("data") if isinstance(parsed.get("data"), dict) else parsed
    products_obj = root_data.get("products") if isinstance(root_data, dict) else None
    product_nodes = _extract_edges(products_obj)
    if not product_nodes:
        exceptions.append(
            ReconciliationException(
                source="shopify_sync",
                code="NO_SHOPIFY_PRODUCTS_FOUND",
                severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                bucket=TriageBucket.A,
                amount_diff=ZERO,
                narration="No Shopify products were found under products.edges / data.products.edges.",
            )
        )
        return [], registry, exceptions

    snapshots: list[ShopifyVariantSnapshot] = []
    for p_node in product_nodes:
        product_id = str(p_node.get("id", "")).strip()
        title = str(p_node.get("title", "")).strip() or "Unnamed Product"
        product_type = str(p_node.get("productType", "")).strip()

        if not product_id.startswith(PRODUCT_GID_PREFIX):
            exceptions.append(
                ReconciliationException(
                    source="shopify_sync",
                    code="INVALID_PRODUCT_GID",
                    severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                    bucket=TriageBucket.A,
                    amount_diff=ZERO,
                    narration=f"Product '{title}' has invalid Shopify GID '{product_id}'.",
                )
            )
            continue

        col_nodes = _extract_edges(p_node.get("collections"))
        col_handles: list[str] = []
        col_ids: dict[str, str] = {}
        for c in col_nodes:
            handle = str(c.get("handle", "")).strip()
            cid = str(c.get("id", "")).strip()
            sid = str(c.get("source_id", "")).strip()
            if handle:
                col_handles.append(handle)
                if cid.startswith(COLLECTION_GID_PREFIX):
                    col_ids[handle] = cid
                    _merge_collection_registry_entry(
                        registry,
                        handle,
                        {"id": cid, "source_id": sid} if sid else cid,
                    )

        mf_nodes = _extract_edges(p_node.get("metafields"))
        lemon_mfs: dict[str, str] = {}
        for mf in mf_nodes:
            ns = str(mf.get("namespace", "")).strip()
            key = str(mf.get("key", "")).strip()
            val = str(mf.get("value", "")).strip()
            if ns == "lemon_gst" and key:
                lemon_mfs[key] = val

        variant_nodes = _extract_edges(p_node.get("variants"))
        if not variant_nodes:
            exceptions.append(
                ReconciliationException(
                    source="shopify_sync",
                    code="PRODUCT_MISSING_VARIANTS",
                    severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                    bucket=TriageBucket.A,
                    amount_diff=ZERO,
                    narration=f"Product '{title}' has zero Shopify variants.",
                )
            )
            continue

        for v_node in variant_nodes:
            variant_id = str(v_node.get("id", "")).strip()
            sku = str(v_node.get("sku", "")).strip() or variant_id.rsplit("/", 1)[-1]
            if not variant_id.startswith(VARIANT_GID_PREFIX):
                exceptions.append(
                    ReconciliationException(
                        source="shopify_sync",
                        code="INVALID_VARIANT_GID",
                        severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                        bucket=TriageBucket.A,
                        amount_diff=ZERO,
                        narration=f"SKU '{sku}' has invalid variant GID '{variant_id}'.",
                    )
                )
                continue

            inv = v_node.get("inventoryItem")
            inv_id = str(inv.get("id", "")).strip() if isinstance(inv, dict) else ""
            raw_hsn = (
                str(inv.get("harmonizedSystemCode") or "").strip()
                if isinstance(inv, dict)
                else ""
            )
            if not inv_id.startswith(INVENTORY_GID_PREFIX):
                exceptions.append(
                    ReconciliationException(
                        source="shopify_sync",
                        code="INVALID_INVENTORY_ITEM_GID",
                        severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                        bucket=TriageBucket.A,
                        amount_diff=ZERO,
                        narration=f"SKU '{sku}' has missing/invalid inventoryItem GID '{inv_id}'.",
                    )
                )
                continue

            price = _parse_decimal_str(v_node.get("price"))
            if price is None or price <= ZERO:
                exceptions.append(
                    ReconciliationException(
                        source="shopify_sync",
                        code="INVALID_VARIANT_PRICE",
                        severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                        bucket=TriageBucket.A,
                        amount_diff=ZERO,
                        narration=f"SKU '{sku}' price must be positive and within safe Decimal bounds.",
                    )
                )
                continue

            disc_pct = _parse_decimal_str(v_node.get("planned_discount_pct", "0.00"))
            if disc_pct is None or disc_pct < ZERO or disc_pct >= HUNDRED:
                exceptions.append(
                    ReconciliationException(
                        source="shopify_sync",
                        code="INVALID_PLANNED_DISCOUNT",
                        severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                        bucket=TriageBucket.A,
                        amount_diff=ZERO,
                        narration=f"SKU '{sku}' planned discount must be >= 0% and < 100%.",
                    )
                )
                continue

            raw_units = str(v_node.get("monthly_units", "0")).strip()
            try:
                monthly_units = int(raw_units) if raw_units else 0
            except ValueError:
                monthly_units = -1
            if monthly_units < 0 or monthly_units > 10000000:
                exceptions.append(
                    ReconciliationException(
                        source="shopify_sync",
                        code="INVALID_MONTHLY_UNITS",
                        severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                        bucket=TriageBucket.A,
                        amount_diff=ZERO,
                        narration=f"SKU '{sku}' monthly_units must be a valid non-negative integer.",
                    )
                )
                continue

            snapshots.append(
                ShopifyVariantSnapshot(
                    product_id=product_id,
                    variant_id=variant_id,
                    inventory_item_id=inv_id,
                    sku=sku,
                    title=title,
                    product_type=product_type,
                    price_inr=price,
                    planned_discount_pct=disc_pct,
                    monthly_units=monthly_units,
                    current_hsn=raw_hsn,
                    current_collections=tuple(col_handles),
                    current_collection_ids=col_ids,
                    current_metafields=lemon_mfs,
                )
            )

    return snapshots, registry, exceptions


def _unique_diff_id(sku: str, tag: str, used_ids: set[str]) -> str:
    safe_sku = re.sub(r"[^A-Za-z0-9_-]+", "-", sku.strip()).strip("-") or "SKU"
    base = f"SHP-{safe_sku}-{tag}"
    candidate = base
    counter = 2
    while candidate in used_ids:
        candidate = f"{base}-V{counter}"
        counter += 1
    used_ids.add(candidate)
    return candidate


def _evaluate_variant_gst_context(
    snap: ShopifyVariantSnapshot,
    *,
    aato_inr: Decimal,
    seller_state: str,
    buyer_state: str,
    used_ids: set[str],
) -> tuple[
    HSNEntry | None,
    str,
    int | None,
    str | None,
    list[ShopifyComplianceDiffCard],
    list[ReconciliationException],
    list[str],
]:
    """Resolve HSN + GST 2.0 slab & per-variant checks (before product-level grouping)."""
    cards: list[ShopifyComplianceDiffCard] = []
    exceptions: list[ReconciliationException] = []
    warnings: list[str] = []

    raw_hsn = snap.current_hsn.strip()
    proposed_hsn = raw_hsn
    entry: HSNEntry | None = None

    if raw_hsn == "":
        guessed = _propose_hsn_from_product(snap.title, snap.product_type)
        if guessed is None:
            msg = (
                f"{snap.sku} ({snap.title}) has no Shopify HSN code and could not be matched "
                "unambiguously — hold for founder/CA HSN confirmation."
            )
            warnings.append(msg)
            exceptions.append(
                ReconciliationException(
                    source="shopify_sync",
                    code="MISSING_HSN_MANUAL_HOLD",
                    severity=SafeEndState.NEEDS_REVIEW,
                    bucket=TriageBucket.C,
                    amount_diff=snap.price_inr,
                    narration=msg,
                    metadata={"sku": snap.sku},
                )
            )
            cards.append(
                ShopifyComplianceDiffCard(
                    diff_id=_unique_diff_id(snap.sku, "HSN-HOLD", used_ids),
                    product_id=snap.product_id,
                    variant_id=snap.variant_id,
                    inventory_item_id=snap.inventory_item_id,
                    sku=snap.sku,
                    title=snap.title,
                    action_type=ShopifySyncActionType.HSN_MANUAL_REVIEW,
                    safe_end_state=SafeEndState.NEEDS_REVIEW,
                    can_apply_via_api=False,
                    current_hsn="",
                    proposed_hsn="",
                    plain_english_title=f"{snap.sku}: Missing HSN — Confirm Code With CA",
                    plain_english_reason=msg,
                    plain_english_impact="Blocked from auto-sync so Lemon never stamps a wrong GST slab.",
                )
            )
            return None, "", None, None, cards, exceptions, warnings
        proposed_hsn = guessed
        entry = lookup_hsn(proposed_hsn)
    else:
        if not validate_hsn_digits(raw_hsn, aato_inr, is_b2b=True):
            if (
                aato_inr > FIVE_CRORE_INR
                and len(raw_hsn) == 4
                and raw_hsn in UNIFORM_4DIGIT_HEADINGS
                and lookup_hsn(raw_hsn) is not None
            ):
                upgraded = lookup_hsn(raw_hsn)
                if upgraded is None:
                    raise RuntimeError(
                        f"HSN '{raw_hsn}' catalog entry unexpectedly missing during upgrade."
                    )
                proposed_hsn = upgraded.code
                entry = upgraded
            else:
                msg = (
                    f"{snap.sku} ({snap.title}) has invalid Table 12 HSN '{raw_hsn}' for AATO "
                    f"Rs {aato_inr}."
                )
                exceptions.append(
                    ReconciliationException(
                        source="shopify_sync",
                        code="TABLE12_HSN_FORMAT_INVALID",
                        severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                        bucket=TriageBucket.A,
                        amount_diff=snap.price_inr,
                        narration=msg,
                        metadata={"sku": snap.sku, "hsn": raw_hsn},
                    )
                )
                cards.append(
                    ShopifyComplianceDiffCard(
                        diff_id=_unique_diff_id(snap.sku, "HSN-INVALID", used_ids),
                        product_id=snap.product_id,
                        variant_id=snap.variant_id,
                        inventory_item_id=snap.inventory_item_id,
                        sku=snap.sku,
                        title=snap.title,
                        action_type=ShopifySyncActionType.HSN_MANUAL_REVIEW,
                        safe_end_state=SafeEndState.HARD_INTEGRITY_BLOCK,
                        can_apply_via_api=False,
                        current_hsn=raw_hsn,
                        proposed_hsn="",
                        plain_english_title=f"{snap.sku}: Invalid HSN '{raw_hsn}' Blocked",
                        plain_english_reason=msg,
                        plain_english_impact="Must be 6 or 8 ASCII digits (or valid 4 digits <= Rs 5 Cr).",
                    )
                )
                return None, "", None, None, cards, exceptions, warnings
        else:
            entry = lookup_hsn(raw_hsn)

    if entry is None:
        msg = (
            f"{snap.sku} ({snap.title}) uses HSN '{raw_hsn}' which is unlisted in Lemon's "
            "verified GST 2.0 catalog (for example, 340130 liquid body wash is NOT a 5% bar soap 340111). "
            "Held for CA/HSN verification before updating Shopify tax collections."
        )
        warnings.append(msg)
        exceptions.append(
            ReconciliationException(
                source="shopify_sync",
                code="TABLE12_HSN_UNLISTED_HOLD",
                severity=SafeEndState.NEEDS_REVIEW,
                bucket=TriageBucket.C,
                amount_diff=snap.price_inr,
                narration=msg,
                metadata={"sku": snap.sku, "hsn": raw_hsn},
            )
        )
        cards.append(
            ShopifyComplianceDiffCard(
                diff_id=_unique_diff_id(snap.sku, "UNLISTED-HOLD", used_ids),
                product_id=snap.product_id,
                variant_id=snap.variant_id,
                inventory_item_id=snap.inventory_item_id,
                sku=snap.sku,
                title=snap.title,
                action_type=ShopifySyncActionType.HSN_MANUAL_REVIEW,
                safe_end_state=SafeEndState.NEEDS_REVIEW,
                can_apply_via_api=False,
                current_hsn=raw_hsn,
                proposed_hsn="",
                plain_english_title=f"{snap.sku}: Unlisted HSN {raw_hsn} Held For CA Review",
                plain_english_reason=msg,
                plain_english_impact=(
                    "Lemon refuses to guess GST slabs between 6-digit sibling HSN codes."
                ),
            )
        )
        return None, "", None, None, cards, exceptions, warnings

    if entry.rate_rule == "value_threshold_2500":
        base_chk = compute_apparel_gst(
            mrp=snap.price_inr,
            discount=ZERO,
            seller_state=seller_state,
            buyer_state=buyer_state,
        )
        legal_rate_pct = int((base_chk.gst_rate * HUNDRED).to_integral_value())
        in_dead_zone = bool(base_chk.metadata.get("dead_zone"))

        if snap.planned_discount_pct > ZERO:
            disc_amt = _q((snap.price_inr * snap.planned_discount_pct) / HUNDRED)
            disc_chk = compute_apparel_gst(
                mrp=snap.price_inr,
                discount=disc_amt,
                seller_state=seller_state,
                buyer_state=buyer_state,
            )
            if disc_chk.safe_end_state == SafeEndState.HARD_INTEGRITY_BLOCK:
                msg = (
                    f"Planned discount {snap.planned_discount_pct}% on {snap.sku} (Rs {snap.price_inr}) "
                    "reduces paid value to Rs 0.00 or invalid range."
                )
                exceptions.append(
                    ReconciliationException(
                        source="shopify_sync",
                        code="INVALID_PLANNED_DISCOUNT",
                        severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                        bucket=TriageBucket.A,
                        amount_diff=snap.price_inr,
                        narration=msg,
                        metadata={"sku": snap.sku},
                    )
                )
                cards.append(
                    ShopifyComplianceDiffCard(
                        diff_id=_unique_diff_id(snap.sku, "DISC-BLOCK", used_ids),
                        product_id=snap.product_id,
                        variant_id=snap.variant_id,
                        inventory_item_id=snap.inventory_item_id,
                        sku=snap.sku,
                        title=snap.title,
                        action_type=ShopifySyncActionType.PRICING_ADVISORY,
                        safe_end_state=SafeEndState.HARD_INTEGRITY_BLOCK,
                        can_apply_via_api=False,
                        current_hsn=raw_hsn,
                        proposed_hsn=proposed_hsn,
                        plain_english_title=f"{snap.sku}: Invalid Planned Discount Blocked",
                        plain_english_reason=msg,
                        plain_english_impact="Fix planned_discount_pct so post-discount selling price stays >= Rs 0.01.",
                    )
                )
                return None, "", None, None, cards, exceptions, warnings

            if disc_chk.metadata.get("coupon_cliff"):
                monthly_leak = _q(disc_chk.over_tax_risk * Decimal(snap.monthly_units))
                msg = (
                    f"Coupon Cliff on {snap.sku} ({snap.title}): Rs {snap.price_inr} with "
                    f"{snap.planned_discount_pct}% off drops paid price to Rs {disc_chk.paid_amount} "
                    f"(5% GST), causing Rs {disc_chk.over_tax_risk}/unit (Rs {monthly_leak}/mo over "
                    f"{snap.monthly_units} units) CGST Sec 76 over-collection if Shopify keeps a static 18% override."
                )
                warnings.append(msg)
                exceptions.append(
                    ReconciliationException(
                        source="shopify_sync",
                        code="SHOPIFY_COUPON_CLIFF_RISK",
                        severity=SafeEndState.NEEDS_REVIEW,
                        bucket=TriageBucket.C,
                        amount_diff=monthly_leak,
                        narration=msg,
                        metadata={"sku": snap.sku, "hsn": proposed_hsn},
                    )
                )
                cards.append(
                    ShopifyComplianceDiffCard(
                        diff_id=_unique_diff_id(snap.sku, "COUPON-CLIFF", used_ids),
                        product_id=snap.product_id,
                        variant_id=snap.variant_id,
                        inventory_item_id=snap.inventory_item_id,
                        sku=snap.sku,
                        title=snap.title,
                        action_type=ShopifySyncActionType.PRICING_ADVISORY,
                        safe_end_state=SafeEndState.NEEDS_REVIEW,
                        can_apply_via_api=False,
                        current_hsn=raw_hsn,
                        proposed_hsn=proposed_hsn,
                        current_gst_rate_pct=legal_rate_pct,
                        legal_gst_rate_pct=5,
                        coupon_cliff_triggered=True,
                        estimated_monthly_over_tax_leak=monthly_leak,
                        recommended_safe_mrp=DEFAULT_SAFE_APPAREL_MRP,
                        plain_english_title=(
                            f"{snap.sku}: Discount Triggers 18% -> 5% Coupon Cliff (Rs {monthly_leak}/mo)"
                        ),
                        plain_english_reason=msg,
                        plain_english_impact=(
                            "Storefront prices are never changed silently. Either use a Shopify Functions / Flow discount rule "
                            f"or keep base MRP <= Rs {DEFAULT_SAFE_APPAREL_MRP} to stay cleanly in the 5% slab."
                        ),
                    )
                )
            elif disc_chk.metadata.get("dead_zone") and not in_dead_zone:
                msg = (
                    f"Discounted MRP Dead Zone on {snap.sku}: {snap.planned_discount_pct}% off "
                    f"Rs {snap.price_inr} lands at Rs {disc_chk.paid_amount} (inside Rs 2,625.01–2,950.00 Dead Zone)."
                )
                warnings.append(msg)
                exceptions.append(
                    ReconciliationException(
                        source="shopify_sync",
                        code="SHOPIFY_DISCOUNTED_DEAD_ZONE",
                        severity=SafeEndState.NEEDS_REVIEW,
                        bucket=TriageBucket.C,
                        amount_diff=disc_chk.paid_amount,
                        narration=msg,
                        metadata={"sku": snap.sku, "hsn": proposed_hsn},
                    )
                )
                cards.append(
                    ShopifyComplianceDiffCard(
                        diff_id=_unique_diff_id(snap.sku, "DISC-DEAD-ZONE", used_ids),
                        product_id=snap.product_id,
                        variant_id=snap.variant_id,
                        inventory_item_id=snap.inventory_item_id,
                        sku=snap.sku,
                        title=snap.title,
                        action_type=ShopifySyncActionType.PRICING_ADVISORY,
                        safe_end_state=SafeEndState.NEEDS_REVIEW,
                        can_apply_via_api=False,
                        current_hsn=raw_hsn,
                        proposed_hsn=proposed_hsn,
                        current_gst_rate_pct=legal_rate_pct,
                        legal_gst_rate_pct=18,
                        in_mrp_dead_zone=True,
                        recommended_safe_mrp=DEFAULT_SAFE_APPAREL_MRP,
                        plain_english_title=f"{snap.sku}: Discounted Price Rs {disc_chk.paid_amount} Enters Dead Zone",
                        plain_english_reason=msg,
                        plain_english_impact=(
                            f"Slightly increase discount so final price <= Rs {DEFAULT_SAFE_APPAREL_MRP} (5% slab)."
                        ),
                    )
                )

        if in_dead_zone:
            msg = (
                f"MRP Dead Zone on {snap.sku} ({snap.title}): Rs {snap.price_inr} sits between "
                "Rs 2,625.01 and Rs 2,950.00 under GST 2.0. Reprice to Rs 2,625.00 (clean 5% GST) or >= Rs 2,950.01 (18%)."
            )
            warnings.append(msg)
            exceptions.append(
                ReconciliationException(
                    source="shopify_sync",
                    code="SHOPIFY_MRP_DEAD_ZONE",
                    severity=SafeEndState.NEEDS_REVIEW,
                    bucket=TriageBucket.C,
                    amount_diff=snap.price_inr,
                    narration=msg,
                    metadata={"sku": snap.sku, "hsn": proposed_hsn},
                )
            )
            cards.append(
                ShopifyComplianceDiffCard(
                    diff_id=_unique_diff_id(snap.sku, "DEAD-ZONE", used_ids),
                    product_id=snap.product_id,
                    variant_id=snap.variant_id,
                    inventory_item_id=snap.inventory_item_id,
                    sku=snap.sku,
                    title=snap.title,
                    action_type=ShopifySyncActionType.PRICING_ADVISORY,
                    safe_end_state=SafeEndState.NEEDS_REVIEW,
                    can_apply_via_api=False,
                    current_hsn=raw_hsn,
                    proposed_hsn=proposed_hsn,
                    current_gst_rate_pct=18,
                    legal_gst_rate_pct=18,
                    in_mrp_dead_zone=True,
                    recommended_safe_mrp=DEFAULT_SAFE_APPAREL_MRP,
                    plain_english_title=f"{snap.sku}: MRP Rs {snap.price_inr} Sits In GST 2.0 Dead Zone",
                    plain_english_reason=msg,
                    plain_english_impact=(
                        f"Human pricing review only — lowering MRP by Rs {_q(snap.price_inr - DEFAULT_SAFE_APPAREL_MRP)} "
                        "to Rs 2,625.00 qualifies for 5% GST."
                    ),
                )
            )
    else:
        legal_rate_pct = int((entry.flat_rate * HUNDRED).to_integral_value())

    target_collection = _collection_handle_for_entry(entry, legal_rate_pct)
    mf_rate_raw = snap.current_metafields.get("gst_rate_pct", "")
    current_mf_rate = int(mf_rate_raw) if mf_rate_raw.isdigit() else None

    # Per-variant executable diff: inventoryItemUpdate (harmonizedSystemCode)
    if raw_hsn != proposed_hsn:
        cards.append(
            ShopifyComplianceDiffCard(
                diff_id=_unique_diff_id(snap.sku, "HSN", used_ids),
                product_id=snap.product_id,
                variant_id=snap.variant_id,
                inventory_item_id=snap.inventory_item_id,
                sku=snap.sku,
                title=snap.title,
                action_type=ShopifySyncActionType.INVENTORY_ITEM_HSN,
                safe_end_state=SafeEndState.NEEDS_REVIEW,
                can_apply_via_api=True,
                current_hsn=raw_hsn or "(blank)",
                proposed_hsn=proposed_hsn,
                current_gst_rate_pct=current_mf_rate,
                legal_gst_rate_pct=legal_rate_pct,
                graphql_mutation_name="inventoryItemUpdate",
                graphql_query=INVENTORY_ITEM_UPDATE_MUTATION,
                graphql_variables={
                    "id": snap.inventory_item_id,
                    "input": {"harmonizedSystemCode": proposed_hsn},
                },
                plain_english_title=f"{snap.sku}: Set Shopify HSN Code To {proposed_hsn}",
                plain_english_reason=(
                    f"Matched '{snap.title}' to verified GST 2.0 HSN {proposed_hsn} "
                    f"({entry.description}, {legal_rate_pct}% GST)."
                ),
                plain_english_impact=(
                    "Fixes blank/outdated Shopify customs & Table 12 HSN via 2026-07 inventoryItemUpdate."
                ),
            )
        )

    return entry, proposed_hsn, legal_rate_pct, target_collection, cards, exceptions, warnings


def _build_product_level_cards(
    product_id: str,
    contexts: list[
        tuple[ShopifyVariantSnapshot, HSNEntry | None, str, int | None, str | None]
    ],
    *,
    registry: dict[str, dict[str, str]],
    tax_mode: ShopifyTaxMode,
    used_ids: set[str],
) -> tuple[list[ShopifyComplianceDiffCard], list[ReconciliationException], list[str]]:
    """Emit non-conflicting product-level metafieldsSet & 2026-07 collectionUpdate diffs."""
    cards: list[ShopifyComplianceDiffCard] = []
    exceptions: list[ReconciliationException] = []
    warnings: list[str] = []

    resolved = [ctx for ctx in contexts if ctx[1] is not None and ctx[3] is not None and ctx[4] is not None]
    if not resolved:
        return cards, exceptions, warnings

    if len(resolved) < len(contexts):
        unresolved_skus = ", ".join(ctx[0].sku for ctx in contexts if ctx[1] is None)
        first_snap = contexts[0][0]
        msg = (
            f"Product '{first_snap.title}' ({product_id}) has unresolved/blocked variant(s) ({unresolved_skus}). "
            "Product-level metafieldsSet & collectionUpdate writes are held until all variants have verified HSNs."
        )
        warnings.append(msg)
        exceptions.append(
            ReconciliationException(
                source="shopify_sync",
                code="PARTIAL_VARIANT_PRODUCT_HOLD",
                severity=SafeEndState.NEEDS_REVIEW,
                bucket=TriageBucket.C,
                amount_diff=first_snap.price_inr,
                narration=msg,
                metadata={"product_id": product_id},
            )
        )
        return cards, exceptions, warnings

    distinct_targets = {(ctx[3], ctx[4]) for ctx in resolved}
    distinct_hsns = {ctx[2] for ctx in resolved}
    first_snap, first_entry, first_hsn, first_rate, first_target = resolved[0]
    if first_entry is None or first_rate is None or first_target is None:
        raise RuntimeError("Resolved Shopify variant entry was incomplete.")

    # Multi-variant product with variants in DIFFERENT GST slabs (e.g., 5% S & 18% XL): hold product-level writes!
    if len(distinct_targets) > 1 or len(distinct_hsns) > 1:
        slab_summary = ", ".join(f"{c} @ {r}%" for r, c in sorted(distinct_targets))
        msg = (
            f"Product '{first_snap.title}' ({product_id}) has variants split across multiple GST slabs/HSNs "
            f"({slab_summary}). "
            "Shopify India tax collections operate at the Product level — split high-MRP variants into a separate product before syncing."
        )
        warnings.append(msg)
        exceptions.append(
            ReconciliationException(
                source="shopify_sync",
                code="MIXED_SLAB_VARIANTS_CONFLICT",
                severity=SafeEndState.NEEDS_REVIEW,
                bucket=TriageBucket.C,
                amount_diff=first_snap.price_inr,
                narration=msg,
                metadata={"product_id": product_id},
            )
        )
        cards.append(
            ShopifyComplianceDiffCard(
                diff_id=_unique_diff_id(first_snap.sku, "SPLIT-PRODUCT", used_ids),
                product_id=product_id,
                variant_id=first_snap.variant_id,
                inventory_item_id=first_snap.inventory_item_id,
                sku=", ".join(ctx[0].sku for ctx in resolved),
                title=first_snap.title,
                action_type=ShopifySyncActionType.PRICING_ADVISORY,
                safe_end_state=SafeEndState.NEEDS_REVIEW,
                can_apply_via_api=False,
                plain_english_title=f"{first_snap.title}: Mixed 5%/18% Variants Require Product Split",
                plain_english_reason=msg,
                plain_english_impact="Blocked product-level collection/metafield sync so neither variant is over/under-taxed.",
            )
        )
        return cards, exceptions, warnings

    # Single unified product slab/HSN
    mf_rate_raw = first_snap.current_metafields.get("gst_rate_pct", "")
    current_mf_rate = int(mf_rate_raw) if mf_rate_raw.isdigit() else None

    needs_metafield_sync = (
        first_snap.current_metafields.get("hsn_code") != first_hsn
        or first_snap.current_metafields.get("gst_rate_pct") != str(first_rate)
        or first_snap.current_metafields.get("table12_verified") != "true"
    )
    if needs_metafield_sync:
        cards.append(
            ShopifyComplianceDiffCard(
                diff_id=_unique_diff_id(first_snap.sku, "META", used_ids),
                product_id=product_id,
                variant_id=first_snap.variant_id,
                inventory_item_id=first_snap.inventory_item_id,
                sku=first_snap.sku,
                title=first_snap.title,
                action_type=ShopifySyncActionType.METAFIELDS_GST,
                safe_end_state=SafeEndState.NEEDS_REVIEW,
                can_apply_via_api=True,
                current_hsn=first_snap.current_metafields.get("hsn_code", first_snap.current_hsn or "(none)"),
                proposed_hsn=first_hsn,
                current_gst_rate_pct=current_mf_rate,
                legal_gst_rate_pct=first_rate,
                graphql_mutation_name="metafieldsSet",
                graphql_query=METAFIELDS_SET_MUTATION,
                graphql_variables={
                    "metafields": [
                        {
                            "ownerId": product_id,
                            "namespace": "lemon_gst",
                            "key": "hsn_code",
                            "type": "single_line_text_field",
                            "value": first_hsn,
                        },
                        {
                            "ownerId": product_id,
                            "namespace": "lemon_gst",
                            "key": "gst_rate_pct",
                            "type": "number_integer",
                            "value": str(first_rate),
                        },
                        {
                            "ownerId": product_id,
                            "namespace": "lemon_gst",
                            "key": "table12_verified",
                            "type": "boolean",
                            "value": "true",
                        },
                        {
                            "ownerId": product_id,
                            "namespace": "lemon_gst",
                            "key": "gst_2_slab_rule",
                            "type": "single_line_text_field",
                            "value": first_entry.rate_rule,
                        },
                    ]
                },
                plain_english_title=(
                    f"{first_snap.sku}: Stamp Verified {first_rate}% GST & HSN Metafields"
                ),
                plain_english_reason=(
                    f"Stores verified HSN {first_hsn} and legal GST 2.0 rate ({first_rate}%) "
                    "on Shopify product metafields."
                ),
                plain_english_impact=(
                    "Keeps order exports & invoices aligned with GST 2.0 without modifying tax-engine settings."
                ),
            )
        )

    # Composable Shopify 2026-07 collectionUpdate (add to target GST collection)
    if first_target not in first_snap.current_collections:
        target_reg = registry.get(first_target, {})
        target_gid = target_reg.get("id", "")
        target_source_id = target_reg.get("source_id", "")
        can_sync_col = bool(target_gid and target_source_id)
        existing_gst_cols = [c for c in first_snap.current_collections if c.startswith("gst-")]
        if not can_sync_col:
            warnings.append(
                f"{first_snap.sku}: Missing Shopify 2026-07 collection GID/source_id for '{first_target}' — held from API execution."
            )
        cards.append(
            ShopifyComplianceDiffCard(
                diff_id=_unique_diff_id(first_snap.sku, "COL-ADD", used_ids),
                product_id=product_id,
                variant_id=first_snap.variant_id,
                inventory_item_id=first_snap.inventory_item_id,
                sku=first_snap.sku,
                title=first_snap.title,
                action_type=ShopifySyncActionType.COLLECTION_ADD,
                safe_end_state=SafeEndState.NEEDS_REVIEW,
                can_apply_via_api=can_sync_col,
                current_hsn=first_snap.current_hsn or first_hsn,
                proposed_hsn=first_hsn,
                current_gst_rate_pct=current_mf_rate,
                legal_gst_rate_pct=first_rate,
                current_collection_handle=", ".join(existing_gst_cols) or "(none)",
                target_collection_handle=first_target,
                graphql_mutation_name="collectionUpdate" if can_sync_col else "",
                graphql_query=COLLECTION_UPDATE_2026_07_MUTATION if can_sync_col else "",
                graphql_variables=(
                    {
                        "collection": {
                            "id": target_gid,
                            "sourcesToUpdate": [
                                {
                                    "id": target_source_id,
                                    "inclusion": {"selectionsToAdd": [product_id]},
                                }
                            ],
                        }
                    }
                    if can_sync_col
                    else {}
                ),
                plain_english_title=(
                    f"{first_snap.sku}: Add To '{first_target}' ({first_rate}% GST Override)"
                    if can_sync_col
                    else f"{first_snap.sku}: Link '{first_target}' Collection ID Before Sync"
                ),
                plain_english_reason=(
                    f"{first_snap.title} legally attracts {first_rate}% GST under Notification 09/2025-CT(R), "
                    f"so it belongs in Shopify manual override collection '{first_target}'."
                ),
                plain_english_impact=(
                    "Uses non-destructive 2026-07 collectionUpdate (sourcesToUpdate.selectionsToAdd; never overwrites existing collection products)."
                    if can_sync_col
                    else f"Provide collection_registry['{first_target}'] with both 'id' and 2026-07 'source_id' GIDs before auto-applying."
                ),
            )
        )

    # Composable Shopify 2026-07 collectionUpdate (remove from conflicting outdated gst-* collections)
    for idx, col in enumerate(first_snap.current_collections):
        if col.startswith("gst-") and col != first_target:
            old_reg = registry.get(col, {})
            old_gid = first_snap.current_collection_ids.get(col) or old_reg.get("id", "")
            old_source_id = old_reg.get("source_id", "")
            can_rem_col = bool(old_gid and old_source_id)
            if not can_rem_col:
                warnings.append(
                    f"{first_snap.sku}: Missing 2026-07 source_id for outdated collection '{col}' — manual removal needed."
                )
            cards.append(
                ShopifyComplianceDiffCard(
                    diff_id=_unique_diff_id(first_snap.sku, f"COL-REM-{idx + 1}", used_ids),
                    product_id=product_id,
                    variant_id=first_snap.variant_id,
                    inventory_item_id=first_snap.inventory_item_id,
                    sku=first_snap.sku,
                    title=first_snap.title,
                    action_type=ShopifySyncActionType.COLLECTION_REMOVE,
                    safe_end_state=SafeEndState.NEEDS_REVIEW,
                    can_apply_via_api=can_rem_col,
                    current_hsn=first_snap.current_hsn or first_hsn,
                    proposed_hsn=first_hsn,
                    current_gst_rate_pct=current_mf_rate,
                    legal_gst_rate_pct=first_rate,
                    current_collection_handle=col,
                    target_collection_handle=first_target,
                    graphql_mutation_name="collectionUpdate" if can_rem_col else "",
                    graphql_query=COLLECTION_UPDATE_2026_07_MUTATION if can_rem_col else "",
                    graphql_variables=(
                        {
                            "collection": {
                                "id": old_gid,
                                "sourcesToUpdate": [
                                    {
                                        "id": old_source_id,
                                        "inclusion": {"selectionsToRemove": [product_id]},
                                    }
                                ],
                            }
                        }
                        if can_rem_col
                        else {}
                    ),
                    plain_english_title=(
                        f"{first_snap.sku}: Remove Outdated '{col}' Collection Membership"
                        if can_rem_col
                        else f"{first_snap.sku}: Manually Remove From '{col}' (Missing source_id)"
                    ),
                    plain_english_reason=(
                        f"'{col}' charges the outdated GST rate on '{first_snap.title}'. Removing it prevents "
                        "conflicting Shopify India tax overrides."
                    ),
                    plain_english_impact=(
                        "Uses non-deprecated 2026-07 collectionUpdate (sourcesToUpdate.selectionsToRemove)."
                        if can_rem_col
                        else f"Provide collection_registry['{col}']['source_id'] or unlink from '{col}' in Shopify Admin."
                    ),
                )
            )

    return cards, exceptions, warnings


def audit_shopify_catalog(request: ShopifyAuditRequest) -> ShopifyAuditResult:
    """Audit a Shopify Admin GraphQL 2026-07+ catalog deterministically for GST 2.0 compliance."""
    shop_domain, domain_err = validate_shop_domain(request.shop_domain)
    ver_ok, ver_err = validate_shopify_api_version(request.api_version)
    seller_code = normalize_state_code(request.seller_state)
    buyer_code = normalize_state_code(request.buyer_state)

    top_exceptions: list[ReconciliationException] = []
    top_warnings: list[str] = []

    if domain_err:
        top_exceptions.append(
            ReconciliationException(
                source="shopify_sync",
                code="INVALID_SHOP_DOMAIN",
                severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                bucket=TriageBucket.A,
                amount_diff=ZERO,
                narration=domain_err,
            )
        )
    if not ver_ok and ver_err:
        top_exceptions.append(
            ReconciliationException(
                source="shopify_sync",
                code="UNSUPPORTED_SHOPIFY_API_VERSION",
                severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                bucket=TriageBucket.A,
                amount_diff=ZERO,
                narration=ver_err,
            )
        )
    if request.aato_inr < ZERO or abs(request.aato_inr) > MAX_SAFE_MONEY:
        top_exceptions.append(
            ReconciliationException(
                source="shopify_sync",
                code="INVALID_AATO",
                severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                bucket=TriageBucket.A,
                amount_diff=ZERO,
                narration="Annual turnover (AATO) must be >= Rs 0.00.",
            )
        )
    if seller_code not in VALID_STATE_CODES or buyer_code not in VALID_STATE_CODES:
        top_exceptions.append(
            ReconciliationException(
                source="shopify_sync",
                code="INVALID_STATE_CODE",
                severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                bucket=TriageBucket.A,
                amount_diff=ZERO,
                narration="Seller and buyer states must be valid Indian states.",
            )
        )

    snapshots, registry, parse_exceptions = parse_shopify_catalog_json(
        request.catalog_json,
        explicit_registry=request.collection_registry,
    )
    top_exceptions.extend(parse_exceptions)

    all_cards: list[ShopifyComplianceDiffCard] = []
    used_ids: set[str] = set()
    by_product: dict[
        str, list[tuple[ShopifyVariantSnapshot, HSNEntry | None, str, int | None, str | None]]
    ] = defaultdict(list)
    product_order: list[str] = []
    variant_card_counts: dict[str, int] = {}

    for snap in snapshots:
        if snap.product_id not in by_product:
            product_order.append(snap.product_id)
        entry, prop_hsn, rate_pct, target_col, v_cards, v_exs, v_warn = (
            _evaluate_variant_gst_context(
                snap,
                aato_inr=request.aato_inr,
                seller_state=seller_code,
                buyer_state=buyer_code,
                used_ids=used_ids,
            )
        )
        all_cards.extend(v_cards)
        top_exceptions.extend(v_exs)
        top_warnings.extend(v_warn)
        variant_card_counts[snap.variant_id] = len(v_cards) + (
            1 if any(ex.severity == SafeEndState.HARD_INTEGRITY_BLOCK for ex in v_exs) else 0
        )
        by_product[snap.product_id].append((snap, entry, prop_hsn, rate_pct, target_col))

    product_cards_count: dict[str, int] = {}
    for pid in product_order:
        p_cards, p_exs, p_warn = _build_product_level_cards(
            pid,
            by_product[pid],
            registry=registry,
            tax_mode=request.tax_mode,
            used_ids=used_ids,
        )
        all_cards.extend(p_cards)
        top_exceptions.extend(p_exs)
        top_warnings.extend(p_warn)
        product_cards_count[pid] = len(p_cards)

    clean_skus: list[str] = [
        snap.sku
        for snap in snapshots
        if variant_card_counts.get(snap.variant_id, 0) == 0
        and product_cards_count.get(snap.product_id, 0) == 0
    ]

    total_cliff_leak = ZERO
    for c in all_cards:
        if c.coupon_cliff_triggered:
            total_cliff_leak = _q(total_cliff_leak + c.estimated_monthly_over_tax_leak)

    exec_count = sum(1 for c in all_cards if c.can_apply_via_api)
    hold_count = sum(
        1
        for c in all_cards
        if not c.can_apply_via_api and c.safe_end_state != SafeEndState.HARD_INTEGRITY_BLOCK
    )
    blocked_count = sum(
        1 for ex in top_exceptions if ex.severity == SafeEndState.HARD_INTEGRITY_BLOCK
    )

    if blocked_count > 0:
        state = SafeEndState.HARD_INTEGRITY_BLOCK
    elif len(all_cards) > 0 or len(top_exceptions) > 0:
        state = SafeEndState.NEEDS_REVIEW
    else:
        state = SafeEndState.AUTO_VERIFIED

    if state == SafeEndState.HARD_INTEGRITY_BLOCK:
        summary = (
            f"Shopify audit stopped cleanly ({blocked_count} integrity issue(s) to fix first; "
            "nothing was sent to Shopify)."
        )
    elif len(all_cards) == 0:
        summary = (
            f"All {len(snapshots)} scanned Shopify SKU(s) are 100% GST 2.0 & Table 12 compliant. "
            "Zero changes needed."
        )
    else:
        summary = (
            f"Scanned {len(snapshots)} Shopify SKU(s): {len(clean_skus)} already clean, "
            f"{exec_count} safe 2026-07 sync change(s) waiting for your approval, and "
            f"{hold_count} price/HSN hold(s) requiring your review."
        )

    return ShopifyAuditResult(
        safe_end_state=state,
        shop_domain=shop_domain or request.shop_domain,
        api_version=request.api_version.strip(),
        tax_mode=request.tax_mode,
        managed_mode_tax_api_blocked=(request.tax_mode == ShopifyTaxMode.MANAGED_MODE),
        products_scanned=len(snapshots),
        clean_skus_count=len(clean_skus),
        executable_diffs_count=exec_count,
        advisory_or_hold_count=hold_count,
        blocked_count=blocked_count,
        total_monthly_coupon_cliff_leak=total_cliff_leak,
        diffs=tuple(all_cards),
        clean_skus=tuple(clean_skus),
        managed_mode_guide_steps=MANAGED_MODE_GUIDE_STEPS,
        policy_1_2_1_notice=POLICY_1_2_1_NOTICE,
        warnings=tuple(top_warnings),
        exceptions=tuple(top_exceptions),
        plain_english_summary=summary,
    )


def validate_approved_diffs(
    audit: ShopifyAuditResult,
    approved_diff_ids: list[str],
    explicit_founder_approval: bool,
) -> tuple[
    list[ShopifyComplianceDiffCard],
    list[ShopifyAppliedMutationRecord],
    list[ReconciliationException],
]:
    """Fail-closed human-approval gate prior to calling Shopify GraphQL 2026-07+."""
    exceptions: list[ReconciliationException] = []
    rejected_records: list[ShopifyAppliedMutationRecord] = []

    if audit.safe_end_state == SafeEndState.HARD_INTEGRITY_BLOCK or audit.blocked_count > 0:
        hard_blocks = [
            ex for ex in audit.exceptions if ex.severity == SafeEndState.HARD_INTEGRITY_BLOCK
        ]
        exceptions.extend(hard_blocks)
        if not exceptions:
            exceptions.append(
                ReconciliationException(
                    source="shopify_sync",
                    code="AUDIT_HARD_INTEGRITY_BLOCK",
                    severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                    bucket=TriageBucket.A,
                    amount_diff=ZERO,
                    narration="Catalog audit returned a hard integrity block; sync refused.",
                )
            )
        return [], rejected_records, exceptions

    if not explicit_founder_approval:
        exceptions.append(
            ReconciliationException(
                source="shopify_sync",
                code="HUMAN_APPROVAL_REQUIRED",
                severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                bucket=TriageBucket.A,
                amount_diff=ZERO,
                narration=(
                    "Explicit founder approval is required before syncing any HSN or collection "
                    "change to Shopify (explicit_founder_approval=true)."
                ),
            )
        )
        return [], rejected_records, exceptions

    unique_ids: list[str] = []
    seen: set[str] = set()
    for raw_id in approved_diff_ids:
        did = raw_id.strip()
        if did and did not in seen:
            seen.add(did)
            unique_ids.append(did)

    if not unique_ids:
        exceptions.append(
            ReconciliationException(
                source="shopify_sync",
                code="NO_DIFFS_SELECTED",
                severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                bucket=TriageBucket.A,
                amount_diff=ZERO,
                narration="Select at least one safe diff card before clicking Apply Sync.",
            )
        )
        return [], rejected_records, exceptions

    by_id = {d.diff_id: d for d in audit.diffs}
    approved: list[ShopifyComplianceDiffCard] = []
    endpoint = f"/admin/api/{audit.api_version}/graphql.json"

    for did in unique_ids:
        card = by_id.get(did)
        if card is None:
            msg = f"Approved diff '{did}' does not match any card in the audited catalog."
            exceptions.append(
                ReconciliationException(
                    source="shopify_sync",
                    code="UNKNOWN_DIFF_ID",
                    severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                    bucket=TriageBucket.A,
                    amount_diff=ZERO,
                    narration=msg,
                )
            )
            rejected_records.append(
                ShopifyAppliedMutationRecord(
                    diff_id=did,
                    sku="",
                    mutation_name="none",
                    status="rejected",
                    api_version=audit.api_version,
                    endpoint_path=endpoint,
                    detail=msg,
                )
            )
            continue

        if card.safe_end_state == SafeEndState.HARD_INTEGRITY_BLOCK or not card.can_apply_via_api:
            msg = (
                f"Diff '{did}' ({card.sku}) is an advisory/hold item or missing target collection GID "
                "and cannot be applied silently via Shopify API."
            )
            exceptions.append(
                ReconciliationException(
                    source="shopify_sync",
                    code="NON_EXECUTABLE_DIFF_BLOCKED",
                    severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                    bucket=TriageBucket.A,
                    amount_diff=ZERO,
                    narration=msg,
                )
            )
            rejected_records.append(
                ShopifyAppliedMutationRecord(
                    diff_id=did,
                    sku=card.sku,
                    mutation_name=card.graphql_mutation_name or "none",
                    status="rejected",
                    api_version=audit.api_version,
                    endpoint_path=endpoint,
                    detail=msg,
                )
            )
            continue

        approved.append(card)

    if exceptions:
        return [], rejected_records, exceptions
    return approved, [], []
