import type {
  AgentTraceStep,
  AIKeyCheckResponse,
  AISettingsUpdatePayload,
  AIStatusResponse,
  AutoBackupsResponse,
  AutonomyMode,
  CAAuditPackDownloadResult,
  CompanyCreatePayload,
  CompanyGSTINCreatePayload,
  CompanyGSTINRecord,
  CompanyRecord,
  CreditChoice,
  CreditChoicesResponse,
  FounderInboxResponse,
  FxQuoteResponse,
  FxRule,
  OpeningCreditLedgerRecord,
  OpeningCreditLedgerUpdatePayload,
  ResetPreviewResponse,
  ErasePreviewResponse,
  EraseResponse,
  SafeEndState,
  SecretDeleteResponse,
  SecretSaveResponse,
  SpreadsheetConversionResponse,
  UnifiedFilingPreparePayload,
  UnifiedFilingPrepareResponse,
  BankReconRunsResponse,
  BillHistoryResponse,
  BulkApproveBillsResponse,
  Gstr2bNearMatchConfirmPayload,
  Gstr2bNearMatchConfirmResponse,
  HsnOverrideSaveResponse,
  HsnOverridesListResponse,
  HsnOverrideUpsertPayload,
  MarketplaceImportPayload,
  MarketplaceImportResponse,
  MarketplaceRunsResponse,
  MonthOverview,
  MonthlyDashboardResponse,
  SalesOrderFix,
  SalesOrdersResponse,
  SalesProductsResponse,
  SalesProductUpdate,
  SalesSaveResult,
  TDSOverviewResponse,
  TDSPrePayCheckPayload,
  TDSPrePayWarningResponse,
  BatchVendorRemindersResponse,
  DeadlineNudgesResponse,
  ExternalInvoiceAppCode,
  ExternalInvoiceImportResponse,
  ExternalInvoiceMapping,
  LiveProviderName,
  LiveSyncMonthResponse,
  LiveSyncStatusResponse,
  VendorMemoryMatchResponse,
  VendorMemoryRecord,
  WorkspaceBackupDownloadResult,
  WorkspaceCompaniesResponse,
  WorkspaceRestoreResponse,
  WorkspaceStateResponse,
  ReadingRecord,
} from './types';
import {lemonFetch} from './booksMark';
import {readableSentence} from './constants';
import {latestRuns} from './marketplaces';

export interface ApiResult<T = Record<string, unknown>> {
  ok: boolean;
  status: number;
  safeEndState: SafeEndState;
  data: T;
  error?: string;
}

function networkErrorResult<T>(message?: string): ApiResult<T> {
  return {
    ok: false,
    status: 0,
    safeEndState: 'hard_integrity_block',
    data: {} as T,
    error:
      message ||
      'Could not reach Lemon right now. Check that the local Lemon server is running and try again.',
  };
}

function httpErrorDetail(status: number): string {
  return `Lemon returned an unexpected error (HTTP ${status}).`;
}

/** Fields that hold sentences for the founder. Values that are calculated or sent back are never here. */
const SENTENCE_FIELD = new RegExp(
  '^(error|narration|plain_reason|pause_reason|rupee_impact_label|plain_english\\w*' +
    '|warnings|validation_errors|mandatory_reasons|orders_excluded_reasons|open_points' +
    '|portal_steps|money_notes|payout_notes|excluded_bill_notes)$',
);

/** Writes amounts and dates in every sentence of an answer the way the screen does. */
function withReadableSentences(value: unknown, isSentence = false): unknown {
  if (typeof value === 'string') {
    return isSentence ? readableSentence(value) : value;
  }
  if (Array.isArray(value)) {
    return value.map((item) => withReadableSentences(item, isSentence));
  }
  if (value && typeof value === 'object') {
    return Object.fromEntries(
      Object.entries(value).map(([key, item]) => [
        key,
        withReadableSentences(item, SENTENCE_FIELD.test(key)),
      ]),
    );
  }
  return value;
}

function unwrapPayload<T>(answer: unknown): {safeEndState: SafeEndState; data: T; error?: string} {
  const raw = withReadableSentences(answer);
  if (raw && typeof raw === 'object') {
    const obj = raw as Record<string, unknown>;
    if ('result' in obj && obj.result && typeof obj.result === 'object') {
      const state = (obj.safe_end_state as SafeEndState) || 'needs_review';
      return {
        safeEndState: state,
        data: obj.result as T,
        error: typeof obj.error === 'string' ? obj.error : undefined,
      };
    }
    const state = (obj.safe_end_state as SafeEndState) || 'auto_verified';
    return {
      safeEndState: state,
      data: raw as T,
      error: typeof obj.error === 'string' ? obj.error : undefined,
    };
  }
  return {
    safeEndState: 'hard_integrity_block',
    data: {} as T,
    error: 'Unexpected response from Lemon.',
  };
}

const CSRF_HEADER = 'X-Lemon-CSRF';
let cachedCsrfToken: string | null = null;

function readMetaCsrfToken(): string {
  if (typeof document === 'undefined') {
    return '';
  }
  const meta = document.querySelector('meta[name="lemon-csrf-token"]');
  return meta?.getAttribute('content')?.trim() || '';
}

async function ensureCsrfToken(forceRefresh = false): Promise<string> {
  if (!forceRefresh && cachedCsrfToken) {
    return cachedCsrfToken;
  }
  if (!forceRefresh) {
    const metaToken = readMetaCsrfToken();
    if (metaToken) {
      cachedCsrfToken = metaToken;
      return metaToken;
    }
  }
  try {
    const res = await lemonFetch('/api/v1/security/csrf', {headers: {Accept: 'application/json'}});
    if (!res.ok) {
      return '';
    }
    const payload = (await res.json().catch(() => ({}))) as Record<string, unknown>;
    const token = typeof payload.csrf_token === 'string' ? payload.csrf_token.trim() : '';
    if (token) {
      cachedCsrfToken = token;
    }
    return token;
  } catch {
    return '';
  }
}

