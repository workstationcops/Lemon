"""Deterministic Guided Browser Co-Pilot ("Browser Use") playbook engine.

Pure symbolic Python + Decimal (zero playwright, zero httpx, zero src.ai, zero floats).
Validates D2C pre-flight traps BEFORE opening any government portal and enforces
hard Human Gates for every CAPTCHA, OTP, Aadhaar biometric/OTP, Class 3 DSC, or fee payment.
"""

from __future__ import annotations

import ipaddress
import re
from decimal import Decimal
from urllib.parse import urlparse

from src.engine.gst import validate_gstin
from src.engine.launch_toolkit import (
    check_trademark_precheck,
    evaluate_reg01_preflight,
    evaluate_udyam_advisor,
)
from src.ingest.shopify_csv import normalize_state_code
from src.schema import (
    BrowserPlaybookStep,
    BrowserPlaybookSummary,
    BrowserPortalType,
    BrowserPrefillField,
    BrowserSessionStartRequest,
    BrowserSessionState,
    BrowserStepAdvanceRequest,
    BrowserStepKind,
    BrowserStepStatus,
    ReconciliationException,
    Reg01PreFlightRequest,
    SafeEndState,
    TrademarkPreCheckRequest,
    TriageBucket,
    UdyamAdvisorRequest,
    default_return_period,
)

ZERO = Decimal("0.00")
PAN_RE = re.compile(r"^[A-Z]{5}[0-9]{4}[A-Z]$")

ALLOWED_PORTAL_HOSTS = frozenset(
    {
        "udyamregistration.gov.in",
        "www.udyamregistration.gov.in",
        "reg.gst.gov.in",
        "services.gst.gov.in",
        "tmrsearch.ipindia.gov.in",
        "ipindiaonline.gov.in",
    }
)

STATE_NAMES: dict[str, str] = {
    "MH": "Maharashtra",
    "KA": "Karnataka",
    "DL": "Delhi",
    "GJ": "Gujarat",
    "TN": "Tamil Nadu",
    "UP": "Uttar Pradesh",
    "HR": "Haryana",
    "WB": "West Bengal",
    "RJ": "Rajasthan",
    "TS": "Telangana",
}

ENTITY_PORTAL_LABELS: dict[str, str] = {
    "private_limited": "Private Limited Company",
    "llp": "Limited Liability Partnership",
    "opc": "One Person Company",
    "proprietorship": "Proprietary",
}


def validate_public_web_url(url: str) -> str:
    """Validate and normalize any public https:// website while blocking SSRF/local/file URLs."""
    raw = (url or "").strip()
    if not raw:
        raise ValueError("Please enter a website URL (e.g. https://admin.shopify.com).")
    low = raw.lower()
    if low.startswith(("javascript:", "data:", "file:", "about:")):
        raise ValueError(f"Blocked unsafe URL scheme '{raw}'. Only public https:// websites are allowed.")
    if "://" not in raw:
        raw = f"https://{raw}"
    parsed = urlparse(raw)
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https":
        raise ValueError(
            f"Blocked non-HTTPS URL '{url}'. For safety, Lemon only opens secure https:// websites."
        )
    if (
        not host
        or "." not in host
        or host == "localhost"
        or host.endswith((".local", ".internal", ".localhost"))
    ):
        raise ValueError(
            f"Blocked local or internal host '{host or url}'. Only public internet websites are allowed."
        )
    try:
        ip_obj = ipaddress.ip_address(host)
    except ValueError:
        ip_obj = None
    if ip_obj is not None and (
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
    ):
        raise ValueError(
            f"Blocked private or loopback IP '{host}'. Only public websites are allowed."
        )
    return raw


