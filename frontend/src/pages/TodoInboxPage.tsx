import {useEffect, useMemo, useState} from 'react';
import {Badge} from '@astryxdesign/core/Badge';
import {Button} from '@astryxdesign/core/Button';
import {EmptyState} from '@astryxdesign/core/EmptyState';
import {Icon} from '@astryxdesign/core/Icon';
import {
  HStack,
  Layout,
  LayoutContent,
  LayoutHeader,
  LayoutPanel,
  StackItem,
  VStack,
} from '@astryxdesign/core/Layout';
import {List, ListItem} from '@astryxdesign/core/List';
import {ResizeHandle, useResizable} from '@astryxdesign/core/Resizable';
import {StatusDot} from '@astryxdesign/core/StatusDot';
import {Tab, TabList} from '@astryxdesign/core/TabList';
import {Heading, Text} from '@astryxdesign/core/Text';
import {TextInput} from '@astryxdesign/core/TextInput';
import {useClipboard, useMediaQuery} from '@astryxdesign/core/hooks';
import {useToast} from '@astryxdesign/core/Toast';
import {
  ArrowLeftIcon,
  CheckCircleIcon,
  ChevronRightIcon,
} from '@heroicons/react/24/outline';
import {BillDocumentViewer} from '../components/BillDocumentViewer';
import {CADetailsDisclosure} from '../components/CADetailsDisclosure';
import {apiDelete, apiGet, apiPost} from '../lib/api';
import {formatInr} from '../lib/constants';
import type {
  FounderInboxItem,
  FounderInboxResponse,
  HelperId,
  MoneyTab,
  NavDestination,
} from '../lib/types';

interface TodoInboxPageProps {
  inbox: FounderInboxResponse;
  onMutated: () => Promise<void>;
  onJumpToMoneyTab: (tab: MoneyTab, helper?: HelperId) => void;
  onJumpToNav: (dest: NavDestination) => void;
}

type FilterBucket = 'all' | 'approval' | 'money_recovery' | 'deadline';

interface FxQuoteResponse {
  rate: string;
  requested_date: string;
  effective_date: string;
  source_label: string;
  is_live_reference: boolean;
  legal_basis: string;
}

