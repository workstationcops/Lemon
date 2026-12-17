import type {
  AgentTraceStep,
  CAAuditPackDownloadResult,
  OpeningCreditLedgerRecord,
  OpeningCreditLedgerUpdatePayload,
  SafeEndState,
  UnifiedFilingPreparePayload,
  UnifiedFilingPrepareResponse,
} from './types';

export interface ApiResult<T = Record<string, unknown>> {
  ok: boolean;
  status: number;
  safeEndState: SafeEndState;
  data: T;
  error?: string;
}

function unwrapPayload<T>(raw: unknown): {safeEndState: SafeEndState; data: T; error?: string} {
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
    const res = await fetch('/api/v1/security/csrf', {headers: {Accept: 'application/json'}});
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
  const res = await fetch(path, {headers: {Accept: 'application/json'}});
  const raw = await res.json().catch(() => ({}));
  const unwrapped = unwrapPayload<T>(raw);
  return {
    ok: res.ok,
    status: res.status,
    ...unwrapped,
  };
}

export async function apiPost<T = Record<string, unknown>>(
  path: string,
  body: unknown = {},
): Promise<ApiResult<T>> {
  const send = async (token: string) =>
    fetch(path, {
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
  return {
    ok: res.ok,
    status: res.status,
    ...unwrapped,
  };
}

export async function apiPut<T = Record<string, unknown>>(
  path: string,
  body: unknown = {},
): Promise<ApiResult<T>> {
  const send = async (token: string) =>
    fetch(path, {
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
  return {
    ok: res.ok,
    status: res.status,
    ...unwrapped,
  };
}

export async function apiPostRaw<T = Record<string, unknown>>(
  path: string,
  body: unknown = {},
): Promise<ApiResult<T>> {
  const send = async (token: string) =>
    fetch(path, {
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
    const obj = raw as Record<string, unknown>;
    const state =
      (obj.safe_end_state as SafeEndState) || (res.ok ? 'auto_verified' : 'needs_review');
    return {
      ok: res.ok,
      status: res.status,
      safeEndState: state,
      data: obj as T,
      error: typeof obj.error === 'string' ? obj.error : undefined,
    };
  }
  return {
    ok: res.ok,
    status: res.status,
    safeEndState: res.ok ? 'auto_verified' : 'needs_review',
    data: {} as T,
    error: 'Unexpected response from Lemon.',
  };
}

export async function apiDelete<T = Record<string, unknown>>(path: string): Promise<ApiResult<T>> {
  const send = async (token: string) =>
    fetch(path, {
      method: 'DELETE',
      headers: {
        Accept: 'application/json',
        ...(token ? {[CSRF_HEADER]: token} : {}),
      },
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
  return {
    ok: res.ok,
    status: res.status,
    ...unwrapped,
  };
}

export async function apiUpload<T = Record<string, unknown>>(
  path: string,
  formData: FormData,
): Promise<ApiResult<T>> {
  const send = async (token: string) =>
    fetch(path, {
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
  return {
    ok: res.ok,
    status: res.status,
    ...unwrapped,
  };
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
      fetch(path, {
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
    if (!res.ok || !res.body || !ct.includes('text/event-stream')) {
      const raw = await res.json().catch(() => ({}));
      const unwrapped = unwrapPayload<T>(raw);
      if (res.ok && unwrapped.data && typeof unwrapped.data === 'object') {
        handlers.onResult({ok: res.ok, status: res.status, ...unwrapped});
        return;
      }
      const fallback = await apiPost<T>('/api/v1/founder/assist', body);
      handlers.onResult(fallback);
      return;
    }

    const reader = res.body.getReader();
    const decoder = new TextDecoder();
    let buffer = '';
    let gotResult = false;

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
                status:
                  (parsed.status as AgentTraceStep['status']) || 'running',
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

    if (!gotResult) {
      const fallback = await apiPost<T>('/api/v1/founder/assist', body);
      handlers.onResult(fallback);
    }
  } catch {
    const fallback = await apiPost<T>('/api/v1/founder/assist', body);
    handlers.onResult(fallback);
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

export async function downloadCompleteCAAuditPack(
  returnPeriod: string,
  companyId?: string,
): Promise<CAAuditPackDownloadResult> {
  const cleanPeriod = returnPeriod.trim();
  const query = companyId ? `?company_id=${encodeURIComponent(companyId)}` : '';
  const url = `/api/v1/export/ca-audit-pack/${encodeURIComponent(cleanPeriod)}${query}`;
  let res: Response;
  try {
    res = await fetch(url, {headers: {Accept: 'application/zip, application/json'}});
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
