"""Deterministic Free Launch Toolkit engine (Feature F07 — Stage 02).

Pure symbolic Python + Decimal engine (zero AI/HTTP imports, zero floats):
1. Udyam MSME & NIC 2008 Advisor (April 1, 2025 limits S.O. 1364(E) + Trader NIC 45/46/47 guard)
2. GST REG-01 Pre-Flight Checker (CBIC Instruction No. 03/2025-GST + Rule 8(4A) + Rule 26(1))
3. Launch Coupon Cliff & MRP Dead-Zone Simulator (single-source compute_apparel_gst)
4. Trademark Class & Phonetic Conflict Pre-Check (Nice Classification + Trade Marks Act Sec 9/11)
"""

from __future__ import annotations

import json
import re
from decimal import Decimal
from functools import lru_cache
from src.paths import get_resource_root
from typing import Any

from src.engine.gst import (
    VALID_STATE_CODES,
    _is_safe_decimal,
    _q,
    compute_apparel_gst,
    gstin_format_verification_note,
    validate_gstin,
)
from src.ingest.shopify_csv import normalize_state_code
from src.schema import (
    BusinessActivityModel,
    EntityType,
    LaunchPricingSKUInput,
    LaunchPricingSKUResult,
    LaunchPricingSimRequest,
    LaunchPricingSimResult,
    MAX_SAFE_MONEY,
    MSMETier,
    PremisesType,
    ReconciliationException,
    Reg01DocCheckItem,
    Reg01PreFlightRequest,
    Reg01PreFlightResult,
    SafeEndState,
    TrademarkClassSuggestion,
    TrademarkConflictHit,
    TrademarkPreCheckRequest,
    TrademarkPreCheckResult,
    TriageBucket,
    UdyamAdvisorRequest,
    UdyamAdvisorResult,
    UdyamNICOption,
)

ROOT = get_resource_root()
UDYAM_DATASET_PATH = ROOT / "datasets" / "udyam_nic_d2c.json"
TM_DATASET_PATH = ROOT / "datasets" / "trademark_classes_d2c.json"

ZERO = Decimal("0.00")
HUNDRED = Decimal("100")
SAFE_APPAREL_MRP = Decimal("2625.00")
TEN_LAKHS = Decimal("1000000.00")
TWENTY_LAKHS = Decimal("2000000.00")
FORTY_LAKHS = Decimal("4000000.00")

STATES_10L_THRESHOLD = frozenset({"MN", "MZ", "NL", "TR"})
STATES_20L_THRESHOLD = frozenset({"AR", "ML", "SK", "UK", "PY", "TS"})

PAN_RE = re.compile(r"^[A-Z]{5}[0-9]{4}[A-Z]$")

GENERIC_D2C_WORDS = frozenset(
    {
        "PURE",
        "COTTON",
        "LINEN",
        "SILK",
        "INDIA",
        "INDIAN",
        "DELHI",
        "MUMBAI",
        "BENGALURU",
        "BANGALORE",
        "JAIPUR",
        "SURAT",
        "BEST",
        "NATURAL",
        "ORGANIC",
        "FRESH",
        "SKIN",
        "SKINCARE",
        "HAIR",
        "HAIRCARE",
        "CARE",
        "BEAUTY",
        "GLOW",
        "SERUM",
        "SERUMS",
        "SHAMPOO",
        "CREAM",
        "CREAMS",
        "LOTION",
        "WEAR",
        "APPAREL",
        "CLOTHING",
        "FASHION",
        "STYLE",
        "COFFEE",
        "TEA",
        "SOAP",
        "FOOD",
        "FOODS",
        "SNACKS",
        "GHEE",
        "SPICES",
        "PET",
        "TREATS",
        "CANDLE",
        "CANDLES",
        "SNEAKER",
        "SNEAKERS",
        "STUDIO",
        "STORE",
        "STORES",
        "BRAND",
        "SHOP",
        "OFFICIAL",
        "ORIGINAL",
        "PREMIUM",
        "LUXURY",
        "DESI",
        "HERBAL",
        "HERBALS",
        "AYURVEDA",
        "WELLNESS",
        "HOME",
        "DECOR",
        "JEWELLERY",
        "JEWELRY",
        "BAGS",
        "FOOTWEAR",
        "GOOD",
        "QUALITY",
        "CRAFT",
        "CRAFTS",
        "CO",
        "COMPANY",
        "LAB",
        "LABS",
        "HOUSE",
        "COLLECTION",
        "COLLECTIONS",
    }
)

STRIP_SUFFIX_WORDS = frozenset(
    {
        "STUDIO",
        "INDIA",
        "OFFICIAL",
        "BEAUTY",
        "WEAR",
        "FOODS",
        "FOOD",
        "CO",
        "COMPANY",
        "LABS",
        "LAB",
        "STORE",
        "SHOP",
        "BRAND",
        "CLOTHING",
        "APPAREL",
        "CARE",
        "HOME",
        "WELLNESS",
        "ORIGINALS",
        "ORIGINAL",
    }
)


def _add_ex(
    exceptions: list[ReconciliationException],
    *,
    source: str,
    code: str,
    severity: SafeEndState,
    bucket: TriageBucket,
    amount_diff: Decimal,
    narration: str,
    ref: str,
) -> None:
    exceptions.append(
        ReconciliationException(
            source=source,
            code=code,
            severity=severity,
            bucket=bucket,
            amount_diff=_q(amount_diff) if _is_safe_decimal(amount_diff, MAX_SAFE_MONEY) else ZERO,
            narration=narration,
            metadata={"ref": ref},
        )
    )


@lru_cache(maxsize=1)
def load_udyam_dataset() -> dict[str, Any]:
    return json.loads(UDYAM_DATASET_PATH.read_text(encoding="utf-8"))


def gstin_format_status_label(gstin: str) -> str:
    """Return honest format/checksum wording (never claims GST portal active status)."""
    result = validate_gstin(gstin)
    note = getattr(result, "verification_note", "")
    if note:
        return str(note)
    return gstin_format_verification_note(
        valid=result.valid,
        state_name=result.state_name,
        error=result.error,
    )


@lru_cache(maxsize=1)
def load_trademark_dataset() -> dict[str, Any]:
    return json.loads(TM_DATASET_PATH.read_text(encoding="utf-8"))


def get_launch_catalogs() -> dict[str, Any]:
    """Return curated Udyam categories and Trademark Nice classes for UI dropdowns."""
    udyam = load_udyam_dataset()
    tm = load_trademark_dataset()
    return {
        "udyam_categories": udyam.get("categories", []),
        "udyam_thresholds_apr_2025": udyam.get("msme_thresholds_apr_2025", {}),
        "trademark_classes": tm.get("classes", {}),
        "trademark_category_to_classes": tm.get("category_to_classes", {}),
    }


def _classify_msme_tier(investment: Decimal, turnover: Decimal) -> MSMETier:
    """Apply revised April 1, 2025 composite MSME criteria (S.O. 1364(E))."""
    if investment <= Decimal("25000000.00") and turnover <= Decimal("100000000.00"):
        return MSMETier.MICRO
    if investment <= Decimal("250000000.00") and turnover <= Decimal("1000000000.00"):
        return MSMETier.SMALL
    if investment <= Decimal("1250000000.00") and turnover <= Decimal("5000000000.00"):
        return MSMETier.MEDIUM
    return MSMETier.LARGE_NOT_MSME


