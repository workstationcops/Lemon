"""Sprint A4 tests: all 10 GSTR-2B sections, GSTR-3B routing & itcsumm audit."""

from __future__ import annotations

import copy
import json
import unittest
from datetime import date
from decimal import Decimal

from checks.fixed_day import hold_december_2026
from src.engine.gstr2b import reconcile_gstr2b
from src.export.ca_pack import export_gstr3b_ca_summary_json
from src.ingest.gstr2b_json import parse_gstr2b_json
from src.schema import (
    ExpenseCategory,
    GSTR2BMatchStatus,
    PurchaseBillDraft,
    PurchaseBillResult,
    PurchaseBillSource,
    ReverseChargeKind,
    SafeEndState,
    TriageBucket,
)

ZERO = Decimal("0.00")
BRAND_GSTIN = "27AABCL1234C1Z4"
SURAT_GSTIN = "24AABCS4321D1ZZ"


def _heads(
    igst: str = "0.00",
    cgst: str = "0.00",
    sgst: str = "0.00",
    cess: str = "0.00",
) -> dict[str, str]:
    return {"igst": igst, "cgst": cgst, "sgst": sgst, "cess": cess}


def _full_10_section_payload() -> dict:
    itcsumm = {
        "itcavl": {
            "nonrevsup": {
                "b2b": _heads("1800.00"),
                "b2ba": _heads("180.00"),
                "cdnr": _heads("90.00"),
                "ecom": _heads("360.00"),
                "ecoma": _heads("180.00"),
            },
            "isdsup": {
                "isd": _heads("1000.00", "500.00", "500.00"),
                "isda": _heads("200.00"),
            },
            "revsup": {
                "b2b": _heads("240.00"),
            },
            "imports": {
                "impg": _heads("3600.00"),
                "impgsez": _heads("900.00"),
            },
            "othersup": {
                "cdnr": _heads("180.00"),
                "cdnra": _heads("90.00"),
            },
        },
        "itcunavl": {
            "nonrevsup": {
                "b2b": _heads("90.00"),
            },
            "isdsup": {},
            "revsup": {},
            "imports": {},
            "othersup": {},
        },
    }
    return {
        "data": {
            "rtnprd": "122026",
            "gstin": BRAND_GSTIN,
            "gendt": "14-12-2026",
            "docdata": {
                "b2b": [
                    {
                        "ctin": SURAT_GSTIN,
                        "trdnm": "Surat Looms Textile Pvt. Ltd.",
                        "inv": [
                            {
                                "inum": "B2B-A4-1",
                                "dt": "03-12-2026",
                                "pos": "27",
                                "rev": "N",
                                "itcavl": "Y",
                                "txval": "10000.00",
                                "igst": "1800.00",
                                "cgst": "0.00",
                                "sgst": "0.00",
                                "cess": "0.00",
                                "val": "11800.00",
                            },
                            {
                                "inum": "B2B-A4-INEL",
                                "dt": "04-12-2026",
                                "pos": "27",
                                "rev": "N",
                                "itcavl": "N",
                                "rsn": "PO mismatch",
                                "txval": "500.00",
                                "igst": "90.00",
                                "cgst": "0.00",
                                "sgst": "0.00",
                                "cess": "0.00",
                                "val": "590.00",
                            },
                            {
                                "inum": "B2B-A4-RCM",
                                "dt": "05-12-2026",
                                "pos": "27",
                                "rev": "Y",
                                "itcavl": "Y",
                                "txval": "1000.00",
                                "igst": "240.00",
                                "val": "1240.00",
                            },
                        ],
                    }
                ],
                "b2ba": [
                    {
                        "ctin": SURAT_GSTIN,
                        "trdnm": "Surat Looms Textile Pvt. Ltd.",
                        "inv": [
                            {
                                "inum": "B2BA-A4-1",
                                "oinum": "B2BA-A4-ORIG",
                                "dt": "06-12-2026",
                                "odt": "03-12-2026",
                                "pos": "27",
                                "rev": "N",
                                "itcavl": "Y",
                                "txval": "1000.00",
                                "igst": "180.00",
                                "val": "1180.00",
                            }
                        ],
                    }
                ],
                "cdnr": [
                    {
                        "ctin": SURAT_GSTIN,
                        "trdnm": "Surat Looms Textile Pvt. Ltd.",
                        "nt": [
                            {
                                "ntnum": "CDNR-CN-1",
                                "typ": "C",
                                "dt": "07-12-2026",
                                "rev": "N",
                                "itcavl": "Y",
                                "txval": "1000.00",
                                "igst": "180.00",
                                "val": "1180.00",
                            },
                            {
                                "ntnum": "CDNR-DN-1",
                                "typ": "D",
                                "dt": "08-12-2026",
                                "rev": "N",
                                "itcavl": "Y",
                                "txval": "500.00",
                                "igst": "90.00",
                                "val": "590.00",
                            },
                        ],
                    }
                ],
                "cdnra": [
                    {
                        "ctin": SURAT_GSTIN,
                        "trdnm": "Surat Looms Textile Pvt. Ltd.",
                        "nt": [
                            {
                                "ntnum": "CDNRA-CN-1",
                                "ontnum": "CDNR-CN-ORIG",
                                "typ": "CR",
                                "dt": "09-12-2026",
                                "odt": "07-12-2026",
                                "rev": "N",
                                "itcavl": "Y",
                                "txval": "500.00",
                                "igst": "90.00",
                                "val": "590.00",
                            }
                        ],
                    }
                ],
                "impg": [
                    {
                        "refdt": "10-12-2026",
                        "portcd": "INNSA1",
                        "boenum": "BOE-1234567",
                        "boedt": "09-12-2026",
                        "isamd": "N",
                        "txval": "20000.00",
                        "igst": "3600.00",
                        "cess": "0.00",
                        "itcavl": "Y",
                    }
                ],
                "impgsez": [
                    {
                        "ctin": SURAT_GSTIN,
                        "trdnm": "Surat SEZ Exports",
                        "boe": [
                            {
                                "refdt": "11-12-2026",
                                "portcd": "INSAB6",
                                "boenum": "SEZ-BOE-1",
                                "boedt": "10-12-2026",
                                "isamd": "N",
                                "txval": "5000.00",
                                "igst": "900.00",
                                "cess": "0.00",
                                "itcavl": "Y",
                            }
                        ],
                    }
                ],
                "isd": [
                    {
                        "ctin": BRAND_GSTIN,
                        "trdnm": "Lemon Shared ISD",
                        "doclist": [
                            {
                                "doctyp": "ISDI",
                                "docnum": "ISD-A4-1",
                                "docdt": "11-12-2026",
                                "itcelg": "Y",
                                "itcavl": "Y",
                                "igst": "1000.00",
                                "cgst": "500.00",
                                "sgst": "500.00",
                                "cess": "0.00",
                            }
                        ],
                    }
                ],
                "isda": [
                    {
                        "ctin": BRAND_GSTIN,
                        "trdnm": "Lemon Shared ISD",
                        "doclist": [
                            {
                                "doctyp": "ISDI",
                                "docnum": "ISDA-A4-1",
                                "odocnum": "ISD-A4-OLD",
                                "odocdt": "11-11-2026",
                                "docdt": "12-12-2026",
                                "itcelg": "Y",
                                "itcavl": "Y",
                                "igst": "200.00",
                                "cgst": "0.00",
                                "sgst": "0.00",
                                "cess": "0.00",
                            }
                        ],
                    }
                ],
                "ecom": [
                    {
                        "ctin": "27AABCP3322K1ZI",
                        "trdnm": "Shree Ganesh Packaging Works",
                        "inv": [
                            {
                                "inum": "ECOM-A4-1",
                                "dt": "12-12-2026",
                                "pos": "27",
                                "rev": "N",
                                "itcavl": "Y",
                                "txval": "2000.00",
                                "igst": "360.00",
                                "val": "2360.00",
                            }
                        ],
                    }
                ],
                "ecoma": [
                    {
                        "ctin": "27AABCP3322K1ZI",
                        "trdnm": "Shree Ganesh Packaging Works",
                        "inv": [
                            {
                                "inum": "ECOMA-A4-1",
                                "oinum": "ECOM-A4-ORIG",
                                "dt": "13-12-2026",
                                "odt": "12-12-2026",
                                "pos": "27",
                                "rev": "N",
                                "itcavl": "Y",
                                "txval": "1000.00",
                                "igst": "180.00",
                                "val": "1180.00",
                            }
                        ],
                    }
                ],
            },
            "itcsumm": itcsumm,
        }
    }


