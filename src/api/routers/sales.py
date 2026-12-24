"""Domain FastAPI router: sales endpoints."""
from __future__ import annotations

import json
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from fastapi import APIRouter
from fastapi.responses import JSONResponse


from src.ai.hsn_decisions import attach_shopify_hsn_suggestions
from src.ai.shopify_graphql import ShopifyGraphQLClient
from src.engine.gst import (
    GST_RATE_SLABS_PCT,
    check_inverted_duty_trapped_itc,
    compute_apparel_gst,
    compute_d2c_gst,
    compute_rcm_igst,
    lookup_hsn,
    search_hsn_catalog,
    validate_gstin,
)
from src.engine.invoices import generate_rule46_invoice
from src.engine.marketplace_sales import (
    build_marketplace_gst_sales,
    cap_marketplace_problems,
    main_month_for_rows,
    marketplace_payouts,
    rows_from_amazon,
    rows_from_channel_sales,
    rows_from_flipkart,
)
from src.engine.multichannel import (
    compute_isd_gstr6_distribution,
    generate_einvoice_irn_preflight,
    load_sample_multichannel_bundle,
    reconcile_multichannel_and_tcs,
)
from src.engine.reconcile_sales import reconcile_d2c_sales
from src.engine.shopify_sync import (
    POLICY_1_2_1_NOTICE,
    audit_shopify_catalog,
    load_sample_shopify_catalog_json,
    parse_shopify_catalog_json,
    validate_approved_diffs,
)
from src.ingest.marketplace_csv import (
    build_amazon_multichannel_lines,
    build_flipkart_multichannel_lines,
    parse_amazon_mtr_csv,
    parse_amazon_settlement_csv,
    parse_flipkart_sales_csv,
    parse_flipkart_settlement_csv,
)
from src.ingest.quick_commerce_csv import (
    build_blinkit_multichannel_lines,
    build_meesho_multichannel_lines,
    build_nykaa_multichannel_lines,
    build_zepto_multichannel_lines,
    parse_blinkit_sales_csv,
    parse_blinkit_settlement_csv,
    parse_meesho_sales_csv,
    parse_meesho_settlement_csv,
    parse_nykaa_sales_csv,
    parse_nykaa_settlement_csv,
    parse_zepto_sales_csv,
    parse_zepto_settlement_csv,
)
from src.ingest.razorpay_csv import read_razorpay_settlements
from src.ingest.sales_files import SalesFileError
from src.ingest.shiprocket_csv import read_shiprocket_shipments
from src.ingest.shopify_csv import read_shopify_orders
from src.schema import (
    EInvoicePreFlightRequest,
    GSTCheckRequest,
    InvertedDutyCheckRequest,
    ISDGstr6Request,
    MarketplaceCSVImportRequest,
    MarketplaceCSVImportResponse,
    MultiChannelOrderLine,
    MultiChannelReconRequest,
    MultiChannelReconResult,
    MultiSlabCheckRequest,
    RCMCheckRequest,
    ReconciliationException,
    Rule46InvoiceRequest,
    SafeEndState,
    SalesChannel,
    SalesReconRequest,
    SKUHsnOverrideUpsertRequest,
    ShopifyApplyDiffsRequest,
    ShopifyApplyDiffsResult,
    ShopifyAuditRequest,
    ShopifyVariantSnapshot,
    TriageBucket,
    WorkspaceConfirmRequest,
)



from src.api.deps import (
    get_workspace_store,
    _safe_response,
)

router = APIRouter()

HUNDRED = Decimal("100")


@router.post("/api/v1/audit/gst2-check")
def audit_gst2_check(payload: GSTCheckRequest) -> JSONResponse:
    result = compute_apparel_gst(
        mrp=payload.mrp,
        discount=payload.discount,
        seller_state=payload.seller_state,
        buyer_state=payload.buyer_state,
        supply_date=payload.supply_date,
    )
    return _safe_response(result)


@router.post("/api/v1/audit/rcm-check")
def audit_rcm_check(payload: RCMCheckRequest) -> JSONResponse:
    """Calculate 18% IGST under Reverse Charge on foreign SaaS bills (Shopify, OpenAI, etc.)."""
    try:
        igst = compute_rcm_igst(payload.usd_amount, payload.fx_rate)
    except ValueError as exc:
        return JSONResponse(
            status_code=422,
            content={
                "status": "review_draft",
                "safe_end_state": SafeEndState.HARD_INTEGRITY_BLOCK.value,
                "error": str(exc),
            },
        )
    inr_value = (payload.usd_amount * payload.fx_rate).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )
    return JSONResponse(
        status_code=200,
        content={
            "safe_end_state": SafeEndState.AUTO_VERIFIED.value,
            "usd_amount": str(payload.usd_amount),
            "fx_rate": str(payload.fx_rate),
            "inr_value": str(inr_value),
            "rcm_igst_18": str(igst),
            "plain_english": (
                f"On a ${payload.usd_amount} foreign software bill (Rs {inr_value} at "
                f"Rs {payload.fx_rate}/USD), pay Rs {igst} IGST under Reverse Charge in "
                "GSTR-3B Table 3.1(d) — then claim the exact same Rs "
                f"{igst} back as Input Tax Credit on imported services in row 4(A)(2)."
            ),
        },
    )