function isCsrfInvalidResponse(res: Response, raw: unknown): boolean {
  return (
    res.status === 403 &&
    Boolean(raw) &&
    typeof raw === 'object' &&
    (raw as Record<string, unknown>).code === 'CSRF_TOKEN_INVALID'
  );
}

export async function apiGet<T = Record<string, unknown>>(path: string): Promise<ApiResult<T>> {
  try {
    const res = await lemonFetch(path, {headers: {Accept: 'application/json'}});
    const raw = await res.json().catch(() => ({}));
    const unwrapped = unwrapPayload<T>(raw);
    const error = !res.ok && !unwrapped.error ? httpErrorDetail(res.status) : unwrapped.error;
    return {
      ok: res.ok,
      status: res.status,
      safeEndState: unwrapped.safeEndState,
      data: unwrapped.data,
      ...(error ? {error} : {}),
    };
  } catch {
    return networkErrorResult<T>();
  }
}

export async function apiPost<T = Record<string, unknown>>(
  path: string,
  body: unknown = {},
): Promise<ApiResult<T>> {
  try {
    const send = async (token: string) =>
      lemonFetch(path, {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          Accept: 'application/json',
          ...(token ? {[CSRF_HEADER]: token} : {}),
        },
        body: JSON.stringify(body),
      });

    let res = await send(await ensureCsrfToken());
    let raw = await res.json().catch(() => ({}));
    if (isCsrfInvalidResponse(res, raw)) {
      const refreshed = await ensureCsrfToken(true);
      if (refreshed) {
        res = await send(refreshed);
        raw = await res.json().catch(() => ({}));
      }
    }
    const unwrapped = unwrapPayload<T>(raw);
    const error = !res.ok && !unwrapped.error ? httpErrorDetail(res.status) : unwrapped.error;
    return {
      ok: res.ok,
      status: res.status,
      safeEndState: unwrapped.safeEndState,
      data: unwrapped.data,
      ...(error ? {error} : {}),
    };
  } catch {
    return networkErrorResult<T>();
  }
}

export async function apiPut<T = Record<string, unknown>>(
  path: string,
  body: unknown = {},
): Promise<ApiResult<T>> {
  try {
    const send = async (token: string) =>
      lemonFetch(path, {
        method: 'PUT',
        headers: {
          'Content-Type': 'application/json',
          Accept: 'application/json',
          ...(token ? {[CSRF_HEADER]: token} : {}),
        },
        body: JSON.stringify(body),
      });

    let res = await send(await ensureCsrfToken());
    let raw = await res.json().catch(() => ({}));
    if (isCsrfInvalidResponse(res, raw)) {
      const refreshed = await ensureCsrfToken(true);
      if (refreshed) {
        res = await send(refreshed);
        raw = await res.json().catch(() => ({}));
      }
    }
    const unwrapped = unwrapPayload<T>(raw);
    const error = !res.ok && !unwrapped.error ? httpErrorDetail(res.status) : unwrapped.error;
    return {
      ok: res.ok,
      status: res.status,
      safeEndState: unwrapped.safeEndState,
      data: unwrapped.data,
      ...(error ? {error} : {}),
    };
  } catch {
    return networkErrorResult<T>();
  }
}

export async function apiPostRaw<T = Record<string, unknown>>(
  path: string,
  body: unknown = {},
): Promise<ApiResult<T>> {
  try {
    const send = async (token: string) =>
      lemonFetch(path, {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          Accept: 'application/json',
          ...(token ? {[CSRF_HEADER]: token} : {}),
        },
        body: JSON.stringify(body),
      });

    let res = await send(await ensureCsrfToken());
    let raw: unknown = await res.json().catch(() => ({}));
    if (isCsrfInvalidResponse(res, raw)) {
      const refreshed = await ensureCsrfToken(true);
      if (refreshed) {
        res = await send(refreshed);
        raw = await res.json().catch(() => ({}));
      }
    }
    if (raw && typeof raw === 'object') {
      const obj = withReadableSentences(raw) as Record<string, unknown>;
      const state =
        (obj.safe_end_state as SafeEndState) || (res.ok ? 'auto_verified' : 'needs_review');
      const error =
        typeof obj.error === 'string'
          ? obj.error
          : !res.ok
            ? httpErrorDetail(res.status)
            : undefined;
      return {
        ok: res.ok,
        status: res.status,
        safeEndState: state,
        data: obj as T,
        ...(error ? {error} : {}),
      };
    }
    return {
      ok: res.ok,
      status: res.status,
      safeEndState: res.ok ? 'auto_verified' : 'needs_review',
      data: {} as T,
      error: res.ok ? 'Unexpected response from Lemon.' : httpErrorDetail(res.status),
    };
  } catch {
    return networkErrorResult<T>();
  }
}

export async function apiDelete<T = Record<string, unknown>>(
  path: string,
  body?: unknown,
): Promise<ApiResult<T>> {
  try {
    const send = async (token: string) =>
      lemonFetch(path, {
        method: 'DELETE',
        headers: {
          Accept: 'application/json',
          ...(body !== undefined ? {'Content-Type': 'application/json'} : {}),
          ...(token ? {[CSRF_HEADER]: token} : {}),
        },
        ...(body !== undefined ? {body: JSON.stringify(body)} : {}),
      });

    let res = await send(await ensureCsrfToken());
    let raw = await res.json().catch(() => ({}));
    if (isCsrfInvalidResponse(res, raw)) {
      const refreshed = await ensureCsrfToken(true);
      if (refreshed) {
        res = await send(refreshed);
        raw = await res.json().catch(() => ({}));
      }
    }
    const unwrapped = unwrapPayload<T>(raw);
    const error = !res.ok && !unwrapped.error ? httpErrorDetail(res.status) : unwrapped.error;
    return {
      ok: res.ok,
      status: res.status,
      safeEndState: unwrapped.safeEndState,
      data: unwrapped.data,
      ...(error ? {error} : {}),
    };
  } catch {
    return networkErrorResult<T>();
  }
}

