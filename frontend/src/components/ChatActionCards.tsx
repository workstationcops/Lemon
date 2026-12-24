import {useState} from 'react';
import {Banner} from '@astryxdesign/core/Banner';
import {Button} from '@astryxdesign/core/Button';
import {Card} from '@astryxdesign/core/Card';
import {useClipboard} from '@astryxdesign/core/hooks';
import {List, ListItem} from '@astryxdesign/core/List';
import {MetadataList, MetadataListItem} from '@astryxdesign/core/MetadataList';
import {Selector} from '@astryxdesign/core/Selector';
import {HStack, VStack} from '@astryxdesign/core/Stack';
import {StatusDot} from '@astryxdesign/core/StatusDot';
import {Text} from '@astryxdesign/core/Text';
import {TextInput} from '@astryxdesign/core/TextInput';
import {useToast} from '@astryxdesign/core/Toast';
import {
  cleanNumber,
  invoiceMemoryKeys,
  nextInvoiceNumber,
  NOT_IN_RETURN,
} from '../features/helpers/shared';
import {apiPost, approveCleanBills, logVendorNudges} from '../lib/api';
import {INDIAN_STATES, formatDay, formatInr, getTodayIsoDate} from '../lib/constants';
import type {BrandProfile, NavDestination} from '../lib/types';
import {InvoicePreviewFrame} from './InvoicePreviewFrame';

interface ChatActionCardProps {
  turnId: string;
  cardType: string;
  cardData: Record<string, unknown>;
  profile: BrandProfile;
  isSampleMode: boolean;
  onMutated: () => Promise<void>;
  onJumpToNav: (dest: NavDestination) => void;
}

interface CleanBillItem {
  bill_id: string;
  vendor_name: string;
  invoice_no: string;
  invoice_date?: string;
  total_amount: string;
}

interface HeldBillItem {
  bill_id: string;
  vendor_name: string;
  invoice_no: string;
  total_amount: string;
  reason: string;
}

interface ReminderItem {
  vendor_name: string;
  vendor_gstin: string;
  invoice_no: string;
  invoice_date?: string;
  stuck_itc: string;
  reason: string;
  whatsapp_message: string;
  whatsapp_url: string;
  return_period: string;
  invoices?: Array<{return_period: string; invoice_no: string; stuck_itc: string}>;
}

function bills(count: number): string {
  return `${count} bill${count === 1 ? '' : 's'}`;
}

interface InvoiceCreatedResult {
  invoice_no?: string;
  grand_total?: string;
  html_preview?: string;
  validation_errors?: string[];
  error?: string;
}