def _to_nic_option(raw: dict[str, Any]) -> UdyamNICOption:
    return UdyamNICOption(
        nic_5digit=str(raw["nic_5digit"]),
        nic_2digit=str(raw["nic_2digit"]),
        title=str(raw["title"]),
        activity_type=str(raw["activity_type"]),
        category_key=str(raw["category_key"]),
        msme_samadhaan_eligible=bool(raw["msme_samadhaan_eligible"]),
        sec_43bh_eligible=bool(raw["sec_43bh_eligible"]),
        notes=str(raw["notes"]),
    )


def evaluate_udyam_advisor(req: UdyamAdvisorRequest) -> UdyamAdvisorResult:
    """Determine accurate April 2025 MSME tier, NIC 2008 codes, Trader exclusions & TM savings."""
    dataset = load_udyam_dataset()
    categories = {str(c["category_key"]): c for c in dataset.get("categories", [])}
    exceptions: list[ReconciliationException] = []
    warnings: list[str] = []

    inv = req.plant_machinery_investment_inr
    turn = req.annual_turnover_inr

    if not _is_safe_decimal(inv, MAX_SAFE_MONEY) or inv < ZERO:
        _add_ex(
            exceptions,
            source="udyam_advisor",
            code="INVALID_INVESTMENT_AMOUNT",
            severity=SafeEndState.HARD_INTEGRITY_BLOCK,
            bucket=TriageBucket.A,
            amount_diff=ZERO,
            narration="Plant & machinery investment cannot be negative.",
            ref="investment",
        )
    if not _is_safe_decimal(turn, MAX_SAFE_MONEY) or turn < ZERO:
        _add_ex(
            exceptions,
            source="udyam_advisor",
            code="INVALID_TURNOVER_AMOUNT",
            severity=SafeEndState.HARD_INTEGRITY_BLOCK,
            bucket=TriageBucket.A,
            amount_diff=ZERO,
            narration="Annual turnover cannot be negative.",
            ref="turnover",
        )

    cat_key = req.category_key.strip().lower()
    if cat_key not in categories:
        _add_ex(
            exceptions,
            source="udyam_advisor",
            code="UNKNOWN_D2C_CATEGORY",
            severity=SafeEndState.HARD_INTEGRITY_BLOCK,
            bucket=TriageBucket.A,
            amount_diff=ZERO,
            narration=f"Unknown D2C category '{req.category_key}'. Choose one from the verified catalog.",
            ref=req.category_key,
        )

    if exceptions:
        return UdyamAdvisorResult(
            safe_end_state=SafeEndState.HARD_INTEGRITY_BLOCK,
            msme_tier=MSMETier.MICRO,
            exceptions=tuple(exceptions),
            plain_english_summary=f"Blocked: {exceptions[0].narration}",
        )

    inv_q = _q(inv)
    turn_q = _q(turn)
    tier = _classify_msme_tier(inv_q, turn_q)
    trader_row = categories["pure_online_reseller"]
    service_row = categories["brand_design_services"]
    selected_row = categories[cat_key]

    if tier == MSMETier.LARGE_NOT_MSME:
        _add_ex(
            exceptions,
            source="udyam_advisor",
            code="EXCEEDS_MSME_LIMITS",
            severity=SafeEndState.NEEDS_REVIEW,
            bucket=TriageBucket.C,
            amount_diff=ZERO,
            narration=(
                "Your investment or turnover exceeds the April 2025 MSME Medium cap "
                "(Rs 125 Cr investment / Rs 500 Cr turnover), so this business does not qualify for Udyam MSME benefits."
            ),
            ref="msme_tier",
        )

    trader_only_trap = False
    secondary_nics: list[UdyamNICOption] = []

    if req.activity_model == BusinessActivityModel.PURE_RESELLING_TRADING or cat_key == "pure_online_reseller":
        primary_nic = _to_nic_option(trader_row)
        trader_only_trap = True
        samadhaan_ok = False
        sec_43bh_ok = False
        _add_ex(
            exceptions,
            source="udyam_advisor",
            code="TRADER_NIC_LIMITED_MSME_BENEFITS",
            severity=SafeEndState.NEEDS_REVIEW,
            bucket=TriageBucket.C,
            amount_diff=ZERO,
            narration=(
                "Pure resellers/traders MUST select Trading NIC 47912 (Retail via e-commerce) and NEVER falsely "
                "pick a Manufacturing NIC. Under RBI/MSME rules, NIC 45/46/47 traders get Priority Sector Bank Lending ONLY "
                "— NOT MSME Samadhaan delayed-payment protection and NOT Sec 43B(h)."
            ),
            ref="47912",
        )
    elif req.activity_model == BusinessActivityModel.SERVICES_ONLY or cat_key == "brand_design_services":
        primary_nic = _to_nic_option(service_row)
        samadhaan_ok = tier != MSMETier.LARGE_NOT_MSME
        sec_43bh_ok = tier in {MSMETier.MICRO, MSMETier.SMALL}
    else:
        primary_nic = _to_nic_option(selected_row)
        secondary_nics.append(_to_nic_option(trader_row))
        samadhaan_ok = tier != MSMETier.LARGE_NOT_MSME
        sec_43bh_ok = tier in {MSMETier.MICRO, MSMETier.SMALL}
        if req.activity_model == BusinessActivityModel.CONTRACT_JOB_WORK_OWN_DESIGN:
            warnings.append(
                "Since you own the product specs/designs and manufacture via job-work/contract workshops, keep vendor "
                "job-work agreements, BOM/design tech-packs, and raw material dispatch proofs on file to substantiate "
                f"Manufacturing NIC {primary_nic.nic_5digit}."
            )

    if tier == MSMETier.MEDIUM and not trader_only_trap:
        warnings.append(
            "Medium MSMEs qualify for Udyam registration, but Income Tax Section 43B(h) (45-day buyer payment mandate) "
            "covers Micro and Small enterprises only."
        )

    classes_dec = Decimal(req.planned_tm_classes)
    if req.entity_type == EntityType.PROPRIETORSHIP:
        tm_without = _q(Decimal("4500.00") * classes_dec)
        tm_with = _q(Decimal("4500.00") * classes_dec)
        tm_savings = ZERO
        udyam_before_tm = False
        warnings.append(
            "Sole Proprietors/Individuals already pay the reduced Rs 4,500/class TM-A govt fee even without Udyam — "
            "do not pay an agency claiming Udyam reduces an individual's trademark fee."
        )
    else:
        tm_without = _q(Decimal("9000.00") * classes_dec)
        tm_with = (
            _q(Decimal("4500.00") * classes_dec)
            if tier != MSMETier.LARGE_NOT_MSME
            else _q(Decimal("9000.00") * classes_dec)
        )
        tm_savings = _q(tm_without - tm_with)
        udyam_before_tm = tm_savings > ZERO and req.plans_trademark_filing

    steps = [
        "1. Open the official govt portal udyamregistration.gov.in (Rs 0 govt fee — beware of lookalike paid sites).",
        "2. Verify Aadhaar OTP of the Proprietor / Managing Partner / Authorized Director.",
        f"3. Check business PAN & GSTIN format/checksum — then verify active GSTIN status on gst.gov.in (automatically pulls prior-year ITR & GST turnover; Apr 2025 {tier.value.title()} cap applies).",
        f"4. Select Primary NIC '{primary_nic.nic_5digit}' ({primary_nic.activity_type}: {primary_nic.title})"
        + (
            f" and add Secondary NIC '{secondary_nics[0].nic_5digit}' for D2C storefront retail."
            if secondary_nics
            else "."
        ),
        "5. Download Udyam Certificate instantly"
        + (
            f" BEFORE filing your Form TM-A trademark application to cut govt fees from Rs {tm_without} to Rs {tm_with} (saves Rs {tm_savings}!)."
            if udyam_before_tm
            else "."
        ),
    ]

    safe_state = (
        SafeEndState.NEEDS_REVIEW
        if any(e.severity == SafeEndState.NEEDS_REVIEW for e in exceptions)
        else SafeEndState.AUTO_VERIFIED
    )
    summary = (
        f"Official Apr 2025 MSME Tier: {tier.value.replace('_', ' ').title()} | Primary NIC: {primary_nic.nic_5digit} "
        f"({primary_nic.activity_type}) | Portal Govt Fee: Rs 0.00. "
        + (
            "IMPORTANT: Trading NIC 47912 excludes MSME Samadhaan & Sec 43B(h). "
            if trader_only_trap
            else f"Eligible for MSME Samadhaan ({'Yes' if samadhaan_ok else 'No'}) & Sec 43B(h) ({'Yes' if sec_43bh_ok else 'No'}). "
        )
        + (
            f"Get Udyam FIRST to save Rs {tm_savings} on {req.planned_tm_classes} trademark class(es)!"
            if udyam_before_tm
            else f"Trademark govt fee for {req.planned_tm_classes} class(es): Rs {tm_with}."
        )
    )

    return UdyamAdvisorResult(
        safe_end_state=safe_state,
        msme_tier=tier,
        official_portal_url="https://udyamregistration.gov.in",
        govt_fee_inr=ZERO,
        recommended_primary_nic=primary_nic,
        recommended_secondary_nics=tuple(secondary_nics),
        trader_only_trap=trader_only_trap,
        msme_samadhaan_eligible=samadhaan_ok,
        sec_43bh_eligible=sec_43bh_ok,
        tm_fee_without_udyam_inr=tm_without,
        tm_fee_with_udyam_inr=tm_with,
        tm_fee_savings_inr=tm_savings,
        udyam_before_tm_recommended=udyam_before_tm,
        steps=tuple(steps),
        warnings=tuple(warnings),
        exceptions=tuple(exceptions),
        plain_english_summary=summary,
    )


