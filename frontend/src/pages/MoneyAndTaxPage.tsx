import {Suspense, lazy, useEffect, useRef, useState} from 'react';
import {Banner} from '@astryxdesign/core/Banner';
import {Button} from '@astryxdesign/core/Button';
import {Card} from '@astryxdesign/core/Card';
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
import {CADetailsDisclosure} from '../components/CADetailsDisclosure';
import {RouteLoader} from '../components/RouteLoader';
import {apiDelete, apiPost, loadMonthOverview} from '../lib/api';
import {addMoneyStrings, formatDay, formatInr, formatMonth, monthOptions} from '../lib/constants';
import {channelLabel} from '../lib/marketplaces';
import type {
  FounderInboxResponse,
  HelperId,
  MoneyTab,
  MonthOverview,
  NavDestination,
  SetupSection,
  StoredPurchaseBill,
  WorkspaceStateResponse,
} from '../lib/types';

const MonthlyFilingTab = lazy(() =>
  import('./MonthlyFilingTab').then((m) => ({default: m.MonthlyFilingTab})),
);
const HelpersTab = lazy(() =>
  import('./HelpersTab').then((m) => ({default: m.HelpersTab})),
);
const BillDocumentViewer = lazy(() =>
  import('../components/BillDocumentViewer').then((m) => ({default: m.BillDocumentViewer})),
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
  const [billInvoiceDraft, setBillInvoiceDraft] = useState('');
  const [isSaving, setIsSaving] = useState(false);
  const [loadedMonth, setLoadedMonth] = useState<MonthOverview | null>(null);
  const [monthError, setMonthError] = useState('');
  const fileRef = useRef<HTMLInputElement | null>(null);

  // `workspace` is a new object after every change, so the month is read again then too.
  useEffect(() => {
    let cancelled = false;
    void (async () => {
      const res = await loadMonthOverview(activeReturnPeriod);
      if (cancelled) {
        return;
      }
      setLoadedMonth(res.month);
      setMonthError(res.error);
    })();
    return () => {
      cancelled = true;
    };
  }, [activeReturnPeriod, workspace]);

  const month = loadedMonth?.period === activeReturnPeriod ? loadedMonth : null;
  const monthLabel = formatMonth(activeReturnPeriod);
  const monthSales = month?.workspace.latest_sales_recon ?? null;
  type BillTableRow = {bill_id: string; bill: StoredPurchaseBill};
  const billRows: BillTableRow[] = month
    ? [...month.workspace.pending_bills, ...month.workspace.verified_bills].map((bill) => ({
        bill_id: bill.bill_id,
        bill,
      }))
    : [];

  function openBillDetail(bill: StoredPurchaseBill) {
    setSelectedBill(bill);
    setBillInvoiceDraft(bill.draft.invoice_no || '');
  }

  async function approveSelectedBill() {
    if (!selectedBill) {
      return;
    }
    setIsSaving(true);
    const body: Record<string, unknown> = {founder_approved: true};
    if (billInvoiceDraft.trim()) {
      body.invoice_no = billInvoiceDraft.trim();
    }
    const res = await apiPost<{
      status?: string;
      bill?: {plain_english_summary?: string};
      error?: string;
    }>(`/api/v1/workspace/bills/${encodeURIComponent(selectedBill.bill_id)}/approve`, body);
    setIsSaving(false);
    if (res.status === 200) {
      showToast({body: 'Bill saved to verified books.', type: 'info', uniqueID: 'bill-saved'});
      setSelectedBill(null);
      await onMutated();
    } else {
      showToast({
        body: res.data.bill?.plain_english_summary || res.error || 'Could not approve bill yet.',
        type: 'error',
        uniqueID: 'bill-err',
      });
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
                  label="Add bill or CSV"
                  variant="primary"
                  size="sm"
                  icon={<Icon icon="upload" size="sm" />}
                  onClick={() => fileRef.current?.click()}
                />
                <input
                  ref={fileRef}
                  type="file"
                  accept=".pdf,.png,.jpg,.jpeg,.webp,.txt,.csv,.tsv,.json"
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

              <VStack gap={3}>
                <HStack hAlign="between" vAlign="center">
                  <Heading level={3}>Purchase bills ({billRows.length})</Heading>
                  {month.inbox.snapshot.pending_count > 0 && (
                    <Button
                      label="Open To-Do"
                      variant="ghost"
                      size="sm"
                      onClick={() => onJumpToNav('todo')}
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
                      title={`No bills for ${monthLabel} yet`}
                      description="Drop a PDF bill, photo, or GST portal file to see it here."
                      icon={<Icon icon={DocumentTextIcon} size="lg" />}
                      isCompact
                      actions={
                        <Button
                          label="Add a bill"
                          variant="secondary"
                          onClick={() => fileRef.current?.click()}
                        />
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
                onJumpToNav={onJumpToNav}
                onDropFiles={onDropFiles}
                onMutated={onMutated}
              />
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
                    {selectedBill.result.invoice_date || '—'}
                  </MetadataListItem>
                </MetadataList>

                {selectedBill.result.safe_end_state !== 'auto_verified' && (
                  <VStack gap={3}>
                    <TextInput
                      label="Confirm invoice number"
                      value={billInvoiceDraft}
                      onChange={setBillInvoiceDraft}
                    />
                    <Button
                      label="Approve & Save"
                      variant="primary"
                      isLoading={isSaving}
                      onClick={() => void approveSelectedBill()}
                    />
                  </VStack>
                )}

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
        </LayoutContent>
      }
    />
  );
}
