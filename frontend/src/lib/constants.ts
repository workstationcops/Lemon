import type {EntityType} from './types';

/** All 28 states and 8 union territories, by name. */
export const INDIAN_STATES = [
  {value: 'AN', label: 'Andaman and Nicobar Islands (AN)'},
  {value: 'AP', label: 'Andhra Pradesh (AP)'},
  {value: 'AR', label: 'Arunachal Pradesh (AR)'},
  {value: 'AS', label: 'Assam (AS)'},
  {value: 'BR', label: 'Bihar (BR)'},
  {value: 'CH', label: 'Chandigarh (CH)'},
  {value: 'CG', label: 'Chhattisgarh (CG)'},
  {value: 'DN', label: 'Dadra and Nagar Haveli and Daman and Diu (DN)'},
  {value: 'DL', label: 'Delhi (DL)'},
  {value: 'GA', label: 'Goa (GA)'},
  {value: 'GJ', label: 'Gujarat (GJ)'},
  {value: 'HR', label: 'Haryana (HR)'},
  {value: 'HP', label: 'Himachal Pradesh (HP)'},
  {value: 'JK', label: 'Jammu and Kashmir (JK)'},
  {value: 'JH', label: 'Jharkhand (JH)'},
  {value: 'KA', label: 'Karnataka (KA)'},
  {value: 'KL', label: 'Kerala (KL)'},
  {value: 'LA', label: 'Ladakh (LA)'},
  {value: 'LD', label: 'Lakshadweep (LD)'},
  {value: 'MP', label: 'Madhya Pradesh (MP)'},
  {value: 'MH', label: 'Maharashtra (MH)'},
  {value: 'MN', label: 'Manipur (MN)'},
  {value: 'ML', label: 'Meghalaya (ML)'},
  {value: 'MZ', label: 'Mizoram (MZ)'},
  {value: 'NL', label: 'Nagaland (NL)'},
  {value: 'OD', label: 'Odisha (OD)'},
  {value: 'PY', label: 'Puducherry (PY)'},
  {value: 'PB', label: 'Punjab (PB)'},
  {value: 'RJ', label: 'Rajasthan (RJ)'},
  {value: 'SK', label: 'Sikkim (SK)'},
  {value: 'TN', label: 'Tamil Nadu (TN)'},
  {value: 'TS', label: 'Telangana (TS)'},
  {value: 'TR', label: 'Tripura (TR)'},
  {value: 'UP', label: 'Uttar Pradesh (UP)'},
  {value: 'UK', label: 'Uttarakhand (UK)'},
  {value: 'WB', label: 'West Bengal (WB)'},
];

export const ENTITY_TYPE_OPTIONS: Array<{
  value: EntityType;
  label: string;
  description: string;
}> = [
  {
    value: 'proprietorship',
    label: 'Solo Founder (Sole Proprietorship)',
    description: 'Registered in your personal name — simplest setup, OTP filing.',
  },
  {
    value: 'partnership',
    label: 'Partnership Firm',
    description: 'Two or more partners sharing business ownership.',
  },
  {
    value: 'llp',
    label: 'LLP (Limited Liability Partnership)',
    description: 'Separate legal entity with annual filings and partner USB keys.',
  },
  {
    value: 'private_limited',
    label: 'Private Limited Company',
    description: 'Standard startup structure for raising funds and scaling.',
  },
  {
    value: 'opc',
    label: 'One Person Company (OPC)',
    description: 'Single-founder corporate company.',
  },
];

export const TURNOVER_PRESETS = [
  {value: '1200000.00', label: 'Under ₹20 Lakh (Just starting)'},
  {value: '5000000.00', label: '₹20 Lakh – ₹1.5 Crore'},
  {value: '15000000.00', label: '₹1.5 Crore – ₹5 Crore'},
  {value: '65000000.00', label: 'Over ₹5 Crore (High growth)'},
];