export async function apiUpload<T = Record<string, unknown>>(
  path: string,
  formData: FormData,
): Promise<ApiResult<T>> {
  try {
    const send = async (token: string) =>
      lemonFetch(path, {
        method: 'POST',
        headers: token ? {[CSRF_HEADER]: token} : {},
        body: formData,
      });

    let res = await send(await ensureCsrfToken());
    let raw = await res.json().catch(() => ({}));
    if (isCsrfInvalidResponse(res, raw)) {
      const refreshed = await ensureCsrfToken(true);
      if (refreshed) {
        res = await send(refreshed);
        raw = await res.json().catch(() => ({}));
      }
    }
    const unwrapped = unwrapPayload<T>(raw);
    const error = !res.ok && !unwrapped.error ? httpErrorDetail(res.status) : unwrapped.error;
    return {
      ok: res.ok,
      status: res.status,
      safeEndState: unwrapped.safeEndState,
      data: unwrapped.data,
      ...(error ? {error} : {}),
    };
  } catch {
    return networkErrorResult<T>();
  }
}

export async function apiPostStream<T = Record<string, unknown>>(
  path: string,
  body: unknown,
  handlers: {
    onStep: (step: AgentTraceStep) => void;
    onResult: (result: ApiResult<T>) => void;
    onError: (message: string) => void;
  },
): Promise<void> {
  try {
    const send = async (token: string) =>
      lemonFetch(path, {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          Accept: 'text/event-stream',
          ...(token ? {[CSRF_HEADER]: token} : {}),
        },
        body: JSON.stringify(body),
      });

    let res = await send(await ensureCsrfToken());
    if (res.status === 403) {
      const errRaw = await res.clone().json().catch(() => ({}));
      if (isCsrfInvalidResponse(res, errRaw)) {
        const refreshed = await ensureCsrfToken(true);
        if (refreshed) {
          res = await send(refreshed);
        }
      }
    }

    const ct = res.headers.get('content-type') || '';
    if (!res.ok) {
      const raw = await res.json().catch(() => ({}));
      const unwrapped = unwrapPayload<T>(raw);
      handlers.onError(
        unwrapped.error || 'Lemon could not complete that request. Please try again.',
      );
      return;
    }
    if (!ct.includes('text/event-stream')) {
      const raw = await res.json().catch(() => ({}));
      const unwrapped = unwrapPayload<T>(raw);
      handlers.onResult({ok: true, status: res.status, ...unwrapped});
      return;
    }
    if (!res.body) {
      handlers.onError('Live stream closed unexpectedly. Check your workspace before resending.');
      return;
    }

    let gotResult = false;
    try {
      const reader = res.body.getReader();
      const decoder = new TextDecoder();
      let buffer = '';

      while (true) {
        const {value, done} = await reader.read();
        if (done) {
          break;
        }
        buffer += decoder.decode(value, {stream: true});
        const events = buffer.split('\n\n');
        buffer = events.pop() ?? '';

        for (const evtBlock of events) {
          const lines = evtBlock.split('\n');
          for (const rawLine of lines) {
            const line = rawLine.trim();
            if (!line.startsWith('data:')) {
              continue;
            }
            const jsonStr = line.slice(5).trim();
            if (!jsonStr) {
              continue;
            }
            try {
              const parsed = JSON.parse(jsonStr) as Record<string, unknown>;
              if (parsed.type === 'step') {
                handlers.onStep({
                  id: String(parsed.id ?? `step-${Date.now()}`),
                  status: (parsed.status as AgentTraceStep['status']) || 'running',
                  title: String(parsed.title ?? ''),
                  detail: parsed.detail ? String(parsed.detail) : undefined,
                });
              } else if (parsed.type === 'result' && parsed.data) {
                gotResult = true;
                const unwrapped = unwrapPayload<T>(parsed.data);
                handlers.onResult({ok: true, status: 200, ...unwrapped});
              } else if (parsed.type === 'error') {
                gotResult = true;
                handlers.onError(String(parsed.error ?? 'Something went wrong.'));
              }
            } catch {
              // Ignore malformed SSE event chunk safely
            }
          }
        }
      }
    } catch {
      if (!gotResult) {
        handlers.onError(
          'The live connection dropped before the reply finished. Check your workspace before resending.',
        );
      }
      return;
    }

    if (!gotResult) {
      handlers.onError(
        'The live connection dropped before the reply finished. Check your workspace before resending.',
      );
    }
  } catch {
    handlers.onError(
      'Could not connect to Lemon while streaming your reply. Check your workspace before trying again.',
    );
  }
}

export function triggerTextDownload(filename: string, content: string, mimeType: string): void {
  const blob = new Blob([content], {type: mimeType});
  const url = URL.createObjectURL(blob);
  const anchor = document.createElement('a');
  anchor.href = url;
  anchor.download = filename;
  document.body.appendChild(anchor);
  anchor.click();
  anchor.remove();
  URL.revokeObjectURL(url);
}

export async function getOpeningCreditLedger(
  returnPeriod: string,
  companyId?: string,
): Promise<ApiResult<OpeningCreditLedgerRecord>> {
  const query = companyId ? `?company_id=${encodeURIComponent(companyId)}` : '';
  return apiGet<OpeningCreditLedgerRecord>(
    `/api/v1/filing/credit-ledger/${encodeURIComponent(returnPeriod)}${query}`,
  );
}

export async function saveOpeningCreditLedger(
  returnPeriod: string,
  payload: OpeningCreditLedgerUpdatePayload,
): Promise<ApiResult<OpeningCreditLedgerRecord>> {
  return apiPut<OpeningCreditLedgerRecord>(
    `/api/v1/filing/credit-ledger/${encodeURIComponent(returnPeriod)}`,
    payload,
  );
}

