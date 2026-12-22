import {Suspense, lazy, useRef, useState} from 'react';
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
import {Section} from '@astryxdesign/core/Section';
import {StatusDot} from '@astryxdesign/core/StatusDot';
import {Tab, TabList} from '@astryxdesign/core/TabList';
import {Table} from '@astryxdesign/core/Table';
import {Heading, Text} from '@astryxdesign/core/Text';
import {TextInput} from '@astryxdesign/core/TextInput';
import {useToast} from '@astryxdesign/core/Toast';
import {DocumentTextIcon} from '@heroicons/react/24/outline';
import {CADetailsDisclosure} from '../components/CADetailsDisclosure';
import {RouteLoader} from '../components/RouteLoader';
import {apiDelete, apiPost} from '../lib/api';
import {addMoneyStrings, formatInr} from '../lib/constants';
import type {
  FounderInboxResponse,
  HelperId,
  MoneyTab,
  NavDestination,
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
}: MoneyAndTaxPageProps) {
  const showToast = useToast();
  const [selectedBill, setSelectedBill] = useState<StoredPurchaseBill | null>(null);
  const [billInvoiceDraft, setBillInvoiceDraft] = useState('');
  const [isSaving, setIsSaving] = useState(false);
  const fileRef = useRef<HTMLInputElement | null>(null);

  const billRows = [...workspace.pending_bills, ...workspace.verified_bills].map((bill) => ({
    bill_id: bill.bill_id,
    bill,
  }));
  type BillTableRow = {bill_id: string; bill: StoredPurchaseBill};
  const trialDrTotal = addMoneyStrings(workspace.trial_balance.map((p) => p.dr));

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
          {row.bill.result.invoice_date || '—'}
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
            label={row.bill.result.safe_end_state}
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
              <HStack gap={2}>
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
                  accept=".pdf,.png,.jpg,.jpeg,.webp,.txt,.csv,.json"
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
          {activeTab === 'this_month' && (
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
                      Money settled to bank
                    </Text>
                    <Heading level={2} type="display-3">
                      {formatInr(inbox.snapshot.money_in_inr)}
                    </Heading>
                  </VStack>
                </Card>

                <Card variant="muted" padding={4} height="100%" minHeight={104}>
                  <VStack gap={1}>
                    <Text type="supporting" color="secondary">
                      Safe tax credit
                    </Text>
                    <Heading level={2} type="display-3">
                      {formatInr(inbox.snapshot.bills_credit_safe_inr)}
                    </Heading>
                  </VStack>
                </Card>

                <Card variant="muted" padding={4} height="100%" minHeight={104}>
                  <VStack gap={1}>
                    <Text type="supporting" color="secondary">
                      Needs attention
                    </Text>
                    <Heading level={2} type="display-3">
                      {formatInr(inbox.snapshot.money_at_risk_inr)}
                    </Heading>
                  </VStack>
                </Card>
              </Grid>

              <VStack gap={3}>
                <HStack hAlign="between" vAlign="center">
                  <Heading level={3}>Purchase bills ({billRows.length})</Heading>
                  {inbox.snapshot.pending_count > 0 && (
                    <Button
                      label={`Review ${inbox.snapshot.pending_count} in To-Do`}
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
                      title="No bills saved yet"
                      description="Drop a PDF bill, photo, or GST portal file to see it here."
                      icon={<Icon icon={DocumentTextIcon} size="lg" />}
                      isCompact
                      actions={
                        <Button
                          label="Add your first bill"
                          variant="secondary"
                          onClick={() => fileRef.current?.click()}
                        />
                      }
                    />
                  }
                />
              </VStack>

              {workspace.latest_sales_recon && (
                <Section dividers={['top']} padding={0} paddingBlockStart={4}>
                  <VStack gap={2}>
                    <Heading level={3}>Sales &amp; courier summary</Heading>
                    <Text color="secondary">
                      Net sales after returns: {formatInr(workspace.latest_sales_recon.net_gst_sales_total)}{' '}
                      · Pending cash on delivery:{' '}
                      {formatInr(workspace.latest_sales_recon.cod_pending_total)}
                    </Text>
                  </VStack>
                </Section>
              )}

              <CADetailsDisclosure
                details={
                  workspace.books_balanced
                    ? `Double-entry ledger balanced (${formatInr(trialDrTotal)} Dr == Cr) across ${workspace.auto_verified_bills_count} booked bill(s).`
                    : 'Ledger balance pending review.'
                }
              />
            </VStack>
          )}

          {activeTab === 'filing' && (
            <Suspense fallback={<RouteLoader label="Opening section…" />}>
              <MonthlyFilingTab
                profile={inbox.brand_profile}
                workspace={workspace}
                inbox={inbox}
                activeReturnPeriod={activeReturnPeriod}
                onChangeReturnPeriod={onChangeReturnPeriod}
                onJumpToNav={onJumpToNav}
                onDropFiles={onDropFiles}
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
