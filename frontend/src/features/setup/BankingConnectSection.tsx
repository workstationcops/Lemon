import {useEffect, useRef, useState} from 'react';
import {Banner} from '@astryxdesign/core/Banner';
import {Button} from '@astryxdesign/core/Button';
import {Card} from '@astryxdesign/core/Card';
import {Collapsible} from '@astryxdesign/core/Collapsible';
import {List, ListItem} from '@astryxdesign/core/List';
import {HStack, VStack} from '@astryxdesign/core/Stack';
import {Heading, Text} from '@astryxdesign/core/Text';
import {TextInput} from '@astryxdesign/core/TextInput';
import {useToast} from '@astryxdesign/core/Toast';
import {StatusText} from '../../components/StatusText';
import {CADetailsDisclosure} from '../../components/CADetailsDisclosure';
import {apiGet, apiPost, apiUpload, listBankReconRuns} from '../../lib/api';
import {bankLineHint, isMoneyIn, linesToCheck} from '../../lib/bankLines';
import {formatDay, formatInr, plainText} from '../../lib/constants';
import type {
  BankMissingPayout,
  BankReconRunRecord,
  BankSavedResult,
  BrandProfile,
  SafeEndState,
} from '../../lib/types';

const ROWS_SHOWN_FIRST = 10;

interface BankingConnectSectionProps {
  profile: BrandProfile;
  isSampleMode: boolean;
  onUpdated: () => Promise<void>;
}

interface BankCsvResult {
  rows_processed?: number;
  matched_count?: number;
  computed_closing_balance?: string;
  plain_english_summary?: string;
  bank_fee_unverified_gst_itc_inr?: string;
  error?: string;
}

function hasUnverifiedBankFeeGst(raw: string | undefined): boolean {
  const value = (raw || '').trim();
  if (!value) {
    return false;
  }
  return !/^-?0+(?:\.0+)?$/.test(value);
}

