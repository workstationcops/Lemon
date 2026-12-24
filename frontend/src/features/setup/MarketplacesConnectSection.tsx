import {useEffect, useRef, useState} from 'react';
import {AlertDialog} from '@astryxdesign/core/AlertDialog';
import {Banner} from '@astryxdesign/core/Banner';
import {Button} from '@astryxdesign/core/Button';
import {Card} from '@astryxdesign/core/Card';
import {Divider} from '@astryxdesign/core/Divider';
import {Selector} from '@astryxdesign/core/Selector';
import {HStack, VStack} from '@astryxdesign/core/Stack';
import {Heading, Text} from '@astryxdesign/core/Text';
import {useToast} from '@astryxdesign/core/Toast';
import {StatusText} from '../../components/StatusText';
import {CADetailsDisclosure} from '../../components/CADetailsDisclosure';
import {
  formatMonthList,
  savedMessage,
} from '../../components/ProductCodesForm';
import {
  clearExternalInvoices,
  deleteMarketplaceRun,
  importExternalInvoices,
  importMarketplaceCsv,
  listExternalInvoices,
  listMarketplaceRuns,
} from '../../lib/api';
import {formatMonth, isCorporateEntity, formatInr, plainText} from '../../lib/constants';
import {readSpreadsheetAsCsv} from '../../lib/spreadsheets';
import {channelLabel, latestRuns} from '../../lib/marketplaces';
import type {
  BrandProfile,
  ExternalInvoiceAppCode,
  MarketplaceChannelCode,
  MarketplaceImportResponse,
  MarketplaceRunRecord,
  SafeEndState,
} from '../../lib/types';

interface MarketplacesConnectSectionProps {
  profile: BrandProfile;
  onUpdated?: () => Promise<void>;
}

interface ImportOutcome {
  error: string;
  message: string;
  problems: string[];
  payoutNotes: string[];
}

const CHANNEL_OPTIONS: Array<{
  value: MarketplaceChannelCode;
  label: string;
  hint: string;
  salesBtn: string;
}> = [
  {
    value: 'amazon_in',
    label: 'Amazon India',
    hint: 'Amazon Seller Central: Reports > Tax > MTR (B2B and B2C)',
    salesBtn: 'Choose Amazon tax report',
  },
  {
    value: 'flipkart',
    label: 'Flipkart',
    hint: 'Flipkart Seller Hub: Reports > Tax > Sales report',
    salesBtn: 'Choose Flipkart sales report',
  },
  {
    value: 'blinkit_b2b_po',
    label: 'Blinkit (Quick-Commerce PO)',
    hint: 'Blinkit Partner Portal: B2B PO Tax Invoice / GRN export (0% TCS, B2B GSTIN)',
    salesBtn: 'Choose Blinkit PO / tax file',
  },
  {
    value: 'zepto_b2b_po',
    label: 'Zepto (Quick-Commerce PO)',
    hint: 'Zepto Vendor Portal: B2B PO / GRN & RTV invoice export (0% TCS)',
    salesBtn: 'Choose Zepto PO / tax file',
  },
  {
    value: 'meesho',
    label: 'Meesho',
    hint: 'Meesho Supplier Panel: GST Sales & Return Report (0.5% TCS)',
    salesBtn: 'Choose Meesho GST report',
  },
  {
    value: 'nykaa',
    label: 'Nykaa',
    hint: 'Nykaa Seller / Vendor Portal: GST Sales or B2B PO export',
    salesBtn: 'Choose Nykaa sales report',
  },
];

const EXTERNAL_APP_OPTIONS: Array<{value: ExternalInvoiceAppCode; label: string}> = [
  {value: 'unicommerce', label: 'Unicommerce (Uniware)'},
  {value: 'easyecom', label: 'EasyEcom'},
  {value: 'shopify_invoice_app', label: 'Shopify GST Invoice App'},
  {value: 'generic', label: 'Other / Auto-detect'},
];

