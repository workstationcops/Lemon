import {Suspense, lazy, useEffect, useMemo, useRef, useState} from 'react';
import {AlertDialog} from '@astryxdesign/core/AlertDialog';
import {Banner} from '@astryxdesign/core/Banner';
import {Button} from '@astryxdesign/core/Button';
import {Collapsible} from '@astryxdesign/core/Collapsible';
import {Drawer} from '@astryxdesign/core/Drawer';
import {EmptyState} from '@astryxdesign/core/EmptyState';
import {Icon} from '@astryxdesign/core/Icon';
import {
  HStack,
  Layout,
  LayoutContent,
  LayoutHeader,
  VStack,
} from '@astryxdesign/core/Layout';
import {Link} from '@astryxdesign/core/Link';
import {List, ListItem} from '@astryxdesign/core/List';
import {MetadataList, MetadataListItem} from '@astryxdesign/core/MetadataList';
import {Divider} from '@astryxdesign/core/Divider';
import {Selector} from '@astryxdesign/core/Selector';
import {StatusDot} from '@astryxdesign/core/StatusDot';
import {Tab, TabList} from '@astryxdesign/core/TabList';
import {pixel, proportional, Table} from '@astryxdesign/core/Table';
import {Heading, Text} from '@astryxdesign/core/Text';
import {TextInput} from '@astryxdesign/core/TextInput';
import {useToast} from '@astryxdesign/core/Toast';
import {useMediaQuery} from '@astryxdesign/core/hooks';
import {DocumentTextIcon} from '@heroicons/react/24/outline';
import {
  BillEditForm,
  billFieldsFromDraft,
  buildBillApproveBody,
  computeInrPreview,
  emptyBillEditFields,
  fieldsForCurrency,
} from '../components/BillEditForm';
import {CADetailsDisclosure} from '../components/CADetailsDisclosure';
import {RouteLoader} from '../components/RouteLoader';
import {MoreTools} from '../features/helpers/MoreTools';
import {
  apiDelete,
  apiPost,
  getBillHistory,
  getMonthlyDashboard,
  loadMonthOverview,
  lookupFxRate,
  undoBill,
} from '../lib/api';
import {
  addMoneyStrings,
  formatDay,
  formatInr,
  plainText,
} from '../lib/constants';
import {channelLabel} from '../lib/marketplaces';
import {
  type BillHistoryEvent,
  type FounderInboxResponse,
  type FxQuoteResponse,
  type HelperId,
  type MoneyTab,
  type MonthOverview,
  type MonthlyDashboardResponse,
  type NavDestination,
  type StoredPurchaseBill,
  type WorkspaceStateResponse,
} from '../lib/types';

const MonthlyFilingTab = lazy(() =>
  import('./MonthlyFilingTab').then((m) => ({default: m.MonthlyFilingTab})),
);
const TDSTab = lazy(() =>
  import('./TDSTab').then((m) => ({default: m.TDSTab})),
);
const CashDashboardSection = lazy(() =>
  import('../components/CashDashboardSection').then((m) => ({default: m.CashDashboardSection})),
);
const BillDocumentViewer = lazy(() =>
  import('../components/BillDocumentViewer').then((m) => ({default: m.BillDocumentViewer})),
);

function billStatus(bill: StoredPurchaseBill): {
  variant: 'success' | 'warning' | 'error';
  label: string;
} {
  if (bill.result.safe_end_state === 'auto_verified') {
    return {variant: 'success', label: 'Booked'};
  }
  return bill.result.safe_end_state === 'hard_integrity_block'
    ? {variant: 'error', label: 'Stopped'}
    : {variant: 'warning', label: 'Waits in To-Do'};
}

/** Its file has hidden orders in it, so it can only be looked at and removed. */
function isTampered(bill: StoredPurchaseBill): boolean {
  return (bill.result.exceptions ?? []).some((one) => one.code === 'TAMPERED_DOCUMENT');
}

