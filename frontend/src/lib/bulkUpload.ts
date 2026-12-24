import {
  apiPost,
  apiUpload,
  importExternalInvoices,
  importMarketplaceCsv,
} from './api';
import {formatInr, plainText, readableSentence} from './constants';
import {
  detectCsvKind,
  gstCreditOpenPoints,
  GSTR2B_EXCEL_MESSAGE,
  isExcelFile,
  looksLikeGstr2bExcel,
  readSpreadsheetAsCsv,
  txtTableKind,
  type CsvKind,
  type GstCreditCheck,
} from './fileRouter';
import {filterSupportedBatchFiles} from './folderIntake';
import type {
  BrandProfile,
  BulkUploadCategory,
  BulkUploadItemState,
  MarketplaceChannelCode,
  PurchaseBillDraft,
  PurchaseBillResult,
  WorkspaceSalesSaveResponse,
} from './types';

interface ClassifiedEntry {
  id: string;
  file: File;
  role: 'bill' | 'gstr2b' | 'table' | 'skip';
  csvKind?: CsvKind | null;
  csvText?: string;
  sheetName?: string;
  sheetCount?: number;
  category: BulkUploadCategory;
  error?: string;
}

function categoryForCsvKind(kind: CsvKind | null, filename: string): BulkUploadCategory {
  if (kind === 'shopify') return 'Shopify sales';
  if (kind === 'shiprocket' || kind === 'razorpay') return 'Courier & payouts';
  if (kind === 'amazon_sales') return 'Amazon sales';
  if (kind === 'flipkart_sales') return 'Flipkart sales';
  if (kind === 'blinkit_sales') return 'Blinkit sales';
  if (kind === 'zepto_sales') return 'Zepto sales';
  if (kind === 'meesho_sales') return 'Meesho sales';
  if (kind === 'nykaa_sales') return 'Nykaa sales';
  if (kind === 'external_invoices') return 'Invoice app file';
  if (kind === 'bank') return 'Bank statement';
  if (kind === 'marketplace_payout') {
    const low = filename.toLowerCase();
    if (low.includes('amazon') || low.includes('mtr')) return 'Amazon sales';
    if (low.includes('flipkart')) return 'Flipkart sales';
    if (low.includes('blinkit')) return 'Blinkit sales';
    if (low.includes('zepto')) return 'Zepto sales';
    if (low.includes('meesho')) return 'Meesho sales';
    if (low.includes('nykaa')) return 'Nykaa sales';
    return 'Courier & payouts';
  }
  return 'Skipped';
}

function guessPayoutChannel(
  filename: string,
  csvText: string,
): MarketplaceChannelCode | null {
  const lowName = filename.toLowerCase();
  if (lowName.includes('amazon')) return 'amazon_in';
  if (lowName.includes('flipkart')) return 'flipkart';
  if (lowName.includes('blinkit')) return 'blinkit_b2b_po';
  if (lowName.includes('zepto')) return 'zepto_b2b_po';
  if (lowName.includes('meesho')) return 'meesho';
  if (lowName.includes('nykaa')) return 'nykaa';
  const head = csvText.slice(0, 1200).toLowerCase();
  if (head.includes('meesho') || (/sub[ _]order/.test(head) && head.includes('final settlement'))) {
    return 'meesho';
  }
  if (head.includes('blinkit') || head.includes('hands on trades')) return 'blinkit_b2b_po';
  if (head.includes('zepto') || head.includes('kiranakart')) return 'zepto_b2b_po';
  if (head.includes('nykaa')) return 'nykaa';
  if (head.includes('bank settlement value') || head.includes('settlement value')) {
    return 'flipkart';
  }
  if (head.includes('amount-type') || head.includes('amount description') || head.includes('fba fees')) {
    return 'amazon_in';
  }
  return null;
}

export interface BulkUploadSummary {
  items: BulkUploadItemState[];
  totalCount: number;
  successCount: number;
  warningCount: number;
  errorCount: number;
  todoCount: number;
}

function summarize(items: BulkUploadItemState[]): BulkUploadSummary {
  let successCount = 0;
  let warningCount = 0;
  let errorCount = 0;
  let todoCount = 0;
  for (const item of items) {
    if (item.status === 'success') successCount += 1;
    else if (item.status === 'warning') warningCount += 1;
    else if (item.status === 'error') errorCount += 1;
    if (item.isInTodo) todoCount += 1;
  }
  return {
    items,
    totalCount: items.length,
    successCount,
    warningCount,
    errorCount,
    todoCount,
  };
}

