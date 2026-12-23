import {apiPost, triggerTextDownload} from './api';
import {formatMonth} from './constants';

export type CaFileFormat = 'tally_xml' | 'zoho_csv' | 'gstr2b_csv' | 'gstr3b_json';

/** The option's name is from Tally's own help pages. */
export const TALLY_IMPORT_HINT =
  'Tally: if this month was imported before, turn on "Overwrite voucher when a voucher with same ' +
  'GUID exists" in Tally\'s import settings. Then entries do not double.';

interface CaFile {
  filename?: string;
  content?: string;
  mime_type?: string;
  excluded_bill_notes?: string[];
  error?: string;
}

/** Downloads one month's file for the CA and returns the message for the founder. */
export async function downloadCaFile(
  format: CaFileFormat,
  returnPeriod: string,
): Promise<{body: string; type: 'info' | 'error'; isAutoHide: boolean}> {
  const res = await apiPost<CaFile>('/api/v1/export/ca-pack', {
    export_format: format,
    use_workspace_books: true,
    return_period: returnPeriod,
  });
  const {filename, content, mime_type: mimeType, error} = res.data;
  if (!res.ok || !content || !filename) {
    const body = error || res.error || 'Could not make this file. Please try again.';
    return {body, type: 'error', isAutoHide: false};
  }
  triggerTextDownload(filename, content, mimeType || 'text/plain');
  const body = `Downloaded ${filename} for ${formatMonth(returnPeriod)}.`;
  const leftOut = res.data.excluded_bill_notes?.length ?? 0;
  if (leftOut === 0) {
    return {body, type: 'info', isAutoHide: true};
  }
  const bills = leftOut === 1 ? '1 bill is' : `${leftOut} bills are`;
  return {
    body: `${body} ${bills} not in it yet. Finish them in To-Do, then download it again.`,
    type: 'info',
    isAutoHide: false,
  };
}
