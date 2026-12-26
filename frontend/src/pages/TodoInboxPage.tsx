import {useEffect, useMemo, useRef, useState} from 'react';
import {AlertDialog} from '@astryxdesign/core/AlertDialog';
import {Badge} from '@astryxdesign/core/Badge';
import {Banner} from '@astryxdesign/core/Banner';
import {Button} from '@astryxdesign/core/Button';
import {Collapsible} from '@astryxdesign/core/Collapsible';
import {EmptyState} from '@astryxdesign/core/EmptyState';
import {Icon} from '@astryxdesign/core/Icon';
import {Kbd} from '@astryxdesign/core/Kbd';
import {
  HStack,
  Layout,
  LayoutContent,
  LayoutFooter,
  LayoutHeader,
  LayoutPanel,
  StackItem,
  VStack,
} from '@astryxdesign/core/Layout';
import {List, ListItem} from '@astryxdesign/core/List';
import {MetadataList, MetadataListItem} from '@astryxdesign/core/MetadataList';
import {ResizeHandle, useResizable} from '@astryxdesign/core/Resizable';
import {StatusDot} from '@astryxdesign/core/StatusDot';
import {Tab, TabList} from '@astryxdesign/core/TabList';
import {Heading, Text} from '@astryxdesign/core/Text';
import {TextInput} from '@astryxdesign/core/TextInput';
import {useClipboard, useHotkeys, useMediaQuery} from '@astryxdesign/core/hooks';
import {useToast} from '@astryxdesign/core/Toast';
import {
  ArrowLeftIcon,
  CheckCircleIcon,
  ChevronRightIcon,
} from '@heroicons/react/24/outline';
import {
  BillEditForm,
  billFieldsFromPayload,
  buildBillApproveBody,
  computeInrPreview,
  emptyBillEditFields,
  fieldsForCurrency,
  PRINTED_FX_RATE,
} from '../components/BillEditForm';
import {StatusText} from '../components/StatusText';
import {BatchVendorRemindersDialog} from '../components/BatchVendorRemindersDialog';
import {BulkApproveDialog} from '../components/BulkApproveDialog';
import {BillDocumentViewer} from '../components/BillDocumentViewer';
import {CADetailsDisclosure} from '../components/CADetailsDisclosure';
import {OrderFixForm} from '../components/OrderFixForm';
import {SameQuestionList} from '../components/SameQuestionList';
import {
  ProductCodesForm,
  savedMessage,
} from '../components/ProductCodesForm';
import {
  answerSameQuestion,
  apiDelete,
  apiPost,
  approveCleanBills,
  confirmGstr2bNearMatch,
  logVendorNudges,
  lookupFxRate,
  saveCreditChoice,
} from '../lib/api';
import {
  billAnswers,
  foreignBillText,
  isOptional,
  questionFields,
  readDetails,
  sameQuestionBills,
} from '../lib/billQuestions';
import {formatDay, formatIndiaDay, plainText} from '../lib/constants';
import {SETUP_ANCHOR_KEY} from '../lib/types';
import type {
  CreditChoice,
  FounderInboxItem,
  FounderInboxResponse,
  FxQuoteResponse,
  MoneyTab,
  NavDestination,
  OrderFixKind,
  SetupSection,
} from '../lib/types';

interface TodoInboxPageProps {
  inbox: FounderInboxResponse;
  onMutated: () => Promise<void>;
  onJumpToMoneyTab: (tab: MoneyTab, returnPeriod?: string) => void;
  onJumpToNav: (dest: NavDestination) => void;
  onOpenSetup: (section: SetupSection) => void;
  onTypeBill: () => void;
  /** The item to open first, when the founder came here for one thing. */
  focusItemId?: string;
  /** Little room, because Ask Lemon is open beside the page. */
  isCompact?: boolean;
}

type FilterBucket = 'all' | 'approval' | 'money_recovery' | 'deadline';

/** Enter says yes to a bill. A card that changes an invoice number always needs a click. */
const CLEAN_ENTER_ACTIONS = new Set(['approve_bill', 'acknowledge_blocked']);

