"""Deterministic guided website playbook engine.

Pure symbolic Python + Decimal (zero playwright, zero httpx, zero src.ai, zero floats).
Validates D2C paperwork before opening a government website and keeps every CAPTCHA,
OTP, Aadhaar check, DSC signature and payment in the founder's own hands.
"""

from __future__ import annotations

import ipaddress
import re
from decimal import Decimal
from urllib.parse import urlparse

from src.engine.gst import get_gst_state_display, validate_gstin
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
    BusinessActivityModel,
    EntityType,
    PremisesType,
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
RETURN_PERIOD_RE = re.compile(r"^(0[1-9]|1[0-2])(20[0-9]{2})$")

MONTH_NAMES: dict[int, str] = {
    1: "January",
    2: "February",
    3: "March",
    4: "April",
    5: "May",
    6: "June",
    7: "July",
    8: "August",
    9: "September",
    10: "October",
    11: "November",
    12: "December",
}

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

ENTITY_PORTAL_LABELS: dict[str, str] = {
    "private_limited": "Private Limited Company",
    "llp": "Limited Liability Partnership",
    "opc": "One Person Company",
    "proprietorship": "Proprietary",
    "partnership": "Partnership Firm",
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
    """Return metadata for the government and public websites supported by Lemon's guide."""
    return [
        BrowserPlaybookSummary(
            portal_type=BrowserPortalType.UDYAM_MSME,
            title="Free Udyam registration",
            portal_host="udyamregistration.gov.in",
            portal_url="https://udyamregistration.gov.in/",
            estimated_agency_savings_inr=Decimal("3000.00"),
            govt_fee_note="Government fee: ₹0. Registration is free.",
            hard_human_gates=(
                "Your Aadhaar number and the OTP sent to your phone",
                "The picture code and last OTP before you submit",
            ),
            plain_english_summary=(
                "Checks what your business makes and picks the right business code (NIC) for it, "
                "then helps you copy your PAN and business details into the free Udyam form."
            ),
        ),
        BrowserPlaybookSummary(
            portal_type=BrowserPortalType.GST_REG01,
            title="GST registration",
            portal_host="reg.gst.gov.in",
            portal_url="https://reg.gst.gov.in/registration/",
            estimated_agency_savings_inr=Decimal("4000.00"),
            govt_fee_note="Government fee: ₹0. It is free on gst.gov.in.",
            hard_human_gates=(
                "The picture code and the mobile and e-mail OTPs (you get a 15-day TRN)",
                "Aadhaar authentication and signing with your digital signature or EVC",
            ),
            plain_english_summary=(
                "Checks your papers before you start so the GST form is less likely to be sent back, "
                "then walks you through Part A and Part B with your details ready to copy."
            ),
        ),
        BrowserPlaybookSummary(
            portal_type=BrowserPortalType.TRADEMARK_SEARCH,
            title="Trademark search",
            portal_host="tmrsearch.ipindia.gov.in",
            portal_url="https://tmrsearch.ipindia.gov.in/tmrpublicsearch/",
            estimated_agency_savings_inr=Decimal("3500.00"),
            govt_fee_note=(
                "Government fee: ₹4,500 per class for individuals, startups and small businesses "
                "with a Udyam certificate, and ₹9,000 per class for others."
            ),
            hard_human_gates=(
                "Logging in with an OTP to your e-mail or phone",
                "A digital signature and the government fee when you file",
            ),
            plain_english_summary=(
                "Suggests the right trademark classes for what you sell, helps you run a phonetic "
                "search for similar names, and tells you what to give your trademark lawyer or CA to file."
            ),
        ),
        BrowserPlaybookSummary(
            portal_type=BrowserPortalType.GST_GSTR2B_DOWNLOAD,
            title="Download your GST credit file",
            portal_host="services.gst.gov.in",
            portal_url="https://services.gst.gov.in/services/login",
            estimated_agency_savings_inr=Decimal("1500.00"),
            govt_fee_note="Government fee: ₹0.",
            hard_human_gates=(
                "Your GST website user name, password and picture code",
                "Adding the downloaded JSON file in Lemon under Money & Tax, Monthly Filing",
            ),
            plain_english_summary=(
                "Tells you which month and financial year to choose so you download the right GSTR-2B "
                "JSON file, then shows you where to add it in Lemon so you can see which suppliers have "
                "not reported their bills."
            ),
        ),
        BrowserPlaybookSummary(
            portal_type=BrowserPortalType.CUSTOM_WEBSITE,
            title="Another website",
            portal_host="Any public HTTPS website",
            portal_url="https://www.startupindia.gov.in",
            estimated_agency_savings_inr=ZERO,
            govt_fee_note="Works on any public HTTPS website, like your store, bank, courier or a government site.",
            hard_human_gates=(
                "Logging in, passwords and 2FA OTPs",
                "Any picture code, final check, submit or payment",
            ),
            plain_english_summary=(
                "Opens any public HTTPS website you ask, helps you copy your business details into "
                "forms, and pauses so you can log in, type OTPs and picture codes, or pay yourself."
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
                title="Blocked before the website",
                kind=BrowserStepKind.PREFLIGHT_CHECK,
                status=BrowserStepStatus.BLOCKED,
                portal_url=portal_url,
                plain_english_instruction=summary,
                dead_end_tip="Fix this first, then start the guide again.",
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
                        "audit_note": "Checked.",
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
        plain_english_summary=f"{title}: step 1 of {len(updated_steps) - 1}.",
        created_at=now_iso,
        updated_at=now_iso,
    )


def _gstr2b_period_details(period: str) -> tuple[str, str, str, str, str]:
    """Return month name, month-year, next-month label, financial year and quarter."""
    month = int(period[:2])
    year = int(period[2:])
    month_name = MONTH_NAMES[month]
    month_year = f"{month_name} {year}"
    next_month = month % 12 + 1
    next_year = year + (1 if month == 12 else 0)
    next_month_year = f"{MONTH_NAMES[next_month]} {next_year}"
    start_year = year if month >= 4 else year - 1
    financial_year = f"{start_year}-{str(start_year + 1)[2:]}"
    if 4 <= month <= 6:
        quarter = "Apr-Jun"
    elif 7 <= month <= 9:
        quarter = "Jul-Sep"
    elif 10 <= month <= 12:
        quarter = "Oct-Dec"
    else:
        quarter = "Jan-Mar"
    return month_name, month_year, next_month_year, financial_year, quarter


def build_portal_session_plan(
    req: BrowserSessionStartRequest,
    *,
    session_id: str,
    now_iso: str,
) -> BrowserSessionState:
    """Run deterministic checks and return a step-by-step website guide."""
    state_display = get_gst_state_display(req.state_code)
    if state_display and state_display != req.state_code.strip().upper():
        state_name = state_display.rsplit(" (", 1)[0]
        state_code = normalize_state_code(state_name)
    else:
        state_code = ""
        state_name = ""
    brand_clean = req.brand_name.strip()
    legal_clean = req.legal_name_pan.strip()
    gstin_clean = req.brand_gstin.strip().upper()
    pan_clean = req.pan.strip().upper()
    if not pan_clean and gstin_clean:
        gstin_check = validate_gstin(gstin_clean)
        if gstin_check.valid:
            pan_clean = gstin_clean[2:12]
    entity_label = ENTITY_PORTAL_LABELS.get(
        req.entity_type.value, "Private Limited Company"
    )

    if req.portal_type == BrowserPortalType.UDYAM_MSME:
        portal_url = "https://udyamregistration.gov.in/"
        title = "Free Udyam registration"
        savings = Decimal("3000.00")

        if pan_clean and not PAN_RE.match(pan_clean):
            return _make_blocked_session(
                session_id=session_id,
                req=req,
                title=title,
                portal_url=portal_url,
                savings=savings,
                warnings=[
                    f"Invalid PAN '{req.pan}' — a PAN has 10 characters in AAAAA9999A format."
                ],
                exceptions=[
                    ReconciliationException(
                        source="browser_playbooks",
                        code="INVALID_PAN_FORMAT",
                        severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                        bucket=TriageBucket.A,
                        amount_diff=ZERO,
                        narration=(
                            f"Blocked before opening Udyam: PAN '{req.pan}' must match AAAAA9999A."
                        ),
                    )
                ],
                summary=(
                    f"Fix this first: PAN '{req.pan}' must be 10 characters like ABCDE1234F."
                ),
                now_iso=now_iso,
            )

        category_key = req.category.strip().lower()
        nic_code = ""
        nic_desc = ""
        warnings: list[str] = []
        if category_key and req.activity_model is not None:
            udyam_res = evaluate_udyam_advisor(
                UdyamAdvisorRequest(
                    entity_type=req.entity_type,
                    category_key=category_key,
                    activity_model=req.activity_model,
                )
            )
            if (
                udyam_res.safe_end_state != SafeEndState.HARD_INTEGRITY_BLOCK
                and udyam_res.recommended_primary_nic is not None
            ):
                primary_nic = udyam_res.recommended_primary_nic
                nic_code = primary_nic.nic_5digit
                nic_desc = primary_nic.title
                warnings = [e.narration for e in udyam_res.exceptions]

        before_start = (
            "Registration is free. You need your Aadhaar number, your PAN and a phone "
            "that receives the Aadhaar OTP."
        )
        if nic_code:
            before_start = (
                f"{before_start} Your business code (NIC) is {nic_code}: {nic_desc}."
            )

        if req.activity_model == BusinessActivityModel.PURE_RESELLING_TRADING:
            nic_tip = "You resell other brands, so choose Trading as the main activity."
        elif req.activity_model in (
            BusinessActivityModel.IN_HOUSE_MANUFACTURING,
            BusinessActivityModel.CONTRACT_JOB_WORK_OWN_DESIGN,
        ):
            nic_tip = (
                "You make your own brand, so choose Manufacturing as the main activity, "
                "also when a job worker stitches or packs for you."
            )
        else:
            nic_tip = (
                "Choose Manufacturing if you make your own brand, also through a job worker. "
                "Choose Trading if you only resell other brands."
            )

        steps = [
            BrowserPlaybookStep(
                step_index=0,
                step_id="udyam_preflight",
                title="Before you start",
                kind=BrowserStepKind.PREFLIGHT_CHECK,
                portal_url=portal_url,
                plain_english_instruction=before_start,
                dead_end_tip="Never pay anyone for a Udyam registration.",
            ),
            BrowserPlaybookStep(
                step_index=1,
                step_id="udyam_aadhaar_gate",
                title="Confirm your Aadhaar number",
                kind=BrowserStepKind.HUMAN_GATE,
                portal_url=portal_url,
                human_gate_reason="Only you can do this step. Lemon never sees your Aadhaar number or the OTP.",
                plain_english_instruction=(
                    "Open the website and choose New Registration. Type your Aadhaar number "
                    "and your name as printed on it, ask for the OTP and type it in."
                ),
                dead_end_tip=(
                    "Use the owner's Aadhaar. The phone must be linked to it."
                    if req.entity_type == EntityType.PROPRIETORSHIP
                    else "Use the Aadhaar of the managing partner. The phone must be linked to it."
                    if req.entity_type == EntityType.PARTNERSHIP
                    else "Use the Aadhaar of the person who signs for the company. "
                    "The company's GST number is needed too."
                ),
            ),
            BrowserPlaybookStep(
                step_index=2,
                step_id="udyam_pan_prefill",
                title="Business type and PAN",
                kind=BrowserStepKind.AUTO_PREFILL,
                portal_url=portal_url,
                plain_english_instruction=(
                    "Copy these details into the form, then press the button that checks your PAN."
                ),
                dead_end_tip="Type the name exactly as it is printed on the PAN card.",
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
                        value=pan_clean,
                        selector_hints=(
                            "input[name*='Pan']",
                            "input[id*='txtPan']",
                            "input[placeholder*='PAN']",
                        ),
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
                title="Business details",
                kind=BrowserStepKind.AUTO_PREFILL,
                portal_url=portal_url,
                plain_english_instruction=(
                    "Copy these details into the form and answer the other questions there: "
                    "address, bank account and how many people work for you."
                ),
                dead_end_tip=nic_tip,
                fields_to_fill=(
                    BrowserPrefillField(
                        field_key="enterprise_name",
                        label="Name of Enterprise",
                        value=brand_clean,
                        selector_hints=(
                            "input[name*='Enterprise']",
                            "input[id*='EnterpriseName']",
                        ),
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
                        value=f"{nic_code} — {nic_desc}" if nic_code else "",
                        selector_hints=("input[id*='txtNic']",),
                    ),
                ),
            ),
            BrowserPlaybookStep(
                step_index=4,
                step_id="udyam_final_gate",
                title="Check and submit",
                kind=BrowserStepKind.HUMAN_GATE,
                portal_url=portal_url,
                human_gate_reason="Only you can do this step. Registration is free.",
                plain_english_instruction=(
                    "Read everything once more, type the picture code and the last OTP, and "
                    "submit. Save the certificate as a PDF."
                ),
                dead_end_tip=(
                    "Keep the Udyam number. You need it for the lower trademark fee and when "
                    "a customer pays late."
                ),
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
        title = "GST registration"
        savings = Decimal("4000.00")
        if not state_code:
            summary = "Choose your state in Setup first."
            return _make_blocked_session(
                session_id=session_id,
                req=req,
                title=title,
                portal_url=portal_url,
                savings=savings,
                warnings=[summary],
                exceptions=[
                    ReconciliationException(
                        source="browser_playbooks",
                        code="MISSING_STATE",
                        severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                        bucket=TriageBucket.A,
                        amount_diff=ZERO,
                        narration=summary,
                    )
                ],
                summary=summary,
                now_iso=now_iso,
            )

        premises_for_check = (
            req.premises_type if req.premises_type is not None else PremisesType.RENTED
        )
        noc_ok = True if req.has_noc_from_owner is None else req.has_noc_from_owner
        owner_bill_ok = (
            True
            if req.owner_name_matches_electricity_bill is None
            else req.owner_name_matches_electricity_bill
        )
        reg_res = evaluate_reg01_preflight(
            Reg01PreFlightRequest(
                entity_type=req.entity_type,
                brand_state=state_code,
                premises_type=premises_for_check,
                pan_number=pan_clean,
                has_premises_agreement_or_noc=noc_ok,
                has_owner_utility_or_tax_bill=True,
                owner_name_matches_utility_bill=owner_bill_ok,
            )
        )
        if reg_res.safe_end_state == SafeEndState.HARD_INTEGRITY_BLOCK:
            narrations = "; ".join(e.narration for e in reg_res.exceptions)
            return _make_blocked_session(
                session_id=session_id,
                req=req,
                title=title,
                portal_url=portal_url,
                savings=savings,
                warnings=[],
                exceptions=list(reg_res.exceptions),
                summary=f"Fix this first: {narrations}",
                now_iso=now_iso,
            )

        if req.entity_type == EntityType.PROPRIETORSHIP:
            papers_instruction = (
                "PAN and Aadhaar of the owner, a photo, a bank statement or cancelled cheque "
                "(you can add it later), and proof of your business address."
            )
        else:
            papers_instruction = (
                "PAN and Aadhaar of all directors or partners, photos, the company or partnership "
                "papers, a bank statement or cancelled cheque (you can add it later), and proof "
                "of your business address."
            )

        steps = [
            BrowserPlaybookStep(
                step_index=0,
                step_id="reg01_preflight",
                title="Have these papers ready",
                kind=BrowserStepKind.PREFLIGHT_CHECK,
                portal_url=portal_url,
                plain_english_instruction=papers_instruction,
                dead_end_tip=(
                    "For a rented place you need the rent agreement or a consent letter, plus the "
                    "owner's electricity bill or property tax receipt. The owner's name must be "
                    "the same on both."
                ),
            ),
            BrowserPlaybookStep(
                step_index=1,
                step_id="reg01_part_a_prefill",
                title="Your basic details (Part A)",
                kind=BrowserStepKind.AUTO_PREFILL,
                portal_url=portal_url,
                plain_english_instruction=(
                    "Open the website, choose New Registration, and copy these details into the form."
                ),
                dead_end_tip="The name must be exactly as on the PAN card.",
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
                        value=req.district.strip(),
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
                        value=pan_clean,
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
                title="Confirm both OTPs",
                kind=BrowserStepKind.HUMAN_GATE,
                portal_url=portal_url,
                human_gate_reason="Only you can do this step.",
                plain_english_instruction=(
                    "Type the picture code, then the OTP from your phone and the one from your "
                    "e-mail. Write down the number you get (TRN) and log in with it to continue."
                ),
                dead_end_tip="The TRN works for 15 days.",
            ),
            BrowserPlaybookStep(
                step_index=3,
                step_id="reg01_part_b_pack",
                title="Business details (Part B)",
                kind=BrowserStepKind.AUTO_PREFILL,
                portal_url=portal_url,
                plain_english_instruction=(
                    "Copy these details into the form. As the reason, choose Inter-State supply "
                    "if you ship to other states. You find the tax codes of your products in "
                    "Money & Tax, next to Sales."
                ),
                dead_end_tip="Add every place where you keep stock.",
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
                        value=(
                            req.premises_type.value.replace("_", " ").title()
                            if req.premises_type is not None
                            else ""
                        ),
                    ),
                ),
            ),
            BrowserPlaybookStep(
                step_index=4,
                step_id="reg01_final_sign_gate",
                title="Upload the papers and sign",
                kind=BrowserStepKind.HUMAN_GATE,
                portal_url=portal_url,
                human_gate_reason="Only you can do this step.",
                plain_english_instruction=(
                    "Upload the papers as clear PDF or JPEG files, choose Aadhaar "
                    "authentication, sign and submit. Save the number you get (ARN)."
                ),
                dead_end_tip=(
                    "Open the Aadhaar link you get by e-mail or SMS straight away. "
                    "The application waits for it."
                ),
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

    if req.portal_type == BrowserPortalType.TRADEMARK_SEARCH:
        portal_url = "https://tmrsearch.ipindia.gov.in/tmrpublicsearch/"
        title = "Trademark search"
        savings = Decimal("3500.00")

        short_wordmark = brand_clean.split(" Pvt")[0].split(" Private")[0].strip()
        search_term = short_wordmark or brand_clean
        category_key = req.category.strip().lower()
        tm_res = None
        if category_key and search_term:
            candidate = check_trademark_precheck(
                TrademarkPreCheckRequest(
                    brand_name=search_term,
                    category_keys=[category_key],
                    entity_type=req.entity_type,
                    has_udyam_or_dpiit=req.udyam_registered,
                )
            )
            if (
                candidate.safe_end_state != SafeEndState.HARD_INTEGRITY_BLOCK
                and candidate.suggested_classes
            ):
                tm_res = candidate

        if tm_res is not None:
            class_list = ", ".join(
                f"Class {c.class_number} ({c.title})"
                for c in tm_res.suggested_classes[:3]
            )
            classes_text = f"For what you sell: {class_list}."
            primary_class = str(tm_res.suggested_classes[0].class_number)
        else:
            classes_text = "Clothing is class 25, cosmetics class 3, food classes 29 and 30."
            primary_class = ""
        fee_text = (
            "The government fee is ₹4,500 per class for individuals, startups and small "
            "businesses with a Udyam certificate, and ₹9,000 for others."
        )

        steps = [
            BrowserPlaybookStep(
                step_index=0,
                step_id="tm_preflight",
                title="Which classes fit your brand",
                kind=BrowserStepKind.PREFLIGHT_CHECK,
                portal_url=portal_url,
                plain_english_instruction=f"{classes_text} {fee_text}",
                dead_end_tip="Class 35 covers online shops. Many brands file in it as well.",
            ),
            BrowserPlaybookStep(
                step_index=1,
                step_id="tm_search_prefill",
                title="Search for similar names",
                kind=BrowserStepKind.AUTO_PREFILL,
                portal_url=portal_url,
                plain_english_instruction=(
                    "Open the search page and log in with an OTP to your e-mail or phone. "
                    "Then choose the Phonetic search and copy these details."
                ),
                dead_end_tip="Search a second time in class 35.",
                fields_to_fill=(
                    BrowserPrefillField(
                        field_key="tm_wordmark",
                        label="Wordmark Search Term",
                        value=search_term,
                        selector_hints=(
                            "#ContentPlaceHolder1_TBWordmark",
                            "input[name*='TBWordmark']",
                        ),
                    ),
                    BrowserPrefillField(
                        field_key="tm_class",
                        label="Nice Class Number",
                        value=primary_class,
                        selector_hints=(
                            "#ContentPlaceHolder1_TBClass",
                            "input[name*='TBClass']",
                        ),
                    ),
                ),
            ),
            BrowserPlaybookStep(
                step_index=2,
                step_id="tm_search_captcha_gate",
                title="Look at the results",
                kind=BrowserStepKind.HUMAN_GATE,
                portal_url=portal_url,
                human_gate_reason="Only you can do this step.",
                plain_english_instruction=(
                    "Press Search. Look for names that look or sound like yours."
                ),
                dead_end_tip=(
                    "Take Registered, Objected and Opposed names seriously, and show them to a "
                    "trademark lawyer."
                ),
            ),
            BrowserPlaybookStep(
                step_index=3,
                step_id="tm_dsc_fee_gate",
                title="File the application",
                kind=BrowserStepKind.HUMAN_GATE,
                portal_url="https://ipindiaonline.gov.in/trademarkefiling/user/frmLoginNew.aspx",
                human_gate_reason=(
                    "Only you can do this step. Filing needs a digital signature and the government fee."
                ),
                plain_english_instruction=(
                    "Give the search result and your Udyam certificate, if you have one, to your "
                    "trademark lawyer or CA. You can also file it yourself with your own digital signature."
                ),
                dead_end_tip=(
                    "If you already sell under this name, keep a first invoice as proof."
                ),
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

    if req.portal_type == BrowserPortalType.CUSTOM_WEBSITE:
        savings = ZERO
        title = "Another website"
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
        title = target_host
        goal = req.custom_goal.strip()
        open_instruction = "Copy your details from here when a form asks for them."
        if goal:
            open_instruction = f"{open_instruction} What you want to do: {goal}."
        candidate_fields = (
            BrowserPrefillField(
                field_key="brand_name",
                label="Brand / Trade Name",
                value=brand_clean,
                selector_hints=(
                    "input[name*='company']",
                    "input[name*='business']",
                    "input[name*='brand']",
                ),
            ),
            BrowserPrefillField(
                field_key="pan_number",
                label="PAN Number",
                value=pan_clean,
                selector_hints=("input[name*='pan']",),
            ),
            BrowserPrefillField(
                field_key="gstin_number",
                label="Brand GSTIN",
                value=gstin_clean,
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
        )
        steps = [
            BrowserPlaybookStep(
                step_index=0,
                step_id="custom_preflight",
                title="Check the address",
                kind=BrowserStepKind.PREFLIGHT_CHECK,
                portal_url=portal_url,
                plain_english_instruction=(
                    f"The guide opens {target_host}. Go on only if this is the right address."
                ),
                dead_end_tip="Government websites end in .gov.in.",
            ),
            BrowserPlaybookStep(
                step_index=1,
                step_id="custom_browse_assist",
                title="Open the website",
                kind=BrowserStepKind.AUTO_PREFILL,
                portal_url=portal_url,
                plain_english_instruction=open_instruction,
                dead_end_tip="Ask below if a page is unclear.",
                fields_to_fill=tuple(f for f in candidate_fields if f.value.strip()),
            ),
            BrowserPlaybookStep(
                step_index=2,
                step_id="custom_auth_gate",
                title="Log in yourself",
                kind=BrowserStepKind.HUMAN_GATE,
                portal_url=portal_url,
                human_gate_reason=(
                    "Only you can do this step. Lemon never stores your passwords."
                ),
                plain_english_instruction=(
                    "Log in if the website asks for it, and type any OTP or picture code yourself."
                ),
                dead_end_tip="Skip this if the page needs no login.",
            ),
            BrowserPlaybookStep(
                step_index=3,
                step_id="custom_finish_gate",
                title="Finish",
                kind=BrowserStepKind.HUMAN_GATE,
                portal_url=portal_url,
                human_gate_reason="Only you can do this step.",
                plain_english_instruction=(
                    "Check everything, then submit or pay yourself. Save any bills you download "
                    "and add them to Lemon."
                ),
                dead_end_tip="Bills go into Money & Tax or straight into Ask Lemon.",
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
        return built.model_copy(update={"custom_goal": goal})

    # Default: GST_GSTR2B_DOWNLOAD
    portal_url = "https://services.gst.gov.in/services/login"
    title = "Download your GST credit file"
    savings = Decimal("1500.00")
    if not gstin_clean:
        summary = "Add your GST number in Setup first."
        return _make_blocked_session(
            session_id=session_id,
            req=req,
            title=title,
            portal_url=portal_url,
            savings=savings,
            warnings=[summary],
            exceptions=[
                ReconciliationException(
                    source="browser_playbooks",
                    code="MISSING_GSTIN",
                    severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                    bucket=TriageBucket.A,
                    amount_diff=ZERO,
                    narration=summary,
                )
            ],
            summary=summary,
            now_iso=now_iso,
        )

    g_res = validate_gstin(gstin_clean)
    if not g_res.valid:
        return _make_blocked_session(
            session_id=session_id,
            req=req,
            title=title,
            portal_url=portal_url,
            savings=savings,
            warnings=[f"Invalid GST number '{req.brand_gstin}': {g_res.error}"],
            exceptions=[
                ReconciliationException(
                    source="browser_playbooks",
                    code="INVALID_GSTIN_CHECKSUM",
                    severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                    bucket=TriageBucket.A,
                    amount_diff=ZERO,
                    narration=(
                        f"The GST website was not opened, because the GST number "
                        f"{req.brand_gstin} is not right. {g_res.error}"
                    ),
                )
            ],
            summary=f"Fix your GST number first: {g_res.error}",
            now_iso=now_iso,
        )

    period_clean = req.return_period.strip() or default_return_period()
    if not RETURN_PERIOD_RE.match(period_clean):
        summary = (
            f"Fix the return period '{req.return_period}' first: use month and year like 022027."
        )
        return _make_blocked_session(
            session_id=session_id,
            req=req,
            title=title,
            portal_url=portal_url,
            savings=savings,
            warnings=[f"Invalid return period '{req.return_period}'."],
            exceptions=[
                ReconciliationException(
                    source="browser_playbooks",
                    code="INVALID_RETURN_PERIOD",
                    severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                    bucket=TriageBucket.A,
                    amount_diff=ZERO,
                    narration=(
                        f"Blocked before opening the GST website: return period "
                        f"'{req.return_period}' is not in MMYYYY format."
                    ),
                )
            ],
            summary=summary,
            now_iso=now_iso,
        )

    month_name, month_year, next_month_year, financial_year, quarter = (
        _gstr2b_period_details(period_clean)
    )
    steps = [
        BrowserPlaybookStep(
            step_index=0,
            step_id="g2b_preflight",
            title="Check the month",
            kind=BrowserStepKind.PREFLIGHT_CHECK,
            portal_url=portal_url,
            plain_english_instruction=(
                f"GST number {gstin_clean}, month {month_year}. The government makes this file "
                f"on the 14th of the next month, so it is there from 14 {next_month_year}."
            ),
            dead_end_tip="Choose another month in Lemon first if you need a different file.",
        ),
        BrowserPlaybookStep(
            step_index=1,
            step_id="g2b_login_gate",
            title="Log in to the GST website",
            kind=BrowserStepKind.HUMAN_GATE,
            portal_url=portal_url,
            human_gate_reason=(
                "Only you can do this step. Lemon never asks for your GST password."
            ),
            plain_english_instruction=(
                "Open the website and log in with your user name, password and the picture code."
            ),
            dead_end_tip=(
                "If a pop-up asks to update your profile, you can choose Remind me later."
            ),
        ),
        BrowserPlaybookStep(
            step_index=2,
            step_id="g2b_nav_prep",
            title="Download the file",
            kind=BrowserStepKind.AUTO_PREFILL,
            portal_url="https://services.gst.gov.in/services/auth/returns",
            plain_english_instruction=(
                f"Open Returns Dashboard. Choose financial year {financial_year}, quarter "
                f"{quarter}, period {month_name}, and press Search. On the GSTR-2B tile press "
                "Download, then the button that generates the JSON file."
            ),
            dead_end_tip="Take the JSON file, not the Excel or PDF file.",
            fields_to_fill=(
                BrowserPrefillField(
                    field_key="gstin_reference",
                    label="GST number",
                    value=gstin_clean,
                ),
                BrowserPrefillField(
                    field_key="return_period",
                    label="Period",
                    value=month_year,
                ),
            ),
        ),
        BrowserPlaybookStep(
            step_index=3,
            step_id="g2b_upload_gate",
            title="Give the file to Lemon",
            kind=BrowserStepKind.HUMAN_GATE,
            portal_url="https://services.gst.gov.in/services/auth/returns",
            human_gate_reason=(
                "Lemon cannot take the file from the website by itself."
            ),
            plain_english_instruction=(
                "In Lemon open Money & Tax, Monthly Filing, and add the downloaded file in the "
                "GST credit step."
            ),
            dead_end_tip=(
                "Lemon then shows which suppliers have not reported their bills."
            ),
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
    """Advance one step in the website guide and block automated bypass attempts."""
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
                            "Blocked: Lemon never solves, clicks through, or bypasses picture "
                            "codes, OTPs, Aadhaar checks, DSC tokens, or payments."
                        ),
                    ),
                ),
                "plain_english_summary": (
                    "Lemon never solves picture codes, OTPs or Aadhaar checks. "
                    "Please do this step on the website yourself."
                ),
                "updated_at": now_iso,
            }
        )

    if state.session_status in {"preflight_blocked", "closed"}:
        return state.model_copy(
            update={
                "safe_end_state": SafeEndState.HARD_INTEGRITY_BLOCK,
                "plain_english_summary": "This guide is closed. Start it again.",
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
                    'Finish this step on the website, then press "I completed this step".'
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
        "Done by founder." if current.kind == BrowserStepKind.HUMAN_GATE else "Step completed."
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
                "plain_english_summary": f"All done: {state.portal_title}.",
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
                f"{state.portal_title}: step {next_idx} of {len(steps) - 1}."
            ),
            "updated_at": now_iso,
        }
    )
