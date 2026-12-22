import type {EntityType} from './types';

export const INDIAN_STATES = [
  {value: 'MH', label: 'Maharashtra (MH)'},
  {value: 'KA', label: 'Karnataka (KA)'},
  {value: 'DL', label: 'Delhi (DL)'},
  {value: 'GJ', label: 'Gujarat (GJ)'},
  {value: 'TN', label: 'Tamil Nadu (TN)'},
  {value: 'UP', label: 'Uttar Pradesh (UP)'},
  {value: 'HR', label: 'Haryana (HR)'},
  {value: 'WB', label: 'West Bengal (WB)'},
  {value: 'TS', label: 'Telangana (TS)'},
  {value: 'RJ', label: 'Rajasthan (RJ)'},
  {value: 'KL', label: 'Kerala (KL)'},
  {value: 'PB', label: 'Punjab (PB)'},
  {value: 'MP', label: 'Madhya Pradesh (MP)'},
  {value: 'AP', label: 'Andhra Pradesh (AP)'},
  {value: 'GA', label: 'Goa (GA)'},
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

const MONTH_SHORT_LABELS = [
  'Jan',
  'Feb',
  'Mar',
  'Apr',
  'May',
  'Jun',
  'Jul',
  'Aug',
  'Sep',
  'Oct',
  'Nov',
  'Dec',
];

export function getCurrentReturnPeriod(now = new Date()): string {
  const mm = String(now.getMonth() + 1).padStart(2, '0');
  const yyyy = String(now.getFullYear());
  return `${mm}${yyyy}`;
}

export function getDefaultRealReturnPeriod(): string {
  return getCurrentReturnPeriod();
}

export function isValidReturnPeriod(value: string): boolean {
  return /^(0[1-9]|1[0-2])\d{4}$/.test(value.trim());
}

export function formatReturnPeriodLabel(period: string): string {
  if (!isValidReturnPeriod(period)) {
    return '';
  }
  const monthIdx = Number.parseInt(period.slice(0, 2), 10) - 1;
  const year = period.slice(2);
  return `${MONTH_SHORT_LABELS[monthIdx] ?? ''} ${year}`;
}

export function buildFilingPeriodOptions(
  availablePeriods: string[] = [],
  activePeriod?: string,
): Array<{value: string; label: string; description: string}> {
  const now = new Date();
  const periods = new Set<string>();
  for (let offset = 0; offset < 12; offset += 1) {
    const candidate = new Date(now.getFullYear(), now.getMonth() - offset, 1);
    periods.add(getCurrentReturnPeriod(candidate));
  }
  const validAvailable = availablePeriods.filter((period) => isValidReturnPeriod(period));
  const availableSet = new Set(validAvailable.map((period) => period.trim()));
  for (const period of validAvailable) {
    periods.add(period.trim());
  }
  if (activePeriod && isValidReturnPeriod(activePeriod)) {
    periods.add(activePeriod.trim());
  }
  return [...periods]
    .sort((a, b) => {
      const keyA = Number(`${a.slice(2)}${a.slice(0, 2)}`);
      const keyB = Number(`${b.slice(2)}${b.slice(0, 2)}`);
      return keyB - keyA;
    })
    .map((period) => ({
      value: period,
      label: formatReturnPeriodLabel(period),
      description: availableSet.has(period) ? `${period} · Saved data` : period,
    }));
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
