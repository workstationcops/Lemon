# AGENTS.md — Lemon D2C Tax, Books & Compliance OS

## Repository Map
```text
AGENTS.md
pyproject.toml
handoff_state.json
feature_list.json
progress.txt
docs/
└── references/
    └── LOOP_OBJECTIVES.md
datasets/
└── dev_corpus_manifest.json
reports/
└── dev_regression_lock.json
src/
├── schema.py              # Pydantic v2 models (Decimal ONLY, zero floats)
├── ai/
│   └── gateway.py         # ONLY module allowed to import LLM/HTTP clients; must NOT import src.engine
├── api/
│   ├── main.py            # FastAPI boundary (200 auto_verified, 422 review_draft)
│   └── static/            # Compiled Astryx React production bundle built from frontend/
├── engine/
│   ├── gst.py             # Deterministic GST 2.0, RCM, and Table 12 HSN engine
│   ├── founder_inbox.py   # Plain-English To-Do & snapshot aggregator
│   └── ledger.py          # Strict Decimal Dr == Cr double-entry ledger
├── export/
│   └── ca_pack.py         # CA-ready JSON/CSV serializer (Decimal strings, zero AI/floats)
└── ingest/
    └── shopify_csv.py     # Deterministic Shopify CSV parser
frontend/                  # Astryx Neutral React 19 + TypeScript Founder OS (compiles to src/api/static/)
checks/
├── gate.py                # One-command full quality gate (`uv run python -m checks.gate`)
├── lint_ai_boundary.py    # AST sensor: AI/HTTP clients strictly in src/ai/; zero AI in engine/export
├── lint_decimal_money.py  # AST sensor: zero float() / float literals in money paths
├── lint_secret_hygiene.py # Secret scanner across source files
├── validate_handoff_state.py
└── evals/
    ├── base.py
    ├── runner.py
    └── suites/
        └── gst_d2c_suite.py
tests/
├── test_api_contract.py
├── test_gst_engine.py
└── test_harness_sensors.py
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
   - All 13 backend engines (`F01`–`F13`), Gmail sync, and Browser Co-Pilot are surfaced through a calm, vanilla 4-destination Astryx React UI (`Ask Lemon`, `To-Do`, `Money & Tax`, `Setup`) built from `frontend/` into `src/api/static/` and served at `http://127.0.0.1:8000` with zero `F01`–`F13` developer jargon on primary surfaces and statutory details tucked inside collapsed CA disclosures.
