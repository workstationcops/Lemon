import{r,j as d}from"./vendor-react-CycvGi9z.js";import{V as b,a as m}from"./vendor-astryx-sIIdc6pq.js";const x=`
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
`;function f(n,a){return`<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>${`Tax invoice ${a.replace(/[^A-Za-z0-9/-]/g,"")}`}</title><style>${x}</style></head><body>${n}</body></html>`}function u({html:n,invoiceNo:a}){const o=r.useRef(null),[s,p]=r.useState(480),i=r.useCallback(()=>{var e,l;const t=(l=(e=o.current)==null?void 0:e.contentDocument)==null?void 0:l.body;t&&t.childElementCount>0&&p(t.offsetHeight+2)},[]);r.useEffect(()=>{const t=o.current;if(!t)return;const e=new ResizeObserver(i);return e.observe(t),()=>e.disconnect()},[i]);function c(){var e;const t=(e=o.current)==null?void 0:e.contentWindow;t==null||t.focus(),t==null||t.print()}return d.jsxs(b,{gap:2,children:[d.jsx("iframe",{ref:o,className:"lemon-invoice-frame",title:`Invoice ${a}`,sandbox:"allow-same-origin allow-modals",srcDoc:f(n,a),height:s,onLoad:i}),d.jsx(m,{label:"Print or save as PDF",variant:"primary",onClick:c})]})}export{u as I};
