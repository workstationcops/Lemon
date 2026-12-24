/**
 * The new value, with every part that did not change taken from the old one. A form that follows
 * such a part then keeps what the founder is typing while the figures around it refresh.
 */
export function keepSame<T>(old: unknown, next: T): T {
  if (Object.is(old, next)) {
    return next;
  }
  if (Array.isArray(old) && Array.isArray(next)) {
    // A list that lost its first card still has the same other cards, so match by id.
    const byId = new Map(old.map((item) => [idOf(item), item]));
    const merged = next.map((item, idx) => {
      const id = idOf(item);
      return keepSame(id ? byId.get(id) : old[idx], item);
    });
    const isSame = old.length === next.length && merged.every((item, idx) => item === old[idx]);
    return (isSame ? old : merged) as T;
  }
  if (!isPlain(old) || !isPlain(next)) {
    return next;
  }
  const keys = Object.keys(next);
  const merged = Object.fromEntries(keys.map((key) => [key, keepSame(old[key], next[key])]));
  const isSame =
    keys.length === Object.keys(old).length && keys.every((key) => merged[key] === old[key]);
  return (isSame ? old : merged) as T;
}

function idOf(item: unknown): string {
  return isPlain(item) ? String(item.id ?? item.bill_id ?? '') : '';
}

function isPlain(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}
