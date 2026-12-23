export type SafeEndState = 'auto_verified' | 'needs_review' | 'hard_integrity_block';

export type EntityType =
  | 'proprietorship'
  | 'partnership'
  | 'llp'
  | 'private_limited'
  | 'opc';

export type NavDestination = 'ask' | 'todo' | 'money' | 'setup';
export type MoneyTab = 'this_month' | 'filing' | 'helpers';
export type SetupSection = 'business' | 'connections' | 'ca' | 'preferences';
export type HelperId =
  | 'price_check'
  | 'invoice'
  | 'ads_software'
  | 'launch'
  | 'schemes_roc'
  | 'portal_copilot'
  | 'scale';

export interface BrandProfile {
  brand_id: string;
  brand_name: string;
  brand_gstin: string;
  brand_state: string;
  entity_type: EntityType;
  prior_fy_turnover_inr: string;
  updated_at?: string;
}

export interface FounderInboxItem {
  id: string;
  category: 'approval' | 'money_recovery' | 'deadline' | 'setup';
  urgency: 'high' | 'normal';
  title: string;
  plain_reason: string;
  rupee_impact: string | null;
  rupee_impact_label: string;
  action_kind: string;
  action_label: string;
  action_payload: Record<string, unknown>;
  ca_technical_details: string;
}

export interface FounderMonthlySnapshot {
  money_in_inr: string;
  bills_credit_safe_inr: string;
  money_at_risk_inr: string;
  pending_count: number;
  total_bills: number;
  books_balanced: boolean;
  seeded: boolean;
}

export interface FounderInboxResponse {
  safe_end_state: SafeEndState;
  needs_onboarding: boolean;
  headline: string;
  subline: string;
  snapshot: FounderMonthlySnapshot;
  items: FounderInboxItem[];
  brand_profile: BrandProfile;
}

export interface ChatCitation {
  label: string;
  value: string;
  source: string;
}

export interface ChatMessageRecord {
  msg_id: string;
  role: 'user' | 'assistant';
  content: string;
  mode: string;
  citations: ChatCitation[];
  ai_cost_inr: string;
  created_at: string;
}

export interface AgentTraceStep {
  id: string;
  status: 'running' | 'done' | 'skipped' | 'warning';
  title: string;
  detail?: string;
}

export interface FounderAssistResponse {
  safe_end_state: SafeEndState;
  reply: string;
  mode: string;
  citations: ChatCitation[];
  card_type: string;
  card_data: Record<string, unknown>;
  ca_details: string;
  suggested_followups: string[];
  pending_approval_count: number;
}

export interface PurchaseBillDraft {
  bill_id: string;
  source: string;
  filename: string;
  vendor_name: string;
  vendor_gstin: string;
  invoice_no: string;
  invoice_date: string | null;
  place_of_supply: string;
  hsn_or_sac: string;
  description: string;
  currency: string;
  usd_amount: string;
  fx_rate: string;
  taxable_value: string;
  cgst: string;
  sgst: string;
  igst: string;
  other_charges?: string;
  round_off?: string;
  total_amount: string;
  reverse_charge_printed?: boolean | null;
  buyer_gstin_on_bill?: boolean | null;
  claim_credit?: boolean;
  founder_category?: string | null;
  rcm_choice?: string | null;
  confidence: string;
  extractor_mode: string;
  raw_excerpt: string;
  founder_approved: boolean;
}

export interface PurchaseBillResult {
  bill_id: string;
  safe_end_state: SafeEndState;
  posted_to_ledger: boolean;
  founder_approved: boolean;
  source: string;
  filename: string;
  extractor_mode: string;
  confidence: string;
  vendor_name: string;
  vendor_gstin: string;
  vendor_gstin_valid: boolean;
  vendor_state: string;
  invoice_no: string;
  invoice_date: string | null;
  hsn_or_sac: string;
  description: string;
  category: string;
  currency: string;
  usd_amount: string;
  fx_rate: string;
  taxable_value: string;
  cgst: string;
  sgst: string;
  igst: string;
  total_amount: string;
  is_rcm: boolean;
  rcm_igst_payable: string;
  sec_17_5_blocked: boolean;
  eligible_goods_itc: string;
  eligible_services_itc: string;
  blocked_itc: string;
  plain_english_summary: string;
}