@router.post("/api/v1/reconcile/sales")
def reconcile_sales_endpoint(payload: SalesReconRequest) -> JSONResponse:
    """Reconcile Shopify Orders, Shiprocket COD/RTO, and Razorpay Settlement CSVs."""
    try:
        orders = read_shopify_orders(payload.shopify_csv)
        shipments = read_shiprocket_shipments(payload.shiprocket_csv)
        settlements = read_razorpay_settlements(payload.razorpay_csv)
    except SalesFileError as exc:
        return JSONResponse(
            status_code=422,
            content={
                "status": "review_draft",
                "safe_end_state": SafeEndState.HARD_INTEGRITY_BLOCK.value,
                "error": str(exc),
                "error_code": exc.code,
                "row": exc.row,
                "column": exc.column,
            },
        )
    summary = reconcile_d2c_sales(
        orders=orders,
        shipments=shipments,
        settlements=settlements,
        seller_state=payload.seller_state,
        recon_date=payload.recon_date,
    )
    return _safe_response(summary)


@router.get("/api/v1/hsn/catalog")
def hsn_catalog_endpoint(q: str = "", supply_date: date | None = None) -> dict[str, Any]:
    entries = search_hsn_catalog(q, supply_date=supply_date)
    return {
        "count": len(entries),
        "notification": "Notification No. 09/2025-CT(R) (GST 2.0 effective Sept 22, 2025)",
        "supply_date": supply_date.isoformat() if supply_date else None,
        "entries": [e.model_dump(mode="json") for e in entries],
    }


@router.get("/api/v1/hsn/overrides")
def list_hsn_overrides_endpoint(
    company_id: str | None = None,
    q: str = "",
) -> JSONResponse:
    try:
        items = get_workspace_store().list_sku_hsn_overrides(company_id=company_id, query=q)
    except ValueError as exc:
        return JSONResponse(
            status_code=422,
            content={
                "status": "review_draft",
                "safe_end_state": SafeEndState.HARD_INTEGRITY_BLOCK.value,
                "error": str(exc),
            },
        )
    rows: list[dict[str, Any]] = []
    for item in items:
        # What the catalogue charges for this code, so a picker can show the rate the engine uses.
        entry = lookup_hsn(item.hsn_code)
        rate = item.custom_gst_rate
        rows.append(
            {
                **item.model_dump(mode="json"),
                "rate_is_valid": rate is None or rate * HUNDRED in GST_RATE_SLABS_PCT,
                "catalog_rate": None
                if entry is None
                else entry.model_dump(
                    mode="json", include={"rate_rule", "flat_rate", "low_rate", "high_rate"}
                ),
            }
        )
    return JSONResponse(status_code=200, content={"count": len(rows), "overrides": rows})


@router.post("/api/v1/hsn/overrides")
def upsert_hsn_override_endpoint(payload: SKUHsnOverrideUpsertRequest) -> JSONResponse:
    store = get_workspace_store()
    try:
        rec = store.upsert_sku_hsn_override(payload)
        product_key_value = " ".join(rec.sku.strip().upper().split())
        periods = store.periods_containing_products(
            [product_key_value], company_id=rec.company_id
        )
        summaries = (
            store.recalculate_sales_months(periods, company_id=rec.company_id)
            if periods
            else {}
        )
    except ValueError as exc:
        return JSONResponse(
            status_code=422,
            content={
                "status": "review_draft",
                "safe_end_state": SafeEndState.HARD_INTEGRITY_BLOCK.value,
                "error": str(exc),
            },
        )
    return JSONResponse(
        status_code=200,
        content={
            "status": "saved",
            "override": rec.model_dump(mode="json"),
            "affected_periods": list(summaries.keys()),
        },
    )


@router.delete("/api/v1/hsn/overrides/{sku}")
def delete_hsn_override_endpoint(
    sku: str,
    company_id: str | None = None,
) -> JSONResponse:
    store = get_workspace_store()
    try:
        deleted = store.delete_sku_hsn_override(sku, company_id=company_id)
        affected_periods: list[str] = []
        if deleted:
            product_key_value = " ".join(sku.strip().upper().split())
            periods = store.periods_containing_products(
                [product_key_value], company_id=company_id
            )
            if periods:
                summaries = store.recalculate_sales_months(
                    periods, company_id=company_id
                )
                affected_periods = list(summaries.keys())
    except ValueError as exc:
        return JSONResponse(
            status_code=422,
            content={
                "status": "review_draft",
                "safe_end_state": SafeEndState.HARD_INTEGRITY_BLOCK.value,
                "error": str(exc),
            },
        )
    if not deleted:
        return JSONResponse(
            status_code=404,
            content={
                "status": "not_found",
                "sku": sku,
                "error": f"SKU override '{sku}' was not found.",
            },
        )
    return JSONResponse(
        status_code=200,
        content={
            "status": "deleted",
            "sku": sku,
            "affected_periods": affected_periods,
        },
    )


@router.get("/api/v1/gst/validate-gstin/{gstin}")
def validate_gstin_endpoint(gstin: str) -> JSONResponse:
    res = validate_gstin(gstin)
    return JSONResponse(status_code=200 if res.valid else 422, content=res.model_dump(mode="json"))


@router.post("/api/v1/gst/check-multi")
def check_multi_slab_endpoint(payload: MultiSlabCheckRequest) -> JSONResponse:
    sku_overrides = None
    if any(item.sku.strip() for item in payload.items):
        sku_overrides = get_workspace_store().get_sku_hsn_override_map()
    return _safe_response(compute_d2c_gst(payload, sku_hsn_overrides=sku_overrides))


@router.post("/api/v1/gst/inverted-duty")
def check_inverted_duty_endpoint(payload: InvertedDutyCheckRequest) -> JSONResponse:
    return _safe_response(check_inverted_duty_trapped_itc(payload))


@router.post("/api/v1/invoices/generate")
def generate_invoice_endpoint(payload: Rule46InvoiceRequest) -> JSONResponse:
    sku_overrides = None
    if any(item.sku.strip() for item in payload.items):
        sku_overrides = get_workspace_store().get_sku_hsn_override_map()
    return _safe_response(generate_rule46_invoice(payload, sku_hsn_overrides=sku_overrides))


