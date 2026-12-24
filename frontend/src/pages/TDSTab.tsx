import {useEffect, useState} from 'react';
import {AlertDialog} from '@astryxdesign/core/AlertDialog';
import {Banner} from '@astryxdesign/core/Banner';
import {Button} from '@astryxdesign/core/Button';
import {Card} from '@astryxdesign/core/Card';
import {Collapsible} from '@astryxdesign/core/Collapsible';
import {DateInput} from '@astryxdesign/core/DateInput';
import {Divider} from '@astryxdesign/core/Divider';
import {EmptyState} from '@astryxdesign/core/EmptyState';
import {Grid} from '@astryxdesign/core/Grid';
import {List, ListItem} from '@astryxdesign/core/List';
import {MetadataList, MetadataListItem} from '@astryxdesign/core/MetadataList';
import {ProgressBar} from '@astryxdesign/core/ProgressBar';
import {Selector} from '@astryxdesign/core/Selector';
import {HStack, VStack} from '@astryxdesign/core/Stack';
import {StatusDot} from '@astryxdesign/core/StatusDot';
import {Switch} from '@astryxdesign/core/Switch';
import {Table} from '@astryxdesign/core/Table';
import {Heading, Text} from '@astryxdesign/core/Text';
import {TextInput} from '@astryxdesign/core/TextInput';
import {useToast} from '@astryxdesign/core/Toast';
import type {ISODateString} from '@astryxdesign/core/utils';
import {CADetailsDisclosure} from '../components/CADetailsDisclosure';
import {RouteLoader} from '../components/RouteLoader';
import {
  deleteTdsEntry,
  downloadTdsExportCsv,
  getTdsOverview,
  prePayTdsCheck,
  recordTdsEntry,
} from '../lib/api';
import {formatDay, formatInr, getTodayIsoDate} from '../lib/constants';
import type {
  BrandProfile,
  Challan281Row,
  TDSOverviewResponse,
  TDSPendBillCandidate,
  TDSPrePayWarningResponse,
  TDSRegisterEntryRecord,
  TDSVendorOverviewRow,
  TdsSectionCode,
} from '../lib/types';

interface TDSTabProps {
  profile: BrandProfile;
  onMutated: () => Promise<void>;
}

const TDS_SECTION_OPTIONS: Array<{value: TdsSectionCode; label: string; description: string}> = [
  {value: '194C', label: 'Contractor, courier or Meta ads', description: 'Section 194C'},
  {value: '194J_PROF', label: 'CA, lawyer or other professional', description: 'Section 194J'},
  {value: '194J_TECH', label: 'Technical or design work', description: 'Section 194J, 2%'},
  {value: '194I_LAND', label: 'Office or warehouse rent', description: 'Section 194I'},
  {value: '194I_PLANT', label: 'Machine or equipment rent', description: 'Section 194I'},
  {value: '194H', label: 'Commission or brokerage', description: 'Section 194H'},
  {value: '194O', label: 'Marketplace fees', description: 'Section 194O'},
  {value: '194Q', label: 'Goods above ₹50 lakh a year', description: 'Section 194Q'},
  {value: '195', label: 'Supplier outside India', description: 'Section 195'},
];

const QUARTER_OPTIONS = [
  {value: '', label: 'All quarters'},
  {value: 'Q1', label: 'Q1 (Apr–Jun)'},
  {value: 'Q2', label: 'Q2 (Jul–Sep)'},
  {value: 'Q3', label: 'Q3 (Oct–Dec)'},
  {value: 'Q4', label: 'Q4 (Jan–Mar)'},
];

function bucketDefaultSection(bucket: string): TdsSectionCode {
  if (bucket === '194I') return '194I_LAND';
  if (bucket === '194J_TECH') return '194J_TECH';
  if (bucket === '194J_PROF') return '194J_PROF';
  if (bucket === '194J_DIRECTOR') return '194J_DIRECTOR';
  if (bucket === '194H') return '194H';
  if (bucket === '194O') return '194O';
  if (bucket === '194Q') return '194Q';
  if (bucket === '195') return '195';
  return '194C';
}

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

