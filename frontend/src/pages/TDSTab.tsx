import {useCallback, useEffect, useState} from 'react';
import {AlertDialog} from '@astryxdesign/core/AlertDialog';
import {Banner} from '@astryxdesign/core/Banner';
import {Button} from '@astryxdesign/core/Button';
import {Collapsible} from '@astryxdesign/core/Collapsible';
import {Divider} from '@astryxdesign/core/Divider';
import {ProgressBar} from '@astryxdesign/core/ProgressBar';
import {HStack, VStack} from '@astryxdesign/core/Stack';
import {StatusDot} from '@astryxdesign/core/StatusDot';
import {Table} from '@astryxdesign/core/Table';
import {Heading, Text} from '@astryxdesign/core/Text';
import {useToast} from '@astryxdesign/core/Toast';
import {CADetailsDisclosure} from '../components/CADetailsDisclosure';
import {RouteLoader} from '../components/RouteLoader';
import {PayCheckDialog} from '../features/tds/PayCheckDialog';
import {deleteTdsEntry, downloadTdsExportCsv, getTdsOverview} from '../lib/api';
import {addMoneyStrings, formatDay, formatInr, formatMonth} from '../lib/constants';
import type {
  BrandProfile,
  Challan281Row,
  TDSOverviewResponse,
  TDSRegisterEntryRecord,
  TDSVendorOverviewRow,
  WorkspaceStateResponse,
} from '../lib/types';

interface TDSTabProps {
  profile: BrandProfile;
  /** A new object after every change of the books, so the figures load again. */
  workspace: WorkspaceStateResponse;
  activeReturnPeriod: string;
  onMutated: () => Promise<void>;
}

type DownloadKind = 'challan-281' | 'form-140' | 'form-144' | 'form-26q';

function warningDotVariant(level: TDSVendorOverviewRow['warning_level']): 'success' | 'warning' | 'error' | 'neutral' {
  if (level === 'crossed') return 'error';
  if (level === 'approaching') return 'warning';
  if (level === 'safe') return 'success';
  return 'neutral';
}

function warningProgressVariant(
  level: TDSVendorOverviewRow['warning_level'],
): 'accent' | 'warning' | 'error' | 'neutral' {
  if (level === 'crossed') return 'error';
  if (level === 'approaching') return 'warning';
  if (level === 'exempt') return 'neutral';
  return 'accent';
}

/** The rate on a payment abroad depends on the tax treaty, so Lemon names no amount. */
function isForeign(row: TDSVendorOverviewRow): boolean {
  return row.threshold_bucket === '195' && Number(row.cumulative_tds_deducted_inr) === 0;
}

/** The tax year runs from April to March. "012027" -> "2026-27", Q4. */
function yearAndQuarter(period: string): {year: string; quarter: string} {
  const month = Number(period.slice(0, 2));
  const calendarYear = Number(period.slice(2));
  const start = month >= 4 ? calendarYear : calendarYear - 1;
  const quarter = month >= 4 ? Math.floor((month - 1) / 3) : 4;
  return {
    year: `${start}-${String((start + 1) % 100).padStart(2, '0')}`,
    quarter: `Q${quarter}`,
  };
}

function countOf(count: number, one: string, many: string): string {
  return `${count} ${count === 1 ? one : many}`;
}

