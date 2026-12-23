import type {BankSavedLine, BankSavedResult} from './types';

const UNKNOWN_IN = 'Lemon does not know this payment yet.';
const UNKNOWN_OUT = 'Add the bill if this was for the business.';
const TAX_PAYMENT = 'Looks like a tax payment.';

/** One short hint for each kind of suggestion saved with a bank check. */
const BUCKET_HINTS: Record<string, string> = {
  bank_charges: 'Looks like a bank fee.',
  owner_drawings: 'Looks personal, not a business cost.',
  vendor_payment: 'Looks like a supplier payment. Add the bill if it is missing.',
  tax_challan: 'Looks like a tax payment. Keep the challan for your CA.',
  cod_or_gateway_settlement: 'Looks like a payout. Add the payout file that shows it.',
  cash_withdrawal: 'Looks like a cash withdrawal.',
};

export function isMoneyIn(line: BankSavedLine): boolean {
  return Number.parseFloat(line.credit || '0') > 0;
}

/** The lines of a saved check that the founder should look at. */
export function linesToCheck(result: BankSavedResult | null | undefined): BankSavedLine[] {
  return (result?.lines || []).filter(
    (line) => line.status === 'unmatched_suspense' || line.status === 'utr_amount_mismatch',
  );
}

export function bankLineHint(line: BankSavedLine, result: BankSavedResult): string {
  if (line.status === 'utr_amount_mismatch') {
    const note = line.plain_english_note || '';
    return note.startsWith('The bank shows') ? note : 'The amount differs from what Lemon expected.';
  }
  const suggestion = (result.suspense_suggestions || []).find((s) => s.txn_id === line.txn_id);
  if (suggestion && BUCKET_HINTS[suggestion.bucket]) {
    return BUCKET_HINTS[suggestion.bucket];
  }
  if (line.plain_english_note?.startsWith(TAX_PAYMENT)) {
    return line.plain_english_note;
  }
  return isMoneyIn(line) ? UNKNOWN_IN : UNKNOWN_OUT;
}
