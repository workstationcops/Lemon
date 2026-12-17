"""Tests for Sprint C2 quality gates: formal GSTN/NIC JSON schemas + mutation checks."""

from __future__ import annotations

import copy
import json
import unittest
from decimal import Decimal

from checks.validate_gstn_nic_schemas import (
    GSTR1_SCHEMA_PATH,
    GSTR3B_SCHEMA_PATH,
    NIC_EINVOICE_SCHEMA_PATH,
    _build_nic_scenarios,
    _load_validator,
    _parse_gstn_json,
    _schema_errors,
    build_rich_gsp_bundle,
    validate_all_gstn_nic_schemas,
)
from src.engine.multichannel import validate_nic_einvoice_v1_1_payload
from src.export.gstn_gstr1 import (
    dumps_gstn_gstr1_json,
    validate_gstn_gstr1_payload,
)
from src.export.gstn_gstr3b import (
    dumps_gstn_gstr3b_json,
    validate_gstn_gstr3b_payload,
)


class TestC2QualityGate(unittest.TestCase):
    def test_validate_all_gstn_nic_schemas_passes(self) -> None:
        self.assertEqual(validate_all_gstn_nic_schemas(), [])

    def test_schema_gate_rejects_mutated_payloads(self) -> None:
        g1_payload, g3b_payload = build_rich_gsp_bundle()
        g1_validator = _load_validator(GSTR1_SCHEMA_PATH)
        g3b_validator = _load_validator(GSTR3B_SCHEMA_PATH)
        nic_validator = _load_validator(NIC_EINVOICE_SCHEMA_PATH)

        g1 = _parse_gstn_json(dumps_gstn_gstr1_json(g1_payload))
        g3b = _parse_gstn_json(dumps_gstn_gstr3b_json(g3b_payload))
        nic = json.loads(json.dumps(_build_nic_scenarios()[0][1]))

        self.assertEqual(_schema_errors(g1_validator, g1), [])
        self.assertEqual(validate_gstn_gstr1_payload(g1), [])
        self.assertEqual(_schema_errors(g3b_validator, g3b), [])
        self.assertEqual(validate_gstn_gstr3b_payload(g3b), [])
        self.assertEqual(_schema_errors(nic_validator, nic), [])
        self.assertEqual(validate_nic_einvoice_v1_1_payload(nic), [])

        bad_gstin = copy.deepcopy(g1)
        bad_gstin["gstin"] = "27INVALIDGSTIN00"
        self.assertTrue(_schema_errors(g1_validator, bad_gstin))
        self.assertTrue(validate_gstn_gstr1_payload(bad_gstin))

        missing_doc_issue = copy.deepcopy(g1)
        missing_doc_issue.pop("doc_issue", None)
        self.assertTrue(_schema_errors(g1_validator, missing_doc_issue))
        self.assertTrue(validate_gstn_gstr1_payload(missing_doc_issue))

        string_txval = copy.deepcopy(g1)
        string_txval["b2b"][0]["inv"][0]["itms"][0]["itm_det"]["txval"] = "50000.00"
        self.assertTrue(_schema_errors(g1_validator, string_txval))

        low_b2cl = copy.deepcopy(g1)
        low_b2cl["b2cl"][0]["inv"][0]["val"] = Decimal("100000.00")
        self.assertTrue(_schema_errors(g1_validator, low_b2cl))
        self.assertTrue(validate_gstn_gstr1_payload(low_b2cl))

        missing_inter_sup = copy.deepcopy(g3b)
        missing_inter_sup.pop("inter_sup", None)
        self.assertTrue(_schema_errors(g3b_validator, missing_inter_sup))
        self.assertTrue(validate_gstn_gstr3b_payload(missing_inter_sup))

        bad_nic_pin = copy.deepcopy(nic)
        bad_nic_pin["SellerDtls"].pop("Pin", None)
        self.assertTrue(_schema_errors(nic_validator, bad_nic_pin))
        self.assertTrue(validate_nic_einvoice_v1_1_payload(bad_nic_pin))

        bad_nic_date = copy.deepcopy(nic)
        bad_nic_date["DocDtls"]["Dt"] = "2026-12-10"
        self.assertTrue(_schema_errors(nic_validator, bad_nic_date))
        self.assertTrue(validate_nic_einvoice_v1_1_payload(bad_nic_date))


if __name__ == "__main__":
    unittest.main()
