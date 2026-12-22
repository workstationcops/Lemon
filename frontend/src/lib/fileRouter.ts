import {apiPost, apiUpload} from './api';
import {formatInr} from './constants';
import type {BrandProfile, PurchaseBillDraft, PurchaseBillResult} from './types';

export type RoutedFileOutcome =
  | {
      kind: 'bill';
      title: string;
      message: string;
      status: 'success' | 'warning' | 'error';
      caDetails: string;
      bill?: PurchaseBillResult;
    }
  | {
      kind: 'gstr2b';
      title: string;
      message: string;
      status: 'success' | 'warning' | 'error';
      caDetails: string;
    }
  | {
      kind: 'bank_csv';
      title: string;
      message: string;
      status: 'success' | 'warning' | 'error';
      caDetails: string;
    }
  | {
      kind: 'sales_csv_pair_needed';
      slot: 'shopify' | 'shiprocket' | 'razorpay';
      filename: string;
      csvText: string;
    }
  | {
      kind: 'unsupported';
      title: string;
      message: string;
    };

function detectCsvKind(headerLine: string, filename: string): 'bank' | 'shopify' | 'shiprocket' | 'razorpay' {
  const h = headerLine.toLowerCase();
  const fn = filename.toLowerCase();
  if (h.includes('settlement_utr') || h.includes('entity_id') || fn.includes('razorpay')) {
    return 'razorpay';
  }
  if (h.includes('awb code') || h.includes('channel order id') || h.includes('remitted amount') || fn.includes('shiprocket')) {
    return 'shiprocket';
  }
  if (h.includes('financial status') || h.includes('shipping province') || (h.includes('name') && h.includes('taxes')) || fn.includes('shopify')) {
    return 'shopify';
  }
  return 'bank';
}

export async function routeUploadedFile(
  file: File,
  profile: BrandProfile,
): Promise<RoutedFileOutcome> {
  const name = file.name.toLowerCase();

  // 1. Purchase Bill (PDF, image, TXT)
  if (/\.(pdf|png|jpg|jpeg|webp|txt)$/.test(name)) {
    const fd = new FormData();
    fd.append('file', file);
    fd.append('brand_state', profile.brand_state);
    fd.append('brand_gstin', profile.brand_gstin);
    fd.append('save_to_workspace', 'true');
    const res = await apiUpload<PurchaseBillResult & {draft?: PurchaseBillDraft}>('/api/v1/bills/upload', fd);
    if (res.error && !res.data.bill_id) {
      return {
        kind: 'bill',
        title: `Could not read ${file.name}`,
        message: res.error,
        status: 'error',
        caDetails: res.error,
      };
    }
    const bill = res.data;

    const vendor = bill.vendor_name || file.name;
    if (res.safeEndState === 'auto_verified') {
      return {
        kind: 'bill',
        title: `Saved bill from ${vendor}`,
        message: `${formatInr(bill.total_amount)} total added cleanly to your books.`,
        status: 'success',
        caDetails: bill.plain_english_summary,
        bill,
      };
    }
    return {
      kind: 'bill',
      title: `Added ${vendor} to To-Do`,
      message: bill.plain_english_summary || 'Saved in To-Do so you can review one quick detail.',
      status: res.safeEndState === 'hard_integrity_block' ? 'error' : 'warning',
      caDetails: `State: ${res.safeEndState} | Invoice: ${bill.invoice_no || 'Missing'} | GSTIN: ${bill.vendor_gstin || 'Missing'}`,
      bill,
    };
  }

  // 2. GSTR-2B JSON
  if (name.endsWith('.json')) {
    const text = await file.text();
    const res = await apiPost<{
      recon?: {
        safe_claimable_itc_table_4a5?: string;
        at_risk_itc_missing_or_mismatch?: string;
        whatsapp_nudges?: Array<unknown>;
        plain_english_summary?: string;
      };
      error?: string;
    }>('/api/v1/workspace/gstr2b/save', {
      brand_state: profile.brand_state,
      brand_gstin: profile.brand_gstin,
      gstr2b_json: text,
      bills: [],
    });
    const recon = res.data.recon;
    if (!recon && res.error) {
      return {
        kind: 'gstr2b',
        title: `Problem reading ${file.name}`,
        message: res.error,
        status: 'error',
        caDetails: res.error,
      };
    }
    const safeItc = recon?.safe_claimable_itc_table_4a5 || '0.00';
    const atRisk = recon?.at_risk_itc_missing_or_mismatch || '0.00';
    const nudges = recon?.whatsapp_nudges?.length ?? 0;
    return {
      kind: 'gstr2b',
      title: 'Checked your portal tax credit file',
      message: `${formatInr(safeItc)} is safe to claim. ${nudges > 0 ? `${nudges} supplier reminder(s) (${formatInr(atRisk)} at risk) added to To-Do.` : 'All suppliers matched.'}`,
      status: nudges > 0 ? 'warning' : 'success',
      caDetails: recon?.plain_english_summary || 'Reconciled against GSTR-2B JSON.',
    };
  }

  // 3. CSV (Bank vs Sales)
  if (name.endsWith('.csv')) {
    const text = await file.text();
    const firstLine = text.split(/\r?\n/, 1)[0] || '';
    const csvKind = detectCsvKind(firstLine, name);
    if (csvKind === 'bank') {
      const fd = new FormData();
      fd.append('file', file);
      fd.append('brand_name', profile.brand_name);
      fd.append('bank_name', 'Bank Statement');
      const res = await apiUpload<{
        rows_processed?: number;
        matched_count?: number;
        computed_closing_balance?: string;
        plain_english_summary?: string;
      }>('/api/v1/banking/upload-csv', fd);
      if (res.error && !res.data.rows_processed) {
        return {
          kind: 'bank_csv',
          title: `Could not read ${file.name}`,
          message: res.error,
          status: 'error',
          caDetails: res.error,
        };
      }
      return {
        kind: 'bank_csv',
        title: `Checked bank statement (${file.name})`,
        message:
          res.data.plain_english_summary ||
          `Matched ${res.data.matched_count ?? 0} of ${res.data.rows_processed ?? 0} rows.`,
        status: res.safeEndState === 'auto_verified' ? 'success' : 'warning',
        caDetails: `Closing balance: ${formatInr(res.data.computed_closing_balance)} | End state: ${res.safeEndState}`,
      };
    }
    return {
      kind: 'sales_csv_pair_needed',
      slot: csvKind,
      filename: file.name,
      csvText: text,
    };
  }

  return {
    kind: 'unsupported',
    title: `Unsupported file: ${file.name}`,
    message: 'Drop a bill photo (PNG/JPG), PDF, TXT, bank/sales CSV, or GST portal JSON file.',
  };
}
