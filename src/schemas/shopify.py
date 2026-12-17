"""Core Pydantic v2 schemas: Shopify compliance audit and diff-apply schemas.

All monetary values, tax rates, and quantities use exact Decimal precision.
Floats are strictly forbidden in this module.
"""

from decimal import Decimal
from enum import Enum
from typing import Any
from pydantic import BaseModel, ConfigDict, Field

from src.schemas.common import MAX_SAFE_MONEY, SafeEndState
from src.schemas.gst import ReconciliationException

__all__ = [
    "ShopifyTaxMode",
    "ShopifySyncActionType",
    "ShopifyVariantSnapshot",
    "ShopifyComplianceDiffCard",
    "ShopifyAuditRequest",
    "ShopifyAuditResult",
    "ShopifyAppliedMutationRecord",
    "ShopifyApplyDiffsRequest",
    "ShopifyApplyDiffsResult",
]


class ShopifyTaxMode(str, Enum):
    MANAGED_MODE = "managed_mode"
    MANUAL_OVERRIDES = "manual_overrides"


class ShopifySyncActionType(str, Enum):
    INVENTORY_ITEM_HSN = "inventory_item_hsn"
    METAFIELDS_GST = "metafields_gst"
    COLLECTION_ADD = "collection_add"
    COLLECTION_REMOVE = "collection_remove"
    PRICING_ADVISORY = "pricing_advisory"
    HSN_MANUAL_REVIEW = "hsn_manual_review"


class ShopifyVariantSnapshot(BaseModel):
    model_config = ConfigDict(frozen=True)

    product_id: str
    variant_id: str
    inventory_item_id: str
    sku: str
    title: str
    product_type: str = ""
    price_inr: Decimal = Field(..., ge=-MAX_SAFE_MONEY, le=MAX_SAFE_MONEY)
    planned_discount_pct: Decimal = Field(
        default=Decimal("0.00"), ge=Decimal("-100.00"), le=Decimal("100.00")
    )
    monthly_units: int = Field(default=0, ge=0, le=10000000)
    current_hsn: str = ""
    current_collections: tuple[str, ...] = ()
    current_collection_ids: dict[str, str] = Field(default_factory=dict)
    current_metafields: dict[str, str] = Field(default_factory=dict)


class ShopifyComplianceDiffCard(BaseModel):
    model_config = ConfigDict(frozen=True)

    diff_id: str
    product_id: str
    variant_id: str
    inventory_item_id: str
    sku: str
    title: str
    action_type: ShopifySyncActionType
    safe_end_state: SafeEndState
    can_apply_via_api: bool
    current_hsn: str = ""
    proposed_hsn: str = ""
    current_gst_rate_pct: int | None = None
    legal_gst_rate_pct: int | None = None
    current_collection_handle: str = ""
    target_collection_handle: str = ""
    in_mrp_dead_zone: bool = False
    coupon_cliff_triggered: bool = False
    estimated_monthly_over_tax_leak: Decimal = Field(default=Decimal("0.00"))
    recommended_safe_mrp: Decimal | None = None
    graphql_mutation_name: str = ""
    graphql_query: str = ""
    graphql_variables: dict[str, Any] = Field(default_factory=dict)
    plain_english_title: str = ""
    plain_english_reason: str = ""
    plain_english_impact: str = ""


class ShopifyAuditRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    shop_domain: str = "lemon-apparel-studio.myshopify.com"
    api_version: str = "2026-07"
    tax_mode: ShopifyTaxMode = ShopifyTaxMode.MANAGED_MODE
    aato_inr: Decimal = Field(
        default=Decimal("15000000.00"), ge=-MAX_SAFE_MONEY, le=MAX_SAFE_MONEY
    )
    seller_state: str = "MH"
    buyer_state: str = "KA"
    catalog_json: str = ""
    collection_registry: dict[str, Any] = Field(default_factory=dict)


class ShopifyAuditResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    safe_end_state: SafeEndState
    shop_domain: str
    api_version: str
    tax_mode: ShopifyTaxMode
    managed_mode_tax_api_blocked: bool = True
    products_scanned: int = 0
    clean_skus_count: int = 0
    executable_diffs_count: int = 0
    advisory_or_hold_count: int = 0
    blocked_count: int = 0
    total_monthly_coupon_cliff_leak: Decimal = Field(default=Decimal("0.00"))
    diffs: tuple[ShopifyComplianceDiffCard, ...] = ()
    clean_skus: tuple[str, ...] = ()
    managed_mode_guide_steps: tuple[str, ...] = ()
    policy_1_2_1_notice: str = ""
    warnings: tuple[str, ...] = ()
    exceptions: tuple[ReconciliationException, ...] = ()
    plain_english_summary: str = ""


class ShopifyAppliedMutationRecord(BaseModel):
    model_config = ConfigDict(frozen=True)

    diff_id: str
    sku: str
    mutation_name: str
    status: str  # "simulated_ok" | "applied_live" | "rejected" | "failed"
    api_version: str
    endpoint_path: str
    detail: str


class ShopifyApplyDiffsRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    shop_domain: str = "lemon-apparel-studio.myshopify.com"
    api_version: str = "2026-07"
    tax_mode: ShopifyTaxMode = ShopifyTaxMode.MANAGED_MODE
    aato_inr: Decimal = Field(
        default=Decimal("15000000.00"), ge=-MAX_SAFE_MONEY, le=MAX_SAFE_MONEY
    )
    seller_state: str = "MH"
    buyer_state: str = "KA"
    catalog_json: str
    collection_registry: dict[str, Any] = Field(default_factory=dict)
    approved_diff_ids: list[str] = Field(default_factory=list, max_length=200)
    explicit_founder_approval: bool = False
    execute_live: bool = False
    persist_audit: bool = True


class ShopifyApplyDiffsResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    safe_end_state: SafeEndState
    shop_domain: str
    api_version: str
    mode: str  # "offline_simulation" | "live_shopify_2026_07" | "blocked"
    requested_count: int = 0
    applied_count: int = 0
    rejected_count: int = 0
    cost_inr: Decimal = Field(default=Decimal("0.00"))
    results: tuple[ShopifyAppliedMutationRecord, ...] = ()
    warnings: tuple[str, ...] = ()
    exceptions: tuple[ReconciliationException, ...] = ()
    policy_1_2_1_notice: str = ""
    plain_english_summary: str = ""