export interface StoredPurchaseBill {
  bill_id: string;
  draft: PurchaseBillDraft;
  result: PurchaseBillResult;
  has_document?: boolean;
  updated_at: string;
}

export interface WorkspaceSalesSnapshot {
  run_id: string;
  recon_date: string;
  seller_state: string;
  safe_end_state: SafeEndState;
  /** About the orders of the file, whenever they came back. */
  net_gst_sales_total: string;
  rto_credit_notes_total: string;
  /** The month's orders less what came back in the month. Only set for one month's page. */
  sales_after_returns_total?: string | null;
  cod_pending_total: string;
  weight_discrepancy_total: string;
  bank_received_total: string;
  exceptions_count: number;
  created_at: string;
  return_period?: string;
  company_id?: string;
}

export interface OpeningCreditLedgerRecord {
  company_id: string;
  return_period: string;
  opening_itc_igst: string;
  opening_itc_cgst: string;
  opening_itc_sgst: string;
  updated_at?: string;
}

export interface OpeningCreditLedgerUpdatePayload {
  company_id?: string;
  opening_itc_igst: string;
  opening_itc_cgst: string;
  opening_itc_sgst: string;
}

export interface UnifiedFilingPreparePayload {
  company_id?: string;
  as_of_date?: string;
  auth_mode?: 'dsc_class3' | 'evc_otp';
  opening_itc_igst?: string;
  opening_itc_cgst?: string;
  opening_itc_sgst?: string;
  persist_opening_itc?: boolean;
  nil_return_confirmed?: boolean;
}

export type CreditChoice = '' | 'claim' | 'hold' | 'reject' | 'already_claimed';

export interface CreditChoiceBill {
  bill_id: string;
  vendor_name?: string;
  invoice_no?: string;
  invoice_date?: string;
  gst?: string;
  choice?: CreditChoice;
  in_gst_file?: boolean;
  is_late?: boolean;
  blocked?: boolean;
  needs_fix?: boolean;
}

export interface CreditChoicesResponse {
  return_period?: string;
  has_gst_file?: boolean;
  bills?: CreditChoiceBill[];
  error?: string;
}

export interface FilingSchemaValidation {
  gstr1_valid: boolean;
  gstr3b_valid: boolean;
  gstr1_errors: string[];
  gstr3b_errors: string[];
}

export interface FilingCompiledSources {
  sales_run_id: string;
  gstr2b_run_id: string;
  purchase_bills_count: number;
  excluded_bills_count?: number;
  rcm_bills_count: number;
}

export interface FilingExceptionItem {
  source?: string;
  code?: string;
  severity?: SafeEndState;
  bucket?: string;
  amount_diff?: string;
  narration?: string;
  metadata?: Record<string, unknown>;
}

export interface Gstr3bUtilizationSummary {
  output_igst?: string;
  output_cgst?: string;
  output_sgst?: string;
  rcm_igst_cash_mandatory?: string;
  rcm_cgst_cash_mandatory?: string;
  rcm_sgst_cash_mandatory?: string;
  itc_igst_available?: string;
  itc_cgst_available?: string;
  itc_sgst_available?: string;
  itc_used_on_igst?: string;
  itc_used_on_cgst?: string;
  itc_used_on_sgst?: string;
  cash_payable_igst?: string;
  cash_payable_cgst?: string;
  cash_payable_sgst?: string;
  cash_payable_rcm_igst?: string;
  cash_payable_rcm_cgst?: string;
  cash_payable_rcm_sgst?: string;
  total_cash_payable?: string;
  closing_itc_igst?: string;
  closing_itc_cgst?: string;
  closing_itc_sgst?: string;
  table_4a3_rcm_itc?: string;
  table_4a5_eligible_itc?: string;
  table_4b2_itc_reversal?: string;
  table_4d1_ineligible_itc?: string;
  opening_itc_igst?: string;
  opening_itc_cgst?: string;
  opening_itc_sgst?: string;
  table_4a1_import_goods_itc?: string;
  table_4a2_import_services_itc?: string;
  table_4a4_isd_itc?: string;
}

