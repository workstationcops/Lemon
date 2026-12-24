"""Core Pydantic v2 schemas: bank reconciliation, billing rail, policy 121, and GSTP POD schemas.

All monetary values, tax rates, and quantities use exact Decimal precision.
Floats are strictly forbidden in this module.
"""

from datetime import date
from decimal import Decimal
from enum import Enum
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, model_validator

from src.schemas.common import EntityType, MAX_SAFE_MONEY, SafeEndState
from src.schemas.gst import Posting, ReconciliationException

__all__ = [
    "BankRailType",
    "BankMatchStatus",
    "BankSuspenseBucket",
    "BankSuspenseSuggestion",
    "BillingSurface",
    "BillingRail",
    "PlanTier",
    "PodTaskType",
    "BankStatementRow",
    "ExpectedBankFlow",
    "BankSuspenseResolution",
    "BankGstr2bInvoice",
    "BankReconRequest",
    "BankMatchLine",
    "BankReconResult",
    "BankReconRunRecord",
    "Policy121CheckRequest",
    "Policy121CheckResult",
    "PodBrandWorkItem",
    "GSTPPodRequest",
    "GSTPPodEconomics",
    "GSTPPodTaskAuditItem",
    "GSTPPodResult",
]


class BankRailType(str, Enum):
    CSV_STATEMENT_UPLOAD = "csv_statement_upload"
    CORPORATE_CONNECTED_BANKING_WEBHOOK = "corporate_connected_banking_webhook"
    RBI_ACCOUNT_AGGREGATOR_FIU = "rbi_account_aggregator_fiu"


class BankMatchStatus(str, Enum):
    MATCHED_RAZORPAY_PAYOUT = "matched_razorpay_payout"
    MATCHED_COD_REMITTANCE = "matched_cod_remittance"
    MATCHED_VENDOR_BILL = "matched_vendor_bill"
    MATCHED_TAX_CHALLAN = "matched_tax_challan"
    MATCHED_MARKETPLACE_PAYOUT = "matched_marketplace_payout"
    BANK_CHARGES_WITH_GST = "bank_charges_with_gst"
    BANK_CHARGES_UNVERIFIED_ITC = "bank_charges_unverified_itc"
    CLASSIFIED_OWNER_DRAWINGS = "classified_owner_drawings"
    CLASSIFIED_VENDOR_PAYMENT = "classified_vendor_payment"
    UTR_AMOUNT_MISMATCH = "utr_amount_mismatch"
    UNMATCHED_SUSPENSE = "unmatched_suspense"


class BankSuspenseBucket(str, Enum):
    BANK_CHARGES = "bank_charges"
    OWNER_DRAWINGS = "owner_drawings"
    VENDOR_PAYMENT = "vendor_payment"
    TAX_CHALLAN = "tax_challan"
    COD_OR_GATEWAY_SETTLEMENT = "cod_or_gateway_settlement"
    CASH_WITHDRAWAL = "cash_withdrawal"
    MANUAL_REVIEW = "manual_review"


class BillingSurface(str, Enum):
    SHOPIFY_EMBEDDED_APP = "shopify_embedded_app"
    DIRECT_WEB_B2B = "direct_web_b2b"


class BillingRail(str, Enum):
    SHOPIFY_BILLING_API = "shopify_billing_api"
    RAZORPAY_DIRECT_INR = "razorpay_direct_inr"


class PlanTier(str, Enum):
    TIER_1_SAAS = "tier_1_saas"
    TIER_2_MANAGED = "tier_2_managed"
    TIER_2_PLUS_ROC = "tier_2_plus_roc"
    TIER_2_SCALE = "tier_2_scale"


class PodTaskType(str, Enum):
    MONTHLY_BOOKKEEPING_BANK_RECON = "monthly_bookkeeping_bank_recon"
    GST_RETURN_PREP_GSTR1_3B = "gst_return_prep_gstr1_3b"
    IMS_VENDOR_RECONCILIATION = "ims_vendor_reconciliation"
    TDS_194C_26Q_PREP = "tds_194c_26q_prep"
    REG01_DOC_PREFLIGHT_ASSIST = "reg01_doc_preflight_assist"
    STATUTORY_AUDIT_SIGNOFF = "statutory_audit_signoff"
    UDIN_CERTIFICATE = "udin_certificate"
    ROC_FORM_ATTESTATION = "roc_form_attestation"
    GST_DSC_PROXY_SIGNING = "gst_dsc_proxy_signing"
    MARKETPLACE_STAR_RATING_OR_COMMISSION = "marketplace_star_rating_or_commission"


