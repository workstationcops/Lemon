import {useEffect, useMemo, useRef, useState} from 'react';
import {Badge} from '@astryxdesign/core/Badge';
import {Banner} from '@astryxdesign/core/Banner';
import {Button} from '@astryxdesign/core/Button';
import {CheckboxInput} from '@astryxdesign/core/CheckboxInput';
import {DateInput} from '@astryxdesign/core/DateInput';
import {EmptyState} from '@astryxdesign/core/EmptyState';
import {FormLayout} from '@astryxdesign/core/FormLayout';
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
import {Selector} from '@astryxdesign/core/Selector';
import {StatusDot} from '@astryxdesign/core/StatusDot';
import {Tab, TabList} from '@astryxdesign/core/TabList';
import {Heading, Text} from '@astryxdesign/core/Text';
import {TextInput} from '@astryxdesign/core/TextInput';
import {useClipboard, useMediaQuery} from '@astryxdesign/core/hooks';
import {useToast} from '@astryxdesign/core/Toast';
import type {ISODateString} from '@astryxdesign/core/utils';
import {
  ArrowLeftIcon,
  CheckCircleIcon,
  ChevronRightIcon,
} from '@heroicons/react/24/outline';
import {StatusText} from '../components/StatusText';
import {BillDocumentViewer} from '../components/BillDocumentViewer';
import {CADetailsDisclosure} from '../components/CADetailsDisclosure';
import {OrderFixForm} from '../components/OrderFixForm';
import {
  ProductCodesForm,
  savedMessage,
} from '../components/ProductCodesForm';
import {apiDelete, apiPost, lookupFxRate, saveCreditChoice} from '../lib/api';
import {formatDay, formatInr, plainText} from '../lib/constants';
import {SETUP_ANCHOR_KEY} from '../lib/types';
import type {
  CreditChoice,
  FounderInboxItem,
  FounderInboxResponse,
  FxQuoteResponse,
  HelperId,
  MoneyTab,
  NavDestination,
  OrderFixKind,
} from '../lib/types';

interface TodoInboxPageProps {
  inbox: FounderInboxResponse;
  onMutated: () => Promise<void>;
  onJumpToMoneyTab: (tab: MoneyTab, helper?: HelperId, returnPeriod?: string) => void;
  onJumpToNav: (dest: NavDestination) => void;
}

type FilterBucket = 'all' | 'approval' | 'money_recovery' | 'deadline';

const TEXT_BILL_FIELDS: Array<{key: string; label: string}> = [
  {key: 'vendor_name', label: 'Vendor name'},
  {key: 'vendor_gstin', label: 'Vendor GST number'},
  {key: 'invoice_no', label: 'Invoice number'},
  {key: 'invoice_date', label: 'Invoice date'},
  {key: 'place_of_supply', label: 'Place of supply (state code)'},
  {key: 'hsn_or_sac', label: 'HSN or SAC code'},
  {key: 'description', label: 'Description'},
  {key: 'currency', label: 'Currency'},
  {key: 'usd_amount', label: 'Amount in foreign currency'},
  {key: 'fx_rate', label: 'Exchange rate to rupees'},
  {key: 'taxable_value', label: 'Taxable value (₹)'},
  {key: 'cgst', label: 'CGST (₹)'},
  {key: 'sgst', label: 'SGST (₹)'},
  {key: 'igst', label: 'IGST (₹)'},
  {key: 'other_charges', label: 'Other charges (₹)'},
  {key: 'round_off', label: 'Round off (₹)'},
  {key: 'total_amount', label: 'Invoice total (₹)'},
];

const BILL_EDIT_KEYS = [
  ...TEXT_BILL_FIELDS.map((field) => field.key),
  'founder_category',
  'rcm_choice',
  'claim_credit',
  'buyer_gstin_on_bill',
];

const FOUNDER_CATEGORY_OPTIONS = [
  {value: 'inventory_goods', label: 'Stock / inventory goods'},
  {value: 'packaging_goods', label: 'Packaging goods'},
  {value: 'meta_ads_service', label: 'Meta ads service'},
  {value: 'logistics_service', label: 'Logistics service'},
  {value: 'payment_gateway_service', label: 'Payment gateway service'},
  {value: 'foreign_saas_rcm', label: 'Foreign software (reverse charge)'},
  {value: 'blocked_sec_17_5', label: 'Meals / blocked expense'},
  {value: 'other_overhead', label: 'Other business expense'},
];

