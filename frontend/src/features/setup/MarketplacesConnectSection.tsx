import {useEffect, useRef, useState} from 'react';
import {AlertDialog} from '@astryxdesign/core/AlertDialog';
import {Banner} from '@astryxdesign/core/Banner';
import {Button} from '@astryxdesign/core/Button';
import {Card} from '@astryxdesign/core/Card';
import {Divider} from '@astryxdesign/core/Divider';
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
  deleteMarketplaceRun,
  importMarketplaceCsv,
  listMarketplaceRuns,
} from '../../lib/api';
import {formatMonth, isCorporateEntity, formatInr, plainText} from '../../lib/constants';
import {channelLabel, latestRuns} from '../../lib/marketplaces';
import type {
  BrandProfile,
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
  if (state === 'auto_verified') {
    return 'Verified';
  }
  if (state === 'needs_review') {
    return 'Review needed';
  }
  if (state === 'hard_integrity_block') {
    return 'Blocked';
  }
  return hasSavedMonths ? 'Files saved' : 'No file yet';
}

function statusVariant(
  state: SafeEndState | null,
): 'success' | 'warning' | 'error' | 'neutral' {
  if (state === 'auto_verified') {
    return 'success';
  }
  if (state === 'needs_review') {
    return 'warning';
  }
  if (state === 'hard_integrity_block') {
    return 'error';
  }
  return 'neutral';
}