const ORDER_FIX_KINDS: OrderFixKind[] = [
  'buyer_state',
  'buyer_gstin',
  'export_choice',
  'zero_gst',
  'gst_too_low',
  'gst_too_high',
  'refund_item',
];

function todoSummary(toCheck: number, optional: number, dates: number): string {
  const parts = [
    toCheck > 0 ? `${toCheck} to check` : 'Nothing to check',
    ...(optional > 0 ? [`${optional} when you have time`] : []),
    ...(dates > 0 ? [`${dates} ${dates === 1 ? 'date' : 'dates'} coming up`] : []),
  ];
  return `${parts.join(', ')}. This list covers all months.`;
}

function payloadStrings(value: unknown): string[] {
  return Array.isArray(value) ? value.map((entry) => String(entry)) : [];
}

function buildBillEditBody(
  item: FounderInboxItem,
  fields: Record<string, string>,
  liveFxQuote: FxQuoteResponse | null,
): Record<string, unknown> {
  const payload = item.action_payload || {};
  return buildBillApproveBody(billFieldsFromPayload(payload.bill_fields), fields, {
    liveFxQuote,
    fxRateSource: typeof payload.fx_rate_source === 'string' ? payload.fx_rate_source : undefined,
    fxRateDate: typeof payload.fx_rate_date === 'string' ? payload.fx_rate_date : undefined,
  });
}