export function formatInr(raw: string | null | undefined): string {
  if (!raw) {
    return '₹0';
  }
  const trimmed = String(raw).trim();
  if (!trimmed) {
    return '₹0';
  }
  const neg = trimmed.startsWith('-');
  const unsigned = neg ? trimmed.slice(1) : trimmed;
  const parts = unsigned.split('.');
  const intPart = (parts[0] || '0').replace(/[^0-9]/g, '') || '0';
  const decRaw = (parts[1] || '').replace(/[^0-9]/g, '');
  const dec = decRaw.slice(0, 2);

  let grouped = intPart;
  if (intPart.length > 3) {
    const last3 = intPart.slice(-3);
    let rest = intPart.slice(0, -3);
    const chunks: string[] = [];
    while (rest.length > 2) {
      chunks.unshift(rest.slice(-2));
      rest = rest.slice(0, -2);
    }
    if (rest.length > 0) {
      chunks.unshift(rest);
    }
    grouped = `${chunks.join(',')},${last3}`;
  }
  const suffix = dec && dec !== '00' ? `.${dec.padEnd(2, '0')}` : '';
  return `${neg ? '-' : ''}₹${grouped}${suffix}`;
}

export function getStateLabel(code: string): string {
  return INDIAN_STATES.find((s) => s.value === code)?.label ?? code;
}

export function isCorporateEntity(entityType: EntityType): boolean {
  return entityType === 'private_limited' || entityType === 'llp' || entityType === 'opc';
}

function toPaise(raw: string | null | undefined): bigint {
  const s = (raw || '0').trim();
  if (!s) return 0n;
  const neg = s.startsWith('-');
  const abs = neg ? s.slice(1) : s;
  const [wholeRaw, fracRaw = ''] = abs.split('.');
  const whole = BigInt((wholeRaw || '0').replace(/[^0-9]/g, '') || '0');
  const fracPadded = (fracRaw.replace(/[^0-9]/g, '') + '00').slice(0, 2);
  const paise = whole * 100n + BigInt(fracPadded);
  return neg ? -paise : paise;
}

export function addMoneyStrings(values: Array<string | null | undefined>): string {
  let total = 0n;
  for (const v of values) {
    total += toPaise(v);
  }
  const neg = total < 0n;
  const abs = neg ? -total : total;
  const whole = abs / 100n;
  const rem = (abs % 100n).toString().padStart(2, '0');
  return `${neg ? '-' : ''}${whole.toString()}.${rem}`;
}

export function formatPctFromRate(rateStr: string | null | undefined): string {
  const paise = toPaise(rateStr);
  return `${paise.toString()}%`;
}

const MONTH_NAMES = [
  'January',
  'February',
  'March',
  'April',
  'May',
  'June',
  'July',
  'August',
  'September',
  'October',
  'November',
  'December',
];

export function getCurrentReturnPeriod(now = new Date()): string {
  const mm = String(now.getMonth() + 1).padStart(2, '0');
  const yyyy = String(now.getFullYear());
  return `${mm}${yyyy}`;
}

/** The month to file now: the one before until the 20th (GSTR-3B due date), then this one. */
export function getFilingPeriod(now = new Date()): string {
  const monthsBack = now.getDate() <= 20 ? 1 : 0;
  return getCurrentReturnPeriod(new Date(now.getFullYear(), now.getMonth() - monthsBack, 1));
}

/** The financial year that ended last: "FY 2025-26" until March 2027. */
export function getLastFinancialYear(now = new Date()): string {
  const start = now.getFullYear() - (now.getMonth() >= 3 ? 1 : 2);
  return `FY ${start}-${String(start + 1).slice(-2)}`;
}

export function isValidReturnPeriod(value: string): boolean {
  return /^(0[1-9]|1[0-2])\d{4}$/.test(value.trim());
}

/** Month and year in words for an MMYYYY value; empty text for a wrong value. */
export function formatMonth(period: string): string {
  if (!isValidReturnPeriod(period)) {
    return '';
  }
  const clean = period.trim();
  return `${MONTH_NAMES[Number.parseInt(clean.slice(0, 2), 10) - 1]} ${clean.slice(2)}`;
}

/** The last 18 months plus the months that have data, newest first. */
export function monthOptions(available: string[]): Array<{value: string; label: string}> {
  const now = new Date();
  const periods = new Set<string>();
  for (let offset = 0; offset < 18; offset += 1) {
    periods.add(getCurrentReturnPeriod(new Date(now.getFullYear(), now.getMonth() - offset, 1)));
  }
  for (const period of available) {
    if (isValidReturnPeriod(period)) {
      periods.add(period.trim());
    }
  }
  const sortKey = (p: string) => `${p.slice(2)}${p.slice(0, 2)}`;
  return [...periods]
    .sort((a, b) => sortKey(b).localeCompare(sortKey(a)))
    .map((value) => ({value, label: formatMonth(value)}));
}