export interface UnifiedFilingPrepareResponse {
  status?: 'auto_verified' | 'review_draft';
  safe_end_state?: SafeEndState;
  company_id?: string;
  return_period?: string;
  taxpayer_gstin?: string;
  brand_name?: string;
  plain_english_summary?: string;
  compiled_sources?: FilingCompiledSources;
  has_sales_data?: boolean;
  orders_total_count?: number;
  orders_included_count?: number;
  orders_excluded_reasons?: string[];
  excluded_bill_notes?: string[];
  open_points?: string[];
  portal_steps?: string[];
  money_notes?: string[];
  nil_return_confirmed?: boolean;
  is_nil_return?: boolean;
  outward_lines_count?: number;
  credit_notes_count?: number;
  rcm_taxable_value?: string;
  rcm_igst?: string;
  rcm_cgst?: string;
  rcm_sgst?: string;
  opening_credit_ledger?: {igst: string; cgst: string; sgst: string};
  gstr1_payload?: Record<string, unknown>;
  gstr3b_payload?: Record<string, unknown>;
  gstr1_offline_json_text?: string;
  gstr3b_offline_json_text?: string;
  schema_validation?: FilingSchemaValidation;
  gstr1_valid?: boolean;
  gstr3b_valid?: boolean;
  result?: {
    safe_end_state?: SafeEndState;
    is_nil_return?: boolean;
    gstr1a_required?: boolean;
    gstr3b_utilization?: Gstr3bUtilizationSummary;
    auth_routing?: {plain_english_guidance?: string};
    plain_english_summary?: string;
  };
  warnings?: string[];
  exceptions?: FilingExceptionItem[];
  error?: string;
}

export interface CAAuditPackDownloadResult {
  ok: boolean;
  status: number;
  filename: string;
  sha256: string;
  filesCount: number;
  safeEndState: SafeEndState;
  filingReady: boolean;
  error?: string;
}

export interface CompanyRecord {
  company_id: string;
  brand_name: string;
  gstin: string;
  state_code: string;
  entity_type: EntityType;
  prior_fy_turnover_inr: string;
  fy_start_month: number;
  is_active: boolean;
  is_sample: boolean;
  created_at: string;
  updated_at: string;
}

export interface CompanyGSTINRecord {
  gstin_id: string;
  company_id: string;
  gstin: string;
  state_code: string;
  label: string;
  is_primary: boolean;
  created_at: string;
}

export interface WorkspaceCompaniesResponse {
  active_company_id: string;
  companies: CompanyRecord[];
  gstins_by_company: Record<string, CompanyGSTINRecord[]>;
}

export interface CompanyCreatePayload {
  brand_name: string;
  state_code: string;
  gstin?: string;
  entity_type: EntityType;
  prior_fy_turnover_inr?: string;
}

export interface CompanyGSTINCreatePayload {
  gstin: string;
  state_code?: string;
  label: string;
  is_primary?: boolean;
}

export interface WorkspaceBackupDownloadResult {
  ok: boolean;
  status: number;
  filename: string;
  zipSha256: string;
  dbSha256: string;
  schemaVersion: string;
  encrypted?: boolean;
  error?: string;
}

export interface WorkspaceRestoreResponse {
  status?: string;
  restored_db_sha256?: string;
  db_sha256?: string;
  zip_sha256?: string;
  schema_version?: number;
  integrity_check?: string;
  counts?: Record<string, number>;
  needs_password?: boolean;
  error?: string;
}

export interface ResetPreviewResponse {
  company_id?: string;
  company_name: string;
  bills: number;
  bill_files: number;
  sales_months: number;
  gstr2b_runs?: number;
  chat_messages: number;
  tds_entries?: number;
}