export function TodoInboxPage({
  inbox,
  onMutated,
  onJumpToMoneyTab,
  onJumpToNav,
  onOpenSetup,
  onTypeBill,
  focusItemId = '',
  isCompact = false,
}: TodoInboxPageProps) {
  const showToast = useToast();
  const clipboard = useClipboard();
  const isSmallScreen = useMediaQuery('(max-width: 767px)');
  const isNarrow = isSmallScreen || isCompact;
  const [bucket, setBucket] = useState<FilterBucket>('all');
  const [selectedId, setSelectedId] = useState<string | null>(focusItemId || null);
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
  // Bills with the same question that the founder took out of this answer.
  const [leftOutIds, setLeftOutIds] = useState<string[]>([]);
  const [confirmBulkOpen, setConfirmBulkOpen] = useState(false);
  const [isBulkApproving, setIsBulkApproving] = useState(false);
  const [batchRemindersOpen, setBatchRemindersOpen] = useState(false);
  // The bill is kept with its card's words, so the question always names the right one.
  const [billToRemove, setBillToRemove] = useState<{id: string; about: string} | null>(null);
  const listRef = useRef<HTMLElement | null>(null);
  const errorItemRef = useRef('');
  const paneResizable = useResizable({defaultSize: 480, minSize: 360, maxSize: 720});

  const supplierNudgeCount = useMemo(
    () =>
      new Set(
        inbox.items
          .filter((item) => item.action_kind === 'copy_whatsapp')
          .map((item) => String(item.action_payload?.vendor_gstin || item.id)),
      ).size,
    [inbox.items],
  );

  const cleanApprovableItems = useMemo(
    () =>
      inbox.items.filter(
        (item) =>
          item.action_kind === 'approve_bill' &&
          item.action_payload?.clean_approvable === true &&
          typeof item.action_payload?.bill_id === 'string' &&
          item.action_payload.bill_id.length > 0,
      ),
    [inbox.items],
  );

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
        isOwnSalesGmail
      );
    }).length;
  }, [inbox.items, inbox.brand_profile]);

  async function markSupplierItemNudged(
    item: FounderInboxItem,
    channel: 'whatsapp' | 'email',
  ) {
    const p = item.action_payload || {};
    setIsBusy(true);
    const res = await logVendorNudges([
      {
        return_period: String(p.return_period || ''),
        vendor_gstin: String(p.vendor_gstin || ''),
        vendor_name: String(p.vendor_name || item.title),
        invoice_no: String(p.invoice_no || ''),
        channel,
        stuck_itc: String(p.stuck_itc || '0.00'),
      },
    ]);
    setIsBusy(false);
    if (!res.ok) {
      showToast({
        body: res.data.error || res.error || 'Could not save reminder tracking.',
        type: 'error',
        uniqueID: `nudge-err-${item.id}`,
      });
      return;
    }
    showToast({
      body: `Saved: you reminded ${String(p.vendor_name || 'the supplier')} by ${
        channel === 'whatsapp' ? 'WhatsApp' : 'email'
      }.`,
      type: 'info',
      uniqueID: `nudge-ok-${item.id}`,
    });
    await onMutated();
  }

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
    setBillToRemove(null);
    if (res.ok) {
      setSelectedId(null);
      showToast({
        body: 'Removed the bill from your books.',
        type: 'info',
        uniqueID: `todo-del-${billId}`,
      });
      await onMutated();
    } else {
      setCardError(res.error || 'Could not remove bill right now.');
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

  const savedFields = billFieldsFromPayload(selectedItem?.action_payload?.bill_fields);
  const isBillEdited = Object.keys(savedFields).some((key) => editFields[key] !== savedFields[key]);
  // What is typed on this card belongs to this bill, so then the answer is for this bill alone.
  const sameQuestion =
    selectedItem && !isBillEdited ? sameQuestionBills(selectedItem, inbox.items) : [];
  const answeredTogether = sameQuestion.filter((one) => !leftOutIds.includes(one.id));

  /** After a card is done the next one is ready, so a list can be worked through in order. */
  function selectAfter(itemId: string, alsoDone: string[] = []) {
    if (isNarrow) {
      setSelectedId(null);
      return;
    }
    const index = filteredItems.findIndex((it) => it.id === itemId);
    const isOpen = (it: FounderInboxItem) => it.id !== itemId && !alsoDone.includes(it.id);
    const next =
      filteredItems.slice(index + 1).find(isOpen) ??
      filteredItems.slice(0, Math.max(index, 0)).reverse().find(isOpen);
    setSelectedId(next ? next.id : null);
  }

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
      const missingField =
        typeof selectedItem?.action_payload?.missing_field === 'string'
          ? selectedItem.action_payload.missing_field
          : '';
      if (missingField === 'fx_rate') {
        setFieldDraft(res.data.rate);
      }
      setEditFields((prev) => {
        const preview = computeInrPreview(prev.usd_amount, res.data.rate);
        return {
          ...prev,
          fx_rate: res.data.rate,
          ...(preview !== null ? {taxable_value: preview, total_amount: preview} : {}),
        };
      });
    } else {
      setFxFailed(true);
    }
  }

  useEffect(() => setLeftOutIds([]), [selectedItem?.id]);

  useEffect(() => {
    resetRateLookup();
    // Keep the message when the same card comes back refreshed after a save.
    if (errorItemRef.current !== (selectedItem?.id ?? '')) {
      setCardError('');
      errorItemRef.current = '';
    }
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
      (!payload.fx_rate_source || payload.fx_rate_source === PRINTED_FX_RATE) &&
      currency !== 'INR'
    ) {
      void lookupRate(
        currency,
        typeof payload.invoice_date === 'string' ? payload.invoice_date : '',
      );
    }
  }, [selectedItem]);

  function updateBillField(key: string, value: string) {
    const currentCurrency = (editFields.currency || 'INR').trim().toUpperCase();
    setEditFields((prev) => {
      const next = {...prev, [key]: value};
      const cur = (next.currency || 'INR').trim().toUpperCase();
      if (cur !== 'INR' && (key === 'usd_amount' || key === 'fx_rate')) {
        const preview = computeInrPreview(next.usd_amount, next.fx_rate);
        if (preview !== null) {
          next.taxable_value = preview;
          next.total_amount = preview;
        }
      }
      return next;
    });
    const payload = selectedItem?.action_payload || {};
    if (
      selectedItem?.action_kind === 'fix_bill_field' &&
      payload.missing_field === key
    ) {
      setFieldDraft(value);
    }
    if (
      key === 'invoice_date' &&
      currentCurrency !== 'INR' &&
      /^\d{4}-\d{2}-\d{2}$/.test(value)
    ) {
      void lookupRate(currentCurrency, value);
    }
  }

  function changeCurrency(currency: string) {
    const payload = selectedItem?.action_payload || {};
    const original = billFieldsFromPayload(payload.bill_fields);
    const isOriginal = currency === (original.currency || 'INR').toUpperCase();
    // A rate typed for one currency is wrong for another one.
    resetRateLookup();
    setEditFields((prev) => fieldsForCurrency(prev, original, currency));
    if (payload.missing_field === 'fx_rate') {
      setFieldDraft(isOriginal ? original.fx_rate : '');
    }
    if (currency !== 'INR' && !(isOriginal && payload.fx_rate_source)) {
      void lookupRate(
        currency,
        editFields.invoice_date ||
          (typeof payload.invoice_date === 'string' ? payload.invoice_date : ''),
      );
    }
  }

  async function handleConfirmBulkApprove() {
    const ids = cleanApprovableItems.map((it) => String(it.action_payload?.bill_id || '')).filter(Boolean);
    if (ids.length === 0) {
      setConfirmBulkOpen(false);
      return;
    }
    setIsBulkApproving(true);
    const res = await approveCleanBills(ids);
    setIsBulkApproving(false);
    setConfirmBulkOpen(false);
    if (!res.ok) {
      showToast({
        body: res.error || 'Could not approve clean bills right now.',
        type: 'error',
        uniqueID: 'bulk-approve-err',
      });
      return;
    }
    const approved = res.data.approved_count ?? 0;
    const skipped = res.data.skipped_count ?? 0;
    showToast({
      body:
        skipped > 0
          ? `Approved ${approved} bill${approved === 1 ? '' : 's'}. ${skipped} still need${skipped === 1 ? 's' : ''} your check.`
          : `Approved ${approved} bill${approved === 1 ? '' : 's'}.`,
      type: 'info',
      uniqueID: 'bulk-approve-ok',
    });
    setSelectedId(null);
    await onMutated();
  }

  function moveSelection(delta: number) {
    if (filteredItems.length === 0) return;
    const currentIdx = filteredItems.findIndex((it) => it.id === selectedId);
    const nextIdx =
      currentIdx < 0
        ? 0
        : Math.max(0, Math.min(filteredItems.length - 1, currentIdx + delta));
    setSelectedId(filteredItems[nextIdx].id);
    requestAnimationFrame(() => {
      const row = listRef.current?.querySelectorAll('li')[nextIdx];
      row?.scrollIntoView({block: 'nearest'});
      // Focus goes with the highlight. If it stayed on a button above, Enter would press that.
      const rowButton = row?.matches('button, [tabindex]')
        ? row
        : row?.querySelector<HTMLElement>('button, [tabindex]');
      (rowButton as HTMLElement | null | undefined)?.focus({preventScroll: true});
    });
  }

  const hotkeysDisabled =
    isBusy ||
    busyChoice !== '' ||
    confirmBulkOpen ||
    isBulkApproving ||
    batchRemindersOpen ||
    billToRemove !== null ||
    filteredItems.length === 0;
  useHotkeys([
    {
      keys: 'arrowdown',
      isDisabled: hotkeysDisabled,
      onPress: () => moveSelection(1),
    },
    {
      keys: 'j',
      isDisabled: hotkeysDisabled,
      onPress: () => moveSelection(1),
    },
    {
      keys: 'arrowup',
      isDisabled: hotkeysDisabled,
      onPress: () => moveSelection(-1),
    },
    {
      keys: 'k',
      isDisabled: hotkeysDisabled,
      onPress: () => moveSelection(-1),
    },
    {
      keys: 'enter',
      isDisabled:
        hotkeysDisabled ||
        !selectedItem ||
        !CLEAN_ENTER_ACTIONS.has(selectedItem.action_kind),
      onPress: (event) => {
        // A key held down must not approve the next bills too.
        if (event.repeat) return;
        // Enter on a button presses that button, except on the rows of this list.
        const target = event.target as HTMLElement | null;
        if (
          target?.closest('button, a, [role="button"], [role="tab"]') &&
          !listRef.current?.contains(target)
        ) {
          return;
        }
        if (selectedItem) {
          void runPrimaryAction(selectedItem);
        }
      },
    },
    {
      keys: 'escape',
      isDisabled: !(isNarrow && selectedItem !== null),
      onPress: () => setSelectedId(null),
    },
  ]);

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
    selectAfter(item.id);
    await onMutated();
    setBusyChoice('');
  }

  async function submitBillBody(
    item: FounderInboxItem,
    body: Record<string, unknown>,
    answer = '',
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
    if (res.status === 200) {
      const alsoDone = answer ? answeredTogether : [];
      const others = alsoDone.length
        ? await answerSameQuestion(
            alsoDone.map((one) => String(one.action_payload?.bill_id || '')),
            String(payload.question_key || ''),
            answer,
          )
        : null;
      let done = `${payload.is_booked ? 'Saved' : 'Booked'}: ${String(payload.vendor_name || 'the bill')}.`;
      if (body.compared === 'skipped') {
        done = 'Skipped.';
      } else if (body.compared) {
        done = isCorrected(item) ? 'Thank you. Your correction is saved.' : 'Thank you. Lemon read it right.';
      }
      const booked = 1 + (others?.data.booked_bill_ids?.length ?? 0);
      const left = 1 + alsoDone.length - booked;
      showToast({
        body: others
          ? `Saved ${booked} ${booked === 1 ? 'bill' : 'bills'}.${
              left > 0 ? ` ${left} still ${left === 1 ? 'needs' : 'need'} your check.` : ''
            }`
          : done,
        type: 'info',
        uniqueID: `bill-ok-${billId}`,
      });
      selectAfter(
        item.id,
        alsoDone.map((one) => one.id),
      );
      await onMutated();
      setIsBusy(false);
      return;
    }
    const message =
      plainText(res.data.bill?.plain_english_summary || res.error) ||
      'Please double-check that detail before saving.';
    if (res.data.bill) {
      // The edits are saved, and the bill still has a question. Show the card as it is now.
      errorItemRef.current = item.id;
      await onMutated();
    }
    setCardError(message);
    setIsBusy(false);
  }

  async function runChoice(item: FounderInboxItem, answer: string, choiceBody: unknown) {
    const body: Record<string, unknown> =
      choiceBody && typeof choiceBody === 'object'
        ? {...(choiceBody as Record<string, unknown>)}
        : {};
    if (!('founder_approved' in body)) {
      body.founder_approved = true;
    }
    await submitBillBody(item, body, answer);
  }

  async function runNearMatchDecision(
    item: FounderInboxItem,
    decision: 'confirm' | 'dismiss',
  ) {
    const p = item.action_payload || {};
    setIsBusy(true);
    setCardError('');
    const res = await confirmGstr2bNearMatch({
      supplier_gstin: String(p.supplier_gstin || ''),
      books_invoice_no: String(p.books_invoice_no || ''),
      gstr2b_invoice_no: String(p.gstr2b_invoice_no || ''),
      decision,
      return_period: String(p.return_period || ''),
      company_id: inbox.brand_profile.brand_id || undefined,
    });
    if (!res.ok) {
      setIsBusy(false);
      const msg = res.data.error || res.error || 'Could not update this invoice match.';
      setCardError(msg);
      return;
    }
    showToast({
      body:
        decision === 'confirm'
          ? res.data.founder_approved === false
            ? `Linked invoice ${res.data.new_invoice_no || String(p.gstr2b_invoice_no || '')}. Review and approve the bill in To-Do to unlock its credit.`
            : `Linked invoice ${res.data.new_invoice_no || String(p.gstr2b_invoice_no || '')} and updated GST credit.`
          : 'Kept as two separate invoices.',
      type: 'info',
      uniqueID: `near-match-ok-${item.id}`,
    });
    selectAfter(item.id);
    await onMutated();
    setIsBusy(false);
  }

  async function runPrimaryAction(item: FounderInboxItem) {
    const p = item.action_payload || {};
    if (item.action_kind === 'confirm_gstr2b_near_match') {
      await runNearMatchDecision(item, 'confirm');
      return;
    }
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
            body: `Please enter ${
              p.missing_field === 'fx_rate'
                ? `1 ${editFields.currency || 'USD'} in rupees`
                : (p.field_label as string) || 'the missing detail'
            } first.`,
            type: 'error',
            uniqueID: 'todo-field-required',
          });
          return;
        }
      }
      const {mainAnswer, mainBody} = billAnswers(item);
      const body: Record<string, unknown> = {
        ...mainBody,
        ...buildBillEditBody(item, editFields, liveFxQuote),
      };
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
      await submitBillBody(item, body, mainAnswer);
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
      onJumpToMoneyTab('this_month', itemPeriod);
      return;
    }
    if (item.action_kind === 'open_filing') {
      onJumpToMoneyTab('filing', itemPeriod);
      return;
    }
    if (item.action_kind === 'open_tds') {
      onJumpToMoneyTab('tds', itemPeriod);
      return;
    }
    if (item.action_kind === 'open_roc' || item.action_kind === 'open_compliance') {
      onOpenSetup('ca');
      return;
    }
    if (item.action_kind === 'open_setup') {
      if (p.section === 'marketplaces') {
        window.sessionStorage.setItem(SETUP_ANCHOR_KEY, 'marketplaces');
        onOpenSetup('uploads');
        return;
      }
      onOpenSetup('business');
    }
  }

  /** True when what is typed on the card differs from what is saved. */
  function isCorrected(item: FounderInboxItem): boolean {
    const saved = billFieldsFromPayload((item.action_payload || {}).bill_fields);
    return (
      JSON.stringify(buildBillEditBody(item, editFields, null)) !==
      JSON.stringify(buildBillEditBody(item, saved, null))
    );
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
    const answers = isBillItem
      ? billAnswers(item, isCorrected(item))
      : {mainLabel: item.action_label, mainAnswer: '', mainBody: {}, others: []};
    const mainLabel =
      answers.mainAnswer && answeredTogether.length > 0
        ? `${answers.mainLabel} (${answeredTogether.length + 1} bills)`
        : answers.mainLabel;
    const askedFields = questionFields(item);
    // A file with hidden orders in it can be removed, never approved or corrected.
    const isTampered = item.action_kind === 'remove_bill';
    const askToRemove = () =>
      setBillToRemove({id: billId, about: String(p.vendor_name || '') || item.title});
    const missingField =
      item.action_kind === 'fix_bill_field' && typeof p.missing_field === 'string'
        ? p.missing_field
        : '';
    const foreignText =
      missingField === 'fx_rate'
        ? foreignBillText(item, editFields.usd_amount, currency, fieldDraft.trim())
        : null;
    const impactLabel = foreignText?.impact ?? item.rupee_impact_label;
    // A bill to correct, where Lemon cannot say which field is wrong, opens with all of them.
    const comparedDetails = readDetails(item);
    const showsAllFields =
      item.action_kind === 'edit_bill' && askedFields.length === 0 && comparedDetails.length === 0;

    const body = (
      <VStack gap={4}>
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
            {impactLabel && (
              <Text type="supporting" color="secondary" weight="medium">
                {impactLabel}
              </Text>
            )}
          </HStack>
          <Heading level={2}>{item.title}</Heading>
          <Text>{foreignText?.reason ?? plainText(item.plain_reason)}</Text>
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

        {isBillItem && typeof p.vendor_memory_label === 'string' && p.vendor_memory_label.trim() && (
          <Banner
            status="info"
            collapsible={false}
            title={`Pre-filled from last month: ${p.vendor_memory_label}`}
            description={
              typeof p.vendor_memory_tds_section === 'string' && p.vendor_memory_tds_section
                ? `Lemon remembered how you handled this supplier and also flagged TDS (${p.vendor_memory_tds_section}).`
                : 'Lemon remembered how you handled this supplier last month. Confirm or edit any field below.'
            }
          />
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
                  updateBillField(missingField, value);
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

        {isBillItem && askedFields.length > 0 && (
          <BillEditForm
            fields={editFields}
            readCategory={p.read_category}
            readReverseCharge={p.read_reverse_charge}
            onlyFields={askedFields}
            onChangeField={updateBillField}
            onChangeCurrency={changeCurrency}
          />
        )}

        {comparedDetails.length > 0 && (
          <MetadataList>
            {comparedDetails.map(({label, value}) => (
              <MetadataListItem key={label} label={label}>
                {value}
              </MetadataListItem>
            ))}
          </MetadataList>
        )}

        {isBillItem && (
          <BillDocumentViewer
            billId={billId}
            filename={filename}
            hasDocument={hasDoc}
            rawExcerpt={rawExcerpt}
          />
        )}

        {isBillItem && sameQuestion.length > 0 && (
          <SameQuestionList
            bills={sameQuestion}
            tickedIds={answeredTogether.map((one) => one.id)}
            isDisabled={isBusy}
            onChangeTicked={(ids) =>
              setLeftOutIds(sameQuestion.map((one) => one.id).filter((id) => !ids.includes(id)))
            }
          />
        )}

        {isBillItem && !isTampered && (
          <Collapsible
            key={`${item.id}-all-fields`}
            defaultIsOpen={showsAllFields}
            trigger={
              <Text weight="medium">
                {comparedDetails.length > 0 ? 'Correct a detail' : 'Edit other bill details'}
              </Text>
            }>
            <VStack paddingBlockStart={3}>
              <BillEditForm
                fields={editFields}
                readCategory={p.read_category}
                readReverseCharge={p.read_reverse_charge}
                exceptFields={missingField ? [missingField] : askedFields}
                onChangeField={updateBillField}
                onChangeCurrency={changeCurrency}
              />
            </VStack>
          </Collapsible>
        )}

        {item.action_kind === 'copy_whatsapp' && waText && (
          <VStack gap={2}>
            {typeof p.nudge_status === 'string' && p.nudge_status !== 'not_nudged' && (
              <Banner
                status={p.nudge_status === 'nudged' ? 'success' : 'warning'}
                collapsible={false}
                title={
                  p.nudge_status === 'nudged'
                    ? `You reminded them on ${formatIndiaDay(String(p.last_nudged_at || ''))}`
                    : `Time to ask again. Last reminder: ${formatIndiaDay(String(p.last_nudged_at || ''))}`
                }
                description={
                  p.nudge_status === 'nudged'
                    ? 'This card goes away once they file and you add your next GST credit file.'
                    : 'They still have not filed this bill.'
                }
              />
            )}
            <VStack gap={1}>
              <Text type="supporting" color="secondary" weight="medium">
                Message ready to paste in WhatsApp or email:
              </Text>
              <Text type="supporting" color="secondary">
                {waText}
              </Text>
            </VStack>
          </VStack>
        )}

        <CADetailsDisclosure details={item.ca_technical_details} />

        {isBillItem && !isTampered && (
          <HStack>
            <Button
              label="Remove this bill"
              variant="ghost"
              size="sm"
              isDisabled={isBusy}
              onClick={askToRemove}
            />
          </HStack>
        )}
      </VStack>
    );

    // The buttons stay on screen while a long bill scrolls.
    const footer = hasOwnForm ? undefined : (
      <LayoutFooter hasDivider padding={4}>
        <HStack gap={2} wrap="wrap">
          {isTampered ? (
            <>
              <Button
                label={item.action_label}
                variant="primary"
                isLoading={isBusy}
                onClick={askToRemove}
              />
              <Button label="Type the real bill" variant="secondary" onClick={onTypeBill} />
            </>
          ) : item.action_kind === 'confirm_gstr2b_near_match' ? (
            <>
              <Button
                label={item.action_label || 'Yes, same invoice'}
                variant="primary"
                isLoading={isBusy}
                onClick={() => void runNearMatchDecision(item, 'confirm')}
              />
              <Button
                label="No, keep separate"
                variant="secondary"
                isDisabled={isBusy}
                onClick={() => void runNearMatchDecision(item, 'dismiss')}
              />
            </>
          ) : lateChoices.length > 0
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
                  label={mainLabel}
                  variant="primary"
                  isLoading={isBusy}
                  onClick={() => void runPrimaryAction(item)}
                />
              )}
          {answers.others.map((choice) => (
            <Button
              key={`${item.id}-${choice.label}`}
              label={choice.label}
              variant="secondary"
              isDisabled={isBusy}
              onClick={() => void runChoice(item, choice.label, choice.body)}
            />
          ))}
          {item.action_kind === 'copy_whatsapp' && typeof p.wa_me_url === 'string' && (
            <Button
              label="Open WhatsApp"
              variant="secondary"
              href={p.wa_me_url}
              target="_blank"
              rel="noopener noreferrer"
              onClick={() => void markSupplierItemNudged(item, 'whatsapp')}
            />
          )}
          {item.action_kind === 'copy_whatsapp' &&
            typeof p.mailto_url === 'string' &&
            p.mailto_url.length > 0 && (
              <Button
                label="Open Email"
                variant="secondary"
                href={p.mailto_url}
                onClick={() => void markSupplierItemNudged(item, 'email')}
              />
            )}
          {item.action_kind === 'copy_whatsapp' && (
            <Button
              label="I reminded them"
              variant="ghost"
              size="sm"
              isLoading={isBusy}
              onClick={() => void markSupplierItemNudged(item, 'whatsapp')}
            />
          )}
        </HStack>
      </LayoutFooter>
    );

    return (
      <Layout
        height="fill"
        padding={0}
        content={<LayoutContent padding={5}>{body}</LayoutContent>}
        footer={footer}
      />
    );
  }

  const isMobileDetail = isNarrow && selectedItem !== null;

  return (
    <>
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
                  {todoSummary(
                    inbox.snapshot.pending_count,
                    inbox.items.filter(isOptional).length,
                    counts.deadline,
                  )}
                </Text>
              </VStack>
              <HStack gap={3} vAlign="center" wrap="wrap">
                {supplierNudgeCount > 0 && (
                  <Button
                    label={`Remind suppliers (${supplierNudgeCount})`}
                    variant="secondary"
                    size="sm"
                    onClick={() => setBatchRemindersOpen(true)}
                  />
                )}
                {cleanApprovableItems.length > 0 && (
                  <Button
                    label={`Approve all clean bills (${cleanApprovableItems.length})`}
                    variant="secondary"
                    size="sm"
                    isLoading={isBulkApproving}
                    onClick={() => setConfirmBulkOpen(true)}
                  />
                )}
                {failedCount > 0 && (
                  <Button
                    label={`Clear failed imports (${failedCount})`}
                    variant="secondary"
                    size="sm"
                    isLoading={isBusy}
                    onClick={() => void cleanupFailedImports()}
                  />
                )}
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
        <LayoutContent role="main" padding={0} isScrollable={false}>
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
                  <VStack ref={listRef}>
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
                          label={<Text>{item.title}</Text>}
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
                  </VStack>
                )}
                {!isNarrow && filteredItems.length > 0 && (
                  <HStack gap={3} vAlign="center" padding={3}>
                    <HStack gap={1} vAlign="center">
                      <Kbd keys="↑" />
                      <Kbd keys="↓" />
                      <Text type="supporting" color="secondary">
                        Move
                      </Text>
                    </HStack>
                    {selectedItem && CLEAN_ENTER_ACTIONS.has(selectedItem.action_kind) && (
                      <HStack gap={1} vAlign="center">
                        <Kbd keys="Enter" />
                        <Text type="supporting" color="secondary">
                          {answeredTogether.length > 0 ? 'Approve these bills' : 'Approve this bill'}
                        </Text>
                      </HStack>
                    )}
                  </HStack>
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
                  <LayoutPanel resizable={paneResizable} padding={0} isScrollable={false}>
                    {renderDetailPane(selectedItem, false)}
                  </LayoutPanel>
                </>
              )}
            </HStack>
          )}
        </LayoutContent>
      }
    />
    <BulkApproveDialog
      bills={cleanApprovableItems}
      isOpen={confirmBulkOpen}
      isApproving={isBulkApproving}
      onApprove={() => void handleConfirmBulkApprove()}
      onClose={() => setConfirmBulkOpen(false)}
    />
    <AlertDialog
      isOpen={billToRemove !== null}
      onOpenChange={(isOpen) => !isOpen && setBillToRemove(null)}
      title="Remove this bill?"
      description={`${billToRemove?.about ?? ''}: this bill leaves your books. To bring it back, add the file again.`}
      actionLabel="Remove bill"
      isActionLoading={isBusy}
      onAction={() => void removeBill(billToRemove?.id ?? '')}
    />
    <BatchVendorRemindersDialog
      isOpen={batchRemindersOpen}
      onClose={() => setBatchRemindersOpen(false)}
      onUpdated={onMutated}
    />
    </>
  );
}