const RCM_CHOICE_OPTIONS = [
  {value: 'none', label: 'No reverse charge'},
  {value: 'import_of_services', label: 'Foreign software / import of services'},
  {value: 'legal_services', label: 'Legal services'},
  {value: 'goods_transport', label: 'Goods transport'},
  {value: 'commercial_rent', label: 'Commercial rent'},
  {value: 'residential_rent', label: 'Residential rent'},
  {value: 'security_services', label: 'Security services'},
  {value: 'sponsorship', label: 'Sponsorship'},
  {value: 'director_fees', label: 'Director fees'},
  {value: 'other_reverse_charge', label: 'Other reverse charge'},
];

const BUYER_GSTIN_ON_BILL_OPTIONS = [
  {value: 'true', label: 'Yes, my GST number is printed'},
  {value: 'false', label: 'No, my GST number is not printed'},
];

const CURRENCIES = ['INR', 'USD', 'EUR', 'GBP', 'AUD', 'CAD', 'SGD', 'AED'];

const FOREIGN_BILL_FIELDS = ['usd_amount', 'fx_rate'];

/** Shows what Lemon read, for a choice the founder has not made. */
function lemonChose(options: Array<{value: string; label: string}>, value: unknown): string {
  const label = options.find((option) => option.value === value)?.label;
  return label ? `Lemon chose: ${label}` : 'Select…';
}

const ORDER_FIX_KINDS: OrderFixKind[] = [
  'buyer_state',
  'buyer_gstin',
  'export_choice',
  'zero_gst',
  'gst_too_low',
  'gst_too_high',
  'refund_item',
];

function payloadStrings(value: unknown): string[] {
  return Array.isArray(value) ? value.map((entry) => String(entry)) : [];
}

function emptyBillEditFields(): Record<string, string> {
  const fields: Record<string, string> = {};
  for (const key of BILL_EDIT_KEYS) {
    fields[key] = '';
  }
  fields.currency = 'INR';
  fields.claim_credit = 'true';
  return fields;
}

function toEditString(value: unknown): string {
  if (value === null || value === undefined) {
    return '';
  }
  if (typeof value === 'boolean') {
    return value ? 'true' : 'false';
  }
  return String(value);
}

function billFieldsFromPayload(rawBillFields: unknown): Record<string, string> {
  const fields = emptyBillEditFields();
  if (!rawBillFields || typeof rawBillFields !== 'object') {
    return fields;
  }
  const source = rawBillFields as Record<string, unknown>;
  for (const key of BILL_EDIT_KEYS) {
    if (key in source) {
      fields[key] = toEditString(source[key]);
    }
  }
  return fields;
}