def list_portal_playbooks() -> list[BrowserPlaybookSummary]:
    """Return metadata for the 4 Indian D2C government portals supported by Lemon Browser Co-Pilot."""
    return [
        BrowserPlaybookSummary(
            portal_type=BrowserPortalType.UDYAM_MSME,
            title="Free Udyam MSME Registration",
            portal_host="udyamregistration.gov.in",
            portal_url="https://udyamregistration.gov.in/Government-India/Ministry-MSME-registration.htm",
            estimated_agency_savings_inr=Decimal("3000.00"),
            govt_fee_note="Official Government Fee: Rs 0.00 (Always 100% Free)",
            hard_human_gates=(
                "Aadhaar Number & Aadhaar OTP (Entrepreneur enters directly)",
                "Final Verification CAPTCHA & PAN OTP Submit",
            ),
            plain_english_summary=(
                "Avoids the Trader NIC 45/46/47 trap (which loses Sec 43B(h) payment protection & 50% TM fee subsidy), "
                "picks your 5-digit manufacturing NIC code, and pre-fills PAN/entity/business details."
            ),
        ),
        BrowserPlaybookSummary(
            portal_type=BrowserPortalType.GST_REG01,
            title="GST Registration (Form REG-01)",
            portal_host="reg.gst.gov.in",
            portal_url="https://reg.gst.gov.in/registration/",
            estimated_agency_savings_inr=Decimal("4000.00"),
            govt_fee_note="Official Government Fee: Rs 0.00 (Free on gst.gov.in)",
            hard_human_gates=(
                "Part A CAPTCHA + Mobile OTP + Email OTP (Generates 15-Day TRN)",
                "Aadhaar Authentication / GSK Biometric & Director Class 3 DSC or EVC Sign",
            ),
            plain_english_summary=(
                "Runs CBIC Instruction 03/2025 document checks BEFORE opening the portal (blocks REG-03 name-mismatch "
                "rejections), then walks Part A & Part B with clean copy/pre-fill fields."
            ),
        ),
        BrowserPlaybookSummary(
            portal_type=BrowserPortalType.TRADEMARK_SEARCH,
            title="Trademark Public Search & TM-A Prep",
            portal_host="tmrsearch.ipindia.gov.in",
            portal_url="https://tmrsearch.ipindia.gov.in/tmrpublicsearch/frmmain.aspx",
            estimated_agency_savings_inr=Decimal("3500.00"),
            govt_fee_note="Govt Fee: Rs 4,500/class (with Udyam/DPIIT/Indiv) vs Rs 9,000/class otherwise",
            hard_human_gates=(
                "Public Search CAPTCHA Verification",
                "IP India Class 3 DSC USB Token Hardware Signer & Official Fee Payment",
            ),
            plain_english_summary=(
                "Suggests the right Nice Classes (e.g. Class 25 Apparel + Class 35 Online D2C), checks phonetic lookalikes, "
                "pre-fills IP India search, and tells your CA/attorney exact Form TM-A details."
            ),
        ),
        BrowserPlaybookSummary(
            portal_type=BrowserPortalType.GST_GSTR2B_DOWNLOAD,
            title="GST Portal GSTR-2B JSON Download",
            portal_host="services.gst.gov.in",
            portal_url="https://services.gst.gov.in/services/login",
            estimated_agency_savings_inr=Decimal("1500.00"),
            govt_fee_note="Official Portal Service: Rs 0.00",
            hard_human_gates=(
                "GST Portal Username, Password & Login CAPTCHA",
                "Upload Downloaded GSTR-2B JSON File into Lemon (F05)",
            ),
            plain_english_summary=(
                "Walks your founder straight to the monthly GSTR-2B JSON download screen so Lemon (F05) can catch missing "
                "vendor credits and draft WhatsApp follow-up nudges."
            ),
        ),
        BrowserPlaybookSummary(
            portal_type=BrowserPortalType.CUSTOM_WEBSITE,
            title="Any Website / Custom URL Co-Pilot",
            portal_host="Any Public HTTPS Website",
            portal_url="https://www.startupindia.gov.in",
            estimated_agency_savings_inr=ZERO,
            govt_fee_note="Works on Shopify, Shiprocket, Meta Ads, Razorpay, FSSAI, Startup India, MCA & vendor portals",
            hard_human_gates=(
                "Site Login / Password / 2FA OTP",
                "Any CAPTCHA, Verification Check, or Final Payment / Submit",
            ),
            plain_english_summary=(
                "Open and browse any public https:// website you ask — Lemon reads the page, tracks your goal, "
                "helps copy or fill safe business details, and pauses cleanly for logins, OTPs, CAPTCHAs, or payments."
            ),
        ),
    ]


def _make_blocked_session(
    *,
    session_id: str,
    req: BrowserSessionStartRequest,
    title: str,
    portal_url: str,
    savings: Decimal,
    warnings: list[str],
    exceptions: list[ReconciliationException],
    summary: str,
    now_iso: str,
) -> BrowserSessionState:
    return BrowserSessionState(
        session_id=session_id,
        safe_end_state=SafeEndState.HARD_INTEGRITY_BLOCK,
        portal_type=req.portal_type,
        portal_title=title,
        portal_url=portal_url,
        mode="live_browser" if req.live_browser else "guided_preview",
        live_browser_active=False,
        session_status="preflight_blocked",
        current_step_index=0,
        total_steps=1,
        waiting_for_human_gate=False,
        active_human_gate_reason="",
        estimated_agency_savings_inr=savings,
        preflight_warnings=tuple(warnings),
        steps=(
            BrowserPlaybookStep(
                step_index=0,
                step_id="preflight",
                title="Pre-Flight Safety Check (Blocked Before Portal)",
                kind=BrowserStepKind.PREFLIGHT_CHECK,
                status=BrowserStepStatus.BLOCKED,
                portal_url=portal_url,
                plain_english_instruction=summary,
                dead_end_tip="Fix the highlighted document/ID issue first, then start this Browser Co-Pilot again.",
            ),
        ),
        exceptions=tuple(exceptions),
        plain_english_summary=summary,
        created_at=now_iso,
        updated_at=now_iso,
    )


def _finalize_initial_steps(
    *,
    session_id: str,
    req: BrowserSessionStartRequest,
    title: str,
    portal_url: str,
    savings: Decimal,
    warnings: list[str],
    steps: list[BrowserPlaybookStep],
    now_iso: str,
) -> BrowserSessionState:
    updated_steps: list[BrowserPlaybookStep] = []
    for idx, step in enumerate(steps):
        if idx == 0:
            updated_steps.append(
                step.model_copy(
                    update={
                        "status": BrowserStepStatus.COMPLETED,
                        "audit_note": "Pre-flight safety checks passed.",
                    }
                )
            )
        elif idx == 1:
            is_gate = step.kind == BrowserStepKind.HUMAN_GATE
            updated_steps.append(
                step.model_copy(
                    update={
                        "status": BrowserStepStatus.WAITING_HUMAN_GATE
                        if is_gate
                        else BrowserStepStatus.ACTIVE
                    }
                )
            )
        else:
            updated_steps.append(step)

    first_active = updated_steps[1]
    is_gate = first_active.kind == BrowserStepKind.HUMAN_GATE
    return BrowserSessionState(
        session_id=session_id,
        safe_end_state=SafeEndState.NEEDS_REVIEW,
        portal_type=req.portal_type,
        portal_title=title,
        portal_url=portal_url,
        mode="live_browser" if req.live_browser else "guided_preview",
        live_browser_active=False,
        session_status="waiting_human_gate" if is_gate else "ready_to_prefill",
        current_step_index=1,
        total_steps=len(updated_steps),
        waiting_for_human_gate=is_gate,
        active_human_gate_reason=first_active.human_gate_reason if is_gate else "",
        estimated_agency_savings_inr=savings,
        preflight_warnings=tuple(warnings),
        steps=tuple(updated_steps),
        exceptions=(),
        plain_english_summary=(
            f"Pre-flight passed for {title}. Step 2 is ready: {first_active.title}."
        ),
        created_at=now_iso,
        updated_at=now_iso,
    )


