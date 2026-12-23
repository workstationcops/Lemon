import {useCallback, useEffect, useRef, useState} from 'react';
import {Button} from '@astryxdesign/core/Button';
import {VStack} from '@astryxdesign/core/Stack';

// Styles for the invoice document the server builds. Screen rules stack the table on a phone;
// printing always uses the A4 table.
const INVOICE_CSS = `
:root { color-scheme: light; }
* { box-sizing: border-box; }
html, body { margin: 0; background: #fff; color: #111827; }
body { padding: 20px; font: 13px/1.45 -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Arial, sans-serif; overflow-wrap: anywhere; }
h3 { margin: 4px 0; font-size: 17px; }
p { margin: 2px 0; }
.r46-head, .r46-foot { display: flex; justify-content: space-between; gap: 24px; }
.r46-head { border-bottom: 2px solid #111827; padding-bottom: 12px; }
.r46-badge { font-size: 20px; font-weight: 700; }
.r46-meta { min-width: 220px; }
.r46-meta div, .r46-totals div { display: flex; justify-content: space-between; gap: 12px; }
.r46-meta span, .r46-totals span { color: #4b5563; }
.r46-buyer { padding: 12px 0; }
.r46-table { width: 100%; border-collapse: collapse; font-size: 11.5px; }
.r46-table th, .r46-table td { border: 1px solid #d1d5db; padding: 5px; text-align: left; vertical-align: top; }
.r46-table th { background: #f3f4f6; }
.r46-table .num { text-align: right; }
.r46-foot { margin-top: 14px; }
.r46-words { flex: 1; }
.r46-totals { min-width: 250px; }
.r46-totals .r46-grand { border-top: 2px solid #111827; margin-top: 6px; padding-top: 6px; font-size: 15px; }
@media screen and (max-width: 600px) {
  body { padding: 12px; }
  .r46-head, .r46-foot { flex-direction: column; gap: 12px; }
  .r46-meta, .r46-totals { min-width: 0; }
  .r46-table, .r46-table tbody, .r46-table tr, .r46-table td { display: block; width: 100%; }
  .r46-table thead { display: none; }
  .r46-table tr { border: 1px solid #d1d5db; margin-bottom: 8px; padding: 4px 0; }
  .r46-table td { display: flex; justify-content: space-between; gap: 12px; border: 0; padding: 2px 8px; }
  .r46-table td::before { content: attr(data-label); color: #4b5563; }
  .r46-table td[data-label="Item"] { display: block; }
  .r46-table td[data-label="Item"]::before { content: none; }
}
@page { size: A4; margin: 12mm; }
@media print {
  body { padding: 0; -webkit-print-color-adjust: exact; print-color-adjust: exact; }
  .r46-table tr, .r46-foot { break-inside: avoid; }
}
`;

function invoiceDocument(html: string, invoiceNo: string): string {
  const title = `Tax invoice ${invoiceNo.replace(/[^A-Za-z0-9/-]/g, '')}`;
  return `<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>${title}</title><style>${INVOICE_CSS}</style></head><body>${html}</body></html>`;
}

/** Shows the server's invoice on white paper, without running any script, and prints only it. */
export function InvoicePreviewFrame({html, invoiceNo}: {html: string; invoiceNo: string}) {
  const frameRef = useRef<HTMLIFrameElement>(null);
  const [height, setHeight] = useState(480);

  const fit = useCallback(() => {
    const body = frameRef.current?.contentDocument?.body;
    if (body && body.childElementCount > 0) {
      setHeight(body.offsetHeight + 2);
    }
  }, []);

  useEffect(() => {
    const frame = frameRef.current;
    if (!frame) {
      return undefined;
    }
    const observer = new ResizeObserver(fit);
    observer.observe(frame);
    return () => observer.disconnect();
  }, [fit]);

  function print() {
    const view = frameRef.current?.contentWindow;
    view?.focus();
    view?.print();
  }

  return (
    <VStack gap={2}>
      <iframe
        ref={frameRef}
        className="lemon-invoice-frame"
        title={`Invoice ${invoiceNo}`}
        sandbox="allow-same-origin allow-modals"
        srcDoc={invoiceDocument(html, invoiceNo)}
        height={height}
        onLoad={fit}
      />
      <Button label="Print or save as PDF" variant="primary" onClick={print} />
    </VStack>
  );
}
