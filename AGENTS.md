# AGENTS.md — Lemon D2C Tax, Books & Compliance OS

## Repository Map
```text
AGENTS.md, README.md, progress.txt, feature_list.json, handoff_state.json
.github/workflows/ci.yml       # Gate on Windows and Linux, then Windows build, smoke test, installer
docs/HOW_AI_IS_USED.md         # The order of free and paid steps, their cost, which model and why
packaging/                     # PyInstaller spec, Inno Setup script, smoke_test.py (runs the packed app)
datasets/                      # HSN master, official GST rate reference, sample brand files
src/
├── version.py, cli.py, paths.py, app_log.py, app_control.py   # version, start/stop, data folder, log, quit
├── schema.py                  # Re-exports src/schemas/ (Pydantic v2, Decimal ONLY, zero floats)
├── ai/                        # ONLY place for LLM/HTTP clients; must NOT import src.engine
│   ├── gateway.py, models.py, guard.py         # model calls, prices, monthly budget, consent
│   ├── decisions.py, *_decisions.py, bank_triage.py   # Decision 2 suggestions (advice, never booked alone)
│   ├── bill_extractor.py, browser_copilot.py, fx_rates.py
│   ├── datalab_reader.py      # Optional: bill fields from scans and PDFs (fast; balanced only if fast fails)
│   ├── browser_agent.py, browser_window.py, browser_rules.py   # Ask Lemon on websites: the task, the window, what needs a yes
│   ├── founder_chat.py, question_topics.py, *_answers.py, answer_parts.py   # Ask Lemon: what is asked, answers from the books
│   └── gmail_connector.py, gmail_signin.py, imap_connector.py, shopify_graphql.py, local_client.py
├── api/
│   ├── main.py, deps.py, security.py           # FastAPI boundary (200 auto_verified, 422 needs review)
│   ├── intake.py              # Add files: sorts a batch by contents, saves it, three groups (added, check, skipped)
│   ├── chat_facts.py          # The saved figures of one month or period for Ask Lemon
│   ├── books_mark.py          # A mark on every answer; open pages load again when it changes
│   ├── routers/               # intake, workspace, sales, bills, banking, gstr2b, filing, exports, founder, tds, roc, browser, ai_settings
│   └── static/                # Compiled from frontend/ (npm run build)
├── engine/                    # Deterministic rules
│   ├── gst.py, hsn_words.py, reverse_charge.py, tds.py, compliance_schemes.py, roc_dataroom.py
│   ├── reconcile_sales.py, payment_match.py, sales_products.py, marketplace_sales.py, multichannel.py
│   ├── autopilot.py           # What Lemon books by itself, with the reason; tampered bills always stop
│   ├── tds_saved_bills.py, tds_live.py         # TDS worked out from saved bills, nothing to log
│   ├── purchase_bills.py, gstr2b.py, ledger.py (strict Decimal Dr == Cr)
│   ├── bank_recon.py, bank_match.py, bank_expected.py, bank_text.py
│   ├── gsp_bridge.py          # GSTR-1 / GSTR-3B figures from the saved month
│   ├── founder_inbox.py, inbox_sales.py        # To-Do cards and month snapshot
│   ├── same_question.py       # Which waiting bills one answer can settle together
│   ├── supplier_numbers.py    # A GST number misread on a photo, from the supplier's other bills
│   ├── reading_record.py      # What the founder corrected, "Is this bill right?" once a week, the score
│   └── invoices.py, launch_toolkit.py, browser_playbooks.py, shopify_sync.py, gstp_pod.py
├── db/                        # SQLite: base.py (read_saved, _write_tx), migrations.py, *_repo.py, store.py, backups
├── ingest/                    # Shopify, Razorpay, Shiprocket, marketplace, bank and GSTR-2B files
│                              # (file_sorter.py: what a file is, from its contents; document_screen.py: whose bill it is)
│                              # (document_gate.py: free checks on every email and file, before the download and before AI)
│                              # (bill_layout.py: digital bills read by where the words stand; trusted only when proven)
│                              # (joined_bills.py: one PDF with several bills, taken apart into one PDF for each)
│                              # (gstr2b_excel.py: the portal's Excel copy of GSTR-2B, checked against its own sums)
│                              # (page_reader.py: free reader for photos, on this computer; second_look.py: what it confirms)
│                              # (invoice_qr.py: the e-invoice QR code as an exact second reader; its signature is not checked)
└── export/                    # GSTN JSON (gstn_gstr1.py, gstn_gstr3b.py), Tally and CA packs, TDS register
                               # (month_books.py: the month's sales entries, same GST as the return)
frontend/src/                  # React 19 + TypeScript on Astryx: pages/, components/, features/, lib/
checks/
├── gate.py                    # One-command full quality gate (`uv run python -m checks.gate`)
├── lint_ai_boundary.py, lint_decimal_money.py, lint_secret_hygiene.py, check_hsn_rates.py
├── feature_acceptance.py, ship_scenarios/      # End-to-end scenarios, one file per area
├── made_up_month.py           # An invented brand's month with hand-worked answers: messy folder, 18 emails
├── made_up_bills.py, bill_pages.py   # 1,000 invented bills in 17 invoice designs, each with its right answer
├── live_scan_trial.py         # Paid, only on request: the real photo reader on blurred made-up bills, hard stop in rupees
├── real_month_papers.py       # Invented papers laid out like real ones: joined PDFs, receipts, GSTR-2B in Excel
├── recheck_saved_bills.py     # Today's rules for bills an older Lemon saved (says first, changes with --apply)
├── screen_check.py            # Every page in a real browser: cut-off text, covered buttons, repeated month
├── fixed_day.py               # `today_is(day)`: tests with dated books run on a fixed day
└── evals/                     # Offline golden evals (k=3) and regression lock; suites/whole_month.py runs whole months
                               # (suites/thousand_bills.py: 250 bills with the evals, all 1,000 with `python -m`)
tests/                         # unittest; test_ship_*.py cover the ship-readiness audit
```

