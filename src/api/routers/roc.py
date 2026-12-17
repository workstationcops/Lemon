"""Domain FastAPI router: roc endpoints."""
from __future__ import annotations

from datetime import date
from typing import Any

from fastapi import APIRouter
from fastapi.responses import JSONResponse


from src.engine.compliance_schemes import (
    build_compliance_calendar,
    build_compliance_overview,
    evaluate_govt_schemes,
    evaluate_regulatory_alerts,
    extract_workspace_signals,
    load_sample_compliance_profile,
)
from src.engine.launch_toolkit import (
    check_trademark_precheck,
    evaluate_reg01_preflight,
    evaluate_udyam_advisor,
    get_launch_catalogs,
    simulate_launch_pricing,
)
from src.engine.roc_dataroom import (
    build_ca_cs_data_room_handoff,
    evaluate_dir3_kyc,
    evaluate_roc_compliance,
    load_sample_roc_bundle,
)
from src.schema import (
    CACSHandoffRequest,
    ComplianceProfileRequest,
    Dir3KycRequest,
    LaunchPricingSimRequest,
    Reg01PreFlightRequest,
    ROCComplianceRequest,
    SafeEndState,
    TrademarkPreCheckRequest,
    UdyamAdvisorRequest,
)



from src.api.deps import (
    get_workspace_store,
    _safe_response,
)

router = APIRouter()


@router.get("/api/v1/launch/catalogs")
def launch_catalogs_endpoint() -> dict[str, Any]:
    """Return curated Udyam NIC 2008 categories and Trademark Nice classes."""
    return get_launch_catalogs()


@router.get("/api/v1/launch/sample-bundle")
def launch_sample_bundle_endpoint() -> dict[str, Any]:
    """Return 1-click realistic launch presets for all 4 Stage 02 Launch Toolkit checks."""
    return {
        "udyam_default": {
            "entity_type": "private_limited",
            "category_key": "apparel",
            "activity_model": "contract_job_work_own_design",
            "plant_machinery_investment_inr": "500000.00",
            "annual_turnover_inr": "3500000.00",
            "plans_trademark_filing": True,
            "planned_tm_classes": 2,
        },
        "reg01_default": {
            "entity_type": "private_limited",
            "brand_state": "MH",
            "premises_type": "rented",
            "pan_number": "AABCL1234C",
            "expected_annual_turnover_inr": "1500000.00",
            "ships_interstate": True,
            "sells_on_marketplace": False,
            "uses_foreign_saas_usd": True,
            "aadhaar_mobile_linked": True,
            "has_pan_and_aadhaar": True,
            "has_entity_constitution_doc": True,
            "has_premises_agreement_or_noc": True,
            "has_owner_utility_or_tax_bill": True,
            "owner_name_matches_utility_bill": True,
            "utility_bill_age_days": 22,
            "has_head_lease_or_operator_noc": False,
            "has_bank_proof_ready": True,
            "has_director_class3_dsc": True,
        },
        "pricing_default": {
            "seller_state": "MH",
            "buyer_state": "KA",
            "skus": [
                {
                    "sku": "LMN-TEE-01",
                    "product_name": "Everyday Organic Tee",
                    "mrp_inclusive": "1499.00",
                    "discount_pct": "10.00",
                    "discount_flat_inr": "0.00",
                    "monthly_units": 200,
                },
                {
                    "sku": "LMN-HDY-02",
                    "product_name": "Dead-Zone Fleece Hoodie",
                    "mrp_inclusive": "2799.00",
                    "discount_pct": "0.00",
                    "discount_flat_inr": "0.00",
                    "monthly_units": 80,
                },
                {
                    "sku": "LMN-JKT-03",
                    "product_name": "Festive Quilted Jacket",
                    "mrp_inclusive": "2999.00",
                    "discount_pct": "15.00",
                    "discount_flat_inr": "0.00",
                    "monthly_units": 100,
                },
            ],
        },
        "trademark_default": {
            "brand_name": "Zarra Studio",
            "category_keys": ["apparel"],
            "include_class_35_retail": True,
            "entity_type": "private_limited",
            "has_udyam_or_dpiit": False,
            "competitor_marks": [],
        },
    }


@router.post("/api/v1/launch/udyam-advisor")
def launch_udyam_advisor_endpoint(payload: UdyamAdvisorRequest) -> JSONResponse:
    return _safe_response(evaluate_udyam_advisor(payload))


@router.post("/api/v1/launch/reg01-preflight")
def launch_reg01_preflight_endpoint(payload: Reg01PreFlightRequest) -> JSONResponse:
    return _safe_response(evaluate_reg01_preflight(payload))


@router.post("/api/v1/launch/pricing-sim")
def launch_pricing_sim_endpoint(payload: LaunchPricingSimRequest) -> JSONResponse:
    return _safe_response(simulate_launch_pricing(payload))


@router.post("/api/v1/launch/trademark-check")
def launch_trademark_check_endpoint(payload: TrademarkPreCheckRequest) -> JSONResponse:
    return _safe_response(check_trademark_precheck(payload))