def evaluate_reg01_preflight(req: Reg01PreFlightRequest) -> Reg01PreFlightResult:
    """Run CBIC Instruction No. 03/2025-GST document pre-flight check to prevent REG-03 rejections."""
    norm_state = normalize_state_code(req.brand_state)
    norm_pan = req.pan_number.strip().upper()
    exceptions: list[ReconciliationException] = []
    warnings: list[str] = []

    if norm_state not in VALID_STATE_CODES:
        _add_ex(
            exceptions,
            source="reg01_preflight",
            code="INVALID_BRAND_STATE",
            severity=SafeEndState.HARD_INTEGRITY_BLOCK,
            bucket=TriageBucket.A,
            amount_diff=ZERO,
            narration=f"Brand state '{req.brand_state}' is not a valid Indian GST state code.",
            ref=req.brand_state,
        )
    if not _is_safe_decimal(req.expected_annual_turnover_inr, MAX_SAFE_MONEY) or req.expected_annual_turnover_inr < ZERO:
        _add_ex(
            exceptions,
            source="reg01_preflight",
            code="INVALID_TURNOVER_AMOUNT",
            severity=SafeEndState.HARD_INTEGRITY_BLOCK,
            bucket=TriageBucket.A,
            amount_diff=ZERO,
            narration="Expected annual turnover cannot be negative.",
            ref="turnover",
        )
    if req.utility_bill_age_days < 0:
        _add_ex(
            exceptions,
            source="reg01_preflight",
            code="INVALID_UTILITY_BILL_AGE",
            severity=SafeEndState.HARD_INTEGRITY_BLOCK,
            bucket=TriageBucket.A,
            amount_diff=ZERO,
            narration="Utility bill age in days cannot be negative.",
            ref="utility_bill_age_days",
        )
    if norm_pan and not PAN_RE.match(norm_pan):
        _add_ex(
            exceptions,
            source="reg01_preflight",
            code="INVALID_PAN_FORMAT",
            severity=SafeEndState.HARD_INTEGRITY_BLOCK,
            bucket=TriageBucket.C,
            amount_diff=ZERO,
            narration=f"PAN '{norm_pan}' must be 10 characters in AAAAA9999A format before starting REG-01.",
            ref=norm_pan,
        )

    if any(e.severity == SafeEndState.HARD_INTEGRITY_BLOCK for e in exceptions):
        return Reg01PreFlightResult(
            safe_end_state=SafeEndState.HARD_INTEGRITY_BLOCK,
            exceptions=tuple(exceptions),
            plain_english_summary=f"Blocked: {exceptions[0].narration}",
        )

    # Mandatory registration triggers for Indian D2C brands (CGST Sec 22 & Sec 24)
    if norm_state in STATES_10L_THRESHOLD:
        goods_threshold = TEN_LAKHS
        threshold_label = "Rs 10,00,000"
    elif norm_state in STATES_20L_THRESHOLD:
        goods_threshold = TWENTY_LAKHS
        threshold_label = "Rs 20,00,000"
    else:
        goods_threshold = FORTY_LAKHS
        threshold_label = "Rs 40,00,000"

    mandatory_reasons: list[str] = []
    if req.ships_interstate:
        mandatory_reasons.append(
            f"Section 24(i) CGST Act: shipping even 1 inter-state order removes the {threshold_label} exemption — GST is mandatory from Rs 1."
        )
    if req.sells_on_marketplace:
        mandatory_reasons.append(
            "Section 24(ix) CGST Act: selling via e-commerce operators collecting TCS (Amazon/Flipkart) requires mandatory registration."
        )
    if req.uses_foreign_saas_usd:
        mandatory_reasons.append(
            "Section 24(iii) CGST Act: paying Reverse Charge (18% RCM) on Shopify/OpenAI USD bills requires mandatory registration."
        )
    if req.expected_annual_turnover_inr > goods_threshold:
        mandatory_reasons.append(
            f"Section 22 CGST Act: aggregate turnover exceeds the {threshold_label} goods threshold applicable in {norm_state}."
        )
    gst_mandatory = len(mandatory_reasons) > 0

    checklist: list[Reg01DocCheckItem] = []

    # 1. KYC PAN & Aadhaar
    kyc_status = "ready" if req.has_pan_and_aadhaar else "missing"
    checklist.append(
        Reg01DocCheckItem(
            doc_code="KYC_PAN_AADHAAR",
            title="Promoter PAN, Aadhaar & Passport Photo (all Partners/Directors)",
            required=True,
            status=kyc_status,
            cbic_rule_ref="CBIC Inst. 03/2025-GST Para 3(a)",
            plain_english_tip="Upload crisp JPEG/PDF without glare; names and DOB must match PAN database exactly.",
        )
    )
    if not req.has_pan_and_aadhaar:
        _add_ex(
            exceptions,
            source="reg01_preflight",
            code="MISSING_KYC_DOCUMENTS",
            severity=SafeEndState.HARD_INTEGRITY_BLOCK,
            bucket=TriageBucket.C,
            amount_diff=ZERO,
            narration="Promoter PAN & Aadhaar copies are mandatory before submitting REG-01.",
            ref="KYC_PAN_AADHAAR",
        )

    # Check PAN 4th character vs entity_type consistency
    if norm_pan:
        fourth = norm_pan[3]
        expected_fourth = {
            EntityType.PROPRIETORSHIP: "P",
            EntityType.PARTNERSHIP: "F",
            EntityType.LLP: "F",
            EntityType.PRIVATE_LIMITED: "C",
            EntityType.OPC: "C",
        }[req.entity_type]
        if fourth != expected_fourth:
            warnings.append(
                f"PAN 4th letter is '{fourth}', whereas {req.entity_type.value} normally uses '{expected_fourth}'. Confirm entity PAN."
            )

    # 2. Constitution proof (non-proprietorship)
    needs_constitution = req.entity_type != EntityType.PROPRIETORSHIP
    const_titles = {
        EntityType.PROPRIETORSHIP: "No separate entity charter needed for Sole Proprietorship",
        EntityType.PARTNERSHIP: "Registered Partnership Deed + Partner Authorization",
        EntityType.LLP: "MCA Certificate of Incorporation + LLP Agreement + DP Authorization",
        EntityType.PRIVATE_LIMITED: "MCA Certificate of Incorporation (CoI) + MOA/AOA + Board Resolution",
        EntityType.OPC: "MCA Certificate of Incorporation (CoI) + MOA/AOA + Director Signatory Proof",
    }
    const_status = (
        "ready"
        if (not needs_constitution or req.has_entity_constitution_doc)
        else "missing"
    )
    checklist.append(
        Reg01DocCheckItem(
            doc_code="ENTITY_CONSTITUTION",
            title=const_titles[req.entity_type],
            required=needs_constitution,
            status=const_status,
            cbic_rule_ref="CBIC Inst. 03/2025-GST Para 3(b)",
            plain_english_tip="Authorized signatory resolution must name the exact Director/Partner filing REG-01.",
        )
    )
    if needs_constitution and not req.has_entity_constitution_doc:
        _add_ex(
            exceptions,
            source="reg01_preflight",
            code="MISSING_ENTITY_CONSTITUTION_DOC",
            severity=SafeEndState.HARD_INTEGRITY_BLOCK,
            bucket=TriageBucket.C,
            amount_diff=ZERO,
            narration=f"{const_titles[req.entity_type]} is mandatory for {req.entity_type.value} REG-01.",
            ref="ENTITY_CONSTITUTION",
        )

    # 3. Premises contract / NOC / ownership proof
    premises_titles = {
        PremisesType.OWNED: "Self-Owned Property Tax Receipt / Khata / Registered Sale Deed",
        PremisesType.RENTED: "Valid Registered/Notarized Rent or Lease Agreement",
        PremisesType.CONSENT_FAMILY: "Signed Owner Consent Letter (NOC) + Owner PAN/Aadhaar",
        PremisesType.COWORKING_VIRTUAL: "Co-Working / Virtual Office Seat Agreement + Operator NOC",
    }
    prem_status = "ready" if req.has_premises_agreement_or_noc else "missing"
    checklist.append(
        Reg01DocCheckItem(
            doc_code="PREMISES_CONTRACT",
            title=premises_titles[req.premises_type],
            required=True,
            status=prem_status,
            cbic_rule_ref="CBIC Inst. 03/2025-GST Para 4 (Strict Owner Proof)",
            plain_english_tip="CBIC 03/2025 prohibits officers from demanding extra notarizations or landlord physical presence beyond listed docs.",
        )
    )
    if not req.has_premises_agreement_or_noc:
        _add_ex(
            exceptions,
            source="reg01_preflight",
            code="MISSING_PREMISES_PROOF",
            severity=SafeEndState.HARD_INTEGRITY_BLOCK,
            bucket=TriageBucket.C,
            amount_diff=ZERO,
            narration=f"Missing required premises proof: {premises_titles[req.premises_type]}.",
            ref="PREMISES_CONTRACT",
        )

    # 4. Utility bill & exact owner-name match + <= 60-day freshness
    if not req.has_owner_utility_or_tax_bill:
        util_status = "missing"
        _add_ex(
            exceptions,
            source="reg01_preflight",
            code="MISSING_PREMISES_PROOF",
            severity=SafeEndState.HARD_INTEGRITY_BLOCK,
            bucket=TriageBucket.C,
            amount_diff=ZERO,
            narration="Latest Electricity / Water Bill or Municipal Property Tax receipt matching the address is mandatory.",
            ref="UTILITY_BILL",
        )
    elif not req.owner_name_matches_utility_bill:
        util_status = "fix_required"
        _add_ex(
            exceptions,
            source="reg01_preflight",
            code="OWNER_NAME_MISMATCH_REG03_RISK",
            severity=SafeEndState.HARD_INTEGRITY_BLOCK,
            bucket=TriageBucket.C,
            amount_diff=ZERO,
            narration=(
                "Landlord/Owner name on the Rent Agreement/NOC does NOT match the Electricity/Property Tax Bill — "
                "this triggers automatic REG-03 rejection unless an ownership transfer chain or sub-lease NOC is attached."
            ),
            ref="UTILITY_BILL",
        )
    elif req.utility_bill_age_days > 60:
        util_status = "fix_required"
        _add_ex(
            exceptions,
            source="reg01_preflight",
            code="STALE_UTILITY_BILL_REG03_RISK",
            severity=SafeEndState.NEEDS_REVIEW,
            bucket=TriageBucket.C,
            amount_diff=ZERO,
            narration=(
                f"Utility bill is {req.utility_bill_age_days} days old (> 60 days). Upload a recent bill (< 2 months) "
                "to prevent a REG-03 clarification notice."
            ),
            ref="UTILITY_BILL",
        )
    else:
        util_status = "ready"

    checklist.append(
        Reg01DocCheckItem(
            doc_code="UTILITY_BILL",
            title="Recent Electricity / Water Bill or Property Tax Receipt (<= 60 days, name matching owner)",
            required=True,
            status=util_status,
            cbic_rule_ref="CBIC Inst. 03/2025-GST Para 4(i)",
            plain_english_tip="Name on the bill must match the Lessor/Owner on the Rent Agreement or Consent Letter.",
        )
    )

    # 5. Co-working / Shared premises head-lease chain
    if req.premises_type == PremisesType.COWORKING_VIRTUAL:
        head_status = "ready" if req.has_head_lease_or_operator_noc else "fix_required"
        checklist.append(
            Reg01DocCheckItem(
                doc_code="HEAD_LEASE_CHAIN",
                title="Co-Working Operator's Head-Lease / Building Ownership + Sub-Letting Permission",
                required=True,
                status=head_status,
                cbic_rule_ref="CBIC Inst. 03/2025-GST Shared Space Rule",
                plain_english_tip="Required when the building owner and co-working company are different entities.",
            )
        )
        if not req.has_head_lease_or_operator_noc:
            _add_ex(
                exceptions,
                source="reg01_preflight",
                code="COWORKING_HEAD_LEASE_MISSING",
                severity=SafeEndState.NEEDS_REVIEW,
                bucket=TriageBucket.C,
                amount_diff=ZERO,
                narration=(
                    "Attach the co-working operator's head-lease or sub-letting NOC alongside your seat agreement "
                    "to clear CBIC 03/2025 shared-office scrutiny."
                ),
                ref="HEAD_LEASE_CHAIN",
            )
        _add_ex(
            exceptions,
            source="reg01_preflight",
            code="COWORKING_PHYSICAL_VERIFICATION_RISK",
            severity=SafeEndState.NEEDS_REVIEW,
            bucket=TriageBucket.C,
            amount_diff=ZERO,
            narration=(
                "Virtual/co-working addresses are frequently flagged for Rule 8(4A) physical verification — "
                "display your brand signboard + GST certificate space and ensure desk staff can confirm occupancy."
            ),
            ref="PREMISES_TYPE",
        )

    # 6. Aadhaar OTP link & Rule 8(4A) risk
    aadhaar_status = "ready" if req.aadhaar_mobile_linked else "fix_required"
    checklist.append(
        Reg01DocCheckItem(
            doc_code="AADHAAR_OTP_AUTH",
            title="Aadhaar Linked to Live Mobile (For E-KYC OTP Within 15 Days of TRN)",
            required=True,
            status=aadhaar_status,
            cbic_rule_ref="CGST Rule 8(4A) / CBIC 03/2025",
            plain_english_tip="If Aadhaar OTP fails or isn't linked, officers mandate physical GST Suvidha Kendra (GSK) biometrics + site inspection (up to 30 days).",
        )
    )
    if not req.aadhaar_mobile_linked:
        _add_ex(
            exceptions,
            source="reg01_preflight",
            code="RULE_8_4A_GSK_BIOMETRIC_REQUIRED",
            severity=SafeEndState.NEEDS_REVIEW,
            bucket=TriageBucket.C,
            amount_diff=ZERO,
            narration=(
                "Aadhaar mobile OTP is not linked — you will be routed for in-person GSK biometric authentication "
                "and mandatory 30-day physical verification under Rule 8(4A)."
            ),
            ref="AADHAAR_OTP_AUTH",
        )

    # 7. Rule 26(1) DSC readiness vs EVC OTP
    requires_dsc = req.entity_type in {
        EntityType.PRIVATE_LIMITED,
        EntityType.OPC,
        EntityType.LLP,
    }
    if requires_dsc:
        dsc_status = "ready" if req.has_director_class3_dsc else "fix_required"
        filing_auth_mode = (
            "Director / Designated Partner Class 3 DSC Mandatory (CGST Rule 26(1) — No OTP/EVC)"
        )
        if not req.has_director_class3_dsc:
            _add_ex(
                exceptions,
                source="reg01_preflight",
                code="RULE_26_1_CLASS3_DSC_REQUIRED",
                severity=SafeEndState.NEEDS_REVIEW,
                bucket=TriageBucket.C,
                amount_diff=ZERO,
                narration=(
                    f"{req.entity_type.value} entities CANNOT file REG-01 or monthly GSTR-1/3B via Aadhaar OTP/EVC. "
                    "Director/Designated Partner needs their own Class 3 DSC USB/Cloud token."
                ),
                ref="RULE_26_1_DSC",
            )
    else:
        dsc_status = "ready"
        filing_auth_mode = "Aadhaar EVC / Mobile OTP Allowed (CGST Rule 26(1))"

    checklist.append(
        Reg01DocCheckItem(
            doc_code="RULE_26_1_DSC",
            title="Signing Token: Director Class 3 DSC (Pvt Ltd/LLP) or Mobile EVC (Prop/Partnership)",
            required=requires_dsc,
            status=dsc_status,
            cbic_rule_ref="CGST Rule 26(1)",
            plain_english_tip=filing_auth_mode,
        )
    )

    # 8. Bank account Rule 10A advisory
    checklist.append(
        Reg01DocCheckItem(
            doc_code="BANK_PROOF_RULE10A",
            title="Current Account Cancelled Cheque / Bank Statement (Rule 10A)",
            required=False,
            status="ready" if req.has_bank_proof_ready else "fix_required",
            cbic_rule_ref="CGST Rule 10A (Within 30 Days Post-GSTIN)",
            plain_english_tip="Submit bank details within 30 days of GSTIN grant (or before GSTR-1 filing, whichever is earlier) or GSTIN auto-suspends.",
        )
    )
    if not req.has_bank_proof_ready:
        warnings.append(
            "Open a current account promptly after GSTIN grant: CGST Rule 10A suspends GSTIN if bank details aren't updated within 30 days or before first GSTR-1."
        )

    # Risk & timeline evaluation
    if not req.aadhaar_mobile_linked or req.premises_type == PremisesType.COWORKING_VIRTUAL:
        risk = "high"
        timeline = "Up to 30 days (Rule 8(4A) physical premises inspection / GSK biometric)"
    elif req.premises_type in {PremisesType.RENTED, PremisesType.CONSENT_FAMILY} and util_status != "ready":
        risk = "medium"
        timeline = "15–30 days (likely REG-03 clarification notice unless utility proof fixed)"
    else:
        risk = "low"
        timeline = "7 working days (assuming clean Aadhaar OTP & matching CBIC 03/2025 document set)"

    required_items = [c for c in checklist if c.required]
    ready_count = sum(1 for c in required_items if c.status == "ready")
    readiness_pct = (ready_count * 100) // len(required_items) if required_items else 100

    has_block = any(e.severity == SafeEndState.HARD_INTEGRITY_BLOCK for e in exceptions)
    has_review = any(e.severity == SafeEndState.NEEDS_REVIEW for e in exceptions)
    safe_state = (
        SafeEndState.HARD_INTEGRITY_BLOCK
        if has_block
        else SafeEndState.NEEDS_REVIEW
        if has_review
        else SafeEndState.AUTO_VERIFIED
    )

    portal_note = (
        "GSTN Portal Compliance: Lemon prepares and verifies your CBIC 03/2025 document bundle before submission. "
        "Lemon only checks GSTIN/PAN format and Mod-36 checksum — verify active GSTIN status on gst.gov.in. "
        "You personally enter CAPTCHAs, mobile/email OTPs, and Aadhaar authentication on gst.gov.in (no portal automation)."
    )

    summary = (
        f"REG-01 Readiness: {readiness_pct}% ({norm_state}) | Physical Verification Risk: {risk.upper()} | "
        f"Expected Timeline: {timeline}. "
        + ("Clear the missing/mismatched items below before generating your TRN on gst.gov.in." if safe_state != SafeEndState.AUTO_VERIFIED else "All required CBIC 03/2025 documents look clean — ready to file on gst.gov.in!")
    )

    return Reg01PreFlightResult(
        safe_end_state=safe_state,
        readiness_score_pct=readiness_pct,
        gst_registration_mandatory=gst_mandatory,
        mandatory_reasons=tuple(mandatory_reasons),
        expected_approval_timeline=timeline,
        physical_verification_risk=risk,
        filing_auth_mode=filing_auth_mode,
        checklist=tuple(checklist),
        warnings=tuple(warnings),
        exceptions=tuple(exceptions),
        portal_compliance_note=portal_note,
        plain_english_summary=summary,
    )