export function TDSTab({profile, workspace, activeReturnPeriod, onMutated}: TDSTabProps) {
  const showToast = useToast();
  const [overview, setOverview] = useState<TDSOverviewResponse | null>(null);
  const [loadError, setLoadError] = useState('');
  const [downloadingKind, setDownloadingKind] = useState('');
  const [isPayCheckOpen, setIsPayCheckOpen] = useState(false);
  const [supplierToCheck, setSupplierToCheck] = useState<TDSVendorOverviewRow | null>(null);
  const [pendingDeleteEntry, setPendingDeleteEntry] = useState<TDSRegisterEntryRecord | null>(null);
  const [isDeleting, setIsDeleting] = useState(false);
  const {year, quarter} = yearAndQuarter(activeReturnPeriod);

  const refreshOverview = useCallback(async () => {
    const res = await getTdsOverview({
      financialYear: year,
      companyId: profile.brand_id || undefined,
    });
    if (!res.ok) {
      setLoadError(res.data.error || res.error || 'Could not load your TDS right now.');
      return;
    }
    setLoadError('');
    setOverview(res.data);
  }, [year, profile.brand_id]);

  useEffect(() => {
    void refreshOverview();
  }, [refreshOverview, workspace]);

  function openPayCheck(supplier: TDSVendorOverviewRow | null) {
    // A copy, so choosing the same supplier again also starts afresh.
    setSupplierToCheck(supplier && {...supplier});
    setIsPayCheckOpen(true);
  }

  async function handleDownload(kind: DownloadKind) {
    setDownloadingKind(kind);
    const outcome = await downloadTdsExportCsv(
      kind,
      year,
      kind === 'challan-281' ? '' : quarter,
      profile.brand_id || undefined,
      kind === 'challan-281' ? activeReturnPeriod : '',
    );
    setDownloadingKind('');
    showToast({
      body: outcome.ok ? `Downloaded ${outcome.filename}` : outcome.error || 'Download failed.',
      type: outcome.ok ? 'info' : 'error',
      uniqueID: `tds-dl-${kind}`,
    });
  }

  async function handleConfirmDeleteEntry() {
    if (!pendingDeleteEntry) return;
    setIsDeleting(true);
    const res = await deleteTdsEntry(
      pendingDeleteEntry.entry_id,
      profile.brand_id || undefined,
    );
    setIsDeleting(false);
    setPendingDeleteEntry(null);
    if (!res.ok) {
      showToast({
        body: res.error || 'Could not remove TDS entry.',
        type: 'error',
        uniqueID: 'tds-del-err',
      });
      return;
    }
    showToast({
      body: 'Removed. The totals are worked out again.',
      type: 'info',
      uniqueID: 'tds-del-ok',
    });
    await onMutated();
  }

  if (!overview) {
    return loadError ? (
      <Banner status="error" collapsible={false} title={loadError} />
    ) : (
      <RouteLoader label="Loading TDS…" />
    );
  }

  const vendorRows = overview.vendor_rows;
  // Bills below their yearly limit owe nothing yet. The totals per supplier already count them.
  const billEntries = (overview.bill_entries ?? []).filter(
    (one) => Number(one.total_tds_payable_inr) > 0,
  );
  const entries = [...billEntries, ...overview.entries];
  const caChecks = overview.ca_checks ?? [];
  const challanRows = overview.challan_281_rows;
  const monthRows = challanRows.filter((row) => row.return_period === activeReturnPeriod);
  const monthTds = addMoneyStrings(monthRows.map((row) => row.total_tds_payable_inr));
  const hasMonthTds = Number(monthTds) > 0;
  const overLimit = vendorRows.filter(
    (row) => !isForeign(row) && row.warning_level === 'crossed',
  ).length;
  const nearLimit = vendorRows.filter(
    (row) => !isForeign(row) && row.warning_level === 'approaching',
  ).length;
  const limitSentence = [
    overLimit > 0 &&
      `${countOf(overLimit, 'supplier is', 'suppliers are')} over the yearly limit, so TDS applies.`,
    nearLimit > 0 && `${countOf(nearLimit, 'supplier is', 'suppliers are')} close to the limit.`,
  ]
    .filter(Boolean)
    .join(' ');

  const vendorColumns = [
    {
      key: 'vendor_name',
      header: 'Supplier',
      renderCell: (row: TDSVendorOverviewRow) => (
        <VStack gap={0.5}>
          <Text weight="medium">{row.vendor_name}</Text>
          <Text type="supporting" color="secondary">
            {row.section_label}
            {row.vendor_pan ? ` · PAN ${row.vendor_pan}` : ' · No PAN'}
          </Text>
        </VStack>
      ),
    },
    {
      key: 'spend',
      header: 'Yearly total',
      align: 'end' as const,
      renderCell: (row: TDSVendorOverviewRow) => (
        <VStack gap={0.5} hAlign="end">
          <Text weight="medium" hasTabularNumbers>
            {formatInr(row.cumulative_taxable_inr)}
          </Text>
          <Text type="supporting" color="secondary">
            {row.entry_count + row.unlogged_bill_count === 1
              ? '1 bill'
              : `${row.entry_count + row.unlogged_bill_count} bills`}
          </Text>
        </VStack>
      ),
    },
    {
      key: 'limit',
      header: 'Left before the limit',
      renderCell: (row: TDSVendorOverviewRow) => (
        <VStack gap={1}>
          <HStack gap={1.5} vAlign="center">
            <StatusDot
              variant={isForeign(row) ? 'neutral' : warningDotVariant(row.warning_level)}
              label={isForeign(row) ? 'Ask your CA' : row.warning_level}
            />
            <Text type="supporting">
              {isForeign(row)
                ? 'Ask your CA'
                : row.warning_level === 'crossed'
                ? 'TDS applies'
                : row.warning_level === 'approaching'
                  ? row.threshold_period === 'unsorted'
                    ? row.threshold_basis_label
                    : `${formatInr(row.headroom_inr)} left`
                  : row.threshold_basis_label}
            </Text>
          </HStack>
          {Number(row.threshold_limit_inr) > 0 && row.warning_level !== 'exempt' && (
            <ProgressBar
              label={`How near ${row.vendor_name} is to the limit`}
              isLabelHidden
              value={Math.min(100, Number(row.utilization_pct) || 0)}
              max={100}
              variant={warningProgressVariant(row.warning_level)}
            />
          )}
        </VStack>
      ),
    },
    {
      key: 'tds',
      header: 'TDS',
      align: 'end' as const,
      renderCell: (row: TDSVendorOverviewRow) => (
        <Text weight="medium" hasTabularNumbers>
          {isForeign(row) ? '—' : formatInr(row.cumulative_tds_deducted_inr)}
        </Text>
      ),
    },
    {
      key: 'action',
      header: '',
      align: 'end' as const,
      renderCell: (row: TDSVendorOverviewRow) => (
        <Button
          label="Check"
          variant="ghost"
          size="sm"
          onClick={() => openPayCheck(row)}
        />
      ),
    },
  ];

  const entryColumns = [
    {
      key: 'vendor',
      header: 'Supplier & bill',
      renderCell: (row: TDSRegisterEntryRecord) => (
        <VStack gap={0.5}>
          <Text weight="medium">{row.vendor_name}</Text>
          <Text type="supporting" color="secondary">
            {`${row.invoice_no || 'No inv'} · ${formatDay(row.invoice_date)}`}
          </Text>
        </VStack>
      ),
    },
    {
      key: 'section',
      header: 'Section & return',
      renderCell: (row: TDSRegisterEntryRecord) => (
        <Text type="supporting">
          {`Sec ${row.section_code} · ${row.applicable_form || `Form ${row.tds_return_form}`}`}
        </Text>
      ),
    },
    {
      key: 'taxable',
      header: 'Bill value',
      align: 'end' as const,
      renderCell: (row: TDSRegisterEntryRecord) => (
        <Text hasTabularNumbers>{formatInr(row.invoice_taxable_inr)}</Text>
      ),
    },
    {
      key: 'tds',
      header: 'TDS payable',
      align: 'end' as const,
      renderCell: (row: TDSRegisterEntryRecord) => (
        <Text weight="medium" hasTabularNumbers>
          {formatInr(row.total_tds_payable_inr)}
        </Text>
      ),
    },
    {
      key: 'remove',
      header: '',
      align: 'end' as const,
      renderCell: (row: TDSRegisterEntryRecord) =>
        row.from_bill_id ? (
          <Text type="supporting" color="secondary">
            From your bill
          </Text>
        ) : (
          <Button
            label="Delete"
            variant="ghost"
            size="sm"
            onClick={() => setPendingDeleteEntry(row)}
          />
        ),
    },
  ];

  const challanColumns = [
    {key: 'month', header: 'Month', renderCell: (r: Challan281Row) => <Text>{r.deduction_month}</Text>},
    {
      key: 'code',
      header: 'Challan code',
      renderCell: (r: Challan281Row) => (
        <Text type="supporting">{`${r.major_head_code} / ${r.nature_of_payment_code} (${r.section_code})`}</Text>
      ),
    },
    {
      key: 'tds',
      header: 'TDS to deposit',
      align: 'end' as const,
      renderCell: (r: Challan281Row) => <Text weight="medium">{formatInr(r.total_tds_payable_inr)}</Text>,
    },
    {
      key: 'due',
      header: 'Deposit by',
      renderCell: (r: Challan281Row) => <Text type="supporting">{formatDay(r.deposit_due_date)}</Text>,
    },
  ];

  return (
    <VStack gap={5} maxWidth={960}>
      {loadError && <Banner status="error" collapsible={false} title={loadError} />}

      <VStack gap={3}>
        <VStack gap={1}>
          <Heading level={2}>TDS to pay this month</Heading>
          <Heading level={3} type="display-2">
            {formatInr(monthTds)}
          </Heading>
          <Text color="secondary">
            {hasMonthTds
              ? `Pay it by ${formatDay(monthRows[0].deposit_due_date)}. Lemon worked it out from your bills: you keep this part back from the supplier and pay it to the government.`
              : 'No bill of this month needs TDS.'}
          </Text>
        </VStack>
        <HStack gap={2} wrap="wrap">
          {hasMonthTds && (
            <Button
              label="Download Challan 281"
              variant="primary"
              isLoading={downloadingKind === 'challan-281'}
              onClick={() => void handleDownload('challan-281')}
            />
          )}
          <Button
            label="Check before you pay a supplier"
            variant="secondary"
            onClick={() => openPayCheck(null)}
          />
        </HStack>
        {hasMonthTds && (
          <Text type="supporting" color="secondary">
            Challan 281 has the figures you type on the income tax website.
          </Text>
        )}
      </VStack>

      <Divider />

      <VStack gap={3}>
        {limitSentence && <Text>{limitSentence}</Text>}
        {overview.sole_prop_exempt && (
          <Text>At your turnover a sole proprietor keeps back no TDS on most bills.</Text>
        )}

        <Collapsible
          defaultIsOpen={false}
          trigger={<Text weight="medium">{`Bills with TDS this year (${entries.length})`}</Text>}>
          {entries.length === 0 ? (
            <Text type="supporting" color="secondary">
              No bill of this year needs TDS.
            </Text>
          ) : (
            <Table data={entries} columns={entryColumns} idKey="entry_id" density="compact" hasHover />
          )}
        </Collapsible>

        <Collapsible
          defaultIsOpen={false}
          trigger={
            <Text weight="medium">{`Yearly total per supplier (${vendorRows.length})`}</Text>
          }>
          {vendorRows.length === 0 ? (
            <Text type="supporting" color="secondary">
              Every bill you add shows up here with its yearly total. Nothing to log by hand.
            </Text>
          ) : (
            <Table
              data={vendorRows}
              columns={vendorColumns}
              idKey={(row) => `${row.vendor_key}-${row.threshold_bucket}`}
              density="compact"
              hasHover
            />
          )}
        </Collapsible>

        {caChecks.length > 0 && (
          <Collapsible
            defaultIsOpen={false}
            trigger={
              <Text weight="medium">
                {`Ask your CA about: ${caChecks.map((one) => one.title.toLowerCase()).join(', ')}`}
              </Text>
            }>
            <VStack gap={2}>
              {caChecks.map((one) => (
                <Text key={one.kind} type="supporting" color="secondary">
                  {`${one.vendor_names.join(', ')} (${formatInr(one.billed_inr)}). ${one.detail}`}
                </Text>
              ))}
            </VStack>
          </Collapsible>
        )}

        <Collapsible
          defaultIsOpen={false}
          trigger={<Text weight="medium">Forms your CA files every three months</Text>}>
          <VStack gap={2} paddingBlockStart={2}>
            <Text type="supporting" color="secondary">
              {`For ${quarter} of ${year}, the three months around the month you chose.`}
            </Text>
            <HStack gap={2} wrap="wrap">
              <Button
                label="Download Form 140"
                variant="secondary"
                size="sm"
                isLoading={downloadingKind === 'form-140'}
                onClick={() => void handleDownload('form-140')}
              />
              <Button
                label="Download Form 144"
                variant="secondary"
                size="sm"
                isLoading={downloadingKind === 'form-144'}
                onClick={() => void handleDownload('form-144')}
              />
              <Button
                label="Download Form 26Q"
                variant="secondary"
                size="sm"
                isLoading={downloadingKind === 'form-26q'}
                onClick={() => void handleDownload('form-26q')}
              />
            </HStack>
          </VStack>
        </Collapsible>

        {challanRows.length > 0 && (
          <Collapsible
            defaultIsOpen={false}
            trigger={<Text weight="medium">TDS of every month this year</Text>}>
            <Table
              data={challanRows}
              columns={challanColumns}
              idKey={(row) =>
                `${formatMonth(row.return_period)}-${row.major_head_code}-${row.nature_of_payment_code}`
              }
              density="compact"
              hasHover
            />
          </Collapsible>
        )}

        <CADetailsDisclosure
          details={`Income-tax Act 1961 & 2025 (Sec 393 w.e.f. 1 Apr 2026): Form 26Q / Form 140 (resident), Form 27Q / Form 144 (Sec 195 foreign), Challan 281 deposit by 7th (30 Apr for March), CBDT Circular 23/2017 (TDS on pre-GST amount). ${overview.sole_prop_exempt ? 'Sole proprietor with prior turnover up to ₹1 Cr: 194C/194H/194J/194I do not apply; still check Sec 194-IB for rent above ₹50,000 a month and Sec 195 for foreign suppliers.' : ''}`}
        />
      </VStack>

      <PayCheckDialog
        profile={profile}
        isOpen={isPayCheckOpen}
        supplier={supplierToCheck}
        onClose={() => setIsPayCheckOpen(false)}
        onMutated={onMutated}
      />

      <AlertDialog
        isOpen={pendingDeleteEntry !== null}
        onOpenChange={(open) => {
          if (!open && !isDeleting) {
            setPendingDeleteEntry(null);
          }
        }}
        title="Delete this TDS entry?"
        description={
          pendingDeleteEntry
            ? `Remove ${pendingDeleteEntry.vendor_name} (${pendingDeleteEntry.invoice_no || 'No inv'}, ${formatInr(pendingDeleteEntry.total_tds_payable_inr)} TDS) and work out the yearly totals again?`
            : ''
        }
        actionLabel="Delete entry"
        cancelLabel="Cancel"
        isActionLoading={isDeleting}
        onAction={() => void handleConfirmDeleteEntry()}
      />
    </VStack>
  );
}
