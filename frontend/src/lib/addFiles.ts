import {apiGet, apiPost, apiUpload} from './api';
import {isIgnoredSystemFile} from './folderIntake';

export type FileGroup = 'added' | 'check' | 'skipped';

export interface SortedFile {
  id: string;
  filename: string;
  /** What the file is, for example "Purchase bill". */
  label: string;
  state: string;
  group: FileGroup | '';
  summary: string;
  in_todo: boolean;
  bill_id: string;
  sheet_note: string;
}

export interface SortedBatch {
  batch_id: string;
  status: 'open' | 'running' | 'done';
  total: number;
  done: number;
  counts: Record<FileGroup, number>;
  todo_count: number;
  files: SortedFile[];
  /** Why nothing could be sorted. Empty when it went well. */
  error: string;
}

/** Larger than any bill or export. Nothing this big is sent, so a video never blocks a folder. */
const TOO_LARGE_BYTES = 60 * 1024 * 1024;
const SENT_TOGETHER_FILES = 20;
const SENT_TOGETHER_BYTES = 40 * 1024 * 1024;
const ASK_AGAIN_MS = 500;
const NO_ANSWER_LIMIT = 20;

export function countFiles(count: number): string {
  return `${count} ${count === 1 ? 'file' : 'files'}`;
}

function wait(ms: number): Promise<void> {
  return new Promise((resolve) => {
    window.setTimeout(resolve, ms);
  });
}

function inParts(files: File[]): File[][] {
  const parts: File[][] = [];
  let part: File[] = [];
  let bytes = 0;
  for (const file of files) {
    if (
      part.length > 0 &&
      (part.length >= SENT_TOGETHER_FILES || bytes + file.size > SENT_TOGETHER_BYTES)
    ) {
      parts.push(part);
      part = [];
      bytes = 0;
    }
    part.push(file);
    bytes += file.size;
  }
  return part.length > 0 ? [...parts, part] : parts;
}

function notSent(file: File, index: number): SortedFile {
  return {
    id: `large-${index}`,
    filename: file.name,
    label: 'Large file',
    state: 'done',
    group: 'check',
    summary: 'Larger than 60 MB, so Lemon did not open it. Add a smaller copy.',
    in_todo: false,
    bill_id: '',
    sheet_note: '',
  };
}

/**
 * Send files to Lemon and follow the sorting until it is done. Lemon looks inside every file, so
 * nothing is decided here from a file's name or ending.
 */
export async function addFiles(
  picked: File[],
  onProgress: (batch: SortedBatch) => void,
): Promise<SortedBatch> {
  const files = picked.filter((file) => !isIgnoredSystemFile(file));
  const small = files.filter((file) => file.size <= TOO_LARGE_BYTES);
  const large = files.filter((file) => file.size > TOO_LARGE_BYTES).map(notSent);
  let batch: SortedBatch = {
    batch_id: '',
    status: 'running',
    total: files.length,
    done: 0,
    counts: {added: 0, check: 0, skipped: 0},
    todo_count: 0,
    files: [],
    error: '',
  };

  function withLarge(answer: SortedBatch): SortedBatch {
    return {
      ...answer,
      error: '',
      total: answer.total + large.length,
      done: answer.done + large.length,
      counts: {...answer.counts, check: answer.counts.check + large.length},
      files: [...answer.files, ...large],
    };
  }

  function stopped(error: string | undefined): SortedBatch {
    return {...batch, status: 'done', error: error || 'Lemon could not add these files.'};
  }

  onProgress(batch);
  if (small.length === 0) {
    return withLarge({...batch, status: 'done', total: 0});
  }
  const created = await apiPost<SortedBatch>('/api/v1/intake/batches');
  if (!created.ok) {
    return stopped(created.error);
  }
  const address = `/api/v1/intake/batches/${created.data.batch_id}`;
  for (const part of inParts(small)) {
    const form = new FormData();
    for (const file of part) {
      form.append('files', file, file.name);
    }
    const sent = await apiUpload(`${address}/files`, form);
    if (!sent.ok) {
      return stopped(sent.error);
    }
  }
  const started = await apiPost<SortedBatch>(`${address}/run`);
  if (!started.ok) {
    return stopped(started.error);
  }
  let noAnswer = 0;
  for (;;) {
    const answer = await apiGet<SortedBatch>(address);
    if (answer.ok) {
      noAnswer = 0;
      batch = withLarge(answer.data);
      onProgress(batch);
      if (batch.status === 'done') {
        return batch;
      }
    } else {
      noAnswer += 1;
      if (answer.status === 404 || noAnswer >= NO_ANSWER_LIMIT) {
        return stopped(answer.error);
      }
    }
    await wait(ASK_AGAIN_MS);
  }
}

export interface UploadNotice {
  status: 'success' | 'warning' | 'error';
  message: string;
  /** Something waits for an answer in To-Do. */
  isInTodo: boolean;
}

/** The result in one line, for the chat and the popup. The colour follows Lemon's own result. */
export function describeUpload(batch: SortedBatch): UploadNotice {
  if (batch.error) {
    return {status: 'error', message: batch.error, isInTodo: false};
  }
  const isInTodo = batch.todo_count > 0;
  const status = batch.counts.check > 0 ? 'warning' : 'success';
  if (batch.files.length === 1) {
    const [file] = batch.files;
    return {status, message: `${file.filename}: ${file.summary}`, isInTodo};
  }
  const parts = [
    `${batch.counts.added} added`,
    batch.counts.check > 0
      ? `${batch.counts.check} ${batch.counts.check === 1 ? 'needs' : 'need'} a check`
      : '',
    batch.counts.skipped > 0 ? `${batch.counts.skipped} skipped` : '',
  ].filter(Boolean);
  return {status, message: `Sorted ${countFiles(batch.total)}: ${parts.join(', ')}.`, isInTodo};
}