def _simulate_one_sku(
    sku_in: LaunchPricingSKUInput,
    seller_code: str,
    buyer_code: str,
    exceptions: list[ReconciliationException],
) -> LaunchPricingSKUResult:
    sku_id = sku_in.sku.strip() or "SKU"
    name = sku_in.product_name.strip() or sku_id
    mrp = sku_in.mrp_inclusive
    pct = sku_in.discount_pct
    flat = sku_in.discount_flat_inr

    if (
        not _is_safe_decimal(mrp, MAX_SAFE_MONEY)
        or not _is_safe_decimal(pct, Decimal("100.00"))
        or not _is_safe_decimal(flat, MAX_SAFE_MONEY)
        or _q(mrp) <= ZERO
        or pct < ZERO
        or flat < ZERO
    ):
        _add_ex(
            exceptions,
            source="launch_pricing",
            code="INVALID_LAUNCH_SKU_PRICING",
            severity=SafeEndState.HARD_INTEGRITY_BLOCK,
            bucket=TriageBucket.A,
            amount_diff=ZERO,
            narration=f"SKU '{sku_id}' has invalid zero/negative MRP or discount.",
            ref=sku_id,
        )
        return LaunchPricingSKUResult(
            sku=sku_id,
            product_name=name,
            safe_end_state=SafeEndState.HARD_INTEGRITY_BLOCK,
            mrp_inclusive=_q(mrp) if _is_safe_decimal(mrp, MAX_SAFE_MONEY) else ZERO,
            monthly_units=sku_in.monthly_units,
            plain_english_advice="Blocked: MRP must be greater than Rs 0 and discounts cannot be negative.",
        )

    discount_applied = _q(_q(mrp * pct / HUNDRED) + _q(flat))
    if discount_applied >= mrp:
        _add_ex(
            exceptions,
            source="launch_pricing",
            code="DISCOUNT_EXCEEDS_MRP",
            severity=SafeEndState.HARD_INTEGRITY_BLOCK,
            bucket=TriageBucket.C,
            amount_diff=discount_applied,
            narration=f"SKU '{sku_id}': total discount (Rs {discount_applied}) meets or exceeds MRP (Rs {mrp}).",
            ref=sku_id,
        )
        return LaunchPricingSKUResult(
            sku=sku_id,
            product_name=name,
            safe_end_state=SafeEndState.HARD_INTEGRITY_BLOCK,
            mrp_inclusive=_q(mrp),
            discount_applied=discount_applied,
            monthly_units=sku_in.monthly_units,
            plain_english_advice="Blocked: discount cannot be 100% or higher than MRP.",
        )

    gst_res = compute_apparel_gst(
        mrp=mrp,
        discount=discount_applied,
        seller_state=seller_code,
        buyer_state=buyer_code,
    )
    in_dead_zone = bool(gst_res.metadata.get("dead_zone"))
    coupon_cliff = gst_res.over_tax_risk > ZERO
    rate_pct = int((gst_res.gst_rate * HUNDRED).quantize(Decimal("1")))
    monthly_leak = _q(gst_res.over_tax_risk * Decimal(sku_in.monthly_units))

    rec_mrp: Decimal | None = None
    if gst_res.safe_end_state == SafeEndState.HARD_INTEGRITY_BLOCK:
        _add_ex(
            exceptions,
            source="launch_pricing",
            code="SKU_PRICING_HARD_BLOCK",
            severity=SafeEndState.HARD_INTEGRITY_BLOCK,
            bucket=TriageBucket.C,
            amount_diff=ZERO,
            narration=f"SKU '{sku_id}': {gst_res.warnings[0] if gst_res.warnings else 'Invalid GST calculation.'}",
            ref=sku_id,
        )
        advice = gst_res.warnings[0] if gst_res.warnings else "Blocked pricing input."
    elif coupon_cliff:
        rec_mrp = SAFE_APPAREL_MRP
        _add_ex(
            exceptions,
            source="launch_pricing",
            code="LAUNCH_COUPON_CLIFF_RISK",
            severity=SafeEndState.NEEDS_REVIEW,
            bucket=TriageBucket.C,
            amount_diff=monthly_leak,
            narration=(
                f"SKU '{sku_id}' ({name}): discounting Rs {mrp} to Rs {gst_res.paid_amount} triggers a GST 2.0 "
                f"Coupon Cliff — Shopify may over-collect Rs {gst_res.over_tax_risk}/unit (Sec 76 cash leak Rs {monthly_leak}/mo)!"
            ),
            ref=sku_id,
        )
        advice = (
            f"Coupon Cliff Trap! Customer paid Rs {gst_res.paid_amount} (legal GST is 5% = Rs {gst_res.total_tax}), "
            f"yet 18%-tagged MRP leaks Rs {gst_res.over_tax_risk}/unit (Rs {monthly_leak}/mo). Price MRP at Rs 2,625.00 or fix checkout tax."
        )
    elif in_dead_zone:
        rec_mrp = SAFE_APPAREL_MRP
        _add_ex(
            exceptions,
            source="launch_pricing",
            code="LAUNCH_MRP_DEAD_ZONE",
            severity=SafeEndState.NEEDS_REVIEW,
            bucket=TriageBucket.C,
            amount_diff=ZERO,
            narration=(
                f"SKU '{sku_id}' ({name}): MRP Rs {mrp} sits inside the GST 2.0 Dead Zone (Rs 2,625.01 - Rs 2,950.00). "
                "Drop MRP to Rs 2,625.00 (5% slab) so customers save tax cleanly."
            ),
            ref=sku_id,
        )
        advice = (
            f"MRP Dead Zone (Rs 2,625.01–Rs 2,950.00)! Dropping MRP from Rs {mrp} to Rs 2,625.00 cuts GST from 18% to 5% and protects your margin."
        )
    else:
        advice = f"Clean {rate_pct}% GST (Taxable Rs {gst_res.taxable_value} + GST Rs {gst_res.total_tax}). Zero Coupon Cliff risk."

    return LaunchPricingSKUResult(
        sku=sku_id,
        product_name=name,
        safe_end_state=gst_res.safe_end_state,
        mrp_inclusive=_q(mrp),
        discount_applied=discount_applied,
        paid_price=gst_res.paid_amount,
        taxable_value=gst_res.taxable_value,
        legal_gst_rate_pct=rate_pct,
        legal_gst_amount=gst_res.total_tax,
        in_mrp_dead_zone=in_dead_zone,
        coupon_cliff_triggered=coupon_cliff,
        over_tax_risk_per_unit=gst_res.over_tax_risk,
        monthly_units=sku_in.monthly_units,
        monthly_over_tax_leak=monthly_leak,
        recommended_safe_mrp=rec_mrp,
        plain_english_advice=advice,
    )


