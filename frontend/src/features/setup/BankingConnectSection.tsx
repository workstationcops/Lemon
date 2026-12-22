import {useEffect, useRef, useState} from 'react';
import {Button} from '@astryxdesign/core/Button';
import {Card} from '@astryxdesign/core/Card';
import {HStack, VStack} from '@astryxdesign/core/Stack';
import {StatusDot} from '@astryxdesign/core/StatusDot';
import {Heading, Text} from '@astryxdesign/core/Text';
import {TextInput} from '@astryxdesign/core/TextInput';
import {useToast} from '@astryxdesign/core/Toast';
import {CADetailsDisclosure} from '../../components/CADetailsDisclosure';
import {apiGet, apiPost, apiUpload} from '../../lib/api';
import {formatInr} from '../../lib/constants';
import type {BrandProfile, SafeEndState} from '../../lib/types';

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
    return 'Review needed';
  }
  if (state === 'hard_integrity_block') {
    return 'Blocked';
  }
  return 'Ready';
}

export function BankingConnectSection({profile, isSampleMode, onUpdated}: BankingConnectSectionProps) {
  const showToast = useToast();
  const [bankName, setBankName] = useState(isSampleMode ? 'HDFC Bank' : '');
  const [openingBalance, setOpeningBalance] = useState('');
  const [summary, setSummary] = useState('');
  const [caDetail, setCaDetail] = useState('');
  const [resultState, setResultState] = useState<SafeEndState | null>(null);
  const [isBusy, setIsBusy] = useState(false);
  const fileRef = useRef<HTMLInputElement | null>(null);

  useEffect(() => {
    setBankName(isSampleMode ? 'HDFC Bank' : '');
    setOpeningBalance('');
    setSummary('');
    setCaDetail('');
    setResultState(null);
  }, [isSampleMode]);

  async function handleBankCsv(file?: File) {
    if (!file) {
      return;
    }
    setIsBusy(true);
    const fd = new FormData();
    fd.append('file', file);
    fd.append('brand_name', profile.brand_name);
    fd.append('bank_name', bankName.trim() || 'Bank');
    const typedOpening = openingBalance.trim();
    if (typedOpening) {
      fd.append('opening_balance', typedOpening);
    }
    const res = await apiUpload<BankCsvResult>('/api/v1/banking/upload-csv', fd);
    setIsBusy(false);
    setResultState(res.safeEndState);
    if (res.safeEndState === 'hard_integrity_block') {
      const message =
        res.error || res.data.plain_english_summary || 'Bank statement could not be verified.';
      setSummary(message);
      setCaDetail('');
      showToast({body: message, type: 'error', uniqueID: 'bank-csv-err'});
      return;
    }
    if (res.error && !res.data.rows_processed) {
      setSummary(res.error);
      setCaDetail('');
      showToast({body: res.error, type: 'error', uniqueID: 'bank-csv-err'});
      return;
    }
    setSummary(res.data.plain_english_summary || 'Bank statement checked.');
    setCaDetail(buildCaDetail(res.data));
    showToast({
      body:
        res.safeEndState === 'needs_review'
          ? 'Bank statement needs review — see the summary below.'
          : 'Bank statement verified cleanly.',
      type: 'info',
      uniqueID: res.safeEndState === 'needs_review' ? 'bank-csv-review' : 'bank-csv-ok',
    });
    await onUpdated();
  }

  async function previewSampleBank() {
    setIsBusy(true);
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
        setSummary(message);
        setCaDetail('');
        showToast({body: message, type: 'error', uniqueID: 'bank-sample-err'});
      } else {
        setSummary(res.data.plain_english_summary || 'Sample bank match finished.');
        setCaDetail(buildCaDetail(res.data));
      }
      await onUpdated();
    }
    setIsBusy(false);
  }

  return (
    <Card padding={4} variant="muted">
      <VStack gap={3}>
        <HStack hAlign="between" vAlign="center" wrap="wrap" gap={2}>
          <VStack gap={0.5}>
            <Heading level={4}>Business Bank Account (CSV Statement Recon)</Heading>
            <Text type="supporting" color="secondary">
              CSV-only bank statement reconciliation for HDFC, ICICI, SBI, Axis, Kotak, and IDFC First.
              Live bank sync is disabled. Negative CC/OD opening balances like -50000.00 are supported.
            </Text>
          </VStack>
          <StatusDot variant={statusVariant(resultState)} label={statusLabel(resultState)} />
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
            placeholder="Leave blank to auto-read from statement"
            value={openingBalance}
            onChange={setOpeningBalance}
            width={200}
          />
          <Button
            label="Upload bank CSV"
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
            accept=".csv,text/csv"
            hidden
            onChange={(e) => {
              void handleBankCsv(e.target.files?.[0]);
              e.target.value = '';
            }}
          />
        </HStack>

        {summary && <Text type="supporting">{summary}</Text>}
        {caDetail && <CADetailsDisclosure details={caDetail} />}
      </VStack>
    </Card>
  );
}