## Non-Negotiable Architecture Rules
1. **Neuro-Symbolic Separation**:
   - All LLM and HTTP client libraries (`httpx`, `google.genai`, `openai`, `anthropic`, `cohere`, `requests`) live **exclusively** inside `src/ai/`.
   - `src/engine/` and `src/export/` must **never** import `src.ai`, and `src/ai/` must **never** import `src.engine`.
2. **Exact `Decimal` Money Math**:
   - Never use `float()` or float literals (`0.18`, `1.05`) in `src/schema.py`, `src/engine/`, or `src/export/`. Always pass string literals to `Decimal("0.18")`.
3. **Three Safe End-States Only**:
   - Every workflow or audit result terminates in `auto_verified`, `hard_integrity_block`, or `needs_review` (never silent wrong totals or relaxed `Dr == Cr` checks).
4. **Windows PowerShell Verification**:
   - Run commands using PowerShell syntax (`;` instead of `&&`).
   - Primary full gate: `uv run python -m checks.gate`
   - Offline evals: `uv run python -m checks.evals --k 3 --regression-lock`
   - Unit tests: `uv run python -m unittest discover -s tests -p "test_*.py"`
5. **Triage Order (A -> B -> C)**:
   - Fix **Bucket A** (crashes, deterministic bugs, routing faults) first, then **Bucket B** (extraction/rule misses), and route genuine source anomalies to **Bucket C** (`needs_review` / `422 review_draft`).
6. **Harness-First Feature Testing & LLM Review**:
   - Every completed feature (`F01`–`F13`) MUST register realistic end-to-end acceptance scenarios inside `checks/feature_acceptance.py` (automatically executed and audited by `checks/gate.py` via `AIGateway.review_harness_dossier()`).
   - Never ask the founder to manually run terminal or CSV edit tests; verify inside the harness + run an independent LLM QA check automatically after every feature and report the verdict in plain English.
7. **Calm Founder-First Frontend (Astryx Neutral)**:
   - All 13 backend engines (`F01`–`F13`), Gmail sync, and Browser Co-Pilot are surfaced through a calm, vanilla Astryx React UI with 4 destinations (`Home`, `To-Do`, `Money & Tax`, `Setup`) and `Ask Lemon` as a side panel that opens on every page (a full page on narrow windows), built from `frontend/` into `src/api/static/` and served at `http://127.0.0.1:8000` with zero `F01`–`F13` developer jargon on primary surfaces and statutory details tucked inside collapsed CA disclosures.
   - `Home` answers one question: what needs doing now. Show each figure and each month picker in one place only, one main button per screen, and only the field a To-Do card asks about.
   - `Money & Tax` has three tabs (`This Month`, `Monthly Filing`, `TDS`) and one quiet `More tools` menu. A tool lives where it is used: the Shopify check in `Connected Accounts`, due dates and the CA pack in `My CA / CS`, product tax codes next to `Sales`.
   - Popups open over the page title and never cover a button. After a change to the screens run `uv run python -m checks.screen_check` (needs Chrome) and get it to 0 problems. `--bills 1000` looks at the same pages in a very full Lemon.
