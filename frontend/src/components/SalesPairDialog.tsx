import {useEffect, useRef, useState} from 'react';
import {Button} from '@astryxdesign/core/Button';
import {Dialog, DialogHeader} from '@astryxdesign/core/Dialog';
import {HStack, VStack} from '@astryxdesign/core/Stack';
import {Text} from '@astryxdesign/core/Text';
import {StatusDot} from '@astryxdesign/core/StatusDot';
import {useToast} from '@astryxdesign/core/Toast';
import {apiPost} from '../lib/api';
import type {BrandProfile, WorkspaceSalesSaveResponse} from '../lib/types';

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

const MONTH_LABELS = [
  'Jan',
  'Feb',
  'Mar',
  'Apr',
  'May',
  'Jun',
  'Jul',
  'Aug',
  'Sep',
  'Oct',
  'Nov',
  'Dec',
];

function formatReturnPeriod(period: string): string {
  const match = /^(\d{2})(\d{4})$/.exec(period.trim());
  if (!match) {
    return period;
  }
  const monthIndex = Number.parseInt(match[1], 10) - 1;
  const month = MONTH_LABELS[monthIndex];
  return month ? `${month} ${match[2]}` : period;
}

export function SalesPairDialog({
  isOpen,
  initialSeed,
  profile,
  onClose,
  onCompleted,
}: SalesPairDialogProps) {
  const showToast = useToast();
  const [shopifyCsv, setShopifyCsv] = useState('');
  const [shopifyName, setShopifyName] = useState('');
  const [shiprocketCsv, setShiprocketCsv] = useState('');
  const [shiprocketName, setShiprocketName] = useState('');
  const [razorpayCsv, setRazorpayCsv] = useState('');
  const [razorpayName, setRazorpayName] = useState('');
  const [isSaving, setIsSaving] = useState(false);

  const shopifyRef = useRef<HTMLInputElement | null>(null);
  const shiprocketRef = useRef<HTMLInputElement | null>(null);
  const razorpayRef = useRef<HTMLInputElement | null>(null);

  useEffect(() => {
    if (!initialSeed) {
      return;
    }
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

  async function handleFilePick(slot: 'shopify' | 'shiprocket' | 'razorpay', file?: File) {
    if (!file) {
      return;
    }
    const text = await file.text();
    if (slot === 'shopify') {
      setShopifyCsv(text);
      setShopifyName(file.name);
    } else if (slot === 'shiprocket') {
      setShiprocketCsv(text);
      setShiprocketName(file.name);
    } else {
      setRazorpayCsv(text);
      setRazorpayName(file.name);
    }
  }

  async function handleRun() {
    if (!shopifyCsv.trim()) {
      showToast({
        body: 'Please attach your Shopify Orders CSV first.',
        type: 'error',
        uniqueID: 'sales-missing-shopify',
      });
      return;
    }
    setIsSaving(true);
    const res = await apiPost<WorkspaceSalesSaveResponse>('/api/v1/workspace/sales/save', {
      seller_state: profile.brand_state,
      shopify_csv: shopifyCsv,
      shiprocket_csv: shiprocketCsv,
      razorpay_csv: razorpayCsv,
    });
    setIsSaving(false);
    if (res.error && !res.data.summary) {
      const details = [
        res.data.error_code ? `[${res.data.error_code}]` : '',
        res.data.row ? `Row ${res.data.row}` : '',
        res.data.column ? `Column ${res.data.column}` : '',
      ]
        .filter(Boolean)
        .join(' ');
      showToast({
        body: details ? `${res.error} ${details}` : res.error,
        type: 'error',
        uniqueID: 'sales-run-err',
      });
      return;
    }
    const s = res.data.summary;
    const affected =
      res.data.affected_periods && res.data.affected_periods.length > 0
        ? res.data.affected_periods
        : res.data.return_period
          ? [res.data.return_period]
          : [];
    const periodsText = affected.map(formatReturnPeriod).join(' & ');
    const mergedCounts = Object.values(res.data.orders_merged_by_period || {}).reduce(
      (total, count) => total + (Number.isFinite(count) ? count : 0),
      0,
    );
    const periodNote = periodsText
      ? `Saved orders into ${periodsText} — merged by order number${mergedCounts > 0 ? ` (${mergedCounts} order${mergedCounts === 1 ? '' : 's'} total)` : ''}. `
      : '';
    const fallback = `Checked sales (₹${s?.net_gst_sales_total ?? '0.00'}) and bank payouts (₹${s?.bank_received_total ?? '0.00'}).`;
    const msg = `${periodNote}${s?.plain_english_summary || fallback}`;
    onCompleted(msg);
    onClose();
  }

  return (
    <Dialog isOpen={isOpen} onOpenChange={(open) => !open && onClose()} width={520} padding={5}>
      <VStack gap={4}>
        <DialogHeader
          title="Match this month's sales & payouts"
          onOpenChange={(open) => !open && onClose()}
        />
        <Text color="secondary">
          Add your Shopify orders export and (optionally) your shipping and payment gateway CSVs.
          Lemon splits orders by order month and merges repeat uploads by order number.
        </Text>

        <VStack gap={3}>
          <HStack hAlign="between" vAlign="center" gap={3}>
            <HStack gap={2} vAlign="center">
              <StatusDot
                variant={shopifyCsv ? 'success' : 'neutral'}
                label={shopifyCsv ? 'Ready' : 'Needed'}
              />
              <Text weight="medium">1. Shopify Orders CSV</Text>
            </HStack>
            <Button
              label={shopifyName || 'Choose CSV'}
              variant={shopifyCsv ? 'secondary' : 'primary'}
              size="sm"
              onClick={() => shopifyRef.current?.click()}
            />
          </HStack>

          <HStack hAlign="between" vAlign="center" gap={3}>
            <HStack gap={2} vAlign="center">
              <StatusDot
                variant={shiprocketCsv ? 'success' : 'neutral'}
                label={shiprocketCsv ? 'Ready' : 'Optional'}
              />
              <Text weight="medium">2. Shiprocket COD / Returns CSV</Text>
            </HStack>
            <Button
              label={shiprocketName || 'Optional'}
              variant="secondary"
              size="sm"
              onClick={() => shiprocketRef.current?.click()}
            />
          </HStack>

          <HStack hAlign="between" vAlign="center" gap={3}>
            <HStack gap={2} vAlign="center">
              <StatusDot
                variant={razorpayCsv ? 'success' : 'neutral'}
                label={razorpayCsv ? 'Ready' : 'Optional'}
              />
              <Text weight="medium">3. Razorpay Payouts CSV</Text>
            </HStack>
            <Button
              label={razorpayName || 'Optional'}
              variant="secondary"
              size="sm"
              onClick={() => razorpayRef.current?.click()}
            />
          </HStack>
        </VStack>

        <input
          ref={shopifyRef}
          type="file"
          accept=".csv,text/csv"
          hidden
          onChange={(e) => void handleFilePick('shopify', e.target.files?.[0])}
        />
        <input
          ref={shiprocketRef}
          type="file"
          accept=".csv,text/csv"
          hidden
          onChange={(e) => void handleFilePick('shiprocket', e.target.files?.[0])}
        />
        <input
          ref={razorpayRef}
          type="file"
          accept=".csv,text/csv"
          hidden
          onChange={(e) => void handleFilePick('razorpay', e.target.files?.[0])}
        />

        <HStack hAlign="end" gap={2}>
          <Button label="Cancel" variant="ghost" onClick={onClose} />
          <Button
            label="Check my month's sales"
            variant="primary"
            isLoading={isSaving}
            onClick={() => void handleRun()}
          />
        </HStack>
      </VStack>
    </Dialog>
  );
}