function buildOutcome(
  data: MarketplaceImportResponse,
  channelName: string,
  saved: boolean,
  requestError: string,
): ImportOutcome {
  const problems = data.gst_problems
    ? data.gst_problems.map((problem) => plainText(problem.narration || ''))
    : [
        ...(data.exceptions || []).map((item) => plainText(item.narration || '')),
        ...(data.warnings || []).map(plainText),
      ].slice(0, 6);
  let message = '';
  const total = data.invoices_total;
  if (saved && typeof total === 'number') {
    const periods = data.affected_periods || [];
    const months = formatMonthList(periods);
    const included = data.invoices_included ?? 0;
    message = `${included} of ${total} ${total === 1 ? 'invoice is' : 'invoices are'} in your ${
      months || 'GST'
    } ${periods.length > 1 ? 'returns' : 'return'}.`;
  } else if (saved) {
    message = `Your ${channelName} file is saved.`;
  }
  const summary = plainText(data.plain_english_summary || '');
  return {
    error: saved ? '' : summary || requestError || 'Lemon could not use this file.',
    message,
    problems: problems.filter(Boolean),
    payoutNotes: (data.payout_notes || []).map(plainText).filter(Boolean),
  };
}

function statusLabel(state: SafeEndState | null, hasSavedMonths: boolean): string {
  if (state === 'auto_verified') return 'Verified';
  if (state === 'needs_review') return 'Review needed';
  if (state === 'hard_integrity_block') return 'Blocked';
  return hasSavedMonths ? 'Files saved' : 'No file yet';
}

function statusVariant(
  state: SafeEndState | null,
): 'success' | 'warning' | 'error' | 'neutral' {
  if (state === 'auto_verified') return 'success';
  if (state === 'needs_review') return 'warning';
  if (state === 'hard_integrity_block') return 'error';
  return 'neutral';
}