@router.get("/api/v1/shopify/sample-catalog")
def shopify_sample_catalog_endpoint() -> dict[str, Any]:
    """Return realistic bundled Shopify Admin GraphQL 2026-07 store catalog JSON."""
    raw = load_sample_shopify_catalog_json()
    parsed = json.loads(raw)
    return {
        "shop_domain": str(parsed.get("shop_domain", "lemon-apparel-studio.myshopify.com")),
        "api_version": str(parsed.get("api_version", "2026-07")),
        "tax_mode": str(parsed.get("tax_mode", "managed_mode")),
        "aato_inr": "15000000.00",
        "catalog_json": raw,
    }


@router.post("/api/v1/shopify/audit")
def shopify_audit_endpoint(payload: ShopifyAuditRequest) -> JSONResponse:
    """Audit Shopify 2026-07+ products for GST 2.0 slabs, Table 12 HSN, and Coupon Cliffs."""
    res = audit_shopify_catalog(payload)
    snapshots: list[ShopifyVariantSnapshot] = []
    if payload.catalog_json.strip():
        snapshots, _, _ = parse_shopify_catalog_json(
            payload.catalog_json,
            explicit_registry=payload.collection_registry,
        )
    sku_overrides = get_workspace_store().get_sku_hsn_override_map()
    res = attach_shopify_hsn_suggestions(
        res,
        snapshots,
        sku_hsn_overrides=sku_overrides,
    )
    return _safe_response(res)


@router.post("/api/v1/shopify/apply-diffs")
def shopify_apply_diffs_endpoint(payload: ShopifyApplyDiffsRequest) -> JSONResponse:
    """Apply ONLY founder-approved 2026-07+ Shopify mutations (offline dry-run or live)."""
    audit_req = ShopifyAuditRequest(
        shop_domain=payload.shop_domain,
        api_version=payload.api_version,
        tax_mode=payload.tax_mode,
        aato_inr=payload.aato_inr,
        seller_state=payload.seller_state,
        buyer_state=payload.buyer_state,
        catalog_json=payload.catalog_json,
        collection_registry=payload.collection_registry,
    )
    audit = audit_shopify_catalog(audit_req)
    approved_cards, rejected_records, gate_exceptions = validate_approved_diffs(
        audit,
        payload.approved_diff_ids,
        payload.explicit_founder_approval,
    )
    if gate_exceptions or not approved_cards:
        blocked_res = ShopifyApplyDiffsResult(
            safe_end_state=SafeEndState.HARD_INTEGRITY_BLOCK,
            shop_domain=audit.shop_domain,
            api_version=audit.api_version,
            mode="blocked",
            requested_count=len(payload.approved_diff_ids),
            applied_count=0,
            rejected_count=max(len(rejected_records), len(payload.approved_diff_ids)),
            cost_inr=Decimal("0.00"),
            results=tuple(rejected_records),
            exceptions=tuple(gate_exceptions),
            policy_1_2_1_notice=POLICY_1_2_1_NOTICE,
            plain_english_summary=(
                gate_exceptions[0].narration
                if gate_exceptions
                else "Shopify sync blocked pending explicit founder approval."
            ),
        )
        return _safe_response(blocked_res)

    client = ShopifyGraphQLClient()
    mode, exec_records, exec_exceptions = client.execute_mutations(
        shop_domain=audit.shop_domain,
        api_version=audit.api_version,
        diffs=approved_cards,
        execute_live=payload.execute_live,
    )
    applied_count = sum(1 for r in exec_records if r.status in {"simulated_ok", "applied_live"})
    rejected_count = len(exec_records) - applied_count

    if payload.persist_audit and applied_count > 0:
        mutations_used = sorted({r.mutation_name for r in exec_records if r.status in {"simulated_ok", "applied_live"}})
        get_workspace_store().record_audit_event(
            entity_type="shopify_sync",
            entity_id=audit.shop_domain,
            action="shopify_sync_applied",
            actor="founder",
            detail=(
                f"{mode} applied {applied_count} GraphQL {audit.api_version} change(s) "
                f"({', '.join(mutations_used)}) for {audit.shop_domain}."
            ),
        )

    has_hard = any(ex.severity == SafeEndState.HARD_INTEGRITY_BLOCK for ex in exec_exceptions)
    if has_hard or mode == "blocked":
        final_state = SafeEndState.HARD_INTEGRITY_BLOCK
    elif exec_exceptions or rejected_count > 0:
        final_state = SafeEndState.NEEDS_REVIEW
    else:
        final_state = SafeEndState.AUTO_VERIFIED

    warnings = tuple(
        ex.narration for ex in exec_exceptions if ex.severity == SafeEndState.NEEDS_REVIEW
    )
    if final_state == SafeEndState.AUTO_VERIFIED:
        summary = (
            f"Safely synced {applied_count} Shopify {audit.api_version} compliance change(s) in "
            f"{mode} mode."
        )
    elif warnings and rejected_count == 0:
        summary = warnings[0]
    else:
        summary = (
            f"Shopify sync finished with {applied_count} applied and {rejected_count} failed/rejected."
        )
    res = ShopifyApplyDiffsResult(
        safe_end_state=final_state,
        shop_domain=audit.shop_domain,
        api_version=audit.api_version,
        mode=mode,
        requested_count=len(approved_cards),
        applied_count=applied_count,
        rejected_count=rejected_count,
        cost_inr=Decimal("0.00"),
        results=tuple(exec_records),
        warnings=warnings,
        exceptions=tuple(exec_exceptions),
        policy_1_2_1_notice=POLICY_1_2_1_NOTICE,
        plain_english_summary=summary,
    )
    return _safe_response(res)