export async function prepareMonthlyFiling(
  returnPeriod: string,
  payload: UnifiedFilingPreparePayload = {},
): Promise<ApiResult<UnifiedFilingPrepareResponse>> {
  return apiPostRaw<UnifiedFilingPrepareResponse>(
    `/api/v1/filing/prepare/${encodeURIComponent(returnPeriod)}`,
    payload,
  );
}

export async function getCreditChoices(
  returnPeriod: string,
): Promise<ApiResult<CreditChoicesResponse>> {
  return apiGet<CreditChoicesResponse>(
    `/api/v1/filing/credit-choices/${encodeURIComponent(returnPeriod)}`,
  );
}

export async function saveCreditChoice(payload: {
  bill_id: string;
  return_period: string;
  choice: CreditChoice;
}): Promise<ApiResult<{error?: string}>> {
  return apiPost<{error?: string}>('/api/v1/filing/credit-choice', payload);
}

export async function listWorkspaceCompanies(): Promise<ApiResult<WorkspaceCompaniesResponse>> {
  return apiGet<WorkspaceCompaniesResponse>('/api/v1/workspace/companies');
}

export async function createWorkspaceCompany(
  payload: CompanyCreatePayload,
): Promise<ApiResult<{status?: string; company?: CompanyRecord; error?: string}>> {
  return apiPost<{status?: string; company?: CompanyRecord; error?: string}>(
    '/api/v1/workspace/companies',
    payload,
  );
}

export async function activateWorkspaceCompany(
  companyId: string,
): Promise<
  ApiResult<{
    status?: string;
    active_company_id?: string;
    company?: CompanyRecord;
    error?: string;
  }>
> {
  return apiPost<{
    status?: string;
    active_company_id?: string;
    company?: CompanyRecord;
    error?: string;
  }>(
    `/api/v1/workspace/companies/${encodeURIComponent(companyId)}/activate`,
    {},
  );
}

export async function addCompanyGstin(
  companyId: string,
  payload: CompanyGSTINCreatePayload,
): Promise<ApiResult<{status?: string; gstin?: CompanyGSTINRecord; error?: string}>> {
  return apiPost<{status?: string; gstin?: CompanyGSTINRecord; error?: string}>(
    `/api/v1/workspace/companies/${encodeURIComponent(companyId)}/gstins`,
    payload,
  );
}

export async function activateCompanyGstin(
  companyId: string,
  gstinId: string,
): Promise<ApiResult<{status?: string; gstin?: CompanyGSTINRecord; error?: string}>> {
  return apiPost<{status?: string; gstin?: CompanyGSTINRecord; error?: string}>(
    `/api/v1/workspace/companies/${encodeURIComponent(companyId)}/gstins/${encodeURIComponent(gstinId)}/activate`,
    {},
  );
}

export async function leaveSample(): Promise<ApiResult<WorkspaceStateResponse>> {
  return apiPost<WorkspaceStateResponse>('/api/v1/workspace/leave-sample', {});
}

export async function getResetPreview(): Promise<ApiResult<ResetPreviewResponse>> {
  return apiGet<ResetPreviewResponse>('/api/v1/workspace/reset-preview');
}

export async function resetWorkspace(payload: {
  confirm: true;
}): Promise<ApiResult<WorkspaceStateResponse>> {
  return apiPost<WorkspaceStateResponse>('/api/v1/workspace/reset', payload);
}

export async function getErasePreview(): Promise<ApiResult<ErasePreviewResponse>> {
  return apiGet<ErasePreviewResponse>('/api/v1/workspace/erase-preview');
}

export async function eraseEverything(payload: {
  confirm: true;
}): Promise<ApiResult<EraseResponse>> {
  return apiPost<EraseResponse>('/api/v1/workspace/erase', payload);
}

export async function listAutoBackups(): Promise<ApiResult<AutoBackupsResponse>> {
  return apiGet<AutoBackupsResponse>('/api/v1/workspace/backups');
}

export async function restoreAutoBackup(
  name: string,
  payload: {confirm: true},
): Promise<
  ApiResult<{status?: string; workspace?: WorkspaceStateResponse; error?: string}>
> {
  return apiPost<{status?: string; workspace?: WorkspaceStateResponse; error?: string}>(
    `/api/v1/workspace/backups/${encodeURIComponent(name)}/restore`,
    payload,
  );
}

export async function removeSampleEntries(payload: {
  confirm: true;
}): Promise<ApiResult<WorkspaceStateResponse>> {
  return apiPost<WorkspaceStateResponse>('/api/v1/workspace/sample-entries/remove', payload);
}

export async function downloadWorkspaceBackup(
  password = '',
): Promise<WorkspaceBackupDownloadResult> {
  const send = async (token: string) => {
    const headers: Record<string, string> = {
      Accept: 'application/zip, application/json',
      ...(token ? {[CSRF_HEADER]: token} : {}),
    };
    let body: string | undefined;
    if (password) {
      headers['Content-Type'] = 'application/json';
      body = JSON.stringify({password});
    }
    return lemonFetch('/api/v1/workspace/backup', {
      method: 'POST',
      headers,
      ...(body !== undefined ? {body} : {}),
    });
  };

  try {
    let res = await send(await ensureCsrfToken());
    if (res.status === 403) {
      const raw = await res.clone().json().catch(() => ({}));
      if (isCsrfInvalidResponse(res, raw)) {
        const refreshed = await ensureCsrfToken(true);
        if (refreshed) {
          res = await send(refreshed);
        }
      }
    }
    if (!res.ok) {
      const raw = (await res.json().catch(() => ({}))) as Record<string, unknown>;
      return {
        ok: false,
        status: res.status,
        filename: '',
        zipSha256: '',
        dbSha256: '',
        schemaVersion: '',
        error:
          typeof raw.error === 'string' ? raw.error : httpErrorDetail(res.status),
      };
    }
    const disposition = res.headers.get('Content-Disposition') || '';
    const filenameMatch = /filename="?([^";]+)"?/i.exec(disposition);
    const filename = filenameMatch?.[1]?.trim() || 'lemon_backup.zip';
    const zipSha256 = (res.headers.get('X-Lemon-Backup-SHA256') || '').trim();
    const dbSha256 = (res.headers.get('X-Lemon-DB-SHA256') || '').trim();
    const schemaVersion = (res.headers.get('X-Lemon-Schema-Version') || '').trim();
    const encrypted = (res.headers.get('X-Lemon-Encrypted') || '').toLowerCase() === 'true';

    const blob = await res.blob();
    const objectUrl = URL.createObjectURL(blob);
    const anchor = document.createElement('a');
    anchor.href = objectUrl;
    anchor.download = filename;
    document.body.appendChild(anchor);
    anchor.click();
    anchor.remove();
    URL.revokeObjectURL(objectUrl);

    return {
      ok: true,
      status: res.status,
      filename,
      zipSha256,
      dbSha256,
      schemaVersion,
      encrypted,
    };
  } catch {
    return {
      ok: false,
      status: 0,
      filename: '',
      zipSha256: '',
      dbSha256: '',
      schemaVersion: '',
      error: 'Could not reach Lemon to create a workspace backup.',
    };
  }
}

