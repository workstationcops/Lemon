/** What happened to one emailed file, in the words both sync lists use. */
const OUTCOME: Record<string, string> = {
  sales_found: 'Your sale, not added',
  not_read: 'Not read yet',
  skipped_duplicate: 'Already saved',
  skipped_other_month: 'Other month',
};
const ORDER = ['imported', 'sales_found', 'not_read', 'skipped_other_month'];

export function gmailOutcome(status?: string): string {
  return OUTCOME[status ?? ''] ?? 'Left out';
}

/** The bills first: they are what was asked for. */
export function billsFirst<T extends {status?: string}>(items: T[]): T[] {
  const rank = (item: T) => {
    const place = ORDER.indexOf(item.status ?? '');
    return place < 0 ? ORDER.length : place;
  };
  return [...items].sort((a, b) => rank(a) - rank(b));
}