export function MarketplacesConnectSection({
  profile,
  onUpdated,
}: MarketplacesConnectSectionProps) {
  const showToast = useToast();
  const isCorp = isCorporateEntity(profile.entity_type);
  const [selectedChannel, setSelectedChannel] =
    useState<MarketplaceChannelCode>('amazon_in');
  const [salesCsv, setSalesCsv] = useState('');
  const [salesName, setSalesName] = useState('');
  const [settlementCsv, setSettlementCsv] = useState('');
  const [settlementName, setSettlementName] = useState('');
  const [isBusy, setIsBusy] = useState(false);
  const [resultState, setResultState] = useState<SafeEndState | null>(null);
  const [outcome, setOutcome] = useState<ImportOutcome | null>(null);
  const [caDetails, setCaDetails] = useState('');
  const [runs, setRuns] = useState<MarketplaceRunRecord[]>([]);
  const [runsError, setRunsError] = useState('');
  const [pendingRemove, setPendingRemove] = useState<MarketplaceRunRecord | null>(null);
  const [isRemoving, setIsRemoving] = useState(false);

  // External GST Invoice App state (Unicommerce / EasyEcom / Shopify Invoice Apps)
  const [extApp, setExtApp] = useState<ExternalInvoiceAppCode>('unicommerce');
  const [extCsv, setExtCsv] = useState('');
  const [extName, setExtName] = useState('');
  const [extBusy, setExtBusy] = useState(false);
  const [extCount, setExtCount] = useState(0);
  const [extMessage, setExtMessage] = useState('');
  const [extError, setExtError] = useState('');

  const salesFileRef = useRef<HTMLInputElement | null>(null);
  const settlementFileRef = useRef<HTMLInputElement | null>(null);
  const extFileRef = useRef<HTMLInputElement | null>(null);

  const activeChannelMeta =
    CHANNEL_OPTIONS.find((c) => c.value === selectedChannel) || CHANNEL_OPTIONS[0];

  async function loadRuns() {
    const [runsRes, extRes] = await Promise.all([
      listMarketplaceRuns(),
      listExternalInvoices(),
    ]);
    if (!runsRes.ok) {
      setRunsError(runsRes.error || 'Could not load the saved months.');
    } else {
      setRunsError('');
      setRuns(latestRuns(runsRes.data.runs || []));
    }
    if (extRes.ok) {
      setExtCount(extRes.data.count ?? 0);
    }
  }

  useEffect(() => {
    setOutcome(null);
    setCaDetails('');
    setExtMessage('');
    setExtError('');
    void loadRuns();
  }, [profile.brand_id]);

  async function removeRun() {
    if (!pendingRemove) return;
    setIsRemoving(true);
    const res = await deleteMarketplaceRun(pendingRemove.channel, pendingRemove.return_period);
    setPendingRemove(null);
    if (!res.ok || res.safeEndState === 'hard_integrity_block') {
      setRunsError(res.data.error || res.error || 'Could not remove that month.');
      setIsRemoving(false);
      return;
    }
    showToast({
      body: savedMessage([pendingRemove.return_period]),
      type: 'info',
      uniqueID: 'marketplace-removed',
    });
    setOutcome(null);
    setCaDetails('');
    await loadRuns();
    await onUpdated?.();
    setIsRemoving(false);
  }

  async function handleFile(slot: 'sales' | 'settlement' | 'external', file?: File) {
    if (!file) return;
    const converted = await readSpreadsheetAsCsv(file);
    if (!converted.ok) {
      showToast({
        body: converted.error || 'Could not read that spreadsheet.',
        type: 'error',
        uniqueID: 'marketplace-xlsx-err',
      });
      return;
    }
    if (slot === 'sales') {
      setSalesCsv(converted.csvText);
      setSalesName(file.name);
    } else if (slot === 'settlement') {
      setSettlementCsv(converted.csvText);
      setSettlementName(file.name);
    } else {
      setExtCsv(converted.csvText);
      setExtName(file.name);
    }
  }

  async function handleImportChannel() {
    const label = channelLabel(selectedChannel);
    if (!salesCsv.trim()) {
      showToast({
        body: `Choose your ${label} sales file first.`,
        type: 'error',
        uniqueID: 'marketplace-missing-csv',
      });
      return;
    }
    setIsBusy(true);
    const res = await importMarketplaceCsv({
      channel: selectedChannel,
      tax_report_csv: salesCsv,
      settlement_csv: settlementCsv,
      brand_name: profile.brand_name || 'My Brand',
    });
    const data = res.data;
    const reported = data.safe_end_state || res.safeEndState;
    const saved =
      reported !== 'hard_integrity_block' && (data.affected_periods ?? []).length > 0;
    const state: SafeEndState = saved ? reported : 'hard_integrity_block';
    setResultState(state);
    setOutcome(buildOutcome(data, label, saved, res.error || data.error || ''));
    const rec = data.reconciliation;
    const details = [
      `Channel: ${label}`,
      `Rows parsed: ${data.rows_parsed ?? 0}`,
      `Channel lines: ${(data.lines_generated || []).length}`,
      rec ? `Net sales: ${formatInr(rec.net_sales_revenue_inr)}` : '',
      rec ? `Statutory TCS: ${formatInr(rec.total_statutory_tcs_inr)}` : '',
      rec ? `Books balanced: ${rec.books_balanced ? 'Yes' : 'No'}` : '',
      data.plain_english_summary || '',
    ]
      .filter(Boolean)
      .join(' | ');
    setCaDetails(details);
    if (saved) {
      setSalesCsv('');
      setSalesName('');
      setSettlementCsv('');
      setSettlementName('');
      showToast({
        body: `${label} file saved.`,
        type: 'info',
        uniqueID: 'marketplace-ok',
      });
      await loadRuns();
      await onUpdated?.();
    }
    setIsBusy(false);
  }

  async function handleImportExternalInvoices() {
    if (!extCsv.trim()) {
      showToast({
        body: 'Choose your Unicommerce, EasyEcom, or invoice app CSV/Excel file first.',
        type: 'error',
        uniqueID: 'ext-inv-missing',
      });
      return;
    }
    setExtBusy(true);
    setExtError('');
    setExtMessage('');
    const res = await importExternalInvoices({
      csv_text: extCsv,
      source_app: extApp,
      filename: extName,
    });
    setExtBusy(false);
    const state = res.data.safe_end_state || res.safeEndState;
    if (state === 'hard_integrity_block' || (!res.ok && !res.data.mappings_saved)) {
      const msg =
        plainText(res.data.plain_english_summary || res.error || '') ||
        'Could not apply these invoice numbers.';
      setExtError(msg);
      return;
    }
    const msg =
      plainText(res.data.plain_english_summary || '') ||
      `Matched ${res.data.matched_orders_count ?? 0} invoice number(s).`;
    setExtMessage(msg);
    setExtCsv('');
    setExtName('');
    showToast({body: msg, type: 'info', uniqueID: 'ext-inv-ok'});
    await loadRuns();
    await onUpdated?.();
  }

  async function handleClearExternalInvoices() {
    setExtBusy(true);
    const res = await clearExternalInvoices();
    setExtBusy(false);
    if (res.ok) {
      setExtMessage('');
      setExtError('');
      showToast({
        body: `Cleared ${res.data.deleted_count ?? 0} saved external invoice mapping(s).`,
        type: 'info',
        uniqueID: 'ext-inv-cleared',
      });
      await loadRuns();
      await onUpdated?.();
    }
  }

  return (
    <Card id="marketplaces" padding={4} variant="muted">
      <VStack gap={3}>
        <HStack hAlign="between" vAlign="center" wrap="wrap" gap={2}>
          <VStack gap={0.5}>
            <Heading level={4}>Marketplaces and invoice apps</Heading>
            <Text type="supporting" color="secondary">
              Upload Amazon, Flipkart, Blinkit, Zepto, Meesho, or Nykaa files (CSV/Excel) so every
              invoice goes into your GST return cleanly.
            </Text>
          </VStack>
          <StatusText
            variant={statusVariant(resultState ?? (runs.length > 0 ? 'auto_verified' : null))}
            label={statusLabel(resultState, runs.length > 0)}
          />
        </HStack>

        <VStack gap={2}>
          <Selector
            label="Channel"
            options={CHANNEL_OPTIONS.map((opt) => ({
              value: opt.value,
              label: opt.label,
            }))}
            value={selectedChannel}
            onChange={(v) => {
              if (!v) return;
              setSelectedChannel(v as MarketplaceChannelCode);
              setSalesCsv('');
              setSalesName('');
              setSettlementCsv('');
              setSettlementName('');
            }}
          />
          <Text type="supporting" color="secondary">
            {activeChannelMeta.hint}
          </Text>
          <HStack gap={2} wrap="wrap" vAlign="center">
            <Button
              label={salesName || activeChannelMeta.salesBtn}
              variant="secondary"
              size="sm"
              onClick={() => salesFileRef.current?.click()}
            />
            <Button
              label={settlementName || 'Payout / remittance file (optional)'}
              variant="secondary"
              size="sm"
              onClick={() => settlementFileRef.current?.click()}
            />
            <Button
              label={`Import ${channelLabel(selectedChannel)} files`}
              variant="primary"
              size="sm"
              isLoading={isBusy}
              isDisabled={!salesCsv || isBusy}
              onClick={() => void handleImportChannel()}
            />
          </HStack>
        </VStack>

        <Text type="supporting" color="secondary">
          The payout file is optional — it checks TCS, deductions, and matches bank deposits.
        </Text>

        <input
          ref={salesFileRef}
          type="file"
          accept=".csv,.tsv,.txt,.xlsx,.xls,text/csv,text/tab-separated-values,application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
          hidden
          onChange={(e) => {
            void handleFile('sales', e.target.files?.[0]);
            e.target.value = '';
          }}
        />
        <input
          ref={settlementFileRef}
          type="file"
          accept=".csv,.tsv,.txt,.xlsx,.xls,text/csv,text/tab-separated-values,application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
          hidden
          onChange={(e) => {
            void handleFile('settlement', e.target.files?.[0]);
            e.target.value = '';
          }}
        />
        <input
          ref={extFileRef}
          type="file"
          accept=".csv,.tsv,.txt,.xlsx,.xls,text/csv,application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
          hidden
          onChange={(e) => {
            void handleFile('external', e.target.files?.[0]);
            e.target.value = '';
          }}
        />

        {outcome?.error && (
          <Banner
            status="error"
            collapsible={false}
            title="File not saved"
            description={outcome.error}
          />
        )}
        {outcome?.message && <Text weight="medium">{outcome.message}</Text>}
        {outcome && outcome.problems.length > 0 && (
          <VStack gap={1}>
            <Text weight="medium">Please check</Text>
            {outcome.problems.map((problem, idx) => (
              <Text key={idx} type="supporting">
                {problem}
              </Text>
            ))}
          </VStack>
        )}
        {outcome && outcome.payoutNotes.length > 0 && (
          <VStack gap={1}>
            <Text type="supporting" color="secondary" weight="medium">
              About the payout (no effect on GST)
            </Text>
            {outcome.payoutNotes.map((note, idx) => (
              <Text key={idx} type="supporting" color="secondary">
                {note}
              </Text>
            ))}
          </VStack>
        )}
        {caDetails && <CADetailsDisclosure details={caDetails} />}

        <Divider />

        <VStack gap={2}>
          <HStack hAlign="between" vAlign="center" wrap="wrap" gap={2}>
            <VStack gap={0.5}>
              <Text weight="medium">
                External GST Invoice App (Unicommerce, EasyEcom, Shopify Invoice Apps)
              </Text>
              <Text type="supporting" color="secondary">
                If you issue GST invoices outside Shopify, upload your invoice register CSV/Excel so
                GSTR-1, Credit Notes, and Tally match your real invoice numbers 100%.
              </Text>
            </VStack>
            <StatusText
              variant={extCount > 0 ? 'success' : 'neutral'}
              label={extCount > 0 ? `${extCount} mapped` : 'Optional'}
            />
          </HStack>
          <HStack gap={2} wrap="wrap" vAlign="end">
            <Selector
              label="Invoice app"
              options={EXTERNAL_APP_OPTIONS}
              value={extApp}
              onChange={(v) => v && setExtApp(v as ExternalInvoiceAppCode)}
            />
            <Button
              label={extName || 'Choose invoice register CSV/Excel'}
              variant="secondary"
              size="sm"
              onClick={() => extFileRef.current?.click()}
            />
            <Button
              label="Match invoice numbers"
              variant="secondary"
              size="sm"
              isLoading={extBusy}
              isDisabled={!extCsv || extBusy}
              onClick={() => void handleImportExternalInvoices()}
            />
            {extCount > 0 && (
              <Button
                label="Clear mappings"
                variant="ghost"
                size="sm"
                isDisabled={extBusy}
                onClick={() => void handleClearExternalInvoices()}
              />
            )}
          </HStack>
          {extError && (
            <Banner
              status="error"
              collapsible={false}
              title="Invoice mapping blocked"
              description={extError}
            />
          )}
          {extMessage && <Text type="supporting">{extMessage}</Text>}
        </VStack>

        {(runs.length > 0 || runsError) && (
          <VStack gap={2}>
            <Divider />
            <Text weight="medium">Saved months</Text>
            {runsError && (
              <Banner
                status="error"
                collapsible={false}
                title="Saved months need a look"
                description={runsError}
              />
            )}
            {runs.map((run) => (
              <HStack
                key={run.run_id}
                hAlign="between"
                vAlign="center"
                wrap="wrap"
                gap={2}>
                <Text hasTabularNumbers>
                  {[
                    channelLabel(run.channel),
                    formatMonth(run.return_period),
                    typeof run.summary?.invoices_total === 'number'
                      ? `${run.summary.invoices_included ?? 0} of ${run.summary.invoices_total} invoices in the return`
                      : '',
                  ]
                    .filter(Boolean)
                    .join(' · ')}
                </Text>
                <Button
                  label="Remove"
                  variant="ghost"
                  size="sm"
                  isDisabled={isRemoving}
                  onClick={() => setPendingRemove(run)}
                />
              </HStack>
            ))}
          </VStack>
        )}

        <AlertDialog
          isOpen={pendingRemove !== null}
          onOpenChange={(open) => {
            if (!open && !isRemoving) {
              setPendingRemove(null);
            }
          }}
          title="Remove this month?"
          description={
            pendingRemove
              ? `This takes the ${channelLabel(pendingRemove.channel)} sales for ${formatMonth(
                  pendingRemove.return_period,
                )} out of your books and GST return. You can upload the files again.`
              : ''
          }
          actionLabel="Remove"
          cancelLabel="Keep"
          actionVariant="destructive"
          isActionLoading={isRemoving}
          onAction={() => void removeRun()}
        />

        <HStack>
          <CADetailsDisclosure
            details={`Filing auth rule: ${isCorp ? 'Class 3 Director DSC mandatory for companies/LLPs (CGST Rule 26(1)).' : 'EVC Phone OTP allowed for solo proprietorships & partnerships.'}`}
          />
        </HStack>
      </VStack>
    </Card>
  );
}