@router.get("/api/v1/multichannel/sample-bundle")
def multichannel_sample_bundle_endpoint() -> dict[str, Any]:
    """Return Dec 2026 sample Amazon/Flipkart/Blinkit/Zepto, ISD GSTR-6 & E-Invoice bundle."""
    return load_sample_multichannel_bundle()


@router.post("/api/v1/multichannel/reconcile")
def multichannel_reconcile_endpoint(payload: MultiChannelReconRequest) -> JSONResponse:
    """Reconcile multi-channel & quick-commerce settlements, 0.5% TCS, APOB & Dr==Cr ledger."""
    res = reconcile_multichannel_and_tcs(payload)
    if payload.persist_audit and res.safe_end_state == SafeEndState.AUTO_VERIFIED:
        get_workspace_store().record_audit_event(
            entity_type="multichannel_recon",
            entity_id=f"{payload.brand_name.strip()}:{payload.return_period}",
            action="multichannel_recon_verified",
            actor="founder",
            detail=(
                f"Verified {res.lines_processed} lines: net sales Rs {res.net_sales_revenue_inr}, "
                f"0.5% TCS Rs {res.total_statutory_tcs_inr}, stock transfer Rs {res.stock_transfer_value_inr}."
            ),
        )
    return _safe_response(res)


@router.post("/api/v1/multichannel/isd-gstr6")
def multichannel_isd_gstr6_endpoint(payload: ISDGstr6Request) -> JSONResponse:
    """Compute April 2025 mandatory ISD Form GSTR-6 pro-rata ITC distribution across GSTINs."""
    res = compute_isd_gstr6_distribution(payload)
    if payload.persist_audit and res.safe_end_state == SafeEndState.AUTO_VERIFIED:
        get_workspace_store().record_audit_event(
            entity_type="isd_gstr6",
            entity_id=f"{res.isd_gstin}:{res.return_period}",
            action="isd_gstr6_computed",
            actor="founder",
            detail=(
                f"ISD GSTR-6 ({res.return_period}): Distributed Rs {res.total_distributed_eligible_itc} "
                f"eligible + Rs {res.total_distributed_ineligible_itc} Sec 17(5) ITC across "
                f"{len(res.branch_allocations)} branches."
            ),
        )
    return _safe_response(res)


@router.post("/api/v1/multichannel/einvoice-irn")
def multichannel_einvoice_irn_endpoint(payload: EInvoicePreFlightRequest) -> JSONResponse:
    """Validate Rule 48(4) E-Invoicing mandate, 6-digit HSN & >=Rs 10Cr 30-day IRP reporting rule."""
    res = generate_einvoice_irn_preflight(payload)
    if (
        payload.persist_audit
        and res.safe_end_state == SafeEndState.AUTO_VERIFIED
        and res.irn_preview
    ):
        get_workspace_store().record_audit_event(
            entity_type="einvoice_irn",
            entity_id=payload.doc_no.strip().upper(),
            action="einvoice_irn_preflight_ok",
            actor="founder",
            detail=(
                f"NIC E-Invoice pre-flight OK for {payload.doc_no.strip().upper()} ({res.fin_year}), "
                f"IRN preview: {res.irn_preview[:16]}..."
            ),
        )
    return _safe_response(res)


