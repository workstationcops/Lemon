# Lemon Automated Feature Acceptance & Judge Report

- **Overall Judge Verdict:** `PASS`
- **Judge Mode:** `live_gemini-3.5-flash-lite`
- **Judge Cost:** `Rs 0.6204`
- **Summary:** All 66 scenarios across 13 features passed with balanced books (Dr == Cr) and strict safe end-states. Founder alerts are clear, actionable, and in plain English.

## Scenarios Checked

### [PASS] F01-S1 — GST 2.0 Apparel Slabs, Coupon Cliff, Dead Zone & Shopify USD RCM
- **Feature:** `F01` | **Status:** `auto_verified` | **Books Balanced:** `True`
- **Detail:** All GST 2.0 & RCM checks matched exact expected values.
- **Numbers Verified:** `normal_5pct_tax=95.20, coupon_cliff_over_tax_risk=267.46, shopify_usd_rcm_igst=596.70`
- **Alerts Verified:**
  - Coupon Cliff Alert: Discount drops pre-tax value to Rs 2427.76 (5% slab), but static 18% Shopify collection yields Rs 388.85 tax vs Rs 121.39 legal tax (Rs 267.46 over-collection risk under CGST Sec 76).
  - MRP Dead Zone (Rs 2625.01 - Rs 2950.00): inclusive price cannot cleanly satisfy both 5% (<= Rs 2500.00 pre-tax) and 18% (> Rs 2500.00 pre-tax) thresholds. Recommend repricing to Rs 2625.00 or >= Rs 2950.01.

### [PASS] F02-S1 — Sample D2C Month: Exact GST Split (CGST==SGST), RTO CN, B2B GSTIN & Alerts
- **Feature:** `F02` | **Status:** `needs_review` | **Books Balanced:** `True`
- **Detail:** Verified exact CGST==SGST (83.29), IGST (268.90), RTO CN-2627-12-0001, B2B GSTIN, pending COD, and weight dispute.
- **Numbers Verified:** `orders=5, b2b_gstin=24ABCDE1234F1Z5, output_cgst_cr=83.29, output_sgst_cr=83.29, output_igst_cr=268.90, rto_cn_no=CN-2627-12-0001, bank_account_dr=7524.41, cod_pending=1499.00, weight_disputes=118.00, trial_balance_dr=11431.23, trial_balance_cr=11431.23`
- **Alerts Verified:**
  - Order #1005 (AWB AWB90005) has a Rs 118.00 Shiprocket weight discrepancy deduction. Raise a weight dispute in Shiprocket before month close.
  - Order #1005 (AWB AWB90005) was delivered, but Rs 1499.00 COD cash has not been paid out by Shiprocket yet.

### [PASS] F02-S2 — Sample D2C Month Resolved: Flips Cleanly to AUTO_VERIFIED & Zero Clearing
- **Feature:** `F02` | **Status:** `auto_verified` | **Books Balanced:** `True`
- **Detail:** Once Order #1005 COD & weight dispute resolved, Bank reached Rs 9,023.41 and clearing accounts hit Rs 0.00.
- **Numbers Verified:** `bank_account_dr=9023.41, cod_remitted=3998.00, cod_pending=0.00, open_alerts=0, trial_balance_dr=11313.23, trial_balance_cr=11313.23`

### [PASS] F02-S3 — App API Boundary: 422 needs_review, 200 auto_verified & 422 hard_integrity_block
- **Feature:** `F02` | **Status:** `auto_verified` | **Books Balanced:** `True`
- **Detail:** Live FastAPI endpoint verified all 3 safe end-states and exact JSON trial balances.
- **Numbers Verified:** `review_http=422, clean_http=200, block_http=422`

### [PASS] F02-S4 — Adversarial Guardrails: RTO Undelivered, coupon_code, Cancelled Cash, Partial-COD Block, Non-INR
- **Feature:** `F02` | **Status:** `hard_integrity_block` | **Books Balanced:** `True`
- **Detail:** Blocked invalid Partial-COD without crash, refused premature CN on RTO Undelivered, caught cancelled-order cash & non-INR.
- **Numbers Verified:** `credit_notes_issued_for=['#902'], exception_codes=['CANCELLED_ORDER_HAS_SETTLEMENT', 'INVALID_PARTIAL_COD_SPLIT', 'NON_INR_ORDER', 'RTO_IN_TRANSIT_PENDING_RECEIPT'], trial_balance_dr=3100.00, trial_balance_cr=3100.00`
- **Alerts Verified:**
  - Order #901 (AWB AWB901) is returning to warehouse (not yet delivered back). Wait until stock reaches your warehouse before issuing a Section 34 GST Credit Note.
  - Cancelled order #903 received Rs 1050.00 on Razorpay but only Rs 0.00 was refunded (Rs 1050.00 open). Refund customer or verify re-ship.
  - Partial-COD order #904 has Shiprocket COD amount Rs 2000.00 exceeding order total Rs 1050.00. Fix the corrupted courier/order amount.
  - Order #905 is billed in USD (not INR). Foreign-currency export orders need LUT/IGST export handling outside domestic GST tables.

### [PASS] F02-A3b — Sprint A3b: IST FY Boundary, v4 CN Sequence, Suspense, HSN Tax Audit & Partial Sec 34 CN
- **Feature:** `F02` | **Status:** `auto_verified` | **Books Balanced:** `True`
- **Detail:** Verified IST FY boundary, SQLite v4 persisted CN sequence via FastAPI, Sales_Tax_Suspense quarantine, HSN tax audit, and partial Section 34 CN.
- **Numbers Verified:** `ist_ok=True, schema_v4=True, persisted_cn_ok=True, suspense_tax_cr=50.00, tax_audit_codes=['ORDER_MISSING_SHIPMENT', 'PREPAID_UNSETTLED', 'TAX_RATE_MISMATCH', 'ZERO_TAX_ON_TAXABLE_GOODS'], partial_cn_no=CN-2627-12-0001`
- **Alerts Verified:**
  - IST UTC 2026-03-31T19:30Z -> IST 2026-04-01 (FY 2026-27)
  - Persistent SQLite v4 CN sequence CN-2627-0001 -> CN-2627-0002
  - Blank buyer state quarantined to Sales_Tax_Suspense Rs 50.00
  - HSN tax audit caught Rs 0 tax on 610910 and coupon-cliff 18% vs 5%
  - Partial refund generated exact Sec 34 CN Rs 1,000 (CGST==SGST 23.81)

### [PASS] F02-UI — Founder OS Web Interface (Astryx Bundle, Status, Sample Month & RCM UI APIs)
- **Feature:** `F02` | **Status:** `auto_verified` | **Books Balanced:** `True`
- **Detail:** Calm Astryx Lemon OS bundle and all interactive backend endpoints responded 200 OK.
- **Numbers Verified:** `home_http=200, assets_ok=7, status_http=200, rcm_igst_18=596.70`

