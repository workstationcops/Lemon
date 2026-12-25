import {computeInrPreview} from '../components/BillEditForm';
import {formatInr} from './constants';
import type {FounderInboxItem} from './types';

/** The bill fields that answer each open question. The other fields stay folded away. */
const FIELDS_FOR_PROBLEM: Record<string, string[]> = {
  UNSUPPORTED_CURRENCY: ['currency', 'taxable_value', 'total_amount'],
  FX_RATE_NEEDED: ['invoice_date'],
  FUTURE_INVOICE_DATE: ['invoice_date'],
  DATE_NOT_CONFIRMED: ['invoice_date'],
  GST_RECORD_DATE_DIFFERS: ['invoice_date'],
  BILL_NUMBER_NOT_CONFIRMED: ['invoice_no'],
  SUPPLIER_NAME_NOT_CONFIRMED: ['vendor_name'],
  GST_NUMBER_NOT_CONFIRMED: ['vendor_gstin'],
  TOTAL_NOT_CONFIRMED: ['taxable_value', 'cgst', 'sgst', 'igst', 'total_amount'],
  ZERO_OR_NEGATIVE_TOTAL: ['taxable_value', 'cgst', 'sgst', 'igst', 'total_amount'],
  BILL_ARITHMETIC_MISMATCH: [
    'taxable_value',
    'cgst',
    'sgst',
    'igst',
    'other_charges',
    'round_off',
    'total_amount',
  ],
  GST_CHARGED_WITHOUT_VENDOR_GSTIN: ['vendor_gstin'],
  INVALID_VENDOR_GSTIN: ['vendor_gstin'],
  SAME_INVOICE_DIFFERENT_AMOUNT: ['invoice_no', 'taxable_value', 'cgst', 'sgst', 'igst', 'total_amount'],
  REVERSE_CHARGE_ANSWER_NEEDED: ['rcm_choice'],
  RCM_RATE_UNKNOWN: ['cgst', 'sgst', 'igst'],
};

const PLAIN_YES = 'Approve & save';

export interface BillChoice {
  label: string;
  body: unknown;
}

function problemCodes(item: FounderInboxItem): string[] {
  const problems = item.action_payload?.problems;
  return Array.isArray(problems)
    ? problems.map((problem) => String((problem as {code?: unknown})?.code ?? ''))
    : [];
}

/** The fields to show open for a bill that has to be corrected; empty when nobody can say which. */
export function questionFields(item: FounderInboxItem): string[] {
  if (item.action_kind !== 'edit_bill') {
    return [];
  }
  return [...new Set(problemCodes(item).flatMap((code) => FIELDS_FOR_PROBLEM[code] ?? []))];
}

/** "Is this bill right?", about a bill that is in the books already. It waits for a quiet moment. */
export function isOptional(item: FounderInboxItem): boolean {
  return item.action_payload?.is_optional === true;
}

/** What Lemon read, to compare with the picture of the bill. */
export function readDetails(item: FounderInboxItem): Array<{label: string; value: string}> {
  const details = item.action_payload?.read_details;
  return Array.isArray(details) ? (details as Array<{label: string; value: string}>) : [];
}

/**
 * The main button and the other answers of a bill card. "Approve & save" as a second button
 * would save the bill without what is typed on the card, so the main button stands for it.
 */
export function billAnswers(
  item: FounderInboxItem,
  isCorrected = false,
): {
  mainLabel: string;
  /** The answer behind the main button, when it is one of the answers on offer. */
  mainAnswer: string;
  /** What the main button sends on top of what is typed on the card. */
  mainBody: object;
  others: BillChoice[];
} {
  const raw = item.action_payload?.choices;
  const choices: BillChoice[] = (Array.isArray(raw) ? raw : []).map((entry) => {
    const choice = entry as {label?: unknown; body?: unknown};
    return {label: typeof choice.label === 'string' ? choice.label : 'Use this', body: choice.body};
  });
  const saysOnlyYes = (choice: BillChoice) =>
    Boolean(choice.body) &&
    typeof choice.body === 'object' &&
    Object.keys(choice.body as object).every((key) => key === 'founder_approved');
  const isYesCard =
    item.action_kind === 'approve_bill' || item.action_kind === 'acknowledge_blocked';
  const yes = choices.find(saysOnlyYes);
  const [first, ...rest] = choices;
  if (isYesCard && !yes && first?.body && typeof first.body === 'object' && 'founder_category' in first.body) {
    // "Approve" would not answer what the bill is for, so the first answer is the main button.
    return {mainLabel: first.label, mainAnswer: first.label, mainBody: first.body, others: rest};
  }
  let mainLabel = item.action_kind === 'edit_bill' ? 'Save this bill' : item.action_label;
  if (isOptional(item)) {
    mainLabel = isCorrected ? 'Save my correction' : item.action_label;
  }
  if (isYesCard && yes && yes.label !== PLAIN_YES) {
    mainLabel = yes.label;
  }
  return {
    mainLabel,
    mainAnswer: isYesCard && yes ? yes.label : '',
    // Some questions also need to know that they were answered, whatever the answer is.
    mainBody: (item.action_payload?.main_body as object | undefined) ?? {},
    others: choices.filter(
      (choice) => !saysOnlyYes(choice) || (!isYesCard && choice.label !== PLAIN_YES),
    ),
  };
}

/** The other bills in To-Do that ask the very same question. */
export function sameQuestionBills(
  item: FounderInboxItem,
  items: FounderInboxItem[],
): FounderInboxItem[] {
  const key = item.action_payload?.question_key;
  return key
    ? items.filter((one) => one.id !== item.id && one.action_payload?.question_key === key)
    : [];
}

/** 18% of an amount with two decimals, rounded to the paisa. */
function gst18(amount: string): string {
  const paise = (BigInt(amount.replace('.', '')) * 18n + 50n) / 100n;
  return `${paise / 100n}.${String(paise % 100n).padStart(2, '0')}`;
}

/** The question about a foreign bill, with the rate that is in the box right now. */
export function foreignBillText(
  item: FounderInboxItem,
  amount: string,
  currency: string,
  rate: string,
): {reason: string; impact: string} | null {
  if (currency === 'INR' || !problemCodes(item).includes('FOREIGN_SAAS_RCM_REQUIRED')) {
    return null;
  }
  const rupees = computeInrPreview(amount, rate);
  if (rupees === null) {
    return null;
  }
  const gst = formatInr(gst18(rupees));
  const shownRate = rate.replace(/(\.\d\d\d*?)0+$/, '$1');
  return {
    reason:
      `This bill is from outside India (${currency} ${amount} at ₹${shownRate} = ` +
      `${formatInr(rupees)}). You pay ${gst} GST on it yourself and claim the same amount ` +
      'back. Confirm the exchange rate.',
    impact: `${gst} GST to pay and claim back`,
  };
}