export function TodoInboxPage({
  inbox,
  onMutated,
  onJumpToMoneyTab,
  onJumpToNav,
}: TodoInboxPageProps) {
  const showToast = useToast();
  const clipboard = useClipboard();
  const isNarrow = useMediaQuery('(max-width: 767px)');
  const [bucket, setBucket] = useState<FilterBucket>('all');
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [fieldDraft, setFieldDraft] = useState('');
  const [liveFxQuote, setLiveFxQuote] = useState<FxQuoteResponse | null>(null);
  const [fxLoading, setFxLoading] = useState(false);
  const [isBusy, setIsBusy] = useState(false);
  const paneResizable = useResizable({defaultSize: 420, minWidth: 320, maxWidth: 600});

  const filteredItems = useMemo(() => {
    if (bucket === 'all') {
      return inbox.items;
    }
    return inbox.items.filter((it) => it.category === bucket);
  }, [inbox.items, bucket]);

  const counts = useMemo(() => {
    let approval = 0;
    let recovery = 0;
    let deadline = 0;
    for (const item of inbox.items) {
      if (item.category === 'approval') approval += 1;
      else if (item.category === 'money_recovery') recovery += 1;
      else if (item.category === 'deadline') deadline += 1;
    }
    return {approval, recovery, deadline};
  }, [inbox.items]);

  const failedCount = useMemo(() => {
    const rawBrand = (inbox.brand_profile.brand_name || '').trim().toLowerCase();
    const cleanBrand =
      rawBrand === 'your d2c brand' || rawBrand === 'd2c brand'
        ? ''
        : rawBrand
            .replace(/\b(?:llp|pvt|ltd|private|limited|inc|llc|co)\b\.?/g, '')
            .replace(/\./g, ' ')
            .replace(/\s+/g, ' ')
            .trim();
    const ownGstin = (inbox.brand_profile.brand_gstin || '').trim().toUpperCase();

    return inbox.items.filter((it) => {
      if (it.category !== 'approval') return false;
      const p = it.action_payload || {};
      const tot = String(p.total_amount || '0.00');
      const vGstin = String(p.vendor_gstin || '').trim().toUpperCase();
      const vName = String(p.vendor_name || '').trim().toLowerCase();
      const isOwnSalesGmail =
        p.source === 'gmail_sync' &&
        ((ownGstin.length === 15 && vGstin === ownGstin) ||
          (cleanBrand.length >= 4 && vName.startsWith(cleanBrand)));
      return (
        (tot === '0.00' &&
          (p.safe_end_state === 'hard_integrity_block' ||
            p.extractor_mode === 'gemini_error_fallback' ||
            p.extractor_mode === 'offline_vision_stub' ||
            p.extractor_mode === 'empty_input')) ||
        (p.source === 'gmail_sync' && p.safe_end_state === 'hard_integrity_block') ||
        isOwnSalesGmail
      );
    }).length;
  }, [inbox.items, inbox.brand_profile]);

  async function cleanupFailedImports() {
    setIsBusy(true);
    const res = await apiPost<{removed_count?: number; error?: string}>(
      '/api/v1/workspace/bills/cleanup-invalid',
      {},
    );
    setIsBusy(false);
    if (res.ok) {
      setSelectedId(null);
      showToast({
        body: `Cleared ${res.data.removed_count ?? 0} unreadable or failed import(s).`,
        type: 'info',
        uniqueID: 'todo-cleanup-ok',
      });
      await onMutated();
    } else {
      showToast({
        body: res.error || 'Could not clean failed imports right now.',
        type: 'error',
        uniqueID: 'todo-cleanup-err',
      });
    }
  }

  async function removeBill(billId: string) {
    if (!billId.trim()) {
      return;
    }
    setIsBusy(true);
    const res = await apiDelete<{error?: string}>(
      `/api/v1/workspace/bills/${encodeURIComponent(billId)}`,
    );
    setIsBusy(false);
    if (res.ok) {
      setSelectedId(null);
      showToast({
        body: 'Removed bill from workspace.',
        type: 'info',
        uniqueID: `todo-del-${billId}`,
      });
      await onMutated();
    } else {
      showToast({
        body: res.error || 'Could not remove bill right now.',
        type: 'error',
        uniqueID: `todo-del-err-${billId}`,
      });
    }
  }

  useEffect(() => {
    if (filteredItems.length === 0) {
      setSelectedId(null);
      return;
    }
    if (!isNarrow && (!selectedId || !filteredItems.some((i) => i.id === selectedId))) {
      setSelectedId(filteredItems[0].id);
    }
  }, [filteredItems, isNarrow, selectedId]);

  const selectedItem: FounderInboxItem | null = useMemo(
    () => filteredItems.find((i) => i.id === selectedId) ?? null,
    [filteredItems, selectedId],
  );

  useEffect(() => {
    setLiveFxQuote(null);
    setFxLoading(false);
    if (!selectedItem) {
      setFieldDraft('');
      return;
    }
    const payload = selectedItem.action_payload || {};
    const currentVal = typeof payload.current_value === 'string' ? payload.current_value : '';
    setFieldDraft(currentVal);

    if (
      selectedItem.action_kind === 'fix_bill_field' &&
      payload.missing_field === 'fx_rate' &&
      !payload.fx_rate_source
    ) {
      let cancelled = false;
      const invoiceDate = typeof payload.invoice_date === 'string' ? payload.invoice_date : '';
      const qs = invoiceDate ? `?as_of=${encodeURIComponent(invoiceDate)}` : '';
      setFxLoading(true);
      void apiGet<FxQuoteResponse>(`/api/v1/fx/usd-inr${qs}`)
        .then((res) => {
          if (cancelled) return;
          setFxLoading(false);
          if (res.ok && res.data && res.data.is_live_reference) {
            setLiveFxQuote(res.data);
            setFieldDraft(res.data.rate);
          }
        })
        .catch(() => {
          if (!cancelled) setFxLoading(false);
        });
      return () => {
        cancelled = true;
      };
    }
    return undefined;
  }, [selectedItem]);

  async function runPrimaryAction(item: FounderInboxItem) {
    const p = item.action_payload || {};
    if (
      item.action_kind === 'approve_bill' ||
      item.action_kind === 'acknowledge_blocked' ||
      item.action_kind === 'fix_bill_field'
    ) {
      const billId = String(p.bill_id || '');
      const missingField = String(p.missing_field || '');
      const body: Record<string, unknown> = {founder_approved: true};
      if (item.action_kind === 'fix_bill_field') {
        if (!fieldDraft.trim()) {
          showToast({
            body: `Please enter ${(p.field_label as string) || 'the missing detail'} first.`,
            type: 'error',
            uniqueID: 'todo-field-required',
          });
          return;
        }
        if (missingField === 'invoice_no') {
          body.invoice_no = fieldDraft.trim();
        } else if (missingField === 'fx_rate') {
          body.fx_rate = fieldDraft.trim();
          if (liveFxQuote && fieldDraft.trim() === liveFxQuote.rate) {
            body.fx_rate_source = liveFxQuote.source_label;
            body.fx_rate_date = liveFxQuote.effective_date;
          } else if (
            typeof p.fx_rate_source === 'string' &&
            p.fx_rate_source &&
            fieldDraft.trim() === String(p.current_value || '')
          ) {
            body.fx_rate_source = p.fx_rate_source;
            if (typeof p.fx_rate_date === 'string' && p.fx_rate_date) {
              body.fx_rate_date = p.fx_rate_date;
            }
          }
        }
      }
      setIsBusy(true);
      const res = await apiPost<{
        status?: string;
        bill?: {plain_english_summary?: string};
        error?: string;
      }>(`/api/v1/workspace/bills/${encodeURIComponent(billId)}/approve`, body);
      setIsBusy(false);

      if (res.status === 200) {
        showToast({
          body: res.data.bill?.plain_english_summary || 'Saved and verified in your books.',
          type: 'info',
          uniqueID: `bill-ok-${billId}`,
        });
        setSelectedId(null);
        await onMutated();
      } else {
        showToast({
          body:
            res.data.bill?.plain_english_summary ||
            res.error ||
            'Please double-check that detail before saving.',
          type: 'error',
          uniqueID: `bill-err-${billId}`,
        });
      }
      return;
    }

    if (item.action_kind === 'copy_whatsapp') {
      const text = String(p.whatsapp_text || '');
      if (text) {
        await clipboard.copy(text);
        showToast({
          body: `Copied reminder for ${String(p.vendor_name || 'your supplier')}.`,
          type: 'info',
          uniqueID: `wa-copy-${item.id}`,
        });
      }
      return;
    }

    if (item.action_kind === 'review_cod') {
      onJumpToMoneyTab('this_month');
      return;
    }
    if (item.action_kind === 'open_filing') {
      onJumpToMoneyTab('filing');
      return;
    }
    if (item.action_kind === 'open_roc' || item.action_kind === 'open_compliance') {
      onJumpToMoneyTab('helpers', 'schemes_roc');
      return;
    }
    if (item.action_kind === 'open_setup') {
      onJumpToNav('setup');
    }
  }

  function renderDetailPane(item: FounderInboxItem, showBack: boolean) {
    const p = item.action_payload || {};
    const fieldLabel =
      typeof p.field_label === 'string' ? p.field_label : 'Detail from your bill';
    const suggestedVal =
      typeof p.suggested_value === 'string' ? p.suggested_value : '';
    const rawExcerptRaw = typeof p.raw_excerpt === 'string' ? p.raw_excerpt : '';
    const rawExcerpt = rawExcerptRaw.includes('generativelanguage.googleapis.com')
      ? 'Automatic reading paused safely — open the invoice file or remove this non-bill import.'
      : rawExcerptRaw;
    const waText = typeof p.whatsapp_text === 'string' ? p.whatsapp_text : '';
    const billId = typeof p.bill_id === 'string' ? p.bill_id : '';
    const filename = typeof p.filename === 'string' ? p.filename : '';
    const hasDoc = Boolean(p.has_document);
    const isBillItem =
      billId.length > 0 &&
      (item.action_kind === 'approve_bill' ||
        item.action_kind === 'acknowledge_blocked' ||
        item.action_kind === 'fix_bill_field');

    return (
      <VStack gap={4} padding={5}>
        {showBack && (
          <HStack>
            <Button
              label="Back to list"
              variant="ghost"
              size="sm"
              icon={<Icon icon={ArrowLeftIcon} size="sm" />}
              onClick={() => setSelectedId(null)}
            />
          </HStack>
        )}

        <VStack gap={2}>
          <HStack gap={2} vAlign="center">
            <StatusDot
              variant={item.urgency === 'high' ? 'warning' : 'neutral'}
              label={item.urgency === 'high' ? 'Needs attention' : 'Upcoming'}
            />
            {item.rupee_impact_label && (
              <Text type="supporting" color="secondary" weight="medium">
                {item.rupee_impact_label}
              </Text>
            )}
          </HStack>
          <Heading level={2}>{item.title}</Heading>
          <Text>{item.plain_reason}</Text>
        </VStack>

        {isBillItem && (
          <BillDocumentViewer
            billId={billId}
            filename={filename}
            hasDocument={hasDoc}
            rawExcerpt={rawExcerpt}
          />
        )}

        {item.action_kind === 'fix_bill_field' && (
          <VStack gap={2}>
            <TextInput
              label={fieldLabel}
              placeholder={suggestedVal ? `e.g. ${suggestedVal}` : 'Type value from bill'}
              value={fieldDraft}
              onChange={setFieldDraft}
            />
            {p.missing_field === 'fx_rate' && (() => {
              const usdNum = Number(typeof p.usd_amount === 'string' ? p.usd_amount : '0');
              const rateNum = Number(fieldDraft);
              const validRate =
                Number.isFinite(usdNum) &&
                usdNum > 0 &&
                Number.isFinite(rateNum) &&
                rateNum > 0;
              const inrExpense = validRate ? (usdNum * rateNum).toFixed(2) : null;
              const rcmTax = validRate ? (usdNum * rateNum * 0.18).toFixed(2) : null;
              const savedSource = typeof p.fx_rate_source === 'string' ? p.fx_rate_source : '';
              const savedDate =
                typeof p.fx_rate_date === 'string' && p.fx_rate_date
                  ? p.fx_rate_date
                  : typeof p.invoice_date === 'string'
                    ? p.invoice_date
                    : '';
              let ruleNote =
                'Enter the RBI/FBIL or card statement exchange rate for the invoice/payment date (CGST Rule 34(2)).';
              if (liveFxQuote) {
                ruleNote = `GST Rule 34(2) rate for ${liveFxQuote.effective_date} (${liveFxQuote.source_label}). Edit only if your bank/RBI rate differs.`;
              } else if (savedSource) {
                ruleNote = `GST Rule 34(2) rate${savedDate ? ` for ${savedDate}` : ''} (${savedSource}). Edit only if your bank/RBI rate differs.`;
              } else if (fxLoading) {
                ruleNote = 'Looking up historical USD-to-INR reference rate for your invoice date…';
              }
              return (
                <VStack gap={1}>
                  {inrExpense !== null && rcmTax !== null && (
                    <Text type="supporting" color="secondary" hasTabularNumbers>
                      Expense {formatInr(inrExpense)} · 18% pass-through GST {formatInr(rcmTax)} — net cost ₹0.
                    </Text>
                  )}
                  <Text type="supporting" color="secondary">
                    {ruleNote}
                  </Text>
                </VStack>
              );
            })()}
          </VStack>
        )}

        {item.action_kind === 'copy_whatsapp' && waText && (
          <VStack gap={1}>
            <Text type="supporting" color="secondary" weight="medium">
              Message ready to paste in WhatsApp:
            </Text>
            <Text type="supporting" color="secondary">
              {waText}
            </Text>
          </VStack>
        )}

        <HStack gap={2} wrap="wrap">
          <Button
            label={item.action_label}
            variant="primary"
            isLoading={isBusy}
            onClick={() => void runPrimaryAction(item)}
          />
          {isBillItem && (
            <Button
              label="Remove bill"
              variant="ghost"
              size="sm"
              isLoading={isBusy}
              onClick={() => void removeBill(billId)}
            />
          )}
          {item.action_kind === 'copy_whatsapp' && typeof p.wa_me_url === 'string' && (
            <Button
              label="Open WhatsApp"
              variant="secondary"
              href={p.wa_me_url}
              target="_blank"
              rel="noopener noreferrer"
            />
          )}
        </HStack>

        <CADetailsDisclosure details={item.ca_technical_details} />
      </VStack>
    );
  }

  const isMobileDetail = isNarrow && selectedItem !== null;

  return (
    <Layout
      height="fill"
      padding={0}
      header={
        <LayoutHeader hasDivider={isMobileDetail} padding={0}>
          <VStack gap={0}>
            <HStack gap={3} vAlign="center" hAlign="between" wrap="wrap" padding={4}>
              <VStack gap={0.5}>
                <Heading level={1}>To-Do</Heading>
                <Text type="supporting" color="secondary">
                  {inbox.headline} — {inbox.subline}
                </Text>
              </VStack>
              <HStack gap={3} vAlign="center">
                {failedCount > 0 && (
                  <Button
                    label={`Clear failed imports (${failedCount})`}
                    variant="secondary"
                    size="sm"
                    isLoading={isBusy}
                    onClick={() => void cleanupFailedImports()}
                  />
                )}
                <Text type="supporting" color="secondary" hasTabularNumbers>
                  At risk: {formatInr(inbox.snapshot.money_at_risk_inr)}
                </Text>
              </HStack>
            </HStack>

            {!isMobileDetail && (
              <VStack paddingInline={1}>
                <TabList
                  hasDivider
                  value={bucket}
                  onChange={(v) => setBucket(v as FilterBucket)}>
                  <Tab value="all" label="All" />
                  <Tab
                    value="approval"
                    label="Needs my yes"
                    endContent={
                      counts.approval > 0 ? (
                        <Badge label={String(counts.approval)} variant="neutral" />
                      ) : undefined
                    }
                  />
                  <Tab
                    value="money_recovery"
                    label="Money to recover"
                    endContent={
                      counts.recovery > 0 ? (
                        <Badge label={String(counts.recovery)} variant="neutral" />
                      ) : undefined
                    }
                  />
                  <Tab
                    value="deadline"
                    label="Deadlines"
                    endContent={
                      counts.deadline > 0 ? (
                        <Badge label={String(counts.deadline)} variant="neutral" />
                      ) : undefined
                    }
                  />
                </TabList>
              </VStack>
            )}
          </VStack>
        </LayoutHeader>
      }
      content={
        <LayoutContent role="main" padding={0}>
          {isMobileDetail && selectedItem ? (
            renderDetailPane(selectedItem, true)
          ) : (
            <HStack height="100%">
              <StackItem size="fill" isScrollable>
                {filteredItems.length === 0 ? (
                  <VStack padding={8}>
                    <EmptyState
                      title="You're all caught up"
                      description="Nothing needs your attention here right now."
                      icon={<Icon icon={CheckCircleIcon} size="lg" />}
                      actions={
                        bucket !== 'all' ? (
                          <Button
                            label="Show all items"
                            variant="secondary"
                            onClick={() => setBucket('all')}
                          />
                        ) : (
                          <Button
                            label="Ask Lemon a question"
                            variant="secondary"
                            onClick={() => onJumpToNav('ask')}
                          />
                        )
                      }
                    />
                  </VStack>
                ) : (
                  <List density="spacious" hasDividers edge="flush">
                    {filteredItems.map((item) => (
                      <ListItem
                        key={item.id}
                        itemKey={item.id}
                        isSelected={!isNarrow && selectedItem?.id === item.id}
                        onClick={() => setSelectedId(item.id)}
                        startContent={
                          <StatusDot
                            variant={item.urgency === 'high' ? 'warning' : 'neutral'}
                            label={item.urgency}
                          />
                        }
                        label={item.title}
                        description={
                          <Text type="supporting" color="secondary">
                            {item.rupee_impact_label || item.plain_reason}
                          </Text>
                        }
                        endContent={
                          <Icon icon={ChevronRightIcon} size="sm" color="secondary" />
                        }
                      />
                    ))}
                  </List>
                )}
              </StackItem>

              {!isNarrow && selectedItem && (
                <>
                  <ResizeHandle
                    direction="horizontal"
                    hasDivider
                    resizable={paneResizable}
                    label="Resize details pane"
                  />
                  <LayoutPanel resizable={paneResizable} padding={0} isScrollable>
                    {renderDetailPane(selectedItem, false)}
                  </LayoutPanel>
                </>
              )}
            </HStack>
          )}
        </LayoutContent>
      }
    />
  );
}
