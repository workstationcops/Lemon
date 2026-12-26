/** Lemon marks every answer. The mark is new after each change of the books. */
const HEADER = 'X-Lemon-Books';
export const BOOKS_CHANGED_EVENT = 'lemon-books-changed';

let latest = '';

export function latestBooksMark(): string {
  return latest;
}

export async function lemonFetch(path: string, init?: RequestInit): Promise<Response> {
  const res = await fetch(path, init);
  const mark = res.headers.get(HEADER) ?? '';
  if (mark && mark !== latest) {
    latest = mark;
    window.dispatchEvent(new Event(BOOKS_CHANGED_EVENT));
  }
  return res;
}