### [PASS] F03-S1 — GST 2.0 Mixed Supply Combo Sec 8(b), Strict 6-Digit HSN, Table 12A/12B & Mod-36 GSTIN
- **Feature:** `F03` | **Status:** `needs_review` | **Books Balanced:** `True`
- **Detail:** Verified exact Mixed Supply CGST==SGST (190.61), strict 6-digit sibling guard (340130->18%), per-piece 5%, Table 12A/12B & Mod-36 GSTIN.
- **Numbers Verified:** `combo_cgst_sgst=190.61==190.61, b2b_igst=500.00, per_piece_rate=0.05, sibling_340130_rate=0.18`
- **Alerts Verified:**
  - Mixed Supply Alert (CGST Section 8(b)): Bundling a 5% item with a 18% item for one combined combo price forces 18% GST on the ENTIRE combo pack. Tip: Show separate itemized prices on the invoice to keep the lower 5% rate on eligible items.
  - HSN '340130' for 'Body Wash' is not in Lemon's verified GST 2.0 D2C catalog (6-digit subheading must match explicitly). Confirm rate against GSTN Table 12 dropdown.

### [PASS] F03-S2 — Meta India 194C TDS, Rs 1L Catch-Up, Sec 206AA, Foreign RCM & Rule 89(5) Edge Cases
- **Feature:** `F03` | **Status:** `needs_review` | **Books Balanced:** `True`
- **Detail:** Verified Sole-Prop >1Cr TDS, Rs 1L catch-up (Rs 1,500), Sec 206AA (20%), Meta Ireland Sec 195 review + RCM & Rule 89(5) edge guards.
- **Numbers Verified:** `meta_india_tds=3000.00, cum_1l_catchup_tds=1500.00, sec206aa_20pct=10000.00, meta_ireland_rcm=18360.00, trapped_services_itc=53333.33`
- **Alerts Verified:**
  - Sole Proprietor > Rs 1 Cr Rule (Finance Act 2020): Even if you are exempt from the Rs 10 Cr digital tax audit, prior-FY turnover > Rs 1 Crore makes Section 194C TDS mandatory!
  - Meta India Action Required: Deposit Rs 3000.00 TDS by 2027-04-30 and upload Form 16A after Q4 FY 26-27 filing to recover Rs 3000.00 as Meta ad credits.
  - Rs 1,00,000 FY Limit Crossed (Total Rs 110000.00): Under Sec 194C, TDS also applies retroactively to your earlier FY bills (Rs 75000.00). Catch-up TDS due on prior untaxed bills: Rs 1500.00 (Total TDS to deposit now: Rs 2200.00).
  - Section 195 non-resident withholding review required: verify India DTAA (Business Profits Art. 7 vs Royalty/FTS Art. 12), collect TRC + Form 10F + No-PE declaration, obtain Form 15CA/15CB (mandatory CA Form 15CB if taxable FY remittance > Rs 5,00,000), and report in Form 27Q (NOT Form 26Q).
  - TRC + Form 10F + No-PE declaration are NOT yet on file; obtain them before remitting to support treaty withholding.
  - Trapped Service ITC Warning (CGST Sec 54(3) + Rule 89(5)): Rs 53333.33 of your 18% Input Services GST credit (Meta Ads, Shiprocket, Razorpay, SaaS) CANNOT be claimed as a cash refund. It stays locked in your GST Credit Ledger unless offset against higher-rate (18%) future sales.

### [PASS] F03-S3 — Rule 46 Invoice, XSS/Overflow Safety & Full F03 API/UI Payload Verification
- **Feature:** `F03` | **Status:** `auto_verified` | **Books Balanced:** `True`
- **Detail:** Verified Rule 46 B2B/B2C invoices, XSS escaping, exact F03 API JSON payloads & zero-500 overflow guards.
- **Numbers Verified:** `b2b_igst=500.00, b2c_cgst_sgst=47.60==47.60, tds_api_amount=3000.00, overflow_http=422`

### [PASS] F03-A3a — Exact CGST==SGST Apparel Invariant, Effective-Date HSN Engine & Per-Company SKU Overrides
- **Feature:** `F03` | **Status:** `auto_verified` | **Books Balanced:** `True`
- **Detail:** Verified exact CGST==SGST odd-paise invariant, pre-Sept-22-2025 vs GST 2.0 rates, 110-entry catalog with unlisted split-rate guards, v3 SKU overrides, and REST endpoints.
- **Numbers Verified:** `catalog_entries=110, odd_paise_cgst_sgst=0.03==0.03, pre_gst2_rate=0.12, gst2_rate=0.05, shampoo_2025_08_15=0.18, custom_340130_rate=0.18`

### [PASS] F03-A6 — Full Indian D2C TDS Register (194C/O/H/J/I/Q/195), SQLite FY Catch-Up & Formula-Safe Form 26Q Export
- **Feature:** `F03` | **Status:** `needs_review` | **Books Balanced:** `True`
- **Detail:** Verified all 7 TDS sections, SQLite-driven 4-bill FY catch-up (Rs 2,100) with March Apr-30 deposit, Sec 195 needs_review + DTAA/Form 27Q review, and formula-injection-safe Challan 281 + Form 26Q exports via FastAPI.
- **Numbers Verified:** `tds_194c_march_due=2027-04-30, tds_194o=200.00, tds_194h=600.00, tds_194j=1200.00, tds_194i_total=6000.00, tds_194q_excess_base=700000.00, tds_195_rcm_igst=18360.00, sqlite_catchup_total=2100.00`
- **Alerts Verified:**
  - Section 195 non-resident withholding review required: verify India DTAA (Business Profits Art. 7 vs Royalty/FTS Art. 12), collect TRC + Form 10F + No-PE declaration, obtain Form 15CA/15CB (mandatory CA Form 15CB if taxable FY remittance > Rs 5,00,000), and report in Form 27Q (NOT Form 26Q).
  - TRC + Form 10F + No-PE declaration are NOT yet on file; obtain them before remitting to support treaty withholding.