export interface AutoBackupRecord {
  name: string;
  reason_code: string;
  reason: string;
  created_at: string;
  size_bytes: number;
}

export interface AutoBackupsResponse {
  backups: AutoBackupRecord[];
}

export interface VendorWhatsAppNudge {
  vendor_name: string;
  vendor_gstin: string;
  invoice_no: string;
  issue_status: string;
  stuck_itc: string;
  whatsapp_message: string;
  wa_me_url: string;
}

export interface WorkspaceGSTR2BSnapshot {
  run_id: string;
  return_period: string;
  recipient_gstin: string;
  safe_end_state: SafeEndState;
  safe_claimable_itc_table_4a5: string;
  rcm_itc_table_4a2?: string;
  rcm_itc_table_4a3: string;
  at_risk_itc_missing_or_mismatch: string;
  ineligible_itc_table_4d1: string;
  unbooked_only_in_2b_itc: string;
  whatsapp_nudges: VendorWhatsAppNudge[];
  plain_english_summary: string;
  created_at: string;
}

export interface Posting {
  account: string;
  dr: string;
  cr: string;
}

export interface WorkspaceStateResponse {
  safe_end_state: SafeEndState;
  seeded: boolean;
  is_sample_company: boolean;
  sample_entries_count: number;
  notice: string;
  active_company_id?: string;
  active_return_period?: string;
  available_return_periods?: string[];
  brand_profile: BrandProfile;
  total_bills: number;
  auto_verified_bills_count: number;
  pending_approval_count: number;
  hard_blocked_bills_count: number;
  verified_goods_itc: string;
  verified_services_itc: string;
  verified_rcm_igst_payable: string;
  pending_review_itc: string;
  blocked_sec_17_5_itc: string;
  books_balanced: boolean;
  trial_balance: Posting[];
  pending_bills: StoredPurchaseBill[];
  verified_bills: StoredPurchaseBill[];
  latest_sales_recon: WorkspaceSalesSnapshot | null;
  latest_gstr2b_recon: WorkspaceGSTR2BSnapshot | null;
  chat_messages: ChatMessageRecord[];
  audit_events: Array<{
    event_id: string;
    entity_type: string;
    action: string;
    detail: string;
    created_at: string;
  }>;
}

export interface GmailAccountInfo {
  connected_account_id: string;
  email_address: string;
  alias: string;
  status: string;
}

export interface GmailConnectionStatus {
  configured: boolean;
  connected: boolean;
  mode: string;
  provider?: string;
  user_id: string;
  connected_account_id: string;
  email_address: string;
  connected_accounts: GmailAccountInfo[];
  connected_accounts_count: number;
  synced_emails_count: number;
  last_sync_at: string;
  plain_english_status: string;
  setup_steps: string[];
  imap_configured?: boolean;
  imap_host?: string;
  imap_email?: string;
  available_providers?: string[];
}

export interface IMAPStatusResponse {
  configured: boolean;
  host: string;
  port: number;
  folder: string;
  email_address: string;
  allowed_hosts: string[];
  synced_emails_count: number;
  last_sync_at: string;
  plain_english_status: string;
  setup_steps: string[];
}

export interface BrowserPlaybookSummary {
  portal_type: string;
  title: string;
  portal_host: string;
  portal_url: string;
  estimated_agency_savings_inr: string;
  govt_fee_note: string;
  hard_human_gates: string[];
  plain_english_summary: string;
}

export interface BrowserPlaybookStep {
  step_index: number;
  step_id: string;
  title: string;
  kind: 'preflight_check' | 'auto_prefill' | 'human_gate';
  status: 'pending' | 'active' | 'waiting_human_gate' | 'completed' | 'blocked';
  portal_url: string;
  human_gate_reason: string;
  plain_english_instruction: string;
  dead_end_tip: string;
  fields_to_fill: Array<{field_key: string; label: string; value: string}>;
}

