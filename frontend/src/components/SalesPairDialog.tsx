import {useEffect, useRef, useState} from 'react';
import {Banner} from '@astryxdesign/core/Banner';
import {Button} from '@astryxdesign/core/Button';
import {HStack, StackItem, VStack} from '@astryxdesign/core/Stack';
import {Text} from '@astryxdesign/core/Text';
import {StatusDot} from '@astryxdesign/core/StatusDot';
import {apiPost, importExternalInvoices} from '../lib/api';
import {formatInr, formatMonth, plainText} from '../lib/constants';
import {readSpreadsheetAsCsv} from '../lib/fileRouter';
import type {BrandProfile, WorkspaceSalesSaveResponse} from '../lib/types';
import {AppDialog} from './AppDialog';

export interface SalesPairSeed {
  slot: 'shopify' | 'shiprocket' | 'razorpay';
  filename: string;
  csvText: string;
}

interface SalesPairDialogProps {
  isOpen: boolean;
  initialSeed: SalesPairSeed | null;
  profile: BrandProfile;
  onClose: () => void;
  onCompleted: (summaryText: string) => void;
}

export function SalesPairDialog({
  isOpen,
  initialSeed,
  profile,
  onClose,
  onCompleted,
}: SalesPairDialogProps) {
  const [shopifyCsv, setShopifyCsv] = useState('');
  const [shopifyName, setShopifyName] = useState('');
  const [shiprocketCsv, setShiprocketCsv] = useState('');
  const [shiprocketName, setShiprocketName] = useState('');
  const [razorpayCsv, setRazorpayCsv] = useState('');
  const [razorpayName, setRazorpayName] = useState('');
  const [externalInvCsv, setExternalInvCsv] = useState('');
  const [externalInvName, setExternalInvName] = useState('');
  const [isSaving, setIsSaving] = useState(false);
  const [error, setError] = useState('');
  const [canReplaceOldMonth, setCanReplaceOldMonth] = useState(false);

  const shopifyRef = useRef<HTMLInputElement | null>(null);
  const shiprocketRef = useRef<HTMLInputElement | null>(null);
  const razorpayRef = useRef<HTMLInputElement | null>(null);
  const externalInvRef = useRef<HTMLInputElement | null>(null);

  useEffect(() => {
    if (!initialSeed) {
      return;
    }
    setError('');
    setCanReplaceOldMonth(false);
    if (initialSeed.slot === 'shopify') {
      setShopifyCsv(initialSeed.csvText);
      setShopifyName(initialSeed.filename);
    } else if (initialSeed.slot === 'shiprocket') {
      setShiprocketCsv(initialSeed.csvText);
      setShiprocketName(initialSeed.filename);
    } else {
      setRazorpayCsv(initialSeed.csvText);
      setRazorpayName(initialSeed.filename);
    }
  }, [initialSeed]);

  async function handleFilePick(
    slot: 'shopify' | 'shiprocket' | 'razorpay' | 'external_inv',
    file?: File,
  ) {
    if (!file) {
      return;
    }
    const converted = await readSpreadsheetAsCsv(file);
    if (!converted.ok) {
      setError(converted.error || 'Could not read that spreadsheet.');
      setCanReplaceOldMonth(false);
      return;
    }
    const text = converted.csvText;
    setError('');
    setCanReplaceOldMonth(false);
    if (slot === 'shopify') {
      setShopifyCsv(text);
      setShopifyName(file.name);
    } else if (slot === 'shiprocket') {
      setShiprocketCsv(text);
      setShiprocketName(file.name);
    } else if (slot === 'razorpay') {
      setRazorpayCsv(text);
      setRazorpayName(file.name);
    } else {
      setExternalInvCsv(text);
      setExternalInvName(file.name);
    }
  }

  async function handleRun(replaceOldMonths = false) {
    if (!shopifyCsv.trim()) {
      setError('Please attach your Shopify Orders CSV first.');
      return;
    }
    setIsSaving(true);
    setError('');
    setCanReplaceOldMonth(false);
    const res = await apiPost<WorkspaceSalesSaveResponse>('/api/v1/workspace/sales/save', {
      seller_state: profile.brand_state,
      shopify_csv: shopifyCsv,
      shiprocket_csv: shiprocketCsv,
      razorpay_csv: razorpayCsv,
      ...(replaceOldMonths ? {replace_old_months: true} : {}),
    });
    let extNote = '';
    if (externalInvCsv.trim() && res.data.summary) {
      const extRes = await importExternalInvoices({
        csv_text: externalInvCsv,
        filename: externalInvName,
      });
      if (extRes.ok && extRes.data.plain_english_summary) {
        extNote = ` ${plainText(extRes.data.plain_english_summary)}`;
      }
    }
    setIsSaving(false);
    const s = res.data.summary;
    if (!s && (!res.ok || res.error || res.safeEndState === 'hard_integrity_block')) {
      const where = [
        res.data.row ? `Row ${res.data.row}` : '',
        res.data.column ? `column ${res.data.column}` : '',
      ]
        .filter(Boolean)
        .join(', ');
      const reason = plainText(res.error) || 'Lemon could not save these sales.';
      setError(where ? `${reason} ${where.charAt(0).toUpperCase()}${where.slice(1)}.` : reason);
      setCanReplaceOldMonth(res.data.error_code === 'OLD_MONTH_WOULD_BE_REPLACED');
      return;
    }
    const affected =
      res.data.affected_periods && res.data.affected_periods.length > 0
        ? res.data.affected_periods
        : res.data.return_period
          ? [res.data.return_period]
          : [];
    const periodsText = affected.map(formatMonth).filter(Boolean).join(' & ');
    const savedCount = Object.values(res.data.orders_merged_by_period || {}).reduce(
      (total, count) => total + (Number.isFinite(count) ? count : 0),
      0,
    );
    const orders =
      savedCount > 0 ? `${savedCount} order${savedCount === 1 ? '' : 's'}` : 'your orders';
    const savedNote = periodsText ? `Saved ${orders} in ${periodsText}. ` : '';
    const fallback = `Checked sales (${formatInr(s?.net_gst_sales_total)}) and bank payouts (${formatInr(s?.bank_received_total)}).`;
    onCompleted(`${savedNote}${plainText(s?.plain_english_summary) || fallback}${extNote}`);
    onClose();
  }

  const fileRows = [
    {
      kind: 'shopify' as const,
      title: '1. Shopify orders',
      hint: 'Needed',
      fileName: shopifyName,
      isReady: Boolean(shopifyCsv),
      inputRef: shopifyRef,
    },
    {
      kind: 'shiprocket' as const,
      title: '2. Shiprocket COD and returns',
      hint: 'Optional',
      fileName: shiprocketName,
      isReady: Boolean(shiprocketCsv),
      inputRef: shiprocketRef,
    },
    {
      kind: 'razorpay' as const,
      title: '3. Razorpay payouts',
      hint: 'Optional',
      fileName: razorpayName,
      isReady: Boolean(razorpayCsv),
      inputRef: razorpayRef,
    },
    {
      kind: 'external_inv' as const,
      title: '4. Invoice app file (Unicommerce / EasyEcom / GST app)',
      hint: 'Optional — matches real invoice numbers 100%',
      fileName: externalInvName,
      isReady: Boolean(externalInvCsv),
      inputRef: externalInvRef,
    },
  ];

  return (
    <AppDialog
      title="Match this month's sales & payouts"
      isOpen={isOpen}
      onClose={onClose}
      width={520}>
      <Text color="secondary">
        Add your Shopify orders export and (optionally) your shipping and payment gateway CSVs.
        Lemon splits orders by order month and merges repeat uploads by order number.
      </Text>

      <VStack gap={3}>
        {fileRows.map((row) => (
          <HStack key={row.kind} vAlign="center" gap={3}>
            <StackItem size="fill">
              <HStack gap={2} vAlign="center">
                <StatusDot
                  variant={row.isReady ? 'success' : 'neutral'}
                  label={row.isReady ? 'Ready' : row.hint}
                />
                <VStack gap={0}>
                  <Text weight="medium">{row.title}</Text>
                  <Text type="supporting" color="secondary">
                    {row.fileName || row.hint}
                  </Text>
                </VStack>
              </HStack>
            </StackItem>
            <StackItem>
              <Button
                label={row.isReady ? 'Change' : 'Choose CSV'}
                variant={row.kind === 'shopify' && !row.isReady ? 'primary' : 'secondary'}
                size="sm"
                onClick={() => row.inputRef.current?.click()}
              />
            </StackItem>
            <input
              ref={row.inputRef}
              type="file"
              accept=".csv,.xlsx,.xls,text/csv,application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
              hidden
              onChange={(e) => void handleFilePick(row.kind, e.target.files?.[0])}
            />
          </HStack>
        ))}
      </VStack>

      {error && (
        <Banner
          status={canReplaceOldMonth ? 'warning' : 'error'}
          collapsible={false}
          title={error}
          endContent={
            canReplaceOldMonth ? (
              <Button
                label="Replace the old month"
                variant="secondary"
                size="sm"
                isLoading={isSaving}
                onClick={() => void handleRun(true)}
              />
            ) : undefined
          }
        />
      )}

      <HStack hAlign="end" gap={2}>
        <Button label="Cancel" variant="ghost" onClick={onClose} />
        <Button
          label="Check my month's sales"
          variant="primary"
          isLoading={isSaving}
          onClick={() => void handleRun()}
        />
      </HStack>
    </AppDialog>
  );
}
