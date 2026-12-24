import {useEffect, useRef, useState} from 'react';
import {Banner} from '@astryxdesign/core/Banner';
import {Button} from '@astryxdesign/core/Button';
import {HStack, VStack} from '@astryxdesign/core/Stack';
import {Text} from '@astryxdesign/core/Text';
import {useToast} from '@astryxdesign/core/Toast';
import {lookupFxRate, matchVendorMemory, saveManualBill} from '../lib/api';
import {getTodayIsoDate, plainText} from '../lib/constants';
import type {FxQuoteResponse, VendorMemoryRecord} from '../lib/types';
import {AppDialog} from './AppDialog';
import {
  BillEditForm,
  cleanAmount,
  computeInrPreview,
  emptyBillEditFields,
  TEXT_BILL_FIELDS,
} from './BillEditForm';

interface ManualBillDialogProps {
  isOpen: boolean;
  onClose: () => void;
  onSaved: () => Promise<void>;
}

/** What supplier memory filled in, and what stood there before, so it can be undone. */
interface MemoryFill {
  before: Record<string, string>;
  filled: Record<string, string>;
}

const SUM_PARTS = ['taxable_value', 'cgst', 'sgst', 'igst', 'other_charges', 'round_off'];

/** Whole paise, so that adding amounts can never drift. */
function toPaise(raw: string | undefined): number | null {
  const clean = cleanAmount(raw);
  if (!clean) return 0;
  const match = /^(-?)(\d{1,12})(?:\.(\d{1,2}))?$/.exec(clean);
  if (!match) return null;
  const paise = Number(match[2]) * 100 + Number((match[3] || '').padEnd(2, '0'));
  return match[1] ? -paise : paise;
}

function fromPaise(paise: number): string {
  const abs = Math.abs(paise);
  return `${paise < 0 ? '-' : ''}${Math.floor(abs / 100)}.${String(abs % 100).padStart(2, '0')}`;
}

function makeInitialFields(): Record<string, string> {
  const today = getTodayIsoDate();
  const suffix = String(Date.now()).slice(-4);
  return {
    ...emptyBillEditFields(),
    invoice_date: today,
    invoice_no: `CASH-${today.replace(/-/g, '')}-${suffix}`,
    currency: 'INR',
    taxable_value: '',
    cgst: '0.00',
    sgst: '0.00',
    igst: '0.00',
    other_charges: '0.00',
    round_off: '0.00',
    total_amount: '',
    claim_credit: 'false',
  };
}

