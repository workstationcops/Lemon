import {apiPost, apiUpload, importMarketplaceCsv} from './api';
import {formatInr, plainText} from './constants';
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
      kind: 'bank_csv' | 'marketplace';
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

export interface UploadNotice {
  status: 'success' | 'warning' | 'error';
  title: string;
  message: string;
  /** The file is saved and waits for an answer in To-Do. */
  isInTodo: boolean;
}

/** How to show an upload result. The colour follows the server's result, never the wording. */
export function describeUpload(outcome: RoutedFileOutcome): UploadNotice {
  if (outcome.kind === 'sales_csv_pair_needed') {
    return {
      status: 'warning',
      title: 'Pair this sales file to check it',
      message: `Attached ${outcome.filename}.`,
      isInTodo: false,
    };
  }
  if (outcome.kind === 'unsupported') {
    return {
      status: 'error',
      title: 'Could not read file',
      message: `${outcome.title}: ${outcome.message}`,
      isInTodo: false,
    };
  }
  if (outcome.kind === 'bill' && outcome.bill && outcome.status !== 'success') {
    return {
      status: outcome.status,
      title: 'Bill needs attention',
      message: `${outcome.title}. ${outcome.message}`,
      isInTodo: true,
    };
  }
  return {
    status: outcome.status,
    title: outcome.title,
    message: outcome.message,
    isInTodo: outcome.kind === 'gstr2b' && outcome.status === 'warning',
  };
}

interface GstCreditCheck {
  at_risk_itc_missing_or_mismatch?: string;
  unbooked_only_in_2b_itc?: string;
  whatsapp_nudges?: Array<unknown>;
  exceptions?: Array<{code?: string}>;
}

/** What is still open after a GST credit file was checked; empty when all is matched. */
function gstCreditOpenPoints(recon: GstCreditCheck): string {
  const problems = recon.exceptions ?? [];
  const count = (code: string) => problems.filter((item) => item.code === code).length;
  const reminders = recon.whatsapp_nudges?.length ?? 0;
  const toFix = count('BOOK_BILL_HARD_BLOCKED');
  const toConfirm = count('LATE_SUPPLIER_CREDIT_CONFIRM');
  const points: string[] = [];
  if (reminders > 0) {
    points.push(
      `${reminders} supplier reminder${reminders === 1 ? '' : 's'} (${formatInr(
        recon.at_risk_itc_missing_or_mismatch || '0.00',
      )} at risk)`,
    );
  }
  if (toFix > 0) {
    points.push(`${toFix} bill${toFix === 1 ? '' : 's'} to finish`);
  }
  if (toConfirm > 0) {
    points.push(`${toConfirm} older bill${toConfirm === 1 ? '' : 's'} to confirm`);
  }
  const sentences: string[] = [];
  if (points.length > 0) {
    sentences.push(`Waiting in To-Do: ${points.join(', ')}.`);
  }
  const missingBills = recon.unbooked_only_in_2b_itc || '0.00';
  if (missingBills !== '0.00') {
    sentences.push(`${formatInr(missingBills)} more is for bills you have not added yet.`);
  }
  if (sentences.length === 0 && problems.length > 0) {
    sentences.push('A few entries need a check before filing.');
  }
  return sentences.join(' ');
}

type CsvKind =
  | 'bank'
  | 'shopify'
  | 'shiprocket'
  | 'razorpay'
  | 'amazon_sales'
  | 'flipkart_sales'
  | 'marketplace_payout';

const UNKNOWN_FILE_MESSAGE =
  'Lemon does not know this file. It reads Shopify, Shiprocket, Razorpay, Amazon, Flipkart and bank CSV files, bills, and the GST credit file.';

function splitCells(line: string, delimiter: string): string[] {
  const cells: string[] = [];
  let cell = '';
  let quoted = false;
  for (const char of line) {
    if (char === '"') {
      quoted = !quoted;
    } else if (char === delimiter && !quoted) {
      cells.push(cell);
      cell = '';
    } else {
      cell += char;
    }
  }
  cells.push(cell);
  return cells;
}

