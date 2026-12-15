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
  total_amount: string;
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
  net_gst_sales_total: string;
  rto_credit_notes_total: string;
  cod_pending_total: string;
  weight_discrepancy_total: string;
  bank_received_total: string;
  exceptions_count: number;
  created_at: string;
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
  user_id: string;
  connected_account_id: string;
  email_address: string;
  connected_accounts: GmailAccountInfo[];
  connected_accounts_count: number;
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