interface MoneyAndTaxPageProps {
  activeTab: MoneyTab;
  /** Opened from "Lemon booked … bills for you" on Home. */
  showsBookedByLemon: boolean;
  /** Little room, because Ask Lemon is open beside the page. */
  isCompact: boolean;
  inbox: FounderInboxResponse;
  workspace: WorkspaceStateResponse;
  activeReturnPeriod: string;
  onChangeReturnPeriod: (period: string) => void;
  onChangeTab: (tab: MoneyTab) => void;
  onOpenHelper: (helper: HelperId) => void;
  /** The step of the GST return to open, when another page asks for one. */
  requestedFilingStep: number | null;
  onClearFilingStep: () => void;
  onAddFiles: () => void;
  onMutated: () => Promise<void>;
  onJumpToNav: (dest: NavDestination) => void;
}

export function MoneyAndTaxPage({
  activeTab,
  showsBookedByLemon,
  isCompact,
  inbox,
  workspace,
  activeReturnPeriod,
  onChangeReturnPeriod,
  onChangeTab,
  onOpenHelper,
  requestedFilingStep,
  onClearFilingStep,
  onAddFiles,
  onMutated,
  onJumpToNav,
}: MoneyAndTaxPageProps) {
  const showToast = useToast();
  const isSmallScreen = useMediaQuery('(max-width: 900px)');
  const isNarrow = isSmallScreen || isCompact;
  const [selectedBill, setSelectedBill] = useState<StoredPurchaseBill | null>(null);
  const [isEditingBill, setIsEditingBill] = useState(false);
  const [billEditFields, setBillEditFields] = useState<Record<string, string>>(() =>
    emptyBillEditFields(),
  );
  const [billEditError, setBillEditError] = useState('');
  const [liveFxQuote, setLiveFxQuote] = useState<FxQuoteResponse | null>(null);
  const fxRequestRef = useRef(0);
  const [billHistory, setBillHistory] = useState<BillHistoryEvent[]>([]);
  const [billHistoryLoading, setBillHistoryLoading] = useState(false);
  const [isSaving, setIsSaving] = useState(false);
  const [undoingId, setUndoingId] = useState('');
  const [loadedMonth, setLoadedMonth] = useState<MonthOverview | null>(null);
  const [monthError, setMonthError] = useState('');
  const [billSearch, setBillSearch] = useState('');
  const [billStatusFilter, setBillStatusFilter] = useState(showsBookedByLemon ? 'by_lemon' : 'all');
  const [billVendorFilter, setBillVendorFilter] = useState('all');
  const [billScope, setBillScope] = useState<'selected_month' | 'all_months'>('selected_month');
  const [dashboard, setDashboard] = useState<MonthlyDashboardResponse | null>(null);
  const [confirmRemoveBill, setConfirmRemoveBill] = useState(false);

  // `workspace` is a new object after every change, so the month is read again then too.
  useEffect(() => {
    let cancelled = false;
    void (async () => {
      const [overviewRes, dashRes] = await Promise.all([
        loadMonthOverview(activeReturnPeriod),
        getMonthlyDashboard(activeReturnPeriod, workspace.active_company_id || undefined),
      ]);
      if (cancelled) {
        return;
      }
      setLoadedMonth(overviewRes.month);
      setMonthError(overviewRes.error);
      if (dashRes.ok) {
        setDashboard(dashRes.data);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [activeReturnPeriod, workspace]);

  const month = loadedMonth?.period === activeReturnPeriod ? loadedMonth : null;
  const monthSales = month?.workspace.latest_sales_recon ?? null;
  type BillTableRow = {bill_id: string; bill: StoredPurchaseBill};

  const baseBills: StoredPurchaseBill[] = useMemo(() => {
    if (billScope === 'all_months') {
      return [...workspace.pending_bills, ...workspace.verified_bills];
    }
    return month ? [...month.workspace.pending_bills, ...month.workspace.verified_bills] : [];
  }, [billScope, month, workspace.pending_bills, workspace.verified_bills]);

  const vendorOptions = useMemo(() => {
    const names = new Set<string>();
    for (const bill of baseBills) {
      const name = (bill.result.vendor_name || '').trim();
      if (name) names.add(name);
    }
    return [
      {value: 'all', label: 'All suppliers'},
      ...Array.from(names)
        .sort((a, b) => a.localeCompare(b))
        .map((name) => ({value: name, label: name})),
    ];
  }, [baseBills]);

  const billRows: BillTableRow[] = useMemo(() => {
    const q = billSearch.trim().toLowerCase();
    return baseBills
      .filter((bill) => {
        if (billStatusFilter === 'by_lemon' && !bill.result.auto_booked_reason) {
          return false;
        }
        if (billStatusFilter === 'ready' && bill.result.safe_end_state !== 'auto_verified') {
          return false;
        }
        if (
          billStatusFilter === 'needs_check' &&
          (bill.result.safe_end_state !== 'needs_review' || bill.result.sec_17_5_blocked)
        ) {
          return false;
        }
        if (billStatusFilter === 'normal_expense' && !bill.result.sec_17_5_blocked) {
          return false;
        }
        if (
          billStatusFilter === 'blocked' &&
          bill.result.safe_end_state !== 'hard_integrity_block'
        ) {
          return false;
        }
        if (billVendorFilter !== 'all' && (bill.result.vendor_name || '').trim() !== billVendorFilter) {
          return false;
        }
        if (q) {
          const hay = [
            bill.result.vendor_name,
            bill.draft.invoice_no,
            bill.result.vendor_gstin,
            bill.result.total_amount,
            bill.draft.description,
          ]
            .join(' ')
            .toLowerCase();
          if (!hay.includes(q)) return false;
        }
        return true;
      })
      .map((bill) => ({bill_id: bill.bill_id, bill}));
  }, [baseBills, billSearch, billStatusFilter, billVendorFilter]);

  const hasActiveBillFilters =
    billSearch.trim() !== '' ||
    billStatusFilter !== 'all' ||
    billVendorFilter !== 'all' ||
    billScope !== 'selected_month';

  function formatHistoryTimestamp(iso: string): string {
    if (!iso) return '';
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return iso;
    return d.toLocaleString('en-IN', {
      day: 'numeric',
      month: 'short',
      year: 'numeric',
      hour: 'numeric',
      minute: '2-digit',
    });
  }

  function historyActionLabel(action: string): string {
    if (action === 'bill_saved') return 'Added';
    if (action === 'bill_approved') return 'Approved';
    if (action === 'bill_edited') return 'Edited';
    if (action === 'bill_undone') return 'Taken out by you';
    if (action === 'bill_bulk_approved') return 'Approved in bulk';
    if (action === 'bill_updated_still_held') return 'Edited, still needs a check';
    const words = action.replace(/^bill_/, '').replace(/_/g, ' ');
    return words.charAt(0).toUpperCase() + words.slice(1);
  }

  function openBillDetail(bill: StoredPurchaseBill) {
    fxRequestRef.current += 1;
    setLiveFxQuote(null);
    setSelectedBill(bill);
    setBillEditFields(billFieldsFromDraft(bill.draft));
    setBillEditError('');
    setIsEditingBill(bill.result.safe_end_state !== 'auto_verified' && !isTampered(bill));
    setBillHistory([]);
    setBillHistoryLoading(true);
    void getBillHistory(bill.bill_id).then((res) => {
      setBillHistoryLoading(false);
      if (res.ok && Array.isArray(res.data.events)) {
        setBillHistory(res.data.events);
      }
    });
  }

  async function refreshBillFxQuote(clean: string, invoiceDate: string) {
    const request = fxRequestRef.current + 1;
    fxRequestRef.current = request;
    setLiveFxQuote(null);
    const res = await lookupFxRate(clean, invoiceDate || undefined);
    if (request !== fxRequestRef.current) return;
    if (res.ok && res.data.is_live_reference && res.data.rate) {
      setLiveFxQuote(res.data);
      setBillEditFields((prev) => {
        if ((prev.currency || 'INR').trim().toUpperCase() !== clean) return prev;
        const preview = computeInrPreview(prev.usd_amount, res.data.rate);
        return {
          ...prev,
          currency: clean,
          fx_rate: res.data.rate,
          ...(preview !== null ? {taxable_value: preview, total_amount: preview} : {}),
        };
      });
    }
  }

  function handleBillFieldChange(key: string, val: string) {
    const currentCurrency = (billEditFields.currency || 'INR').trim().toUpperCase();
    setBillEditFields((prev) => {
      const next = {...prev, [key]: val};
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
    if (
      key === 'invoice_date' &&
      currentCurrency !== 'INR' &&
      /^\d{4}-\d{2}-\d{2}$/.test(val)
    ) {
      void refreshBillFxQuote(currentCurrency, val);
    }
  }

  async function handleBillCurrencyChange(cur: string) {
    const clean = cur.trim().toUpperCase() || 'INR';
    fxRequestRef.current += 1;
    setLiveFxQuote(null);
    const original = selectedBill
      ? billFieldsFromDraft(selectedBill.draft)
      : emptyBillEditFields();
    setBillEditFields((prev) => fieldsForCurrency(prev, original, clean));
    if (clean !== 'INR') {
      await refreshBillFxQuote(clean, billEditFields.invoice_date || '');
    }
  }

  async function saveSelectedBillChanges() {
    if (!selectedBill) {
      return;
    }
    setIsSaving(true);
    setBillEditError('');
    const originalFields = billFieldsFromDraft(selectedBill.draft);
    const body = buildBillApproveBody(originalFields, billEditFields, {
      liveFxQuote,
      fxRateSource: selectedBill.draft.fx_rate_source,
      fxRateDate: selectedBill.draft.fx_rate_date || undefined,
    });
    const res = await apiPost<{
      status?: string;
      bill?: {plain_english_summary?: string};
      error?: string;
    }>(`/api/v1/workspace/bills/${encodeURIComponent(selectedBill.bill_id)}/approve`, body);
    setIsSaving(false);
    if (res.status === 200) {
      showToast({
        body:
          selectedBill.result.safe_end_state === 'auto_verified'
            ? 'Bill changes saved and edit history recorded.'
            : 'Bill saved to verified books.',
        type: 'info',
        uniqueID: 'bill-saved',
      });
      setSelectedBill(null);
      await onMutated();
    } else if (res.data.bill) {
      // The changes are saved, but the bill now has an open question and leaves the Ready list.
      showToast({
        body: `Changes saved. This bill now waits in To-Do: ${
          plainText(res.data.bill.plain_english_summary) || 'one detail needs a check.'
        }`,
        type: 'info',
        uniqueID: 'bill-saved-held',
      });
      setSelectedBill(null);
      await onMutated();
    } else {
      const msg = plainText(res.error) || 'Could not save bill changes yet.';
      setBillEditError(msg);
    }
  }

  async function undoBooked(bill: StoredPurchaseBill) {
    setUndoingId(bill.bill_id);
    const res = await undoBill(bill.bill_id);
    setUndoingId('');
    showToast({
      body: res.ok
        ? 'Taken out of your books. The bill waits in To-Do.'
        : res.error || 'Lemon could not undo this. Try again.',
      type: res.ok ? 'info' : 'error',
      uniqueID: 'bill-undone',
    });
    if (res.ok) {
      setSelectedBill(null);
      await onMutated();
    }
  }

  async function deleteSelectedBill() {
    if (!selectedBill) {
      return;
    }
    setIsSaving(true);
    const res = await apiDelete<{error?: string}>(
      `/api/v1/workspace/bills/${encodeURIComponent(selectedBill.bill_id)}`,
    );
    setIsSaving(false);
    setConfirmRemoveBill(false);
    if (res.ok) {
      showToast({body: 'Removed the bill from your books.', type: 'info', uniqueID: 'bill-deleted'});
      setSelectedBill(null);
      await onMutated();
    } else {
      showToast({
        body: res.error || 'Could not remove that bill right now.',
        type: 'error',
        uniqueID: 'bill-del-err',
      });
    }
  }

  const allColumns = [
    {
      key: 'vendor',
      header: 'Supplier',
      width: proportional(3),
      renderCell: (row: BillTableRow) => (
        <VStack gap={0.5}>
          <Link weight="medium" color="primary" onClick={() => openBillDetail(row.bill)}>
            {row.bill.result.vendor_name || row.bill_id}
          </Link>
          {isNarrow && (
            <Text type="supporting" color="secondary">
              {[formatDay(row.bill.result.invoice_date), billStatus(row.bill).label]
                .filter(Boolean)
                .join(' · ')}
            </Text>
          )}
          {row.bill.result.auto_booked_reason && (
            <Text type="supporting" color="secondary">
              {row.bill.result.auto_booked_reason}
            </Text>
          )}
        </VStack>
      ),
    },
    {
      key: 'date',
      header: 'Bill date',
      width: pixel(110),
      renderCell: (row: BillTableRow) => (
        <Text type="supporting" color="secondary">
          {formatDay(row.bill.result.invoice_date) || '—'}
        </Text>
      ),
    },
    {
      key: 'amount',
      header: 'Total',
      width: pixel(120),
      renderCell: (row: BillTableRow) => (
        <Text weight="medium" hasTabularNumbers>
          {formatInr(row.bill.result.total_amount)}
        </Text>
      ),
    },
    {
      key: 'status',
      header: 'Status',
      width: pixel(140),
      renderCell: (row: BillTableRow) => {
        const status = billStatus(row.bill);
        return (
          <HStack gap={2} vAlign="center">
            <StatusDot variant={status.variant} label={status.label} />
            <Text type="supporting" color="secondary">
              {status.label}
            </Text>
          </HStack>
        );
      },
    },
    {
      key: 'undo',
      header: '',
      width: pixel(104),
      renderCell: (row: BillTableRow) =>
        row.bill.result.safe_end_state === 'auto_verified' && (
          <Button
            label="Undo"
            variant="ghost"
            size="sm"
            isLoading={undoingId === row.bill_id}
            isDisabled={undoingId !== ''}
            onClick={() => void undoBooked(row.bill)}
          />
        ),
    },
  ];
  // With little room the date and the status stand under the supplier's name.
  const columns = isNarrow
    ? allColumns.filter((column) => column.key !== 'date' && column.key !== 'status')
    : allColumns;

  return (
    <Layout
      height="fill"
      padding={0}
      header={
        <LayoutHeader padding={0}>
          <VStack gap={0}>
            <HStack gap={3} vAlign="center" hAlign="between" wrap="wrap" padding={4}>
              <VStack gap={0.5}>
                <Heading level={1}>Money &amp; Tax</Heading>
                <Text type="supporting" color="secondary">
                  Your sales, bills and GST of the month.
                </Text>
              </VStack>
              <HStack gap={2} vAlign="center" wrap="wrap">
                <MoreTools onOpenHelper={onOpenHelper} />
                {activeTab === 'this_month' && (
                  <Button
                    label="Add files"
                    variant="primary"
                    size="sm"
                    icon={<Icon icon="upload" size="sm" />}
                    onClick={onAddFiles}
                  />
                )}
              </HStack>
            </HStack>

            <VStack paddingInline={1}>
              <TabList
                hasDivider
                value={activeTab}
                onChange={(v) => onChangeTab(v as MoneyTab)}>
                <Tab value="this_month" label="This Month" />
                <Tab value="filing" label="Monthly Filing" />
                <Tab value="tds" label="TDS" />
              </TabList>
            </VStack>
          </VStack>
        </LayoutHeader>
      }
      content={
        <LayoutContent role="main" padding={5} isScrollable>
          {monthError && (
            <VStack paddingBlockEnd={4} maxWidth={960}>
              <Banner status="error" collapsible={false} title={monthError} />
            </VStack>
          )}

          {activeTab === 'this_month' && !month && !monthError && (
            <RouteLoader label="Loading the month…" />
          )}

          {activeTab === 'this_month' && month && (
            <VStack gap={6} maxWidth={960}>
              <Text color="secondary">
                {month.workspace.latest_gstr2b_recon
                  ? `GST credit you can claim from your suppliers: ${formatInr(
                      month.inbox.snapshot.bills_credit_safe_inr,
                    )}.`
                  : 'Add your GST credit file (GSTR-2B) to see the credit from your bills.'}
              </Text>

              <VStack gap={3}>
                <HStack hAlign="between" vAlign="center" wrap="wrap" gap={2}>
                  <Heading level={3}>
                    Purchase bills ({billRows.length}
                    {billRows.length !== baseBills.length ? ` of ${baseBills.length}` : ''})
                  </Heading>
                  <HStack gap={2}>
                    {month.inbox.snapshot.pending_count > 0 && (
                      <Button
                        label="Open To-Do"
                        variant="ghost"
                        size="sm"
                        onClick={() => onJumpToNav('todo')}
                      />
                    )}
                    {hasActiveBillFilters && (
                      <Button
                        label="Clear filters"
                        variant="ghost"
                        size="sm"
                        onClick={() => {
                          setBillSearch('');
                          setBillStatusFilter('all');
                          setBillVendorFilter('all');
                          setBillScope('selected_month');
                        }}
                      />
                    )}
                  </HStack>
                </HStack>

                <HStack gap={2} wrap="wrap" vAlign="end">
                  <TextInput
                    label="Search bills"
                    isLabelHidden
                    placeholder="Search bills by name, number or ₹"
                    value={billSearch}
                    onChange={setBillSearch}
                    width={280}
                  />
                  <Selector
                    label="Status"
                    isLabelHidden
                    size="sm"
                    options={[
                      {value: 'all', label: 'All statuses'},
                      {value: 'ready', label: 'Booked'},
                      {value: 'by_lemon', label: 'Booked by Lemon'},
                      {value: 'needs_check', label: 'Needs check'},
                      {value: 'normal_expense', label: 'Normal expense'},
                      {value: 'blocked', label: 'Stopped'},
                    ]}
                    value={billStatusFilter}
                    onChange={(v) => v && setBillStatusFilter(v)}
                  />
                  <Selector
                    label="Month scope"
                    isLabelHidden
                    size="sm"
                    options={[
                      {value: 'selected_month', label: 'This month'},
                      {value: 'all_months', label: 'All months'},
                    ]}
                    value={billScope}
                    onChange={(v) =>
                      v && setBillScope(v as 'selected_month' | 'all_months')
                    }
                  />
                  {vendorOptions.length > 2 && (
                    <Selector
                      label="Supplier"
                      isLabelHidden
                      size="sm"
                      options={vendorOptions}
                      value={billVendorFilter}
                      onChange={(v) => v && setBillVendorFilter(v)}
                    />
                  )}
                </HStack>

                <Table
                  data={billRows}
                  columns={columns}
                  idKey="bill_id"
                  hasHover
                  emptyState={
                    <EmptyState
                      title={
                        hasActiveBillFilters
                          ? 'No matching bills'
                          : 'No bills this month yet'
                      }
                      description={
                        hasActiveBillFilters
                          ? 'Try clearing a filter or switching to All months.'
                          : 'Drop bills, photos or a whole folder anywhere on this page.'
                      }
                      icon={<Icon icon={DocumentTextIcon} size="lg" />}
                      isCompact
                      actions={
                        hasActiveBillFilters ? (
                          <Button
                            label="Clear filters"
                            variant="secondary"
                            onClick={() => {
                              setBillSearch('');
                              setBillStatusFilter('all');
                              setBillVendorFilter('all');
                              setBillScope('selected_month');
                            }}
                          />
                        ) : (
                          <Button label="Add files" variant="secondary" onClick={onAddFiles} />
                        )
                      }
                    />
                  }
                />
              </VStack>

              <VStack gap={2}>
                <Divider />
                <HStack hAlign="between" vAlign="center" wrap="wrap" gap={2}>
                  <Heading level={3}>Sales</Heading>
                  <Button
                    label="Product tax codes"
                    variant="ghost"
                    size="sm"
                    onClick={() => onOpenHelper('scale')}
                  />
                </HStack>
                {!monthSales && month.marketplaces.length === 0 && (
                  <Text color="secondary">No sales added this month yet.</Text>
                )}
                {monthSales && (
                  <Text color="secondary">
                    Shopify after returns:{' '}
                    {formatInr(monthSales.sales_after_returns_total ?? monthSales.net_gst_sales_total)}{' '}
                    · Cash on delivery not paid to you yet: {formatInr(monthSales.cod_pending_total)}
                  </Text>
                )}
                {month.marketplaces.map((run) => (
                  <Text key={run.run_id} color="secondary">
                    {channelLabel(run.channel)}: {run.summary?.invoices_included ?? 0} of{' '}
                    {run.summary?.invoices_total ?? 0} invoices are in your return.
                  </Text>
                ))}
              </VStack>

              {dashboard && dashboard.monthly_series.length > 0 && (
                <Collapsible
                  defaultIsOpen={false}
                  trigger={<Text weight="medium">Compare months</Text>}>
                  <Suspense fallback={null}>
                    <CashDashboardSection
                      activePeriod={activeReturnPeriod}
                      current={dashboard.current_metrics}
                      series={dashboard.monthly_series}
                      onSelectPeriod={(period) => onChangeReturnPeriod(period)}
                    />
                  </Suspense>
                </Collapsible>
              )}

              <CADetailsDisclosure
                details={
                  month.workspace.books_balanced
                    ? `Books balance: ${formatInr(
                        addMoneyStrings(month.workspace.trial_balance.map((p) => p.dr)),
                      )} on both sides, ${month.workspace.auto_verified_bills_count} bills.`
                    : 'Books do not balance yet.'
                }
              />
            </VStack>
          )}

          {activeTab === 'filing' && (
            <Suspense fallback={<RouteLoader label="Opening section…" />}>
              <MonthlyFilingTab
                profile={inbox.brand_profile}
                workspace={workspace}
                month={month}
                activeReturnPeriod={activeReturnPeriod}
                requestedStep={requestedFilingStep}
                onClearRequestedStep={onClearFilingStep}
                onJumpToNav={onJumpToNav}
                onAddFiles={onAddFiles}
                onMutated={onMutated}
              />
            </Suspense>
          )}

          {activeTab === 'tds' && (
            <Suspense fallback={<RouteLoader label="Loading TDS tab…" />}>
              <TDSTab
                profile={inbox.brand_profile}
                workspace={workspace}
                activeReturnPeriod={activeReturnPeriod}
                onMutated={onMutated}
              />
            </Suspense>
          )}

          <Drawer
            isOpen={selectedBill !== null}
            onOpenChange={(open) => !open && setSelectedBill(null)}
            label={selectedBill?.result.vendor_name || 'Bill details'}
            width={520}
            padding={5}>
            {selectedBill && (
              <VStack gap={4}>
                <Heading level={3}>
                  {selectedBill.result.vendor_name || selectedBill.bill_id}
                </Heading>
                <Text>
                  {selectedBill.result.auto_booked_reason ||
                    (isTampered(selectedBill) && selectedBill.result.exceptions?.[0]?.narration) ||
                    selectedBill.result.plain_english_summary}
                </Text>

                <Suspense fallback={<RouteLoader label="Loading bill preview…" />}>
                  <BillDocumentViewer
                    billId={selectedBill.bill_id}
                    filename={selectedBill.draft.filename}
                    hasDocument={selectedBill.has_document}
                    rawExcerpt={
                      selectedBill.draft.raw_excerpt.includes('generativelanguage.googleapis.com')
                        ? 'Automatic reading paused safely — remove this import or enter details manually.'
                        : selectedBill.draft.raw_excerpt
                    }
                  />
                </Suspense>

                <MetadataList orientation="vertical">
                  <MetadataListItem label="Total">
                    {formatInr(selectedBill.result.total_amount)}
                  </MetadataListItem>
                  <MetadataListItem label="Invoice number">
                    {selectedBill.draft.invoice_no || 'Missing'}
                  </MetadataListItem>
                  <MetadataListItem label="Date">
                    {formatDay(selectedBill.result.invoice_date) || '—'}
                  </MetadataListItem>
                </MetadataList>

                {billEditError && (
                  <Banner
                    status="error"
                    collapsible={false}
                    title="Could not save changes"
                    description={billEditError}
                  />
                )}

                {!isTampered(selectedBill) && (
                  <HStack gap={2} wrap="wrap">
                    {selectedBill.result.safe_end_state === 'auto_verified' && (
                      <Button
                        label="Undo"
                        variant="secondary"
                        size="sm"
                        isLoading={undoingId === selectedBill.bill_id}
                        onClick={() => void undoBooked(selectedBill)}
                      />
                    )}
                    <Button
                      label={isEditingBill ? 'Hide editor' : 'Edit details'}
                      variant="secondary"
                      size="sm"
                      onClick={() => setIsEditingBill((prev) => !prev)}
                    />
                  </HStack>
                )}

                {isEditingBill && (
                  <VStack gap={3}>
                    <BillEditForm
                      fields={billEditFields}
                      readCategory={selectedBill.result.category}
                      readReverseCharge={selectedBill.result.rcm_kind}
                      onChangeField={handleBillFieldChange}
                      onChangeCurrency={(cur) => void handleBillCurrencyChange(cur)}
                    />
                    <HStack gap={2}>
                      <Button
                        label={
                          selectedBill.result.safe_end_state === 'auto_verified'
                            ? 'Save changes'
                            : 'Approve & Save'
                        }
                        variant="primary"
                        isLoading={isSaving}
                        onClick={() => void saveSelectedBillChanges()}
                      />
                    </HStack>
                  </VStack>
                )}

                <Collapsible
                  defaultIsOpen={false}
                  trigger={
                    <Text type="supporting" color="secondary" weight="medium">
                      {`Edit history (${billHistoryLoading ? '…' : billHistory.length})`}
                    </Text>
                  }>
                  {billHistoryLoading ? (
                    <Text type="supporting" color="secondary">
                      Loading history…
                    </Text>
                  ) : billHistory.length === 0 ? (
                    <Text type="supporting" color="secondary">
                      No changes recorded yet.
                    </Text>
                  ) : (
                    <List density="compact" hasDividers edge="flush">
                      {billHistory.map((ev) => (
                        <ListItem
                          key={ev.event_id}
                          label={historyActionLabel(ev.action)}
                          description={
                            <VStack gap={0.5}>
                              <Text type="supporting" color="secondary">
                                {formatHistoryTimestamp(ev.created_at)}
                              </Text>
                              <Text type="supporting" color="secondary">
                                {ev.detail}
                              </Text>
                            </VStack>
                          }
                        />
                      ))}
                    </List>
                  )}
                </Collapsible>

                <CADetailsDisclosure
                  details={`Bill ID: ${selectedBill.bill_id} | GSTIN: ${selectedBill.draft.vendor_gstin || 'None'} | Goods ITC: ${formatInr(selectedBill.result.eligible_goods_itc)} | Services ITC: ${formatInr(selectedBill.result.eligible_services_itc)} | Blocked: ${formatInr(selectedBill.result.blocked_itc)}`}
                />

                <HStack>
                  <Button
                    label="Remove this bill"
                    variant="ghost"
                    size="sm"
                    isDisabled={isSaving}
                    onClick={() => setConfirmRemoveBill(true)}
                  />
                </HStack>
              </VStack>
            )}
          </Drawer>
          <AlertDialog
            isOpen={confirmRemoveBill}
            onOpenChange={setConfirmRemoveBill}
            title="Remove this bill?"
            description="The bill leaves your books. To bring it back, you have to add the file again."
            actionLabel="Remove bill"
            isActionLoading={isSaving}
            onAction={() => void deleteSelectedBill()}
          />
        </LayoutContent>
      }
    />
  );
}