export async function restoreWorkspaceBackup(
  file: File,
  expectedSha256 = '',
  password = '',
): Promise<ApiResult<WorkspaceRestoreResponse>> {
  const formData = new FormData();
  formData.append('file', file);
  if (expectedSha256.trim()) {
    formData.append('expected_sha256', expectedSha256.trim());
  }
  if (password) {
    formData.append('password', password);
  }
  return apiUpload<WorkspaceRestoreResponse>('/api/v1/workspace/restore', formData);
}

export async function downloadCompleteCAAuditPack(
  returnPeriod: string,
  companyId?: string,
): Promise<CAAuditPackDownloadResult> {
  const cleanPeriod = returnPeriod.trim();
  const query = companyId ? `?company_id=${encodeURIComponent(companyId)}` : '';
  const url = `/api/v1/export/ca-audit-pack/${encodeURIComponent(cleanPeriod)}${query}`;
  let res: Response;
  try {
    res = await lemonFetch(url, {headers: {Accept: 'application/zip, application/json'}});
  } catch {
    return {
      ok: false,
      status: 0,
      filename: '',
      sha256: '',
      filesCount: 0,
      safeEndState: 'hard_integrity_block',
      filingReady: false,
      error: 'Could not reach Lemon to build the Complete CA Audit Pack.',
    };
  }
  if (!res.ok) {
    const raw = (await res.json().catch(() => ({}))) as Record<string, unknown>;
    const state = (raw.safe_end_state as SafeEndState) || 'hard_integrity_block';
    return {
      ok: false,
      status: res.status,
      filename: '',
      sha256: '',
      filesCount: 0,
      safeEndState: state,
      filingReady: false,
      error:
        typeof raw.error === 'string'
          ? raw.error
          : 'Could not build the Complete CA Audit Pack ZIP.',
    };
  }
  const disposition = res.headers.get('Content-Disposition') || '';
  const filenameMatch = /filename="?([^";]+)"?/i.exec(disposition);
  const filename =
    filenameMatch?.[1]?.trim() || `lemon_ca_audit_pack_${cleanPeriod}.zip`;
  const sha256 = (res.headers.get('X-Lemon-Audit-Pack-SHA256') || '').trim();
  const filesCount =
    Number.parseInt(res.headers.get('X-Lemon-Audit-Pack-Files') || '0', 10) || 0;
  const safeEndState = (res.headers.get('X-Lemon-Safe-End-State') ||
    'needs_review') as SafeEndState;
  const filingReady =
    (res.headers.get('X-Lemon-Filing-Ready') || 'false').toLowerCase() === 'true';

  const blob = await res.blob();
  const objectUrl = URL.createObjectURL(blob);
  const anchor = document.createElement('a');
  anchor.href = objectUrl;
  anchor.download = filename;
  document.body.appendChild(anchor);
  anchor.click();
  anchor.remove();
  URL.revokeObjectURL(objectUrl);

  return {
    ok: true,
    status: res.status,
    filename,
    sha256,
    filesCount,
    safeEndState,
    filingReady,
  };
}


export async function getAIStatus(): Promise<ApiResult<AIStatusResponse>> {
  return apiGet<AIStatusResponse>('/api/v1/ai/status');
}

export async function updateAISettings(
  payload: AISettingsUpdatePayload,
): Promise<ApiResult<AIStatusResponse>> {
  return apiPost<AIStatusResponse>('/api/v1/ai/settings', payload);
}

export async function checkAIKey(): Promise<ApiResult<AIKeyCheckResponse>> {
  return apiPost<AIKeyCheckResponse>('/api/v1/ai/check-key', {});
}

export async function saveGeminiKey(value: string): Promise<ApiResult<SecretSaveResponse>> {
  return apiPost<SecretSaveResponse>('/api/v1/workspace/secrets', {
    key: 'GEMINI_API_KEY',
    value,
  });
}

export async function deleteGeminiKey(): Promise<ApiResult<SecretDeleteResponse>> {
  return apiDelete<SecretDeleteResponse>('/api/v1/workspace/secrets/GEMINI_API_KEY');
}

/** Tries the key with Datalab first. It is saved only when `ok` is true in the answer. */
export async function saveDatalabKey(value: string): Promise<ApiResult<AIKeyCheckResponse>> {
  return apiPost<AIKeyCheckResponse>('/api/v1/ai/datalab-key', {value});
}

export async function deleteDatalabKey(): Promise<ApiResult<SecretDeleteResponse>> {
  return apiDelete<SecretDeleteResponse>('/api/v1/workspace/secrets/DATALAB_API_KEY');
}

export async function listHsnOverrides(
  companyId?: string,
): Promise<ApiResult<HsnOverridesListResponse>> {
  const query = companyId ? `?company_id=${encodeURIComponent(companyId)}` : '';
  return apiGet<HsnOverridesListResponse>(`/api/v1/hsn/overrides${query}`);
}