class BankStatementRow(BaseModel):
    model_config = ConfigDict(frozen=True)

    txn_id: str = Field(..., min_length=1, max_length=64)
    txn_date: date
    narration: str = ""
    utr: str = ""
    debit: Decimal = Field(default=Decimal("0.00"), ge=-MAX_SAFE_MONEY, le=MAX_SAFE_MONEY)
    credit: Decimal = Field(default=Decimal("0.00"), ge=-MAX_SAFE_MONEY, le=MAX_SAFE_MONEY)
    balance: Decimal | None = Field(default=None, ge=-MAX_SAFE_MONEY, le=MAX_SAFE_MONEY)


class ExpectedBankFlow(BaseModel):
    model_config = ConfigDict(frozen=True)

    flow_id: str = Field(..., min_length=1, max_length=64)
    # razorpay_payout | cod_remittance | marketplace_payout | vendor_bill | tax_challan
    flow_kind: str = "razorpay_payout"
    direction: str = "credit"  # credit | debit
    utr: str = ""
    reference: str = ""
    party_name: str = ""
    expected_amount: Decimal = Field(..., ge=-MAX_SAFE_MONEY, le=MAX_SAFE_MONEY)
    expected_date: date | None = None
    # Words a bank prints for the payer, used when the reference numbers do not help.
    party_keywords: tuple[str, ...] = Field(default=(), max_length=10)
    # Foreign currency provenance for AS 11 forex spread matching on vendor bills.
    currency: str = "INR"
    foreign_amount: Decimal = Field(
        default=Decimal("0.00"), ge=Decimal("0.00"), le=MAX_SAFE_MONEY
    )
    # False when the money may rightly be outside this statement (bills, payouts at its edges).
    must_appear: bool = True


class BankSuspenseResolution(BaseModel):
    model_config = ConfigDict(frozen=True)

    txn_id: str = Field(..., min_length=1, max_length=64)
    classification: str = "owner_drawings"  # owner_drawings | vendor_payment | bank_charges
    note: str = ""


class BankGstr2bInvoice(BaseModel):
    model_config = ConfigDict(frozen=True)

    invoice_no: str = Field(..., min_length=1, max_length=64)
    bank_gstin: str = ""
    invoice_date: date | None = None
    taxable_value: Decimal = Field(
        default=Decimal("0.00"), ge=Decimal("0.00"), le=MAX_SAFE_MONEY
    )
    gst_amount: Decimal = Field(..., ge=Decimal("0.00"), le=MAX_SAFE_MONEY)
    reference: str = ""


class BankReconRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    brand_name: str = "Lemon Apparel Studio Pvt. Ltd."
    bank_name: str = "HDFC Bank"
    account_masked: str = "XXXXXX4821"
    rail: BankRailType = BankRailType.CSV_STATEMENT_UPLOAD
    opening_balance: Decimal = Field(
        default=Decimal("0.00"), ge=-MAX_SAFE_MONEY, le=MAX_SAFE_MONEY
    )
    closing_balance: Decimal | None = Field(
        default=None, ge=-MAX_SAFE_MONEY, le=MAX_SAFE_MONEY
    )
    statement_csv: str = ""
    rows: list[BankStatementRow] = Field(default_factory=list, max_length=2000)
    expected_flows: list[ExpectedBankFlow] = Field(default_factory=list, max_length=2000)
    resolutions: list[BankSuspenseResolution] = Field(default_factory=list, max_length=500)
    bank_gstr2b_invoices: list[BankGstr2bInvoice] = Field(default_factory=list, max_length=500)
    provider_host: str = "api.decentro.tech"
    execute_live: bool = False
    persist_audit: bool = True


class BankMatchLine(BaseModel):
    model_config = ConfigDict(frozen=True)

    txn_id: str
    txn_date: date
    narration: str
    utr: str
    debit: Decimal = Field(default=Decimal("0.00"))
    credit: Decimal = Field(default=Decimal("0.00"))
    balance: Decimal | None = None
    status: BankMatchStatus
    matched_flow_id: str = ""
    ledger_account: str = ""
    gst_itc_recovered: Decimal = Field(default=Decimal("0.00"))
    unverified_gst_itc: Decimal = Field(default=Decimal("0.00"))
    fx_gain_loss: Decimal = Field(default=Decimal("0.00"))
    plain_english_note: str = ""