@router.post("/api/v1/multichannel/import-csv")
def multichannel_import_csv_endpoint(
    payload: MarketplaceCSVImportRequest,
) -> JSONResponse:
    """Import real Amazon/Flipkart/Blinkit/Zepto/Meesho/Nykaa sales & payout CSVs."""
    supported_csv_channels = {
        SalesChannel.AMAZON_IN,
        SalesChannel.FLIPKART,
        SalesChannel.BLINKIT_B2B_PO,
        SalesChannel.ZEPTO_B2B_PO,
        SalesChannel.MEESHO,
        SalesChannel.NYKAA,
    }
    if payload.channel not in supported_csv_channels:
        ex = ReconciliationException(
            source="marketplace_csv_api",
            code="UNSUPPORTED_MARKETPLACE_CSV_CHANNEL",
            severity=SafeEndState.NEEDS_REVIEW,
            bucket=TriageBucket.C,
            amount_diff=Decimal("0.00"),
            narration=(
                "UNSUPPORTED_MARKETPLACE_CSV_CHANNEL: CSV import supports "
                "amazon_in, flipkart, blinkit_b2b_po, zepto_b2b_po, meesho, and nykaa; "
                f"got '{payload.channel.value}'."
            ),
        )
        return _safe_response(
            MarketplaceCSVImportResponse(
                safe_end_state=SafeEndState.NEEDS_REVIEW,
                channel=payload.channel,
                exceptions=(ex,),
                plain_english_summary=ex.narration,
            )
        )

    channel_labels = {
        SalesChannel.AMAZON_IN: "Amazon",
        SalesChannel.FLIPKART: "Flipkart",
        SalesChannel.BLINKIT_B2B_PO: "Blinkit",
        SalesChannel.ZEPTO_B2B_PO: "Zepto",
        SalesChannel.MEESHO: "Meesho",
        SalesChannel.NYKAA: "Nykaa",
    }
    channel_label = channel_labels[payload.channel]
    settlement_given = bool(payload.settlement_csv.strip())
    mtr = None
    sales = None
    channel_sales = None
    settlement: Any = None
    settlement_parse_error = ""
    warnings: list[str] = []
    parse_summary: dict[str, Any] = {}
    tax_report_exceptions: list[ReconciliationException] = []
    rows_parsed = 0

    try:
        if payload.channel == SalesChannel.AMAZON_IN:
            mtr = parse_amazon_mtr_csv(payload.tax_report_csv)
            tax_report_exceptions.extend(mtr.exceptions)
            warnings.extend(mtr.warnings)
            rows_parsed = len(mtr.rows)
            parse_summary = {
                "parser": "amazon_mtr",
                "detected_segment": mtr.detected_segment,
                "rows_parsed": rows_parsed,
                "b2b_row_count": mtr.b2b_row_count,
                "b2c_row_count": mtr.b2c_row_count,
                "shipment_rows": mtr.shipment_rows,
                "refund_rows": mtr.refund_rows,
                "cancelled_rows_skipped": mtr.cancelled_rows_skipped,
                "free_replacement_rows_skipped": mtr.free_replacement_rows_skipped,
                "gross_taxable_value": str(mtr.gross_taxable_value),
                "returns_taxable_value": str(mtr.returns_taxable_value),
                "net_taxable_value": str(mtr.net_taxable_value),
                "net_cgst": str(mtr.net_cgst),
                "net_sgst": str(mtr.net_sgst),
                "net_igst": str(mtr.net_igst),
                "net_cess": str(mtr.net_cess),
                "net_total_tax": str(mtr.net_total_tax),
                "tcs_reported_in_mtr": str(mtr.tcs_reported_in_mtr),
                "tax_report_safe_end_state": mtr.safe_end_state.value,
            }
        elif payload.channel == SalesChannel.FLIPKART:
            sales = parse_flipkart_sales_csv(payload.tax_report_csv)
            tax_report_exceptions.extend(sales.exceptions)
            warnings.extend(sales.warnings)
            rows_parsed = len(sales.rows)
            parse_summary = {
                "parser": "flipkart_sales",
                "rows_parsed": rows_parsed,
                "sale_rows": sales.sale_rows,
                "return_rows": sales.return_rows,
                "cancelled_rows_skipped": sales.cancelled_rows_skipped,
                "b2b_row_count": sales.b2b_row_count,
                "b2c_row_count": sales.b2c_row_count,
                "gross_taxable_value": str(sales.gross_taxable_value),
                "returns_taxable_value": str(sales.returns_taxable_value),
                "net_taxable_value": str(sales.net_taxable_value),
                "net_cgst": str(sales.net_cgst),
                "net_sgst": str(sales.net_sgst),
                "net_igst": str(sales.net_igst),
                "net_cess": str(sales.net_cess),
                "net_total_tax": str(sales.net_total_tax),
                "tcs_total": str(sales.tcs_total),
                "tcs_cgst": str(sales.tcs_cgst),
                "tcs_sgst": str(sales.tcs_sgst),
                "tcs_igst": str(sales.tcs_igst),
                "tds_194o_total": str(sales.tds_194o_total),
                "marketplace_fee_total": str(sales.marketplace_fee_total),
                "marketplace_fee_gst_total": str(sales.marketplace_fee_gst_total),
                "bank_settlement_total": str(sales.bank_settlement_total),
                "has_settlement_columns": sales.has_settlement_columns,
                "tax_report_safe_end_state": sales.safe_end_state.value,
            }
        else:
            qc_parsers = {
                SalesChannel.BLINKIT_B2B_PO: parse_blinkit_sales_csv,
                SalesChannel.ZEPTO_B2B_PO: parse_zepto_sales_csv,
                SalesChannel.MEESHO: parse_meesho_sales_csv,
                SalesChannel.NYKAA: parse_nykaa_sales_csv,
            }
            channel_sales = qc_parsers[payload.channel](
                payload.tax_report_csv,
                seller_state=payload.default_dispatch_state
                or get_workspace_store().get_brand_profile().brand_state,
            )
            tax_report_exceptions.extend(channel_sales.exceptions)
            warnings.extend(channel_sales.warnings)
            rows_parsed = len(channel_sales.rows)
            parse_summary = {
                "parser": f"{payload.channel.value}_sales",
                "operating_model": channel_sales.operating_model.value,
                "rows_parsed": rows_parsed,
                "sale_rows": channel_sales.sale_rows,
                "return_rows": channel_sales.return_rows,
                "cancelled_rows_skipped": channel_sales.cancelled_rows_skipped,
                "b2b_row_count": channel_sales.b2b_row_count,
                "b2c_row_count": channel_sales.b2c_row_count,
                "gross_taxable_value": str(channel_sales.gross_taxable_value),
                "returns_taxable_value": str(channel_sales.returns_taxable_value),
                "net_taxable_value": str(channel_sales.net_taxable_value),
                "net_cgst": str(channel_sales.net_cgst),
                "net_sgst": str(channel_sales.net_sgst),
                "net_igst": str(channel_sales.net_igst),
                "net_cess": str(channel_sales.net_cess),
                "net_total_tax": str(channel_sales.net_total_tax),
                "tcs_total": str(channel_sales.tcs_total),
                "tds_194o_total": str(channel_sales.tds_194o_total),
                "short_receipt_total": str(channel_sales.short_receipt_total),
                "tax_report_safe_end_state": channel_sales.safe_end_state.value,
            }
    except ValueError as exc:
        ex = ReconciliationException(
            source="marketplace_csv_api",
            code="INVALID_MARKETPLACE_CSV_FORMAT",
            severity=SafeEndState.HARD_INTEGRITY_BLOCK,
            bucket=TriageBucket.A,
            amount_diff=Decimal("0.00"),
            narration=f"INVALID_MARKETPLACE_CSV_FORMAT: {exc}",
        )
        return _safe_response(
            MarketplaceCSVImportResponse(
                safe_end_state=SafeEndState.HARD_INTEGRITY_BLOCK,
                channel=payload.channel,
                exceptions=(ex,),
                plain_english_summary=ex.narration,
            )
        )

    tax_report_hard_block = any(
        ex.severity == SafeEndState.HARD_INTEGRITY_BLOCK
        for ex in tax_report_exceptions
    )

    settlement_exceptions: list[ReconciliationException] = []
    if settlement_given:
        if payload.channel == SalesChannel.AMAZON_IN:
            try:
                amz_settlement = parse_amazon_settlement_csv(payload.settlement_csv)
            except ValueError as exc:
                settlement_parse_error = str(exc)
            else:
                settlement = amz_settlement
                settlement_exceptions.extend(amz_settlement.exceptions)
                warnings.extend(amz_settlement.warnings)
                parse_summary.update(
                    {
                        "settlement_format_detected": amz_settlement.format_detected,
                        "settlement_safe_end_state": amz_settlement.safe_end_state.value,
                        "settlement_rows_parsed": len(amz_settlement.rows),
                        "settlement_currency": amz_settlement.currency,
                        "settlement_gross_product_sales": str(
                            amz_settlement.gross_product_sales
                        ),
                        "settlement_refund_product_sales": str(
                            amz_settlement.refund_product_sales
                        ),
                        "settlement_commission_and_selling_fees": str(
                            amz_settlement.commission_and_selling_fees
                        ),
                        "settlement_commission_gst": str(
                            amz_settlement.commission_gst
                        ),
                        "settlement_tcs_deducted": str(amz_settlement.tcs_deducted),
                        "settlement_tds_194o_deducted": str(
                            amz_settlement.tds_194o_deducted
                        ),
                        "settlement_net_payout_amount": str(
                            amz_settlement.net_payout_amount
                        ),
                    }
                )
        elif payload.channel == SalesChannel.FLIPKART:
            try:
                fk_settlement = parse_flipkart_settlement_csv(payload.settlement_csv)
            except ValueError as exc:
                settlement_parse_error = str(exc)
            else:
                settlement = fk_settlement
                settlement_exceptions.extend(fk_settlement.exceptions)
                warnings.extend(fk_settlement.warnings)
                parse_summary.update(
                    {
                        "settlement_rows_parsed": len(fk_settlement.rows),
                        "settlement_safe_end_state": fk_settlement.safe_end_state.value,
                        "settlement_total_marketplace_fee": str(
                            fk_settlement.total_marketplace_fee
                        ),
                        "settlement_total_marketplace_fee_gst": str(
                            fk_settlement.total_marketplace_fee_gst
                        ),
                        "settlement_total_tcs": str(fk_settlement.total_tcs),
                        "settlement_total_tds_194o": str(fk_settlement.total_tds_194o),
                        "settlement_total_bank_settlement": str(
                            fk_settlement.total_bank_settlement
                        ),
                    }
                )
        else:
            qc_settle_parsers = {
                SalesChannel.BLINKIT_B2B_PO: parse_blinkit_settlement_csv,
                SalesChannel.ZEPTO_B2B_PO: parse_zepto_settlement_csv,
                SalesChannel.MEESHO: parse_meesho_settlement_csv,
                SalesChannel.NYKAA: parse_nykaa_settlement_csv,
            }
            try:
                qc_settlement = qc_settle_parsers[payload.channel](payload.settlement_csv)
            except ValueError as exc:
                settlement_parse_error = str(exc)
            else:
                settlement = qc_settlement
                settlement_exceptions.extend(qc_settlement.exceptions)
                warnings.extend(qc_settlement.warnings)
                parse_summary.update(
                    {
                        "settlement_rows_parsed": len(qc_settlement.rows),
                        "settlement_safe_end_state": qc_settlement.safe_end_state.value,
                        "settlement_total_commission_fee": str(
                            qc_settlement.total_commission_fee
                        ),
                        "settlement_total_commission_gst": str(
                            qc_settlement.total_commission_gst
                        ),
                        "settlement_total_tcs": str(qc_settlement.total_tcs),
                        "settlement_total_tds": str(qc_settlement.total_tds),
                        "settlement_total_short_receipt": str(
                            qc_settlement.total_short_receipt
                        ),
                        "settlement_total_bank_settlement": str(
                            qc_settlement.total_bank_settlement
                        ),
                    }
                )

    parse_exceptions: list[ReconciliationException] = list(tax_report_exceptions)
    gst_sales = None
    affected_periods: list[str] = []
    gst_problems: list[ReconciliationException] = []
    invoices_total = 0
    invoices_included = 0
    main_month = ""

    if not tax_report_hard_block:
        if payload.channel == SalesChannel.AMAZON_IN:
            marketplace_rows = rows_from_amazon(mtr.rows if mtr is not None else ())
        elif payload.channel == SalesChannel.FLIPKART:
            marketplace_rows = rows_from_flipkart(sales.rows if sales is not None else ())
        else:
            marketplace_rows = rows_from_channel_sales(
                channel_sales.rows if channel_sales is not None else ()
            )
        main_month = main_month_for_rows(marketplace_rows)
        profile = get_workspace_store().get_brand_profile()
        gst_sales = build_marketplace_gst_sales(
            marketplace_rows,
            channel_label=channel_label,
            brand_gstin=profile.brand_gstin,
            brand_state=profile.brand_state,
        )
        period_keys = (
            set(gst_sales.lines_by_period)
            | set(gst_sales.problems_by_period)
            | set(gst_sales.invoices_total)
            | set(gst_sales.invoices_included)
        )
        affected_periods = sorted(
            period_keys,
            key=lambda p: (int(p[2:]), int(p[:2])) if len(p) == 6 and p.isdigit() else (0, 0),
            reverse=True,
        )
        for period_key in affected_periods:
            gst_problems.extend(
                cap_marketplace_problems(
                    gst_sales.problems_by_period.get(period_key, ()),
                    period=period_key,
                    channel_label=channel_label,
                )
            )
            invoices_total += gst_sales.invoices_total.get(period_key, 0)
            invoices_included += gst_sales.invoices_included.get(period_key, 0)
        if rows_parsed == 0:
            parse_exceptions.append(
                ReconciliationException(
                    source="marketplace_csv_api",
                    code="EMPTY_MARKETPLACE_CSV_DATA",
                    severity=SafeEndState.NEEDS_REVIEW,
                    bucket=TriageBucket.C,
                    amount_diff=Decimal("0.00"),
                    narration=(
                        "No reconcilable marketplace sales/return lines were produced from "
                        "the uploaded CSV."
                    ),
                )
            )

    lines: list[MultiChannelOrderLine] = []
    bridge_exceptions: list[ReconciliationException] = []
    reconciliation: MultiChannelReconResult | None = None
    reconciliation_exceptions: list[ReconciliationException] = []
    payout_notes: list[str] = []
    if not tax_report_hard_block:
        if payload.channel == SalesChannel.AMAZON_IN and mtr is not None:
            lines, bridge_exceptions = build_amazon_multichannel_lines(
                mtr,
                settlement,
                default_dispatch_state=payload.default_dispatch_state,
            )
        elif payload.channel == SalesChannel.FLIPKART and sales is not None:
            lines, bridge_exceptions = build_flipkart_multichannel_lines(
                sales,
                settlement,
                default_dispatch_state=payload.default_dispatch_state,
            )
        elif channel_sales is not None:
            qc_builders = {
                SalesChannel.BLINKIT_B2B_PO: build_blinkit_multichannel_lines,
                SalesChannel.ZEPTO_B2B_PO: build_zepto_multichannel_lines,
                SalesChannel.MEESHO: build_meesho_multichannel_lines,
                SalesChannel.NYKAA: build_nykaa_multichannel_lines,
            }
            lines, bridge_exceptions = qc_builders[payload.channel](
                channel_sales,
                settlement,
                default_dispatch_state=payload.default_dispatch_state,
            )

    if settlement_given:
        settlement_error_exception: ReconciliationException | None = None
        if settlement_parse_error:
            settlement_error_exception = ReconciliationException(
                source="marketplace_csv_api",
                code="INVALID_MARKETPLACE_SETTLEMENT_CSV",
                severity=SafeEndState.NEEDS_REVIEW,
                bucket=TriageBucket.C,
                amount_diff=Decimal("0.00"),
                narration=f"INVALID_MARKETPLACE_SETTLEMENT_CSV: {settlement_parse_error}",
            )
        if (
            not tax_report_hard_block
            and payload.reconcile
            and settlement is not None
            and len(lines) >= 1
        ):
            recon_period = payload.return_period or main_month or ""
            reconciliation = reconcile_multichannel_and_tcs(
                MultiChannelReconRequest(
                    brand_name=payload.brand_name,
                    return_period=recon_period,
                    recon_date=payload.recon_date,
                    aato_inr=payload.aato_inr,
                    ever_crossed_5cr_since_2017=payload.ever_crossed_5cr_since_2017,
                    registered_state_gstins=payload.registered_state_gstins,
                    lines=lines,
                    persist_audit=False,
                )
            )
            reconciliation_exceptions = list(reconciliation.exceptions)
            warnings.extend(reconciliation.warnings)
        payout_problem_models: list[ReconciliationException] = []
        if settlement_error_exception is not None:
            payout_problem_models.append(settlement_error_exception)
        payout_problem_models.extend(settlement_exceptions)
        payout_problem_models.extend(bridge_exceptions)
        payout_problem_models.extend(reconciliation_exceptions)
        payout_notes = [problem.narration for problem in payout_problem_models]
        if settlement_error_exception is not None:
            parse_exceptions.append(settlement_error_exception)
        parse_exceptions.extend(settlement_exceptions)
        parse_exceptions.extend(bridge_exceptions)
        parse_exceptions.extend(reconciliation_exceptions)
    else:
        payout_notes = ["Add the settlement file to check payouts and TCS."]

    if tax_report_hard_block:
        final_state = SafeEndState.HARD_INTEGRITY_BLOCK
    else:
        has_gst_needs_review = bool(gst_problems) or any(
            ex.severity == SafeEndState.NEEDS_REVIEW for ex in tax_report_exceptions
        )
        extra_review_exceptions = [
            ex
            for ex in parse_exceptions
            if ex.severity == SafeEndState.NEEDS_REVIEW
            and ex not in tax_report_exceptions
            and ex not in settlement_exceptions
            and ex not in bridge_exceptions
            and ex not in reconciliation_exceptions
        ]
        if extra_review_exceptions:
            has_gst_needs_review = True
        has_payout_needs_review = False
        if settlement_given:
            if payout_notes:
                has_payout_needs_review = True
            if reconciliation is not None and (
                reconciliation.safe_end_state != SafeEndState.AUTO_VERIFIED
                or not reconciliation.books_balanced
            ):
                has_payout_needs_review = True
        if has_gst_needs_review or has_payout_needs_review:
            final_state = SafeEndState.NEEDS_REVIEW
        else:
            final_state = SafeEndState.AUTO_VERIFIED

    if (
        payload.save_to_workspace
        and not tax_report_hard_block
        and gst_sales is not None
    ):
        store = get_workspace_store()
        # Kept with one month only, so a later bank statement can find each transfer.
        payouts = marketplace_payouts(settlement) if settlement is not None else []
        payout_period = main_month if main_month in affected_periods else next(iter(affected_periods), "")
        for period_key in affected_periods:
            store.save_marketplace_sales_run(
                channel=payload.channel.value,
                return_period=period_key,
                summary=reconciliation,
                outward_lines=gst_sales.lines_by_period.get(period_key, ()),
                gst_problems=gst_sales.problems_by_period.get(period_key, ()),
                invoices_total=gst_sales.invoices_total.get(period_key, 0),
                invoices_included=gst_sales.invoices_included.get(period_key, 0),
                payouts=payouts if period_key == payout_period else (),
            )

    if payload.persist_audit and final_state == SafeEndState.AUTO_VERIFIED:
        get_workspace_store().record_audit_event(
            entity_type="marketplace_csv_import",
            entity_id=(
                f"{payload.channel.value}:"
                f"{payload.return_period or main_month or ','.join(affected_periods)}"
            ),
            action="marketplace_csv_import_verified",
            actor="founder",
            detail=(
                f"Imported {rows_parsed} {payload.channel.value} CSV rows into "
                f"{len(lines)} lines; final state auto_verified."
            ),
        )

    if tax_report_hard_block:
        summary = (
            parse_exceptions[0].narration
            if parse_exceptions
            else "Marketplace CSV import blocked."
        )
    else:
        month_names = (
            "Jan",
            "Feb",
            "Mar",
            "Apr",
            "May",
            "Jun",
            "Jul",
            "Aug",
            "Sep",
            "Oct",
            "Nov",
            "Dec",
        )
        month_labels: list[str] = []
        for period_key in affected_periods:
            if len(period_key) == 6 and period_key.isdigit():
                month_num = int(period_key[:2])
                if 1 <= month_num <= 12:
                    month_labels.append(f"{month_names[month_num - 1]} {period_key[2:]}")
        if not month_labels and main_month:
            month_num = int(main_month[:2])
            if 1 <= month_num <= 12:
                month_labels.append(f"{month_names[month_num - 1]} {main_month[2:]}")
        if len(month_labels) <= 1:
            months_text = month_labels[0] if month_labels else ""
        elif len(month_labels) == 2:
            months_text = f"{month_labels[0]} and {month_labels[1]}"
        else:
            months_text = f"{', '.join(month_labels[:-1])} and {month_labels[-1]}"
        summary = f"Saved {invoices_included} of {invoices_total} {channel_label} invoices"
        if months_text:
            summary += f" for {months_text}"
        summary += "."
        if gst_problems:
            problem_count = len(gst_problems)
            verb = "needs" if problem_count == 1 else "need"
            summary += f" {problem_count} {verb} a look: {gst_problems[0].narration}"
        if not settlement_given:
            summary += " Add the settlement file to check payouts and TCS."
        elif payout_notes and final_state == SafeEndState.NEEDS_REVIEW:
            summary += f" Payouts could not be verified cleanly: {payout_notes[0]}"

    response_exceptions = list(parse_exceptions)
    for problem in gst_problems:
        if problem not in response_exceptions:
            response_exceptions.append(problem)

    response = MarketplaceCSVImportResponse(
        safe_end_state=final_state,
        channel=payload.channel,
        rows_parsed=rows_parsed,
        lines_generated=tuple(lines),
        parse_summary=parse_summary,
        reconciliation=reconciliation,
        affected_periods=affected_periods,
        invoices_total=invoices_total,
        invoices_included=invoices_included,
        gst_problems=gst_problems,
        payout_notes=payout_notes,
        warnings=tuple(warnings),
        exceptions=tuple(response_exceptions),
        plain_english_summary=summary,
    )
    return _safe_response(response)


