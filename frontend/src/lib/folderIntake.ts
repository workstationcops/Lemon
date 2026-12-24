export const MAX_BATCH_FILES = 100;

export const ACCEPTED_UPLOAD_EXTENSIONS =
  '.pdf,.png,.jpg,.jpeg,.webp,.txt,.csv,.tsv,.xlsx,.xls,.json';

const SUPPORTED_EXT_RE = /\.(pdf|png|jpg|jpeg|webp|txt|csv|tsv|xlsx|xls|json)$/i;

interface FileSystemEntryLike {
  isFile: boolean;
  isDirectory: boolean;
  name: string;
  fullPath?: string;
  file?: (success: (file: File) => void, error?: (err: unknown) => void) => void;
  createReader?: () => {
    readEntries: (
      success: (entries: FileSystemEntryLike[]) => void,
      error?: (err: unknown) => void,
    ) => void;
  };
}

interface DataTransferItemWithEntry {
  webkitGetAsEntry?: () => FileSystemEntryLike | null;
}

export function isIgnoredSystemFile(file: File): boolean {
  const name = file.name.trim();
  const low = name.toLowerCase();
  const path = ((file as File & {webkitRelativePath?: string}).webkitRelativePath || '').toLowerCase();
  if (!name || low === '.ds_store' || low === 'thumbs.db' || low === 'desktop.ini') {
    return true;
  }
  if (name.startsWith('~$') || low.startsWith('._')) {
    return true;
  }
  if (path.includes('__macosx/') || path.startsWith('__macosx/')) {
    return true;
  }
  return false;
}

export function isSupportedBatchFile(file: File): boolean {
  return SUPPORTED_EXT_RE.test(file.name.trim());
}

export interface BatchFilterResult {
  supported: File[];
  skipped: File[];
  truncatedCount: number;
}

export function filterSupportedBatchFiles(files: File[]): BatchFilterResult {
  const supported: File[] = [];
  const skipped: File[] = [];
  for (const file of files) {
    if (isIgnoredSystemFile(file)) {
      continue;
    }
    if (isSupportedBatchFile(file)) {
      supported.push(file);
    } else {
      skipped.push(file);
    }
  }
  const truncatedCount = Math.max(0, supported.length - MAX_BATCH_FILES);
  return {
    supported: supported.slice(0, MAX_BATCH_FILES),
    skipped,
    truncatedCount,
  };
}

async function readEntryFile(entry: FileSystemEntryLike): Promise<File | null> {
  if (!entry.file) {
    return null;
  }
  return new Promise((resolve) => {
    entry.file?.(
      (f) => resolve(f),
      () => resolve(null),
    );
  });
}

async function readDirectoryAllEntries(entry: FileSystemEntryLike): Promise<FileSystemEntryLike[]> {
  if (!entry.createReader) {
    return [];
  }
  const reader = entry.createReader();
  const all: FileSystemEntryLike[] = [];
  while (all.length < MAX_BATCH_FILES * 3) {
    const batch = await new Promise<FileSystemEntryLike[]>((resolve) => {
      reader.readEntries(
        (entries) => resolve(entries),
        () => resolve([]),
      );
    });
    if (batch.length === 0) {
      break;
    }
    all.push(...batch);
  }
  return all;
}

async function collectFromEntry(entry: FileSystemEntryLike, out: File[]): Promise<void> {
  if (out.length >= MAX_BATCH_FILES * 2) {
    return;
  }
  const lowerPath = (entry.fullPath || entry.name || '').toLowerCase();
  if (lowerPath.includes('__macosx')) {
    return;
  }
  if (entry.isFile) {
    const file = await readEntryFile(entry);
    if (file && !isIgnoredSystemFile(file)) {
      out.push(file);
    }
    return;
  }
  if (entry.isDirectory) {
    const children = await readDirectoryAllEntries(entry);
    for (const child of children) {
      await collectFromEntry(child, out);
      if (out.length >= MAX_BATCH_FILES * 2) {
        break;
      }
    }
  }
}

/** Extract files recursively when folders are dropped via drag-and-drop. */
export async function extractDroppedFiles(dataTransfer: DataTransfer): Promise<File[]> {
  const items = dataTransfer.items;
  if (items && items.length > 0) {
    const collected: File[] = [];
    let usedEntries = false;
    const entries: FileSystemEntryLike[] = [];
    for (let i = 0; i < items.length; i += 1) {
      const item = items[i] as DataTransferItemWithEntry;
      const entry = typeof item.webkitGetAsEntry === 'function' ? item.webkitGetAsEntry() : null;
      if (entry) {
        usedEntries = true;
        entries.push(entry);
      }
    }
    if (usedEntries) {
      for (const entry of entries) {
        await collectFromEntry(entry, collected);
      }
      if (collected.length > 0) {
        return collected;
      }
    }
  }
  return Array.from(dataTransfer.files || []).filter((f) => !isIgnoredSystemFile(f));
}