export function ChatActionCards({
  turnId,
  cardType,
  cardData,
  profile,
  isSampleMode,
  onMutated,
  onJumpToNav,
}: ChatActionCardProps) {
  const showToast = useToast();
  const clipboard = useClipboard();

  const [isBusy, setIsBusy] = useState(false);
  const [approveOutcome, setApproveOutcome] = useState<{
    approvedCount: number;
    skippedCount: number;
    error: string;
  } | null>(null);

  const {number: lastNumberKey, address: addressKey} = invoiceMemoryKeys(profile.brand_id);
  const lastInvoiceNo = () =>
    isSampleMode ? '' : window.localStorage.getItem(lastNumberKey) || '';
  const initialBusinessAddress = isSampleMode
    ? 'Lower Parel, Mumbai'
    : typeof window !== 'undefined'
      ? window.localStorage.getItem(addressKey) || ''
      : '';

  const [invoiceNo, setInvoiceNo] = useState(
    () => nextInvoiceNumber(lastInvoiceNo()) || String(cardData.invoice_no || ''),
  );
  const [sellerAddress, setSellerAddress] = useState(initialBusinessAddress);
  const [buyerName, setBuyerName] = useState(String(cardData.buyer_name || ''));
  const [buyerState, setBuyerState] = useState(
    String(cardData.buyer_state || profile.brand_state || 'MH'),
  );
  const [buyerGstin, setBuyerGstin] = useState(String(cardData.buyer_gstin || ''));
  const [buyerAddress, setBuyerAddress] = useState('');
  const [selectedHsn, setSelectedHsn] = useState(String(cardData.hsn_code || ''));
  const [qtyInput, setQtyInput] = useState(String(cardData.quantity || '1'));
  const [unitPriceInput, setUnitPriceInput] = useState(String(cardData.unit_price || '0.00'));
  const [productDescInput, setProductDescInput] = useState(
    String(cardData.product_description || 'Goods'),
  );
  const [invoiceResult, setInvoiceResult] = useState<InvoiceCreatedResult | null>(null);
  const [invoiceError, setInvoiceError] = useState('');
  const [remindersConfirmed, setRemindersConfirmed] = useState(false);
  const [remindedNames, setRemindedNames] = useState<string[]>([]);

  if (cardType === 'action_approve_bills') {
    const billIds = Array.isArray(cardData.bill_ids)
      ? cardData.bill_ids.map(String).filter(Boolean)
      : [];
    const cleanItems = Array.isArray(cardData.clean_items)
      ? (cardData.clean_items as CleanBillItem[])
      : [];
    const heldItems = Array.isArray(cardData.held_items)
      ? (cardData.held_items as HeldBillItem[])
      : [];
    const totalAmount = String(cardData.total_amount || '0.00');

    async function handleConfirmApprove() {
      if (billIds.length === 0 || isBusy) return;
      setIsBusy(true);
      const res = await approveCleanBills(billIds);
      setIsBusy(false);
      if (!res.ok) {
        const msg = res.error || 'Could not approve bills right now.';
        setApproveOutcome({approvedCount: 0, skippedCount: 0, error: msg});
        showToast({body: msg, type: 'error', uniqueID: `chat-approve-err-${turnId}`});
        return;
      }
      const approvedCount = res.data.approved_count ?? 0;
      const skippedCount = res.data.skipped_count ?? 0;
      setApproveOutcome({approvedCount, skippedCount, error: ''});
      showToast({
        body:
          approvedCount > 0
            ? skippedCount > 0
              ? `Approved ${bills(approvedCount)}. ${skippedCount} still need${skippedCount === 1 ? 's' : ''} your check.`
              : `Approved ${bills(approvedCount)}.`
            : 'No bills were approved — check To-Do for any remaining bills.',
        type: 'info',
        uniqueID: `chat-approve-ok-${turnId}`,
      });
      await onMutated();
    }

    return (
      <Card padding={4} variant="muted">
        <VStack gap={3}>
          <HStack hAlign="between" vAlign="center" wrap="wrap" gap={2}>
            <HStack gap={2} vAlign="center">
              <StatusDot
                variant={
                  approveOutcome?.approvedCount
                    ? 'success'
                    : billIds.length > 0
                      ? 'accent'
                      : 'warning'
                }
                label={
                  approveOutcome?.approvedCount
                    ? `Approved ${approveOutcome.approvedCount}`
                    : `${billIds.length} ready`
                }
              />
              <Text weight="semibold">
                {billIds.length > 0
                  ? `${bills(billIds.length)} ready · ${formatInr(totalAmount)}`
                  : 'No bills to approve in one go'}
              </Text>
            </HStack>
            {heldItems.length > 0 && (
              <Button
                label={`Open ${bills(heldItems.length)} in To-Do`}
                variant="ghost"
                size="sm"
                onClick={() => onJumpToNav('todo')}
              />
            )}
          </HStack>

          {cleanItems.length > 0 && (
            <List density="compact" hasDividers>
              {cleanItems.map((b) => (
                <ListItem
                  key={b.bill_id}
                  label={b.vendor_name}
                  description={`Invoice ${b.invoice_no}${b.invoice_date ? ` · ${formatDay(b.invoice_date)}` : ''}`}
                  endContent={<Text weight="medium">{formatInr(b.total_amount)}</Text>}
                />
              ))}
            </List>
          )}

          {heldItems.length > 0 && (
            <Banner
              status="warning"
              collapsible={false}
              title={`${bills(heldItems.length)} left out, each with a question`}
              description={heldItems
                .slice(0, 3)
                .map((h) => `${h.vendor_name}: ${h.reason}`)
                .join(' ')}
            />
          )}

          {approveOutcome && approveOutcome.approvedCount > 0 && (
            <Banner
              status="success"
              collapsible={false}
              title={`Approved ${bills(approveOutcome.approvedCount)}`}
              description={
                approveOutcome.skippedCount > 0
                  ? `${bills(approveOutcome.skippedCount)} left out: already approved, or changed since.`
                  : 'Your books and GST credit are up to date.'
              }
            />
          )}
          {approveOutcome &&
            approveOutcome.approvedCount === 0 &&
            !approveOutcome.error && (
              <Banner
                status="warning"
                collapsible={false}
                title="No bills were approved"
                description="Those bills were already verified or changed before confirmation. Check To-Do for anything still waiting."
              />
            )}
          {approveOutcome?.error && (
            <Banner status="error" collapsible={false} title={approveOutcome.error} />
          )}

          {billIds.length > 0 && !approveOutcome && (
            <HStack gap={2} wrap="wrap">
              <Button
                label={`Confirm & approve ${billIds.length} clean bill${billIds.length === 1 ? '' : 's'}`}
                variant="primary"
                size="sm"
                isLoading={isBusy}
                onClick={() => void handleConfirmApprove()}
              />
            </HStack>
          )}
        </VStack>
      </Card>
    );
  }

  if (cardType === 'action_create_invoice') {
    const missingSellerGstin = Boolean(cardData.missing_business_gstin);
    const sellerGstin = String(cardData.seller_gstin || profile.brand_gstin || '');
    const quantity = cleanNumber(qtyInput, 3);
    const unitPrice = cleanNumber(unitPriceInput);
    const qtyNum = Number(quantity ?? 0);
    const priceNum = Number(unitPrice ?? 0);
    const liveEstimatedTotal =
      Number.isFinite(qtyNum) && qtyNum > 0 && Number.isFinite(priceNum) && priceNum > 0
        ? (qtyNum * priceNum).toFixed(2)
        : String(cardData.grand_total || '0.00');
    const needsBuyerAddress =
      Boolean(cardData.needs_buyer_address) ||
      buyerGstin.trim() !== '' ||
      Number(liveEstimatedTotal) >= 50000;
    const hsnOptions = Array.isArray(cardData.hsn_options)
      ? (cardData.hsn_options as Array<{code: string; description: string; rate_label: string}>)
      : [];

    async function handleConfirmInvoice() {
      if (missingSellerGstin) {
        onJumpToNav('setup');
        return;
      }
      if (!isSampleMode && invoiceNo.trim() && invoiceNo.trim() === lastInvoiceNo()) {
        const next = nextInvoiceNumber(invoiceNo);
        setInvoiceNo(next || invoiceNo);
        setInvoiceError(
          `You already used ${invoiceNo.trim()} for another invoice.${next ? ` The next one is ${next}.` : ''}`,
        );
        return;
      }
      const cleanDesc = productDescInput.trim() || 'Goods';
      const missing = (
        [
          [invoiceNo.trim() !== '', 'the invoice number'],
          [buyerName.trim() !== '', 'the customer name'],
          [sellerAddress.trim() !== '', 'your business address'],
          [quantity !== null && qtyNum > 0, 'the quantity'],
          [unitPrice !== null && priceNum > 0, 'the price'],
          [selectedHsn.trim() !== '', 'the GST category'],
        ] as Array<[boolean, string]>
      )
        .filter(([isFilled]) => !isFilled)
        .map(([, name]) => name);
      if (missing.length > 0) {
        setInvoiceError(`Add ${missing.join(', ')}, then press Make invoice again.`);
        return;
      }
      if (needsBuyerAddress && !buyerAddress.trim()) {
        setInvoiceError('Customer address is required for B2B invoices or invoices of ₹50,000+.');
        return;
      }
      setIsBusy(true);
      setInvoiceError('');
      const res = await apiPost<InvoiceCreatedResult>('/api/v1/invoices/generate', {
        invoice_no: invoiceNo.trim(),
        invoice_date: String(cardData.invoice_date || getTodayIsoDate()),
        supplier_name: String(cardData.seller_name || profile.brand_name),
        supplier_gstin: sellerGstin,
        supplier_address: sellerAddress.trim(),
        supplier_state: String(cardData.seller_state || profile.brand_state),
        buyer_name: buyerName.trim(),
        buyer_gstin: buyerGstin.trim().toUpperCase(),
        buyer_address: buyerAddress.trim(),
        buyer_state: buyerState,
        aato_inr: String(cardData.aato_inr || profile.prior_fy_turnover_inr || '20000000'),
        items: [
          {
            sku: '',
            description: cleanDesc,
            hsn_code: selectedHsn.trim(),
            quantity,
            mrp_inclusive: unitPrice,
            discount_amount: '0',
          },
        ],
      });
      setIsBusy(false);
      if (!res.ok || !res.data.html_preview) {
        const msg =
          res.data.validation_errors?.join(' ') ||
          res.data.error ||
          res.error ||
          'Could not generate the invoice.';
        setInvoiceError(msg);
        showToast({body: msg, type: 'error', uniqueID: `chat-inv-err-${turnId}`});
        return;
      }
      if (!isSampleMode) {
        window.localStorage.setItem(addressKey, sellerAddress.trim());
        window.localStorage.setItem(lastNumberKey, invoiceNo.trim());
      }
      setInvoiceResult(res.data);
      showToast({
        body: `Invoice ${res.data.invoice_no || invoiceNo} for ${buyerName} is ready.`,
        type: 'info',
        uniqueID: `chat-inv-ok-${turnId}`,
      });
    }

    if (missingSellerGstin) {
      return (
        <Card padding={4} variant="muted">
          <VStack gap={3}>
            <Text>Add your business GSTIN in Setup before issuing a GST tax invoice.</Text>
            <HStack>
              <Button
                label="Open Setup"
                variant="primary"
                size="sm"
                onClick={() => onJumpToNav('setup')}
              />
            </HStack>
          </VStack>
        </Card>
      );
    }

    return (
      <Card padding={4} variant="muted">
        <VStack gap={3}>
          <MetadataList columns="multi" orientation="vertical">
            <MetadataListItem label="Customer">{buyerName || 'Enter below'}</MetadataListItem>
            <MetadataListItem label="Order line">
              {`${qtyInput || '1'} × ${productDescInput || 'Goods'} @ ${formatInr(unitPriceInput || '0.00')}`}
            </MetadataListItem>
            <MetadataListItem label="Tax code & rate">
              {selectedHsn
                ? `HSN ${selectedHsn}${cardData.gst_rate_pct && selectedHsn === String(cardData.hsn_code || '') ? ` · ${String(cardData.gst_rate_pct)}% GST` : ''}`
                : 'Enter below'}
            </MetadataListItem>
            <MetadataListItem label="Estimated total">
              {formatInr(liveEstimatedTotal)}
            </MetadataListItem>
          </MetadataList>

          {!invoiceResult?.html_preview && (
            <VStack gap={2}>
              <HStack gap={2} wrap="wrap">
                <TextInput
                  label="Invoice number"
                  value={invoiceNo}
                  onChange={setInvoiceNo}
                  width={180}
                />
                <TextInput
                  label="Customer name"
                  value={buyerName}
                  onChange={setBuyerName}
                  width={220}
                />
                <Selector
                  label="Customer state"
                  options={INDIAN_STATES}
                  value={buyerState}
                  onChange={(v) => v && setBuyerState(v)}
                  width={210}
                />
              </HStack>
              <HStack gap={2} wrap="wrap">
                <TextInput
                  label="Product description"
                  value={productDescInput}
                  onChange={setProductDescInput}
                  width={220}
                />
                <TextInput
                  label="Quantity"
                  value={qtyInput}
                  onChange={setQtyInput}
                  width={100}
                />
                <TextInput
                  label="Unit price (₹)"
                  value={unitPriceInput}
                  onChange={setUnitPriceInput}
                  width={140}
                />
              </HStack>
              <HStack gap={2} wrap="wrap">
                <TextInput
                  label="Your business address"
                  placeholder="Shop / office address, city, PIN"
                  value={sellerAddress}
                  onChange={setSellerAddress}
                  width={260}
                />
                {hsnOptions.length > 0 ? (
                  <Selector
                    label="Product GST category"
                    options={hsnOptions.map((o) => ({
                      value: o.code,
                      label: `${o.code} — ${o.description} (${o.rate_label})`,
                    }))}
                    value={selectedHsn}
                    onChange={(v) => v && setSelectedHsn(v)}
                    width={280}
                  />
                ) : (
                  <TextInput
                    label="Product HSN code"
                    placeholder="e.g. 610910"
                    value={selectedHsn}
                    onChange={setSelectedHsn}
                    width={170}
                  />
                )}
              </HStack>
              <HStack gap={2} wrap="wrap">
                <TextInput
                  label="Customer GSTIN (optional)"
                  placeholder="15-digit B2B GSTIN"
                  value={buyerGstin}
                  onChange={setBuyerGstin}
                  width={200}
                />
                {needsBuyerAddress && (
                  <TextInput
                    label="Customer address"
                    placeholder="Required for B2B or ≥ ₹50,000"
                    value={buyerAddress}
                    onChange={setBuyerAddress}
                    width={260}
                  />
                )}
              </HStack>

              {invoiceError && (
                <Banner status="error" collapsible={false} title={invoiceError} />
              )}

              <HStack>
                <Button
                  label="Make invoice"
                  variant="primary"
                  size="sm"
                  isLoading={isBusy}
                  onClick={() => void handleConfirmInvoice()}
                />
              </HStack>
            </VStack>
          )}

          {invoiceResult?.html_preview && (
            <VStack gap={3}>
              <Banner
                status="success"
                collapsible={false}
                title={`Invoice ${invoiceResult.invoice_no || invoiceNo} is ready (${formatInr(invoiceResult.grand_total)})`}
                description={`Print it or save it as PDF now; Lemon does not keep a copy. ${NOT_IN_RETURN}`}
              />
              <InvoicePreviewFrame
                html={invoiceResult.html_preview}
                invoiceNo={invoiceResult.invoice_no || invoiceNo}
              />
            </VStack>
          )}
        </VStack>
      </Card>
    );
  }

  if (cardType === 'action_whatsapp_reminders') {
    const reminders = Array.isArray(cardData.reminders)
      ? (cardData.reminders as ReminderItem[])
      : [];
    const totalStuck = String(cardData.total_stuck_itc || '0.00');
    const hasGstr2b = Boolean(cardData.has_gstr2b);

    async function markReminded(sent: ReminderItem[]) {
      const res = await logVendorNudges(
        sent.flatMap((r) =>
          (r.invoices ?? []).map((inv) => ({
            return_period: inv.return_period,
            vendor_gstin: r.vendor_gstin,
            vendor_name: r.vendor_name,
            invoice_no: inv.invoice_no,
            channel: 'whatsapp' as const,
            stuck_itc: inv.stuck_itc,
          })),
        ),
      );
      if (!res.ok) {
        showToast({
          body: res.data.error || res.error || 'Could not save that you reminded them.',
          type: 'error',
          uniqueID: `chat-wa-log-err-${turnId}`,
        });
        return;
      }
      setRemindedNames((prev) => [...prev, ...sent.map((r) => r.vendor_name)]);
      await onMutated();
    }
    const notReminded = reminders.filter((r) => !remindedNames.includes(r.vendor_name));

    async function copyAllReminders() {
      if (reminders.length === 0) return;
      const combined = reminders
        .map(
          (r, i) =>
            `${i + 1}. ${r.vendor_name} (${formatInr(r.stuck_itc)}):\n${r.whatsapp_message}`,
        )
        .join('\n\n');
      try {
        await clipboard.copy(combined);
        setRemindersConfirmed(true);
        showToast({
          body: `Copied ${reminders.length} reminder${reminders.length === 1 ? '' : 's'}.`,
          type: 'info',
          uniqueID: `chat-wa-all-${turnId}`,
        });
      } catch {
        showToast({
          body: 'Clipboard access was blocked — use the WhatsApp button on each supplier row instead.',
          type: 'error',
          uniqueID: `chat-wa-err-${turnId}`,
        });
      }
    }

    if (reminders.length === 0) {
      return (
        <HStack>
          <Button
            label={hasGstr2b ? 'View Monthly Filing' : 'Upload GSTR-2B in Monthly Filing'}
            variant="secondary"
            size="sm"
            onClick={() => onJumpToNav('money')}
          />
        </HStack>
      );
    }

    return (
      <Card padding={4} variant="muted">
        <VStack gap={3}>
          <HStack hAlign="between" vAlign="center" wrap="wrap" gap={2}>
            <Text weight="semibold">
              {reminders.length} supplier{reminders.length === 1 ? '' : 's'} to remind ·{' '}
              {formatInr(totalStuck)} credit stuck
            </Text>
            <Button
              label={
                remindersConfirmed
                  ? 'Copied'
                  : reminders.length === 1
                    ? 'Copy the reminder'
                    : `Copy all ${reminders.length} reminders`
              }
              variant={remindersConfirmed ? 'secondary' : 'primary'}
              size="sm"
              onClick={() => void copyAllReminders()}
            />
          </HStack>

          <List density="compact" hasDividers>
            {reminders.map((r, idx) => (
              <ListItem
                key={`${r.vendor_gstin}-${r.invoice_no}-${idx}`}
                label={`${r.vendor_name} · Inv ${r.invoice_no} (${formatInr(r.stuck_itc)} stuck)`}
                description={r.whatsapp_message}
                endContent={
                  <HStack gap={1.5}>
                    <Button
                      label="Copy"
                      variant="ghost"
                      size="sm"
                      onClick={() => {
                        void (async () => {
                          try {
                            await clipboard.copy(r.whatsapp_message);
                            showToast({
                              body: `Copied WhatsApp reminder for ${r.vendor_name}.`,
                              type: 'info',
                              uniqueID: `chat-wa-one-${idx}`,
                            });
                          } catch {
                            showToast({
                              body: 'Could not copy automatically — click WhatsApp to open the message.',
                              type: 'error',
                              uniqueID: `chat-wa-one-err-${idx}`,
                            });
                          }
                        })();
                      }}
                    />
                    <Button
                      label="WhatsApp"
                      variant="secondary"
                      size="sm"
                      href={r.whatsapp_url}
                      target="_blank"
                      rel="noopener noreferrer"
                      onClick={() => {
                        if (!remindedNames.includes(r.vendor_name)) void markReminded([r]);
                      }}
                    />
                  </HStack>
                }
              />
            ))}
          </List>
          {remindersConfirmed && notReminded.length > 0 && (
            <HStack gap={2} vAlign="center" wrap="wrap">
              <Text type="supporting" color="secondary">
                Sent them? Then Lemon knows when to ask again.
              </Text>
              <Button
                label="Yes, I sent them"
                variant="secondary"
                size="sm"
                onClick={() => void markReminded(notReminded)}
              />
            </HStack>
          )}
        </VStack>
      </Card>
    );
  }

  return null;
}