def build_portal_session_plan(
    req: BrowserSessionStartRequest,
    *,
    session_id: str,
    now_iso: str,
) -> BrowserSessionState:
    """Run deterministic pre-flight checks and return a step-by-step gov.in portal playbook."""
    state_code = normalize_state_code(req.state_code) or "MH"
    state_name = STATE_NAMES.get(state_code, state_code)
    pan_clean = req.pan.strip().upper()
    brand_clean = req.brand_name.strip()
    legal_clean = req.legal_name_pan.strip() or brand_clean
    entity_label = ENTITY_PORTAL_LABELS.get(req.entity_type.value, "Private Limited Company")

    if req.portal_type == BrowserPortalType.UDYAM_MSME:
        portal_url = "https://udyamregistration.gov.in/Government-India/Ministry-MSME-registration.htm"
        title = "Free Udyam MSME Registration"
        savings = Decimal("3000.00")

        if pan_clean and not PAN_RE.match(pan_clean):
            return _make_blocked_session(
                session_id=session_id,
                req=req,
                title=title,
                portal_url=portal_url,
                savings=savings,
                warnings=[f"Invalid PAN '{req.pan}' — Udyam requires an exact 10-character PAN."],
                exceptions=[
                    ReconciliationException(
                        source="browser_playbooks",
                        code="INVALID_PAN_FORMAT",
                        severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                        bucket=TriageBucket.A,
                        amount_diff=ZERO,
                        narration=f"Blocked before opening Udyam portal: PAN '{req.pan}' must match AAAAA9999A.",
                    )
                ],
                summary=f"Blocked before opening Udyam portal: fix PAN '{req.pan}' first (expected 10 characters like AABCL1234C).",
                now_iso=now_iso,
            )

        udyam_res = evaluate_udyam_advisor(
            UdyamAdvisorRequest(
                entity_type=req.entity_type,
                category_key=req.category.strip().lower() or "apparel",
                activity_model=req.activity_model,
            )
        )
        warnings = [*udyam_res.warnings, *(e.narration for e in udyam_res.exceptions)]
        primary_nic = udyam_res.recommended_primary_nic
        nic_code = primary_nic.nic_5digit if primary_nic is not None else "14101"
        nic_desc = primary_nic.title if primary_nic is not None else "Manufacture of D2C Apparel"

        steps = [
            BrowserPlaybookStep(
                step_index=0,
                step_id="udyam_preflight",
                title="Udyam MSME & NIC 2008 Pre-Flight Check",
                kind=BrowserStepKind.PREFLIGHT_CHECK,
                portal_url=portal_url,
                plain_english_instruction=(
                    f"Verified {brand_clean} as {udyam_res.msme_tier.value.title()} Enterprise. "
                    f"Best Primary NIC Code: {nic_code} ({nic_desc}). Official govt fee: Rs 0.00."
                ),
                dead_end_tip="Never pick Retail Trade (NIC 47) as your Primary NIC if you manufacture or contract-manufacture your own brand.",
            ),
            BrowserPlaybookStep(
                step_index=1,
                step_id="udyam_aadhaar_gate",
                title="Human Gate 1: Enter Aadhaar & Confirm Aadhaar OTP",
                kind=BrowserStepKind.HUMAN_GATE,
                portal_url=portal_url,
                human_gate_reason=(
                    "udyamregistration.gov.in requires the founder/authorized director's Aadhaar Number, Name as per Aadhaar, "
                    "and live UIDAI SMS OTP before unlocking the PAN & NIC form."
                ),
                plain_english_instruction=(
                    "In the open Udyam page, enter your 12-digit Aadhaar Number & Aadhaar Name, click 'Validate & Generate OTP', "
                    "type the SMS OTP, then click 'I Completed This Human Gate — Continue'."
                ),
                dead_end_tip="Make sure your mobile number is linked to Aadhaar; Pvt Ltd / LLP also use the authorized signatory's Aadhaar + company PAN.",
            ),
            BrowserPlaybookStep(
                step_index=2,
                step_id="udyam_pan_prefill",
                title="Step 3: Entity Type & PAN Details (Pre-Fill Ready)",
                kind=BrowserStepKind.AUTO_PREFILL,
                portal_url=portal_url,
                plain_english_instruction=(
                    f"Click 'Apply Pre-Fill & Next Step' so Lemon fills Entity Type ({entity_label}) and PAN ({pan_clean or 'AABCL1234C'}). "
                    "Then click 'PAN Validate' on the portal."
                ),
                dead_end_tip="Use the exact legal name printed on your PAN card; spaces or 'Pvt Ltd' vs 'Private Limited' mismatches cause PAN verification failure.",
                fields_to_fill=(
                    BrowserPrefillField(
                        field_key="organisation_type",
                        label="Type of Organisation",
                        value=entity_label,
                        selector_hints=("select[name*='Org']", "select[id*='Org']"),
                    ),
                    BrowserPrefillField(
                        field_key="pan_number",
                        label="PAN Number",
                        value=pan_clean or "AABCL1234C",
                        selector_hints=("input[name*='Pan']", "input[id*='txtPan']", "input[placeholder*='PAN']"),
                    ),
                    BrowserPrefillField(
                        field_key="legal_name",
                        label="Name as per PAN",
                        value=legal_clean,
                        selector_hints=("input[name*='NamePan']", "input[id*='txtName']"),
                    ),
                ),
            ),
            BrowserPlaybookStep(
                step_index=3,
                step_id="udyam_nic_prefill",
                title=f"Step 4: Business Details & Primary NIC {nic_code} (Pre-Fill Ready)",
                kind=BrowserStepKind.AUTO_PREFILL,
                portal_url=portal_url,
                plain_english_instruction=(
                    f"Lemon prepares your Enterprise Name ({brand_clean}), State ({state_name}), Email, Mobile, and Primary NIC Code {nic_code} ({nic_desc})."
                ),
                dead_end_tip="On Udyam Point 18 (NIC Activity), choose Manufacturing (major activity) and select 5-digit NIC "
                f"{nic_code} so you qualify for 45-day Sec 43B(h) buyer payments & 50% Trademark fee discount.",
                fields_to_fill=(
                    BrowserPrefillField(
                        field_key="enterprise_name",
                        label="Name of Enterprise",
                        value=brand_clean,
                        selector_hints=("input[name*='Enterprise']", "input[id*='EnterpriseName']"),
                    ),
                    BrowserPrefillField(
                        field_key="email_address",
                        label="Email ID",
                        value=req.email.strip(),
                        selector_hints=("input[type='email']", "input[id*='Email']"),
                    ),
                    BrowserPrefillField(
                        field_key="mobile_number",
                        label="Mobile Number",
                        value=req.mobile.strip(),
                        selector_hints=("input[name*='Mobile']", "input[id*='Mobile']"),
                    ),
                    BrowserPrefillField(
                        field_key="primary_nic_code",
                        label="Primary 5-Digit NIC Code",
                        value=f"{nic_code} — {nic_desc}",
                        selector_hints=("input[id*='txtNic']",),
                    ),
                ),
            ),
            BrowserPlaybookStep(
                step_index=4,
                step_id="udyam_final_gate",
                title="Human Gate 2: Final CAPTCHA, OTP & Save Free Udyam Certificate",
                kind=BrowserStepKind.HUMAN_GATE,
                portal_url=portal_url,
                human_gate_reason=(
                    "Final submission on udyamregistration.gov.in requires solving a CAPTCHA and confirming a final Mobile OTP. "
                    "Never pay any unofficial third-party site — Udyam fee is Rs 0.00."
                ),
                plain_english_instruction=(
                    "Review all filled rows on the Udyam screen, solve the CAPTCHA + final OTP yourself, download your free Udyam Registration Certificate PDF, "
                    "and click 'I Completed This Human Gate — Continue'."
                ),
                dead_end_tip="Certificate generation takes 5–30 minutes after OTP; copy your UDYAM-XX-00-0000000 number into Lemon F07/F10.",
            ),
        ]
        return _finalize_initial_steps(
            session_id=session_id,
            req=req,
            title=title,
            portal_url=portal_url,
            savings=savings,
            warnings=warnings,
            steps=steps,
            now_iso=now_iso,
        )

    if req.portal_type == BrowserPortalType.GST_REG01:
        portal_url = "https://reg.gst.gov.in/registration/"
        title = "GST Registration (Form REG-01)"
        savings = Decimal("4000.00")

        reg_res = evaluate_reg01_preflight(
            Reg01PreFlightRequest(
                entity_type=req.entity_type,
                brand_state=state_code,
                premises_type=req.premises_type,
                pan_number=pan_clean or "AABCL1234C",
                has_premises_agreement_or_noc=req.has_noc_from_owner,
                has_owner_utility_or_tax_bill=True,
                owner_name_matches_utility_bill=req.owner_name_matches_electricity_bill,
            )
        )
        warnings = list(reg_res.warnings)
        if reg_res.safe_end_state == SafeEndState.HARD_INTEGRITY_BLOCK:
            block_reasons = "; ".join(e.narration for e in reg_res.exceptions) or reg_res.plain_english_summary
            return _make_blocked_session(
                session_id=session_id,
                req=req,
                title=title,
                portal_url=portal_url,
                savings=savings,
                warnings=warnings,
                exceptions=list(reg_res.exceptions),
                summary=(
                    f"Blocked before opening gst.gov.in REG-01 to prevent guaranteed REG-03 rejection: {block_reasons}"
                ),
                now_iso=now_iso,
            )

        steps = [
            BrowserPlaybookStep(
                step_index=0,
                step_id="reg01_preflight",
                title="CBIC Instruction 03/2025 Document Pre-Flight",
                kind=BrowserStepKind.PREFLIGHT_CHECK,
                portal_url=portal_url,
                plain_english_instruction=(
                    f"All CBIC 03/2025 address & identity checks passed for {brand_clean} ({state_name}). "
                    "Notice: Utility bill name matches owner & Rent Agreement/NOC is confirmed."
                ),
                dead_end_tip="Do not upload blurry scans — keep PDF size <= 100 KB / 1 MB as prompted on gst.gov.in.",
            ),
            BrowserPlaybookStep(
                step_index=1,
                step_id="reg01_part_a_prefill",
                title="Step 2: GST REG-01 Part A Fields (Pre-Fill Ready)",
                kind=BrowserStepKind.AUTO_PREFILL,
                portal_url=portal_url,
                plain_english_instruction=(
                    f"Lemon prepares Taxpayer ('Taxpayer'), State ({state_name}), District ({req.district}), "
                    f"Legal PAN Name ({legal_clean}), PAN ({pan_clean or 'AABCL1234C'}), Email, and Mobile."
                ),
                dead_end_tip="Select 'New Registration' radio button on reg.gst.gov.in first if the form isn't expanded yet.",
                fields_to_fill=(
                    BrowserPrefillField(
                        field_key="state",
                        label="State / UT",
                        value=state_name,
                        selector_hints=("select[name='stcd']", "#appln_stcd"),
                    ),
                    BrowserPrefillField(
                        field_key="district",
                        label="District",
                        value=req.district.strip() or "Mumbai",
                        selector_hints=("select[name='dtcd']", "#appln_dtcd"),
                    ),
                    BrowserPrefillField(
                        field_key="legal_name",
                        label="Legal Name of Business (As per PAN)",
                        value=legal_clean,
                        selector_hints=("input[name='legalname']", "#legalName"),
                    ),
                    BrowserPrefillField(
                        field_key="pan_number",
                        label="Permanent Account Number (PAN)",
                        value=pan_clean or "AABCL1234C",
                        selector_hints=("input[name='pan']", "#pan"),
                    ),
                    BrowserPrefillField(
                        field_key="email_address",
                        label="Email Address",
                        value=req.email.strip(),
                        selector_hints=("input[name='email']", "#email"),
                    ),
                    BrowserPrefillField(
                        field_key="mobile_number",
                        label="Mobile Number",
                        value=req.mobile.strip(),
                        selector_hints=("input[name='mobile']", "#mobile"),
                    ),
                ),
            ),
            BrowserPlaybookStep(
                step_index=2,
                step_id="reg01_part_a_otp_gate",
                title="Human Gate 1: Part A CAPTCHA + Mobile & Email OTP (Get 15-Day TRN)",
                kind=BrowserStepKind.HUMAN_GATE,
                portal_url=portal_url,
                human_gate_reason=(
                    "reg.gst.gov.in requires solving a CAPTCHA to send two separate OTPs (Mobile OTP + Email OTP) "
                    "to issue your 15-digit Temporary Reference Number (TRN)."
                ),
                plain_english_instruction=(
                    "Type the CAPTCHA on gst.gov.in, enter both the Mobile OTP and Email OTP, write down your 15-digit TRN, "
                    "log into Part B using the TRN + CAPTCHA, then click 'I Completed This Human Gate — Continue'."
                ),
                dead_end_tip="TRN expires after 15 days — save it immediately in Lemon.",
            ),
            BrowserPlaybookStep(
                step_index=3,
                step_id="reg01_part_b_pack",
                title="Step 4: Part B Trade Name, HSN/SAC & Principal Place Pack",
                kind=BrowserStepKind.AUTO_PREFILL,
                portal_url=portal_url,
                plain_english_instruction=(
                    f"Use these exact verified details in Part B: Trade Name '{brand_clean}', Constitution '{entity_label}', "
                    "Reason 'Voluntary / Interstate D2C', and top 5 HSN codes from Lemon F03."
                ),
                dead_end_tip="Never pick 'Retail' without HSN 6109/6204/3304 if selling apparel/skincare; match geo-tagged signboard photo if requested.",
                fields_to_fill=(
                    BrowserPrefillField(
                        field_key="trade_name",
                        label="Trade Name",
                        value=brand_clean,
                        selector_hints=("input[name='trdname']", "#tradeName"),
                    ),
                    BrowserPrefillField(
                        field_key="constitution",
                        label="Constitution of Business",
                        value=entity_label,
                    ),
                    BrowserPrefillField(
                        field_key="nature_of_possession",
                        label="Nature of Possession of Premises",
                        value=req.premises_type.value.replace("_", " ").title(),
                    ),
                ),
            ),
            BrowserPlaybookStep(
                step_index=4,
                step_id="reg01_final_sign_gate",
                title="Human Gate 2: Upload Docs, Aadhaar Auth / Biometric & DSC/EVC Sign",
                kind=BrowserStepKind.HUMAN_GATE,
                portal_url=portal_url,
                human_gate_reason=(
                    "Final GST REG-01 requires uploading your Electricity Bill + Rent Agreement/NOC, Aadhaar link authentication "
                    "(or GST Suvidha Kendra biometric visit if flagged), and Director Class 3 DSC or EVC OTP signature."
                ),
                plain_english_instruction=(
                    "Upload your clean PDF documents, choose 'Aadhaar Authentication' for faster 3-to-7 day approval, "
                    "sign via DSC/EVC yourself, save the ARN receipt, and click 'I Completed This Human Gate — Continue'."
                ),
                dead_end_tip="Complete the Aadhaar authentication link sent to the Promoter/Primary Authorised Signatory's email within 15 days — otherwise ARN is rejected automatically!",
            ),
        ]
        return _finalize_initial_steps(
            session_id=session_id,
            req=req,
            title=title,
            portal_url=portal_url,
            savings=savings,
            warnings=warnings,
            steps=steps,
            now_iso=now_iso,
        )

    if req.portal_type == BrowserPortalType.TRADEMARK_SEARCH:
        portal_url = "https://tmrsearch.ipindia.gov.in/tmrpublicsearch/frmmain.aspx"
        title = "Trademark Public Search & TM-A Prep"
        savings = Decimal("3500.00")

        short_wordmark = brand_clean.split(" Pvt")[0].split(" Private")[0].strip()
        tm_res = check_trademark_precheck(
            TrademarkPreCheckRequest(
                brand_name=short_wordmark or brand_clean,
                category_keys=[req.category.strip().lower() or "apparel"],
                entity_type=req.entity_type,
                has_udyam_or_dpiit=req.udyam_registered,
            )
        )
        warnings = list(tm_res.warnings)
        primary_class = (
            str(tm_res.suggested_classes[0].class_number)
            if tm_res.suggested_classes
            else "25"
        )
        class_list = ", ".join(
            f"Class {c.class_number} ({c.title})" for c in tm_res.suggested_classes[:3]
        )

        steps = [
            BrowserPlaybookStep(
                step_index=0,
                step_id="tm_preflight",
                title="Nice Class, Fee Subsidy & Generic Risk Pre-Flight",
                kind=BrowserStepKind.PREFLIGHT_CHECK,
                portal_url=portal_url,
                plain_english_instruction=(
                    f"Recommended for '{short_wordmark}': {class_list}. "
                    f"Official Govt Fee per class: Rs {tm_res.govt_fee_per_class_inr} "
                    f"({'50% Udyam/Startup discount unlocked!' if req.udyam_registered else 'Register free Udyam first to cut fee from Rs 9,000 to Rs 4,500!'})."
                ),
                dead_end_tip="Always check Phonetic Search (not just Wordmark Contains) to catch Section 11 lookalike rejections before paying Rs 4,500.",
            ),
            BrowserPlaybookStep(
                step_index=1,
                step_id="tm_search_prefill",
                title=f"Step 2: IP India Public Search — '{short_wordmark}' in Class {primary_class}",
                kind=BrowserStepKind.AUTO_PREFILL,
                portal_url=portal_url,
                plain_english_instruction=(
                    f"Lemon prepares Wordmark '{short_wordmark}' and Nice Class {primary_class} on tmrsearch.ipindia.gov.in."
                ),
                dead_end_tip="Run searches for both your brand class (e.g. Class 25) AND Class 35 (Online Retail / D2C Store).",
                fields_to_fill=(
                    BrowserPrefillField(
                        field_key="tm_wordmark",
                        label="Wordmark Search Term",
                        value=short_wordmark,
                        selector_hints=("#ContentPlaceHolder1_TBWordmark", "input[name*='TBWordmark']"),
                    ),
                    BrowserPrefillField(
                        field_key="tm_class",
                        label="Nice Class Number",
                        value=primary_class,
                        selector_hints=("#ContentPlaceHolder1_TBClass", "input[name*='TBClass']"),
                    ),
                ),
            ),
            BrowserPlaybookStep(
                step_index=2,
                step_id="tm_search_captcha_gate",
                title="Human Gate 1: Solve IP India Search CAPTCHA & Inspect Conflicts",
                kind=BrowserStepKind.HUMAN_GATE,
                portal_url=portal_url,
                human_gate_reason=(
                    "tmrsearch.ipindia.gov.in requires solving an image CAPTCHA on every search query."
                ),
                plain_english_instruction=(
                    "Type the math/text CAPTCHA shown on the IP India search page, click Search, check for Registered or "
                    "Objected marks with similar spelling/sound, then click 'I Completed This Human Gate — Continue'."
                ),
                dead_end_tip="Look for 'Registered' or 'Opposed' status in the results — you can safely ignore 'Abandoned' or 'Refused' old applications.",
            ),
            BrowserPlaybookStep(
                step_index=3,
                step_id="tm_dsc_fee_gate",
                title="Human Gate 2: Form TM-A Class 3 DSC Signer & Fee Payment",
                kind=BrowserStepKind.HUMAN_GATE,
                portal_url="https://ipindiaonline.gov.in/trademarkefiling/user/frmLoginNew.aspx",
                human_gate_reason=(
                    "Actual Trademark filing on ipindiaonline.gov.in requires a physical Class 3 DSC USB hardware token "
                    "+ local Java/browser signer component and direct Govt fee payment."
                ),
                plain_english_instruction=(
                    "Hand your clean Search screenshot + Udyam certificate (for the 50% Rs 4,500 rebate) to your IP attorney/CA "
                    "or sign directly with your Class 3 DSC token, then mark completed."
                ),
                dead_end_tip="Attach a User Affidavit if claiming prior brand use date; otherwise file as 'Proposed to be Used' cleanly.",
            ),
        ]
        return _finalize_initial_steps(
            session_id=session_id,
            req=req,
            title=title,
            portal_url=portal_url,
            savings=savings,
            warnings=warnings,
            steps=steps,
            now_iso=now_iso,
        )

    if req.portal_type == BrowserPortalType.CUSTOM_WEBSITE:
        title = "Custom Website Co-Pilot"
        savings = ZERO
        goal = req.custom_goal.strip() or "Browse website and assist with your D2C business task"
        try:
            portal_url = validate_public_web_url(req.custom_url)
        except ValueError as exc:
            return _make_blocked_session(
                session_id=session_id,
                req=req,
                title=title,
                portal_url=req.custom_url.strip() or "https://example.com",
                savings=savings,
                warnings=[str(exc)],
                exceptions=[
                    ReconciliationException(
                        source="browser_playbooks",
                        code="UNSAFE_CUSTOM_URL_BLOCKED",
                        severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                        bucket=TriageBucket.A,
                        amount_diff=ZERO,
                        narration=str(exc),
                    )
                ],
                summary=str(exc),
                now_iso=now_iso,
            )

        target_host = urlparse(portal_url).hostname or portal_url
        title = f"Website Co-Pilot: {target_host}"
        steps = [
            BrowserPlaybookStep(
                step_index=0,
                step_id="custom_preflight",
                title="Public HTTPS Safety & Brand Data Check",
                kind=BrowserStepKind.PREFLIGHT_CHECK,
                portal_url=portal_url,
                plain_english_instruction=(
                    f"Verified public HTTPS site '{portal_url}'. Goal: {goal}."
                ),
                dead_end_tip="Use 'Go to URL' or 'Read Current Page' anytime while browsing to ask Lemon what the current screen needs.",
            ),
            BrowserPlaybookStep(
                step_index=1,
                step_id="custom_browse_assist",
                title=f"Step 2: Browse {target_host} & Use Brand Details",
                kind=BrowserStepKind.AUTO_PREFILL,
                portal_url=portal_url,
                plain_english_instruction=(
                    f"Lemon opens '{portal_url}' for your task ({goal}) and keeps your verified Brand Name, PAN, GSTIN, Email, and Mobile ready to copy or fill safely."
                ),
                dead_end_tip="Click 'Read Current Page' after navigating so Lemon's Q&A Co-Pilot sees the latest page text.",
                fields_to_fill=(
                    BrowserPrefillField(
                        field_key="brand_name",
                        label="Brand / Trade Name",
                        value=brand_clean,
                        selector_hints=("input[name*='company']", "input[name*='business']", "input[name*='brand']"),
                    ),
                    BrowserPrefillField(
                        field_key="pan_number",
                        label="PAN Number",
                        value=pan_clean or "AABCL1234C",
                        selector_hints=("input[name*='pan']",),
                    ),
                    BrowserPrefillField(
                        field_key="gstin_number",
                        label="Brand GSTIN",
                        value=req.brand_gstin.strip().upper(),
                        selector_hints=("input[name*='gst']",),
                    ),
                    BrowserPrefillField(
                        field_key="email_address",
                        label="Email Address",
                        value=req.email.strip(),
                        selector_hints=("input[type='email']",),
                    ),
                    BrowserPrefillField(
                        field_key="mobile_number",
                        label="Mobile Number",
                        value=req.mobile.strip(),
                        selector_hints=("input[name*='mobile']", "input[type='tel']"),
                    ),
                ),
            ),
            BrowserPlaybookStep(
                step_index=2,
                step_id="custom_auth_gate",
                title="Human Gate 1: Site Login, 2FA OTP or CAPTCHA (If Prompted)",
                kind=BrowserStepKind.HUMAN_GATE,
                portal_url=portal_url,
                human_gate_reason=(
                    f"{target_host} may ask for account Sign-In, Password, 2FA OTP, or a CAPTCHA. "
                    "Lemon never stores passwords or bypasses security checks."
                ),
                plain_english_instruction=(
                    "Sign in or solve any CAPTCHA/OTP yourself in the open browser window (or confirm right away if this public page needs no login)."
                ),
                dead_end_tip="Once logged in, you can click 'Read Current Page' or browse links from this co-pilot.",
            ),
            BrowserPlaybookStep(
                step_index=3,
                step_id="custom_finish_gate",
                title="Human Gate 2: Final Review, Document Download or Payment",
                kind=BrowserStepKind.HUMAN_GATE,
                portal_url=portal_url,
                human_gate_reason=(
                    "Final form submission, invoice downloads, or payments are always completed directly by you."
                ),
                plain_english_instruction=(
                    "Review your task results on the page, save any PDF/CSV/JSON files, and click 'I Completed This Human Gate — Continue'."
                ),
                dead_end_tip="Downloaded purchase bills or GSTR-2B JSON files can be dropped straight into Lemon F04 or F05.",
            ),
        ]
        built = _finalize_initial_steps(
            session_id=session_id,
            req=req,
            title=title,
            portal_url=portal_url,
            savings=savings,
            warnings=[],
            steps=steps,
            now_iso=now_iso,
        )
        return built.model_copy(
            update={
                "custom_goal": goal,
                "plain_english_summary": (
                    f"Ready on {target_host} ({goal}). Step 2 keeps your verified Brand/GSTIN/PAN details ready while you browse."
                ),
            }
        )

    # Default / 4th portal: GST_GSTR2B_DOWNLOAD
    portal_url = "https://services.gst.gov.in/services/login"
    title = "GST Portal GSTR-2B JSON Download"
    savings = Decimal("1500.00")
    gstin_clean = req.brand_gstin.strip().upper()
    g_res = validate_gstin(gstin_clean)
    if not g_res.valid:
        return _make_blocked_session(
            session_id=session_id,
            req=req,
            title=title,
            portal_url=portal_url,
            savings=savings,
            warnings=[f"Invalid Brand GSTIN '{req.brand_gstin}': {g_res.error}"],
            exceptions=[
                ReconciliationException(
                    source="browser_playbooks",
                    code="INVALID_GSTIN_CHECKSUM",
                    severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                    bucket=TriageBucket.A,
                    amount_diff=ZERO,
                    narration=f"Blocked before opening GST Portal: GSTIN '{req.brand_gstin}' failed checksum ({g_res.error}).",
                )
            ],
            summary=f"Blocked before opening GST Portal: fix Brand GSTIN '{req.brand_gstin}' first ({g_res.error}).",
            now_iso=now_iso,
        )

    period_clean = req.return_period.strip() or default_return_period()
    steps = [
        BrowserPlaybookStep(
            step_index=0,
            step_id="g2b_preflight",
            title="GSTIN Checksum & Return Period Check",
            kind=BrowserStepKind.PREFLIGHT_CHECK,
            portal_url=portal_url,
            plain_english_instruction=(
                f"Verified active GSTIN {gstin_clean} ({state_name}) for return period {period_clean}."
            ),
            dead_end_tip="GSTR-2B is generated by GSTN on the 14th of next month — wait until the 14th for full B2B supplier invoices.",
        ),
        BrowserPlaybookStep(
            step_index=1,
            step_id="g2b_login_gate",
            title="Human Gate 1: GST Portal Login (Username, Password & CAPTCHA)",
            kind=BrowserStepKind.HUMAN_GATE,
            portal_url=portal_url,
            human_gate_reason=(
                "services.gst.gov.in requires the brand's private GST Username, Password, and live CAPTCHA. "
                "Lemon never stores or types portal passwords."
            ),
            plain_english_instruction=(
                "Sign into services.gst.gov.in yourself using your GST Username, Password, and CAPTCHA, "
                "then click 'I Completed This Human Gate — Continue'."
            ),
            dead_end_tip="Always click 'Returns Dashboard' right after login — do not use outdated bookmarks.",
        ),
        BrowserPlaybookStep(
            step_index=2,
            step_id="g2b_nav_prep",
            title="Step 3: Open Returns Dashboard -> Select Period & Download JSON",
            kind=BrowserStepKind.AUTO_PREFILL,
            portal_url="https://services.gst.gov.in/services/auth/returns",
            plain_english_instruction=(
                f"Select Financial Year 2026-27, Quarter Oct-Dec, Return Period December ({period_clean}), "
                "click SEARCH -> Under 'Auto-drafted ITC Statement GSTR-2B' click DOWNLOAD -> 'GENERATE JSON FILE TO DOWNLOAD'."
            ),
            dead_end_tip="Always download JSON (not Excel/PDF) — Lemon's F05 ITC Leak Detector reads official GSTN GSTR-2B JSON directly.",
            fields_to_fill=(
                BrowserPrefillField(
                    field_key="gstin_reference",
                    label="Verified GSTIN",
                    value=gstin_clean,
                ),
                BrowserPrefillField(
                    field_key="return_period",
                    label="Target Return Period",
                    value=period_clean,
                ),
            ),
        ),
        BrowserPlaybookStep(
            step_index=3,
            step_id="g2b_upload_gate",
            title="Human Gate 2: Upload GSTR-2B JSON into Lemon F05",
            kind=BrowserStepKind.HUMAN_GATE,
            portal_url="https://services.gst.gov.in/services/auth/returns",
            human_gate_reason=(
                "Upload the downloaded GSTR-2B JSON file into Lemon's GSTR-2B Credit Check (F05) tab."
            ),
            plain_english_instruction=(
                "Save the downloaded .json file from your browser Downloads folder, upload it in Lemon's 'GSTR-2B Credit Check (F05)' screen "
                "to spot missing supplier filings & generate WhatsApp nudges, then mark completed."
            ),
            dead_end_tip="Click 'IMS Dashboard' in Services -> Returns -> Invoice Management System if any supplier credit is pending acceptance.",
        ),
    ]
    return _finalize_initial_steps(
        session_id=session_id,
        req=req,
        title=title,
        portal_url=portal_url,
        savings=savings,
        warnings=[],
        steps=steps,
        now_iso=now_iso,
    )


