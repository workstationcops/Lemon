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
import type {BrandProfile} from '../../lib/types';

interface BankingConnectSectionProps {
  profile: BrandProfile;
  isSampleMode: boolean;
  onUpdated: () => Promise<void>;
}

export function BankingConnectSection({profile, isSampleMode, onUpdated}: BankingConnectSectionProps) {
  const showToast = useToast();
  const [bankName, setBankName] = useState(isSampleMode ? 'HDFC Bank' : '');
  const [openingBalance, setOpeningBalance] = useState('0.00');
  const [summary, setSummary] = useState('');
  const [caDetail, setCaDetail] = useState('');
  const [isBusy, setIsBusy] = useState(false);
  const fileRef = useRef<HTMLInputElement | null>(null);

  useEffect(() => {
    setBankName(isSampleMode ? 'HDFC Bank' : '');
    setSummary('');
    setCaDetail('');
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
    fd.append('opening_balance', openingBalance.trim() || '0.00');
    const res = await apiUpload<{
      rows_processed?: number;
      matched_count?: number;
      computed_closing_balance?: string;
      plain_english_summary?: string;
      error?: string;
    }>('/api/v1/banking/upload-csv', fd);
    setIsBusy(false);
    if (res.error && !res.data.rows_processed) {
      showToast({body: res.error, type: 'error', uniqueID: 'bank-csv-err'});
      return;
    }
    setSummary(res.data.plain_english_summary || 'Bank statement checked.');
    setCaDetail(
      `Rows: ${res.data.rows_processed ?? 0} | Matched: ${res.data.matched_count ?? 0} | Closing balance: ${formatInr(res.data.computed_closing_balance)}`,
    );
    showToast({body: 'Bank statement checked cleanly.', type: 'info', uniqueID: 'bank-csv-ok'});
    await onUpdated();
  }

  async function previewSampleBank() {
    setIsBusy(true);
    const sample = await apiGet<{
      bank_meta?: {bank_name?: string; account_masked?: string; opening_balance?: string; closing_balance?: string};
      statement_csv?: string;
    }>('/api/v1/banking/sample-bundle');
    if (sample.ok && sample.data.statement_csv) {
      const res = await apiPost<{
        rows_processed?: number;
        matched_count?: number;
        computed_closing_balance?: string;
        plain_english_summary?: string;
      }>('/api/v1/banking/reconcile', {
        brand_name: profile.brand_name,
        bank_name: sample.data.bank_meta?.bank_name || bankName,
        account_masked: sample.data.bank_meta?.account_masked || 'XXXXXX4821',
        rail: 'csv_statement_upload',
        opening_balance: sample.data.bank_meta?.opening_balance || '0.00',
        closing_balance: sample.data.bank_meta?.closing_balance || '0.00',
        statement_csv: sample.data.statement_csv,
        persist_audit: true,
      });
      setSummary(res.data.plain_english_summary || 'Sample bank match finished.');
      setCaDetail(
        `Matched ${res.data.matched_count ?? 0}/${res.data.rows_processed ?? 0} rows | Closing balance ${formatInr(res.data.computed_closing_balance)}`,
      );
      await onUpdated();
    }
    setIsBusy(false);
  }

  return (
    <Card padding={4} variant="muted">
      <VStack gap={3}>
        <HStack hAlign="between" vAlign="center" wrap="wrap" gap={2}>
          <VStack gap={0.5}>
            <Heading level={4}>Business Bank Account</Heading>
            <Text type="supporting" color="secondary">
              Upload your bank CSV statement to match payouts, tax challans, and bank fees.
            </Text>
          </VStack>
          <StatusDot variant={summary ? 'success' : 'neutral'} label={summary ? 'Checked' : 'Ready'} />
        </HStack>

        <HStack gap={2} vAlign="end" wrap="wrap">
          <TextInput
            label="Bank name"
            placeholder="e.g. HDFC Bank, ICICI Bank"
            value={bankName}
            onChange={setBankName}
            width={200}
          />
          <TextInput
            label="Opening balance (₹)"
            value={openingBalance}
            onChange={setOpeningBalance}
            width={160}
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
