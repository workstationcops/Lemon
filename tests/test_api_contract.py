"""FastAPI contract tests verifying 200 auto_verified and 422 review_draft responses."""

import unittest

from fastapi.testclient import TestClient

from src.api.main import app


class TestAPIContract(unittest.TestCase):
    def setUp(self) -> None:
        self.client = TestClient(app)

    def test_health_endpoint(self) -> None:
        resp = self.client.get("/health")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json(), {"status": "ok", "service": "lemon-d2c-os"})

    def test_gst2_check_auto_verified_200(self) -> None:
        resp = self.client.post(
            "/api/v1/audit/gst2-check",
            json={
                "mrp": "1999.00",
                "discount": "0.00",
                "seller_state": "MH",
                "buyer_state": "MH",
            },
        )
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(body["safe_end_state"], "auto_verified")
        self.assertEqual(body["gst_rate"], "0.05")

    def test_gst2_check_coupon_cliff_returns_422_review_draft(self) -> None:
        resp = self.client.post(
            "/api/v1/audit/gst2-check",
            json={
                "mrp": "2999.00",
                "discount": "449.85",
                "seller_state": "MH",
                "buyer_state": "KA",
            },
        )
        self.assertEqual(resp.status_code, 422)
        body = resp.json()
        self.assertEqual(body["status"], "review_draft")
        self.assertEqual(body["safe_end_state"], "needs_review")
        self.assertEqual(body["result"]["over_tax_risk"], "267.46")

    def test_reconcile_sales_auto_verified_200(self) -> None:
        shopify_csv = (
            "Name,Created at,Financial Status,Fulfillment Status,Payment Method,"
            "Shipping Province,Subtotal,Shipping,Discount Amount,Taxes,Total\n"
            "#1001,2026-12-02,paid,fulfilled,Razorpay,Maharashtra,1903.81,0.00,0.00,95.19,1999.00\n"
        )
        shiprocket_csv = (
            "Channel Order ID,AWB Code,Status,Payment Mode,Order Total,Forward Freight\n"
            "#1001,AWB1,Delivered,Prepaid,1999.00,60.00\n"
        )
        razorpay_csv = (
            "entity_id,order_receipt,type,amount,fee,tax,credit,settlement_utr,settled_at\n"
            "pay_1,#1001,payment,1999.00,39.98,7.20,1951.82,RZP1001,2026-12-05\n"
        )
        resp = self.client.post(
            "/api/v1/reconcile/sales",
            json={
                "seller_state": "MH",
                "shopify_csv": shopify_csv,
                "shiprocket_csv": shiprocket_csv,
                "razorpay_csv": razorpay_csv,
                "recon_date": "2026-12-14",
            },
        )
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(body["safe_end_state"], "auto_verified")
        self.assertEqual(body["net_gst_sales_total"], "1999.00")

    def test_reconcile_sales_pending_cod_returns_422_review_draft(self) -> None:
        shopify_csv = (
            "Name,Created at,Financial Status,Fulfillment Status,Payment Method,"
            "Shipping Province,Subtotal,Shipping,Discount Amount,Taxes,Total\n"
            "#1005,2026-12-06,pending,fulfilled,COD,MH,1427.62,0.00,0.00,71.38,1499.00\n"
        )
        shiprocket_csv = (
            "Channel Order ID,AWB Code,Status,Payment Mode,Order Total,COD Amount,Remitted Amount\n"
            "#1005,AWB5,Delivered,COD,1499.00,1499.00,0.00\n"
        )
        resp = self.client.post(
            "/api/v1/reconcile/sales",
            json={
                "seller_state": "MH",
                "shopify_csv": shopify_csv,
                "shiprocket_csv": shiprocket_csv,
                "razorpay_csv": "",
                "recon_date": "2026-12-14",
            },
        )
        self.assertEqual(resp.status_code, 422)
        body = resp.json()
        self.assertEqual(body["status"], "review_draft")
        self.assertEqual(body["safe_end_state"], "needs_review")
        self.assertEqual(body["result"]["cod_pending_total"], "1499.00")

    def test_cockpit_ui_status_demo_and_rcm_endpoints(self) -> None:
        import re

        r_home = self.client.get("/")
        self.assertEqual(r_home.status_code, 200)
        self.assertIn('id="root"', r_home.text)
        assets = re.findall(r'(?:src|href)="(/static/assets/[^"]+)"', r_home.text)
        self.assertGreaterEqual(len(assets), 2)
        for asset_path in assets:
            self.assertEqual(self.client.get(asset_path).status_code, 200)
        status_resp = self.client.get("/api/v1/status")
        self.assertEqual(status_resp.status_code, 200)
        self.assertGreaterEqual(status_resp.json()["completed_features"], 2)
        demo_resp = self.client.get("/api/v1/demo/sample-month")
        self.assertEqual(demo_resp.status_code, 200)
        self.assertIn("resolved_shiprocket_csv", demo_resp.json())
        rcm_resp = self.client.post(
            "/api/v1/audit/rcm-check",
            json={"usd_amount": "39.00", "fx_rate": "85.00"},
        )
        self.assertEqual(rcm_resp.status_code, 200)
        self.assertEqual(rcm_resp.json()["rcm_igst_18"], "596.70")


if __name__ == "__main__":
    unittest.main()