/** Same header clean-up as the server parsers: no case, units or punctuation. */
function normalizeHeader(cell: string): string {
  return cell
    .toLowerCase()
    .replace(/\([^)]*\)/g, ' ')
    .replace(/[₹'’\ufeff]/g, ' ')
    .replace(/[_/\-.:*]/g, ' ')
    .replace(/\s+/g, ' ')
    .trim();
}

/** Column names follow the parsers in src/ingest. */
function classifyHeader(cells: string[]): CsvKind | null {
  const keys = new Set(cells.map(normalizeHeader).filter(Boolean));
  const has = (...names: string[]) => names.some((name) => keys.has(name));

  if (
    has('entity id', 'settlement utr') ||
    (has('payment id') && has('amount', 'gross amount') && has('fee', 'gateway fee'))
  ) {
    return 'razorpay';
  }
  if (has('awb code', 'awb', 'waybill', 'channel order id', 'remitted amount')) {
    return 'shiprocket';
  }
  if (
    has('name', 'order id', 'id') &&
    (has('financial status', 'shipping province', 'lineitem name') ||
      (has('taxes') && has('total') && has('created at', 'paid at', 'order date')))
  ) {
    return 'shopify';
  }
  if (
    has('invoice date', 'buyer invoice date') &&
    has(
      'taxable value',
      'tax exclusive gross',
      'principal amount basis',
      'tax exclusive gross amount',
    )
  ) {
    if (has('fsn', 'event type', 'order item id', 'buyer invoice date', 'buyer invoice id')) {
      return 'flipkart_sales';
    }
    if (
      has(
        'tax exclusive gross',
        'transaction type',
        'shipment id',
        'ship from state',
        'ship to state',
        'warehouse id',
      )
    ) {
      return 'amazon_sales';
    }
  }
  if (
    (has('amount type', 'amount description') && has('amount')) ||
    (has('settlement id') && has('transaction type') && has('amount')) ||
    (has('product sales') && has('selling fees', 'fba fees', 'total')) ||
    (has('order id') && has('bank settlement value', 'settlement value'))
  ) {
    return 'marketplace_payout';
  }
  if (
    has(
      'date',
      'txn date',
      'transaction date',
      'trans date',
      'tran date',
      'posting date',
      'post date',
      'value date',
      'value dt',
      'val date',
      'val dt',
    ) &&
    has(
      'debit',
      'debit amt',
      'debit amount',
      'withdrawal',
      'withdrawal amt',
      'withdrawal amount',
      'dr',
      'dr amt',
      'dr amount',
      'credit',
      'credit amt',
      'credit amount',
      'deposit',
      'deposit amt',
      'deposit amount',
      'cr',
      'cr amt',
      'cr amount',
      'amount',
      'txn amount',
      'transaction amount',
      'amt',
      'balance',
      'closing balance',
      'running balance',
      'available balance',
      'bal',
      'closing bal',
    )
  ) {
    return 'bank';
  }
  return null;
}

/** Bank and marketplace files start with title lines, so look further than line one. */
function detectCsvKind(text: string): CsvKind | null {
  for (const line of text.split(/\r?\n/, 40)) {
    for (const delimiter of [',', '\t', ';']) {
      const kind = classifyHeader(splitCells(line, delimiter));
      if (kind) {
        return kind;
      }
    }
  }
  return null;
}

async function routeTableFile(
  file: File,
  text: string,
  kind: CsvKind | null,
  profile: BrandProfile,
): Promise<RoutedFileOutcome> {
  if (kind === 'shopify' || kind === 'shiprocket' || kind === 'razorpay') {
    return {kind: 'sales_csv_pair_needed', slot: kind, filename: file.name, csvText: text};
  }

  if (kind === 'amazon_sales' || kind === 'flipkart_sales') {
    const channelName = kind === 'amazon_sales' ? 'Amazon' : 'Flipkart';
    const res = await importMarketplaceCsv({
      channel: kind === 'amazon_sales' ? 'amazon_in' : 'flipkart',
      tax_report_csv: text,
      brand_name: profile.brand_name || 'My Brand',
    });
    const state = res.data.safe_end_state || res.safeEndState;
    const failed = state === 'hard_integrity_block' || (!res.ok && !res.data.safe_end_state);
    const summary = plainText(res.data.plain_english_summary || res.error)
      .replace(/\bamazon_in\b/g, 'Amazon')
      .replace(' and Dr == Cr books balanced', '');
    return {
      kind: 'marketplace',
      title: failed ? `Could not add your ${channelName} sales` : `Added your ${channelName} sales`,
      message: summary || `Read ${res.data.rows_parsed ?? 0} rows.`,
      status: failed ? 'error' : state === 'auto_verified' ? 'success' : 'warning',
      caDetails: `Rows read: ${res.data.rows_parsed ?? 0}`,
    };
  }

  if (kind === 'marketplace_payout') {
    return {
      kind: 'unsupported',
      title: file.name,
      message: 'Add this payout file in Setup, together with the tax report.',
    };
  }

  if (kind === 'bank') {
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
    if (!res.data.rows_processed && (!res.ok || res.error)) {
      const reason = plainText(res.error) || 'Lemon could not read this bank statement.';
      return {
        kind: 'bank_csv',
        title: `Could not read ${file.name}`,
        message: reason,
        status: 'error',
        caDetails: reason,
      };
    }
    return {
      kind: 'bank_csv',
      title: `Checked bank statement (${file.name})`,
      message:
        plainText(res.data.plain_english_summary) ||
        `Matched ${res.data.matched_count ?? 0} of ${res.data.rows_processed ?? 0} rows.`,
      status:
        res.safeEndState === 'auto_verified'
          ? 'success'
          : res.safeEndState === 'hard_integrity_block'
            ? 'error'
            : 'warning',
      caDetails: `Closing balance: ${formatInr(res.data.computed_closing_balance)}`,
    };
  }

  return {kind: 'unsupported', title: file.name, message: UNKNOWN_FILE_MESSAGE};
}

export async function routeUploadedFile(
  file: File,
  profile: BrandProfile,
): Promise<RoutedFileOutcome> {
  const name = file.name.toLowerCase();

  // 1. CSV / TSV tables, and marketplace reports saved as TXT
  if (/\.(csv|tsv|txt)$/.test(name)) {
    const text = await file.text();
    const kind = detectCsvKind(text);
    const isMarketplace =
      kind === 'amazon_sales' || kind === 'flipkart_sales' || kind === 'marketplace_payout';
    if (!name.endsWith('.txt') || isMarketplace) {
      return routeTableFile(file, text, kind, profile);
    }
  }

  // 2. Purchase Bill (PDF, image, TXT)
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
      caDetails: `Invoice: ${bill.invoice_no || 'Missing'} | GSTIN: ${bill.vendor_gstin || 'Missing'}`,
      bill,
    };
  }

  // 3. GSTR-2B JSON
  if (name.endsWith('.json')) {
    const text = await file.text();
    const res = await apiPost<{
      recon?: {
        safe_claimable_itc_table_4a5?: string;
        at_risk_itc_missing_or_mismatch?: string;
        unbooked_only_in_2b_itc?: string;
        whatsapp_nudges?: Array<unknown>;
        exceptions?: Array<{code?: string}>;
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
    if (!recon || res.data.error) {
      return {
        kind: 'gstr2b',
        title: `Problem with ${file.name}`,
        message:
          res.data.error || res.error || 'Lemon could not read this GST credit file.',
        status: 'error',
        caDetails: recon?.plain_english_summary || res.error || '',
      };
    }
    const safeItc = recon.safe_claimable_itc_table_4a5 || '0.00';
    const openPoints = gstCreditOpenPoints(recon);
    return {
      kind: 'gstr2b',
      title: 'Checked your portal tax credit file',
      message: `${formatInr(safeItc)} is safe to claim. ${openPoints || 'All suppliers matched.'}`,
      status: openPoints ? 'warning' : 'success',
      caDetails: recon.plain_english_summary || 'Reconciled against GSTR-2B JSON.',
    };
  }

  return {
    kind: 'unsupported',
    title: file.name,
    message: UNKNOWN_FILE_MESSAGE,
  };
}
