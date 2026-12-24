/** Shared GST-native mail fetch period presets, payloads, and chat prompts. */

export type MailPeriodPreset =
  | 'filing_month'
  | 'this_month'
  | 'prev_month'
  | 'month'
  | 'quarter'
  | 'custom'
  | 'days_7'
  | 'days_30'
  | 'days_90';

export interface MailPeriodSelection {
  preset: MailPeriodPreset;
  specificMonth: string; // MMYYYY
  quarterKey: string; // e.g. "2026-Q3" (calendar year of quarter start + Q1..Q4 GST)
  dateFrom: string; // YYYY-MM-DD
  dateTo: string; // YYYY-MM-DD
}

export interface MailPeriodOption {
  value: MailPeriodPreset | string;
  label: string;
}

const SHORT_MONTHS = [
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

const FULL_MONTHS = [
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

function pad2(n: number): string {
  return String(n).padStart(2, '0');
}

function isoDate(year: number, month1: number, day: number): string {
  return `${year}-${pad2(month1)}-${pad2(day)}`;
}

function daysInMonth(year: number, month1: number): number {
  return new Date(year, month1, 0).getDate();
}

export function todayParts(now: Date = new Date()): {year: number; month: number; day: number} {
  return {year: now.getFullYear(), month: now.getMonth() + 1, day: now.getDate()};
}

export function toReturnPeriod(year: number, month1: number): string {
  return `${pad2(month1)}${year}`;
}

export function shiftMonth(year: number, month1: number, delta: number): {year: number; month: number} {
  const total = year * 12 + (month1 - 1) + delta;
  return {year: Math.floor(total / 12), month: (total % 12) + 1};
}

export function periodLabel(returnPeriod: string, full = false): string {
  if (!/^\d{6}$/.test(returnPeriod)) return returnPeriod;
  const month1 = Number(returnPeriod.slice(0, 2));
  const year = Number(returnPeriod.slice(2));
  const name = full ? FULL_MONTHS[month1 - 1] : SHORT_MONTHS[month1 - 1];
  return name ? `${name} ${year}` : returnPeriod;
}

/** GST filing month: matches backend month_to_file (<=20th -> previous month; >20th -> this month). */
export function currentFilingPeriod(now: Date = new Date()): string {
  const t = todayParts(now);
  if (t.day > 20) {
    return toReturnPeriod(t.year, t.month);
  }
  const prev = shiftMonth(t.year, t.month, -1);
  return toReturnPeriod(prev.year, prev.month);
}

export function previousMonthPeriod(now: Date = new Date()): string {
  const t = todayParts(now);
  const prev = shiftMonth(t.year, t.month, -1);
  return toReturnPeriod(prev.year, prev.month);
}

export function thisMonthPeriod(now: Date = new Date()): string {
  const t = todayParts(now);
  return toReturnPeriod(t.year, t.month);
}

export function recentMonthOptions(now: Date = new Date(), count = 12): MailPeriodOption[] {
  const t = todayParts(now);
  const options: MailPeriodOption[] = [];
  for (let i = 0; i < count; i += 1) {
    const m = shiftMonth(t.year, t.month, -i);
    const rp = toReturnPeriod(m.year, m.month);
    options.push({value: rp, label: periodLabel(rp, true)});
  }
  return options;
}

export interface GstQuarterInfo {
  key: string; // e.g. "FY26-27:Q3"
  quarter: 'Q1' | 'Q2' | 'Q3' | 'Q4';
  label: string;
  dateFrom: string;
  dateTo: string;
}

export function gstQuarterOptions(now: Date = new Date()): GstQuarterInfo[] {
  const t = todayParts(now);
  const currentFyStart = t.month >= 4 ? t.year : t.year - 1;
  const list: GstQuarterInfo[] = [];
  for (const fyStart of [currentFyStart, currentFyStart - 1]) {
    const fyShort = `FY${String(fyStart).slice(-2)}-${String(fyStart + 1).slice(-2)}`;
    const defs: Array<{q: 'Q1' | 'Q2' | 'Q3' | 'Q4'; label: string; y: number; m1: number; m2: number}> = [
      {q: 'Q1', label: `Q1 Apr–Jun ${fyStart} (${fyShort})`, y: fyStart, m1: 4, m2: 6},
      {q: 'Q2', label: `Q2 Jul–Sep ${fyStart} (${fyShort})`, y: fyStart, m1: 7, m2: 9},
      {q: 'Q3', label: `Q3 Oct–Dec ${fyStart} (${fyShort})`, y: fyStart, m1: 10, m2: 12},
      {q: 'Q4', label: `Q4 Jan–Mar ${fyStart + 1} (${fyShort})`, y: fyStart + 1, m1: 1, m2: 3},
    ];
    for (const d of defs) {
      const start = isoDate(d.y, d.m1, 1);
      const end = isoDate(d.y, d.m2, daysInMonth(d.y, d.m2));
      if (start <= isoDate(t.year, t.month, t.day)) {
        list.push({
          key: `${fyShort}:${d.q}`,
          quarter: d.q,
          label: d.label,
          dateFrom: start,
          dateTo: end,
        });
      }
    }
  }
  return list.sort((a, b) => (a.dateFrom < b.dateFrom ? 1 : -1));
}

export function currentQuarterKey(now: Date = new Date()): string {
  const options = gstQuarterOptions(now);
  return options[0]?.key || '';
}

export function mailPresetOptions(now: Date = new Date()): MailPeriodOption[] {
  const filing = currentFilingPeriod(now);
  const current = thisMonthPeriod(now);
  const prev = previousMonthPeriod(now);
  const second: MailPeriodOption =
    filing === current
      ? {value: 'prev_month', label: `${periodLabel(prev)} — previous month`}
      : {value: 'this_month', label: `${periodLabel(current)} — this month so far`};
  return [
    {
      value: 'filing_month',
      label:
        filing === current
          ? `${periodLabel(filing)} — current filing month`
          : `${periodLabel(filing)} — filing month`,
    },
    second,
    {value: 'month', label: 'Specific month'},
    {value: 'quarter', label: 'GST Quarter'},
    {value: 'custom', label: 'Custom date range'},
    {value: 'days_7', label: 'Last 7 days'},
    {value: 'days_30', label: 'Last 30 days'},
    {value: 'days_90', label: 'Last 90 days'},
  ];
}

export function defaultMailPeriodSelection(now: Date = new Date()): MailPeriodSelection {
  const filing = currentFilingPeriod(now);
  const t = todayParts(now);
  const month1 = Number(filing.slice(0, 2));
  const year = Number(filing.slice(2));
  return {
    preset: 'filing_month',
    specificMonth: filing,
    quarterKey: currentQuarterKey(now),
    dateFrom: isoDate(year, month1, 1),
    dateTo: isoDate(t.year, t.month, t.day),
  };
}

export function buildMailSyncPayload(
  selection: MailPeriodSelection,
  now: Date = new Date(),
): {
  payload: Record<string, string | number>;
  error?: string;
} {
  switch (selection.preset) {
    case 'filing_month':
      return {payload: {return_period: currentFilingPeriod(now)}};
    case 'this_month':
      return {payload: {return_period: thisMonthPeriod(now)}};
    case 'prev_month':
      return {payload: {return_period: previousMonthPeriod(now)}};
    case 'month':
      return {payload: {return_period: selection.specificMonth || currentFilingPeriod(now)}};
    case 'quarter': {
      const options = gstQuarterOptions(now);
      const picked = options.find((q) => q.key === selection.quarterKey) || options[0];
      if (!picked) {
        return {payload: {days_back: 90}};
      }
      return {payload: {date_from: picked.dateFrom, date_to: picked.dateTo}};
    }
    case 'custom': {
      if (!selection.dateFrom || !selection.dateTo) {
        return {payload: {}, error: 'Pick both a start date and an end date.'};
      }
      if (selection.dateFrom > selection.dateTo) {
        return {payload: {}, error: 'The start date must be on or before the end date.'};
      }
      return {payload: {date_from: selection.dateFrom, date_to: selection.dateTo}};
    }
    case 'days_7':
      return {payload: {days_back: 7}};
    case 'days_30':
      return {payload: {days_back: 30}};
    case 'days_90':
      return {payload: {days_back: 90}};
  }
}

export function formatChatFetchPrompt(
  selection: MailPeriodSelection,
  now: Date = new Date(),
): string {
  switch (selection.preset) {
    case 'filing_month':
      return `Fetch ${periodLabel(currentFilingPeriod(now), true)} GST bills from Gmail`;
    case 'this_month':
      return `Fetch ${periodLabel(thisMonthPeriod(now), true)} GST bills from Gmail`;
    case 'prev_month':
      return `Fetch ${periodLabel(previousMonthPeriod(now), true)} GST bills from Gmail`;
    case 'month':
      return `Fetch ${periodLabel(selection.specificMonth, true)} GST bills from Gmail`;
    case 'quarter': {
      const picked = gstQuarterOptions(now).find((q) => q.key === selection.quarterKey);
      return picked
        ? `Fetch bills from Gmail from ${picked.dateFrom} to ${picked.dateTo}`
        : 'Fetch this quarter bills from Gmail';
    }
    case 'custom':
      return `Fetch bills from Gmail from ${selection.dateFrom} to ${selection.dateTo}`;
    case 'days_7':
      return 'Fetch invoices from my Gmail from last 7 days';
    case 'days_30':
      return 'Fetch invoices from my Gmail from last 30 days';
    case 'days_90':
      return 'Fetch invoices from my Gmail from last 90 days';
  }
}