export function buildFilingPeriodOptions(
  availablePeriods: string[] = [],
  activePeriod = '',
): Array<{value: string; label: string; description: string}> {
  const saved = new Set(availablePeriods.map((period) => period.trim()));
  return monthOptions([...availablePeriods, activePeriod]).map((option) => ({
    ...option,
    description: saved.has(option.value) ? 'Saved data' : '',
  }));
}

/** The day in India of a saved time: "24 Dec". */
export function formatIndiaDay(timestamp: string): string {
  const moment = new Date(timestamp);
  return Number.isNaN(moment.getTime())
    ? ''
    : moment.toLocaleDateString('en-IN', {
        day: 'numeric',
        month: 'short',
        timeZone: 'Asia/Kolkata',
      });
}

/** "2026-12-05" -> "5 Dec 2026"; other text is returned unchanged. */
export function formatDay(isoDate: string | null | undefined): string {
  const match = /^(\d{4})-(\d{2})-(\d{2})/.exec((isoDate || '').trim());
  const month = match ? MONTH_NAMES[Number.parseInt(match[2], 10) - 1] : undefined;
  if (!match || !month) {
    return isoDate || '';
  }
  return `${Number.parseInt(match[3], 10)} ${month.slice(0, 3)} ${match[1]}`;
}

/** The month a day belongs to, as the menu keeps it: month first, then the year. */
export function monthOfDay(isoDate: string | null | undefined): string {
  const match = /^(\d{4})-(\d{2})-\d{2}/.exec((isoDate || '').trim());
  return match ? `${match[2]}${match[1]}` : '';
}

/** A saved moment as "5 Dec 2026, 5:16 pm" in the time of this computer. */
export function formatMoment(isoTime: string): string {
  return new Date(isoTime).toLocaleString('en-IN', {dateStyle: 'medium', timeStyle: 'short'});
}

/** "Rs 1000.00 by 2026-12-05" -> "₹1,000 by 5 Dec 2026", like the rest of the screen. */
export function readableSentence(text: string): string {
  return text
    .replace(
      /\bRs\.?\s?(-?)(\d[\d,]*)(\.\d+)?/g,
      (_match, sign: string, whole: string, decimals: string | undefined) =>
        `${sign}${formatInr(whole)}${decimals && decimals !== '.00' ? decimals : ''}`,
    )
    .replace(/(?<![\w/-])\d{4}-\d{2}-\d{2}(?![\w/-])/g, formatDay);
}

/** Keeps the line breaks of a chat answer: Markdown alone joins a line with the list above it. */
export function answerMarkdown(text: string): string {
  let isInCode = false;
  let lineAbove = '';
  const lines = text.split('\n').map((line) => {
    const isFence = line.trimStart().startsWith('```');
    const isPlain = /^(?!(?:[-*•]|\d+[.)])\s|[|>#])\S/.test(line);
    const needsGap = isPlain && !isFence && !isInCode && lineAbove.trim() !== '';
    if (isFence) {
      isInCode = !isInCode;
    }
    lineAbove = line;
    return needsGap ? `\n${line}` : line;
  });
  return lines.join('\n');
}

/** Removes internal codes such as "[BAD_VALUE]" or "EMPTY_DATA:" from a server sentence. */
export function plainText(text: string | null | undefined): string {
  return (text || '')
    .replace(/\[[A-Z0-9]+(?:_[A-Z0-9]+)+\]\s*/g, '')
    .replace(/\b[A-Z0-9]+(?:_[A-Z0-9]+)+:\s*/g, '')
    .trim();
}

export function getTodayIsoDate(): string {
  const now = new Date();
  const yyyy = String(now.getFullYear());
  const mm = String(now.getMonth() + 1).padStart(2, '0');
  const dd = String(now.getDate()).padStart(2, '0');
  return `${yyyy}-${mm}-${dd}`;
}

/** Window event sent after Lemon agreed to close; main.tsx then shows the closed screen. */
export const LEMON_CLOSED_EVENT = 'lemon:closed';