class BankSuspenseSuggestion(BaseModel):
    model_config = ConfigDict(frozen=True)

    txn_id: str
    direction: Literal["debit", "credit"]
    amount_inr: Decimal
    bucket: Literal[
        "bank_charges",
        "owner_drawings",
        "vendor_payment",
        "tax_challan",
        "cod_or_gateway_settlement",
        "cash_withdrawal",
        "manual_review",
    ]
    confidence: Literal["high", "low"]
    winning_probability: Decimal | None = None
    runner_up_probability: Decimal | None = None
    margin: Decimal | None = None
    bank_charge_includes_18pct_gst: bool | None = None
    suggested_ledger_account: str
    suggested_resolution_classification: Literal[
        "owner_drawings", "vendor_payment", "bank_charges"
    ] | None = None
    plain_english_reason: str
    founder_followup: str
    auto_post_allowed: Literal[False] = False
    decision_source: Literal[
        "decisions",
        "offline_fallback",
        "gateway_unavailable",
        "deterministic_mismatch_guard",
    ] = "offline_fallback"
    gateway_unavailable: bool = False

    @model_validator(mode="after")
    def _validate_suggestion_invariants(self) -> "BankSuspenseSuggestion":
        if (
            self.bucket != "bank_charges"
            and self.bank_charge_includes_18pct_gst is not None
        ):
            raise ValueError(
                "bank_charge_includes_18pct_gst is only permitted when "
                "bucket == 'bank_charges'."
            )
        if self.bucket == "manual_review" and self.confidence != "low":
            raise ValueError(
                "manual_review suggestions must have confidence == 'low'."
            )
        return self


class BankReconResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    safe_end_state: SafeEndState
    brand_name: str
    bank_name: str
    rail: BankRailType
    banking_mode: str = "offline_csv_parser"
    provider_host: str = ""
    rows_processed: int = 0
    matched_count: int = 0
    unmatched_suspense_count: int = 0
    missing_expected_credits_count: int = 0
    total_credits_inr: Decimal = Field(default=Decimal("0.00"))
    total_debits_inr: Decimal = Field(default=Decimal("0.00"))
    matched_inflows_inr: Decimal = Field(default=Decimal("0.00"))
    matched_outflows_inr: Decimal = Field(default=Decimal("0.00"))
    unmatched_suspense_inr: Decimal = Field(default=Decimal("0.00"))
    missing_expected_credits_inr: Decimal = Field(default=Decimal("0.00"))
    bank_fee_gst_itc_inr: Decimal = Field(default=Decimal("0.00"))
    bank_fee_unverified_gst_itc_inr: Decimal = Field(default=Decimal("0.00"))
    total_fx_gain_loss_inr: Decimal = Field(default=Decimal("0.00"))
    computed_closing_balance: Decimal = Field(default=Decimal("0.00"))
    vouchers_posted: int = 0
    books_balanced: bool = True
    lines: tuple[BankMatchLine, ...] = ()
    missing_flows: tuple[ExpectedBankFlow, ...] = ()
    trial_balance: tuple[Posting, ...] = ()
    warnings: tuple[str, ...] = ()
    exceptions: tuple[ReconciliationException, ...] = ()
    suspense_suggestions: tuple[BankSuspenseSuggestion, ...] = ()
    plain_english_summary: str = ""


class BankReconRunRecord(BaseModel):
    """Saved bank statement reconciliation run persisted in SQLite."""

    model_config = ConfigDict(frozen=True)

    run_id: str
    company_id: str = "default"
    return_period: str
    bank_name: str
    opening_balance: Decimal = Field(default=Decimal("0.00"))
    closing_balance: Decimal = Field(default=Decimal("0.00"))
    safe_end_state: SafeEndState = SafeEndState.NEEDS_REVIEW
    rows_processed: int = 0
    matched_count: int = 0
    books_balanced: bool = True
    result: BankReconResult | None = None
    created_at: str = ""


class Policy121CheckRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    surface: BillingSurface = BillingSurface.SHOPIFY_EMBEDDED_APP
    plan_tier: PlanTier = PlanTier.TIER_1_SAAS
    billing_rail: BillingRail = BillingRail.SHOPIFY_BILLING_API
    plan_price_inr: Decimal = Field(
        default=Decimal("1499.00"), ge=Decimal("0.00"), le=MAX_SAFE_MONEY
    )
    has_external_razorpay_link: bool = False
    gates_app_features_on_tier2: bool = False
    shopify_partner_under_1m_usd: bool = True