export async function saveHsnOverride(
  payload: HsnOverrideUpsertPayload,
): Promise<ApiResult<HsnOverrideSaveResponse>> {
  return apiPost<HsnOverrideSaveResponse>('/api/v1/hsn/overrides', payload);
}

export async function deleteHsnOverride(
  sku: string,
  companyId?: string,
): Promise<ApiResult<{status?: string; sku?: string; error?: string}>> {
  const query = companyId ? `?company_id=${encodeURIComponent(companyId)}` : '';
  return apiDelete<{status?: string; sku?: string; error?: string}>(
    `/api/v1/hsn/overrides/${encodeURIComponent(sku)}${query}`,
  );
}

export async function listSalesOrders(
  returnPeriod: string,
  orderIds: string[],
): Promise<ApiResult<SalesOrdersResponse>> {
  const params = new URLSearchParams({
    return_period: returnPeriod,
    order_ids: orderIds.join(','),
  });
  return apiGet<SalesOrdersResponse>(`/api/v1/workspace/sales/orders?${params.toString()}`);
}

export async function saveSalesOrderFixes(
  fixes: SalesOrderFix[],
): Promise<ApiResult<SalesSaveResult>> {
  return apiPost<SalesSaveResult>('/api/v1/workspace/sales/order-fixes', {fixes});
}

export async function listSalesProducts(
  returnPeriod?: string,
): Promise<ApiResult<SalesProductsResponse>> {
  const query = returnPeriod ? `?return_period=${encodeURIComponent(returnPeriod)}` : '';
  return apiGet<SalesProductsResponse>(`/api/v1/workspace/sales/products${query}`);
}

export async function saveSalesProducts(
  items: SalesProductUpdate[],
): Promise<ApiResult<SalesSaveResult>> {
  return apiPost<SalesSaveResult>('/api/v1/workspace/sales/products', {items});
}

export async function lookupFxRate(
  currency: string,
  asOf?: string,
): Promise<ApiResult<FxQuoteResponse>> {
  const params = new URLSearchParams({currency});
  if (asOf) {
    params.set('as_of', asOf);
  }
  return apiGet<FxQuoteResponse>(`/api/v1/fx/usd-inr?${params.toString()}`);
}

export async function listMarketplaceRuns(
  returnPeriod?: string,
): Promise<ApiResult<MarketplaceRunsResponse>> {
  const query = returnPeriod ? `?return_period=${encodeURIComponent(returnPeriod)}` : '';
  return apiGet<MarketplaceRunsResponse>(`/api/v1/multichannel/runs${query}`);
}

export async function loadMonthOverview(
  period: string,
): Promise<{month: MonthOverview | null; error: string}> {
  const query = `?return_period=${encodeURIComponent(period)}`;
  const [inbox, workspace, marketplaces] = await Promise.all([
    apiGet<FounderInboxResponse>(`/api/v1/founder/inbox${query}`),
    apiGet<WorkspaceStateResponse>(`/api/v1/workspace/state${query}`),
    listMarketplaceRuns(period),
  ]);
  const failed = [inbox, workspace, marketplaces].find((res) => !res.ok);
  if (failed) {
    return {month: null, error: failed.error || 'Could not load this month.'};
  }
  return {
    month: {
      period,
      inbox: inbox.data,
      workspace: workspace.data,
      marketplaces: latestRuns(marketplaces.data.runs ?? []),
    },
    error: '',
  };
}

export async function deleteMarketplaceRun(
  channel: string,
  returnPeriod: string,
): Promise<ApiResult<{status?: string; error?: string}>> {
  return apiDelete<{status?: string; error?: string}>(
    `/api/v1/multichannel/runs/${encodeURIComponent(channel)}/${encodeURIComponent(returnPeriod)}`,
    {confirm: true},
  );
}

export async function importMarketplaceCsv(
  payload: MarketplaceImportPayload,
): Promise<ApiResult<MarketplaceImportResponse>> {
  return apiPost<MarketplaceImportResponse>('/api/v1/multichannel/import-csv', payload);
}

export async function listBankReconRuns(
  returnPeriod?: string,
): Promise<ApiResult<BankReconRunsResponse>> {
  const query = returnPeriod ? `?return_period=${encodeURIComponent(returnPeriod)}` : '';
  return apiGet<BankReconRunsResponse>(`/api/v1/banking/runs${query}`);
}

export async function convertExcelToCsv(
  file: File,
  sheetName?: string,
): Promise<ApiResult<SpreadsheetConversionResponse>> {
  const fd = new FormData();
  fd.append('file', file);
  if (sheetName) {
    fd.append('sheet_name', sheetName);
  }
  return apiUpload<SpreadsheetConversionResponse>('/api/v1/files/spreadsheet-to-csv', fd);
}

/** Take a booked bill out of the books. It goes back to To-Do and Lemon never books it again. */
export async function undoBill(billId: string): Promise<ApiResult<{error?: string}>> {
  return apiPost(`/api/v1/workspace/bills/${encodeURIComponent(billId)}/undo`);
}

export async function saveCompanyRules(rules: {
  autonomy_mode?: AutonomyMode;
  fx_rule?: FxRule;
}): Promise<ApiResult<WorkspaceStateResponse>> {
  return apiPost<WorkspaceStateResponse>('/api/v1/workspace/rules', rules);
}

export async function getReadingRecord(): Promise<ApiResult<ReadingRecord>> {
  return apiGet<ReadingRecord>('/api/v1/workspace/reading-record');
}

export async function getBillHistory(
  billId: string,
): Promise<ApiResult<BillHistoryResponse>> {
  return apiGet<BillHistoryResponse>(
    `/api/v1/workspace/bills/${encodeURIComponent(billId)}/history`,
  );
}

export async function confirmGstr2bNearMatch(
  payload: Gstr2bNearMatchConfirmPayload,
): Promise<ApiResult<Gstr2bNearMatchConfirmResponse>> {
  return apiPost<Gstr2bNearMatchConfirmResponse>(
    '/api/v1/workspace/gstr2b/near-match/confirm',
    payload,
  );
}

