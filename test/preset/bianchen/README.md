# bianchen preset verification (test/preset/bianchen)

Verification harness for the hand-designed 边城浪子1986 preset family
(`qf_screen/presets/bianchen/bianchen_*.yaml`) and the distilled factor
columns it ranks on (`factor_Bianchen__<column>`, served from the
qf_factor_pool consolidated csv through the factor bridge's pool source).

## Files

| File | What it does | When to run |
|---|---|---|
| `verify_factor_legs.py` | **the heavy check**: re-evaluates every preset leg's DSL formula over the raw lxg PIT panels with an independent from-scratch pandas evaluator (per the qf_mine operator spec), compares cell-by-cell against the pool `Bianchen.csv` (value Pearson, cross-sectional Spearman, percentile-rank gap), verdicts OK/WARN/FAIL per leg, refreshes `leg_verification.json` | after every distill refresh that rewrites the pool csv (~15 min: panel load + 40 recomputations) |
| `verify_pool_serving.py` | bridge serving check: `_load_pool_long` (pool csv → per-symbol series, the input to the wide feature tables) must reproduce the csv bit-identically per symbol, including duplicate-date keep-last and sort semantics | after bridge/pool changes (~30 s) |
| `test_bianchen_preset_legs.py` | **the fast hermetic ratchet** (pytest, `unit` mark): every preset leg must hold an OK record, no same-kind duplicate may be blended, and every kind representative must be used exactly once across the family | every pytest run |
| `leg_verification.json` | the recorded verdicts `verify_factor_legs.py` wrote (2026-12-10: 41 legs, all OK — Pearson ≥ 0.99999, mean cross-sectional Spearman ≥ 0.99985 over ~29M shared cells) | refreshed by the verifier |
| `kind_clusters.json` | the one-representative-per-factor-kind election record (54 computed columns → 39 representatives, 15 absorbed at \|cross-sectional Spearman\| ≥ 0.70) | re-elect when the distill family changes |

## Running

```bash
# the ratchet (part of the normal suite)
pytest test/preset/bianchen/test_bianchen_preset_legs.py -q

# the heavy recomputation (standalone; refreshes the record)
python test/preset/bianchen/verify_factor_legs.py

# the serving check (standalone)
python test/preset/bianchen/verify_pool_serving.py dualCheapC1 quietC1
```

Pool location defaults to the `qf_factor_pool/screen/bianchen` sibling
of this checkout; override with `QF_BIANCHEN_POOL_DIR`.  Both
standalone scripts skip cleanly when the pool family is absent.