export function ManualBillDialog({isOpen, onClose, onSaved}: ManualBillDialogProps) {
  const showToast = useToast();
  const [fields, setFields] = useState<Record<string, string>>(() => makeInitialFields());
  const [liveFxQuote, setLiveFxQuote] = useState<FxQuoteResponse | null>(null);
  const [matchedMemory, setMatchedMemory] = useState<VendorMemoryRecord | null>(null);
  const memoryReqRef = useRef(0);
  const fxReqRef = useRef(0);
  const memoryFillRef = useRef<MemoryFill | null>(null);
  const fieldsRef = useRef(fields);
  fieldsRef.current = fields;
  const [totalTouched, setTotalTouched] = useState(false);
  const [error, setError] = useState('');
  const [isSaving, setIsSaving] = useState(false);

  function resetForm() {
    fxReqRef.current += 1;
    setFields(makeInitialFields());
    setLiveFxQuote(null);
    setMatchedMemory(null);
    memoryFillRef.current = null;
    setTotalTouched(false);
    setError('');
  }

  /** Undo what another supplier's memory filled in, unless it was changed by hand since. */
  function withoutMemoryFill(current: Record<string, string>): Record<string, string> {
    const fill = memoryFillRef.current;
    if (!fill) return current;
    const next = {...current};
    for (const [key, value] of Object.entries(fill.filled)) {
      if (next[key] === value) next[key] = fill.before[key];
    }
    return next;
  }

  function applyMemory(mem: VendorMemoryRecord | null) {
    setMatchedMemory(mem);
    const base = withoutMemoryFill(fieldsRef.current);
    if (!mem) {
      memoryFillRef.current = null;
      setFields(base);
      return;
    }
    const filled: Record<string, string> = {
      claim_credit: mem.claim_credit ? 'true' : 'false',
    };
    if (!base.founder_category && mem.expense_category) {
      filled.founder_category = mem.expense_category;
    }
    if (!base.rcm_choice && mem.rcm_choice) filled.rcm_choice = mem.rcm_choice;
    if (!base.hsn_or_sac && mem.default_hsn_or_sac) filled.hsn_or_sac = mem.default_hsn_or_sac;
    memoryFillRef.current = {before: base, filled};
    setFields({...base, ...filled});
  }

  useEffect(() => {
    if (!isOpen) return;
    const vname = (fields.vendor_name || '').trim();
    const vgstin = (fields.vendor_gstin || '').trim().toUpperCase();
    const reqId = ++memoryReqRef.current;
    if (vname.length < 3 && vgstin.length < 15) {
      if (matchedMemory) applyMemory(null);
      return;
    }
    const timer = window.setTimeout(() => {
      void matchVendorMemory(vname, vgstin).then((res) => {
        if (reqId !== memoryReqRef.current || !res.ok) return;
        const mem = res.data.matched ? (res.data.memory ?? null) : null;
        if ((mem?.memory_id ?? null) === (matchedMemory?.memory_id ?? null)) return;
        applyMemory(mem);
      });
    }, 300);
    return () => window.clearTimeout(timer);
  }, [isOpen, fields.vendor_name, fields.vendor_gstin]);

  async function refreshForeignQuote(currency: string, invoiceDate: string) {
    const reqId = ++fxReqRef.current;
    setLiveFxQuote(null);
    const res = await lookupFxRate(currency, invoiceDate || undefined);
    if (reqId !== fxReqRef.current) return;
    if (res.ok && res.data.is_live_reference && res.data.rate) {
      setLiveFxQuote(res.data);
      setFields((prev) => {
        if ((prev.currency || 'INR').trim().toUpperCase() !== currency) return prev;
        const preview = computeInrPreview(prev.usd_amount, res.data.rate);
        return {
          ...prev,
          fx_rate: res.data.rate,
          ...(preview !== null ? {taxable_value: preview, total_amount: preview} : {}),
        };
      });
    }
  }

  function handleFieldChange(key: string, value: string) {
    setError('');
    if (key === 'total_amount') {
      setTotalTouched(value.trim() !== '');
      setFields((prev) => ({...prev, [key]: value}));
      return;
    }
    const currentCurrency = (fieldsRef.current.currency || 'INR').trim().toUpperCase();
    setFields((prev) => {
      const next = {...prev, [key]: value};
      if (key === 'vendor_gstin' && value.trim().length === 15) {
        next.claim_credit = 'true';
      }
      const nextCur = (next.currency || 'INR').trim().toUpperCase();
      if (nextCur !== 'INR' && (key === 'usd_amount' || key === 'fx_rate')) {
        const preview = computeInrPreview(next.usd_amount, next.fx_rate);
        if (preview !== null) {
          next.taxable_value = preview;
          next.total_amount = preview;
        }
      } else if (!totalTouched && SUM_PARTS.includes(key)) {
        const parts = SUM_PARTS.map((part) => toPaise(next[part]));
        if (!parts.includes(null)) {
          const sum = parts.reduce<number>((total, part) => total + (part ?? 0), 0);
          if (sum > 0) next.total_amount = fromPaise(sum);
        }
      }
      return next;
    });
    if (
      key === 'invoice_date' &&
      currentCurrency !== 'INR' &&
      /^\d{4}-\d{2}-\d{2}$/.test(value)
    ) {
      void refreshForeignQuote(currentCurrency, value);
    }
  }

  async function handleCurrencyChange(nextCurrency: string) {
    const clean = nextCurrency.trim().toUpperCase() || 'INR';
    fxReqRef.current += 1;
    setLiveFxQuote(null);
    setFields((prev) => ({
      ...prev,
      currency: clean,
      fx_rate: clean === 'INR' ? '0.00' : '',
      // Rupees worked out from the last currency's rate do not carry over.
      ...(clean !== 'INR' && (prev.currency || 'INR').trim().toUpperCase() !== 'INR'
        ? {taxable_value: '', total_amount: ''}
        : {}),
    }));
    if (clean !== 'INR') {
      await refreshForeignQuote(clean, fieldsRef.current.invoice_date || '');
    }
  }

  async function handleSubmit() {
    const vendorName = (fields.vendor_name || '').trim();
    const invoiceNo = (fields.invoice_no || '').trim();
    const invoiceDate = (fields.invoice_date || '').trim();
    const totalRaw = cleanAmount(fields.total_amount);
    const taxableRaw = cleanAmount(fields.taxable_value);

    if (!vendorName) {
      setError('Enter the supplier or payee name first.');
      return;
    }
    if (!invoiceDate) {
      setError('Pick the bill or receipt date.');
      return;
    }
    if (!invoiceNo) {
      setError('Enter an invoice or receipt number (for example RENT-DEC-2026).');
      return;
    }
    const currency = (fields.currency || 'INR').trim().toUpperCase() || 'INR';
    if (currency === 'INR') {
      const totalVal = toPaise(totalRaw);
      if (totalVal === null || totalVal <= 0) {
        setError('Enter a valid bill total greater than ₹0.');
        return;
      }
      const wrongPart = SUM_PARTS.find((part) => toPaise(fields[part]) === null);
      if (wrongPart) {
        const label = TEXT_BILL_FIELDS.find((field) => field.key === wrongPart)?.label;
        setError(`${label || 'One amount'} is not a valid amount. Type it like 1250.50.`);
        return;
      }
    }

    // No value before GST typed: it is the total without the GST and the extras.
    const extras = SUM_PARTS.slice(1).map((part) => toPaise(fields[part]) ?? 0);
    const totalPaise = toPaise(totalRaw);
    const effectiveTaxable =
      taxableRaw ||
      (currency === 'INR' && totalPaise !== null
        ? fromPaise(totalPaise - extras.reduce((total, part) => total + part, 0))
        : totalRaw || '0.00');
    const draft: Record<string, unknown> = {
      source: 'manual_entry',
      filename: `${invoiceNo}.manual`,
      vendor_name: vendorName,
      vendor_gstin: (fields.vendor_gstin || '').trim().toUpperCase(),
      invoice_no: invoiceNo,
      invoice_date: invoiceDate,
      place_of_supply: (fields.place_of_supply || '').trim(),
      hsn_or_sac: (fields.hsn_or_sac || '').trim(),
      description: (fields.description || '').trim(),
      currency,
      usd_amount: cleanAmount(fields.usd_amount) || '0.00',
      fx_rate: cleanAmount(fields.fx_rate) || '0.00',
      taxable_value: effectiveTaxable,
      cgst: cleanAmount(fields.cgst) || '0.00',
      sgst: cleanAmount(fields.sgst) || '0.00',
      igst: cleanAmount(fields.igst) || '0.00',
      other_charges: cleanAmount(fields.other_charges) || '0.00',
      round_off: cleanAmount(fields.round_off) || '0.00',
      total_amount: totalRaw || effectiveTaxable,
      claim_credit: fields.claim_credit !== 'false',
      confidence: '1.00',
      extractor_mode: 'manual_entry',
      founder_approved: true,
    };
    if ((fields.founder_category || '').trim()) {
      draft.founder_category = fields.founder_category.trim();
    }
    if ((fields.rcm_choice || '').trim()) {
      draft.rcm_choice = fields.rcm_choice.trim();
    }
    if (matchedMemory) {
      draft.vendor_memory_id = matchedMemory.memory_id;
      draft.vendor_memory_label = matchedMemory.friendly_label;
      if (matchedMemory.tds_applicable && matchedMemory.tds_section) {
        draft.vendor_memory_tds_section = matchedMemory.tds_section;
      }
    }
    if (fields.buyer_gstin_on_bill === 'true') {
      draft.buyer_gstin_on_bill = true;
    } else if (fields.buyer_gstin_on_bill === 'false') {
      draft.buyer_gstin_on_bill = false;
    }

    const fxRate = cleanAmount(fields.fx_rate) || '0.00';
    if (currency !== 'INR' && liveFxQuote && fxRate === liveFxQuote.rate) {
      draft.fx_rate_source = liveFxQuote.source_label;
      draft.fx_rate_date = liveFxQuote.effective_date;
    }

    setIsSaving(true);
    setError('');
    const res = await saveManualBill(draft);
    setIsSaving(false);

    if (res.status === 200 || res.safeEndState === 'auto_verified') {
      showToast({
        body: `Saved ${vendorName}. ${plainText(res.data.bill?.plain_english_summary)}`.trim(),
        type: 'info',
        uniqueID: `manual-bill-ok-${invoiceNo}`,
      });
      resetForm();
      onClose();
      await onSaved();
      return;
    }

    if (res.data.bill?.bill_id && res.safeEndState === 'needs_review') {
      showToast({
        body: plainText(res.data.bill.plain_english_summary) || 'Saved in To-Do for one quick check.',
        type: 'info',
        uniqueID: `manual-bill-todo-${invoiceNo}`,
      });
      resetForm();
      onClose();
      await onSaved();
      return;
    }

    setError(
      plainText(res.data.bill?.plain_english_summary || res.error) ||
        'Could not save this bill. Check the numbers and GST number.',
    );
  }

  return (
    <AppDialog
      title="Type a bill by hand"
      subtitle="Great for cash receipts, office rent, or paper bills without a PDF."
      isOpen={isOpen}
      onClose={() => {
        if (!isSaving) {
          onClose();
        }
      }}
      purpose="form"
      width={600}
      footer={
        <VStack gap={3}>
          {error && (
            <Banner
              status="error"
              collapsible={false}
              title="Could not save this bill"
              description={error}
            />
          )}
          <HStack hAlign="between" vAlign="center" gap={2} wrap="wrap">
            <Text type="supporting" color="secondary">
              Leave GST fields at 0 for plain cash receipts.
            </Text>
            <HStack gap={2}>
              <Button label="Cancel" variant="ghost" isDisabled={isSaving} onClick={onClose} />
              <Button
                label="Save bill"
                variant="primary"
                isLoading={isSaving}
                onClick={() => void handleSubmit()}
              />
            </HStack>
          </HStack>
        </VStack>
      }>
      {matchedMemory && (
        <Banner
          status="info"
          collapsible={false}
          title={`Pre-filled from last month: ${matchedMemory.friendly_label || matchedMemory.vendor_name}`}
          description={
            matchedMemory.tds_applicable && matchedMemory.tds_section
              ? `Matched ${matchedMemory.vendor_name}. Also flagged for TDS (${matchedMemory.tds_section}) in Money & Tax.`
              : `Matched ${matchedMemory.vendor_name}. Adjust any field below if this bill is different.`
          }
        />
      )}

      <BillEditForm
        fields={fields}
        onChangeField={handleFieldChange}
        onChangeCurrency={(cur) => void handleCurrencyChange(cur)}
      />
    </AppDialog>
  );
}
