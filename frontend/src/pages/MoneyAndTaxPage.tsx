import {Suspense, lazy, useEffect, useMemo, useRef, useState} from 'react';
import {Banner} from '@astryxdesign/core/Banner';
import {Button} from '@astryxdesign/core/Button';
import {Card} from '@astryxdesign/core/Card';
import {Collapsible} from '@astryxdesign/core/Collapsible';
import {Drawer} from '@astryxdesign/core/Drawer';
import {EmptyState} from '@astryxdesign/core/EmptyState';
import {Grid} from '@astryxdesign/core/Grid';
import {Icon} from '@astryxdesign/core/Icon';
import {
  HStack,
  Layout,
  LayoutContent,
  LayoutHeader,
  VStack,
} from '@astryxdesign/core/Layout';
import {List, ListItem} from '@astryxdesign/core/List';
import {MetadataList, MetadataListItem} from '@astryxdesign/core/MetadataList';
import {Divider} from '@astryxdesign/core/Divider';
import {Selector} from '@astryxdesign/core/Selector';
import {StatusDot} from '@astryxdesign/core/StatusDot';
import {Tab, TabList} from '@astryxdesign/core/TabList';
import {Table} from '@astryxdesign/core/Table';
import {Heading, Text} from '@astryxdesign/core/Text';
import {TextInput} from '@astryxdesign/core/TextInput';
import {useToast} from '@astryxdesign/core/Toast';
import {DocumentTextIcon} from '@heroicons/react/24/outline';
import {
  BillEditForm,
  billFieldsFromDraft,
  buildBillApproveBody,
  computeInrPreview,
  emptyBillEditFields,
} from '../components/BillEditForm';
import {CADetailsDisclosure} from '../components/CADetailsDisclosure';
import {RouteLoader} from '../components/RouteLoader';
import {
  apiDelete,
  apiPost,
  getBillHistory,
  getMonthlyDashboard,
  loadMonthOverview,
  lookupFxRate,
} from '../lib/api';
import {
  addMoneyStrings,
  formatDay,
  formatInr,
  formatMonth,
  monthOptions,
  plainText,
} from '../lib/constants';
import {ACCEPTED_UPLOAD_EXTENSIONS} from '../lib/folderIntake';
import {channelLabel} from '../lib/marketplaces';
import {
  SETUP_ANCHOR_KEY,
  type BillHistoryEvent,
  type FounderInboxResponse,
  type FxQuoteResponse,
  type HelperId,
  type MoneyTab,
  type MonthOverview,
  type MonthlyCloseStep,
  type MonthlyDashboardResponse,
  type NavDestination,
  type SetupSection,
  type StoredPurchaseBill,
  type WorkspaceStateResponse,
} from '../lib/types';

const MonthlyFilingTab = lazy(() =>
  import('./MonthlyFilingTab').then((m) => ({default: m.MonthlyFilingTab})),
);
const TDSTab = lazy(() =>
  import('./TDSTab').then((m) => ({default: m.TDSTab})),
);
const HelpersTab = lazy(() =>
  import('./HelpersTab').then((m) => ({default: m.HelpersTab})),
);
const MonthlyCloseBar = lazy(() =>
  import('../components/MonthlyCloseBar').then((m) => ({default: m.MonthlyCloseBar})),
);
const CashDashboardSection = lazy(() =>
  import('../components/CashDashboardSection').then((m) => ({default: m.CashDashboardSection})),
);
const BillDocumentViewer = lazy(() =>
  import('../components/BillDocumentViewer').then((m) => ({default: m.BillDocumentViewer})),
);
const ManualBillDialog = lazy(() =>
  import('../components/ManualBillDialog').then((m) => ({default: m.ManualBillDialog})),
);

interface MoneyAndTaxPageProps {
  activeTab: MoneyTab;
  activeHelper: HelperId | null;
  inbox: FounderInboxResponse;
  workspace: WorkspaceStateResponse;
  activeReturnPeriod: string;
  onChangeReturnPeriod: (period: string) => void;
  onChangeTab: (tab: MoneyTab) => void;
  onSelectHelper: (helper: HelperId | null) => void;
  onDropFiles: (files: File[]) => void;
  onMutated: () => Promise<void>;
  onJumpToNav: (dest: NavDestination) => void;
  onOpenSetup: (section: SetupSection) => void;
}

