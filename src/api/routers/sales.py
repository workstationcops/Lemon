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
    check_inverted_duty_trapped_itc,
    compute_apparel_gst,
    compute_d2c_gst,
    compute_rcm_igst,
    search_hsn_catalog,
    validate_gstin,
)
from src.engine.invoices import generate_rule46_invoice
from src.engine.multichannel import (
    build_marketplace_outward_supply_lines,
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
    MultiChannelReconRequest,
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
)



from src.api.deps import (
    get_workspace_store,
    _safe_response,
)

router = APIRouter()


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
                f"{igst} back as Input Tax Credit in Table 4(A)(3)."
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
    return JSONResponse(
        status_code=200,
        content={
            "count": len(items),
            "overrides": [item.model_dump(mode="json") for item in items],
        },
    )


@router.post("/api/v1/hsn/overrides")
def upsert_hsn_override_endpoint(payload: SKUHsnOverrideUpsertRequest) -> JSONResponse:
    try:
        rec = get_workspace_store().upsert_sku_hsn_override(payload)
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
        content={"status": "saved", "override": rec.model_dump(mode="json")},
    )


@router.delete("/api/v1/hsn/overrides/{sku}")
def delete_hsn_override_endpoint(
    sku: str,
    company_id: str | None = None,
) -> JSONResponse:
    try:
        deleted = get_workspace_store().delete_sku_hsn_override(sku, company_id=company_id)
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
    return JSONResponse(status_code=200, content={"status": "deleted", "sku": sku})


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
    return _safe_response(generate_rule46_invoice(payload))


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
    """Import real Amazon/Flipkart tax & settlement CSVs and optionally reconcile 0.5% TCS."""
    if payload.channel not in {SalesChannel.AMAZON_IN, SalesChannel.FLIPKART}:
        ex = ReconciliationException(
            source="marketplace_csv_api",
            code="UNSUPPORTED_MARKETPLACE_CSV_CHANNEL",
            severity=SafeEndState.HARD_INTEGRITY_BLOCK,
            bucket=TriageBucket.A,
            amount_diff=Decimal("0.00"),
            narration=(
                "UNSUPPORTED_MARKETPLACE_CSV_CHANNEL: CSV import supports only "
                f"amazon_in and flipkart, got '{payload.channel.value}'."
            ),
        )
        return _safe_response(
            MarketplaceCSVImportResponse(
                safe_end_state=SafeEndState.HARD_INTEGRITY_BLOCK,
                channel=payload.channel,
                exceptions=(ex,),
                plain_english_summary=ex.narration,
            )
        )

    try:
        parse_exceptions: list[ReconciliationException] = []
        warnings: list[str] = []
        parse_summary: dict[str, Any] = {}

        if payload.channel == SalesChannel.AMAZON_IN:
            mtr = parse_amazon_mtr_csv(payload.tax_report_csv)
            settlement = (
                parse_amazon_settlement_csv(payload.settlement_csv)
                if payload.settlement_csv.strip()
                else None
            )
            tax_report_exceptions = list(mtr.exceptions)
            parse_exceptions.extend(tax_report_exceptions)
            warnings.extend(mtr.warnings)
            rows_parsed = len(mtr.rows)
            if settlement is not None:
                parse_exceptions.extend(settlement.exceptions)
                warnings.extend(settlement.warnings)
            lines, bridge_exceptions = build_amazon_multichannel_lines(
                mtr,
                settlement,
                default_dispatch_state=payload.default_dispatch_state,
            )
            parse_exceptions.extend(bridge_exceptions)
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
            if settlement is not None:
                parse_summary.update(
                    {
                        "settlement_format_detected": settlement.format_detected,
                        "settlement_safe_end_state": settlement.safe_end_state.value,
                        "settlement_rows_parsed": len(settlement.rows),
                        "settlement_currency": settlement.currency,
                        "settlement_gross_product_sales": str(
                            settlement.gross_product_sales
                        ),
                        "settlement_refund_product_sales": str(
                            settlement.refund_product_sales
                        ),
                        "settlement_commission_and_selling_fees": str(
                            settlement.commission_and_selling_fees
                        ),
                        "settlement_commission_gst": str(settlement.commission_gst),
                        "settlement_tcs_deducted": str(settlement.tcs_deducted),
                        "settlement_tds_194o_deducted": str(
                            settlement.tds_194o_deducted
                        ),
                        "settlement_net_payout_amount": str(
                            settlement.net_payout_amount
                        ),
                    }
                )
        else:
            sales = parse_flipkart_sales_csv(payload.tax_report_csv)
            fk_settlement = (
                parse_flipkart_settlement_csv(payload.settlement_csv)
                if payload.settlement_csv.strip()
                else None
            )
            parse_exceptions.extend(sales.exceptions)
            warnings.extend(sales.warnings)
            rows_parsed = len(sales.rows)
            if fk_settlement is not None:
                parse_exceptions.extend(fk_settlement.exceptions)
                warnings.extend(fk_settlement.warnings)
            lines, bridge_exceptions = build_flipkart_multichannel_lines(
                sales,
                fk_settlement,
                default_dispatch_state=payload.default_dispatch_state,
            )
            parse_exceptions.extend(bridge_exceptions)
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
            if fk_settlement is not None:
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

    reconciliation = None
    has_hard_parse_block = any(
        ex.severity == SafeEndState.HARD_INTEGRITY_BLOCK for ex in parse_exceptions
    )
    if len(lines) == 0 and not has_hard_parse_block:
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
    if payload.reconcile and not has_hard_parse_block and len(lines) >= 1:
        reconciliation = reconcile_multichannel_and_tcs(
            MultiChannelReconRequest(
                brand_name=payload.brand_name,
                return_period=payload.return_period,
                recon_date=payload.recon_date,
                aato_inr=payload.aato_inr,
                ever_crossed_5cr_since_2017=payload.ever_crossed_5cr_since_2017,
                registered_state_gstins=payload.registered_state_gstins,
                lines=lines,
                persist_audit=False,
            )
        )
        parse_exceptions.extend(reconciliation.exceptions)
        warnings.extend(reconciliation.warnings)

    if any(
        ex.severity == SafeEndState.HARD_INTEGRITY_BLOCK for ex in parse_exceptions
    ) or (
        reconciliation is not None
        and (
            reconciliation.safe_end_state == SafeEndState.HARD_INTEGRITY_BLOCK
            or not reconciliation.books_balanced
        )
    ):
        final_state = SafeEndState.HARD_INTEGRITY_BLOCK
    elif any(
        ex.severity == SafeEndState.NEEDS_REVIEW for ex in parse_exceptions
    ) or (
        reconciliation is not None
        and reconciliation.safe_end_state == SafeEndState.NEEDS_REVIEW
    ):
        final_state = SafeEndState.NEEDS_REVIEW
    else:
        final_state = SafeEndState.AUTO_VERIFIED

    if final_state == SafeEndState.AUTO_VERIFIED:
        summary = (
            f"Imported {rows_parsed} {payload.channel.value} CSV row(s) into {len(lines)} "
            "grouped channel line(s)"
        )
        if reconciliation is not None:
            summary += (
                f"; reconciled with Rs {reconciliation.net_sales_revenue_inr} net sales, "
                f"Rs {reconciliation.total_statutory_tcs_inr} statutory 0.5% TCS and "
                "Dr == Cr books balanced."
            )
        else:
            summary += "."
    elif parse_exceptions:
        summary = parse_exceptions[0].narration
    else:
        summary = "Marketplace CSV import requires review."

    if (
        payload.save_to_workspace
        and final_state != SafeEndState.HARD_INTEGRITY_BLOCK
        and reconciliation is not None
        and lines
    ):
        outward_lines = build_marketplace_outward_supply_lines(
            lines,
            return_period=payload.return_period,
            recon_date=payload.recon_date,
        )
        get_workspace_store().save_marketplace_sales_run(
            channel=payload.channel.value,
            return_period=payload.return_period,
            summary=reconciliation,
            outward_lines=outward_lines,
        )

    if payload.persist_audit and final_state == SafeEndState.AUTO_VERIFIED:
        get_workspace_store().record_audit_event(
            entity_type="marketplace_csv_import",
            entity_id=f"{payload.channel.value}:{payload.return_period}",
            action="marketplace_csv_import_verified",
            actor="founder",
            detail=(
                f"Imported {rows_parsed} {payload.channel.value} CSV rows into "
                f"{len(lines)} lines; final state auto_verified."
            ),
        )

    response = MarketplaceCSVImportResponse(
        safe_end_state=final_state,
        channel=payload.channel,
        rows_parsed=rows_parsed,
        lines_generated=tuple(lines),
        parse_summary=parse_summary,
        reconciliation=reconciliation,
        warnings=tuple(warnings),
        exceptions=tuple(parse_exceptions),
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