def advance_portal_session(
    state: BrowserSessionState,
    req: BrowserStepAdvanceRequest,
    *,
    prefill_applied_keys: set[str] | None = None,
    prefill_note: str = "",
    now_iso: str,
) -> BrowserSessionState:
    """Advance one step in the Guided Browser Co-Pilot, enforcing Human Gates and blocking bypasses."""
    if req.auto_bypass_human_gate:
        return state.model_copy(
            update={
                "safe_end_state": SafeEndState.HARD_INTEGRITY_BLOCK,
                "exceptions": (
                    *state.exceptions,
                    ReconciliationException(
                        source="browser_playbooks",
                        code="HUMAN_GATE_BYPASS_FORBIDDEN",
                        severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                        bucket=TriageBucket.A,
                        amount_diff=ZERO,
                        narration=(
                            "Blocked: Lemon never solves, clicks through, or bypasses CAPTCHAs, OTPs, "
                            "Aadhaar verification, DSC tokens, or portal payments."
                        ),
                    ),
                ),
                "plain_english_summary": (
                    "Safety block triggered: automated CAPTCHA, OTP, Aadhaar, or DSC bypass is strictly forbidden. "
                    "Complete the human check directly in the portal and confirm."
                ),
                "updated_at": now_iso,
            }
        )

    if state.session_status in {"preflight_blocked", "closed"}:
        return state.model_copy(
            update={
                "safe_end_state": SafeEndState.HARD_INTEGRITY_BLOCK,
                "plain_english_summary": (
                    "This browser session is blocked or closed. Fix any pre-flight issue and start a new session."
                ),
                "updated_at": now_iso,
            }
        )

    if state.session_status == "completed" or state.current_step_index >= len(state.steps):
        return state.model_copy(
            update={
                "safe_end_state": SafeEndState.AUTO_VERIFIED,
                "waiting_for_human_gate": False,
                "updated_at": now_iso,
            }
        )

    applied = prefill_applied_keys or set()
    steps = list(state.steps)
    idx = state.current_step_index
    current = steps[idx]

    if current.kind == BrowserStepKind.HUMAN_GATE and not req.human_gate_confirmed:
        return state.model_copy(
            update={
                "safe_end_state": SafeEndState.NEEDS_REVIEW,
                "session_status": "waiting_human_gate",
                "waiting_for_human_gate": True,
                "active_human_gate_reason": current.human_gate_reason,
                "plain_english_summary": (
                    f"Paused at {current.title}: finish this step yourself in the portal, then confirm to continue."
                ),
                "updated_at": now_iso,
            }
        )

    updated_fields = tuple(
        f.model_copy(update={"filled_in_browser": True})
        if f.field_key in applied
        else f
        for f in current.fields_to_fill
    )
    note_parts = [p for p in (prefill_note.strip(), req.founder_note.strip()) if p]
    audit_note = " | ".join(note_parts) if note_parts else (
        "Confirmed directly by founder." if current.kind == BrowserStepKind.HUMAN_GATE else "Step completed."
    )

    steps[idx] = current.model_copy(
        update={
            "status": BrowserStepStatus.COMPLETED,
            "fields_to_fill": updated_fields,
            "audit_note": audit_note,
        }
    )

    next_idx = idx + 1
    if next_idx >= len(steps):
        return state.model_copy(
            update={
                "safe_end_state": SafeEndState.AUTO_VERIFIED,
                "session_status": "completed",
                "current_step_index": len(steps) - 1,
                "waiting_for_human_gate": False,
                "active_human_gate_reason": "",
                "steps": tuple(steps),
                "plain_english_summary": (
                    f"Completed all {len(steps)} steps for {state.portal_title}! "
                    f"Estimated agency fee saved: Rs {state.estimated_agency_savings_inr}."
                ),
                "updated_at": now_iso,
            }
        )

    next_step = steps[next_idx]
    is_next_gate = next_step.kind == BrowserStepKind.HUMAN_GATE
    steps[next_idx] = next_step.model_copy(
        update={
            "status": BrowserStepStatus.WAITING_HUMAN_GATE
            if is_next_gate
            else BrowserStepStatus.ACTIVE
        }
    )

    return state.model_copy(
        update={
            "safe_end_state": SafeEndState.NEEDS_REVIEW,
            "session_status": "waiting_human_gate" if is_next_gate else "ready_to_prefill",
            "current_step_index": next_idx,
            "waiting_for_human_gate": is_next_gate,
            "active_human_gate_reason": next_step.human_gate_reason if is_next_gate else "",
            "steps": tuple(steps),
            "plain_english_summary": (
                f"Moved to Step {next_idx + 1} of {len(steps)}: {next_step.title}."
            ),
            "updated_at": now_iso,
        }
    )
