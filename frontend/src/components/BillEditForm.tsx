import {CheckboxInput} from '@astryxdesign/core/CheckboxInput';
import {DateInput} from '@astryxdesign/core/DateInput';
import {FormLayout} from '@astryxdesign/core/FormLayout';
import {Selector} from '@astryxdesign/core/Selector';
import {Text} from '@astryxdesign/core/Text';
import {TextInput} from '@astryxdesign/core/TextInput';
import type {ISODateString} from '@astryxdesign/core/utils';
import type {PurchaseBillDraft} from '../lib/types';

export const TEXT_BILL_FIELDS: Array<{key: string; label: string}> = [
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

export const BILL_EDIT_KEYS = [
  ...TEXT_BILL_FIELDS.map((field) => field.key),
  'founder_category',
  'rcm_choice',
  'claim_credit',
  'buyer_gstin_on_bill',
];

export const FOUNDER_CATEGORY_OPTIONS = [
  {value: 'inventory_goods', label: 'Stock / inventory goods'},
  {value: 'packaging_goods', label: 'Packaging goods'},
  {value: 'meta_ads_service', label: 'Meta ads service'},
  {value: 'logistics_service', label: 'Logistics service'},
  {value: 'payment_gateway_service', label: 'Payment gateway service'},
  {value: 'foreign_saas_rcm', label: 'Foreign software (reverse charge)'},
  {value: 'blocked_sec_17_5', label: 'Meals / blocked expense'},
  {value: 'other_overhead', label: 'Other business expense'},
];

export const RCM_CHOICE_OPTIONS = [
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

export const BUYER_GSTIN_ON_BILL_OPTIONS = [
  {value: 'true', label: 'Yes, my GST number is printed'},
  {value: 'false', label: 'No, my GST number is not printed'},
];

export const CURRENCIES = ['INR', 'USD', 'EUR', 'GBP', 'AUD', 'CAD', 'SGD', 'AED'];

export const FOREIGN_BILL_FIELDS = ['usd_amount', 'fx_rate'];

/** The supplier's own rate (PRINTED_FX_RATE in src/schemas/bills.py). Nobody has checked it. */
export const PRINTED_FX_RATE = 'Printed on invoice';

export function lemonChose(
  options: Array<{value: string; label: string}>,
  value: unknown,
): string {
  const label = options.find((option) => option.value === value)?.label;
  return label ? `Lemon chose: ${label}` : 'Select…';
}

export function emptyBillEditFields(): Record<string, string> {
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

export function billFieldsFromPayload(rawBillFields: unknown): Record<string, string> {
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

export function billFieldsFromDraft(draft: PurchaseBillDraft): Record<string, string> {
  const raw = draft as unknown as Record<string, unknown>;
  return billFieldsFromPayload({
    ...raw,
    invoice_date: draft.invoice_date || '',
    claim_credit: draft.claim_credit ?? true,
  });
}

/** "₹1,25,000.50" and "1,25,000.50" are both 125000.50 to the server. */
export function cleanAmount(raw: string | undefined): string {
  return (raw || '').replace(/[₹,\s]/g, '');
}

/** Exact integer-scaled display preview for foreign amount × 4dp FX rate (zero float drift). */
export function computeInrPreview(
  foreignAmount: string | undefined,
  fxRate: string | undefined,
): string | null {
  const amtRaw = cleanAmount(foreignAmount);
  const rateRaw = cleanAmount(fxRate);
  if (!amtRaw || !rateRaw) return null;
  const amtMatch = /^(\d{1,12})(?:\.(\d{1,4}))?$/.exec(amtRaw);
  const rateMatch = /^(\d{1,6})(?:\.(\d{1,4}))?$/.exec(rateRaw);
  if (!amtMatch || !rateMatch) return null;
  const amtScaled = BigInt(amtMatch[1]) * 10000n + BigInt((amtMatch[2] || '').padEnd(4, '0'));
  const rateScaled = BigInt(rateMatch[1]) * 10000n + BigInt((rateMatch[2] || '').padEnd(4, '0'));
  if (amtScaled <= 0n || rateScaled <= 0n) return null;
  const paise = (amtScaled * rateScaled + 500000n) / 1000000n;
  const whole = paise / 100n;
  const frac = String(paise % 100n).padStart(2, '0');
  return `${whole}.${frac}`;
}

/** Fields after a currency change. The old rate, and rupees worked out from it, do not carry over. */
export function fieldsForCurrency(
  prev: Record<string, string>,
  original: Record<string, string>,
  currency: string,
): Record<string, string> {
  const from = (original.currency || 'INR').toUpperCase();
  const {fx_rate, taxable_value, total_amount} = original;
  if (currency === from) {
    return {...prev, currency, fx_rate, taxable_value, total_amount};
  }
  const next = {...prev, currency, fx_rate: ''};
  if (currency === 'INR' || (prev.currency || 'INR').toUpperCase() === 'INR') {
    return next;
  }
  // A rupee bill's own figures stay true. Those of a foreign bill were converted.
  return from === 'INR'
    ? {...next, taxable_value, total_amount}
    : {...next, taxable_value: '', total_amount: ''};
}

export function buildBillApproveBody(
  originalFields: Record<string, string>,
  fields: Record<string, string>,
  meta?: {
    liveFxQuote?: {rate: string; source_label: string; effective_date: string} | null;
    fxRateSource?: string;
    fxRateDate?: string;
  },
): Record<string, unknown> {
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
    const value = cleanAmount(fields[key]);
    if (value !== '') {
      body[key] = value;
    } else if (originalFields[key] !== '') {
      body[key] = '0.00';
    }
  }
  // An answer the founder took back has to be sent, or the old one stays saved.
  const cleared = ['founder_category', 'rcm_choice', 'buyer_gstin_on_bill'].filter(
    (key) => originalFields[key] && !(fields[key] || '').trim(),
  );
  if (cleared.length > 0) {
    body.clear_choices = cleared;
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
  if (fxRate && meta?.liveFxQuote && fxRate === meta.liveFxQuote.rate) {
    body.fx_rate_source = meta.liveFxQuote.source_label;
    body.fx_rate_date = meta.liveFxQuote.effective_date;
  } else if (fxRate && meta?.fxRateSource && fxRate === originalFields.fx_rate) {
    body.fx_rate_source = meta.fxRateSource;
    if (meta.fxRateDate) {
      body.fx_rate_date = meta.fxRateDate;
    }
  }
  return body;
}

interface BillEditFormProps {
  fields: Record<string, string>;
  readCategory?: unknown;
  readReverseCharge?: unknown;
  /** Shows these fields and no others. */
  onlyFields?: string[];
  /** Fields that the page already shows somewhere else. */
  exceptFields?: string[];
  onChangeField: (key: string, value: string) => void;
  onChangeCurrency: (currency: string) => void;
}

export function BillEditForm({
  fields,
  readCategory,
  readReverseCharge,
  onlyFields,
  exceptFields = [],
  onChangeField,
  onChangeCurrency,
}: BillEditFormProps) {
  const isShown = (key: string) =>
    !exceptFields.includes(key) && (onlyFields === undefined || onlyFields.includes(key));
  const currency = (fields.currency || 'INR').trim().toUpperCase() || 'INR';
  const isForeign = currency !== 'INR';
  // Lemon's own reading counts until the founder answers "Who pays the GST?" differently.
  const reverseCharge = (fields.rcm_choice || String(readReverseCharge ?? '')).trim();
  const paysGstYourself = reverseCharge !== '' && reverseCharge !== 'none';
  const rateLabel = isForeign ? `1 ${currency} in rupees` : 'Exchange rate to rupees';

  return (
    <FormLayout>
      {TEXT_BILL_FIELDS.filter(
        (field) =>
          isShown(field.key) && (isForeign || !FOREIGN_BILL_FIELDS.includes(field.key)),
      ).map((field) =>
        field.key === 'currency' ? (
          <Selector
            key={field.key}
            label={field.label}
            options={CURRENCIES.includes(currency) ? CURRENCIES : [...CURRENCIES, currency]}
            value={currency}
            onChange={(value) => value && onChangeCurrency(value)}
          />
        ) : field.key === 'invoice_date' ? (
          <DateInput
            key={field.key}
            label={field.label}
            value={(fields.invoice_date || undefined) as ISODateString | undefined}
            hasClear
            onChange={(value) => onChangeField('invoice_date', value ?? '')}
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
            value={fields[field.key] || ''}
            onChange={(value) => onChangeField(field.key, value)}
          />
        ),
      )}
      {isShown('founder_category') && (
        <Selector
          label="Expense category"
          options={FOUNDER_CATEGORY_OPTIONS}
          placeholder={lemonChose(FOUNDER_CATEGORY_OPTIONS, readCategory)}
          value={fields.founder_category || null}
          hasClear
          onChange={(value) => onChangeField('founder_category', value ?? '')}
        />
      )}
      {isShown('rcm_choice') && (
        <Selector
          label="Who pays the GST?"
          options={RCM_CHOICE_OPTIONS}
          placeholder={lemonChose(RCM_CHOICE_OPTIONS, readReverseCharge)}
          value={fields.rcm_choice || null}
          hasClear
          onChange={(value) => onChangeField('rcm_choice', value ?? '')}
        />
      )}
      {isShown('buyer_gstin_on_bill') && (
        <Selector
          label="Is your GST number printed on this bill?"
          options={BUYER_GSTIN_ON_BILL_OPTIONS}
          placeholder="Not checked"
          value={fields.buyer_gstin_on_bill || null}
          hasClear
          onChange={(value) => onChangeField('buyer_gstin_on_bill', value ?? '')}
        />
      )}
      {!isShown('claim_credit') ? null : paysGstYourself ? (
        <Text type="supporting" color="secondary">
          You pay the GST on this bill to the government yourself, and Lemon claims the same amount
          back.
        </Text>
      ) : (
        <CheckboxInput
          label="Claim GST credit on this bill"
          value={fields.claim_credit !== 'false'}
          onChange={(checked) => onChangeField('claim_credit', checked ? 'true' : 'false')}
        />
      )}
    </FormLayout>
  );
}
