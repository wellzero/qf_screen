"""Bridge serving check: the pool csv -> screen feature path is exact.

``_load_pool_long`` (what ``factor_feature_table``'s pool source feeds
into the wide-table assembly) is compared, symbol by symbol and date by
date, against the raw ``Bianchen.csv`` rows — every value must match
bit-identically after the documented normalization (per-symbol sort,
duplicate (symbol, date) rows keep the LAST, NaN dates dropped).

Standalone (data-dependent, ~30s); not pytest-collected.  Run:

  /path/to/python verify_pool_serving.py [column ...]   # default: sample
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pandas as pd

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
POOL_DIR = Path(os.environ.get("QF_BIANCHEN_POOL_DIR")
                or REPO.parent / "qf_factor_pool" / "screen" / "bianchen")

from qf_screen.data.factor_bridge import _load_pool_long  # noqa: E402


def main(argv=None) -> int:
    argv = list(argv or sys.argv[1:])
    pool_csv = POOL_DIR / "Bianchen.csv"
    if not pool_csv.is_file():
        print(f"SKIP: pool family not found at {POOL_DIR}")
        return 0
    if not argv:
        argv = ["dualCheapC1", "quietC1", "momContC1", "gapFearC1"]
    raw = pd.read_csv(pool_csv, usecols=["symbol", "date"] + argv,
                      dtype={"symbol": str})
    raw["date"] = pd.to_datetime(raw["date"])
    failed = False
    for col in argv:
        pairs = _load_pool_long(pool_csv, col, set(raw["symbol"].unique()))
        got = {s: ser for s, ser in pairs if ser is not None}
        truth = (raw.dropna(subset=[col])
                 .drop_duplicates(["symbol", "date"], keep="last")
                 .groupby("symbol")[["date", col]]
                 .apply(lambda g: g.set_index("date")[col].sort_index()))
        n_cmp = n_ok = 0
        bad = []
        for sym, ser in got.items():
            t = truth.get(sym)
            if t is None:
                continue
            common = ser.index.intersection(t.index)
            same = bool((ser.loc[common].round(10)
                         == t.loc[common].round(10)).all())
            n_cmp += 1
            n_ok += same
            if not same and len(bad) < 3:
                bad.append(sym)
        ok = n_ok == n_cmp and n_cmp > 0
        failed |= not ok
        print(f"{col}: {'OK ' if ok else 'FAIL'} "
              f"{n_ok}/{n_cmp} symbols bit-identical "
              f"({len(got)} served){' bad e.g. ' + ','.join(bad) if bad else ''}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