setUpModule = hold_december_2026


class TestA4GSTR2BAllSections(unittest.TestCase):
    def test_all_10_sections_parse_and_itcsumm_paisa_exact(self) -> None:
        payload = _full_10_section_payload()
        doc = parse_gstr2b_json(json.dumps(payload))
        self.assertEqual(doc.parse_errors, ())
        self.assertTrue(doc.itcsumm.present)
        self.assertTrue(doc.itcsumm.verified)
        self.assertEqual(doc.itcsumm.mismatches, ())
        self.assertEqual(
            doc.itcsumm.parsed_available_totals.igst, Decimal("8820.00")
        )
        self.assertEqual(doc.itcsumm.parsed_available_totals.cgst, Decimal("500.00"))
        self.assertEqual(doc.itcsumm.parsed_available_totals.sgst, Decimal("500.00"))
        self.assertEqual(
            doc.itcsumm.parsed_unavailable_totals.igst, Decimal("90.00")
        )
        self.assertEqual(
            doc.itcsumm.reported_available_totals, doc.itcsumm.parsed_available_totals
        )
        self.assertEqual(
            doc.itcsumm.reported_unavailable_totals, doc.itcsumm.parsed_unavailable_totals
        )
        self.assertEqual(
            doc.section_counts,
            {
                "b2b": 3,
                "b2ba": 1,
                "cdnr": 2,
                "cdnra": 1,
                "impg": 1,
                "impgsez": 1,
                "isd": 1,
                "isda": 1,
                "ecom": 1,
                "ecoma": 1,
            },
        )
        self.assertEqual(doc.unknown_sections, ())

        b2ba = [inv for inv in doc.invoices if inv.section == "b2ba"][0]
        self.assertTrue(b2ba.is_amendment)
        self.assertEqual(b2ba.original_doc_no, "B2BA-A4-ORIG")
        self.assertEqual(b2ba.original_doc_date, date(2026, 12, 3))
        ecoma = [inv for inv in doc.invoices if inv.section == "ecoma"][0]
        self.assertTrue(ecoma.is_amendment)
        self.assertEqual(ecoma.original_doc_no, "ECOM-A4-ORIG")
        self.assertEqual(ecoma.original_doc_date, date(2026, 12, 12))

        notes = {note.invoice_no: note for note in doc.credit_debit_notes}
        self.assertEqual(notes["CDNR-CN-1"].doc_type, "CN")
        self.assertEqual(notes["CDNR-DN-1"].doc_type, "DN")
        self.assertEqual(notes["CDNRA-CN-1"].section, "cdnra")
        self.assertTrue(notes["CDNRA-CN-1"].is_amendment)
        self.assertEqual(notes["CDNRA-CN-1"].original_doc_no, "CDNR-CN-ORIG")
        self.assertEqual(notes["CDNRA-CN-1"].original_doc_date, date(2026, 12, 7))

        boes = {boe.invoice_no: boe for boe in doc.imports}
        self.assertEqual(boes["BOE-1234567"].supplier_gstin, "")
        self.assertEqual(boes["BOE-1234567"].supplier_name, "Customs ICEGATE (INNSA1)")
        self.assertEqual(boes["BOE-1234567"].doc_type, "BOE")
        self.assertEqual(boes["BOE-1234567"].section, "impg")
        self.assertEqual(boes["BOE-1234567"].port_code, "INNSA1")
        self.assertEqual(boes["BOE-1234567"].reference_date, date(2026, 12, 10))
        self.assertEqual(boes["BOE-1234567"].invoice_date, date(2026, 12, 9))
        self.assertFalse(boes["BOE-1234567"].is_amendment)
        self.assertEqual(boes["SEZ-BOE-1"].supplier_gstin, SURAT_GSTIN)
        self.assertEqual(boes["SEZ-BOE-1"].supplier_name, "Surat SEZ Exports")
        self.assertEqual(boes["SEZ-BOE-1"].section, "impgsez")

        isd_docs = {doc.invoice_no: doc for doc in doc.isd_credits}
        self.assertEqual(isd_docs["ISD-A4-1"].doc_type, "ISDI")
        self.assertEqual(isd_docs["ISD-A4-1"].igst, Decimal("1000.00"))
        self.assertEqual(isd_docs["ISD-A4-1"].cgst, Decimal("500.00"))
        self.assertEqual(isd_docs["ISD-A4-1"].sgst, Decimal("500.00"))
        self.assertTrue(isd_docs["ISDA-A4-1"].is_amendment)
        self.assertEqual(isd_docs["ISDA-A4-1"].original_doc_no, "ISD-A4-OLD")
        self.assertEqual(isd_docs["ISDA-A4-1"].original_doc_date, date(2026, 11, 11))
        self.assertEqual(isd_docs["ISDA-A4-1"].section, "isda")

        recon = reconcile_gstr2b(
            doc, [], brand_state="MH", brand_gstin=BRAND_GSTIN
        )
        codes = {e.code for e in recon.exceptions}
        self.assertNotIn("GSTR2B_PARSE_ERROR", codes)
        self.assertNotIn("GSTR2B_SUMMARY_MISMATCH", codes)
        self.assertNotIn("INVALID_2B_MIXED_TAX_HEADS", codes)
        self.assertTrue(recon.itcsumm_present)
        self.assertTrue(recon.itcsumm_verified)
        self.assertEqual(recon.import_goods_itc_table_4a1, Decimal("4500.00"))
        self.assertEqual(recon.isd_itc_table_4a4, Decimal("2200.00"))
        self.assertEqual(recon.import_goods_count, 2)
        self.assertEqual(recon.isd_credit_count, 2)
        self.assertEqual(recon.net_itc_reversal_table_4b, Decimal("270.00"))
        self.assertEqual(recon.ineligible_itc_table_4d1, Decimal("90.00"))
        self.assertEqual(recon.gstr3b_table_totals["4(A)(1)"], Decimal("4500.00"))
        self.assertEqual(recon.gstr3b_table_totals["4(A)(4)"], Decimal("2200.00"))
        self.assertEqual(recon.gstr3b_table_totals["4(B)"], Decimal("270.00"))
        self.assertEqual(recon.gstr3b_table_totals["4(D)(1)"], Decimal("90.00"))

        items_by_key = {
            (item.invoice_no, item.section): item for item in recon.items
        }
        self.assertEqual(
            items_by_key[("BOE-1234567", "impg")].status,
            GSTR2BMatchStatus.IMPORT_OF_GOODS,
        )
        self.assertEqual(items_by_key[("BOE-1234567", "impg")].gstr3b_table, "4(A)(1)")
        self.assertEqual(
            items_by_key[("SEZ-BOE-1", "impgsez")].gstr3b_table, "4(A)(1)"
        )
        self.assertEqual(
            items_by_key[("ISD-A4-1", "isd")].status,
            GSTR2BMatchStatus.ISD_CREDIT,
        )
        self.assertEqual(items_by_key[("ISD-A4-1", "isd")].gstr3b_table, "4(A)(4)")
        self.assertEqual(items_by_key[("ISDA-A4-1", "isda")].gstr3b_table, "4(A)(4)")
        self.assertEqual(items_by_key[("B2B-A4-RCM", "b2b")].gstr3b_table, "4(A)(3)")
        self.assertEqual(items_by_key[("B2B-A4-RCM", "b2b")].section, "b2b")
        self.assertEqual(items_by_key[("CN CDNR-CN-1", "cdnr")].gstr3b_table, "4(B)")
        self.assertEqual(items_by_key[("CN CDNRA-CN-1", "cdnra")].gstr3b_table, "4(B)")
        self.assertEqual(items_by_key[("B2B-A4-INEL", "b2b")].gstr3b_table, "4(D)(1)")

        g3b = export_gstr3b_ca_summary_json(recon, brand_gstin=BRAND_GSTIN)
        self.assertEqual(
            g3b["gstr3b_tables"]["table_4_a_1_import_of_goods_itc"], "4500.00"
        )
        self.assertEqual(g3b["gstr3b_tables"]["table_4_a_4_isd_itc"], "2200.00")

    def test_gstr3b_table_routing_across_sections_and_amendments(self) -> None:
        payload = {
            "data": {
                "rtnprd": "122026",
                "gstin": BRAND_GSTIN,
                "docdata": {
                    "b2b": [
                        {
                            "ctin": SURAT_GSTIN,
                            "trdnm": "Surat Looms",
                            "inv": [
                                {
                                    "inum": "B2B-M1",
                                    "dt": "03-12-2026",
                                    "rev": "N",
                                    "itcavl": "Y",
                                    "txval": "36000.00",
                                    "igst": "1800.00",
                                    "val": "37800.00",
                                },
                                {
                                    "inum": "B2B-RCM1",
                                    "dt": "04-12-2026",
                                    "rev": "Y",
                                    "itcavl": "Y",
                                    "txval": "1000.00",
                                    "igst": "240.00",
                                    "val": "1240.00",
                                },
                            ],
                        }
                    ],
                    "b2ba": [
                        {
                            "ctin": SURAT_GSTIN,
                            "trdnm": "Surat Looms",
                            "inv": [
                                {
                                    "inum": "B2BA-M1",
                                    "oinum": "SL/A4/ORIG1",
                                    "dt": "05-12-2026",
                                    "odt": "03-12-2026",
                                    "rev": "N",
                                    "itcavl": "Y",
                                    "txval": "3600.00",
                                    "igst": "180.00",
                                    "val": "3780.00",
                                }
                            ],
                        }
                    ],
                    "ecom": [
                        {
                            "ctin": SURAT_GSTIN,
                            "trdnm": "Surat Looms",
                            "inv": [
                                {
                                    "inum": "ECOM-M1",
                                    "dt": "06-12-2026",
                                    "rev": "N",
                                    "itcavl": "Y",
                                    "txval": "7200.00",
                                    "igst": "360.00",
                                    "val": "7560.00",
                                }
                            ],
                        }
                    ],
                    "ecoma": [
                        {
                            "ctin": SURAT_GSTIN,
                            "trdnm": "Surat Looms",
                            "inv": [
                                {
                                    "inum": "ECOMA-M1",
                                    "oinum": "SGP/ECOM/OLD",
                                    "dt": "07-12-2026",
                                    "odt": "06-12-2026",
                                    "rev": "N",
                                    "itcavl": "Y",
                                    "txval": "3600.00",
                                    "igst": "180.00",
                                    "val": "3780.00",
                                }
                            ],
                        }
                    ],
                    "cdnr": [
                        {
                            "ctin": SURAT_GSTIN,
                            "trdnm": "Surat Looms",
                            "nt": [
                                {
                                    "ntnum": "CN-M1",
                                    "typ": "C",
                                    "dt": "11-12-2026",
                                    "itcavl": "Y",
                                    "txval": "3600.00",
                                    "igst": "180.00",
                                    "val": "3780.00",
                                }
                            ],
                        }
                    ],
                    "cdnra": [
                        {
                            "ctin": SURAT_GSTIN,
                            "trdnm": "Surat Looms",
                            "nt": [
                                {
                                    "ntnum": "CNRA-M1",
                                    "ontnum": "CN-M0",
                                    "typ": "C",
                                    "dt": "12-12-2026",
                                    "odt": "11-11-2026",
                                    "itcavl": "Y",
                                    "txval": "1800.00",
                                    "igst": "90.00",
                                    "val": "1890.00",
                                }
                            ],
                        }
                    ],
                    "impg": [
                        {
                            "refdt": "08-12-2026",
                            "portcd": "INNSA1",
                            "boenum": "IMP-M1",
                            "txval": "20000.00",
                            "igst": "3600.00",
                            "cess": "0.00",
                        }
                    ],
                    "impgsez": [
                        {
                            "refdt": "08-12-2026",
                            "portcd": "INSAB6",
                            "boenum": "SEZ-M1",
                            "txval": "5000.00",
                            "igst": "900.00",
                        }
                    ],
                    "isd": [
                        {
                            "ctin": BRAND_GSTIN,
                            "trdnm": "Lemon ISD",
                            "doclist": [
                                {
                                    "doctyp": "ISDI",
                                    "docnum": "ISD-M1",
                                    "docdt": "09-12-2026",
                                    "itcelg": "Y",
                                    "igst": "1000.00",
                                    "cgst": "500.00",
                                    "sgst": "500.00",
                                }
                            ],
                        }
                    ],
                    "isda": [
                        {
                            "ctin": BRAND_GSTIN,
                            "trdnm": "Lemon ISD",
                            "doclist": [
                                {
                                    "doctyp": "ISDI",
                                    "docnum": "ISDA-M1",
                                    "odocnum": "ISD-M0",
                                    "odocdt": "09-11-2026",
                                    "docdt": "10-12-2026",
                                    "itcelg": "Y",
                                    "igst": "200.00",
                                }
                            ],
                        }
                    ],
                },
            }
        }
        bills = [
            PurchaseBillDraft(
                bill_id="B2B-1",
                vendor_name="Surat Looms",
                vendor_gstin=SURAT_GSTIN,
                invoice_no="B2B-M1",
                invoice_date=date(2026, 12, 3),
                hsn_or_sac="600622",
                taxable_value=Decimal("36000.00"),
                igst=Decimal("1800.00"),
                total_amount=Decimal("37800.00"),
                founder_approved=True,
            ),
            PurchaseBillDraft(
                bill_id="B2BA-1",
                vendor_name="Surat Looms",
                vendor_gstin=SURAT_GSTIN,
                invoice_no="SL/A4/ORIG1",
                invoice_date=date(2026, 12, 3),
                hsn_or_sac="600622",
                taxable_value=Decimal("3600.00"),
                igst=Decimal("180.00"),
                total_amount=Decimal("3780.00"),
                founder_approved=True,
            ),
            PurchaseBillDraft(
                bill_id="ECOM-1",
                vendor_name="Surat Looms",
                vendor_gstin=SURAT_GSTIN,
                invoice_no="ECOM-M1",
                invoice_date=date(2026, 12, 6),
                hsn_or_sac="600622",
                taxable_value=Decimal("7200.00"),
                igst=Decimal("360.00"),
                total_amount=Decimal("7560.00"),
                founder_approved=True,
            ),
            PurchaseBillDraft(
                bill_id="ECOMA-1",
                vendor_name="Surat Looms",
                vendor_gstin=SURAT_GSTIN,
                invoice_no="ECOMA-M1",
                invoice_date=date(2026, 12, 7),
                hsn_or_sac="600622",
                taxable_value=Decimal("3600.00"),
                igst=Decimal("180.00"),
                total_amount=Decimal("3780.00"),
                founder_approved=True,
            ),
            PurchaseBillDraft(
                bill_id="RCM-FX-1",
                vendor_name="OpenAI",
                invoice_no="OAI-A4-1",
                invoice_date=date(2026, 12, 10),
                description="API credits",
                currency="USD",
                usd_amount=Decimal("10.00"),
                fx_rate=Decimal("85.00"),
                taxable_value=Decimal("850.00"),
                total_amount=Decimal("850.00"),
                founder_approved=True,
            ),
        ]
        doc = parse_gstr2b_json(json.dumps(payload))
        self.assertEqual(doc.parse_errors, ())
        recon = reconcile_gstr2b(
            doc, bills, brand_state="MH", brand_gstin=BRAND_GSTIN
        )
        codes = {e.code for e in recon.exceptions}
        self.assertNotIn("INVALID_2B_MIXED_TAX_HEADS", codes)
        self.assertEqual(recon.matched_count, 4)
        self.assertEqual(recon.safe_claimable_itc_table_4a5, Decimal("2250.00"))
        self.assertEqual(recon.cdnr_net_itc_adjustment, Decimal("-270.00"))
        self.assertEqual(recon.rcm_itc_table_4a3, Decimal("0.00"))
        self.assertEqual(recon.rcm_itc_table_4a2, Decimal("153.00"))
        self.assertEqual(recon.import_goods_itc_table_4a1, Decimal("4500.00"))
        self.assertEqual(recon.isd_itc_table_4a4, Decimal("2200.00"))
        self.assertEqual(recon.import_goods_count, 2)
        self.assertEqual(recon.isd_credit_count, 2)
        self.assertEqual(recon.gstr3b_table_totals["4(A)(1)"], Decimal("4500.00"))
        self.assertEqual(recon.gstr3b_table_totals["4(A)(3)"], Decimal("0.00"))
        self.assertEqual(recon.gstr3b_table_totals["4(A)(2)"], Decimal("153.00"))
        self.assertEqual(recon.gstr3b_table_totals["4(A)(4)"], Decimal("2200.00"))
        self.assertEqual(recon.gstr3b_table_totals["4(A)(5)"], Decimal("2250.00"))

        by_invoice = {}
        for item in recon.items:
            by_invoice.setdefault(item.invoice_no, []).append(item)
        self.assertEqual(by_invoice["B2B-M1"][0].section, "b2b")
        self.assertEqual(by_invoice["B2B-M1"][0].gstr3b_table, "4(A)(5)")
        self.assertEqual(by_invoice["SL/A4/ORIG1"][0].section, "b2ba")
        self.assertEqual(by_invoice["SL/A4/ORIG1"][0].gstr3b_table, "4(A)(5)")
        self.assertEqual(by_invoice["ECOM-M1"][0].section, "ecom")
        self.assertEqual(by_invoice["ECOM-M1"][0].gstr3b_table, "4(A)(5)")
        self.assertEqual(by_invoice["ECOMA-M1"][0].section, "ecoma")
        self.assertEqual(by_invoice["ECOMA-M1"][0].gstr3b_table, "4(A)(5)")
        self.assertEqual(by_invoice["OAI-A4-1"][0].gstr3b_table, "4(A)(2)")
        self.assertEqual(by_invoice["B2B-RCM1"][0].gstr3b_table, "4(A)(3)")
        self.assertEqual(by_invoice["IMP-M1"][0].gstr3b_table, "4(A)(1)")
        self.assertEqual(by_invoice["SEZ-M1"][0].gstr3b_table, "4(A)(1)")
        self.assertEqual(by_invoice["ISD-M1"][0].gstr3b_table, "4(A)(4)")
        self.assertEqual(by_invoice["ISDA-M1"][0].gstr3b_table, "4(A)(4)")
        self.assertEqual(by_invoice["CN CN-M1"][0].gstr3b_table, "4(B)")
        self.assertEqual(by_invoice["CN CNRA-M1"][0].gstr3b_table, "4(B)")

    def test_cdnr_cdnra_and_isdc_reverse_table_4b_with_overflow(self) -> None:
        payload = {
            "data": {
                "rtnprd": "122026",
                "gstin": BRAND_GSTIN,
                "docdata": {
                    "cdnr": [
                        {
                            "ctin": SURAT_GSTIN,
                            "trdnm": "Surat Looms",
                            "nt": [
                                {
                                    "ntnum": "CN-REV-1",
                                    "typ": "C",
                                    "dt": "07-12-2026",
                                    "txval": "1000.00",
                                    "igst": "180.00",
                                    "val": "1180.00",
                                }
                            ],
                        }
                    ],
                    "cdnra": [
                        {
                            "ctin": SURAT_GSTIN,
                            "trdnm": "Surat Looms",
                            "nt": [
                                {
                                    "ntnum": "CNRA-REV-1",
                                    "ontnum": "CN-OLD",
                                    "typ": "C",
                                    "dt": "08-12-2026",
                                    "odt": "07-11-2026",
                                    "txval": "500.00",
                                    "igst": "90.00",
                                    "val": "590.00",
                                }
                            ],
                        }
                    ],
                    "isd": [
                        {
                            "ctin": BRAND_GSTIN,
                            "trdnm": "Lemon ISD",
                            "doclist": [
                                {
                                    "doctyp": "ISDI",
                                    "docnum": "ISD-POS-1",
                                    "docdt": "09-12-2026",
                                    "igst": "500.00",
                                }
                            ],
                        }
                    ],
                    "isda": [
                        {
                            "ctin": BRAND_GSTIN,
                            "trdnm": "Lemon ISD",
                            "doclist": [
                                {
                                    "doctyp": "ISDC",
                                    "docnum": "ISDA-CN-1",
                                    "odocnum": "ISD-OLD",
                                    "odocdt": "09-11-2026",
                                    "docdt": "10-12-2026",
                                    "igst": "800.00",
                                }
                            ],
                        }
                    ],
                },
            }
        }
        doc = parse_gstr2b_json(json.dumps(payload))
        self.assertEqual(doc.parse_errors, ())
        isdc = [d for d in doc.isd_credits if d.doc_type == "ISDC"][0]
        self.assertEqual(isdc.section, "isda")
        self.assertTrue(isdc.is_amendment)
        recon = reconcile_gstr2b(
            doc, [], brand_state="MH", brand_gstin=BRAND_GSTIN
        )
        codes = {e.code for e in recon.exceptions}
        self.assertIn("GSTR2B_SUPPLIER_CREDIT_NOTE", codes)
        self.assertIn("GSTR2B_ISD_CREDIT_NOTE", codes)
        self.assertIn("NET_ITC_REVERSAL_REQUIRED", codes)
        self.assertEqual(recon.isd_itc_table_4a4, ZERO)
        self.assertEqual(recon.isd_credit_count, 2)
        self.assertEqual(recon.net_itc_reversal_table_4b, Decimal("570.00"))
        self.assertEqual(recon.gstr3b_table_totals["4(B)"], Decimal("570.00"))
        isdc_item = [i for i in recon.items if i.invoice_no == "ISDA-CN-1"][0]
        self.assertEqual(isdc_item.status, GSTR2BMatchStatus.ISD_CREDIT)
        self.assertEqual(isdc_item.gstr3b_table, "4(B)")
        self.assertEqual(isdc_item.safe_claimable_itc, Decimal("-800.00"))
        cn_item = [i for i in recon.items if i.invoice_no == "CN CN-REV-1"][0]
        self.assertEqual(cn_item.gstr3b_table, "4(B)")
        cnra_item = [i for i in recon.items if i.invoice_no == "CN CNRA-REV-1"][0]
        self.assertEqual(cnra_item.section, "cdnra")
        self.assertEqual(cnra_item.gstr3b_table, "4(B)")

    def test_itcsumm_mismatch_one_paisa_and_100_rupees(self) -> None:
        for tampered, expected_diff in (
            ("1800.01", Decimal("0.01")),
            ("1900.00", Decimal("100.00")),
        ):
            payload = copy.deepcopy(_full_10_section_payload())
            payload["data"]["itcsumm"]["itcavl"]["nonrevsup"]["b2b"]["igst"] = tampered
            doc = parse_gstr2b_json(json.dumps(payload))
            self.assertTrue(doc.itcsumm.present)
            self.assertFalse(doc.itcsumm.verified)
            self.assertEqual(len(doc.itcsumm.mismatches), 1)
            mismatch = doc.itcsumm.mismatches[0]
            self.assertEqual(mismatch.path, "itcsumm.itcavl.nonrevsup.b2b.igst")
            self.assertEqual(mismatch.diff, expected_diff)
            recon = reconcile_gstr2b(
                doc, [], brand_state="MH", brand_gstin=BRAND_GSTIN
            )
            self.assertEqual(recon.safe_end_state, SafeEndState.NEEDS_REVIEW)
            self.assertTrue(recon.itcsumm_present)
            self.assertFalse(recon.itcsumm_verified)
            summary_ex = [
                e for e in recon.exceptions if e.code == "GSTR2B_SUMMARY_MISMATCH"
            ]
            self.assertEqual(len(summary_ex), 1)
            self.assertEqual(summary_ex[0].severity, SafeEndState.NEEDS_REVIEW)
            self.assertEqual(summary_ex[0].bucket, TriageBucket.C)
            self.assertEqual(summary_ex[0].amount_diff, expected_diff)
            self.assertIn("itcsumm.itcavl.nonrevsup.b2b.igst", summary_ex[0].narration)
            self.assertIn("mismatches", summary_ex[0].metadata)

    def test_itcsumm_missing_group_with_nonzero_docdata_mismatches(self) -> None:
        payload = copy.deepcopy(_full_10_section_payload())
        del payload["data"]["itcsumm"]["itcavl"]["imports"]
        doc = parse_gstr2b_json(json.dumps(payload))
        self.assertFalse(doc.itcsumm.verified)
        self.assertTrue(
            any("imports" in m.path for m in doc.itcsumm.mismatches)
        )
        recon = reconcile_gstr2b(
            doc, [], brand_state="MH", brand_gstin=BRAND_GSTIN
        )
        self.assertEqual(recon.safe_end_state, SafeEndState.NEEDS_REVIEW)
        summary_ex = [
            e for e in recon.exceptions if e.code == "GSTR2B_SUMMARY_MISMATCH"
        ]
        self.assertEqual(len(summary_ex), 1)
        self.assertEqual(summary_ex[0].amount_diff, Decimal("4500.00"))

    def test_stress_a6_payload_parses_all_45500_itc(self) -> None:
        raw = json.dumps(
            {
                "data": {
                    "gstin": BRAND_GSTIN,
                    "rtnprd": "122026",
                    "docdata": {
                        "b2b": [],
                        "b2ba": [
                            {
                                "ctin": "24ABCDE1234F1Z5",
                                "trdnm": "Surat Looms",
                                "inv": [
                                    {
                                        "inum": "SL-001",
                                        "dt": "05-12-2026",
                                        "val": 10500,
                                        "txval": 10000,
                                        "igst": 500,
                                        "itcavl": "Y",
                                    }
                                ],
                            }
                        ],
                        "impg": [
                            {
                                "refdt": "06-12-2026",
                                "portcd": "INNSA1",
                                "boenum": "1234567",
                                "txval": 200000,
                                "igst": 36000,
                                "cess": 0,
                            }
                        ],
                        "isd": [
                            {
                                "ctin": BRAND_GSTIN,
                                "doclist": [{"docnum": "ISD-01", "igst": 9000}],
                            }
                        ],
                    },
                }
            }
        )
        doc = parse_gstr2b_json(raw)
        self.assertEqual(doc.parse_errors, ())
        self.assertEqual(len(doc.invoices), 1)
        self.assertEqual(len(doc.imports), 1)
        self.assertEqual(len(doc.isd_credits), 1)
        self.assertEqual(doc.isd_credits[0].doc_type, "ISDI")
        total_itc = sum(
            (r.cgst + r.sgst + r.igst + r.cess for r in (
                *doc.invoices,
                *doc.credit_debit_notes,
                *doc.imports,
                *doc.isd_credits,
            )),
            ZERO,
        )
        self.assertEqual(total_itc, Decimal("45500.00"))
        self.assertEqual(doc.invoices[0].igst, Decimal("500.00"))
        self.assertEqual(doc.imports[0].igst, Decimal("36000.00"))
        self.assertEqual(doc.isd_credits[0].igst, Decimal("9000.00"))

    def test_adversarial_import_tax_head_duplicate_boe_and_unknown_section(self) -> None:
        bad_import = {
            "data": {
                "rtnprd": "122026",
                "gstin": BRAND_GSTIN,
                "docdata": {
                    "impg": [
                        {
                            "refdt": "06-12-2026",
                            "portcd": "INNSA1",
                            "boenum": "BOE-BAD",
                            "txval": "1000.00",
                            "igst": "0.00",
                            "cgst": "90.00",
                            "sgst": "90.00",
                            "val": "1180.00",
                        }
                    ]
                },
            }
        }
        doc_bad = parse_gstr2b_json(json.dumps(bad_import))
        self.assertEqual(doc_bad.parse_errors, ())
        self.assertEqual(doc_bad.imports[0].cgst, Decimal("90.00"))
        recon_bad = reconcile_gstr2b(
            doc_bad, [], brand_state="MH", brand_gstin=BRAND_GSTIN
        )
        self.assertEqual(recon_bad.safe_end_state, SafeEndState.HARD_INTEGRITY_BLOCK)
        bad_ex = [
            e for e in recon_bad.exceptions if e.code == "INVALID_2B_IMPORT_TAX_HEAD"
        ]
        self.assertEqual(len(bad_ex), 1)
        self.assertEqual(bad_ex[0].severity, SafeEndState.HARD_INTEGRITY_BLOCK)

        dup_import = {
            "data": {
                "rtnprd": "122026",
                "gstin": BRAND_GSTIN,
                "docdata": {
                    "impg": [
                        {
                            "refdt": "06-12-2026",
                            "portcd": "INNSA1",
                            "boenum": "BOE-DUP",
                            "txval": "20000.00",
                            "igst": "3600.00",
                        },
                        {
                            "refdt": "06-12-2026",
                            "portcd": "INNSA1",
                            "boenum": "BOE-DUP",
                            "txval": "1000.00",
                            "igst": "100.00",
                        },
                    ]
                },
            }
        }
        doc_dup = parse_gstr2b_json(json.dumps(dup_import))
        recon_dup = reconcile_gstr2b(
            doc_dup, [], brand_state="MH", brand_gstin=BRAND_GSTIN
        )
        self.assertEqual(recon_dup.safe_end_state, SafeEndState.NEEDS_REVIEW)
        dup_ex = [e for e in recon_dup.exceptions if e.code == "DUPLICATE_GSTR2B_BOE"]
        self.assertEqual(len(dup_ex), 1)
        self.assertEqual(dup_ex[0].severity, SafeEndState.NEEDS_REVIEW)
        self.assertEqual(dup_ex[0].amount_diff, Decimal("100.00"))
        self.assertEqual(recon_dup.import_goods_count, 1)
        self.assertEqual(recon_dup.import_goods_itc_table_4a1, Decimal("3600.00"))

        unknown_payload = {
            "data": {
                "rtnprd": "122026",
                "gstin": BRAND_GSTIN,
                "docdata": {
                    "b2b": [],
                    "tds": [{"section": "unexpected"}],
                    "empty_unknown": [],
                },
            }
        }
        doc_unknown = parse_gstr2b_json(json.dumps(unknown_payload))
        self.assertEqual(doc_unknown.unknown_sections, ("tds",))
        self.assertEqual(len(doc_unknown.section_counts), 10)
        recon_unknown = reconcile_gstr2b(
            doc_unknown, [], brand_state="MH", brand_gstin=BRAND_GSTIN
        )
        self.assertEqual(recon_unknown.safe_end_state, SafeEndState.NEEDS_REVIEW)
        unk_ex = [
            e for e in recon_unknown.exceptions if e.code == "GSTR2B_UNKNOWN_SECTION"
        ]
        self.assertEqual(len(unk_ex), 1)
        self.assertEqual(unk_ex[0].severity, SafeEndState.NEEDS_REVIEW)
        self.assertEqual(unk_ex[0].bucket, TriageBucket.C)

    def test_portal_ineligible_and_sec17_5_route_to_4d1(self) -> None:
        payload = {
            "data": {
                "rtnprd": "122026",
                "gstin": BRAND_GSTIN,
                "docdata": {
                    "b2b": [
                        {
                            "ctin": SURAT_GSTIN,
                            "trdnm": "Surat Looms",
                            "inv": [
                                {
                                    "inum": "B2B-INEL-PORTAL",
                                    "dt": "03-12-2026",
                                    "itcavl": "N",
                                    "rsn": "Sec 17(5)",
                                    "txval": "1000.00",
                                    "igst": "180.00",
                                }
                            ],
                        }
                    ],
                    "impg": [
                        {
                            "refdt": "04-12-2026",
                            "portcd": "INNSA1",
                            "boenum": "BOE-INEL",
                            "txval": "1000.00",
                            "igst": "200.00",
                            "itcavl": "N",
                        }
                    ],
                    "isd": [
                        {
                            "ctin": BRAND_GSTIN,
                            "trdnm": "Lemon ISD",
                            "doclist": [
                                {
                                    "doctyp": "ISDI",
                                    "docnum": "ISD-INEL",
                                    "docdt": "04-12-2026",
                                    "itcelg": "N",
                                    "itcavl": "Y",
                                    "igst": "300.00",
                                }
                            ],
                        }
                    ],
                    "isda": [
                        {
                            "ctin": BRAND_GSTIN,
                            "trdnm": "Lemon ISD",
                            "doclist": [
                                {
                                    "doctyp": "ISDC",
                                    "docnum": "ISDA-CN-INEL",
                                    "odocnum": "ISD-OLD",
                                    "odocdt": "04-11-2026",
                                    "docdt": "05-12-2026",
                                    "itcelg": "N",
                                    "igst": "400.00",
                                }
                            ],
                        }
                    ],
                },
            }
        }
        doc = parse_gstr2b_json(json.dumps(payload))
        self.assertEqual(doc.parse_errors, ())
        recon = reconcile_gstr2b(
            doc, [], brand_state="MH", brand_gstin=BRAND_GSTIN
        )
        self.assertEqual(recon.ineligible_itc_table_4d1, Decimal("680.00"))
        self.assertEqual(recon.ineligible_count, 4)
        self.assertEqual(recon.gstr3b_table_totals["4(D)(1)"], Decimal("680.00"))
        self.assertEqual(recon.isd_itc_table_4a4, ZERO)
        self.assertEqual(len(recon.items), 4)
        self.assertEqual(
            {item.section for item in recon.items},
            {"b2b", "impg", "isd", "isda"},
        )
        for item in recon.items:
            self.assertEqual(item.status, GSTR2BMatchStatus.INELIGIBLE_SEC_17_5)
            self.assertEqual(item.gstr3b_table, "4(D)(1)")

        sec17_doc = {
            "data": {
                "rtnprd": "122026",
                "gstin": BRAND_GSTIN,
                "docdata": {
                    "b2b": [
                        {
                            "ctin": "27AABCG5544H1ZM",
                            "trdnm": "Spice Garden Restaurant & Cafe",
                            "inv": [
                                {
                                    "inum": "SG-A4-SEC17",
                                    "dt": "12-12-2026",
                                    "itcavl": "Y",
                                    "txval": "1000.00",
                                    "cgst": "90.00",
                                    "sgst": "90.00",
                                    "val": "1180.00",
                                }
                            ],
                        }
                    ]
                },
            }
        }
        restaurant_bill = PurchaseBillDraft(
            bill_id="SEC17-1",
            vendor_name="Spice Garden Restaurant & Cafe",
            vendor_gstin="27AABCG5544H1ZM",
            invoice_no="SG-A4-SEC17",
            invoice_date=date(2026, 12, 12),
            hsn_or_sac="996331",
            description="Restaurant team lunch",
            sec_17_5_hint=True,
            taxable_value=Decimal("1000.00"),
            cgst=Decimal("90.00"),
            sgst=Decimal("90.00"),
            total_amount=Decimal("1180.00"),
            founder_approved=True,
        )
        recon_sec17 = reconcile_gstr2b(
            parse_gstr2b_json(json.dumps(sec17_doc)),
            [restaurant_bill],
            brand_state="MH",
            brand_gstin=BRAND_GSTIN,
        )
        self.assertEqual(recon_sec17.safe_end_state, SafeEndState.NEEDS_REVIEW)
        self.assertEqual(recon_sec17.ineligible_itc_table_4d1, Decimal("180.00"))
        codes = {e.code for e in recon_sec17.exceptions}
        self.assertIn("SEC_17_5_PORTAL_Y_BLOCKED", codes)
        sec_item = [i for i in recon_sec17.items if i.invoice_no == "SG-A4-SEC17"][0]
        self.assertEqual(sec_item.status, GSTR2BMatchStatus.INELIGIBLE_SEC_17_5)
        self.assertEqual(sec_item.gstr3b_table, "4(B)(1)")
        self.assertEqual(sec_item.section, "b2b")
        self.assertEqual(recon_sec17.table_4b1_sec_17_5_reversal, Decimal("180.00"))

    def test_domestic_rcm_book_bill_consumes_rev_2b_row(self) -> None:
        payload = {
            "data": {
                "rtnprd": "122026",
                "gstin": BRAND_GSTIN,
                "docdata": {
                    "b2b": [
                        {
                            "ctin": SURAT_GSTIN,
                            "trdnm": "GTA Transporter",
                            "inv": [
                                {
                                    "inum": "DOM-RCM-1",
                                    "dt": "04-12-2026",
                                    "rev": "Y",
                                    "itcavl": "Y",
                                    "txval": "1000.00",
                                    "igst": "240.00",
                                    "val": "1240.00",
                                }
                            ],
                        }
                    ]
                },
            }
        }
        rcm_bill = PurchaseBillResult(
            bill_id="DOM-RCM-BILL-1",
            safe_end_state=SafeEndState.AUTO_VERIFIED,
            posted_to_ledger=True,
            founder_approved=True,
            source=PurchaseBillSource.TEXT_PASTE,
            filename="",
            extractor_mode="deterministic_text",
            confidence=Decimal("1.00"),
            vendor_name="GTA Transporter",
            vendor_gstin=SURAT_GSTIN,
            vendor_gstin_valid=True,
            invoice_no="DOM-RCM-1",
            invoice_date=date(2026, 12, 4),
            category=ExpenseCategory.LOGISTICS_SERVICE,
            taxable_value=Decimal("1000.00"),
            igst=Decimal("240.00"),
            total_amount=Decimal("1240.00"),
            is_rcm=True,
            rcm_kind=ReverseChargeKind.GOODS_TRANSPORT,
            rcm_igst_payable=Decimal("240.00"),
        )
        recon = reconcile_gstr2b(
            parse_gstr2b_json(json.dumps(payload)),
            [rcm_bill],
            brand_state="MH",
            brand_gstin=BRAND_GSTIN,
        )
        self.assertEqual(recon.rcm_itc_table_4a3, Decimal("240.00"))
        self.assertEqual(recon.rcm_self_assessed_count, 1)
        self.assertEqual(recon.only_in_2b_count, 0)
        self.assertEqual(len(recon.items), 1)
        self.assertEqual(recon.items[0].gstr3b_table, "4(A)(3)")
        self.assertNotIn(
            "GSTR2B_DOMESTIC_RCM_DETECTED",
            {e.code for e in recon.exceptions},
        )

    def test_flat_itcsumm_shorthand_and_flat_impgsez_boe(self) -> None:
        base = {
            "data": {
                "rtnprd": "122026",
                "gstin": BRAND_GSTIN,
                "docdata": {
                    "impgsez": [
                        {
                            "refdt": "06-12-2026",
                            "portcd": "INSAB6",
                            "boenum": "SEZ-FLAT-1",
                            "txval": "1000.00",
                            "igst": "100.00",
                        }
                    ]
                },
                "itcsumm": {
                    "igst": "100.00",
                    "cgst": "0.00",
                    "sgst": "0.00",
                    "cess": "0.00",
                },
            }
        }
        doc = parse_gstr2b_json(json.dumps(base))
        self.assertEqual(doc.parse_errors, ())
        self.assertEqual(doc.imports[0].section, "impgsez")
        self.assertEqual(doc.imports[0].supplier_name, "SEZ Supplier (INSAB6)")
        self.assertTrue(doc.itcsumm.present)
        self.assertTrue(doc.itcsumm.verified)
        base["data"]["itcsumm"]["igst"] = "100.01"
        doc_bad = parse_gstr2b_json(json.dumps(base))
        self.assertFalse(doc_bad.itcsumm.verified)
        self.assertEqual(doc_bad.itcsumm.mismatches[0].path, "itcsumm.igst")
        self.assertEqual(doc_bad.itcsumm.mismatches[0].diff, Decimal("0.01"))


if __name__ == "__main__":
    unittest.main()