class Policy121CheckResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    safe_end_state: SafeEndState
    compliant: bool
    surface: BillingSurface
    plan_tier: PlanTier
    billing_rail: BillingRail
    billing_fee_rate_pct: Decimal = Field(default=Decimal("0.00"))
    estimated_billing_fee_inr: Decimal = Field(default=Decimal("0.00"))
    gst_treatment: str = ""
    violations: tuple[str, ...] = ()
    exceptions: tuple[ReconciliationException, ...] = ()
    plain_english_summary: str = ""


class PodBrandWorkItem(BaseModel):
    model_config = ConfigDict(frozen=True)

    brand_id: str = Field(..., min_length=1, max_length=32)
    brand_name: str = Field(..., min_length=1, max_length=200)
    entity_type: EntityType = EntityType.PRIVATE_LIMITED
    assigned_gstp: str = ""
    stage_status: str = ""
    unmatched_bank_suspense_inr: Decimal = Field(
        default=Decimal("0.00"), ge=Decimal("0.00"), le=MAX_SAFE_MONEY
    )
    ims_risk_count: int = Field(default=0, ge=0, le=1000)
    director_dsc_pending: bool = False
    escalate_to_ca: bool = False


class GSTPPodRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    pod_name: str = "Jaipur Pod #1 (2-GSTP + 1 Jr + 0.25 QA)"
    standard_tier2_brands: int = Field(default=32, ge=0, le=500)
    scale_multistate_brands: int = Field(default=0, ge=0, le=500)
    tier2_monthly_price_inr: Decimal = Field(
        default=Decimal("5999.00"), ge=Decimal("0.00"), le=MAX_SAFE_MONEY
    )
    assigned_tasks: list[PodTaskType] = Field(
        default_factory=lambda: [
            PodTaskType.MONTHLY_BOOKKEEPING_BANK_RECON,
            PodTaskType.GST_RETURN_PREP_GSTR1_3B,
            PodTaskType.IMS_VENDOR_RECONCILIATION,
            PodTaskType.TDS_194C_26Q_PREP,
        ],
        max_length=20,
    )
    brand_queue: list[PodBrandWorkItem] = Field(default_factory=list, max_length=200)


class GSTPPodEconomics(BaseModel):
    model_config = ConfigDict(frozen=True)

    total_brands: int = 0
    pods_allocated: int = 1
    staffing_stage: str = ""
    gstp_headcount: int = 1
    junior_bookkeeper_headcount: int = 0
    sr_qa_fte: Decimal = Field(default=Decimal("0.00"))
    loaded_pod_payroll_inr: Decimal = Field(default=Decimal("0.00"))
    required_crunch_hours: Decimal = Field(default=Decimal("0.00"))
    available_crunch_hours: Decimal = Field(default=Decimal("0.00"))
    crunch_utilization_pct: Decimal = Field(default=Decimal("0.00"))
    tier2_price_inr: Decimal = Field(default=Decimal("0.00"))
    billing_fee_per_brand_inr: Decimal = Field(default=Decimal("0.00"))
    tech_cogs_per_brand_inr: Decimal = Field(default=Decimal("0.00"))
    labor_cogs_per_brand_inr: Decimal = Field(default=Decimal("0.00"))
    support_cogs_per_brand_inr: Decimal = Field(default=Decimal("0.00"))
    total_cogs_per_brand_inr: Decimal = Field(default=Decimal("0.00"))
    gross_profit_per_brand_inr: Decimal = Field(default=Decimal("0.00"))
    gross_margin_pct: Decimal = Field(default=Decimal("0.00"))


class GSTPPodTaskAuditItem(BaseModel):
    model_config = ConfigDict(frozen=True)

    task: PodTaskType
    allowed_in_gstp_pod: bool
    statutory_authority: str
    escalation_target: str
    plain_english_reason: str


class GSTPPodResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    safe_end_state: SafeEndState
    pod_name: str
    economics: GSTPPodEconomics
    task_audits: tuple[GSTPPodTaskAuditItem, ...] = ()
    brand_queue: tuple[PodBrandWorkItem, ...] = ()
    blocked_tasks_count: int = 0
    pending_action_brands_count: int = 0
    ca_escalated_brands_count: int = 0
    warnings: tuple[str, ...] = ()
    exceptions: tuple[ReconciliationException, ...] = ()
    plain_english_summary: str = ""