export function MarketplacesConnectSection({
  profile,
  onUpdated,
}: MarketplacesConnectSectionProps) {
  const showToast = useToast();
  const isCorp = isCorporateEntity(profile.entity_type);
  const [amazonMtrCsv, setAmazonMtrCsv] = useState('');
  const [amazonMtrName, setAmazonMtrName] = useState('');
  const [amazonSettlementCsv, setAmazonSettlementCsv] = useState('');
  const [amazonSettlementName, setAmazonSettlementName] = useState('');
  const [flipkartSalesCsv, setFlipkartSalesCsv] = useState('');
  const [flipkartSalesName, setFlipkartSalesName] = useState('');
  const [flipkartSettlementCsv, setFlipkartSettlementCsv] = useState('');
  const [flipkartSettlementName, setFlipkartSettlementName] = useState('');
  const [isBusy, setIsBusy] = useState<'amazon' | 'flipkart' | null>(null);
  const [resultState, setResultState] = useState<SafeEndState | null>(null);
  const [outcome, setOutcome] = useState<ImportOutcome | null>(null);
  const [caDetails, setCaDetails] = useState('');
  const [runs, setRuns] = useState<MarketplaceRunRecord[]>([]);
  const [runsError, setRunsError] = useState('');
  const [pendingRemove, setPendingRemove] = useState<MarketplaceRunRecord | null>(null);
  const [isRemoving, setIsRemoving] = useState(false);

  const amazonMtrRef = useRef<HTMLInputElement | null>(null);
  const amazonSettlementRef = useRef<HTMLInputElement | null>(null);
  const flipkartSalesRef = useRef<HTMLInputElement | null>(null);
  const flipkartSettlementRef = useRef<HTMLInputElement | null>(null);

  async function loadRuns() {
    const res = await listMarketplaceRuns();
    if (!res.ok) {
      setRunsError(res.error || 'Could not load the saved months.');
      return;
    }
    setRunsError('');
    setRuns(latestRuns(res.data.runs || []));
  }

  useEffect(() => {
    setOutcome(null);
    setCaDetails('');
    void loadRuns();
  }, [profile.brand_id]);

  async function removeRun() {
    if (!pendingRemove) {
      return;
    }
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

  async function handleFile(
    slot: 'amazon_mtr' | 'amazon_settlement' | 'flipkart_sales' | 'flipkart_settlement',
    file?: File,
  ) {
    if (!file) {
      return;
    }
    const text = await file.text();
    if (slot === 'amazon_mtr') {
      setAmazonMtrCsv(text);
      setAmazonMtrName(file.name);
    } else if (slot === 'amazon_settlement') {
      setAmazonSettlementCsv(text);
      setAmazonSettlementName(file.name);
    } else if (slot === 'flipkart_sales') {
      setFlipkartSalesCsv(text);
      setFlipkartSalesName(file.name);
    } else {
      setFlipkartSettlementCsv(text);
      setFlipkartSettlementName(file.name);
    }
  }

  async function handleImport(channel: 'amazon' | 'flipkart') {
    const isAmazon = channel === 'amazon';
    const taxReportCsv = isAmazon ? amazonMtrCsv : flipkartSalesCsv;
    if (!taxReportCsv.trim()) {
      showToast({
        body: isAmazon
          ? 'Choose your Amazon tax report first.'
          : 'Choose your Flipkart sales report first.',
        type: 'error',
        uniqueID: 'marketplace-missing-csv',
      });
      return;
    }
    setIsBusy(channel);
    const res = await importMarketplaceCsv({
      channel: isAmazon ? 'amazon_in' : 'flipkart',
      tax_report_csv: taxReportCsv,
      settlement_csv: isAmazon ? amazonSettlementCsv : flipkartSettlementCsv,
      brand_name: profile.brand_name || 'My Brand',
    });
    const data = res.data;
    const reported = data.safe_end_state || res.safeEndState;
    const saved =
      reported !== 'hard_integrity_block' && (data.affected_periods ?? []).length > 0;
    const state: SafeEndState = saved ? reported : 'hard_integrity_block';
    setResultState(state);
    setOutcome(
      buildOutcome(data, isAmazon ? 'Amazon' : 'Flipkart', saved, res.error || data.error || ''),
    );
    const rec = data.reconciliation;
    const details = [
      `Rows parsed: ${data.rows_parsed ?? 0}`,
      `Channel lines: ${(data.lines_generated || []).length}`,
      rec ? `Net sales: ${formatInr(rec.net_sales_revenue_inr)}` : '',
      rec ? `Statutory TCS: ${formatInr(rec.total_statutory_tcs_inr)}` : '',
      rec ? `Books balanced: ${rec.books_balanced ? 'Yes' : 'No'}` : '',
      data.plain_english_summary || '',
      ...(data.warnings || []),
      ...(data.exceptions || []).map((item) => `${item.code || ''} ${item.narration || ''}`),
    ]
      .filter(Boolean)
      .join(' | ');
    setCaDetails(details);
    if (saved) {
      showToast({
        body: `${isAmazon ? 'Amazon' : 'Flipkart'} file saved.`,
        type: 'info',
        uniqueID: 'marketplace-ok',
      });
      await loadRuns();
      await onUpdated?.();
    }
    setIsBusy(null);
  }

  return (
    <Card id="marketplaces" padding={4} variant="muted">
      <VStack gap={3}>
        <HStack hAlign="between" vAlign="center" wrap="wrap" gap={2}>
          <VStack gap={0.5}>
            <Heading level={4}>Amazon and Flipkart</Heading>
            <Text type="supporting" color="secondary">
              Upload your sales files so these invoices go into your GST return.
            </Text>
          </VStack>
          <StatusText
            variant={statusVariant(resultState ?? (runs.length > 0 ? 'auto_verified' : null))}
            label={statusLabel(resultState, runs.length > 0)}
          />
        </HStack>

        <VStack gap={2}>
          <Text weight="medium">Amazon India</Text>
          <Text type="supporting" color="secondary">
            Amazon: Reports &gt; Tax &gt; MTR (B2B and B2C)
          </Text>
          <HStack gap={2} wrap="wrap" vAlign="center">
            <Button
              label={amazonMtrName || 'Choose tax report'}
              variant="secondary"
              size="sm"
              onClick={() => amazonMtrRef.current?.click()}
            />
            <Button
              label={amazonSettlementName || 'Payout file (optional)'}
              variant="secondary"
              size="sm"
              onClick={() => amazonSettlementRef.current?.click()}
            />
            <Button
              label="Import Amazon files"
              variant="primary"
              size="sm"
              isLoading={isBusy === 'amazon'}
              isDisabled={!amazonMtrCsv || isBusy !== null}
              onClick={() => void handleImport('amazon')}
            />
          </HStack>
        </VStack>

        <Divider />

        <VStack gap={2}>
          <Text weight="medium">Flipkart</Text>
          <Text type="supporting" color="secondary">
            Flipkart: Reports &gt; Tax &gt; Sales report
          </Text>
          <HStack gap={2} wrap="wrap" vAlign="center">
            <Button
              label={flipkartSalesName || 'Choose sales report'}
              variant="secondary"
              size="sm"
              onClick={() => flipkartSalesRef.current?.click()}
            />
            <Button
              label={flipkartSettlementName || 'Payout file (optional)'}
              variant="secondary"
              size="sm"
              onClick={() => flipkartSettlementRef.current?.click()}
            />
            <Button
              label="Import Flipkart files"
              variant="primary"
              size="sm"
              isLoading={isBusy === 'flipkart'}
              isDisabled={!flipkartSalesCsv || isBusy !== null}
              onClick={() => void handleImport('flipkart')}
            />
          </HStack>
        </VStack>

        <Text type="supporting" color="secondary">
          The payout file is optional. It only checks the money you received.
        </Text>

        <input
          ref={amazonMtrRef}
          type="file"
          accept=".csv,.tsv,.txt,text/csv,text/tab-separated-values"
          hidden
          onChange={(e) => {
            void handleFile('amazon_mtr', e.target.files?.[0]);
            e.target.value = '';
          }}
        />
        <input
          ref={amazonSettlementRef}
          type="file"
          accept=".csv,.tsv,.txt,text/csv,text/tab-separated-values"
          hidden
          onChange={(e) => {
            void handleFile('amazon_settlement', e.target.files?.[0]);
            e.target.value = '';
          }}
        />
        <input
          ref={flipkartSalesRef}
          type="file"
          accept=".csv,.tsv,.txt,text/csv,text/tab-separated-values"
          hidden
          onChange={(e) => {
            void handleFile('flipkart_sales', e.target.files?.[0]);
            e.target.value = '';
          }}
        />
        <input
          ref={flipkartSettlementRef}
          type="file"
          accept=".csv,.tsv,.txt,text/csv,text/tab-separated-values"
          hidden
          onChange={(e) => {
            void handleFile('flipkart_settlement', e.target.files?.[0]);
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
              About the payout. No effect on GST.
            </Text>
            {outcome.payoutNotes.map((note, idx) => (
              <Text key={idx} type="supporting" color="secondary">
                {note}
              </Text>
            ))}
          </VStack>
        )}
        {caDetails && <CADetailsDisclosure details={caDetails} />}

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