export interface BrowserSessionState {
  session_id: string;
  safe_end_state: SafeEndState;
  portal_type: string;
  portal_title: string;
  portal_url: string;
  mode: string;
  live_browser_active: boolean;
  session_status: string;
  current_step_index: number;
  total_steps: number;
  waiting_for_human_gate: boolean;
  active_human_gate_reason: string;
  steps: BrowserPlaybookStep[];
  plain_english_summary: string;
}

export interface AIStatusResponse {
  key_saved: boolean;
  key_preview: string;
  enabled: boolean;
  consent_given: boolean;
  consent_outdated: boolean;
  consent_at: string;
  model_label: string;
  monthly_budget_inr: string;
  spent_this_month_inr: string;
  remaining_inr: string;
  month_label: string;
  calls_this_month: number;
  paused: boolean;
  pause_reason: string;
  managed_by_environment: boolean;
  what_is_sent: string[];
}

export interface AISettingsUpdatePayload {
  enabled?: boolean;
  consent?: boolean;
  monthly_budget_inr?: string;
}

export interface AIKeyCheckResponse {
  ok: boolean;
  reason: string;
  message: string;
  model_label: string;
}

export interface SecretSaveResponse {
  status?: string;
  key?: string;
  configured?: boolean;
  masked_preview?: string;
  error?: string;
}

export interface SecretDeleteResponse {
  status?: string;
  key?: string;
  removed?: boolean;
  error?: string;
}

export interface HsnOverrideRecord {
  override_id: string;
  company_id?: string;
  sku: string;
  hsn_code: string;
  description?: string;
  uqc?: string;
  custom_gst_rate?: string | null;
  effective_from?: string | null;
  effective_to?: string | null;
  notes?: string;
  updated_by?: string;
  created_at?: string;
  updated_at?: string;
}

export interface HsnOverrideUpsertPayload {
  sku: string;
  hsn_code: string;
  description?: string;
  uqc?: string;
  custom_gst_rate?: string;
  notes?: string;
  company_id?: string;
}

export interface HsnOverridesListResponse {
  count?: number;
  overrides?: HsnOverrideRecord[];
  error?: string;
}

export interface HsnOverrideSaveResponse {
  status?: string;
  override?: HsnOverrideRecord;
  error?: string;
}

/** sessionStorage key: To-Do asks Setup to scroll to the element with this id. */
export const SETUP_ANCHOR_KEY = 'lemon.setup-anchor';

export type OrderFixKind =
  | 'buyer_state'
  | 'buyer_gstin'
  | 'export_choice'
  | 'zero_gst'
  | 'gst_too_low'
  | 'gst_too_high'
  | 'refund_item';

export type ExportChoice = 'with_tax' | 'without_tax';

export interface SalesOrderItemOption {
  product_key: string;
  title?: string;
  amount?: string;
  /** GST rate the customer was charged; null when Lemon cannot tell. */
  charged_rate_pct?: string | null;
  /** GST rate Lemon knows for the product; null when it has no tax code yet. */
  known_rate_pct?: string | null;
}

export interface SalesOrderRecord {
  order_id: string;
  order_date?: string;
  customer?: string;
  buyer_state?: string;
  shipping_country?: string;
  buyer_gstin?: string;
  total?: string;
  taxes?: string;
  items?: string;
  item_options?: SalesOrderItemOption[];
  refunded_amount?: string;
}

export interface SalesOrdersResponse {
  orders?: SalesOrderRecord[];
  error?: string;
}

export interface SalesOrderFix {
  order_id: string;
  buyer_state?: string;
  buyer_gstin?: string;
  no_buyer_gstin?: boolean;
  export_choice?: ExportChoice;
  zero_gst_confirmed?: boolean;
  gst_in_price?: boolean;
  charged_gst_confirmed?: boolean;
  refund_item?: string;
}

export interface SalesSaveResult {
  status?: string;
  saved_count?: number;
  affected_periods?: string[];
  error?: string;
}