def simulate_launch_pricing(req: LaunchPricingSimRequest) -> LaunchPricingSimResult:
    """Batch-simulate launch MRPs & promo discounts against GST 2.0 Coupon Cliff & MRP Dead Zone."""
    seller_code = normalize_state_code(req.seller_state)
    buyer_code = normalize_state_code(req.buyer_state)
    exceptions: list[ReconciliationException] = []

    if seller_code not in VALID_STATE_CODES or buyer_code not in VALID_STATE_CODES:
        _add_ex(
            exceptions,
            source="launch_pricing",
            code="INVALID_STATE_CODE",
            severity=SafeEndState.HARD_INTEGRITY_BLOCK,
            bucket=TriageBucket.A,
            amount_diff=ZERO,
            narration=f"Invalid seller ('{req.seller_state}') or buyer ('{req.buyer_state}') state code.",
            ref="state",
        )
        return LaunchPricingSimResult(
            safe_end_state=SafeEndState.HARD_INTEGRITY_BLOCK,
            total_skus=len(req.skus),
            exceptions=tuple(exceptions),
            plain_english_summary=f"Blocked: {exceptions[0].narration}",
        )

    sku_results = tuple(
        _simulate_one_sku(sku, seller_code, buyer_code, exceptions)
        for sku in req.skus
    )
    clean_cnt = sum(1 for r in sku_results if r.safe_end_state == SafeEndState.AUTO_VERIFIED)
    flagged_cnt = sum(1 for r in sku_results if r.safe_end_state == SafeEndState.NEEDS_REVIEW)
    blocked_cnt = sum(1 for r in sku_results if r.safe_end_state == SafeEndState.HARD_INTEGRITY_BLOCK)
    total_leak = _q(sum((r.monthly_over_tax_leak for r in sku_results), ZERO))

    if blocked_cnt > 0:
        overall = SafeEndState.HARD_INTEGRITY_BLOCK
    elif flagged_cnt > 0:
        overall = SafeEndState.NEEDS_REVIEW
    else:
        overall = SafeEndState.AUTO_VERIFIED

    warnings = tuple(
        r.plain_english_advice
        for r in sku_results
        if r.safe_end_state == SafeEndState.NEEDS_REVIEW
    )
    summary = (
        f"Checked {len(sku_results)} launch SKU(s): {clean_cnt} clean, {flagged_cnt} flagged "
        f"(Coupon Cliff / MRP Dead Zone), {blocked_cnt} blocked. "
        + (
            f"Estimated monthly Sec 76 over-tax leak: Rs {total_leak}/mo."
            if total_leak > ZERO
            else "Zero Coupon Cliff over-tax leaks detected!"
        )
    )

    return LaunchPricingSimResult(
        safe_end_state=overall,
        total_skus=len(sku_results),
        clean_skus_count=clean_cnt,
        flagged_skus_count=flagged_cnt,
        blocked_skus_count=blocked_cnt,
        total_monthly_over_tax_leak=total_leak,
        sku_results=sku_results,
        warnings=warnings,
        exceptions=tuple(exceptions),
        plain_english_summary=summary,
    )


