import {useEffect, useRef, useState} from 'react';
import {Banner} from '@astryxdesign/core/Banner';
import {Button} from '@astryxdesign/core/Button';
import {DateInput} from '@astryxdesign/core/DateInput';
import {MetadataList, MetadataListItem} from '@astryxdesign/core/MetadataList';
import {Selector} from '@astryxdesign/core/Selector';
import {HStack, VStack} from '@astryxdesign/core/Stack';
import {Switch} from '@astryxdesign/core/Switch';
import {Text} from '@astryxdesign/core/Text';
import {TextInput} from '@astryxdesign/core/TextInput';
import {useToast} from '@astryxdesign/core/Toast';
import type {ISODateString} from '@astryxdesign/core/utils';
import {AppDialog} from '../../components/AppDialog';
import {prePayTdsCheck, recordTdsEntry} from '../../lib/api';
import {formatDay, formatInr, getTodayIsoDate} from '../../lib/constants';
import type {
  BrandProfile,
  TDSPrePayWarningResponse,
  TDSVendorOverviewRow,
  TdsSectionCode,
} from '../../lib/types';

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

type DeducteeType = 'company' | 'individual_huf' | 'firm_llp';

/** The fourth letter of a PAN says who holds it: P person, H family, F firm. */
function deducteeFromPan(pan: string): DeducteeType | null {
  const clean = pan.trim().toUpperCase();
  if (!/^[A-Z]{5}[0-9]{4}[A-Z]$/.test(clean)) return null;
  if (clean[3] === 'P' || clean[3] === 'H') return 'individual_huf';
  if (clean[3] === 'F') return 'firm_llp';
  return 'company';
}

interface PayCheckDialogProps {
  profile: BrandProfile;
  isOpen: boolean;
  /** The supplier to begin with; null for an empty form. */
  supplier: TDSVendorOverviewRow | null;
  onClose: () => void;
  onMutated: () => Promise<void>;
}

/** How much TDS to keep back, worked out before the money leaves. */
export function PayCheckDialog({
  profile,
  isOpen,
  supplier,
  onClose,
  onMutated,
}: PayCheckDialogProps) {
  const showToast = useToast();
  const [vendorName, setVendorName] = useState('');
  const [vendorPan, setVendorPan] = useState('');
  const [panAvailable, setPanAvailable] = useState(true);
  const [section, setSection] = useState<TdsSectionCode>('194C');
  const [deducteeType, setDeducteeType] = useState<DeducteeType>('company');
  const [vendorGstin, setVendorGstin] = useState('');
  const [invoiceDate, setInvoiceDate] = useState(getTodayIsoDate());
  const [taxableAmount, setTaxableAmount] = useState('');
  const [invoiceNo, setInvoiceNo] = useState('');
  const [treatyRatePct, setTreatyRatePct] = useState('');
  const [isChecking, setIsChecking] = useState(false);
  const [isRecording, setIsRecording] = useState(false);
  const [prePayResult, setPrePayResult] = useState<TDSPrePayWarningResponse | null>(null);
  const [checkError, setCheckError] = useState('');
  const startWithRef = useRef(startWith);
  startWithRef.current = startWith;

  useEffect(() => {
    if (supplier) {
      startWithRef.current(supplier);
    }
  }, [supplier]);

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

  async function runPrePayCheck() {
    const name = vendorName.trim();
    const amount = taxableAmount.trim().replace(/,/g, '');
    const treatyParsed = parseTreatyRateFraction(section, treatyRatePct);

    if (!name) {
      setCheckError("Enter the supplier's name first.");
      return;
    }
    if (!amount || !Number.isFinite(Number(amount)) || Number(amount) <= 0) {
      setCheckError('Enter the amount before GST, for example 25000.');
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
      vendor_name: name,
      vendor_pan: section === '195' ? '' : vendorPan.trim().toUpperCase(),
      vendor_pan_available: section === '195' ? false : panAvailable,
      section,
      deductee_type: section === '195' ? 'foreign_non_resident' : deducteeType,
      vendor_gstin: vendorGstin,
      invoice_no: invoiceNo.trim(),
      invoice_date: invoiceDate.trim() || getTodayIsoDate(),
      invoice_taxable_inr: amount,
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
        ? `Recorded ${vendorName.trim()} in the TDS register. Check the supplier's PAN or tax treaty details.`
        : `Recorded ${vendorName.trim()} in the TDS register.`,
      type: 'info',
      uniqueID: `tds-rec-${Date.now()}`,
    });
    setInvoiceNo('');
    setVendorGstin('');
    setPrePayResult(null);
    onClose();
    await onMutated();
  }

  /** The amount stays empty: only the founder knows what they are about to pay. */
  function startWith(row: TDSVendorOverviewRow) {
    setVendorName(row.vendor_name);
    setVendorPan(row.vendor_pan);
    setVendorGstin('');
    setPanAvailable(!row.pan_missing);
    setDeducteeType(deducteeFromPan(row.vendor_pan) ?? 'company');
    setSection(bucketDefaultSection(row.threshold_bucket));
    setInvoiceDate(getTodayIsoDate());
    setInvoiceNo('');
    setTaxableAmount('');
    setCheckError('');
    setPrePayResult(null);
  }

  // A full PAN already says what kind of supplier this is.
  const panOwner = deducteeFromPan(vendorPan);

  return (
    <AppDialog
      title="Check before you pay a supplier"
      subtitle="Lemon counts what you already paid them this year and says how much TDS to keep back."
      isOpen={isOpen}
      onClose={onClose}
      width={640}>
        <HStack gap={2} vAlign="end" wrap="wrap">
          <TextInput
            label="Supplier name"
            placeholder="For example your landlord"
            value={vendorName}
            onChange={(v) => {
              setVendorName(v);
              setVendorGstin('');
              setPrePayResult(null);
            }}
            width={230}
          />
          <TextInput
            label="Amount before GST (₹)"
            placeholder="e.g. 25000"
            value={taxableAmount}
            onChange={(v) => {
              setTaxableAmount(v);
              setPrePayResult(null);
            }}
            width={160}
          />
          <Selector
            label="What you pay for"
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
              label="Tax treaty rate % (optional)"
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
                label="Supplier PAN (optional)"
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
                    label="Supplier type"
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
                    label="I have their PAN"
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
              <MetadataListItem label="Paid before this year">
                {formatInr(prePayResult.prior_fy_spend_inr)}
              </MetadataListItem>
              <MetadataListItem label="Total after this bill">
                {formatInr(prePayResult.new_fy_spend_inr)}
              </MetadataListItem>
              <MetadataListItem label="TDS to keep back">
                {formatInr(prePayResult.calculation.total_tds_payable)}
              </MetadataListItem>
              {Number(prePayResult.missed_tds_inr) > 0 && (
                <MetadataListItem label="TDS missed on earlier bills">
                  {formatInr(prePayResult.missed_tds_inr)}
                </MetadataListItem>
              )}
              <MetadataListItem label="Pay the supplier">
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
    </AppDialog>
  );
}