export interface SalesProduct {
  product_key: string;
  sku?: string;
  title?: string;
  orders_count?: number;
  sales_value?: string;
  hsn_code?: string;
  hsn_source?: 'founder' | 'shopify' | 'lemon_guess' | 'missing';
  gst_rate_pct?: string | null;
  needs_code?: boolean;
  min_digits?: number;
}

export interface SalesProductsResponse {
  products?: SalesProduct[];
  needs_code_count?: number;
  min_digits?: number;
  error?: string;
}

export interface SalesProductUpdate {
  product_key: string;
  sku: string;
  title: string;
  hsn_code: string;
  gst_rate_pct?: string;
}

export interface FxQuoteResponse {
  rate: string;
  requested_date: string;
  effective_date: string;
  source_label: string;
  is_live_reference: boolean;
  legal_basis: string;
  error?: string;
}

export interface MarketplaceExceptionItem {
  source?: string;
  code?: string;
  severity?: SafeEndState;
  narration?: string;
}

export interface MarketplaceImportReconciliation {
  net_sales_revenue_inr?: string;
  total_statutory_tcs_inr?: string;
  stock_transfer_value_inr?: string;
  books_balanced?: boolean;
  lines_processed?: number;
}

export interface MarketplaceImportResponse {
  safe_end_state?: SafeEndState;
  channel?: string;
  rows_parsed?: number;
  lines_generated?: unknown[];
  reconciliation?: MarketplaceImportReconciliation | null;
  warnings?: string[];
  exceptions?: MarketplaceExceptionItem[];
  plain_english_summary?: string;
  error?: string;
  affected_periods?: string[];
  invoices_total?: number;
  invoices_included?: number;
  gst_problems?: Array<{code?: string; narration?: string}>;
  payout_notes?: string[];
}

export interface MarketplaceRunRecord {
  run_id: string;
  return_period: string;
  channel: string;
  summary?: {invoices_total?: number; invoices_included?: number};
  created_at?: string;
}

export interface MarketplaceRunsResponse {
  count?: number;
  runs?: MarketplaceRunRecord[];
  error?: string;
}

/** Everything Lemon knows about one selected month. */
export interface MonthOverview {
  period: string;
  inbox: FounderInboxResponse;
  workspace: WorkspaceStateResponse;
  marketplaces: MarketplaceRunRecord[];
}

export interface MarketplaceImportPayload {
  channel: 'amazon_in' | 'flipkart';
  tax_report_csv: string;
  settlement_csv?: string;
  brand_name?: string;
}

export interface BankSavedLine {
  txn_id: string;
  txn_date: string;
  narration: string;
  debit: string;
  credit: string;
  status: string;
  plain_english_note?: string;
}

export interface BankMissingPayout {
  flow_id: string;
  flow_kind: string;
  party_name: string;
  expected_amount: string;
  expected_date?: string | null;
}

/** A saved bank check as listed: only the lines that need a look are kept. */
export interface BankSavedResult {
  plain_english_summary?: string;
  unmatched_suspense_count?: number;
  lines?: BankSavedLine[];
  missing_flows?: BankMissingPayout[];
  suspense_suggestions?: {txn_id: string; bucket: string}[];
}

export interface BankReconRunRecord {
  run_id: string;
  company_id?: string;
  return_period: string;
  bank_name: string;
  opening_balance: string;
  closing_balance: string;
  safe_end_state?: SafeEndState;
  rows_processed?: number;
  matched_count?: number;
  created_at?: string;
  result?: BankSavedResult | null;
}

export interface BankReconRunsResponse {
  count?: number;
  runs?: BankReconRunRecord[];
  error?: string;
}

export interface WorkspaceSalesSaveResponse {
  status?: string;
  safe_end_state?: SafeEndState;
  summary?: {
    net_gst_sales_total?: string;
    cod_pending_total?: string;
    bank_received_total?: string;
    plain_english_summary?: string;
  };
  return_period?: string;
  affected_periods?: string[];
  orders_merged_by_period?: Record<string, number>;
  error?: string;
  error_code?: string;
  row?: number | null;
  column?: string;
}