/**
 * Classify, auto-pair, and process a batch of mixed files in safe dependency order:
 * 1) Purchase bills -> 2) Shopify / Amazon / Flipkart sales -> 3) Bank statements -> 4) GSTR-2B.
 */
export async function runBulkUploadBatch(
  rawFiles: File[],
  profile: BrandProfile,
  onProgress: (snapshot: BulkUploadSummary) => void,
): Promise<BulkUploadSummary> {
  const {supported, skipped, truncatedCount} = filterSupportedBatchFiles(rawFiles);
  const nowTag = Date.now();

  const entries: ClassifiedEntry[] = [];
  const states: BulkUploadItemState[] = [];
  const stateIndex = new Map<string, number>();

  function pushState(state: BulkUploadItemState) {
    stateIndex.set(state.id, states.length);
    states.push(state);
  }

  /** One file that goes wrong must never stop the others. */
  async function guarded(id: string, work: () => Promise<void>) {
    try {
      await work();
    } catch {
      updateState(id, {
        status: 'error',
        summary: 'Lemon could not read this file. Try adding it again on its own.',
      });
    }
  }

  function updateState(id: string, patch: Partial<BulkUploadItemState>) {
    const idx = stateIndex.get(id);
    if (idx === undefined) return;
    states[idx] = {...states[idx], ...patch};
    onProgress(summarize([...states]));
  }

  supported.forEach((file, idx) => {
    const id = `bulk-${nowTag}-${idx}`;
    const name = file.name.toLowerCase();
    let initialCategory: BulkUploadCategory = 'Purchase bill';
    if (name.endsWith('.json')) initialCategory = 'GST credit file';
    else if (/\.(csv|tsv|xlsx?)$/.test(name)) initialCategory = 'Bank statement';
    entries.push({id, file, role: 'skip', category: initialCategory});
    pushState({
      id,
      filename: file.name,
      category: initialCategory,
      status: 'queued',
      summary: 'Waiting to sort…',
    });
  });

  skipped.forEach((file, idx) => {
    const id = `skip-${nowTag}-${idx}`;
    pushState({
      id,
      filename: file.name,
      category: 'Skipped',
      status: 'error',
      summary: file.name.toLowerCase().endsWith('.zip')
        ? 'Unzip it first, then drop the folder here.'
        : 'Lemon does not read this kind of file.',
    });
  });

  if (truncatedCount > 0) {
    const id = `trunc-${nowTag}`;
    pushState({
      id,
      filename: truncatedCount === 1 ? '1 more file' : `${truncatedCount} more files`,
      category: 'Skipped',
      status: 'warning',
      summary: 'Lemon takes 100 files at a time. Drop the rest next.',
    });
  }

  onProgress(summarize([...states]));

  // Phase 1: Classify every supported file
  async function classify(entry: ClassifiedEntry) {
    const name = entry.file.name.toLowerCase();
    if (name.endsWith('.json')) {
      entry.role = 'gstr2b';
      entry.category = 'GST credit file';
      updateState(entry.id, {category: 'GST credit file', summary: 'Ready to match suppliers.'});
      return;
    }

    const isTxt = name.endsWith('.txt');
    const isTable = isExcelFile(name) || /\.(csv|tsv)$/.test(name);
    if (!isTable && !isTxt) {
      entry.role = 'bill';
      entry.category = 'Purchase bill';
      updateState(entry.id, {category: 'Purchase bill', summary: 'Ready to read bill.'});
      return;
    }

    updateState(entry.id, {status: 'working', summary: 'Reading columns…'});
    const conv = await readSpreadsheetAsCsv(entry.file);
    if (!conv.ok) {
      entry.category = 'Skipped';
      updateState(entry.id, {
        category: 'Skipped',
        status: 'error',
        summary: conv.error || 'Could not read spreadsheet.',
      });
      return;
    }
    const kind = isTxt
      ? txtTableKind(conv.csvText, entry.file.name)
      : detectCsvKind(conv.csvText, entry.file.name);
    if (isTxt && !kind) {
      entry.role = 'bill';
      entry.category = 'Purchase bill';
      updateState(entry.id, {
        category: 'Purchase bill',
        status: 'queued',
        summary: 'Ready to read bill.',
      });
      return;
    }
    const sheetNote =
      conv.sheetName && (conv.sheetCount ?? 1) > 1 ? `Sheet: ${conv.sheetName}` : undefined;
    const isGstr2bExcel =
      kind !== 'bank' && looksLikeGstr2bExcel(conv.csvText, entry.file.name);
    if (!kind || isGstr2bExcel) {
      entry.category = isGstr2bExcel ? 'GST credit file' : 'Skipped';
      updateState(entry.id, {
        category: entry.category,
        status: 'error',
        sheetNote,
        summary: isGstr2bExcel
          ? GSTR2B_EXCEL_MESSAGE
          : 'Lemon does not know the columns in this file.',
      });
      return;
    }
    entry.role = 'table';
    entry.csvKind = kind;
    entry.csvText = conv.csvText;
    entry.sheetName = conv.sheetName;
    entry.sheetCount = conv.sheetCount;
    entry.category = categoryForCsvKind(kind, entry.file.name);
    updateState(entry.id, {
      category: entry.category,
      status: 'queued',
      sheetNote,
      summary: 'Queued in order…',
    });
  }
  for (const entry of entries) {
    await guarded(entry.id, () => classify(entry));
  }

  // Phase 2: Run Purchase Bills (concurrency 2)
  const bills = entries.filter((e) => e.role === 'bill');
  let billCursor = 0;
  async function billWorker() {
    while (billCursor < bills.length) {
      const current = bills[billCursor];
      billCursor += 1;
      await guarded(current.id, () => readBill(current));
    }
  }
  async function readBill(current: ClassifiedEntry) {
    updateState(current.id, {status: 'working', summary: 'Reading bill…'});
    const fd = new FormData();
    fd.append('file', current.file);
    fd.append('brand_state', profile.brand_state);
    fd.append('brand_gstin', profile.brand_gstin);
    fd.append('save_to_workspace', 'true');
    const res = await apiUpload<PurchaseBillResult & {draft?: PurchaseBillDraft}>(
      '/api/v1/bills/upload',
      fd,
    );
    if (res.error && !res.data.bill_id) {
      updateState(current.id, {
        status: 'error',
        summary: res.error,
      });
      return;
    }
    const vendor = res.data.vendor_name || current.file.name;
    if (res.safeEndState === 'auto_verified') {
      updateState(current.id, {
        status: 'success',
        summary: `${vendor} · ${formatInr(res.data.total_amount)} saved cleanly.`,
      });
    } else {
      updateState(current.id, {
        status: 'warning',
        isInTodo: true,
        summary: `${vendor} added to To-Do for a quick check.`,
      });
    }
  }
  await Promise.all([billWorker(), billWorker()]);

  // Phase 3: Save every Shopify / courier / payout file. Lemon merges them by order number,
  // so files for several months, or two exports that overlap, all count once.
  const tables = entries.filter((e) => e.role === 'table');
  const shopifyFiles = tables.filter((e) => e.csvKind === 'shopify');
  const shiprocketFiles = tables.filter((e) => e.csvKind === 'shiprocket');
  const razorpayFiles = tables.filter((e) => e.csvKind === 'razorpay');
  const salesSteps: Array<{
    shopify?: ClassifiedEntry;
    ship?: ClassifiedEntry;
    rzp?: ClassifiedEntry;
  }> = [];
  // Orders first, and the last orders file goes together with the first payout files.
  shopifyFiles.slice(0, -1).forEach((shopify) => salesSteps.push({shopify}));
  const firstPair = {
    shopify: shopifyFiles[shopifyFiles.length - 1],
    ship: shiprocketFiles[0],
    rzp: razorpayFiles[0],
  };
  if (firstPair.shopify || firstPair.ship || firstPair.rzp) salesSteps.push(firstPair);
  shiprocketFiles.slice(1).forEach((ship) => salesSteps.push({ship}));
  razorpayFiles.slice(1).forEach((rzp) => salesSteps.push({rzp}));

  // A month saved early in the batch can be finished by a later file, so files are marked last.
  const monthState = new Map<string, {state: string; text: string}>();
  const savedSales: Array<{group: ClassifiedEntry[]; months: string[]}> = [];
  for (const step of salesSteps) {
    const group = [step.shopify, step.ship, step.rzp].filter((x): x is ClassifiedEntry =>
      Boolean(x),
    );
    await guarded(group[0].id, async () => {
      group.forEach((g) =>
        updateState(g.id, {
          status: 'working',
          summary:
            group.length > 1
              ? `Matching together (${group.length} sales files)…`
              : 'Saving sales…',
        }),
      );
      const res = await apiPost<WorkspaceSalesSaveResponse>('/api/v1/workspace/sales/save', {
        seller_state: profile.brand_state,
        shopify_csv: step.shopify?.csvText || '',
        shiprocket_csv: step.ship?.csvText || '',
        razorpay_csv: step.rzp?.csvText || '',
      });
      if (!res.data.summary) {
        const reason = step.shopify
          ? plainText(res.error) || 'Could not save this sales file.'
          : 'Add your Shopify orders first, then this file can be matched to them.';
        group.forEach((g) => updateState(g.id, {status: 'error', summary: reason}));
        return;
      }
      const months = Object.keys(res.data.summaries_by_period || {});
      for (const month of months) {
        const monthSummary = res.data.summaries_by_period?.[month];
        const reasons = monthSummary?.exceptions ?? [];
        monthState.set(month, {
          state: monthSummary?.safe_end_state || 'needs_review',
          text:
            plainText(monthSummary?.plain_english_summary) ||
            [
              `Net sales ${formatInr(monthSummary?.net_gst_sales_total)}.`,
              readableSentence(reasons[0]?.narration || ''),
              reasons.length > 1 ? `${reasons.length - 1} more in To-Do.` : '',
            ]
              .filter(Boolean)
              .join(' '),
        });
      }
      savedSales.push({group, months});
    });
  }
  for (const {group, months} of savedSales) {
    const open = months.find((month) => monthState.get(month)?.state !== 'auto_verified');
    const shown = monthState.get(open || months[months.length - 1]);
    group.forEach((g, i) =>
      updateState(g.id, {
        // The first file says what is open. The others were matched to it, so they are done.
        status: open && i === 0 ? 'warning' : 'success',
        isInTodo: Boolean(open) && i === 0,
        summary: i === 0 ? shown?.text || 'Saved.' : `Matched with ${group[0].file.name}.`,
      }),
    );
  }

  // Phase 3b: Apply any external GST invoice app files (Unicommerce / EasyEcom / Shopify invoice app)
  async function applyInvoiceNumbers(extEntry: ClassifiedEntry) {
    updateState(extEntry.id, {status: 'working', summary: 'Matching GST invoice numbers…'});
    const res = await importExternalInvoices({
      csv_text: extEntry.csvText || '',
      filename: extEntry.file.name,
    });
    const state = res.data.safe_end_state || res.safeEndState;
    const failed = state === 'hard_integrity_block' || (!res.ok && !res.data.safe_end_state);
    updateState(extEntry.id, {
      status: failed ? 'error' : state === 'auto_verified' ? 'success' : 'warning',
      summary:
        plainText(res.data.plain_english_summary || res.error) ||
        `Matched ${res.data.matched_orders_count ?? 0} invoice numbers.`,
    });
  }
  for (const extEntry of tables.filter((e) => e.csvKind === 'external_invoices')) {
    await guarded(extEntry.id, () => applyInvoiceNumbers(extEntry));
  }

  // Phase 4: Auto-pair & run Amazon, Flipkart, Blinkit, Zepto, Meesho & Nykaa reports
  const payouts = tables.filter((e) => e.csvKind === 'marketplace_payout');
  const usedPayoutIds = new Set<string>();

  async function runMarketplaceGroup(
    channel: MarketplaceChannelCode,
    channelName: string,
    salesEntries: ClassifiedEntry[],
  ) {
    if (salesEntries.length === 0) return;
    const ownPayouts = payouts.filter(
      (p) => guessPayoutChannel(p.file.name, p.csvText || '') === channel,
    );
    ownPayouts.forEach((p) => usedPayoutIds.add(p.id));

    // Sales reports and payouts go in pairs. A payout left over goes with the last report,
    // which is saved again with the same invoices.
    for (let i = 0; i < Math.max(salesEntries.length, ownPayouts.length); i += 1) {
      const salesEntry = salesEntries[Math.min(i, salesEntries.length - 1)];
      const payoutEntry = ownPayouts[i];
      updateState(salesEntry.id, {
        status: 'working',
        summary: payoutEntry
          ? `Importing ${channelName} sales + payout…`
          : `Importing ${channelName} sales…`,
      });
      if (payoutEntry) {
        updateState(payoutEntry.id, {
          status: 'working',
          summary: `Matching with ${salesEntry.file.name}…`,
        });
      }
      const res = await importMarketplaceCsv({
        channel,
        tax_report_csv: salesEntry.csvText || '',
        settlement_csv: payoutEntry?.csvText || '',
        brand_name: profile.brand_name || 'My Brand',
      });
      const state = res.data.safe_end_state || res.safeEndState;
      const failed = state === 'hard_integrity_block' || (!res.ok && !res.data.safe_end_state);
      const summaryText =
        plainText(res.data.plain_english_summary || res.error)
          .replace(/\bamazon_in\b/g, 'Amazon')
          .replace(/\bblinkit_b2b_po\b/g, 'Blinkit')
          .replace(/\bzepto_b2b_po\b/g, 'Zepto')
          .replace(' and Dr == Cr books balanced', '') ||
        `Read ${res.data.rows_parsed ?? 0} rows.`;
      const nextStatus = failed ? 'error' : state === 'auto_verified' ? 'success' : 'warning';
      updateState(salesEntry.id, {
        status: nextStatus,
        isInTodo: nextStatus === 'warning',
        summary: summaryText,
      });
      if (payoutEntry) {
        updateState(payoutEntry.id, {
          status: nextStatus,
          summary: failed ? 'See sales report error.' : `Matched with ${salesEntry.file.name}.`,
        });
      }
    }
  }

  const channelBatches: Array<[MarketplaceChannelCode, string, CsvKind]> = [
    ['amazon_in', 'Amazon', 'amazon_sales'],
    ['flipkart', 'Flipkart', 'flipkart_sales'],
    ['blinkit_b2b_po', 'Blinkit', 'blinkit_sales'],
    ['zepto_b2b_po', 'Zepto', 'zepto_sales'],
    ['meesho', 'Meesho', 'meesho_sales'],
    ['nykaa', 'Nykaa', 'nykaa_sales'],
  ];
  for (const [code, label, kind] of channelBatches) {
    const own = tables.filter((e) => e.csvKind === kind);
    if (own.length > 0) {
      await guarded(own[0].id, () => runMarketplaceGroup(code, label, own));
    }
  }
  for (const orphanPayout of payouts.filter((p) => !usedPayoutIds.has(p.id))) {
    updateState(orphanPayout.id, {
      status: 'warning',
      summary: 'Not saved. Add it together with the sales report of the same marketplace.',
    });
  }

  // Phase 5: Bank statements (now saved payouts & bills exist for matching!)
  async function checkBank(bank: ClassifiedEntry) {
    updateState(bank.id, {status: 'working', summary: 'Checking balances & matching payouts…'});
    const fd = new FormData();
    fd.append('file', bank.file);
    fd.append('brand_name', profile.brand_name);
    fd.append('bank_name', 'Bank Statement');
    const res = await apiUpload<{
      rows_processed?: number;
      matched_count?: number;
      computed_closing_balance?: string;
      plain_english_summary?: string;
    }>('/api/v1/banking/upload-csv', fd);
    if (!res.data.rows_processed && (!res.ok || res.error)) {
      updateState(bank.id, {
        status: 'error',
        summary: plainText(res.error) || 'Could not read bank statement.',
      });
    } else {
      const nextStatus = res.safeEndState === 'auto_verified' ? 'success' : 'warning';
      updateState(bank.id, {
        status: nextStatus,
        summary:
          plainText(res.data.plain_english_summary) ||
          `Matched ${res.data.matched_count ?? 0} of ${res.data.rows_processed ?? 0} rows.`,
      });
    }
  }
  for (const bank of tables.filter((e) => e.csvKind === 'bank')) {
    await guarded(bank.id, () => checkBank(bank));
  }

  // Phase 6: GSTR-2B JSON last (matches against newly saved bills!)
  async function checkGstCredit(jsonEntry: ClassifiedEntry) {
    updateState(jsonEntry.id, {status: 'working', summary: 'Checking portal tax credit…'});
    const text = await jsonEntry.file.text();
    const res = await apiPost<{
      recon?: GstCreditCheck & {safe_claimable_itc_table_4a5?: string};
      error?: string;
    }>('/api/v1/workspace/gstr2b/save', {
      brand_state: profile.brand_state,
      brand_gstin: profile.brand_gstin,
      gstr2b_json: text,
      bills: [],
    });
    const recon = res.data.recon;
    if (!recon || res.data.error) {
      updateState(jsonEntry.id, {
        status: 'error',
        summary: res.data.error || res.error || 'Could not read GST credit file.',
      });
    } else {
      const safeItc = recon.safe_claimable_itc_table_4a5 || '0.00';
      const openPoints = gstCreditOpenPoints(recon);
      updateState(jsonEntry.id, {
        status: openPoints ? 'warning' : 'success',
        isInTodo: Boolean(openPoints),
        summary: `${formatInr(safeItc)} is safe to claim. ${openPoints || 'All suppliers matched.'}`,
      });
    }
  }
  for (const jsonEntry of entries.filter((e) => e.role === 'gstr2b')) {
    await guarded(jsonEntry.id, () => checkGstCredit(jsonEntry));
  }

  // Nothing may stay on "working" once the batch is over.
  states.forEach((state) => {
    if (state.status === 'queued' || state.status === 'working') {
      updateState(state.id, {status: 'error', summary: 'Not finished. Add this file again.'});
    }
  });

  const finalSummary = summarize([...states]);
  onProgress(finalSummary);
  return finalSummary;
}
