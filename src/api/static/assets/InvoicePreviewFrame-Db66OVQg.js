import{f as b}from"./index-CfWPhA19.js";import{r as l,j as c}from"./vendor-react-CycvGi9z.js";import{V as f,a as u}from"./vendor-astryx-BgzC-yI0.js";function x(e,t=2){const n=e.replace(/[₹,\s]/g,"");return new RegExp(`^\\d+(\\.\\d{1,${t}})?$`).test(n)?n:null}function v(e){return e!==null&&/[1-9]/.test(e)}function I(e,t=2){if(!(!e.trim()||x(e,t)!==null))return{type:"error",message:"Type a number only, for example 999 or 999.50."}}function j(e){const[t,n=""]=String(e||"0").split(".");return`${b(t)}.${`${n}00`.slice(0,2)}`}function k(e){const[t,n=""]=e.split("."),r=`${n}00`,a=`${t}${r.slice(0,2)}`.replace(/^0+(?=\d)/,""),i=r.slice(2).replace(/0+$/,"");return`${a}${i?`.${i}`:""}%`}function p(e,t){const[n,r=""]=e.split(".");return BigInt(n+`${r}${"0".repeat(t)}`.slice(0,t))}function S(e,t){return e.reduce((r,[a,i])=>r+p(a,3)*p(i,2),0n)>=BigInt(t)*100000n}function E(e){const t=/^(.*?)(\d+)(\D*)$/.exec(e.trim());if(!t)return"";const[,n,r,a]=t;return`${n}${String(BigInt(r)+1n).padStart(r.length,"0")}${a}`}function R(e){const t=e.filter(([a])=>!a).map(([,a])=>a);if(t.length===0)return"";const n=t.pop();return`Still needed: ${t.length?`${t.join(", ")} and ${n}`:n}.`}const z="This sale is not in your monthly return. Lemon reads sales from your store and marketplace files. Enter it there too, or give this invoice to your CA.";function N(e){const t=e||"default";return{number:`lemon.invoice.last-number.${t}`,address:`lemon.invoice.address.${t}`}}const g=`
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
`;function h(e,t){return`<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>${`Tax invoice ${t.replace(/[^A-Za-z0-9/-]/g,"")}`}</title><style>${g}</style></head><body>${e}</body></html>`}function C({html:e,invoiceNo:t}){const n=l.useRef(null),[r,a]=l.useState(480),i=l.useCallback(()=>{var s,d;const o=(d=(s=n.current)==null?void 0:s.contentDocument)==null?void 0:d.body;o&&o.childElementCount>0&&a(o.offsetHeight+2)},[]);l.useEffect(()=>{const o=n.current;if(!o)return;const s=new ResizeObserver(i);return s.observe(o),()=>s.disconnect()},[i]);function m(){var s;const o=(s=n.current)==null?void 0:s.contentWindow;o==null||o.focus(),o==null||o.print()}return c.jsxs(f,{gap:2,children:[c.jsx("iframe",{ref:n,className:"lemon-invoice-frame",title:`Invoice ${t}`,sandbox:"allow-same-origin allow-modals",srcDoc:h(e,t),height:r,onLoad:i}),c.jsx(u,{label:"Print or save as PDF",variant:"primary",onClick:m})]})}export{C as I,z as N,v as a,I as b,x as c,N as i,R as m,E as n,k as p,j as r,S as t};