export async function getTdsOverview(params?: {
  financialYear?: string;
  quarter?: string;
  companyId?: string;
}): Promise<ApiResult<TDSOverviewResponse>> {
  const qs = new URLSearchParams();
  if (params?.financialYear) qs.set('financial_year', params.financialYear);
  if (params?.quarter) qs.set('quarter', params.quarter);
  if (params?.companyId) qs.set('company_id', params.companyId);
  const query = qs.toString();
  return apiGet<TDSOverviewResponse>(`/api/v1/tds/overview${query ? `?${query}` : ''}`);
}

export async function prePayTdsCheck(
  payload: TDSPrePayCheckPayload,
): Promise<ApiResult<TDSPrePayWarningResponse>> {
  return apiPost<TDSPrePayWarningResponse>('/api/v1/tds/pre-pay-check', payload);
}

export async function recordTdsEntry(
  payload: TDSPrePayCheckPayload & {include_saved_bills?: boolean},
): Promise<
  ApiResult<{
    status?: string;
    safe_end_state?: SafeEndState;
    tds_section?: string;
    plain_english_summary?: string;
    error?: string;
  }>
> {
  return apiPost<{
    status?: string;
    safe_end_state?: SafeEndState;
    tds_section?: string;
    plain_english_summary?: string;
    error?: string;
  }>('/api/v1/tds/register/entries', payload);
}

export async function deleteTdsEntry(
  entryId: string,
  companyId?: string,
): Promise<ApiResult<{status?: string; error?: string}>> {
  const query = companyId ? `?company_id=${encodeURIComponent(companyId)}` : '';
  return apiDelete<{status?: string; error?: string}>(
    `/api/v1/tds/register/entries/${encodeURIComponent(entryId)}${query}`,
  );
}

export async function downloadTdsExportCsv(
  kind: 'challan-281' | 'form-140' | 'form-144' | 'form-26q',
  financialYear: string,
  quarter = '',
  companyId = '',
  returnPeriod = '',
): Promise<{ok: boolean; filename: string; error?: string}> {
  const qs = new URLSearchParams({format: 'csv'});
  if (returnPeriod) qs.set('return_period', returnPeriod);
  if (financialYear) qs.set('financial_year', financialYear);
  if (quarter) qs.set('quarter', quarter);
  if (companyId) qs.set('company_id', companyId);
  try {
    const res = await lemonFetch(`/api/v1/tds/export/${kind}?${qs.toString()}`);
    if (!res.ok) {
      const errBody = await res.json().catch(() => ({}));
      return {
        ok: false,
        filename: '',
        error:
          (typeof errBody.error === 'string' && errBody.error) ||
          `Could not download ${kind} right now.`,
      };
    }
    const text = await res.text();
    const disp = res.headers.get('Content-Disposition') || '';
    const match = disp.match(/filename="([^"]+)"/);
    const filename = match?.[1] || `${kind}_${financialYear || 'all'}.csv`;
    triggerTextDownload(filename, text, 'text/csv; charset=utf-8');
    return {ok: true, filename};
  } catch {
    return {
      ok: false,
      filename: '',
      error: 'Could not reach Lemon right now to download this CSV.',
    };
  }
}

export async function getMonthlyDashboard(
  returnPeriod?: string,
  companyId?: string,
): Promise<ApiResult<MonthlyDashboardResponse>> {
  const qs = new URLSearchParams();
  if (returnPeriod) qs.set('return_period', returnPeriod);
  if (companyId) qs.set('company_id', companyId);
  const query = qs.toString();
  return apiGet<MonthlyDashboardResponse>(
    `/api/v1/workspace/monthly-dashboard${query ? `?${query}` : ''}`,
  );
}

export async function saveManualBill(
  draft: Record<string, unknown>,
  returnPeriod?: string,
): Promise<
  ApiResult<{
    status?: string;
    safe_end_state?: SafeEndState;
    bill?: {bill_id?: string; plain_english_summary?: string; safe_end_state?: SafeEndState};
    error?: string;
  }>
> {
  const body: Record<string, unknown> = {draft};
  if (returnPeriod) {
    body.return_period = returnPeriod;
  }
  return apiPost('/api/v1/workspace/bills/save', body);
}

export async function approveCleanBills(
  billIds?: string[],
): Promise<ApiResult<BulkApproveBillsResponse>> {
  const body: Record<string, unknown> = {};
  if (billIds && billIds.length > 0) {
    body.bill_ids = billIds;
  }
  return apiPost<BulkApproveBillsResponse>('/api/v1/workspace/bills/approve-clean', body);
}

/** One answer for several bills that ask the same question. Lemon looks at each bill again. */
export async function answerSameQuestion(
  billIds: string[],
  questionKey: string,
  answer: string,
): Promise<ApiResult<{booked_bill_ids?: string[]; left_bill_ids?: string[]; error?: string}>> {
  return apiPost('/api/v1/workspace/bills/same-answer', {
    bill_ids: billIds,
    question_key: questionKey,
    answer,
  });
}

export async function getLiveSyncStatus(): Promise<ApiResult<LiveSyncStatusResponse>> {
  return apiGet<LiveSyncStatusResponse>('/api/v1/live-sync/status');
}

export async function saveLiveSyncCredentials(payload: {
  provider: LiveProviderName;
  shop_domain?: string;
  api_version?: string;
  client_id?: string;
  client_secret?: string;
  access_token?: string;
  key_id?: string;
  key_secret?: string;
  email?: string;
  password?: string;
}): Promise<
  ApiResult<{
    status?: string;
    login_checked?: boolean;
    sync_status?: LiveSyncStatusResponse;
    error?: string;
  }>
> {
  return apiPost('/api/v1/live-sync/credentials', payload);
}