def _extract_core_tokens(raw_name: str) -> tuple[list[str], str, str]:
    tokens = re.findall(r"[A-Z0-9]+", raw_name.upper())
    core_tokens = [t for t in tokens if t not in STRIP_SUFFIX_WORDS]
    if not core_tokens:
        core_tokens = tokens
    return tokens, "".join(core_tokens), "".join(tokens)


def _strip_inflection(token: str) -> str:
    if len(token) > 4 and token.endswith("ED"):
        return token[:-2]
    return token


def _phonetic_skeleton(text: str) -> str:
    """Compute a deterministic Indian-English phonetic skeleton for trademark pre-screening."""
    clean = re.sub(r"[^A-Z0-9]", "", text.upper())
    if not clean:
        return ""
    clean = _strip_inflection(clean)
    # Normalize common sound-alike digraphs and Indian Romanization patterns
    clean = (
        clean.replace("PH", "F")
        .replace("GH", "G")
        .replace("KH", "K")
        .replace("CK", "K")
        .replace("CH", "CH")
        .replace("CE", "SE")
        .replace("CI", "SI")
        .replace("CY", "SY")
        .replace("Q", "K")
        .replace("Z", "S")
        .replace("W", "V")
        .replace("X", "KS")
        .replace("EE", "I")
        .replace("OO", "U")
        .replace("AA", "A")
    )
    # Remaining 'C' (not in 'CH') maps to 'K'
    clean = re.sub(r"C(?!H)", "K", clean)
    # Collapse consecutive duplicate characters (e.g., ZARRA -> SARA -> SAR)
    deduped: list[str] = []
    for ch in clean:
        if not deduped or deduped[-1] != ch:
            deduped.append(ch)
    # Keep first character plus consonants/digits
    if len(deduped) <= 1:
        return "".join(deduped)
    head = deduped[0]
    tail = [ch for ch in deduped[1:] if ch not in {"A", "E", "I", "O", "U", "Y"}]
    return head + "".join(tail)


