"""Tests for the Make it Super Easy & Fast upgrade pack.

Covers:
1. Pure OOXML Excel (.xlsx) reader: shared strings, rich text, inline strings,
   exact Decimal formatting, IEEE-754 noise cleanup, scientific-notation UTR/AWB
   preservation, 1900 & 1904 date/datetime serials, sparse cell gaps, multi-sheet
   auto-pick, zip-bomb rejection, legacy .xls / encrypted / corrupt / empty guards.
2. API end-to-end:
   - POST /api/v1/files/spreadsheet-to-csv (Shopify, Amazon, Bank, .xls/corrupt 422)
   - POST /api/v1/banking/upload-csv (direct HDFC .xlsx & legacy .xls 422)
   - Manual bill entry (cash receipt + Nov-dated GST bill without period override)
   - Editing an already-auto_verified bill + persisted edit history + company isolation
   - Bulk clean approval (clean_approvable flags + POST /approve-clean safety guards)
3. Static built bundle smoke check for the new routes and lazy dialogs.
"""

from __future__ import annotations

import csv
import io
import tempfile
import unittest
import zipfile
from pathlib import Path

from fastapi.testclient import TestClient

from src.api.main import app, set_workspace_store
from src.db.store import WorkspaceStore
from src.ingest.excel_xlsx import (
    ExcelParseError,
    MAX_XLSX_UNCOMPRESSED_BYTES,
    xlsx_bytes_to_csv_text,
)

BRAND_GSTIN = "27AABCL1234C1Z4"
MH_VENDOR_GSTIN = "27AABCP3322K1ZI"
TODAY_PROFILE = {
    "brand_name": "Lemon UX Test Brand",
    "brand_gstin": BRAND_GSTIN,
    "brand_state": "MH",
}


def _col_letter(index: int) -> str:
    chars: list[str] = []
    n = index + 1
    while n > 0:
        n, rem = divmod(n - 1, 26)
        chars.append(chr(ord("A") + rem))
    return "".join(reversed(chars))


