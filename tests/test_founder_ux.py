"""Founder UX smoke tests: plain-English offline assist, clear routing and honest copy."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from src.api.main import app, set_workspace_store
from src.db.store import WorkspaceStore

ROOT = Path(__file__).resolve().parents[1]
FRONTEND_SRC = ROOT / "frontend" / "src"


class TestFounderUX(unittest.TestCase):
    def test_offline_founder_assist_routes_concrete_questions_and_keeps_vague_clear(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = WorkspaceStore(Path(tmp) / "founder_ux.db")
            set_workspace_store(store)
            env_patch = patch.dict(
                os.environ,
                {
                    "LEMON_OFFLINE_MODE": "1",
                    "GEMINI_API_KEY": "",
                    "GOOGLE_API_KEY": "",
                },
            )
            env_patch.start()
            try:
                client = TestClient(app)
                seeded = client.post("/api/v1/workspace/seed-sample")
                self.assertEqual(seeded.status_code, 200)

                concrete = client.post(
                    "/api/v1/founder/assist",
                    json={"question": "When is my GSTR-3B due this month?"},
                )
                self.assertEqual(concrete.status_code, 200)
                self.assertRegex(
                    concrete.json()["reply"], r"^GSTR-3B for \w+ \d{4} is due on 20 \w+ \d{4}\."
                )
                self.assertNotEqual(concrete.json()["mode"], "decisions_clarify")

                vague = client.post(
                    "/api/v1/founder/assist",
                    json={"question": "fix everything"},
                )
                self.assertEqual(vague.status_code, 200)
                self.assertEqual(vague.json()["mode"], "decisions_clarify")
                self.assertEqual(vague.json()["safe_end_state"], "needs_review")
            finally:
                env_patch.stop()
                set_workspace_store(None)

    def test_inbox_and_honest_frontend_copy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = WorkspaceStore(Path(tmp) / "founder_ux_inbox.db")
            set_workspace_store(store)
            try:
                client = TestClient(app)
                r_empty = client.get("/api/v1/founder/inbox")
                self.assertEqual(r_empty.status_code, 200)
                self.assertTrue(r_empty.json()["needs_onboarding"])
                r_profile = client.post(
                    "/api/v1/workspace/profile",
                    json={
                        "brand_name": "Kora Cotton Studio",
                        "brand_state": "KA",
                        "brand_gstin": "",
                        "entity_type": "proprietorship",
                        "prior_fy_turnover_inr": "1200000.00",
                    },
                )
                self.assertEqual(r_profile.status_code, 200)
                r_inbox = client.get("/api/v1/founder/inbox")
                self.assertEqual(r_inbox.status_code, 200)
                self.assertFalse(r_inbox.json()["needs_onboarding"])
            finally:
                set_workspace_store(None)

        wizard = (FRONTEND_SRC / "components" / "WelcomeWizard.tsx").read_text(
            encoding="utf-8"
        )
        self.assertNotIn("Verified GST number", wizard)
        self.assertIn("GSTIN format looks right", wizard)
        gmail = (
            FRONTEND_SRC / "features" / "setup" / "GmailConnectSection.tsx"
        ).read_text(encoding="utf-8")
        self.assertNotIn("BODY.PEEK[]", gmail)
        self.assertNotIn(".env", gmail)


if __name__ == "__main__":
    unittest.main()
