import {useRef, useState} from 'react';
import {Banner} from '@astryxdesign/core/Banner';
import {Button} from '@astryxdesign/core/Button';
import {Card} from '@astryxdesign/core/Card';
import {Divider} from '@astryxdesign/core/Divider';
import {HStack, VStack} from '@astryxdesign/core/Stack';
import {StatusDot} from '@astryxdesign/core/StatusDot';
import {Heading, Text} from '@astryxdesign/core/Text';
import {useToast} from '@astryxdesign/core/Toast';
import {CADetailsDisclosure} from '../../components/CADetailsDisclosure';
import {importMarketplaceCsv} from '../../lib/api';
import {formatInr, isCorporateEntity} from '../../lib/constants';
import type {BrandProfile, SafeEndState} from '../../lib/types';

interface MarketplacesConnectSectionProps {
  profile: BrandProfile;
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

export function MarketplacesConnectSection({profile}: MarketplacesConnectSectionProps) {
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
  const [summary, setSummary] = useState('');
  const [caDetails, setCaDetails] = useState('');
  const [alerts, setAlerts] = useState<string[]>([]);

  const amazonMtrRef = useRef<HTMLInputElement | null>(null);
  const amazonSettlementRef = useRef<HTMLInputElement | null>(null);
  const flipkartSalesRef = useRef<HTMLInputElement | null>(null);
  const flipkartSettlementRef = useRef<HTMLInputElement | null>(null);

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
          ? 'Choose your Amazon MTR tax report CSV first.'
          : 'Choose your Flipkart sales CSV first.',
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
    setIsBusy(null);
    const data = res.data;
    const state = data.safe_end_state || res.safeEndState;
    setResultState(state);
    const exceptionNotes = (data.exceptions || [])
      .map((item) =>
        item.narration ? `${item.code ? `${item.code}: ` : ''}${item.narration}` : '',
      )
      .filter(Boolean);
    const warningNotes = (data.warnings || []).filter(Boolean);
    setAlerts([...exceptionNotes.slice(0, 4), ...warningNotes.slice(0, 2)]);
    setSummary(
      data.plain_english_summary ||
        res.error ||
        (state === 'auto_verified'
          ? 'Marketplace CSV saved and reconciled.'
          : 'Marketplace CSV imported — review the notes below.'),
    );
    const rec = data.reconciliation;
    const details = [
      `Rows parsed: ${data.rows_parsed ?? 0}`,
      `Channel lines: ${(data.lines_generated || []).length}`,
      rec ? `Net sales: ${formatInr(rec.net_sales_revenue_inr)}` : '',
      rec ? `Statutory TCS: ${formatInr(rec.total_statutory_tcs_inr)}` : '',
      rec ? `Books balanced: ${rec.books_balanced ? 'Yes' : 'No'}` : '',
    ]
      .filter(Boolean)
      .join(' | ');
    setCaDetails(details);
    showToast({
      body:
        state === 'auto_verified'
          ? 'Marketplace CSV saved to your workspace and verified.'
          : state === 'hard_integrity_block'
            ? 'Marketplace CSV blocked — see the notes below.'
            : 'Marketplace CSV imported — review the notes below.',
      type: state === 'hard_integrity_block' ? 'error' : 'info',
      uniqueID: state === 'auto_verified' ? 'marketplace-ok' : 'marketplace-review',
    });
  }

  return (
    <Card padding={4} variant="muted">
      <VStack gap={3}>
        <HStack hAlign="between" vAlign="center" wrap="wrap" gap={2}>
          <VStack gap={0.5}>
            <Heading level={4}>Marketplaces &amp; GST signing</Heading>
            <Text type="supporting" color="secondary">
              Upload Amazon MTR + settlement CSVs or Flipkart sales + settlement CSVs.
              Lemon reconciles 0.5% marketplace TCS and saves the totals to your workspace.
            </Text>
          </VStack>
          <StatusDot variant={statusVariant(resultState)} label={statusLabel(resultState)} />
        </HStack>

        <VStack gap={2}>
          <Text weight="medium">Amazon India (MTR + Settlement)</Text>
          <HStack gap={2} wrap="wrap" vAlign="center">
            <Button
              label={amazonMtrName || 'Choose MTR CSV'}
              variant={amazonMtrCsv ? 'secondary' : 'primary'}
              size="sm"
              onClick={() => amazonMtrRef.current?.click()}
            />
            <Button
              label={amazonSettlementName || 'Settlement TSV (optional)'}
              variant="secondary"
              size="sm"
              onClick={() => amazonSettlementRef.current?.click()}
            />
            <Button
              label="Import Amazon CSVs"
              variant="primary"
              size="sm"
              isLoading={isBusy === 'amazon'}
              isDisabled={!amazonMtrCsv}
              onClick={() => void handleImport('amazon')}
            />
          </HStack>
        </VStack>

        <Divider />

        <VStack gap={2}>
          <Text weight="medium">Flipkart (Sales + Settlement)</Text>
          <HStack gap={2} wrap="wrap" vAlign="center">
            <Button
              label={flipkartSalesName || 'Choose Sales CSV'}
              variant={flipkartSalesCsv ? 'secondary' : 'primary'}
              size="sm"
              onClick={() => flipkartSalesRef.current?.click()}
            />
            <Button
              label={flipkartSettlementName || 'Settlement CSV (optional)'}
              variant="secondary"
              size="sm"
              onClick={() => flipkartSettlementRef.current?.click()}
            />
            <Button
              label="Import Flipkart CSVs"
              variant="primary"
              size="sm"
              isLoading={isBusy === 'flipkart'}
              isDisabled={!flipkartSalesCsv}
              onClick={() => void handleImport('flipkart')}
            />
          </HStack>
        </VStack>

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

        {alerts.length > 0 && (
          <Banner
            status="warning"
            collapsible={false}
            title="Review notes"
            description={alerts.join(' · ')}
          />
        )}

        {summary && <Text type="supporting">{summary}</Text>}
        {caDetails && <CADetailsDisclosure details={caDetails} />}

        <HStack>
          <CADetailsDisclosure
            details={`Filing auth rule: ${isCorp ? 'Class 3 Director DSC mandatory for companies/LLPs (CGST Rule 26(1)).' : 'EVC Phone OTP allowed for solo proprietorships & partnerships.'}`}
          />
        </HStack>
      </VStack>
    </Card>
  );
}