function buildCaDetail(data: BankCsvResult): string {
  const parts = [
    `Rows: ${data.rows_processed ?? 0}`,
    `Matched: ${data.matched_count ?? 0}`,
    `Closing balance: ${formatInr(data.computed_closing_balance)}`,
  ];
  if (hasUnverifiedBankFeeGst(data.bank_fee_unverified_gst_itc_inr)) {
    parts.push(
      `Unverified bank-fee GST (pending GSTR-2B): ${formatInr(data.bank_fee_unverified_gst_itc_inr)}`,
    );
  }
  return parts.join(' | ');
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

function statusLabel(state: SafeEndState | null): string {
  if (state === 'auto_verified') {
    return 'Verified';
  }
  if (state === 'needs_review') {
    return 'Lines to check';
  }
  if (state === 'hard_integrity_block') {
    return 'Blocked';
  }
  return 'No file yet';
}

function runFacts(run: BankReconRunRecord): string {
  const date = run.created_at ? new Date(run.created_at) : null;
  return [
    run.bank_name,
    date && !Number.isNaN(date.getTime())
      ? date.toLocaleDateString('en-IN', {day: 'numeric', month: 'long', year: 'numeric'})
      : '',
    `${run.matched_count ?? 0} of ${run.rows_processed ?? 0} lines matched`,
  ]
    .filter(Boolean)
    .join(' · ');
}

function SavedCheck({run}: {run: BankReconRunRecord}) {
  const summary = plainText(run.result?.plain_english_summary || '');
  return (
    <VStack gap={0}>
      <Text weight="medium" hasTabularNumbers>
        {runFacts(run)}
      </Text>
      {summary && (
        <Text type="supporting" color="secondary">
          {summary}
        </Text>
      )}
    </VStack>
  );
}

interface BankRow {
  key: string;
  title: string;
  detail: string;
  hint?: string;
}

function BankRows({heading, note, rows}: {heading: string; note?: string; rows: BankRow[]}) {
  const [showAll, setShowAll] = useState(false);
  const shown = showAll ? rows : rows.slice(0, ROWS_SHOWN_FIRST);
  return (
    <VStack gap={1}>
      <Text weight="medium">{heading}</Text>
      {note && (
        <Text type="supporting" color="secondary">
          {note}
        </Text>
      )}
      <List density="compact" hasDividers>
        {shown.map((row) => (
          <ListItem
            key={row.key}
            label={
              <Text type="supporting" weight="medium" hasTabularNumbers>
                {row.title}
              </Text>
            }
            description={
              <VStack gap={0}>
                <Text type="supporting" color="secondary" wordBreak="break-word">
                  {row.detail}
                </Text>
                {row.hint && <Text type="supporting">{row.hint}</Text>}
              </VStack>
            }
          />
        ))}
      </List>
      {rows.length > ROWS_SHOWN_FIRST && (
        <HStack>
          <Button
            label={showAll ? 'Show fewer' : 'Show all'}
            variant="ghost"
            size="sm"
            onClick={() => setShowAll(!showAll)}
          />
        </HStack>
      )}
    </VStack>
  );
}

function missingRow(payout: BankMissingPayout): BankRow {
  const names: Record<string, string> = {
    razorpay_payout: 'Razorpay payout',
    cod_remittance: 'Shiprocket COD payout',
  };
  return {
    key: payout.flow_id,
    title: [formatDay(payout.expected_date), formatInr(payout.expected_amount)]
      .filter(Boolean)
      .join(' · '),
    detail: names[payout.flow_kind] || `${payout.party_name} payout`,
  };
}

/** What to look at from the last check: unknown lines, then payouts that did not arrive. */
function LastCheckDetails({result}: {result: BankSavedResult}) {
  const lines = linesToCheck(result);
  const count = Math.max(result.unmatched_suspense_count ?? 0, lines.length);
  const missing = result.missing_flows || [];
  return (
    <>
      {lines.length > 0 && (
        <BankRows
          heading={`Lines to check (${count})`}
          note={count > lines.length ? `The first ${lines.length} are listed.` : undefined}
          rows={lines.map((line) => ({
            key: line.txn_id,
            title: `${formatDay(line.txn_date)} · ${formatInr(
              isMoneyIn(line) ? line.credit : line.debit,
            )} ${isMoneyIn(line) ? 'in' : 'out'}`,
            detail: line.narration.slice(0, 80),
            hint: bankLineHint(line, result),
          }))}
        />
      )}
      {missing.length > 0 && (
        <BankRows
          heading={`Payouts not in this statement (${missing.length})`}
          note="If they went to another account, ignore this."
          rows={missing.map(missingRow)}
        />
      )}
    </>
  );
}

export function BankingConnectSection({profile, isSampleMode, onUpdated}: BankingConnectSectionProps) {
  const showToast = useToast();
  const [bankName, setBankName] = useState(isSampleMode ? 'HDFC Bank' : '');
  const [openingBalance, setOpeningBalance] = useState('');
  const [summary, setSummary] = useState('');
  const [caDetail, setCaDetail] = useState('');
  const [resultState, setResultState] = useState<SafeEndState | null>(null);
  const [isBusy, setIsBusy] = useState(false);
  const [error, setError] = useState('');
  const [runs, setRuns] = useState<BankReconRunRecord[]>([]);
  const [runsError, setRunsError] = useState('');
  const fileRef = useRef<HTMLInputElement | null>(null);

  useEffect(() => {
    setBankName(isSampleMode ? 'HDFC Bank' : '');
    setOpeningBalance('');
    setSummary('');
    setCaDetail('');
    setResultState(null);
    setError('');
    setRuns([]);
    void loadRuns();
  }, [isSampleMode, profile.brand_id]);

  async function loadRuns() {
    const res = await listBankReconRuns();
    if (!res.ok) {
      setRunsError(res.error || 'Could not load your earlier bank checks.');
      return;
    }
    setRunsError('');
    setRuns(res.data.runs || []);
  }

  async function handleBankCsv(file?: File) {
    if (!file) {
      return;
    }
    setIsBusy(true);
    setError('');
    setSummary('');
    setCaDetail('');
    const fd = new FormData();
    fd.append('file', file);
    fd.append('brand_name', profile.brand_name);
    fd.append('bank_name', bankName.trim() || 'Bank');
    const typedOpening = openingBalance.trim();
    if (typedOpening) {
      fd.append('opening_balance', typedOpening);
    }
    const res = await apiUpload<BankCsvResult>('/api/v1/banking/upload-csv', fd);
    setResultState(res.safeEndState);
    if (
      res.safeEndState === 'hard_integrity_block' ||
      (!res.ok && !res.data.rows_processed)
    ) {
      const message =
        res.error || res.data.plain_english_summary || 'Bank statement could not be checked.';
      setError(message);
      showToast({body: message, type: 'error', uniqueID: 'bank-csv-err'});
      setIsBusy(false);
      return;
    }
    setSummary(res.data.plain_english_summary || 'Bank statement checked.');
    setCaDetail(buildCaDetail(res.data));
    showToast({
      body:
        res.safeEndState === 'needs_review'
          ? 'Bank statement needs review — see the summary below.'
          : 'Bank statement checked.',
      type: 'info',
      uniqueID: res.safeEndState === 'needs_review' ? 'bank-csv-review' : 'bank-csv-ok',
    });
    await loadRuns();
    await onUpdated();
    setIsBusy(false);
  }

  async function previewSampleBank() {
    setIsBusy(true);
    setError('');
    setSummary('');
    setCaDetail('');
    const sample = await apiGet<{
      bank_meta?: {bank_name?: string; account_masked?: string; opening_balance?: string; closing_balance?: string};
      statement_csv?: string;
    }>('/api/v1/banking/sample-bundle');
    if (sample.ok && sample.data.statement_csv) {
      const sampleOpening = sample.data.bank_meta?.opening_balance;
      const sampleClosing = sample.data.bank_meta?.closing_balance;
      const res = await apiPost<BankCsvResult>('/api/v1/banking/reconcile', {
        brand_name: profile.brand_name,
        bank_name: sample.data.bank_meta?.bank_name || bankName,
        account_masked: sample.data.bank_meta?.account_masked || 'XXXXXX4821',
        rail: 'csv_statement_upload',
        ...(sampleOpening ? {opening_balance: sampleOpening} : {}),
        ...(sampleClosing ? {closing_balance: sampleClosing} : {}),
        statement_csv: sample.data.statement_csv,
        persist_audit: true,
      });
      setResultState(res.safeEndState);
      if (res.safeEndState === 'hard_integrity_block') {
        const message =
          res.error || res.data.plain_english_summary || 'Sample bank match could not be verified.';
        setError(message);
        showToast({body: message, type: 'error', uniqueID: 'bank-sample-err'});
      } else {
        setSummary(res.data.plain_english_summary || 'Sample bank match finished.');
        setCaDetail(buildCaDetail(res.data));
      }
      await loadRuns();
      await onUpdated();
    } else {
      setError(sample.error || 'Could not load the sample statement.');
    }
    setIsBusy(false);
  }

  const [latest, ...older] = runs;
  const shownState = resultState ?? latest?.safe_end_state ?? null;
  const showSummary =
    summary && summary !== latest?.result?.plain_english_summary ? summary : '';

  return (
    <Card id="banking" padding={4} variant="muted">
      <VStack gap={3}>
        <HStack hAlign="between" vAlign="center" wrap="wrap" gap={2}>
          <VStack gap={0.5}>
            <Heading level={4}>Bank statement</Heading>
            <Text type="supporting" color="secondary">
              Upload a CSV or Excel (.xlsx) from HDFC, ICICI, SBI, Axis, Kotak or IDFC FIRST. Lemon checks which
              payouts and payments it knows.
            </Text>
          </VStack>
          <StatusText variant={statusVariant(shownState)} label={statusLabel(shownState)} />
        </HStack>

        <HStack gap={2} vAlign="end" wrap="wrap">
          <TextInput
            label="Bank name"
            placeholder="e.g. HDFC, ICICI, SBI, Axis, Kotak, IDFC"
            value={bankName}
            onChange={setBankName}
            width={200}
          />
          <TextInput
            label="Opening balance (₹)"
            description="Only if Lemon asks for it. Use a minus for an overdraft."
            value={openingBalance}
            onChange={setOpeningBalance}
            width={200}
          />
          <Button
            label="Upload bank file"
            variant="secondary"
            size="sm"
            isLoading={isBusy}
            onClick={() => fileRef.current?.click()}
          />
          {isSampleMode && (
            <Button
              label="Preview sample HDFC match"
              variant="ghost"
              size="sm"
              isLoading={isBusy}
              onClick={() => void previewSampleBank()}
            />
          )}
          <input
            ref={fileRef}
            type="file"
            accept=".csv,.xlsx,.xls,text/csv,application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
            hidden
            onChange={(e) => {
              void handleBankCsv(e.target.files?.[0]);
              e.target.value = '';
            }}
          />
        </HStack>

        {error && (
          <Banner
            status="error"
            collapsible={false}
            title="Bank statement not checked"
            description={plainText(error)}
          />
        )}
        {showSummary && <Text type="supporting">{plainText(showSummary)}</Text>}
        {runsError && (
          <Banner
            status="error"
            collapsible={false}
            title="Could not load earlier checks"
            description={runsError}
          />
        )}
        {latest && (
          <VStack gap={2}>
            <Text type="supporting" color="secondary">
              Last check
            </Text>
            <SavedCheck run={latest} />
            {latest.result && <LastCheckDetails key={latest.run_id} result={latest.result} />}
            {older.length > 0 && (
              <Collapsible
                defaultIsOpen={false}
                trigger={
                  <Text type="supporting" color="secondary" weight="medium">
                    Older checks ({older.length})
                  </Text>
                }>
                <VStack gap={2} paddingBlockStart={2}>
                  {older.map((run) => (
                    <SavedCheck key={run.run_id} run={run} />
                  ))}
                </VStack>
              </Collapsible>
            )}
          </VStack>
        )}
        {caDetail && <CADetailsDisclosure details={caDetail} />}
      </VStack>
    </Card>
  );
}