export function MoneyAndTaxPage({
  activeTab,
  activeHelper,
  inbox,
  workspace,
  activeReturnPeriod,
  onChangeReturnPeriod,
  onChangeTab,
  onSelectHelper,
  onDropFiles,
  onMutated,
  onJumpToNav,
  onOpenSetup,
}: MoneyAndTaxPageProps) {
  const showToast = useToast();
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
  const [loadedMonth, setLoadedMonth] = useState<MonthOverview | null>(null);
  const [monthError, setMonthError] = useState('');
  const [manualBillOpen, setManualBillOpen] = useState(false);
  const [billSearch, setBillSearch] = useState('');
  const [billStatusFilter, setBillStatusFilter] = useState('all');
  const [billVendorFilter, setBillVendorFilter] = useState('all');
  const [billScope, setBillScope] = useState<'selected_month' | 'all_months'>('selected_month');
  const [dashboard, setDashboard] = useState<MonthlyDashboardResponse | null>(null);
  const [requestedFilingStep, setRequestedFilingStep] = useState<number | null>(null);
  const fileRef = useRef<HTMLInputElement | null>(null);
  const folderRef = useRef<HTMLInputElement | null>(null);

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

  function handleSelectCloseStep(step: MonthlyCloseStep) {
    if (step.action_target === 'todo') {
      onJumpToNav('todo');
      return;
    }
    if (step.action_target === 'setup_banking') {
      window.sessionStorage.setItem(SETUP_ANCHOR_KEY, 'banking');
      onOpenSetup('connections');
      return;
    }
    if (step.action_target === 'setup_marketplaces') {
      window.sessionStorage.setItem(SETUP_ANCHOR_KEY, 'marketplaces');
      onOpenSetup('connections');
      return;
    }
    if (step.action_target === 'setup_ca') {
      onOpenSetup('ca');
      return;
    }
    if (step.action_target === 'filing_step2') {
      setRequestedFilingStep(1);
      onChangeTab('filing');
      return;
    }
    if (step.action_target === 'filing_step3') {
      setRequestedFilingStep(2);
      onChangeTab('filing');
      return;
    }
    onChangeTab('this_month');
  }

  const month = loadedMonth?.period === activeReturnPeriod ? loadedMonth : null;
  const monthLabel = formatMonth(activeReturnPeriod);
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
    setIsEditingBill(bill.result.safe_end_state !== 'auto_verified');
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
    const originalCurrency = (selectedBill?.draft.currency || 'INR').toUpperCase();
    const isOriginal = clean === originalCurrency;
    const originalFxRate = selectedBill ? billFieldsFromDraft(selectedBill.draft).fx_rate : '';
    setBillEditFields((prev) => ({
      ...prev,
      currency: clean,
      fx_rate: isOriginal ? originalFxRate : '',
    }));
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
      showToast({body: msg, type: 'error', uniqueID: 'bill-err'});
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
    if (res.ok) {
      showToast({body: 'Bill removed from workspace.', type: 'info', uniqueID: 'bill-deleted'});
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

  const columns = [
    {
      key: 'vendor',
      header: 'Supplier',
      renderCell: (row: BillTableRow) => (
        <Button
          label={row.bill.result.vendor_name || row.bill_id}
          variant="ghost"
          size="sm"
          onClick={() => openBillDetail(row.bill)}
        />
      ),
    },
    {
      key: 'date',
      header: 'Bill date',
      renderCell: (row: BillTableRow) => (
        <Text type="supporting" color="secondary">
          {formatDay(row.bill.result.invoice_date) || '—'}
        </Text>
      ),
    },
    {
      key: 'amount',
      header: 'Total',
      renderCell: (row: BillTableRow) => (
        <Text weight="medium" hasTabularNumbers>
          {formatInr(row.bill.result.total_amount)}
        </Text>
      ),
    },
    {
      key: 'status',
      header: 'Status',
      renderCell: (row: BillTableRow) => (
        <HStack gap={2} vAlign="center">
          <StatusDot
            variant={
              row.bill.result.safe_end_state === 'auto_verified'
                ? 'success'
                : row.bill.result.safe_end_state === 'hard_integrity_block'
                  ? 'error'
                  : 'warning'
            }
            label={
              row.bill.result.safe_end_state === 'auto_verified'
                ? 'Ready'
                : row.bill.result.safe_end_state === 'hard_integrity_block'
                  ? 'Blocked'
                  : 'Needs check'
            }
          />
          <Text type="supporting" color="secondary">
            {row.bill.result.safe_end_state === 'auto_verified'
              ? 'Ready'
              : row.bill.result.sec_17_5_blocked
                ? 'Normal expense'
                : 'Needs check'}
          </Text>
        </HStack>
      ),
    },
  ];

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
                  Your sales, bills, monthly GST filing, and guided helpers in one place.
                </Text>
              </VStack>
              <HStack gap={2} vAlign="center" wrap="wrap">
                <Selector
                  label="Month"
                  isLabelHidden
                  size="sm"
                  options={monthOptions([
                    ...(workspace.available_return_periods ?? []),
                    activeReturnPeriod,
                  ])}
                  value={activeReturnPeriod}
                  onChange={(value) => value && onChangeReturnPeriod(value)}
                />
                <Button
                  label="Type a bill"
                  variant="secondary"
                  size="sm"
                  onClick={() => setManualBillOpen(true)}
                />
                <Button
                  label="Upload folder"
                  variant="secondary"
                  size="sm"
                  onClick={() => folderRef.current?.click()}
                />
                <Button
                  label="Add bill or file"
                  variant="primary"
                  size="sm"
                  icon={<Icon icon="upload" size="sm" />}
                  onClick={() => fileRef.current?.click()}
                />
                <input
                  ref={fileRef}
                  type="file"
                  multiple
                  accept={ACCEPTED_UPLOAD_EXTENSIONS}
                  hidden
                  onChange={(e) => {
                    const list = e.target.files ? Array.from(e.target.files) : [];
                    if (list.length > 0) {
                      onDropFiles(list);
                    }
                    e.target.value = '';
                  }}
                />
                <input
                  ref={(el) => {
                    folderRef.current = el;
                    if (el) {
                      el.setAttribute('webkitdirectory', '');
                      el.setAttribute('directory', '');
                    }
                  }}
                  type="file"
                  multiple
                  hidden
                  onChange={(e) => {
                    const list = e.target.files ? Array.from(e.target.files) : [];
                    if (list.length > 0) {
                      onDropFiles(list);
                    }
                    e.target.value = '';
                  }}
                />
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
                <Tab value="helpers" label="Helpers" />
              </TabList>
            </VStack>
          </VStack>
        </LayoutHeader>
      }
      content={
        <LayoutContent role="main" padding={5} isScrollable>
          {monthError && activeTab !== 'helpers' && (
            <VStack paddingBlockEnd={4} maxWidth={960}>
              <Banner status="error" collapsible={false} title={monthError} />
            </VStack>
          )}

          {activeTab === 'this_month' && !month && !monthError && (
            <RouteLoader label={`Loading ${monthLabel}…`} />
          )}

          {activeTab === 'this_month' && month && (
            <VStack gap={6} maxWidth={960}>
              {dashboard && (
                <Suspense fallback={null}>
                  <MonthlyCloseBar
                    closeBar={dashboard.close_bar}
                    onSelectStep={handleSelectCloseStep}
                  />
                </Suspense>
              )}

              {/* 3 restrained summary figures */}
              <Grid
                columns={{minWidth: 180, max: 3, repeat: 'fit'}}
                gap={3}
                width="100%"
                align="stretch"
                justify="stretch">
                <Card variant="muted" padding={4} height="100%" minHeight={104}>
                  <VStack gap={1}>
                    <Text type="supporting" color="secondary">
                      Received in your bank
                    </Text>
                    <Heading level={2} type="display-3">
                      {formatInr(month.inbox.snapshot.money_in_inr)}
                    </Heading>
                  </VStack>
                </Card>

                <Card variant="muted" padding={4} height="100%" minHeight={104}>
                  <VStack gap={1}>
                    <Text type="supporting" color="secondary">
                      GST credit you can claim
                    </Text>
                    <Heading level={2} type="display-3">
                      {formatInr(month.inbox.snapshot.bills_credit_safe_inr)}
                    </Heading>
                    {!month.workspace.latest_gstr2b_recon && (
                      <Text type="supporting" color="secondary">
                        Add your GST credit file (GSTR-2B) to see the credit from your bills.
                      </Text>
                    )}
                  </VStack>
                </Card>

                <Card variant="muted" padding={4} height="100%" minHeight={104}>
                  <VStack gap={1}>
                    <Text type="supporting" color="secondary">
                      Needs attention
                    </Text>
                    <Heading level={2} type="display-3">
                      {`${month.inbox.snapshot.pending_count} ${
                        month.inbox.snapshot.pending_count === 1 ? 'item' : 'items'
                      }`}
                    </Heading>
                    {addMoneyStrings([month.inbox.snapshot.money_at_risk_inr]) !== '0.00' && (
                      <Text type="supporting" color="secondary" hasTabularNumbers>
                        {formatInr(month.inbox.snapshot.money_at_risk_inr)} affected
                      </Text>
                    )}
                  </VStack>
                </Card>
              </Grid>

              {dashboard && dashboard.monthly_series.length > 0 && (
                <Suspense fallback={null}>
                  <CashDashboardSection
                    activePeriod={activeReturnPeriod}
                    current={dashboard.current_metrics}
                    series={dashboard.monthly_series}
                    onSelectPeriod={(period) => onChangeReturnPeriod(period)}
                  />
                </Suspense>
              )}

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
                    placeholder="Search supplier, invoice no., GSTIN, or amount…"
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
                      {value: 'ready', label: 'Ready'},
                      {value: 'needs_check', label: 'Needs check'},
                      {value: 'normal_expense', label: 'Normal expense'},
                      {value: 'blocked', label: 'Blocked'},
                    ]}
                    value={billStatusFilter}
                    onChange={(v) => v && setBillStatusFilter(v)}
                  />
                  <Selector
                    label="Month scope"
                    isLabelHidden
                    size="sm"
                    options={[
                      {value: 'selected_month', label: `Only ${monthLabel}`},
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
                          : `No bills for ${monthLabel} yet`
                      }
                      description={
                        hasActiveBillFilters
                          ? 'Try clearing a filter or switching to All months.'
                          : 'Drop PDF bills, photos, Excel/CSV files, or type a bill by hand.'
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
                          <HStack gap={2}>
                            <Button
                              label="Add a bill"
                              variant="secondary"
                              onClick={() => fileRef.current?.click()}
                            />
                            <Button
                              label="Type a bill"
                              variant="ghost"
                              onClick={() => setManualBillOpen(true)}
                            />
                          </HStack>
                        )
                      }
                    />
                  }
                />
              </VStack>

              <VStack gap={2}>
                <Divider />
                <Heading level={3}>Sales</Heading>
                {!monthSales && month.marketplaces.length === 0 && (
                  <Text color="secondary">No sales added for {monthLabel} yet.</Text>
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
                onClearRequestedStep={() => setRequestedFilingStep(null)}
                onJumpToNav={onJumpToNav}
                onDropFiles={onDropFiles}
                onMutated={onMutated}
              />
            </Suspense>
          )}

          {activeTab === 'tds' && (
            <Suspense fallback={<RouteLoader label="Loading TDS tab…" />}>
              <TDSTab profile={inbox.brand_profile} onMutated={onMutated} />
            </Suspense>
          )}

          {activeTab === 'helpers' && (
            <Suspense fallback={<RouteLoader label="Opening section…" />}>
              <HelpersTab
                profile={inbox.brand_profile}
                isSampleMode={workspace.seeded}
                defaultAuditPeriod={activeReturnPeriod}
                openHelper={activeHelper}
                onSelectHelper={onSelectHelper}
                onOpenSetup={onOpenSetup}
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
                <Text>{selectedBill.result.plain_english_summary}</Text>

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

                <HStack gap={2} wrap="wrap">
                  <Button
                    label={isEditingBill ? 'Hide editor' : 'Edit details'}
                    variant="secondary"
                    size="sm"
                    onClick={() => setIsEditingBill((prev) => !prev)}
                  />
                </HStack>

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
                    label="Remove bill"
                    variant="ghost"
                    size="sm"
                    isLoading={isSaving}
                    onClick={() => void deleteSelectedBill()}
                  />
                </HStack>
              </VStack>
            )}
          </Drawer>

          {manualBillOpen && (
            <Suspense fallback={null}>
              <ManualBillDialog
                isOpen={manualBillOpen}
                onClose={() => setManualBillOpen(false)}
                onSaved={onMutated}
              />
            </Suspense>
          )}
        </LayoutContent>
      }
    />
  );
}
