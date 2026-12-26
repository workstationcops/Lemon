import {formatInr} from '../../lib/constants';

/** What was typed as a plain number ("1,000" -> "1000"), or null when it is not one. */
export function cleanNumber(raw: string, decimals = 2): string | null {
  const text = raw.replace(/[₹,\s]/g, '');
  const pattern = new RegExp(`^\\d+(\\.\\d{1,${decimals}})?$`);
  return pattern.test(text) ? text : null;
}

export function isAboveZero(value: string | null): value is string {
  return value !== null && /[1-9]/.test(value);
}

/** The field error for something typed that is not a number; nothing for an empty field. */
export function numberStatus(raw: string, decimals = 2) {
  if (!raw.trim() || cleanNumber(raw, decimals) !== null) {
    return undefined;
  }
  return {type: 'error' as const, message: 'Type a number only, for example 999 or 999.50.'};
}

/** Rupees always with paise: "2400" -> "₹2,400.00". */
export function rupeesExact(raw: string | null | undefined): string {
  const [whole, paise = ''] = String(raw || '0').split('.');
  return `${formatInr(whole)}.${`${paise}00`.slice(0, 2)}`;
}

/** "0.18" -> "18%", "0.125" -> "12.5%", moving the decimal point without any rounding. */
export function pctText(rate: string): string {
  const [whole, fraction = ''] = rate.split('.');
  const digits = `${fraction}00`;
  const percent = `${whole}${digits.slice(0, 2)}`.replace(/^0+(?=\d)/, '');
  const rest = digits.slice(2).replace(/0+$/, '');
  return `${percent}${rest ? `.${rest}` : ''}%`;
}

function scaled(value: string, places: number): bigint {
  const [whole, fraction = ''] = value.split('.');
  return BigInt(whole + `${fraction}${'0'.repeat(places)}`.slice(0, places));
}

/** Whether quantity x price over all lines is at least `rupees`, in exact whole numbers. */
export function totalReaches(lines: Array<[string, string]>, rupees: number): boolean {
  const total = lines.reduce((sum, [qty, price]) => sum + scaled(qty, 3) * scaled(price, 2), 0n);
  return total >= BigInt(rupees) * 100000n;
}

/** "INV/009" -> "INV/010"; empty when the last number has no digits to count up. */
export function nextInvoiceNumber(last: string): string {
  const match = /^(.*?)(\d+)(\D*)$/.exec(last.trim());
  if (!match) {
    return '';
  }
  const [, head, digits, tail] = match;
  return `${head}${String(BigInt(digits) + 1n).padStart(digits.length, '0')}${tail}`;
}

/** One line that says what is still missing; empty when nothing is. */
export function missingLine(needs: Array<[boolean, string]>): string {
  const missing = needs.filter(([ok]) => !ok).map(([, name]) => name);
  if (missing.length === 0) {
    return '';
  }
  const last = missing.pop();
  const list = missing.length ? `${missing.join(', ')} and ${last}` : last;
  return `Still needed: ${list}.`;
}

/** An invoice made here is a document only. It never adds a sale to the books. */
export const NOT_IN_RETURN =
  'This sale is not in your monthly return. Lemon reads sales from your store and marketplace files. Enter it there too, or give this invoice to your CA.';

/** Drop what this browser remembers about a business, after everything has been erased. */
export function forgetRememberedBusiness(): void {
  try {
    for (const key of Object.keys(window.localStorage)) {
      if (key.startsWith('lemon.invoice.') || key === 'lemon_notified_nudges') {
        window.localStorage.removeItem(key);
      }
    }
  } catch {
    // Private browsing can refuse storage; there is nothing remembered then.
  }
}

/** Where the last invoice number and the business address of a brand are remembered. */
export function invoiceMemoryKeys(brandId: string | undefined): {number: string; address: string} {
  const brandKey = brandId || 'default';
  return {
    number: `lemon.invoice.last-number.${brandKey}`,
    address: `lemon.invoice.address.${brandKey}`,
  };
}