def _xml_escape(text: str) -> str:
    return (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def _build_xlsx(
    sheets: list[tuple[str, list[list[object]]]],
    *,
    date1904: bool = False,
    use_shared_strings: bool = True,
    rich_text_values: set[str] | None = None,
    inline_string_cells: set[tuple[int, int, int]] | None = None,
    date_styles: dict[tuple[int, int, int], int] | None = None,
    extra_entries: dict[str, bytes] | None = None,
    custom_num_fmt_xml: str = "",
) -> bytes:
    """Build a minimal valid OOXML .xlsx workbook purely in memory.

    Each cell value can be:
    - None (omitted to simulate sparse cells)
    - ("n", "123.45") raw XML numeric <v> string
    - ("n", "46361", style_idx) raw numeric with style index
    - str / int / bool
    """
    shared: list[str] = []
    shared_idx: dict[str, int] = {}
    rich_set = rich_text_values or set()
    inline_set = inline_string_cells or set()
    style_map = date_styles or {}

    def _add_shared(text: str) -> int:
        if text not in shared_idx:
            shared_idx[text] = len(shared)
            shared.append(text)
        return shared_idx[text]

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        content_types = [
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">',
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>',
            '<Default Extension="xml" ContentType="application/xml"/>',
            '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>',
            '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>',
        ]
        if use_shared_strings:
            content_types.append(
                '<Override PartName="/xl/sharedStrings.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sharedStrings+xml"/>'
            )
        for i in range(1, len(sheets) + 1):
            content_types.append(
                f'<Override PartName="/xl/worksheets/sheet{i}.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
            )
        content_types.append("</Types>")
        zf.writestr("[Content_Types].xml", "".join(content_types))

        zf.writestr(
            "_rels/.rels",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
            "</Relationships>",
        )

        wb_props = '<workbookPr date1904="1"/>' if date1904 else '<workbookPr date1904="0"/>'
        sheet_xml_entries = [
            f'<sheet name="{_xml_escape(name)}" sheetId="{i}" r:id="rId{i}"/>'
            for i, (name, _) in enumerate(sheets, start=1)
        ]
        zf.writestr(
            "xl/workbook.xml",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            f"{wb_props}<sheets>{''.join(sheet_xml_entries)}</sheets></workbook>",
        )

        wb_rels = [
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">',
        ]
        for i in range(1, len(sheets) + 1):
            wb_rels.append(
                f'<Relationship Id="rId{i}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet{i}.xml"/>'
            )
        next_rid = len(sheets) + 1
        wb_rels.append(
            f'<Relationship Id="rId{next_rid}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
        )
        if use_shared_strings:
            wb_rels.append(
                f'<Relationship Id="rId{next_rid + 1}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/sharedStrings" Target="sharedStrings.xml"/>'
            )
        wb_rels.append("</Relationships>")
        zf.writestr("xl/_rels/workbook.xml.rels", "".join(wb_rels))

        # style 0: general, style 1: builtin date numFmtId=14, style 2: datetime numFmtId=22
        styles_xml = custom_num_fmt_xml or (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            '<numFmts count="1"><numFmt numFmtId="164" formatCode="dd/mm/yyyy"/></numFmts>'
            '<cellXfs count="4">'
            '<xf numFmtId="0"/>'
            '<xf numFmtId="14"/>'
            '<xf numFmtId="22"/>'
            '<xf numFmtId="164"/>'
            "</cellXfs></styleSheet>"
        )
        zf.writestr("xl/styles.xml", styles_xml)

        for s_idx, (_, rows) in enumerate(sheets):
            ws_parts = [
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
                '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">',
                "<sheetData>",
            ]
            for r_idx, row in enumerate(rows):
                ws_parts.append(f'<row r="{r_idx + 1}">')
                for c_idx, cell in enumerate(row):
                    if cell is None:
                        continue
                    ref = f"{_col_letter(c_idx)}{r_idx + 1}"
                    s_attr = ""
                    if (s_idx, r_idx, c_idx) in style_map:
                        s_attr = f' s="{style_map[(s_idx, r_idx, c_idx)]}"'
                    if isinstance(cell, tuple) and cell[0] == "n":
                        val_str = str(cell[1])
                        if len(cell) >= 3:
                            s_attr = f' s="{cell[2]}"'
                        ws_parts.append(f'<c r="{ref}"{s_attr}><v>{_xml_escape(val_str)}</v></c>')
                    elif isinstance(cell, bool):
                        ws_parts.append(
                            f'<c r="{ref}" t="b"{s_attr}><v>{"1" if cell else "0"}</v></c>'
                        )
                    elif isinstance(cell, int):
                        ws_parts.append(f'<c r="{ref}"{s_attr}><v>{cell}</v></c>')
                    else:
                        text = str(cell)
                        if (s_idx, r_idx, c_idx) in inline_set or not use_shared_strings:
                            ws_parts.append(
                                f'<c r="{ref}" t="inlineStr"{s_attr}><is><t xml:space="preserve">{_xml_escape(text)}</t></is></c>'
                            )
                        else:
                            sid = _add_shared(text)
                            ws_parts.append(f'<c r="{ref}" t="s"{s_attr}><v>{sid}</v></c>')
                ws_parts.append("</row>")
            ws_parts.append("</sheetData></worksheet>")
            zf.writestr(f"xl/worksheets/sheet{s_idx + 1}.xml", "".join(ws_parts))

        if use_shared_strings:
            ss_parts = [
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
                f'<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" count="{len(shared)}" uniqueCount="{len(shared)}">',
            ]
            for text in shared:
                if text in rich_set and len(text) >= 4:
                    mid = len(text) // 2
                    ss_parts.append(
                        "<si>"
                        f'<r><t xml:space="preserve">{_xml_escape(text[:mid])}</t></r>'
                        f'<r><t xml:space="preserve">{_xml_escape(text[mid:])}</t></r>'
                        "</si>"
                    )
                else:
                    ss_parts.append(f'<si><t xml:space="preserve">{_xml_escape(text)}</t></si>')
            ss_parts.append("</sst>")
            zf.writestr("xl/sharedStrings.xml", "".join(ss_parts))

        if extra_entries:
            for name, payload in extra_entries.items():
                zf.writestr(name, payload)
    return buf.getvalue()


def _parse_csv(text: str) -> list[list[str]]:
    return list(csv.reader(io.StringIO(text)))


def _bill_draft(
    *,
    bill_id: str,
    vendor_name: str,
    invoice_no: str,
    invoice_date: str,
    taxable_value: str,
    cgst: str = "0.00",
    sgst: str = "0.00",
    igst: str = "0.00",
    total_amount: str,
    vendor_gstin: str = "",
    hsn_or_sac: str = "",
    description: str = "",
    currency: str = "INR",
    usd_amount: str = "0.00",
    fx_rate: str = "0.00",
    fx_rate_source: str = "",
    confidence: str = "0.98",
    claim_credit: bool = True,
    source: str = "manual_entry",
    extractor_mode: str = "manual_entry",
    ai_note: str = "",
    tax_classifier_reason: str = "",
    tax_classifier_needs_review: bool = False,
    founder_approved: bool = False,
) -> dict[str, object]:
    return {
        "bill_id": bill_id,
        "source": source,
        "extractor_mode": extractor_mode,
        "vendor_name": vendor_name,
        "vendor_gstin": vendor_gstin,
        "invoice_no": invoice_no,
        "invoice_date": invoice_date,
        "hsn_or_sac": hsn_or_sac,
        "description": description,
        "currency": currency,
        "usd_amount": usd_amount,
        "fx_rate": fx_rate,
        "fx_rate_source": fx_rate_source,
        "taxable_value": taxable_value,
        "cgst": cgst,
        "sgst": sgst,
        "igst": igst,
        "total_amount": total_amount,
        "claim_credit": claim_credit,
        "confidence": confidence,
        "ai_note": ai_note,
        "tax_classifier_reason": tax_classifier_reason,
        "tax_classifier_needs_review": tax_classifier_needs_review,
        "founder_approved": founder_approved,
    }


class TestExcelXlsxReader(unittest.TestCase):
    def test_shared_rich_inline_decimal_dates_and_sparse_cells(self) -> None:
        # 1900 Excel serial 46361 -> 2026-12-05
        # 1900 Excel datetime serial 46361.5 -> 2026-12-05 12:00:00
        xlsx = _build_xlsx(
            [
                (
                    "Orders",
                    [
                        ["Name", "Rich Note", "Inline", "Amount", "UTR", "Date", "Timestamp"],
                        [
                            "#1001",
                            "Cotton Kurta",
                            "InlineVal",
                            ("n", "123.45000000000002"),
                            ("n", "1.23456789012E+11"),
                            ("n", "46361", 1),
                            ("n", "46361.5", 2),
                        ],
                        [
                            "#1002",
                            None,
                            None,
                            ("n", "99.90"),
                            None,
                            ("n", "46362", 3),
                            None,
                        ],
                    ],
                )
            ],
            rich_text_values={"Cotton Kurta"},
            inline_string_cells={(0, 1, 2)},
        )
        res = xlsx_bytes_to_csv_text(xlsx)
        rows = _parse_csv(res.csv_text)
        self.assertEqual(res.sheet_name, "Orders")
        self.assertEqual(res.row_count, 3)
        self.assertEqual(rows[1][1], "Cotton Kurta")
        self.assertEqual(rows[1][2], "InlineVal")
        self.assertEqual(rows[1][3], "123.45")
        self.assertEqual(rows[1][4], "123456789012")
        self.assertEqual(rows[1][5], "2026-12-05")
        self.assertEqual(rows[1][6], "2026-12-05 12:00:00")
        # Sparse row keeps middle columns blank and puts amount in col 3
        self.assertEqual(rows[2][0], "#1002")
        self.assertEqual(rows[2][1], "")
        self.assertEqual(rows[2][2], "")
        self.assertEqual(rows[2][3], "99.9")
        self.assertEqual(rows[2][4], "")
        self.assertEqual(rows[2][5], "2026-12-06")

    def test_1904_mac_date_system(self) -> None:
        # Under 1904 epoch (1904-01-01): 2026-12-05 is 44899 days after 1904-01-01
        xlsx = _build_xlsx(
            [("Sheet1", [["Date", "Amount"], [("n", "44899", 1), ("n", "500")]])],
            date1904=True,
        )
        rows = _parse_csv(xlsx_bytes_to_csv_text(xlsx).csv_text)
        self.assertEqual(rows[1][0], "2026-12-05")
        self.assertEqual(rows[1][1], "500")

    def test_multisheet_autopicks_transactions_over_summary(self) -> None:
        xlsx = _build_xlsx(
            [
                ("Summary", [["Account Statement"], ["Generated on 2026-12-20"]]),
                (
                    "Transactions",
                    [
                        ["Date", "Narration", "Chq./Ref.No.", "Value Dt", "Withdrawal Amt.", "Deposit Amt.", "Closing Balance"],
                        ["05/12/2026", "NEFT RAZORPAY PAYOUT", "UTR111222333", "05/12/2026", "", ("n", "25000.00"), ("n", "125000.00")],
                        ["06/12/2026", "UPI VENDOR PAY", "UTR111222444", "06/12/2026", ("n", "5000.00"), "", ("n", "120000.00")],
                    ],
                ),
            ]
        )
        res = xlsx_bytes_to_csv_text(xlsx)
        self.assertEqual(res.sheet_name, "Transactions")
        self.assertEqual(res.sheet_names, ("Summary", "Transactions"))
        self.assertEqual(res.row_count, 3)

    def test_error_guards(self) -> None:
        ole2 = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 64
        with self.assertRaises(ExcelParseError) as ctx:
            xlsx_bytes_to_csv_text(ole2)
        self.assertEqual(ctx.exception.code, "LEGACY_XLS_UNSUPPORTED")

        encrypted = _build_xlsx(
            [("Sheet1", [["A"], ["1"]])],
            extra_entries={"EncryptedPackage": b"secret"},
        )
        with self.assertRaises(ExcelParseError) as ctx_enc:
            xlsx_bytes_to_csv_text(encrypted)
        self.assertEqual(ctx_enc.exception.code, "PASSWORD_PROTECTED_XLSX")

        with self.assertRaises(ExcelParseError) as ctx_corrupt:
            xlsx_bytes_to_csv_text(b"not a zip file at all")
        self.assertEqual(ctx_corrupt.exception.code, "CORRUPT_XLSX")

        empty_xlsx = _build_xlsx([("Empty", [])])
        with self.assertRaises(ExcelParseError) as ctx_empty:
            xlsx_bytes_to_csv_text(empty_xlsx)
        self.assertEqual(ctx_empty.exception.code, "NO_DATA_SHEET")

        # Zip-bomb guard (compressible zeros exceeding MAX_XLSX_UNCOMPRESSED_BYTES)
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("xl/workbook.xml", b"0" * (MAX_XLSX_UNCOMPRESSED_BYTES + 1024))
        with self.assertRaises(ExcelParseError) as ctx_bomb:
            xlsx_bytes_to_csv_text(buf.getvalue())
        self.assertEqual(ctx_bomb.exception.code, "ZIP_BOMB")


class TestUxFrictionApiFlows(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = WorkspaceStore(Path(self._tmp.name) / "ux_pack.db")
        set_workspace_store(self.store)
        self.client = TestClient(app)
        resp = self.client.post("/api/v1/workspace/profile", json=TODAY_PROFILE)
        self.assertEqual(resp.status_code, 200, resp.text)

    def tearDown(self) -> None:
        set_workspace_store(None)
        self._tmp.cleanup()

    def test_spreadsheet_to_csv_endpoint_and_bank_xlsx_upload(self) -> None:
        shopify_xlsx = _build_xlsx(
            [
                (
                    "Shopify",
                    [
                        ["Name", "Financial Status", "Paid at", "Lineitem name", "Lineitem price", "Total"],
                        ["#SHP1", "paid", ("n", "46361", 1), "Tee", ("n", "999.00"), ("n", "999.00")],
                    ],
                )
            ]
        )
        r_shp = self.client.post(
            "/api/v1/files/spreadsheet-to-csv",
            files={
                "file": (
                    "shopify.xlsx",
                    shopify_xlsx,
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                )
            },
        )
        self.assertEqual(r_shp.status_code, 200, r_shp.text)
        body = r_shp.json()
        self.assertEqual(body["sheet_name"], "Shopify")
        self.assertEqual(body["row_count"], 2)
        self.assertIn("#SHP1", body["csv_text"])

        amazon_xlsx = _build_xlsx(
            [
                (
                    "MTR",
                    [
                        ["Invoice Date", "Transaction Type", "Tax Exclusive Gross", "Ship To State"],
                        ["2026-12-05", "Shipment", ("n", "1200.00"), "MAHARASHTRA"],
                    ],
                )
            ]
        )
        r_amz = self.client.post(
            "/api/v1/files/spreadsheet-to-csv",
            files={"file": ("amazon.xlsx", amazon_xlsx, "application/octet-stream")},
        )
        self.assertEqual(r_amz.status_code, 200, r_amz.text)
        self.assertIn("1200", r_amz.json()["csv_text"])

        hdfc_xlsx = _build_xlsx(
            [
                (
                    "Transactions",
                    [
                        ["Date", "Narration", "Chq./Ref.No.", "Value Dt", "Withdrawal Amt.", "Deposit Amt.", "Closing Balance"],
                        ["05/12/2026", "NEFT RAZORPAY SETTLEMENT", "HDFCN26120501", "05/12/2026", "", ("n", "15000.00"), ("n", "115000.00")],
                    ],
                )
            ]
        )
        r_bank_conv = self.client.post(
            "/api/v1/files/spreadsheet-to-csv",
            files={"file": ("hdfc.xlsx", hdfc_xlsx, "application/octet-stream")},
        )
        self.assertEqual(r_bank_conv.status_code, 200, r_bank_conv.text)

        r_bank_up = self.client.post(
            "/api/v1/banking/upload-csv",
            data={"brand_name": "Lemon UX Test Brand", "bank_name": "HDFC Bank", "opening_balance": "100000.00"},
            files={
                "file": (
                    "hdfc.xlsx",
                    hdfc_xlsx,
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                )
            },
        )
        self.assertIn(r_bank_up.status_code, (200, 422), r_bank_up.text)
        bank_res = r_bank_up.json()["result"]
        self.assertEqual(bank_res["rows_processed"], 1)
        self.assertTrue(bank_res["books_balanced"])
        self.assertEqual(bank_res["computed_closing_balance"], "115000.00")

        # Legacy .xls and corrupt .xlsx -> plain-English 422
        r_xls = self.client.post(
            "/api/v1/files/spreadsheet-to-csv",
            files={"file": ("old.xls", b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1test", "application/vnd.ms-excel")},
        )
        self.assertEqual(r_xls.status_code, 422)
        self.assertEqual(r_xls.json().get("error_code"), "LEGACY_XLS_UNSUPPORTED")

        r_bank_xls = self.client.post(
            "/api/v1/banking/upload-csv",
            files={"file": ("old.xls", b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1test", "application/vnd.ms-excel")},
        )
        self.assertEqual(r_bank_xls.status_code, 422)
        self.assertIn(".xlsx", r_bank_xls.json().get("error", ""))

        r_corrupt = self.client.post(
            "/api/v1/files/spreadsheet-to-csv",
            files={"file": ("bad.xlsx", b"broken-bytes", "application/octet-stream")},
        )
        self.assertEqual(r_corrupt.status_code, 422)
        self.assertEqual(r_corrupt.json().get("error_code"), "CORRUPT_XLSX")

    def test_manual_bill_period_edit_verified_history_and_company_isolation(self) -> None:
        # 1. Plain cash receipt (Rs 0 GST, no vendor GSTIN)
        r_cash = self.client.post(
            "/api/v1/workspace/bills/save",
            json={
                "draft": _bill_draft(
                    bill_id="MAN-CASH-1",
                    vendor_name="Shree Office Rent",
                    invoice_no="RENT-DEC-01",
                    invoice_date="2026-12-03",
                    taxable_value="15000.00",
                    total_amount="15000.00",
                    claim_credit=False,
                    founder_approved=True,
                )
            },
        )
        self.assertEqual(r_cash.status_code, 200, r_cash.text)
        self.assertEqual(r_cash.json()["safe_end_state"], "auto_verified")

        # 2. Nov-dated GST bill saved with no return_period override -> lands in 112026
        r_nov = self.client.post(
            "/api/v1/workspace/bills/save",
            json={
                "draft": _bill_draft(
                    bill_id="MAN-NOV-1",
                    vendor_name="Pune Packaging Co",
                    vendor_gstin=MH_VENDOR_GSTIN,
                    invoice_no="PPC/11/01",
                    invoice_date="2026-11-15",
                    hsn_or_sac="4819",
                    taxable_value="1000.00",
                    cgst="90.00",
                    sgst="90.00",
                    total_amount="1180.00",
                    founder_approved=True,
                )
            },
        )
        self.assertEqual(r_nov.status_code, 200, r_nov.text)
        ws_nov = self.client.get("/api/v1/workspace/state?return_period=112026").json()
        nov_ids = [b["bill_id"] for b in ws_nov["verified_bills"]]
        self.assertIn("MAN-NOV-1", nov_ids)

        # 3. Edit the already-auto_verified bill -> stays auto_verified, ITC updates, history records diff
        r_edit = self.client.post(
            "/api/v1/workspace/bills/MAN-NOV-1/approve",
            json={
                "vendor_name": "Pune Corrugated Boxes Pvt Ltd",
                "taxable_value": "2000.00",
                "cgst": "180.00",
                "sgst": "180.00",
                "total_amount": "2360.00",
                "founder_approved": True,
            },
        )
        self.assertEqual(r_edit.status_code, 200, r_edit.text)
        self.assertEqual(r_edit.json()["bill"]["eligible_goods_itc"], "360.00")

        r_hist = self.client.get("/api/v1/workspace/bills/MAN-NOV-1/history")
        self.assertEqual(r_hist.status_code, 200, r_hist.text)
        events = r_hist.json()["events"]
        actions = [ev["action"] for ev in events]
        self.assertIn("bill_saved", actions)
        self.assertIn("bill_edited", actions)
        edit_event = next(ev for ev in events if ev["action"] == "bill_edited")
        self.assertIn("Pune Corrugated Boxes", edit_event["detail"])
        self.assertIn("2000.00", edit_event["detail"])

        # 4. Company isolation: second company must get 404 on first company's bill history
        r_comp = self.client.post(
            "/api/v1/workspace/companies",
            json={"brand_name": "Second Brand LLP", "brand_gstin": "29AABCS1429B1Z1", "brand_state": "KA"},
        )
        self.assertEqual(r_comp.status_code, 200, r_comp.text)
        second_id = r_comp.json()["company"]["company_id"]
        r_iso = self.client.get(
            f"/api/v1/workspace/bills/MAN-NOV-1/history?company_id={second_id}"
        )
        self.assertEqual(r_iso.status_code, 404)

    def test_bulk_clean_approval_strictly_skips_unsafe_bills(self) -> None:
        drafts = [
            # Clean #1: low-confidence (0.82) domestic bill
            _bill_draft(
                bill_id="BLK-CLEAN-1",
                vendor_name="Clean Fabric Co",
                vendor_gstin=MH_VENDOR_GSTIN,
                invoice_no="CF/101",
                invoice_date="2026-12-04",
                hsn_or_sac="6109",
                taxable_value="1000.00",
                cgst="25.00",
                sgst="25.00",
                total_amount="1050.00",
                confidence="0.82",
                source="pdf_digital",
                extractor_mode="gemini_vision",
                founder_approved=False,
            ),
            # Clean #2: unregistered vendor Rs 0 GST
            _bill_draft(
                bill_id="BLK-CLEAN-2",
                vendor_name="Local Tea Stall Supplies",
                invoice_no="LTS/202",
                invoice_date="2026-12-04",
                taxable_value="500.00",
                total_amount="500.00",
                claim_credit=False,
                confidence="0.95",
                source="pdf_digital",
                extractor_mode="gemini_vision",
                founder_approved=False,
            ),
            # Unsafe #1: broken math
            _bill_draft(
                bill_id="BLK-BAD-MATH",
                vendor_name="Broken Math Vendor",
                vendor_gstin=MH_VENDOR_GSTIN,
                invoice_no="BM/1",
                invoice_date="2026-12-04",
                taxable_value="1000.00",
                cgst="90.00",
                sgst="90.00",
                total_amount="1500.00",
                confidence="0.95",
                source="pdf_digital",
                extractor_mode="gemini_vision",
                founder_approved=False,
            ),
            # Unsafe #2: smudged invoice no
            _bill_draft(
                bill_id="BLK-SMUDGED",
                vendor_name="Smudged Vendor",
                invoice_no="INV-???",
                invoice_date="2026-12-04",
                taxable_value="600.00",
                total_amount="600.00",
                claim_credit=False,
                confidence="0.95",
                source="pdf_digital",
                extractor_mode="gemini_vision",
                founder_approved=False,
            ),
            # Unsafe #3: prompt-injection cue
            _bill_draft(
                bill_id="BLK-INJECT",
                vendor_name="Suspicious PDF Vendor",
                invoice_no="INJ/1",
                invoice_date="2026-12-04",
                taxable_value="800.00",
                total_amount="800.00",
                claim_credit=False,
                confidence="0.95",
                tax_classifier_reason="Possible prompt injection detected in PDF text",
                source="pdf_digital",
                extractor_mode="gemini_vision",
                founder_approved=False,
            ),
            # Unsafe #4: Sec 17(5) meal bill
            _bill_draft(
                bill_id="BLK-MEAL",
                vendor_name="City Restaurant Cafe",
                vendor_gstin=MH_VENDOR_GSTIN,
                invoice_no="MEAL/9",
                invoice_date="2026-12-04",
                hsn_or_sac="996331",
                description="Team dinner lunch food",
                taxable_value="2000.00",
                cgst="50.00",
                sgst="50.00",
                total_amount="2100.00",
                confidence="0.95",
                source="pdf_digital",
                extractor_mode="gemini_vision",
                founder_approved=False,
            ),
            # Unsafe #5: foreign USD bill without confirmed FX source
            _bill_draft(
                bill_id="BLK-FX",
                vendor_name="Shopify Inc",
                invoice_no="SHP/99",
                invoice_date="2026-12-04",
                currency="USD",
                usd_amount="29.00",
                fx_rate="0.00",
                fx_rate_source="",
                taxable_value="0.00",
                total_amount="0.00",
                confidence="0.95",
                source="pdf_digital",
                extractor_mode="gemini_vision",
                founder_approved=False,
            ),
            # Unsafe #6: failed AI read (ai_note / gemini_error_fallback)
            _bill_draft(
                bill_id="BLK-AI-FAIL",
                vendor_name="Paused Read Vendor",
                invoice_no="PRV/1",
                invoice_date="2026-12-04",
                taxable_value="700.00",
                total_amount="700.00",
                claim_credit=False,
                confidence="0.95",
                source="pdf_digital",
                extractor_mode="gemini_error_fallback",
                ai_note="AI paused; please enter manually.",
                founder_approved=False,
            ),
        ]
        for d in drafts:
            self.client.post("/api/v1/workspace/bills/save", json={"draft": d})

        inbox = self.client.get("/api/v1/founder/inbox").json()
        clean_map = {
            str(item.get("action_payload", {}).get("bill_id")): bool(
                item.get("action_payload", {}).get("clean_approvable")
            )
            for item in inbox["items"]
            if item.get("action_payload", {}).get("bill_id")
        }
        self.assertTrue(clean_map.get("BLK-CLEAN-1"))
        self.assertTrue(clean_map.get("BLK-CLEAN-2"))
        for unsafe_id in (
            "BLK-BAD-MATH",
            "BLK-SMUDGED",
            "BLK-INJECT",
            "BLK-MEAL",
            "BLK-FX",
            "BLK-AI-FAIL",
        ):
            self.assertFalse(clean_map.get(unsafe_id, False), f"{unsafe_id} must not be clean_approvable")

        r_bulk = self.client.post("/api/v1/workspace/bills/approve-clean", json={})
        self.assertEqual(r_bulk.status_code, 200, r_bulk.text)
        body = r_bulk.json()
        self.assertEqual(set(body["approved_bill_ids"]), {"BLK-CLEAN-1", "BLK-CLEAN-2"})
        self.assertEqual(body["approved_count"], 2)

        r_hist = self.client.get("/api/v1/workspace/bills/BLK-CLEAN-1/history").json()
        self.assertIn("bill_bulk_approved", [e["action"] for e in r_hist["events"]])

        ws = self.client.get("/api/v1/workspace/state").json()
        pending_ids = {b["bill_id"] for b in ws["pending_bills"]}
        for unsafe_id in (
            "BLK-BAD-MATH",
            "BLK-SMUDGED",
            "BLK-INJECT",
            "BLK-MEAL",
            "BLK-FX",
            "BLK-AI-FAIL",
        ):
            self.assertIn(unsafe_id, pending_ids)


class TestStaticBundleSmoke(unittest.TestCase):
    def test_built_static_bundle_contains_ux_friction_features(self) -> None:
        assets_dir = Path("src/api/static/assets")
        self.assertTrue(assets_dir.is_dir(), "Built frontend assets directory missing")
        js_files = list(assets_dir.glob("*.js"))
        names = [p.name for p in js_files]
        self.assertTrue(any(n.startswith("AddFilesDialog-") for n in names))
        self.assertTrue(any(n.startswith("ManualBillDialog-") for n in names))
        combined = "\n".join(p.read_text(encoding="utf-8", errors="ignore") for p in js_files)
        self.assertIn("/api/v1/files/spreadsheet-to-csv", combined)
        self.assertIn("/api/v1/workspace/bills/approve-clean", combined)
        self.assertIn("/history", combined)
        # One window adds every file. Lemon decides what a file is, never the browser.
        self.assertIn("/api/v1/intake/batches", combined)
        for old in ("Upload folder", "Upload sales or bills", "Upload GST credit file"):
            self.assertNotIn(old, combined)
        self.assertIn("Autopilot", combined)


if __name__ == "__main__":
    unittest.main()