def _levenshtein(a: str, b: str) -> int:
    if a == b:
        return 0
    if not a:
        return len(b)
    if not b:
        return len(a)
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, start=1):
        curr = [i]
        for j, cb in enumerate(b, start=1):
            cost = 0 if ca == cb else 1
            curr.append(min(curr[-1] + 1, prev[j] + 1, prev[j - 1] + cost))
        prev = curr
    return prev[-1]


def _similarity_pct(a: str, b: str) -> int:
    if not a or not b:
        return 0
    max_len = max(len(a), len(b))
    dist = _levenshtein(a, b)
    return ((max_len - dist) * 100) // max_len


def check_trademark_precheck(req: TrademarkPreCheckRequest) -> TrademarkPreCheckResult:
    """Map D2C Nice Classes, compute exact TM-A govt fees & pre-screen Section 9/11 conflicts."""
    tm_data = load_trademark_dataset()
    classes_db: dict[str, dict[str, Any]] = tm_data.get("classes", {})
    cat_map: dict[str, list[int]] = tm_data.get("category_to_classes", {})
    well_known: list[dict[str, Any]] = tm_data.get("well_known_d2c_marks", [])

    exceptions: list[ReconciliationException] = []
    warnings: list[str] = []

    norm_brand = " ".join(req.brand_name.split())
    if not norm_brand or not re.search(r"[A-Za-z0-9]", norm_brand):
        _add_ex(
            exceptions,
            source="trademark_precheck",
            code="BLANK_BRAND_NAME",
            severity=SafeEndState.HARD_INTEGRITY_BLOCK,
            bucket=TriageBucket.A,
            amount_diff=ZERO,
            narration="Enter a valid brand name containing letters or digits.",
            ref="brand_name",
        )

    clean_cats = [c.strip().lower() for c in req.category_keys if c.strip()]
    if not clean_cats or any(c not in cat_map for c in clean_cats):
        _add_ex(
            exceptions,
            source="trademark_precheck",
            code="UNKNOWN_TRADEMARK_CATEGORY",
            severity=SafeEndState.HARD_INTEGRITY_BLOCK,
            bucket=TriageBucket.A,
            amount_diff=ZERO,
            narration="Select at least one valid D2C product category for Nice Classification.",
            ref="category_keys",
        )

    if exceptions:
        return TrademarkPreCheckResult(
            safe_end_state=SafeEndState.HARD_INTEGRITY_BLOCK,
            normalized_brand_name=norm_brand,
            phonetic_code="",
            exceptions=tuple(exceptions),
            plain_english_summary=f"Blocked: {exceptions[0].narration}",
        )

    seen_classes: list[int] = []
    suggestions: list[TrademarkClassSuggestion] = []
    for cat in clean_cats:
        for cls_num in cat_map[cat]:
            if cls_num not in seen_classes:
                seen_classes.append(cls_num)
                c_meta = classes_db.get(str(cls_num), {})
                suggestions.append(
                    TrademarkClassSuggestion(
                        class_number=cls_num,
                        title=str(c_meta.get("title", f"Class {cls_num}")),
                        role="Primary Product Class",
                        reason=f"Covers your '{cat.replace('_', ' ')}' D2C product line.",
                    )
                )

    if req.include_class_35_retail and 35 not in seen_classes:
        seen_classes.append(35)
        c35 = classes_db.get("35", {})
        suggestions.append(
            TrademarkClassSuggestion(
                class_number=35,
                title=str(c35.get("title", "Online Retail & E-Commerce Services")),
                role="Recommended Online Retail Class",
                reason="Protects your Shopify storefront name, packaging retail, and digital brand ads.",
            )
        )

    total_classes = len(suggestions)
    is_individual = req.entity_type == EntityType.PROPRIETORSHIP
    if is_individual or req.has_udyam_or_dpiit:
        fee_per_class = Decimal("4500.00")
        potential_savings = ZERO
        if is_individual and not req.has_udyam_or_dpiit:
            warnings.append(
                "Sole Proprietors/Individuals already get the Rs 4,500/class TM-A govt fee directly (Udyam is not required for this discount)."
            )
    else:
        fee_per_class = Decimal("9000.00")
        potential_savings = _q(Decimal("4500.00") * Decimal(total_classes))
        warnings.append(
            f"Without Udyam/DPIIT, {req.entity_type.value} companies pay Rs 9,000/class. Get free Udyam first to save Rs {potential_savings}!"
        )

    total_fee = _q(fee_per_class * Decimal(total_classes))

    all_tokens, core_brand, full_brand = _extract_core_tokens(norm_brand)
    phonetic_code = _phonetic_skeleton(core_brand or norm_brand)
    phonetic_full = _phonetic_skeleton(full_brand or norm_brand)

    # Section 9 Trade Marks Act generic/descriptive check
    sec9_risk = False
    if len(re.sub(r"[^A-Za-z]", "", norm_brand)) < 3:
        sec9_risk = True
        _add_ex(
            exceptions,
            source="trademark_precheck",
            code="TM_SECTION_9_DESCRIPTIVE_RISK",
            severity=SafeEndState.NEEDS_REVIEW,
            bucket=TriageBucket.C,
            amount_diff=ZERO,
            narration=(
                f"'{norm_brand}' has fewer than 3 letters — very short letter marks face strict Section 9 "
                "objections unless you prove prior distinctiveness."
            ),
            ref=norm_brand,
        )
    elif all_tokens and all(tok in GENERIC_D2C_WORDS for tok in all_tokens):
        sec9_risk = True
        _add_ex(
            exceptions,
            source="trademark_precheck",
            code="TM_SECTION_9_DESCRIPTIVE_RISK",
            severity=SafeEndState.NEEDS_REVIEW,
            bucket=TriageBucket.C,
            amount_diff=ZERO,
            narration=(
                f"Section 9 Descriptive Risk: every word in '{norm_brand}' describes the product, origin, or store type. "
                "Add a coined/distinctive word (like 'KoraVibe' instead of 'Pure Cotton India') to avoid IP India Section 9 refusal."
            ),
            ref=norm_brand,
        )

    # Section 11 phonetic & fuzzy conflict check against known D2C marks + custom competitor marks
    selected_set = set(seen_classes)
    candidates: list[tuple[str, list[int]]] = [
        (str(item["mark"]), [int(c) for c in item.get("classes", [])])
        for item in well_known
    ]
    for comp in req.competitor_marks:
        clean_comp = " ".join(comp.split())
        if clean_comp:
            candidates.append((clean_comp, list(seen_classes)))

    hits: list[TrademarkConflictHit] = []
    seen_hit_names: set[str] = set()
    primary_class = seen_classes[0]

    for cand_mark, cand_classes in candidates:
        overlap = sorted(selected_set.intersection(cand_classes))
        if not overlap:
            continue
        _, cand_core, cand_full = _extract_core_tokens(cand_mark)
        if not cand_core:
            continue
        cand_phonetic = _phonetic_skeleton(cand_core)
        cand_phonetic_full = _phonetic_skeleton(cand_full)

        raw_sim = max(
            _similarity_pct(core_brand, cand_core),
            _similarity_pct(full_brand, cand_full),
        )
        phon_sim = max(
            _similarity_pct(phonetic_code, cand_phonetic),
            _similarity_pct(phonetic_full, cand_phonetic_full),
        )
        exact_phonetic = (
            bool(phonetic_code and phonetic_code == cand_phonetic and len(phonetic_code) >= 2)
            or bool(phonetic_full and phonetic_full == cand_phonetic_full and len(phonetic_full) >= 3)
        )
        substr_overlap = (
            (min(len(core_brand), len(cand_core)) >= 4 and (core_brand in cand_core or cand_core in core_brand))
            or (min(len(full_brand), len(cand_full)) >= 5 and (full_brand in cand_full or cand_full in full_brand))
        )

        effective_sim = max(raw_sim, phon_sim)
        if exact_phonetic:
            effective_sim = max(effective_sim, 92 if raw_sim >= 60 else 86)
        elif substr_overlap:
            effective_sim = max(effective_sim, 82)

        if effective_sim >= 80:
            risk_level = "high"
        elif effective_sim >= 68:
            risk_level = "medium"
        else:
            continue

        key_upper = cand_mark.upper()
        if key_upper in seen_hit_names:
            continue
        seen_hit_names.add(key_upper)

        if exact_phonetic:
            reason = f"Phonetically identical skeleton ('{phonetic_code}' == '{cand_phonetic}')"
        elif substr_overlap:
            reason = f"Core name overlaps directly with '{cand_mark}'"
        else:
            reason = f"Close spelling/sound similarity ({effective_sim}%)"

        hits.append(
            TrademarkConflictHit(
                existing_mark=cand_mark,
                nice_class=overlap[0] if overlap else primary_class,
                similarity_pct=effective_sim,
                match_reason=reason,
                risk_level=risk_level,
            )
        )

    hits.sort(key=lambda h: h.similarity_pct, reverse=True)
    if hits:
        _add_ex(
            exceptions,
            source="trademark_precheck",
            code="TM_PHONETIC_CONFLICT_RISK",
            severity=SafeEndState.NEEDS_REVIEW,
            bucket=TriageBucket.C,
            amount_diff=ZERO,
            narration=(
                f"Section 11 Conflict Warning: '{norm_brand}' sounds or reads close to existing mark "
                f"'{hits[0].existing_mark}' ({hits[0].similarity_pct}% match in Class {hits[0].nice_class}). "
                "Verify full pending/registered database on IP India before paying non-refundable fees."
            ),
            ref=hits[0].existing_mark,
        )

    safe_state = (
        SafeEndState.NEEDS_REVIEW
        if any(e.severity == SafeEndState.NEEDS_REVIEW for e in exceptions)
        else SafeEndState.AUTO_VERIFIED
    )
    disclaimer = (
        "Pre-screen uses Indian Nice Classification rules and curated well-known marks. Always run the live public "
        "search at tmrsearch.ipindia.gov.in (and file Form TM-A via a Registered Trademark Agent's Class 3 DSC) before launch."
    )
    summary = (
        f"Suggested {total_classes} Nice Class(es) ({', '.join(f'Class {c}' for c in seen_classes)}) | "
        f"Govt Fee: Rs {fee_per_class}/class = Rs {total_fee} total"
        + (f" (save Rs {potential_savings} via free Udyam!). " if potential_savings > ZERO else ". ")
        + (
            f"HOLD — found {len(hits)} sound/spelling risk(s) and/or Section 9 generic risk."
            if safe_state == SafeEndState.NEEDS_REVIEW
            else "Looks clean on Section 9 & well-known D2C phonetic pre-check — ready for final IP India public search!"
        )
    )

    return TrademarkPreCheckResult(
        safe_end_state=safe_state,
        normalized_brand_name=norm_brand,
        phonetic_code=phonetic_code,
        suggested_classes=tuple(suggestions),
        total_classes=total_classes,
        govt_fee_per_class_inr=fee_per_class,
        total_govt_fee_inr=total_fee,
        potential_udyam_savings_inr=potential_savings,
        section_9_generic_risk=sec9_risk,
        conflicts=tuple(hits),
        warnings=tuple(warnings),
        exceptions=tuple(exceptions),
        official_search_url="https://tmrsearch.ipindia.gov.in/tmrpublicsearch/",
        legal_disclaimer=disclaimer,
        plain_english_summary=summary,
    )