type DeducteeType = 'company' | 'individual_huf' | 'firm_llp';

/** The fourth letter of a PAN says who holds it: P person, H family, F firm. */
function deducteeFromPan(pan: string): DeducteeType | null {
  const clean = pan.trim().toUpperCase();
  if (!/^[A-Z]{5}[0-9]{4}[A-Z]$/.test(clean)) return null;
  if (clean[3] === 'P' || clean[3] === 'H') return 'individual_huf';
  if (clean[3] === 'F') return 'firm_llp';
  return 'company';
}

export function TDSTab({profile, onMutated}: TDSTabProps) {
  const showToast = useToast();
  const [financialYear, setFinancialYear] = useState('');
  const [quarter, setQuarter] = useState('');
  const [overview, setOverview] = useState<TDSOverviewResponse | null>(null);
  const [isLoading, setIsLoading] = useState(true);
  const [loadError, setLoadError] = useState('');

  // Before-you-pay checker state
  const [vendorName, setVendorName] = useState('');
  const [vendorPan, setVendorPan] = useState('');
  const [panAvailable, setPanAvailable] = useState(true);
  const [section, setSection] = useState<TdsSectionCode>('194C');
  const [deducteeType, setDeducteeType] = useState<DeducteeType>('company');
  const [vendorGstin, setVendorGstin] = useState('');
  const [showAllCandidates, setShowAllCandidates] = useState(false);
  const [invoiceDate, setInvoiceDate] = useState(getTodayIsoDate());
  const [taxableAmount, setTaxableAmount] = useState('');
  const [invoiceNo, setInvoiceNo] = useState('');
  const [treatyRatePct, setTreatyRatePct] = useState('');
  const [isChecking, setIsChecking] = useState(false);
  const [isRecording, setIsRecording] = useState(false);
  const [prePayResult, setPrePayResult] = useState<TDSPrePayWarningResponse | null>(null);
  const [checkError, setCheckError] = useState('');
  const [downloadingKind, setDownloadingKind] = useState('');
  const [pendingDeleteEntry, setPendingDeleteEntry] = useState<TDSRegisterEntryRecord | null>(null);
  const [isDeleting, setIsDeleting] = useState(false);

  async function refreshOverview(fyOverride?: string, qOverride?: string) {
    setIsLoading(true);
    const res = await getTdsOverview({
      financialYear: fyOverride ?? financialYear,
      quarter: qOverride ?? quarter,
      companyId: profile.brand_id || undefined,
    });
    setIsLoading(false);
    if (!res.ok) {
      setLoadError(res.data.error || res.error || 'Could not load TDS summary right now.');
      return;
    }
    setLoadError('');
    setOverview(res.data);
    if (!financialYear && res.data.financial_year) {
      setFinancialYear(res.data.financial_year);
    }
  }

  useEffect(() => {
    setFinancialYear('');
    setPrePayResult(null);
    void refreshOverview('', quarter);
  }, [profile.brand_id]);

  function parseTreatyRateFraction(sec: TdsSectionCode, rawPct: string): {
    value?: string;
    error?: string;
  } {
    if (sec !== '195') return {};
    const trimmed = rawPct.trim().replace(/%$/, '');
    if (!trimmed) return {};
    const num = Number(trimmed);
    if (!Number.isFinite(num) || num < 0 || num > 40) {
      return {error: 'Enter a valid DTAA treaty rate between 0 and 40% (e.g. 10).'};
    }
    return {value: (num / 100).toFixed(4)};
  }

  async function runPrePayCheck(custom?: {
    vendorName?: string;
    vendorPan?: string;
    panAvailable?: boolean;
    section?: TdsSectionCode;
    invoiceDate?: string;
    amount?: string;
    invoiceNo?: string;
    treatyRatePct?: string;
    vendorGstin?: string;
    deducteeType?: DeducteeType;
  }) {
    const vName = (custom?.vendorName ?? vendorName).trim();
    const amt = (custom?.amount ?? taxableAmount).trim().replace(/,/g, '');
    const sec = custom?.section ?? section;
    const invDt = (custom?.invoiceDate ?? invoiceDate).trim() || getTodayIsoDate();
    const pan = sec === '195' ? '' : (custom?.vendorPan ?? vendorPan).trim().toUpperCase();
    const hasPan = sec === '195' ? false : (custom?.panAvailable ?? panAvailable);
    const treatyParsed = parseTreatyRateFraction(sec, custom?.treatyRatePct ?? treatyRatePct);

    if (!vName) {
      setCheckError('Enter a vendor name first.');
      return;
    }
    if (!amt || !Number.isFinite(Number(amt)) || Number(amt) <= 0) {
      setCheckError('Enter a positive pre-GST bill amount (e.g. 25000).');
      return;
    }
    if (treatyParsed.error) {
      setCheckError(treatyParsed.error);
      return;
    }
    setIsChecking(true);
    setCheckError('');
    const res = await prePayTdsCheck({
      company_id: profile.brand_id || undefined,
      vendor_name: vName,
      vendor_pan: pan,
      vendor_pan_available: hasPan,
      section: sec,
      deductee_type:
        sec === '195' ? 'foreign_non_resident' : (custom?.deducteeType ?? deducteeType),
      vendor_gstin: custom?.vendorGstin ?? vendorGstin,
      invoice_no: (custom?.invoiceNo ?? invoiceNo).trim(),
      invoice_date: invDt,
      invoice_taxable_inr: amt,
      ...(treatyParsed.value ? {sec_195_treaty_rate: treatyParsed.value} : {}),
    });
    setIsChecking(false);
    if (!res.ok) {
      setCheckError(res.data.error || res.error || 'Could not calculate TDS for this payment.');
      return;
    }
    setPrePayResult(res.data);
  }

  async function handleRecordEntry() {
    if (!vendorName.trim() || !taxableAmount.trim()) return;
    const treatyParsed = parseTreatyRateFraction(section, treatyRatePct);
    if (treatyParsed.error) {
      setCheckError(treatyParsed.error);
      return;
    }
    setIsRecording(true);
    setCheckError('');
    const res = await recordTdsEntry({
      company_id: profile.brand_id || undefined,
      vendor_name: vendorName.trim(),
      vendor_pan: section === '195' ? '' : vendorPan.trim().toUpperCase(),
      vendor_pan_available: section === '195' ? false : panAvailable,
      vendor_gstin: vendorGstin,
      include_saved_bills: (prePayResult?.saved_bill_count ?? 0) > 0,
      section,
      deductee_type: section === '195' ? 'foreign_non_resident' : deducteeType,
      invoice_date: invoiceDate || getTodayIsoDate(),
      invoice_taxable_inr: taxableAmount.trim().replace(/,/g, ''),
      invoice_no: invoiceNo.trim(),
      ...(treatyParsed.value ? {sec_195_treaty_rate: treatyParsed.value} : {}),
    });
    setIsRecording(false);
    const savedViaReview =
      res.status === 422 &&
      res.safeEndState === 'needs_review' &&
      Boolean(res.data?.tds_section);
    if (!res.ok && !savedViaReview) {
      setCheckError(
        res.data?.error ||
          res.data?.plain_english_summary ||
          res.error ||
          'Could not save entry to TDS register.',
      );
      return;
    }
    showToast({
      body: savedViaReview
        ? `Recorded ${vendorName.trim()} in the TDS register. Check the vendor's PAN or tax treaty details.`
        : `Recorded ${vendorName.trim()} in the TDS register.`,
      type: 'info',
      uniqueID: `tds-rec-${Date.now()}`,
    });
    setInvoiceNo('');
    setVendorGstin('');
    setPrePayResult(null);
    await refreshOverview(financialYear, quarter);
    await onMutated();
  }

  async function handleDownload(kind: 'challan-281' | 'form-140' | 'form-144' | 'form-26q') {
    setDownloadingKind(kind);
    const activeFy = financialYear || overview?.financial_year || '';
    const outcome = await downloadTdsExportCsv(
      kind,
      activeFy,
      quarter,
      profile.brand_id || undefined,
    );
    setDownloadingKind('');
    showToast({
      body: outcome.ok
        ? `Downloaded ${outcome.filename}`
        : outcome.error || 'Download failed.',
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
      body: 'Removed TDS entry and updated vendor totals.',
      type: 'info',
      uniqueID: 'tds-del-ok',
    });
    await refreshOverview(financialYear, quarter);
    await onMutated();
  }

  function prefillVendorCheck(row: TDSVendorOverviewRow) {
    const nextSec = bucketDefaultSection(row.threshold_bucket);
    const suggestedAmt =
      row.warning_level === 'approaching' && Number(row.headroom_inr) > 0
        ? String(Math.ceil(Number(row.headroom_inr) + 1000))
        : '25000';
    const nextDeductee = deducteeFromPan(row.vendor_pan) ?? 'company';
    const today = getTodayIsoDate();
    setVendorName(row.vendor_name);
    setVendorPan(row.vendor_pan);
    setVendorGstin('');
    setPanAvailable(!row.pan_missing);
    setDeducteeType(nextDeductee);
    setSection(nextSec);
    setInvoiceDate(today);
    setInvoiceNo('');
    setTaxableAmount(suggestedAmt);
    void runPrePayCheck({
      vendorName: row.vendor_name,
      vendorPan: row.vendor_pan,
      vendorGstin: '',
      panAvailable: !row.pan_missing,
      deducteeType: nextDeductee,
      section: nextSec,
      invoiceDate: today,
      invoiceNo: '',
      amount: suggestedAmt,
    });
  }

  function prefillCandidateBill(c: TDSPendBillCandidate) {
    const amt = c.taxable_value;
    const invDate = c.invoice_date || getTodayIsoDate();
    const nextDeductee = deducteeFromPan(c.vendor_pan) ?? 'company';
    setVendorName(c.vendor_name);
    setVendorPan(c.vendor_pan);
    setVendorGstin(c.vendor_gstin || '');
    setDeducteeType(nextDeductee);
    setPanAvailable(Boolean(c.vendor_pan));
    setSection(c.suggested_section);
    setInvoiceDate(invDate);
    setTaxableAmount(amt);
    setInvoiceNo(c.invoice_no);
    void runPrePayCheck({
      vendorName: c.vendor_name,
      vendorPan: c.vendor_pan,
      vendorGstin: c.vendor_gstin || '',
      panAvailable: Boolean(c.vendor_pan),
      deducteeType: nextDeductee,
      section: c.suggested_section,
      invoiceDate: invDate,
      invoiceNo: c.invoice_no,
      amount: amt,
    });
  }

  if (isLoading && !overview) {
    return <RouteLoader label="Loading TDS summary…" />;
  }

  const vendorRows = overview?.vendor_rows ?? [];
  const entries = overview?.entries ?? [];
  const challanRows = overview?.challan_281_rows ?? [];
  const candidates = overview?.candidate_bills ?? [];
  const fyOptions = (overview?.available_fys?.length ? overview.available_fys : [financialYear || '2026-27']).map(
    (fy) => ({value: fy, label: `FY ${fy}`}),
  );

  const vendorColumns = [
    {
      key: 'vendor_name',
      header: 'Vendor',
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
            {[
              row.entry_count + row.unlogged_bill_count === 1
                ? '1 bill'
                : `${row.entry_count + row.unlogged_bill_count} bills`,
              row.unlogged_bill_count > 0 && row.warning_level !== 'exempt'
                ? `${row.unlogged_bill_count} not in TDS register`
                : '',
            ]
              .filter(Boolean)
              .join(' · ')}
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
            <StatusDot variant={warningDotVariant(row.warning_level)} label={row.warning_level} />
            <Text type="supporting">
              {row.warning_level === 'crossed'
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
              label={`Limit meter for ${row.vendor_name}`}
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
      header: 'TDS deducted',
      align: 'end' as const,
      renderCell: (row: TDSVendorOverviewRow) => (
        <Text weight="medium" hasTabularNumbers>
          {formatInr(row.cumulative_tds_deducted_inr)}
        </Text>
      ),
    },
    {
      key: 'action',
      header: 'Check payment',
      align: 'end' as const,
      renderCell: (row: TDSVendorOverviewRow) => (
        <Button
          label="Check pay"
          variant="secondary"
          size="sm"
          onClick={() => prefillVendorCheck(row)}
        />
      ),
    },
  ];

  const entryColumns = [
    {
      key: 'vendor',
      header: 'Vendor & invoice',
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
      header: 'Action',
      align: 'end' as const,
      renderCell: (row: TDSRegisterEntryRecord) => (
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

  // A full PAN already says what kind of supplier this is.
  const panOwner = deducteeFromPan(vendorPan);
  const alertVendors = vendorRows.filter(
    (v) => v.warning_level === 'approaching' || v.warning_level === 'crossed',
  );

  return (
    <VStack gap={5} maxWidth={960}>
      {loadError && <Banner status="error" collapsible={false} title={loadError} />}

      <HStack hAlign="between" vAlign="center" wrap="wrap" gap={3}>
        <VStack gap={0.5}>
          <Heading level={2}>TDS on supplier payments</Heading>
          <Text color="secondary">
            Some suppliers must be paid a little less. You pay that part to the government for them.
          </Text>
        </VStack>
        <HStack gap={2} wrap="wrap">
          <Selector
            label="Financial Year"
            size="sm"
            options={fyOptions}
            value={financialYear || overview?.financial_year || '2026-27'}
            onChange={(v) => {
              const next = v || '';
              setFinancialYear(next);
              void refreshOverview(next, quarter);
            }}
          />
          <Selector
            label="Quarter"
            size="sm"
            options={QUARTER_OPTIONS}
            value={quarter}
            onChange={(v) => {
              const next = v ?? '';
              setQuarter(next);
              void refreshOverview(financialYear, next);
            }}
          />
        </HStack>
      </HStack>

      {overview?.sole_prop_exempt && (
        <Banner
          status="info"
          collapsible={false}
          title="Sole Proprietorship (prior turnover ≤ ₹1 Cr)"
          description="Regular domestic 194C/194H/194J/194I TDS is exempt at your saved turnover (still check Sec 194-IB if monthly rent exceeds ₹50,000, or Sec 195 for foreign vendors)."
        />
      )}

      {alertVendors.length > 0 && (
        <Banner
          status="warning"
          collapsible={false}
          title={`${alertVendors.length} vendor${alertVendors.length === 1 ? '' : 's'} near or above the legal TDS threshold`}
          description={alertVendors
            .slice(0, 3)
            .map((v) => `${v.vendor_name}: ${v.warning_message}`)
            .join(' · ')}
        />
      )}

      {/* 3 clean summary cards */}
      <Grid
        columns={{minWidth: 180, max: 3, repeat: 'fit'}}
        gap={3}
        width="100%"
        align="stretch"
        justify="stretch">
        <Card variant="muted" padding={4} height="100%">
          <VStack gap={1}>
            <Text type="supporting" color="secondary">
              Vendors tracked ({overview?.financial_year || 'FY'})
            </Text>
            <Heading level={3} type="display-3">
              {String(vendorRows.length)}
            </Heading>
            <Text type="supporting" color="secondary">
              {`${overview?.vendors_approaching_count ?? 0} approaching · ${overview?.vendors_crossed_count ?? 0} crossed`}
            </Text>
          </VStack>
        </Card>
        <Card variant="muted" padding={4} height="100%">
          <VStack gap={1}>
            <Text type="supporting" color="secondary">
              Spend in the TDS register
            </Text>
            <Heading level={3} type="display-3">
              {formatInr(overview?.total_taxable_inr || '0.00')}
            </Heading>
          </VStack>
        </Card>
        <Card variant="muted" padding={4} height="100%">
          <VStack gap={1}>
            <Text type="supporting" color="secondary">
              Total TDS to deposit
            </Text>
            <Heading level={3} type="display-3">
              {formatInr(overview?.total_tds_payable_inr || '0.00')}
            </Heading>
          </VStack>
        </Card>
      </Grid>

      <VStack gap={2}>
        <HStack>
          <Button
            label="Download Challan 281"
            variant="secondary"
            isLoading={downloadingKind === 'challan-281'}
            onClick={() => void handleDownload('challan-281')}
          />
        </HStack>
        <Text type="supporting" color="secondary">
          The figures you need to pay the TDS of each month on the income tax website.
        </Text>
        <Collapsible
          defaultIsOpen={false}
          trigger={<Text weight="medium">Forms your CA files every three months</Text>}>
          <HStack gap={2} wrap="wrap" paddingBlockStart={2}>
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
        </Collapsible>
      </VStack>

      {/* Pre-payment threshold warning checker */}
      <Card variant="default" padding={4}>
        <VStack gap={3}>
          <VStack gap={0.5}>
            <Heading level={4}>Check before paying a vendor</Heading>
            <Text type="supporting" color="secondary">
              Enter the next invoice amount before transferring money — Lemon checks your saved
              yearly spend with that vendor and warns you before they cross the legal limit.
            </Text>
          </VStack>

          <HStack gap={2} vAlign="end" wrap="wrap">
            <TextInput
              label="Vendor name"
              placeholder="e.g. Meta India, Apex Packaging, Landlord"
              value={vendorName}
              onChange={(v) => {
                setVendorName(v);
                setVendorGstin('');
                setPrePayResult(null);
              }}
              width={230}
            />
            <TextInput
              label="Pre-GST amount (₹)"
              placeholder="e.g. 25000"
              value={taxableAmount}
              onChange={(v) => {
                setTaxableAmount(v);
                setPrePayResult(null);
              }}
              width={160}
            />
            <Selector
              label="Payment category"
              options={TDS_SECTION_OPTIONS}
              value={section}
              onChange={(v) => {
                if (v) {
                  setSection(v as TdsSectionCode);
                  setPrePayResult(null);
                }
              }}
              width={280}
            />
            <DateInput
              label="Invoice date"
              value={(invoiceDate || undefined) as ISODateString | undefined}
              onChange={(val) => {
                setInvoiceDate(val || getTodayIsoDate());
                setPrePayResult(null);
              }}
            />
          </HStack>

          <HStack gap={3} vAlign="end" wrap="wrap">
            {section === '195' ? (
              <TextInput
                label="DTAA treaty rate % (optional)"
                placeholder="e.g. 10 (leave blank for CA review)"
                value={treatyRatePct}
                onChange={(v) => {
                  setTreatyRatePct(v);
                  setPrePayResult(null);
                }}
                width={260}
              />
            ) : (
              <>
                <TextInput
                  label="Vendor PAN (optional)"
                  placeholder="AABCM1234A"
                  value={vendorPan}
                  onChange={(v) => {
                    setVendorPan(v.toUpperCase());
                    const known = deducteeFromPan(v);
                    if (known) {
                      setDeducteeType(known);
                      setPanAvailable(true);
                    }
                    setPrePayResult(null);
                  }}
                  width={170}
                />
                {!panOwner && (
                  <>
                    <Selector
                      label="Vendor type"
                      options={[
                        {value: 'company', label: 'Company (2%)'},
                        {value: 'individual_huf', label: 'Individual / HUF (1%)'},
                        {value: 'firm_llp', label: 'Partnership / LLP'},
                      ]}
                      value={deducteeType}
                      onChange={(v) => {
                        if (v) {
                          setDeducteeType(v as DeducteeType);
                          setPrePayResult(null);
                        }
                      }}
                      width={190}
                    />
                    <Switch
                      label="Vendor PAN on file"
                      value={panAvailable}
                      onChange={(v) => {
                        setPanAvailable(v);
                        setPrePayResult(null);
                      }}
                    />
                  </>
                )}
              </>
            )}
            <Button
              label="Check before paying"
              variant="primary"
              size="sm"
              isLoading={isChecking}
              onClick={() => void runPrePayCheck()}
            />
          </HStack>

          {checkError && <Banner status="error" collapsible={false} title={checkError} />}

          {prePayResult && (
            <VStack gap={3}>
              <Banner
                status={
                  prePayResult.warning_level === 'crossed'
                    ? 'error'
                    : prePayResult.warning_level === 'approaching'
                      ? 'warning'
                      : 'success'
                }
                collapsible={false}
                title={prePayResult.warning_headline}
                description={prePayResult.warning_detail}
              />

              <MetadataList columns="multi" orientation="vertical">
                <MetadataListItem label="Prior spend this FY">
                  {formatInr(prePayResult.prior_fy_spend_inr)}
                </MetadataListItem>
                <MetadataListItem label="Total after this bill">
                  {formatInr(prePayResult.new_fy_spend_inr)}
                </MetadataListItem>
                <MetadataListItem label="TDS to deduct">
                  {formatInr(prePayResult.calculation.total_tds_payable)}
                </MetadataListItem>
                {Number(prePayResult.missed_tds_inr) > 0 && (
                  <MetadataListItem label="TDS missed on earlier bills">
                    {formatInr(prePayResult.missed_tds_inr)}
                  </MetadataListItem>
                )}
                <MetadataListItem label="Net to pay vendor">
                  {formatInr(prePayResult.calculation.net_payable_to_vendor)}
                </MetadataListItem>
                {prePayResult.calculation.tds_section && (
                  <MetadataListItem label="Rule & rate">
                    {prePayResult.calculation.tds_section}
                  </MetadataListItem>
                )}
                {prePayResult.calculation.tds_deposit_due_date && (
                  <MetadataListItem label="Deposit TDS by">
                    {formatDay(prePayResult.calculation.tds_deposit_due_date)}
                  </MetadataListItem>
                )}
              </MetadataList>

              {prePayResult.calculation.warnings?.length > 0 && (
                <VStack gap={1}>
                  {prePayResult.calculation.warnings.slice(0, 3).map((warn, idx) => (
                    <Text key={`prepay-warn-${idx}`} type="supporting" color="secondary">
                      {warn}
                    </Text>
                  ))}
                </VStack>
              )}

              <HStack gap={2} vAlign="end" wrap="wrap">
                <TextInput
                  label="Invoice no (optional to save)"
                  placeholder="e.g. INV-104"
                  value={invoiceNo}
                  onChange={setInvoiceNo}
                  width={180}
                />
                <Button
                  label={
                    prePayResult.saved_bill_count > 0
                      ? `Record with ${prePayResult.saved_bill_count} earlier ${prePayResult.saved_bill_count === 1 ? 'bill' : 'bills'}`
                      : 'Record in TDS register'
                  }
                  variant="secondary"
                  size="sm"
                  isLoading={isRecording}
                  onClick={() => void handleRecordEntry()}
                />
              </HStack>
            </VStack>
          )}
        </VStack>
      </Card>

      {/* Vendor yearly running totals table */}
      <VStack gap={2}>
        <Heading level={4}>Vendor yearly running totals ({overview?.financial_year || ''})</Heading>
        {vendorRows.length === 0 ? (
          <EmptyState
            title="No vendor bills this year yet"
            description="Every bill you add shows up here with its yearly total. Nothing to log by hand."
            isCompact
          />
        ) : (
          <Table
            data={vendorRows}
            columns={vendorColumns}
            idKey={(r) => `${r.vendor_key}-${r.threshold_bucket}`}
            density="compact"
            hasHover
          />
        )}
      </VStack>

      {/* Unlogged purchase bills that likely need a TDS check */}
      {candidates.length > 0 && (
        <Card variant="muted" padding={4}>
          <VStack gap={2}>
            <Heading level={4}>
              Saved bills that may need a TDS check ({candidates.length})
            </Heading>
            <List density="compact" hasDividers>
              {(showAllCandidates ? candidates : candidates.slice(0, 8)).map((c) => (
                <ListItem
                  key={c.bill_id}
                  label={`${c.vendor_name} · ${c.invoice_no || 'No inv'} (${formatInr(c.taxable_value)} pre-GST)`}
                  description={c.reason}
                  endContent={
                    <Button
                      label="Check & log"
                      variant="secondary"
                      size="sm"
                      onClick={() => prefillCandidateBill(c)}
                    />
                  }
                />
              ))}
            </List>
            {candidates.length > 8 && (
              <Button
                label={showAllCandidates ? 'Show fewer' : `Show all ${candidates.length}`}
                variant="ghost"
                size="sm"
                onClick={() => setShowAllCandidates((open) => !open)}
              />
            )}
          </VStack>
        </Card>
      )}

      <Divider />

      {/* Collapsible register entries & Challan 281 breakdown */}
      <Collapsible
        defaultIsOpen={entries.length > 0 && entries.length <= 8}
        trigger={
          <Text weight="medium">
            {`Saved TDS entries (${entries.length})`}
          </Text>
        }>
        {entries.length === 0 ? (
          <Text type="supporting" color="secondary">
            No TDS register entries saved for this selection yet.
          </Text>
        ) : (
          <Table
            data={entries}
            columns={entryColumns}
            idKey="entry_id"
            density="compact"
            hasHover
          />
        )}
      </Collapsible>

      {challanRows.length > 0 && (
        <Collapsible
          defaultIsOpen={false}
          trigger={
            <Text weight="medium">
              {`Challan 281 monthly summary (${challanRows.length})`}
            </Text>
          }>
          <Table
            data={challanRows}
            columns={challanColumns}
            idKey={(r) => `${r.deduction_month}-${r.major_head_code}-${r.nature_of_payment_code}`}
            density="compact"
            hasHover
          />
        </Collapsible>
      )}

      <CADetailsDisclosure
        details={`Income-tax Act 1961 & 2025 (Sec 393 w.e.f. 1 Apr 2026): Form 26Q / Form 140 (resident), Form 27Q / Form 144 (Sec 195 foreign), Challan 281 deposit by 7th (30 Apr for March), CBDT Circular 23/2017 (TDS on pre-GST amount).`}
      />

      <AlertDialog
        isOpen={pendingDeleteEntry !== null}
        onOpenChange={(open) => {
          if (!open && !isDeleting) {
            setPendingDeleteEntry(null);
          }
        }}
        title="Delete TDS entry?"
        description={
          pendingDeleteEntry
            ? `Remove ${pendingDeleteEntry.vendor_name} (${pendingDeleteEntry.invoice_no || 'No inv'}, ${formatInr(pendingDeleteEntry.total_tds_payable_inr)} TDS) and recalculate yearly vendor totals?`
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