### [PASS] F04-S1 — 6 Scattered Purchase Bills, Goods vs Services ITC, Sec 17(5) & Approval Flow
- **Feature:** `F04` | **Status:** `needs_review` | **Books Balanced:** `True`
- **Detail:** Verified Rs 0 PDF extraction, Sec 17(5) food block, Foreign RCM, and <90% confidence approval queue.
- **Numbers Verified:** `initial_goods_itc=4000.00, cleared_goods_itc=4600.00, cleared_services_itc=8426.70, blocked_sec17_5_itc=210.00, rcm_igst=596.70`
- **Alerts Verified:**
  - Foreign USD bill (Shopify International Limited): confirm FX rate Rs 85.00/USD so Lemon can pay Rs 596.70 18% Reverse Charge IGST in Table 3.1(d) and claim Rs 596.70 back in Table 4(A)(3).
  - Foreign SaaS/ad supplier with no valid Indian GSTIN and non-INR currency — 18% Reverse Charge IGST review required.
  - Food/hospitality/personal expense (Spice Garden Restaurant & Cafe): Rs 210.00 GST is BLOCKED under Section 17(5). Lemon will book the expense cleanly without falsely claiming this GST credit — approve to confirm.
  - Blocked restaurant/hospitality SAC code detected — GST input credit is blocked under Section 17(5); held for founder review.
  - Invoice number 'SGP/2627/08?9' is smudged or missing. Fix the exact invoice number so GSTR-2B matching works cleanly.
  - Scan confidence is 45.00% (below Lemon's 90% auto-book threshold). Verify the numbers against the original photo and click Approve.
  - Prompt-injection instructions detected inside untrusted bill evidence; held safely for human review.

### [PASS] F04-S2 — F04 Non-Bypassable Hard Blocks, Other-State CGST Block & Duplicate Prevention
- **Feature:** `F04` | **Status:** `hard_integrity_block` | **Books Balanced:** `True`
- **Detail:** Confirmed broken math/GSTIN never bypassable, other-state CGST blocked, and duplicate bills never double-posted.
- **Numbers Verified:** `broken_posted=False, other_state_blocked_itc=50.00, dup_batch_goods_itc=50.00`
- **Alerts Verified:**
  - Bill math is broken: Taxable Rs 10000.00 + GST Rs 500.00 = Rs 10500.00, which differs from Total Rs 9000.00 by Rs 1500.00.

### [PASS] F04-S3 — F04 API Endpoints, Disallowed File & Overflow Guards & Cockpit UI Presence
- **Feature:** `F04` | **Status:** `auto_verified` | **Books Balanced:** `True`
- **Detail:** Verified F04 samples, extract, upload/overflow 422 safety guards & live Purchase Bill Vault UI.
- **Numbers Verified:** `samples_count=6, bad_extract_http=422, overflow_http=422, bad_upload_http=422`

### [PASS] F04-S4 — Multi-Gmail 1-Click Sync, Cross-Inbox Duplicate Block & SQLite Persistence
- **Feature:** `F04` | **Status:** `auto_verified` | **Books Balanced:** `True`
- **Detail:** Synced 2 Gmail inboxes (4 emails): imported 3 unique D2C bills into SQLite (Rs 800.00 Goods ITC), blocked 1 CC cross-inbox duplicate on first sync and all 4 repeats on second sync.
- **Numbers Verified:** `accounts_synced=2, first_sync_imported=3, cross_inbox_blocked=1, verified_goods_itc=800.00, second_sync_dups_skipped=4`

### [PASS] F04-S5 — Gmail Connector Read-Only Tool Allowlist, SSRF/Path Guards & Setup Steps
- **Feature:** `F04` | **Status:** `auto_verified` | **Books Balanced:** `True`
- **Detail:** Verified read-only Gmail allowlist blocks GMAIL_SEND_EMAIL, SSRF base_url and invalid account IDs are rejected, and missing COMPOSIO_API_KEY serves 3 clean setup steps.
- **Numbers Verified:** `setup_steps_count=3, write_tool_blocked=True, ssrf_blocked=True, disconnect_traversal_blocked=True`

### [PASS] F04-A2 — Sprint A2: Local CSRF Security, Bill AI Hardening, Upload Screening & Packaging
- **Feature:** `F04` | **Status:** `auto_verified` | **Books Balanced:** `True`
- **Detail:** Verified 403 cross-origin/missing-CSRF blocking, untrusted OCR confidence rejection, brand-GSTIN upload screening, httpx runtime dependency, loopback CLI & Start-Lemon.bat.
- **Numbers Verified:** `evil_origin_http=403, missing_csrf_http=403, upload_screened_http=422, injected_bill_confidence=0.50, httpx_runtime=True`

### [PASS] F04-C1B — Modular FastAPI Routers, Safe 500 Handler, UI Cleanup & Direct Local IMAP Sync
- **Feature:** `F04` | **Status:** `auto_verified` | **Books Balanced:** `True`
- **Detail:** Verified modular domain routers, secret-safe global 500 handler, hidden internal SaaS calculators in OpenAPI/built UI, and direct local IMAP read-only fetch + dedup with balanced SQLite books and zero password storage.
- **Numbers Verified:** `router_modules=11, critical_paths_mounted=8, imap_imported_first_sync=1, imap_unsupported_skipped=1, imap_duplicates_second_sync=1, ui_leak_count=0`

### [PASS] F05-S1 — Dec 2026 GSTR-2B ITC Leak Detector, Sec 17(5) Block & WhatsApp Nudges
- **Feature:** `F05` | **Status:** `needs_review` | **Books Balanced:** `True`
- **Detail:** Verified exact Table 4(A)(5) Rs 10,930, Table 4(A)(3) Rs 596.70, Sec 17(5) Rs 210, extra Rs 540, and 2 WhatsApp nudges.
- **Numbers Verified:** `safe_table_4a5=10930.00, rcm_table_4a3=596.70, at_risk_itc=1500.00, sec17_5_blocked_4d1=210.00, only_in_2b_extra=540.00, nudges=2`
- **Alerts Verified:**
  - Value mismatch on FBIN-2627-8841 (Facebook India Online Services Pvt. Ltd.): Books Rs 4500.00 vs GSTR-2B Rs 3600.00 (variance Rs 900.00). Safe claim capped at Rs 3600.00.
  - GSTR-2B marked 'SG/2627/442' (Spice Garden Restaurant & Cafe) as Eligible ('Y'), but Lemon blocked Rs 210.00 under Section 17(5) / state rules and routed it to GSTR-3B Table 4(D)(1).
  - Invoice SGP/2627/089 from Shree Ganesh Packaging Works is MISSING in GSTR-2B! Rs 600.00 GST credit cannot be claimed under Rule 36(4) until the supplier files GSTR-1.
  - Missed bill found in GSTR-2B! Invoice RZP/2627/7712 from Razorpay Software Pvt. Ltd. carries Rs 540.00 ITC that is missing from your Purchase Bill Vault.

### [PASS] F05-S2 — CA Pack: Valid Tally Prime XML (Dr == Cr Vouchers) & Zoho Books CSV
- **Feature:** `F05` | **Status:** `auto_verified` | **Books Balanced:** `True`
- **Detail:** Parsed Tally Prime XML and confirmed every voucher balances to Rs 0.00 alongside Zoho Books CSV.
- **Numbers Verified:** `tally_vouchers=7, zoho_rows_ok=True`

### [PASS] F05-S3 — F05 GSTR-2B APIs, CA Download Endpoints, Wrong-GSTIN Block & Cockpit UI
- **Feature:** `F05` | **Status:** `auto_verified` | **Books Balanced:** `True`
- **Detail:** Verified F05 GSTR-2B sample/reconcile/upload, 4 CA download formats & live F05 Cockpit UI.
- **Numbers Verified:** `sample_http=200, wrong_gstin_http=422, tally_vouchers=7`

### [PASS] F05-A4 — Sprint A4 All 10 GSTR-2B Sections, GSTR-3B Table Routing & Paisa-Exact itcsumm Audit
- **Feature:** `F05` | **Status:** `needs_review` | **Books Balanced:** `True`
- **Detail:** Verified all 10 GSTR-2B sections (b2ba/ecom/impg/impgsez/isd/cdnra), Table 4(A)(1) Rs 36,900, Table 4(A)(4) Rs 2,000, Table 4(A)(5) Rs 770, paisa-exact itcsumm match and 1-paisa (Rs 0.01) mismatch review.
- **Numbers Verified:** `table_4a1_imports=36900.00, table_4a4_isd=2000.00, table_4a5_net=770.00, itcsumm_verified=True, one_paisa_diff=0.01`
- **Alerts Verified:**
  - GSTR-2B itcsumm summary does not match parsed docdata by Rs 0.01: itcsumm.itcavl.nonrevsup.b2ba.igst: reported Rs 500.01 vs parsed Rs 500.00
  - Supplier Credit Note A4-CNRA-1 from Surat Looms reduces your eligible GSTR-2B ITC by Rs 90.00.

### [PASS] F06-S1 — SQLite Persistence Across Reopen & Approval Queue ITC Unlock
- **Feature:** `F06` | **Status:** `needs_review` | **Books Balanced:** `True`
- **Detail:** Seeded SQLite workspace, fixed BILL-06 & approved BILL-04, reopened DB and confirmed exact persisted Dr==Cr totals.
- **Numbers Verified:** `verified_goods_itc=4600.00, verified_rcm_igst=596.70, pending_count=1`

### [PASS] F06-S2 — Grounded Plain-English Founder Chat (Zero Hallucinations Across Empty & Seeded DB)
- **Feature:** `F06` | **Status:** `needs_review` | **Books Balanced:** `True`
- **Detail:** Verified empty-DB safeguard and exact grounded Rupee citations across ITC, COD, and Sec 17(5) questions.
- **Numbers Verified:** `empty_mode=deterministic_grounded, itc_citations=3, cod_cited=True`

### [PASS] F06-S3 — F06 Workspace REST APIs, Fail-Closed Approvals & 2-Pane Persistent UI
- **Feature:** `F06` | **Status:** `auto_verified` | **Books Balanced:** `True`
- **Detail:** Verified F06 SQLite workspace APIs, non-bypassable 422 smudge guard, chat persistence & 2-pane UI.
- **Numbers Verified:** `seed_http=200, bad_approve_http=422, fix_approve_http=200, chat_http=200`

### [PASS] F06-A1 — Sprint A1 Period Partitioning, Vendor Uniqueness, 24-Thread Concurrency & ZIP Backup/Restore
- **Feature:** `F06` | **Status:** `auto_verified` | **Books Balanced:** `True`
- **Detail:** Verified PRAGMA user_version>=2, Nov/Dec GSTR-2B period isolation, 2-vendor INV-001 uniqueness, 24-thread BEGIN IMMEDIATE concurrency, and SHA-256 ZIP backup/restore.
- **Numbers Verified:** `schema_version=6, dec_missing_in_2b=0, total_bills_restored=15, conc_errors=0`

### [PASS] FOUNDER-UX — Calm Founder OS Inbox, Welcome Trigger & Plain-English Intent Routing
- **Feature:** `F06` | **Status:** `auto_verified` | **Books Balanced:** `True`
- **Detail:** Verified empty welcome trigger, plain-English To-Do inbox & deterministic Ask Lemon intent routing.
- **Numbers Verified:** `empty_onboarding=True, seeded_pending=6, price_over_tax_risk=267.46, rcm_igst_18=596.70`

### [PASS] F07-S1 — Udyam NIC 2008 Advisor (Trader NIC Trap & TM Savings) + CBIC 03/2025 REG-01 Pre-Flight
- **Feature:** `F07` | **Status:** `auto_verified` | **Books Balanced:** `True`
- **Detail:** Verified Apr 2025 Udyam NIC picker, Trader NIC 47912 guard, Rs 9,000 TM savings & CBIC 03/2025 REG-01 checks.
- **Numbers Verified:** `brand_tm_savings=9000.00, trader_nic=47912, reg_clean_pct=100`
- **Alerts Verified:**
  - Pure resellers/traders MUST select Trading NIC 47912 (Retail via e-commerce) and NEVER falsely pick a Manufacturing NIC. Under RBI/MSME rules, NIC 45/46/47 traders get Priority Sector Bank Lending ONLY — NOT MSME Samadhaan delayed-payment protection and NOT Sec 43B(h).
  - Landlord/Owner name on the Rent Agreement/NOC does NOT match the Electricity/Property Tax Bill — this triggers automatic REG-03 rejection unless an ownership transfer chain or sub-lease NOC is attached.

### [PASS] F07-S2 — Launch Coupon Cliff Simulator & Trademark Phonetic Pre-Check
- **Feature:** `F07` | **Status:** `needs_review` | **Books Balanced:** `True`
- **Detail:** Verified Rs 26,746/mo Coupon Cliff leak, Dead-Zone flag, ZARA phonetic hit & clean KoraVibe screen.
- **Numbers Verified:** `monthly_sec76_leak=26746.00, zarra_conflicts=1, koravibe_fee=9000.00`
- **Alerts Verified:**
  - MRP Dead Zone (Rs 2,625.01–Rs 2,950.00)! Dropping MRP from Rs 2799.00 to Rs 2,625.00 cuts GST from 18% to 5% and protects your margin.
  - Coupon Cliff Trap! Customer paid Rs 2549.15 (legal GST is 5% = Rs 121.39), yet 18%-tagged MRP leaks Rs 267.46/unit (Rs 26746.00/mo). Price MRP at Rs 2,625.00 or fix checkout tax.

### [PASS] F07-S3 — F07 Free Launch Toolkit REST APIs, Overflow 422 Guards & 4-Tab UI
- **Feature:** `F07` | **Status:** `auto_verified` | **Books Balanced:** `True`
- **Detail:** Verified all 6 Launch Toolkit endpoints, zero-500 overflow guards & live 4-tab UI.
- **Numbers Verified:** `udyam_http=200, reg01_http=200, pricing_http=422, tm_http=422`

### [PASS] F07-S4 — Guided Browser Co-Pilot: Udyam Walkthrough, REG-01 Pre-Flight Block & SQLite Log
- **Feature:** `F07` | **Status:** `auto_verified` | **Books Balanced:** `True`
- **Detail:** Blocked REG-01 name-mismatch before opening portal and walked Free Udyam MSME Co-Pilot end-to-end across 5 Human-Gated steps saving Rs 3,000.00.
- **Numbers Verified:** `reg01_trap_blocked=True, udyam_final_status=completed, estimated_savings_inr=3000.00, saved_sessions=2`

### [PASS] F07-S5 — Browser Co-Pilot Anti-Bypass Guard, .gov.in Allowlist & Live Co-Pilot UI
- **Feature:** `F07` | **Status:** `auto_verified` | **Books Balanced:** `True`
- **Detail:** Verified non-.gov.in URL block, CAPTCHA pre-fill firewall, 422 bypass hard block, AI safety refusal & Astryx Browser Co-Pilot panel.
- **Numbers Verified:** `url_blocked=True, captcha_field_blocked=True, bypass_http=422, ask_guard_mode=safety_policy_guard`

### [PASS] F07-S6 — Unrestricted Public Website Co-Pilot: Custom URL Browse, Live Navigate & SSRF/Action Guards
- **Feature:** `F07` | **Status:** `auto_verified` | **Books Balanced:** `True`
- **Detail:** Verified Browser Co-Pilot opens any public HTTPS website (Startup India -> FSSAI FoSCoS), reads page state cleanly, and blocks localhost/169.254 SSRF & payment clicks.
- **Numbers Verified:** `public_https_ok=True, ssrf_blocked=True, navigated_url=https://foscos.fssai.gov.in, pay_click_http=422`

### [PASS] F08-S1 — Shopify 2026-07 GST 2.0 Audit, Managed Mode Diffs & Unlisted HSN Hold
- **Feature:** `F08` | **Status:** `needs_review` | **Books Balanced:** `True`
- **Detail:** Audited 6 Shopify 2026-07 SKUs with zero deprecated collectionAddProducts.
- **Numbers Verified:** `products_scanned=6, executable_diffs=8, holds=3, coupon_cliff_leak=26746.00`
- **Alerts Verified:**
  - Coupon Cliff Sec 76 risk Rs 26746.00/mo flagged cleanly.
  - 340130 body wash held for CA review (never auto-synced to 5%).

### [PASS] F08-S2 — F08 Human-Approval Gate, Legacy API Block & SSRF Defense
- **Feature:** `F08` | **Status:** `hard_integrity_block` | **Books Balanced:** `True`
- **Detail:** Verified fail-closed human approval gate & Rs 0 offline 2026-07 simulation.
- **Numbers Verified:** `simulated_mutations=8, mode=offline_simulation`
- **Alerts Verified:**
  - Blocked unapproved apply, non-executable hold apply, <2026-07 API & SSRF hosts.

### [PASS] F08-S3 — F08 Shopify 2026-07 REST APIs, SQLite Audit Trail & Live UI
- **Feature:** `F08` | **Status:** `auto_verified` | **Books Balanced:** `True`
- **Detail:** Verified sample-catalog, audit, apply-diffs, Policy 1.2.1 UI & SQLite audit log.
- **Numbers Verified:** `sample_http=200, audit_http=422, apply_http=200, applied_count=8`

### [PASS] F09-S1 — F09 IMS Deemed-Accept Guard, Sec 17(5) 4(D)(1) & Rule 88A Cash RCM
- **Feature:** `F09` | **Status:** `auto_verified` | **Books Balanced:** `True`
- **Detail:** Verified IMS->2B recomputation, deemed-accept protection, and exact GSTR-3B cash.
- **Numbers Verified:** `net_2b_itc=6830.00, sec17_5_4d1=210.00, cash_rcm=596.70, total_cash=7070.00`
- **Alerts Verified:**
  - Blocked GSTR-3B staging until unrecognized IMS-05 bill rejected.
  - Kept Sec 17(5) Rs 210 in Table 4(D)(1) and Foreign RCM Rs 596.70 in Cash.

### [PASS] F09-S2 — F09 Rule 26(1) Director DSC Mandate, Form GSTR-1A & Rule 88D DRC-01C Block
- **Feature:** `F09` | **Status:** `hard_integrity_block` | **Books Balanced:** `True`
- **Detail:** Verified Rule 26(1), single-use Form GSTR-1A, and Rule 88D guards cleanly.
- **Numbers Verified:** `gstr1a_cash=7570.00`
- **Alerts Verified:**
  - Blocked Pvt Ltd EVC OTP, generated GSTR-1A amendment, and blocked excess ITC.

### [PASS] F09-S3 — F09 GSP REST APIs, Offline Sandbox Staging, SQLite Audit Trail & Live UI
- **Feature:** `F09` | **Status:** `auto_verified` | **Books Balanced:** `True`
- **Detail:** Verified sample-bundle, prepare-returns, Rs 0 GSP sandbox staging & live F09 UI.
- **Numbers Verified:** `sample_http=200, prep_http=200, stage_http=200`

### [PASS] F09-A5a — F09-A5a Official GSTN GSTR-1/3B Compiler, Opening Credit Ledger & Idempotent Tally Masters
- **Feature:** `F09` | **Status:** `auto_verified` | **Books Balanced:** `True`
- **Detail:** Compiled from SQLite books, validated official GSTR-1/GSTR-3B JSON schemas, and verified idempotent Tally XML LEDGER masters + GUID/REMOTEID.
- **Numbers Verified:** `prep_http=200, outward_lines=2, rcm_igst=1530.00, opening_igst=500.00, gstr1_schema_errors=0, gstr3b_schema_errors=0, tally_masters_before_vouchers=True`
- **Alerts Verified:**
  - Official GSTN GSTR-1 B2CL > Rs 1L & Table 3.2 inter-state supplies verified.
  - Opening Electronic Credit Ledger & Foreign SaaS RCM cash settled cleanly.

### [PASS] F09-A5b — F09-A5b Monthly Filing UI Wiring: Real Company Sales + SaaS RCM, Opening Credit Ledger & Official Downloads
- **Feature:** `F09` | **Status:** `auto_verified` | **Books Balanced:** `True`
- **Detail:** Verified real-company monthly filing UI wiring, exact sales/RCM/credit-ledger numbers, official GSTR-1/GSTR-3B offline JSON, balanced Tally XML and rebuilt static bundle endpoints.
- **Numbers Verified:** `prep_http=200, outward_lines=3, rcm_igst=596.70, total_cash_payable=20900.00, tally_xml_ok=True, static_bundle_ok=True`
- **Alerts Verified:**
  - Real non-sample company compiled GSTR-1/GSTR-3B from SQLite without outward_lines/rcm_taxable_value payload hacks.
  - Opening Electronic Credit Ledger, Foreign SaaS RCM, official offline JSON and Tally downloads verified.

### [PASS] F10-S1 — F10 Statutory Calendar: QRMP 22nd vs 24th Groups, March TDS Apr-30 & OPC Sep-27 AOC-4
- **Feature:** `F10` | **Status:** `needs_review` | **Books Balanced:** `True`
- **Detail:** Verified QRMP state groups (24th DL vs 22nd MH), March TDS Apr-30, OPC Sep-27 & >5Cr QRMP block.
- **Numbers Verified:** `dl_qrmp_3b=2027-01-24, mh_qrmp_3b=2027-01-22, march_tds=2027-04-30, opc_aoc4=2026-09-27`

### [PASS] F10-S2 — F10 Honest Govt Schemes: Pvt Ltd LUT/Udyam Math & Sole-Prop/Trader Exclusions
- **Feature:** `F10` | **Status:** `needs_review` | **Books Balanced:** `True`
- **Detail:** Verified exact Rs 9,000 Udyam TM rebate + Rs 1,20,000 LUT cash-flow vs honest Rs 0 Sole Prop/Trader checks.
- **Numbers Verified:** `growth_tm_savings=9000.00, growth_lut_cashflow=120000.00, sole_prop_tm_savings=0.00`
- **Alerts Verified:**
  - Register free Udyam MSME BEFORE filing Form TM-A to unlock Rs 9000.00 direct govt fee savings.
  - File free Export LUT (RFD-11) before shipping exports to keep Rs 120000.00 IGST out of cash lock-up.

### [PASS] F10-S3 — F10 Ledger-Triggered SQLite Hydration, REST Endpoints & Live Cockpit View
- **Feature:** `F10` | **Status:** `needs_review` | **Books Balanced:** `True`
- **Detail:** Verified SQLite workspace hydration (Rs 596.70 RCM & Sec 17(5) alert), F10 APIs & #view-f10 UI.
- **Numbers Verified:** `sample_http=200, overview_http=422, schemes_http=200, alerts_triggered=11`

### [PASS] F11-S1 — F11 HDFC Bank CSV Recon, GSTR-2B Verified Fee ITC, RBI AA & Live Sync Block
- **Feature:** `F11` | **Status:** `auto_verified` | **Books Balanced:** `True`
- **Detail:** Verified Dec 2026 HDFC CSV recon, unverified-to-GSTR-2B fee ITC, suspense clearing & RBI AA/live blocks.
- **Numbers Verified:** `initial_suspense=4500.00, missing_cod=1499.00, unverified_fee_gst=18.00, verified_fee_gst=18.00, clean_closing=130520.41`

### [PASS] F11-S2 — F11 2-GSTP Pod Capacity (55 Brands @ Rs 5,999), Rule 83(8) Scope & Policy 1.2.1
- **Feature:** `F11` | **Status:** `auto_verified` | **Books Balanced:** `True`
- **Detail:** Verified 2-GSTP pod ~47% GM economics, ICAI/Rule 83(8) scope blocks & Shopify Policy 1.2.1 isolation.
- **Numbers Verified:** `pod_55_gm_pct=47.70, pod_55_gp_inr=2861.57, t1_shopify_fee_pct=4.40`

### [PASS] F11-S3 — F11 Banking/Pod REST APIs, SQLite Audit Trail & Live Workbench View
- **Feature:** `F11` | **Status:** `auto_verified` | **Books Balanced:** `True`
- **Detail:** Verified F11 CSV-only banking recon, disabled live sync block, pod evaluation, Policy 1.2.1 endpoints, SQLite audit log & #view-f11 UI.
- **Numbers Verified:** `sample_http=200, recon_http=200, live_block_http=422, pod_http=422, policy_http=200`

### [PASS] F11-B1a — F11-B1a Top-6 Bank CSV Parsers, CC/OD Negative Balances, Unverified Fee ITC & Disabled Live Sync
- **Feature:** `F11` | **Status:** `auto_verified` | **Books Balanced:** `True`
- **Detail:** Verified messy HDFC/ICICI/SBI/Axis/Kotak/IDFC CSV parsing, negative CC/OD recon, GSTR-2B bank-charge ITC split & disabled live bank sync.
- **Numbers Verified:** `parsed_counts={"hdfc": 2, "icici": 2, "sbi": 2, "axis": 2, "kotak": 3, "idfc_first": 2}, od_closing=-40000.00, unverified_fee_gst=18.00, verified_fee_gst=18.00, live_mode=disabled`

### [PASS] F12-S1 — Amazon/Flipkart 0.5% Sec 52 TCS, Blinkit/Zepto B2B POs, Stock Transfers & APOB
- **Feature:** `F12` | **Status:** `needs_review` | **Books Balanced:** `True`
- **Detail:** Verified 0.5% ECO TCS, zero-TCS B2B Blinkit/Zepto POs, Schedule I stock transfers & HR APOB warehouse detection.
- **Numbers Verified:** `net_sales=570000.00, stock_transfer=80000.00, statutory_tcs=1600.00, tcs_variance_before_fix=500.00`
- **Alerts Verified:**
  - Sec 52 TCS Mismatch (MC-FLK-02 — flipkart): Marketplace deducted Rs 1000.00 TCS, whereas Notification 15/2024-CT (0.5% on net taxable Rs 100000.00) requires Rs 500.00 (variance Rs 500.00). Check for stale 1% TCS or missing sales returns deduction.
  - Quick-Commerce PO Short-Receipt (MC-BLK-03): Dark-store GRN deducted Rs 4200.00. Issue a Sec 34 Credit Note OR raise a PoD dispute so GST output & receivable match.
  - APOB Warehouse Alert (MC-AMZ-HR-06): Inventory shipped from 'HR' warehouse (Amazon FBA/Flipkart FBF), but 'HR' has NO active GSTIN in your brand registry. Register an Additional Place of Business / GSTIN in that state.

### [PASS] F12-S2 — Mandatory April 2025 ISD Form GSTR-6 Pro-Rata Split & E-Invoicing 30-Day IRP Rule
- **Feature:** `F12` | **Status:** `auto_verified` | **Books Balanced:** `True`
- **Detail:** Verified Rule 39(1) ISD IGST/CGST/SGST pro-rata split, Apr 2025 cross-charge block, SHA-256 IRN & >=Rs 10Cr 30-day block.
- **Numbers Verified:** `isd_eligible=28000.00, isd_ineligible=1000.00, irn_len=64, irp_30d_blocked=True`

### [PASS] F12-B1b — Amazon/Flipkart CSV Parsers, Multichannel Dr==Cr E2E & Official NIC E-Invoice v1.1
- **Feature:** `F12` | **Status:** `auto_verified` | **Books Balanced:** `True`
- **Detail:** Verified real Amazon MTR (B2C+B2B, UTC boundary -> IST) + Settlement V2 TSV and Flipkart Sales/Tax + Settlement CSV parsing through Dr==Cr reconciliation with 0.5% Sec 52 TCS and TDS 194-O, plus numeric NIC v1.1 payload validation, STF->B2B, export SupTyp, foreign buyer placeholders, PIN block and preview labels.
- **Numbers Verified:** `tot_inv_val=157500, seller_pin=400051, buyer_pin=560001, stf_suptyp=B2B, export_lut_suptyp=EXPWOP, reported_tds_194o=180.00, amazon_lines=2, amazon_statutory_tcs=750.00, amazon_reported_tds_194o=150.00, flipkart_lines=1, flipkart_statutory_tcs=500.00`
- **Alerts Verified:**
  - Supplier PIN '12345' must be a valid 6-digit Indian PIN and cannot be 999999 (the exporter is located in India).

### [PASS] F12-S3 — F12 Multi-Channel, ISD & E-Invoice REST APIs, SQLite Audit & Live Cockpit View
- **Feature:** `F12` | **Status:** `auto_verified` | **Books Balanced:** `True`
- **Detail:** Verified all F12 REST endpoints, SQLite audit trail events & live #view-f12 UI.
- **Numbers Verified:** `recon_http=200, isd_http=200, einv_http=200, audit_events_count=3`

### [PASS] F13-S1 — ROC Sec 403 Uncapped Rs 100/d Fees, INC-20A, MSME-1 & LLP Rule 24 Exemption
- **Feature:** `F13` | **Status:** `needs_review` | **Books Balanced:** `True`
- **Detail:** Verified Rs 6,200 uncapped AOC-4/MGT-7A fee, MSME-1, INC-20A overdue block & LLP Rule 24 audit exemption.
- **Numbers Verified:** `pvt_ltd_late_fee=6200.00, annual_return_form=MGT-7A, llp_audit_required=False`
- **Alerts Verified:**
  - Form AOC-4 overdue by 46 days (due 2026-10-30): Rs 4600.00 uncapped Rs 100/day additional filing fee accrued (Sec 403 fees are NOT halved by Sec 446B!).
  - Form MGT-7A overdue by 16 days (due 2026-11-29): Rs 1600.00 uncapped Rs 100/day additional fee accrued.
  - Form MSME-1 Required (Rs 185000.00 unpaid > 45 days to Micro/Small vendors): ROC Sec 405 reporting mandatory (penalty Rs 20,000 + Rs 1,000/day, halved under Sec 446B for Small Co) AND unpaid year-end MSME dues risk Income Tax disallowance under Sec 43B(h)!

### [PASS] F13-S2 — G.S.R. 943(E) Triennial DIR-3 KYC & 0%-Commission ICAI/Sec 144 CA Handoff
- **Feature:** `F13` | **Status:** `auto_verified` | **Books Balanced:** `True`
- **Detail:** Verified G.S.R. 943(E) 30-day DIR-3 KYC alert, clean SHA-256 Data Room & ICAI/Sec 144 hard blocks.
- **Numbers Verified:** `kyc_fee_trap=5000.00, platform_commission=0.00, sha256_len=64`

### [PASS] F13-S3 — F13 ROC, DIR-3 KYC & CA Data Room REST APIs, SQLite Audit & Live Cockpit View
- **Feature:** `F13` | **Status:** `auto_verified` | **Books Balanced:** `True`
- **Detail:** Verified all F13 REST endpoints, SQLite audit trail events & Astryx UI.
- **Numbers Verified:** `roc_http=200, kyc_http=200, handoff_http=200, audit_events_count=3`

### [PASS] F13-B2 — 1-Click SHA-256 Verified Complete CA Audit Pack ZIP & Honest ROC Data Room
- **Feature:** `F13` | **Status:** `hard_integrity_block` | **Books Balanced:** `True`
- **Detail:** Verified 1-click Complete CA Audit Pack ZIP: valid GSTR-1/3B schemas, Tally XML masters/GUIDs/Dr==Cr, balanced Trial Balance, PDF byte match, every MANIFEST SHA-256 digest and honest ROC Deadline Tracker & CA Audit Data Room positioning.
- **Numbers Verified:** `pack_http=200, files_count=14, manifest_checksums=14, original_bills_count=1, tally_vouchers=4, trial_balance_dr=146761.23, zip_sha256_prefix=fdcd2822734ad61e`

### [PASS] F13-B3 — Frontend Reliability, Dynamic Filing Period, Company/GSTIN Switcher & Verified Backup/Restore
- **Feature:** `F13` | **Status:** `auto_verified` | **Books Balanced:** `True`
- **Detail:** Verified dynamic IST/MMYYYY defaults, zero hardcoded dates in frontend source, no SSE fallback re-POST, multi-company/GSTIN switching with needs_onboarding=False, SHA-256 verified backup/restore, and rebuilt static bundle serving.
- **Numbers Verified:** `active_period=122026, dynamic_defaults_ok=True, hardcoded_dates_ok=True, sse_no_retry_ok=True, bundle_wiring_ok=True, switcher_ok=True, restore_ok=True, assets_ok=True`

### [PASS] C2-STRICT-GATE — Strict CI Quality Gate: AST Sensors, Security Lint, Mypy, Frontend Build, JSON Schemas & Fuzz
- **Feature:** `F13` | **Status:** `auto_verified` | **Books Balanced:** `True`
- **Detail:** Verified expanded decimal/AI-boundary AST sensors (src/ingest, src/api, urllib.request, playwright allowed only in src/ai), plus official GSTN/NIC Draft 2020-12 schema positives and negative mutations.
- **Numbers Verified:** `repo_ai_clean=True, repo_money_clean=True, ingest_float_caught=True, api_float_caught=True, urllib_caught=True, playwright_caught=True, urllib_parse_allowed=True, ai_playwright_allowed=True, schema_gate_ok=True`

### [PASS] C3-PACKAGING-SECURITY — Lazy Frontend Bundle (<400 KB), Keyring Secrets, and Windows Desktop Packaging
- **Feature:** `F13` | **Status:** `auto_verified` | **Books Balanced:** `True`
- **Detail:** Verified lazy-split entry JS 30 KB (< 400 KB, 29 lazy chunks), keyring/config secret roundtrip with masked status, clean .env.example, and Windows packaging artifacts.
- **Numbers Verified:** `bundle_ok=True, entry_js_bytes=30441, lazy_js_chunks=29, secrets_ok=True, env_example_ok=True, packaging_ok=True`

### [PASS] D1-DECISIONS-GATEWAY — Calibrated Gemini Decisions Gateway: Validators, Untrusted Framing, Cache, Budget & Dual Gate
- **Feature:** `F13` | **Status:** `auto_verified` | **Books Balanced:** `True`
- **Detail:** Verified offline Decisions gateway with strict Decimal probabilities/costs, anti-injection evidence framing, SHA-256 cache, per-feature INR budget cap, dual acceptance gate, and documented .env.example/.gitignore settings.
- **Numbers Verified:** `framing_ok=True, validator_ok=True, gate_ok=True, gateway_ok=True, env_ok=True, transport_calls=1, ledger_rows=1`

### [PASS] D2-BILL-GATEKEEPER — Multimodal Bill & Gmail Document Gatekeeper: Rs 0 Fast-Path, Safety Gates & Golden Evals
- **Feature:** `F13` | **Status:** `auto_verified` | **Books Balanced:** `True`
- **Detail:** Verified Rs 0 deterministic wrong-GSTIN/unsupported-binary rejection, mocked Decisions multimodal PDF acceptance, proforma skip, blurry scan quarantine, prompt-injection quarantine, and 20-case golden offline eval at Rs 0 (k=3).
- **Numbers Verified:** `fast_path_ok=True, decisions_ok=True, golden_ok=True, golden_cases=20, golden_calls=57, golden_inr=0, mocked_http_calls=4`

### [PASS] D3-BILL-TAX-CLASSIFIER — Bill Expense, Sec 17(5) & Foreign RCM Classifier: Fast-Paths, Calibrated Gates & Golden Evals
- **Feature:** `F13` | **Status:** `auto_verified` | **Books Balanced:** `True`
- **Detail:** Verified Rs 0 HSN/domestic fast-paths, disguised Sec 17(5), unknown foreign SaaS RCM, ambiguous manual quarantine, adversarial injection quarantine, deterministic hard locks, and 22-case golden offline eval at Rs 0 (k=3).
- **Numbers Verified:** `fast_path_ok=True, gates_ok=True, locks_ok=True, golden_ok=True, golden_cases=22, golden_calls=57, golden_inr=0, sec_17_5_recall=1`

### [PASS] D4-BANK-TRIAGE — Unmatched Bank Statement Suspense Triage: Batched Decisions, Rs 0 Matched Rows & Safety Copy
- **Feature:** `F13` | **Status:** `auto_verified` | **Books Balanced:** `True`
- **Detail:** Verified HDFC CSV reconciliation with 2 Rs 0 matched rows and 3 unmatched suspense rows: single batched Decisions call, bank-charge 18% GST parked in Unverified ITC pending GSTR-2B, ambiguous/adversarial quarantine to manual_review, auto_post_allowed always False, zero narration echo, and 100% deterministic balance/trial-balance preservation.
- **Numbers Verified:** `deterministic_ok=True, offline_ok=True, mocked_decisions_ok=True, router_ok=True, eligible_rows=3, matched_rows=2, mocked_calls=1, closing_balance=132964.00, unmatched_suspense_inr=16918.00`

### [PASS] D5-HSN-MATCHER — Shopify & Catalog GST 2.0 HSN Matcher: Batched Suggestions, 1-Click Founder Override & Rs 0 Fast-Path Re-Audit
- **Feature:** `F13` | **Status:** `auto_verified` | **Books Balanced:** `True`
- **Detail:** Verified Shopify audit attaches a calibrated 610910 (5% GST) HSN suggestion without mutating diffs/safe_end_state/Shopify/SQLite, founder confirmation via POST /api/v1/hsn/overrides persists the SKU override, and the next audit skips Decisions completely at Rs 0 through the deterministic fast path.
- **Numbers Verified:** `first_audit_http=422, second_audit_http=422, mocked_http_calls=1, suggestions_before_override=1, suggestions_after_override=0, suggested_hsn=610910, suggested_gst_rate_pct=5.00, override_saved=True, deterministic_fields_preserved=True`

### [PASS] D6-INTENT-SAFETY-GSTR2B — Founder Intent Router & Browser Safety Guard + GSTR-2B Near-Match Suggestions (Offline Mocked Decisions)
- **Feature:** `F13` | **Status:** `auto_verified` | **Books Balanced:** `True`
- **Detail:** Verified Block 5 founder intent routing (Hinglish GST route, ambiguous clarify, zero duplicate Decisions calls), subtle browser OTP safety block on helper and action endpoints, and Block 6 GSTR-2B near-match advisory suggestions with auto_claim_allowed=False and verified ITC totals unchanged.
- **Numbers Verified:** `founder_gst_route_ok=True, ambiguous_clarify_ok=True, chat_zero_duplicate_ok=True, browser_ask_helper_ok=True, browser_action_block_ok=True, gstr2b_reconcile_suggestion_ok=True, gstr2b_upload_suggestion_ok=True, suggestions_attached=1, verified_itc_preserved=True, mock_http_calls=6`

## Judge Findings

- {'feature': 'F01', 'scenario': 'F01-S1', 'findings': ['Coupon Cliff alert quantifies Rs 267.46 over-collection risk under CGST Sec 76.', 'MRP Dead Zone alert recommends repricing to Rs 2625.00 or >= Rs 2950.01.']}
- {'feature': 'F02', 'scenario': 'F02-S1', 'findings': ['Weight dispute and pending COD alerts include specific order IDs and amounts.']}
- {'feature': 'F02', 'scenario': 'F02-S4', 'findings': ['Cancelled order alert specifies Rs 1050.00 open amount and refund action.', 'Partial-COD alert flags Rs 2000.00 exceeding Rs 1050.00 order total.']}
- {'feature': 'F03', 'scenario': 'F03-S2', 'findings': ['Meta India TDS alert breaks down Rs 3000.00 deposit and Rs 1500.00 catch-up.', 'Trapped ITC alert quantifies Rs 53333.33 locked credit under Rule 89(5).']}
- {'feature': 'F04', 'scenario': 'F04-S1', 'findings': ['Sec 17(5) alert blocks Rs 210.00 food GST credit with approval option.', 'Foreign RCM alert specifies Rs 596.70 IGST and Table 3.1(d) claim.']}
- {'feature': 'F05', 'scenario': 'F05-S1', 'findings': ['GSTR-2B variance alert quantifies Rs 900.00 difference and safe Rs 3600.00 claim.', 'Missing invoice alert specifies Rs 600.00 ITC and Rule 36(4) dependency.']}
- {'feature': 'F07', 'scenario': 'F07-S2', 'findings': ['Coupon Cliff alert quantifies Rs 26746.00/mo leak and Rs 2625.00 MRP fix.', 'Trademark conflict alert specifies ZARA phonetic hit and KoraVibe fee.']}
- {'feature': 'F12', 'scenario': 'F12-S1', 'findings': ['TCS variance alert quantifies Rs 500.00 difference and 0.5% calculation.', "APOB alert flags unregistered 'HR' warehouse GSTIN requirement."]}
- {'feature': 'F13', 'scenario': 'F13-S1', 'findings': ['ROC late fee alert breaks down Rs 4600.00 AOC-4 and Rs 1600.00 MGT-7A fees.', 'MSME-1 alert specifies Rs 185000.00 threshold and Sec 43B(h) tax risk.']}