def _hydrate_compliance_profile(payload: ComplianceProfileRequest) -> ComplianceProfileRequest:
    if payload.use_workspace_books and payload.workspace_signals is None:
        ws = get_workspace_store().get_workspace_state()
        return payload.model_copy(update={"workspace_signals": extract_workspace_signals(ws)})
    return payload


@router.get("/api/v1/compliance/sample-profile")
def compliance_sample_profile_endpoint() -> dict[str, Any]:
    """Return 1-click brand compliance presets for Calendar, Alerts & Honest Govt Schemes."""
    return load_sample_compliance_profile()


@router.post("/api/v1/compliance/calendar")
def compliance_calendar_endpoint(payload: ComplianceProfileRequest) -> JSONResponse:
    """Compute entity-, state-, and QRMP-aware upcoming Indian statutory deadlines."""
    return _safe_response(build_compliance_calendar(_hydrate_compliance_profile(payload)))


@router.post("/api/v1/compliance/alerts")
def compliance_alerts_endpoint(payload: ComplianceProfileRequest) -> JSONResponse:
    """Return ledger-triggered 2025-2026 Indian D2C regulatory alerts."""
    return _safe_response(evaluate_regulatory_alerts(_hydrate_compliance_profile(payload)))


@router.post("/api/v1/compliance/schemes")
def compliance_schemes_endpoint(payload: ComplianceProfileRequest) -> JSONResponse:
    """Evaluate honest Indian government schemes eligibility without false promises."""
    return _safe_response(evaluate_govt_schemes(payload))


@router.post("/api/v1/compliance/overview")
def compliance_overview_endpoint(payload: ComplianceProfileRequest) -> JSONResponse:
    """Run Calendar, Regulatory Alerts & Honest Govt Schemes together (with optional SQLite sync)."""
    ws = get_workspace_store().get_workspace_state() if payload.use_workspace_books else None
    return _safe_response(build_compliance_overview(payload, workspace_state=ws))


@router.get("/api/v1/roc/sample-bundle")
def roc_sample_bundle_endpoint() -> dict[str, Any]:
    """Return FY 2025-26 ROC, G.S.R. 943(E) DIR-3 KYC & 0%-commission CA/CS presets."""
    return load_sample_roc_bundle()


@router.post("/api/v1/roc/evaluate")
def roc_evaluate_endpoint(payload: ROCComplianceRequest) -> JSONResponse:
    """Evaluate MCA/ROC filings (INC-20A, AOC-4, MGT-7A, MSME-1, LLP Rule 24 & Sec 403 fees)."""
    res = evaluate_roc_compliance(payload)
    if payload.persist_audit and res.safe_end_state == SafeEndState.AUTO_VERIFIED:
        get_workspace_store().record_audit_event(
            entity_type="roc_compliance",
            entity_id=payload.cin_or_llpin.strip().upper() or payload.brand_name.strip(),
            action="roc_compliance_verified",
            actor="founder",
            detail=(
                f"Verified ROC checklist for {res.brand_name} ({res.entity_type.value}, "
                f"{res.annual_return_form or 'N/A'}): Rs {res.total_accrued_late_fee_inr} late fees."
            ),
        )
    return _safe_response(res)


@router.post("/api/v1/roc/dir3-kyc")
def roc_dir3_kyc_endpoint(payload: Dir3KycRequest) -> JSONResponse:
    """Evaluate MCA G.S.R. 943(E) triennial DIR-3 KYC + 30-day contact change filings."""
    res = evaluate_dir3_kyc(payload)
    if payload.persist_audit and res.safe_end_state == SafeEndState.AUTO_VERIFIED:
        get_workspace_store().record_audit_event(
            entity_type="dir3_kyc",
            entity_id=res.brand_name,
            action="dir3_kyc_verified",
            actor="founder",
            detail=(
                f"Verified {res.directors_checked} Director DIN(s) under G.S.R. 943(E): "
                "Rs 0.00 reactivation fee exposure."
            ),
        )
    return _safe_response(res)


@router.post("/api/v1/roc/ca-handoff")
def roc_ca_handoff_endpoint(payload: CACSHandoffRequest) -> JSONResponse:
    """Assemble 0%-commission, ICAI/Sec 144 compliant CA/CS Data Room package with SHA-256."""
    store = get_workspace_store()
    ws = store.get_workspace_state() if payload.include_workspace_books else None
    res = build_ca_cs_data_room_handoff(payload, workspace_state=ws)
    try:
        periods = store.list_return_periods()
    except Exception:
        periods = []
    latest_period = periods[0] if periods else date.today().strftime("%m%Y")
    res = res.model_copy(
        update={
            "audit_pack_download_url": f"/api/v1/export/ca-audit-pack/{latest_period}",
        }
    )
    if payload.persist_audit and res.safe_end_state == SafeEndState.AUTO_VERIFIED:
        store.record_audit_event(
            entity_type="ca_cs_handoff",
            entity_id=f"{res.brand_name}:{res.fy_label}",
            action="ca_cs_dataroom_packaged",
            actor="founder",
            detail=(
                f"Packaged 0%-commission Data Room for {res.practitioner_name} ({res.fy_label}), "
                f"SHA-256: {res.bundle_sha256[:16]}..."
            ),
        )
    return _safe_response(res)
