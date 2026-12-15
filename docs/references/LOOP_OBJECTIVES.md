# Loop Objectives — Safe End-States, Locked Targets & Triage Buckets

Every D2C GST audit, reconciliation run, and eval case in Lemon must terminate in **one of three safe end-states**—never a crash, never a silent wrong tax figure, and never an unbalanced voucher.

## 1. The 3 Safe End-States
1. `auto_verified` (HTTP `200`): Deterministic `Decimal` tax math and `Dr == Cr` voucher invariants pass cleanly with zero compliance hazards.
2. `hard_integrity_block` (HTTP `422 review_draft`): Fail-closed integrity block on invalid inputs, unbalanced `Dr != Cr` vouchers, or statutory blocks (e.g., negative/invalid pricing, missing required fields).
3. `needs_review` (HTTP `422 review_draft`): Legitimate data flagged for human/CA review before filing—such as GST 2.0 `Coupon Cliff` over-collection risks (CGST Sec 76), `MRP Dead Zone` SKUs (`Rs 2,625.01 - Rs 2,950.00`), or GSTR-2B/IMS vendor mismatches. Never relax `Decimal` rules to force `auto_verified`.

## 2. Locked Eval Targets
- **Manifest**: `datasets/dev_corpus_manifest.json`
- **Regression Lock**: `reports/dev_regression_lock.json` (`0` regressions permitted)
- **`pass@1`**: `100%` on locked golden deterministic cases
- **`pass^3`**: `100%` across `k=3` trials (`--k 3 --regression-lock`)
- **Safe End-State Rate**: `100%` (zero unhandled crashes or silent mismatches)
- **Digital Fast-Path Cost**: `Rs 0.00` on deterministic CSV/JSON/GST-math paths

## 3. Triage Buckets (Fix Strictly in Order: A -> B -> C)
- **Bucket A (Deterministic / Runtime Bugs)**: Unhandled exceptions, AST boundary leaks, float contamination, or schema mismatches. Fix immediately offline.
- **Bucket B (Extraction / Rule Engine Misses)**: Parsing edge cases, missed GST 2.0 / Table 12 / RCM rules, or AI extraction errors. Add regression test + manifest fixture before fixing.
- **Bucket C (Genuine Source Discrepancies)**: Vendor GSTR-1 shortfalls, GoKwik/Shiprocket rounding drift, or Coupon Cliff overrides. Surface cleanly as `needs_review` (`422 review_draft`) for founder/CA action.