@router.get("/api/v1/multichannel/runs")
def multichannel_runs_endpoint(
    company_id: str | None = None,
    return_period: str = "",
    channel: str = "",
    limit: int = 50,
) -> JSONResponse:
    """List saved marketplace CSV import & reconciliation runs newest-first."""
    try:
        runs = get_workspace_store().list_marketplace_sales_runs(
            company_id=company_id,
            return_period=return_period,
            channel=channel,
            limit=limit,
        )
    except ValueError as exc:
        return JSONResponse(
            status_code=422,
            content={
                "status": "review_draft",
                "safe_end_state": SafeEndState.HARD_INTEGRITY_BLOCK.value,
                "error": str(exc),
            },
        )
    return JSONResponse(
        status_code=200,
        content={
            "count": len(runs),
            "runs": [run.model_dump(mode="json") for run in runs],
        },
    )


@router.delete("/api/v1/multichannel/runs/{channel}/{return_period}")
def delete_marketplace_month_endpoint(
    channel: str,
    return_period: str,
    payload: WorkspaceConfirmRequest | None = None,
) -> JSONResponse:
    """Delete one channel's saved marketplace runs for a month after explicit confirmation."""
    if payload is None or payload.confirm is not True:
        return JSONResponse(
            status_code=422,
            content={
                "status": "review_draft",
                "safe_end_state": SafeEndState.NEEDS_REVIEW.value,
                "error": "Deleting a marketplace month requires confirm: true.",
            },
        )
    try:
        deleted = get_workspace_store().delete_marketplace_month(
            channel, return_period
        )
    except ValueError as exc:
        return JSONResponse(
            status_code=422,
            content={
                "status": "review_draft",
                "safe_end_state": SafeEndState.NEEDS_REVIEW.value,
                "error": str(exc),
            },
        )
    return JSONResponse(
        status_code=200,
        content={
            "status": "deleted",
            "channel": channel.strip().lower(),
            "return_period": return_period.strip(),
            "deleted_runs": deleted,
        },
    )
