import {convertExcelToCsv} from './api';

/** The text of a CSV file, or of the sheet that holds the data in an Excel file. */
export async function readSpreadsheetAsCsv(file: File): Promise<{
  ok: boolean;
  csvText: string;
  sheetName?: string;
  sheetCount?: number;
  error?: string;
}> {
  if (!/\.(xlsx|xls)$/i.test(file.name)) {
    return {ok: true, csvText: await file.text()};
  }
  const res = await convertExcelToCsv(file);
  if (!res.ok || !res.data.csv_text) {
    return {
      ok: false,
      csvText: '',
      error: res.data.error || res.error || 'Lemon could not read this Excel file.',
    };
  }
  return {
    ok: true,
    csvText: res.data.csv_text,
    sheetName: res.data.sheet_name,
    sheetCount: res.data.sheet_count,
  };
}
