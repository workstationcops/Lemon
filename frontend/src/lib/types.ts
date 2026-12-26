export type SafeEndState = 'auto_verified' | 'needs_review' | 'hard_integrity_block';

export type EntityType =
  | 'proprietorship'
  | 'partnership'
  | 'llp'
  | 'private_limited'
  | 'opc';

export type NavDestination = 'home' | 'ask' | 'todo' | 'money' | 'setup';
export type MoneyTab = 'this_month' | 'filing' | 'tds';
export type SetupSection =
  | 'business'
  | 'connections'
  | 'uploads'
  | 'ai'
  | 'ca'
  | 'preferences';
export type HelperId =
  | 'price_check'
  | 'invoice'
  | 'ads_software'
  | 'launch'
  | 'portal_copilot'
  | 'scale'
  | 'shopify_check';

/** Autopilot books what the rules settle. Strict asks about the same bills as before. */
export type AutonomyMode = 'autopilot' | 'strict';
export type FxRule = 'official' | 'bill';

export interface BrandProfile {
  brand_id: string;
  brand_name: string;
  brand_gstin: string;
  brand_state: string;
  entity_type: EntityType;
  prior_fy_turnover_inr: string;
  updated_at?: string;
  autonomy_mode?: AutonomyMode;
  fx_rule?: FxRule;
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
  fx_rate_source?: string;
  fx_rate_date?: string | null;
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
  fx_rate_source?: string;
  fx_rate_date?: string | null;
  taxable_value: string;
  cgst: string;
  sgst: string;
  igst: string;
  total_amount: string;
  is_rcm: boolean;
  rcm_kind?: string;
  rcm_igst_payable: string;
  sec_17_5_blocked: boolean;
  eligible_goods_itc: string;
  eligible_services_itc: string;
  blocked_itc: string;
  /** Why Lemon booked it without asking. Empty when you answered, or when it still waits. */
  auto_booked_reason?: string;
  exceptions?: Array<{code?: string; narration?: string}>;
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

export interface ErasePreviewResponse {
  company_names: string[];
  bills: number;
  sales_months: number;
  bank_statements: number;
  marketplace_uploads: number;
  tds_entries: number;
  chat_messages: number;
  logins: string[];
}

export interface EraseResponse {
  status: 'erased';
  backup_name: string;
  still_connected: string[];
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

export interface GSTR2BNearMatchSuggestion {
  supplier_gstin: string;
  supplier_name: string;
  books_invoice_no: string;
  gstr2b_invoice_no: string;
  books_invoice_date?: string | null;
  gstr2b_invoice_date?: string | null;
  date_diff_days: number;
  books_taxable: string;
  gstr2b_taxable: string;
  books_tax: string;
  gstr2b_tax: string;
  taxable_diff: string;
  total_diff: string;
  tax_diff: string;
  probability: string;
  reason: string;
  source_note: string;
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
  near_match_suggestions?: GSTR2BNearMatchSuggestion[];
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

export interface BrowserTaskQuestion {
  question_id: string;
  kind: 'site' | 'action' | 'turn' | 'question' | 'more';
  title: string;
  detail: string;
}

export interface BrowserWebsites {
  always_allowed: string[];
  has_sign_ins: boolean;
}

/** One job Lemon does on a website, from Ask Lemon. */
export interface BrowserTaskView {
  task_id: string;
  goal: string;
  status: 'working' | 'waiting' | 'done' | 'stopped' | 'failed';
  steps: AgentTraceStep[];
  question: BrowserTaskQuestion | null;
  answer: string;
  website: string;
  page_title: string;
  picture_number: number;
  ai_cost_inr: string;
}

/** Where one press of "Connect Gmail" stands. */
export interface GmailSignInState {
  signin_id: string;
  step: 'approve' | 'google' | 'done' | 'stopped';
  url: string;
  code: string;
  email_address: string;
  plain_english_message: string;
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
  /** Inboxes Google signed Lemon out of. */
  needs_sign_in?: GmailAccountInfo[];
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
  datalab_key_saved: boolean;
  datalab_key_preview?: string;
  datalab_enabled?: boolean;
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

export type MarketplaceChannelCode =
  | 'amazon_in'
  | 'flipkart'
  | 'blinkit_b2b_po'
  | 'zepto_b2b_po'
  | 'meesho'
  | 'nykaa';

export interface MarketplaceImportPayload {
  channel: MarketplaceChannelCode;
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
  summaries_by_period?: Record<
    string,
    {
      safe_end_state?: SafeEndState;
      net_gst_sales_total?: string;
      plain_english_summary?: string;
      exceptions?: Array<{narration: string}>;
    }
  >;
  error?: string;
  error_code?: string;
  row?: number | null;
  column?: string;
}

export interface SpreadsheetConversionResponse {
  status?: string;
  filename?: string;
  sheet_name?: string;
  sheet_names?: string[];
  sheet_count?: number;
  row_count?: number;
  col_count?: number;
  csv_text?: string;
  error_code?: string;
  error?: string;
}

export interface BillHistoryEvent {
  event_id: string;
  entity_type: string;
  entity_id: string;
  action: string;
  actor: string;
  detail: string;
  created_at: string;
}

export interface BillHistoryResponse {
  bill_id?: string;
  count?: number;
  events?: BillHistoryEvent[];
  error?: string;
}

/** How well Lemon read the saved bills. */
export interface ReadingRecord {
  bills_read: number;
  bills_corrected: number;
  /** Bills, per detail that was corrected. */
  corrected: Record<string, number>;
  bills_compared: number;
  compared_right: number;
}

export interface BulkApproveBillsResponse {
  status?: string;
  approved_count?: number;
  skipped_count?: number;
  approved_bill_ids?: string[];
  skipped?: Array<{bill_id: string; reason: string}>;
  workspace?: WorkspaceStateResponse;
  error?: string;
}

export interface Gstr2bNearMatchConfirmPayload {
  supplier_gstin: string;
  books_invoice_no: string;
  gstr2b_invoice_no: string;
  decision: 'confirm' | 'dismiss';
  return_period?: string;
  company_id?: string;
}

export interface Gstr2bNearMatchConfirmResponse {
  status?: string;
  vendor_name?: string;
  old_invoice_no?: string;
  new_invoice_no?: string;
  founder_approved?: boolean;
  safe_claimable_itc_table_4a5?: string;
  at_risk_itc_missing_or_mismatch?: string;
  error?: string;
}

export type TdsSectionCode =
  | '194C'
  | '194O'
  | '194H'
  | '194J_TECH'
  | '194J_PROF'
  | '194J_DIRECTOR'
  | '194I_PLANT'
  | '194I_LAND'
  | '194Q'
  | '195';

export type TDSVendorOverviewRow = {
  vendor_key: string;
  vendor_name: string;
  vendor_pan: string;
  pan_missing: boolean;
  threshold_bucket: string;
  section_label: string;
  financial_year: string;
  cumulative_taxable_inr: string;
  cumulative_tds_deducted_inr: string;
  entry_count: number;
  last_invoice_date: string;
  threshold_limit_inr: string;
  threshold_period: 'fy' | 'monthly' | 'single_or_fy' | 'first_rupee' | 'exempt' | 'unsorted';
  threshold_basis_label: string;
  headroom_inr: string;
  utilization_pct: string;
  warning_level: 'safe' | 'approaching' | 'crossed' | 'exempt';
  warning_message: string;
  unlogged_bill_count: number;
  unlogged_taxable_inr: string;
};

export interface TDSPendBillCandidate {
  bill_id: string;
  vendor_name: string;
  vendor_pan: string;
  vendor_gstin: string;
  invoice_no: string;
  invoice_date?: string | null;
  taxable_value: string;
  suggested_section: TdsSectionCode;
  reason: string;
}

export type TDSRegisterEntryRecord = {
  entry_id: string;
  financial_year: string;
  return_period: string;
  quarter: string;
  invoice_date: string;
  invoice_no: string;
  vendor_name: string;
  vendor_pan: string;
  section_enum: TdsSectionCode;
  section_code: string;
  tds_return_form: string;
  applicable_form?: string;
  applicable_section_label?: string;
  invoice_taxable_inr: string;
  tds_rate: string;
  total_tds_payable_inr: string;
  net_payable_to_vendor_inr: string;
  sec_206aa_applied: boolean;
  sec_195_dtaa_review_required: boolean;
  from_bill_id?: string;
  tds_deposit_due_date?: string | null;
  form_26q_due_date?: string | null;
  plain_english_summary: string;
};

export type Challan281Row = {
  financial_year: string;
  deduction_month: string;
  return_period: string;
  major_head_code: string;
  major_head_label: string;
  nature_of_payment_code: string;
  section_code: string;
  tds_return_form: string;
  applicable_form?: string;
  entry_count: number;
  total_taxable_value_inr: string;
  total_tds_payable_inr: string;
  deposit_due_date: string;
};

export interface TDSCaCheck {
  kind: 'foreign' | 'gateway' | 'unsure';
  title: string;
  detail: string;
  vendor_names: string[];
  bill_count: number;
  billed_inr: string;
}

export interface TDSOverviewResponse {
  company_id: string;
  financial_year: string;
  quarter: string;
  available_fys: string[];
  entity_type: EntityType;
  prior_fy_turnover_inr: string;
  sole_prop_exempt: boolean;
  vendor_rows: TDSVendorOverviewRow[];
  entries: TDSRegisterEntryRecord[];
  /** Worked out from saved bills. They follow every edit and Undo, so there is nothing to delete. */
  bill_entries?: TDSRegisterEntryRecord[];
  ca_checks?: TDSCaCheck[];
  challan_281_rows: Challan281Row[];
  candidate_bills: TDSPendBillCandidate[];
  total_taxable_inr: string;
  total_tds_payable_inr: string;
  vendors_approaching_count: number;
  vendors_crossed_count: number;
  sec_206aa_count: number;
  sec_195_review_count: number;
  error?: string;
}

export interface TDSPrePayCheckPayload {
  company_id?: string;
  section: TdsSectionCode;
  vendor_name: string;
  vendor_pan?: string;
  vendor_gstin?: string;
  invoice_no?: string;
  vendor_pan_available?: boolean;
  deductee_type?: 'individual_huf' | 'firm_llp' | 'company' | 'foreign_non_resident';
  invoice_date: string;
  invoice_taxable_inr: string;
  gst_rate?: string;
  sec_195_treaty_rate?: string;
}

export interface TDSPrePayWarningResponse {
  vendor_name: string;
  section: TdsSectionCode;
  financial_year: string;
  prior_fy_spend_inr: string;
  prior_month_spend_inr: string;
  prior_tds_deducted_inr: string;
  new_fy_spend_inr: string;
  threshold_limit_inr: string;
  threshold_basis_label: string;
  headroom_before_inr: string;
  headroom_after_inr: string;
  crosses_threshold_now: boolean;
  already_above_threshold: boolean;
  approaching_threshold: boolean;
  warning_level: 'safe' | 'approaching' | 'crossed' | 'exempt';
  warning_headline: string;
  warning_detail: string;
  saved_bill_count: number;
  saved_bills_inr: string;
  missed_tds_inr: string;
  calculation: {
    safe_end_state: SafeEndState;
    tds_applicable: boolean;
    tds_section: string;
    tds_rate: string;
    tds_amount: string;
    prior_spend_catchup_tds: string;
    total_tds_payable: string;
    gross_invoice_inr: string;
    net_payable_to_vendor: string;
    tds_deposit_due_date?: string | null;
    applicable_form?: string;
    applicable_section_label?: string;
    sec_206aa_applied: boolean;
    sec_195_dtaa_review_required: boolean;
    plain_english_summary: string;
    warnings: string[];
  };
  error?: string;
}

export interface MonthlyCloseStep {
  step_index: number;
  step_number: number;
  key: 'bills' | 'sales' | 'bank' | 'portal_match' | 'ready_for_ca';
  label: string;
  status: 'done' | 'warning' | 'pending' | 'error';
  detail: string;
  action_target:
    | 'money_bills'
    | 'todo'
    | 'setup_banking'
    | 'setup_marketplaces'
    | 'filing_step2'
    | 'filing_step3'
    | 'setup_ca';
  count_pending: number;
}

export interface MonthlyCloseBarState {
  return_period: string;
  period_label: string;
  active_step_index: number;
  completed_steps: number;
  total_steps: number;
  percent_complete: number;
  ready_for_ca: boolean;
  summary_text: string;
  steps: MonthlyCloseStep[];
}

export type MonthlyCashMetricPoint = {
  return_period: string;
  period_label: string;
  short_label: string;
  cash_received_inr: string;
  stuck_cod_inr: string;
  cash_gst_due_inr: string;
  credit_left_inr: string;
  credit_at_risk_inr?: string;
  credit_with_suppliers_inr?: string;
  cash_gst_waiting_inr?: string;
  safe_end_state: SafeEndState;
  has_sales_data: boolean;
  has_bank_recon: boolean;
  has_gstr2b: boolean;
};

export interface MonthlyDashboardResponse {
  company_id: string;
  brand_name: string;
  active_return_period: string;
  active_period_label: string;
  available_periods: string[];
  close_bar: MonthlyCloseBarState;
  current_metrics: MonthlyCashMetricPoint;
  monthly_series: MonthlyCashMetricPoint[];
  /** When GSTR-3B of the month is due; empty without a GST number. */
  gst_due_date?: string | null;
  gst_days_left?: number | null;
  error?: string;
}

export type LiveProviderName = 'shopify' | 'razorpay' | 'shiprocket';

export interface LiveProviderStatus {
  provider: LiveProviderName;
  connected: boolean;
  label: string;
  account_hint: string;
  masked_secret: string;
  auth_mode?: string;
  api_version: string;
  last_synced_at: string;
  offline_blocked: boolean;
}

export interface LiveSyncStatusResponse {
  offline_mode: boolean;
  any_connected: boolean;
  all_connected: boolean;
  providers: LiveProviderStatus[];
  last_sync_summary: string;
  error?: string;
}

export interface LiveSyncProviderOutcome {
  provider: LiveProviderName;
  status: 'synced' | 'skipped_not_connected' | 'offline_blocked' | 'failed';
  records_fetched: number;
  detail: string;
}

export interface LiveSyncMonthResponse {
  safe_end_state?: SafeEndState;
  return_period?: string;
  providers?: LiveSyncProviderOutcome[];
  orders_pulled?: number;
  shipments_pulled?: number;
  settlements_pulled?: number;
  affected_periods?: string[];
  warnings?: string[];
  plain_english_summary?: string;
  error?: string;
}

export type ExternalInvoiceAppCode =
  | 'unicommerce'
  | 'easyecom'
  | 'shopify_invoice_app'
  | 'generic';

export interface ExternalInvoiceMapping {
  order_id: string;
  order_key: string;
  source_app: ExternalInvoiceAppCode;
  invoice_number: string;
  raw_invoice_number: string;
  invoice_date?: string | null;
  credit_note_no: string;
  credit_note_date?: string | null;
  buyer_gstin: string;
  hsn_code: string;
  channel: string;
  invoice_total?: string | null;
  updated_at?: string;
}

export interface ExternalInvoiceImportResponse {
  safe_end_state?: SafeEndState;
  detected_app?: ExternalInvoiceAppCode;
  rows_parsed?: number;
  mappings_saved?: number;
  matched_orders_count?: number;
  unmatched_orders_count?: number;
  total_orders_in_affected_months?: number;
  match_coverage_pct?: string;
  affected_periods?: string[];
  warnings?: string[];
  exceptions?: Array<{code?: string; narration?: string}>;
  plain_english_summary?: string;
  error?: string;
}

export interface VendorMemoryRecord {
  memory_id: string;
  company_id: string;
  vendor_key: string;
  vendor_gstin: string;
  vendor_name: string;
  vendor_name_norm: string;
  friendly_label: string;
  expense_category: string | null;
  claim_credit: boolean;
  rcm_choice: string | null;
  default_hsn_or_sac: string;
  tds_applicable: boolean;
  tds_section: TdsSectionCode | null;
  tds_deductee_type: string | null;
  vendor_pan: string;
  auto_confirm: boolean;
  times_applied: number;
  last_bill_id: string;
  source: 'learned' | 'manual';
  created_at: string;
  updated_at: string;
}

export interface VendorMemoryMatchResponse {
  matched: boolean;
  match_reason: string;
  memory: VendorMemoryRecord | null;
}

export interface SupplierReminderInvoice {
  return_period: string;
  invoice_no: string;
  invoice_date?: string | null;
  issue_status: string;
  stuck_itc: string;
  nudge_count: number;
  last_nudged_at: string;
  last_channel: string;
}

export interface SupplierReminderGroup {
  supplier_key: string;
  vendor_name: string;
  vendor_gstin: string;
  return_periods: string[];
  invoices: SupplierReminderInvoice[];
  invoice_count: number;
  total_stuck_itc: string;
  nudge_status: 'not_nudged' | 'nudged' | 'needs_followup';
  nudge_count: number;
  last_nudged_at: string;
  last_channel: string;
  channels_used: string[];
  whatsapp_message: string;
  wa_me_url: string;
  email_subject: string;
  email_body: string;
  mailto_url: string;
}

export interface BatchVendorRemindersResponse {
  total_suppliers: number;
  total_invoices: number;
  not_nudged_count: number;
  already_nudged_count: number;
  followup_due_count: number;
  total_stuck_itc_inr: string;
  suppliers: SupplierReminderGroup[];
  combined_batch_copy_text: string;
  plain_english_summary: string;
  error?: string;
}

export interface DeadlineNudgeItem {
  nudge_key: string;
  kind: 'tds_7th' | 'gstr1_11th' | 'gstr2b_14th' | 'gstr3b_20th';
  title: string;
  description: string;
  due_date: string;
  days_remaining: number;
  return_period: string;
  severity: 'info' | 'warning';
  action_nav: 'money' | 'todo';
  action_tab: string;
  action_label: string;
  is_dismissed: boolean;
  dismissed_until: string;
  ca_technical_details: string;
}

export interface DeadlineNudgesResponse {
  as_of_date: string;
  window_days: number;
  active_count: number;
  active_nudges: DeadlineNudgeItem[];
  upcoming_schedule: DeadlineNudgeItem[];
  plain_english_summary: string;
  error?: string;
}