export async function deleteLiveSyncCredentials(
  provider: LiveProviderName,
): Promise<ApiResult<{status?: string; sync_status?: LiveSyncStatusResponse; error?: string}>> {
  return apiDelete(`/api/v1/live-sync/credentials/${encodeURIComponent(provider)}`);
}

export async function testLiveSyncProvider(
  provider: LiveProviderName,
): Promise<
  ApiResult<{
    connected?: boolean;
    account_label?: string;
    plain_english_message?: string;
    error?: string;
  }>
> {
  return apiPost(`/api/v1/live-sync/test/${encodeURIComponent(provider)}`, {});
}

export async function pullShopifyCatalogLive(payload: {
  shop_domain?: string;
  api_version?: string;
  tax_mode?: string;
  aato_inr?: string;
  seller_state?: string;
}): Promise<
  ApiResult<{
    shop_domain?: string;
    products_pulled?: number;
    collections_pulled?: number;
    catalog_json?: string;
    audit?: {
      diffs?: Array<{
        diff_id: string;
        sku: string;
        title: string;
        can_apply_via_api: boolean;
        plain_english_title: string;
        plain_english_reason: string;
      }>;
      hsn_suggestions?: Array<{
        sku: string;
        title: string;
        current_hsn: string;
        suggested_hsn: string;
        hsn_description: string;
        gst_rate_pct: string | null;
        confidence: string;
        can_confirm_override: boolean;
        plain_english_explanation: string;
      }>;
      plain_english_summary?: string;
    };
    error?: string;
  }>
> {
  return apiPost('/api/v1/live-sync/shopify/pull-catalog', payload);
}

export async function syncLiveMonth(payload: {
  return_period?: string;
  providers?: LiveProviderName[];
  seller_state?: string;
}): Promise<ApiResult<LiveSyncMonthResponse>> {
  return apiPost<LiveSyncMonthResponse>('/api/v1/live-sync/sync-month', payload);
}

export async function importExternalInvoices(payload: {
  csv_text: string;
  source_app?: ExternalInvoiceAppCode;
  filename?: string;
}): Promise<ApiResult<ExternalInvoiceImportResponse>> {
  return apiPost<ExternalInvoiceImportResponse>(
    '/api/v1/workspace/sales/external-invoices',
    payload,
  );
}

export async function listExternalInvoices(): Promise<
  ApiResult<{count?: number; mappings?: ExternalInvoiceMapping[]; error?: string}>
> {
  return apiGet('/api/v1/workspace/sales/external-invoices');
}

export async function clearExternalInvoices(
  sourceApp?: string,
): Promise<ApiResult<{status?: string; deleted_count?: number; error?: string}>> {
  const qs = sourceApp ? `?source_app=${encodeURIComponent(sourceApp)}` : '';
  return apiDelete(`/api/v1/workspace/sales/external-invoices${qs}`);
}

export async function listVendorMemory(
  query = '',
): Promise<ApiResult<{count?: number; items?: VendorMemoryRecord[]; error?: string}>> {
  const qs = query.trim() ? `?q=${encodeURIComponent(query.trim())}` : '';
  return apiGet(`/api/v1/workspace/vendor-memory${qs}`);
}

export async function matchVendorMemory(
  vendorName: string,
  vendorGstin = '',
): Promise<ApiResult<VendorMemoryMatchResponse>> {
  const params = new URLSearchParams();
  if (vendorName.trim()) params.set('vendor_name', vendorName.trim());
  if (vendorGstin.trim()) params.set('vendor_gstin', vendorGstin.trim());
  return apiGet<VendorMemoryMatchResponse>(
    `/api/v1/workspace/vendor-memory/match?${params.toString()}`,
  );
}

export async function saveVendorMemory(payload: {
  vendor_name: string;
  vendor_gstin?: string;
  friendly_label?: string;
  expense_category?: string | null;
  claim_credit?: boolean;
  rcm_choice?: string | null;
  default_hsn_or_sac?: string;
  tds_applicable?: boolean;
  tds_section?: string | null;
  tds_deductee_type?: string | null;
  vendor_pan?: string;
  auto_confirm?: boolean;
}): Promise<ApiResult<{status?: string; item?: VendorMemoryRecord; error?: string}>> {
  return apiPost('/api/v1/workspace/vendor-memory', payload);
}

export async function deleteVendorMemory(
  memoryId: string,
): Promise<ApiResult<{status?: string; error?: string}>> {
  return apiDelete(`/api/v1/workspace/vendor-memory/${encodeURIComponent(memoryId)}`);
}

export async function getBatchVendorReminders(
  returnPeriod = '',
): Promise<ApiResult<BatchVendorRemindersResponse>> {
  const qs = returnPeriod.trim()
    ? `?return_period=${encodeURIComponent(returnPeriod.trim())}`
    : '';
  return apiGet<BatchVendorRemindersResponse>(
    `/api/v1/workspace/reminders/vendors${qs}`,
  );
}

export async function logVendorNudges(
  items: Array<{
    return_period?: string;
    vendor_gstin?: string;
    vendor_name: string;
    invoice_no: string;
    channel: 'whatsapp' | 'email';
    stuck_itc?: string;
    note?: string;
  }>,
): Promise<
  ApiResult<{
    status?: string;
    logged_count?: number;
    reminders?: BatchVendorRemindersResponse;
    error?: string;
  }>
> {
  return apiPost('/api/v1/workspace/reminders/vendors/log', {items});
}

export async function getDeadlineNudges(): Promise<ApiResult<DeadlineNudgesResponse>> {
  return apiGet<DeadlineNudgesResponse>('/api/v1/workspace/reminders/deadlines');
}

export async function dismissDeadlineNudge(
  nudgeKey: string,
  mode: 'snooze_1d' | 'done_for_month' = 'snooze_1d',
): Promise<ApiResult<{status?: string; dismissed_until?: string; error?: string}>> {
  return apiPost(
    `/api/v1/workspace/reminders/deadlines/${encodeURIComponent(nudgeKey)}/dismiss`,
    {mode},
  );
}