function buildBillEditBody(
  item: FounderInboxItem,
  fields: Record<string, string>,
  liveFxQuote: FxQuoteResponse | null,
): Record<string, unknown> {
  const payload = item.action_payload || {};
  const originalFields = billFieldsFromPayload(payload.bill_fields);
  const body: Record<string, unknown> = {founder_approved: true};
  for (const key of [
    'vendor_name',
    'vendor_gstin',
    'invoice_no',
    'place_of_supply',
    'hsn_or_sac',
    'description',
    'currency',
  ]) {
    body[key] = (fields[key] || '').trim();
  }
  const invoiceDate = (fields.invoice_date || '').trim();
  if (invoiceDate) {
    body.invoice_date = invoiceDate;
  } else if (originalFields.invoice_date) {
    body.clear_invoice_date = true;
  }
  for (const key of [
    'usd_amount',
    'fx_rate',
    'taxable_value',
    'cgst',
    'sgst',
    'igst',
    'other_charges',
    'round_off',
    'total_amount',
  ]) {
    const value = (fields[key] || '').trim();
    if (value !== '') {
      body[key] = value;
    } else if (originalFields[key] !== '') {
      body[key] = '0.00';
    }
  }
  const founderCategory = (fields.founder_category || '').trim();
  if (founderCategory) {
    body.founder_category = founderCategory;
  }
  const rcmChoice = (fields.rcm_choice || '').trim();
  if (rcmChoice) {
    body.rcm_choice = rcmChoice;
  }
  body.claim_credit = fields.claim_credit !== 'false';
  const buyerGstinFlag = (fields.buyer_gstin_on_bill || '').trim();
  if (buyerGstinFlag === 'true') {
    body.buyer_gstin_on_bill = true;
  } else if (buyerGstinFlag === 'false') {
    body.buyer_gstin_on_bill = false;
  }
  const fxRate = (fields.fx_rate || '').trim();
  if (fxRate && liveFxQuote && fxRate === liveFxQuote.rate) {
    body.fx_rate_source = liveFxQuote.source_label;
    body.fx_rate_date = liveFxQuote.effective_date;
  } else if (
    fxRate &&
    typeof payload.fx_rate_source === 'string' &&
    payload.fx_rate_source &&
    fxRate === originalFields.fx_rate
  ) {
    body.fx_rate_source = payload.fx_rate_source;
    if (typeof payload.fx_rate_date === 'string' && payload.fx_rate_date) {
      body.fx_rate_date = payload.fx_rate_date;
    }
  }
  return body;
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
  const [editFields, setEditFields] = useState<Record<string, string>>(() =>
    emptyBillEditFields(),
  );
  const [liveFxQuote, setLiveFxQuote] = useState<FxQuoteResponse | null>(null);
  const [fxLoading, setFxLoading] = useState(false);
  const [fxFailed, setFxFailed] = useState(false);
  const fxRequestRef = useRef(0);
  const [isBusy, setIsBusy] = useState(false);
  const [busyChoice, setBusyChoice] = useState('');
  const [cardError, setCardError] = useState('');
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
      setCardError(res.error || 'Could not remove bill right now.');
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

  function resetRateLookup() {
    fxRequestRef.current += 1;
    setLiveFxQuote(null);
    setFxLoading(false);
    setFxFailed(false);
  }

  async function lookupRate(currency: string, invoiceDate: string) {
    resetRateLookup();
    const request = fxRequestRef.current;
    setFxLoading(true);
    const res = await lookupFxRate(currency, invoiceDate);
    if (request !== fxRequestRef.current) return;
    setFxLoading(false);
    if (res.ok && res.data.is_live_reference && res.data.rate) {
      setLiveFxQuote(res.data);
      setFieldDraft(res.data.rate);
      setEditFields((prev) => ({...prev, fx_rate: res.data.rate}));
    } else {
      setFxFailed(true);
    }
  }

  useEffect(() => {
    resetRateLookup();
    setCardError('');
    if (!selectedItem) {
      setFieldDraft('');
      setEditFields(emptyBillEditFields());
      return;
    }
    const payload = selectedItem.action_payload || {};
    const initialFields = billFieldsFromPayload(payload.bill_fields);
    const missingField = typeof payload.missing_field === 'string' ? payload.missing_field : '';
    let currentVal =
      typeof payload.current_value === 'string'
        ? payload.current_value
        : missingField
          ? initialFields[missingField] || ''
          : '';
    // A rate of zero means "not known": leave the box empty.
    if (missingField === 'fx_rate' && /^0*\.?0*$/.test(currentVal)) {
      currentVal = '';
      initialFields.fx_rate = '';
    }
    setEditFields(initialFields);
    setFieldDraft(currentVal);

    const currency = (initialFields.currency || 'USD').toUpperCase();
    if (
      selectedItem.action_kind === 'fix_bill_field' &&
      missingField === 'fx_rate' &&
      !payload.fx_rate_source &&
      currency !== 'INR'
    ) {
      void lookupRate(
        currency,
        typeof payload.invoice_date === 'string' ? payload.invoice_date : '',
      );
    }
  }, [selectedItem]);

  function updateBillField(key: string, value: string) {
    setEditFields((prev) => ({...prev, [key]: value}));
    const payload = selectedItem?.action_payload || {};
    if (
      selectedItem?.action_kind === 'fix_bill_field' &&
      payload.missing_field === key
    ) {
      setFieldDraft(value);
    }
  }

  function changeCurrency(currency: string) {
    const payload = selectedItem?.action_payload || {};
    const original = billFieldsFromPayload(payload.bill_fields);
    const isOriginal = currency === (original.currency || 'INR').toUpperCase();
    // A rate typed for one currency is wrong for another one.
    resetRateLookup();
    updateBillField('currency', currency);
    updateBillField('fx_rate', isOriginal ? original.fx_rate : '');
    if (
      selectedItem?.action_kind === 'fix_bill_field' &&
      payload.missing_field === 'fx_rate' &&
      currency !== 'INR' &&
      !(isOriginal && payload.fx_rate_source)
    ) {
      void lookupRate(
        currency,
        typeof payload.invoice_date === 'string' ? payload.invoice_date : '',
      );
    }
  }

  async function runLateCreditChoice(item: FounderInboxItem, choice: CreditChoice) {
    const payload = item.action_payload || {};
    const returnPeriod = String(payload.return_period || '');
    setBusyChoice(choice);
    setCardError('');
    const res = await saveCreditChoice({
      bill_id: String(payload.bill_id || ''),
      return_period: returnPeriod,
      choice,
    });
    if (!res.ok || res.safeEndState === 'hard_integrity_block') {
      setCardError(res.data.error || res.error || 'Could not save your answer.');
      setBusyChoice('');
      return;
    }
    showToast({
      body: savedMessage([returnPeriod]),
      type: 'info',
      uniqueID: `late-credit-${item.id}`,
    });
    setSelectedId(null);
    await onMutated();
    setBusyChoice('');
  }

  async function submitBillBody(
    item: FounderInboxItem,
    body: Record<string, unknown>,
  ) {
    const payload = item.action_payload || {};
    const billId = String(payload.bill_id || '');
    if (!billId) {
      return;
    }
    setIsBusy(true);
    setCardError('');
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
      setCardError(
        plainText(
          res.data.bill?.plain_english_summary ||
            res.error ||
            'Please double-check that detail before saving.',
        ),
      );
      showToast({
        body:
          res.data.bill?.plain_english_summary ||
          res.error ||
          'Please double-check that detail before saving.',
        type: 'error',
        uniqueID: `bill-err-${billId}`,
      });
    }
  }

  async function runChoice(item: FounderInboxItem, choiceBody: unknown) {
    const body: Record<string, unknown> =
      choiceBody && typeof choiceBody === 'object'
        ? {...(choiceBody as Record<string, unknown>)}
        : {};
    if (!('founder_approved' in body)) {
      body.founder_approved = true;
    }
    await submitBillBody(item, body);
  }

  async function runPrimaryAction(item: FounderInboxItem) {
    const p = item.action_payload || {};
    if (
      item.action_kind === 'approve_bill' ||
      item.action_kind === 'acknowledge_blocked' ||
      item.action_kind === 'fix_bill_field' ||
      item.action_kind === 'edit_bill'
    ) {
      const isRupeeBill =
        p.missing_field === 'fx_rate' && editFields.currency === 'INR';
      if (item.action_kind === 'fix_bill_field' && !isRupeeBill) {
        const missingField = String(p.missing_field || '');
        const fieldValue = (
          missingField ? editFields[missingField] || '' : fieldDraft
        ).trim();
        if (!fieldValue) {
          showToast({
            body: `Please enter ${(p.field_label as string) || 'the missing detail'} first.`,
            type: 'error',
            uniqueID: 'todo-field-required',
          });
          return;
        }
      }
      const body = buildBillEditBody(item, editFields, liveFxQuote);
      if (item.action_kind === 'fix_bill_field') {
        const missingField = String(p.missing_field || '');
        if (missingField && !isRupeeBill) {
          body[missingField] = (
            editFields[missingField] || fieldDraft
          ).trim();
        }
        if (missingField === 'fx_rate') {
          const fxDraft = (editFields.fx_rate || fieldDraft).trim();
          if (liveFxQuote && fxDraft === liveFxQuote.rate) {
            body.fx_rate_source = liveFxQuote.source_label;
            body.fx_rate_date = liveFxQuote.effective_date;
          }
        }
      }
      await submitBillBody(item, body);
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

    const itemPeriod = typeof p.return_period === 'string' ? p.return_period : '';
    if (item.action_kind === 'review_cod') {
      onJumpToMoneyTab('this_month', undefined, itemPeriod);
      return;
    }
    if (item.action_kind === 'open_filing') {
      onJumpToMoneyTab('filing', undefined, itemPeriod);
      return;
    }
    if (item.action_kind === 'open_roc' || item.action_kind === 'open_compliance') {
      onJumpToMoneyTab('helpers', 'schemes_roc');
      return;
    }
    if (item.action_kind === 'open_setup') {
      if (p.section === 'marketplaces') {
        window.sessionStorage.setItem(SETUP_ANCHOR_KEY, 'marketplaces');
      }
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
        item.action_kind === 'fix_bill_field' ||
        item.action_kind === 'edit_bill');
    const returnPeriod = typeof p.return_period === 'string' ? p.return_period : '';
    const orderIds = payloadStrings(p.order_ids);
    const orderCount = Math.max(typeof p.count === 'number' ? p.count : 0, orderIds.length);
    const orderFix =
      item.action_kind === 'fix_orders'
        ? ORDER_FIX_KINDS.find((kind) => kind === p.fix)
        : undefined;
    const hasOwnForm = Boolean(orderFix) || item.action_kind === 'add_tax_codes';
    const lateChoices =
      item.action_kind === 'confirm_late_credit' && Array.isArray(p.choices)
        ? (p.choices as Array<{label?: string; choice?: CreditChoice}>).filter((c) => c.choice)
        : [];
    const currency = (editFields.currency || 'INR').toUpperCase();
    const isForeign = currency !== 'INR';
    const rateLabel = isForeign ? `1 ${currency} in rupees` : 'Exchange rate to rupees';
    const rawChoices = Array.isArray(item.action_payload.choices)
      ? (item.action_payload.choices as Array<Record<string, unknown>>)
      : [];
    const choices = rawChoices.map((choice) => ({
      label: typeof choice.label === 'string' ? choice.label : 'Use this',
      body: choice.body,
    }));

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
            <StatusText
              variant={item.urgency === 'high' ? 'warning' : 'neutral'}
              label={
                item.urgency === 'high'
                  ? 'Needs attention'
                  : item.category === 'deadline'
                    ? 'Upcoming'
                    : 'When you have time'
              }
            />
            {item.rupee_impact_label && (
              <Text type="supporting" color="secondary" weight="medium">
                {item.rupee_impact_label}
              </Text>
            )}
          </HStack>
          <Heading level={2}>{item.title}</Heading>
          <Text>{plainText(item.plain_reason)}</Text>
          {item.action_kind === 'review_cod' && orderIds.length > 0 && (
            <Text type="supporting" color="secondary">
              Orders: {orderIds.slice(0, 20).join(', ')}
              {orderCount > Math.min(orderIds.length, 20)
                ? `, and ${orderCount - Math.min(orderIds.length, 20)} more`
                : ''}
            </Text>
          )}
        </VStack>

        {cardError && (
          <Banner
            status="error"
            collapsible={false}
            title="Could not save"
            description={cardError}
          />
        )}

        {orderFix && (
          <OrderFixForm
            key={`${item.id}:${orderIds.join('|')}`}
            fix={orderFix}
            orderIds={orderIds}
            totalCount={orderCount}
            returnPeriod={returnPeriod}
            onSaved={onMutated}
          />
        )}

        {item.action_kind === 'add_tax_codes' && (
          <ProductCodesForm
            key={item.id}
            returnPeriod={returnPeriod || undefined}
            onlyMissing
            onSaved={onMutated}
          />
        )}

        {isBillItem && (
          <BillDocumentViewer
            billId={billId}
            filename={filename}
            hasDocument={hasDoc}
            rawExcerpt={rawExcerpt}
          />
        )}

        {isBillItem && choices.length > 0 && (
          <VStack gap={2}>
            <Text type="supporting" color="secondary" weight="medium">
              One-click choices
            </Text>
            <HStack gap={2} wrap="wrap">
              {choices.map((choice, idx) => (
                <Button
                  key={`${item.id}-choice-${idx}`}
                  label={choice.label}
                  variant="secondary"
                  size="sm"
                  isLoading={isBusy}
                  onClick={() => void runChoice(item, choice.body)}
                />
              ))}
            </HStack>
          </VStack>
        )}

        {item.action_kind === 'fix_bill_field' && (
          <VStack gap={2}>
            <TextInput
              label={p.missing_field === 'fx_rate' ? rateLabel : fieldLabel}
              placeholder={suggestedVal ? `e.g. ${suggestedVal}` : 'Type value from bill'}
              value={fieldDraft}
              onChange={(value) => {
                setFieldDraft(value);
                const missingField =
                  typeof p.missing_field === 'string' ? p.missing_field : '';
                if (missingField) {
                  setEditFields((prev) => ({...prev, [missingField]: value}));
                }
              }}
            />
            {p.missing_field === 'fx_rate' && (
              <Text type="supporting" color="secondary">
                {!isForeign
                  ? 'This bill is in rupees. No rate is needed.'
                  : liveFxQuote
                    ? `Rate for ${formatDay(liveFxQuote.effective_date)}, looked up by Lemon. Change it if your card statement shows another rate.`
                    : fxLoading
                      ? 'Looking up the rate for your invoice date…'
                      : fxFailed
                        ? 'Lemon could not look up the rate. Type the one from your card statement.'
                        : 'Check this rate against your card statement.'}
              </Text>
            )}
          </VStack>
        )}

        {isBillItem && (
          <VStack gap={2}>
            <Text weight="medium">Edit every bill detail before saving</Text>
            <FormLayout>
              {TEXT_BILL_FIELDS.filter(
                (field) => isForeign || !FOREIGN_BILL_FIELDS.includes(field.key),
              ).map((field) =>
                field.key === 'currency' ? (
                  <Selector
                    key={field.key}
                    label={field.label}
                    options={
                      CURRENCIES.includes(currency) ? CURRENCIES : [...CURRENCIES, currency]
                    }
                    value={currency}
                    onChange={(value) => value && changeCurrency(value)}
                  />
                ) : field.key === 'invoice_date' ? (
                  <DateInput
                    key={field.key}
                    label={field.label}
                    value={(editFields.invoice_date || undefined) as ISODateString | undefined}
                    hasClear
                    onChange={(value) => updateBillField('invoice_date', value ?? '')}
                  />
                ) : (
                  <TextInput
                    key={field.key}
                    label={
                      field.key === 'fx_rate'
                        ? rateLabel
                        : field.key === 'usd_amount' && isForeign
                          ? `Amount in ${currency}`
                          : field.label
                    }
                    value={editFields[field.key] || ''}
                    onChange={(value) => updateBillField(field.key, value)}
                  />
                ),
              )}
              <Selector
                label="Expense category"
                options={FOUNDER_CATEGORY_OPTIONS}
                placeholder={lemonChose(FOUNDER_CATEGORY_OPTIONS, p.read_category)}
                value={editFields.founder_category || null}
                hasClear
                onChange={(value) => updateBillField('founder_category', value ?? '')}
              />
              <Selector
                label="Who pays the GST?"
                options={RCM_CHOICE_OPTIONS}
                placeholder={lemonChose(RCM_CHOICE_OPTIONS, p.read_reverse_charge)}
                value={editFields.rcm_choice || null}
                hasClear
                onChange={(value) => updateBillField('rcm_choice', value ?? '')}
              />
              <Selector
                label="Is your GSTIN printed on this bill?"
                options={BUYER_GSTIN_ON_BILL_OPTIONS}
                placeholder="Not checked"
                value={editFields.buyer_gstin_on_bill || null}
                hasClear
                onChange={(value) =>
                  updateBillField('buyer_gstin_on_bill', value ?? '')
                }
              />
              <CheckboxInput
                label="Claim GST credit on this bill"
                value={editFields.claim_credit !== 'false'}
                onChange={(checked) =>
                  updateBillField('claim_credit', checked ? 'true' : 'false')
                }
              />
            </FormLayout>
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
          {lateChoices.length > 0
            ? lateChoices.map((c, idx) => (
                <Button
                  key={c.choice}
                  label={c.label || 'Use this'}
                  variant={idx === 0 ? 'primary' : 'secondary'}
                  isLoading={busyChoice === c.choice}
                  isDisabled={busyChoice !== ''}
                  onClick={() => c.choice && void runLateCreditChoice(item, c.choice)}
                />
              ))
            : !hasOwnForm && (
                <Button
                  label={item.action_label}
                  variant="primary"
                  isLoading={isBusy}
                  onClick={() => void runPrimaryAction(item)}
                />
              )}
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
                    label="Sales & money"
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
                  <List density="spacious" hasDividers>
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
                            {item.rupee_impact_label || plainText(item.plain_reason)}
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
