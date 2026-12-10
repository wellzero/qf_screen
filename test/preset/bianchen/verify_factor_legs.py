"""Independent recomputation-verification of every bianchen preset leg.

Re-evaluates each leg's DSL formula over the raw field panels with a
from-scratch pandas evaluator (operator semantics per the qf_mine spec:
strict ``min_periods=n`` windows, ``Rank`` = per-date percentile rank,
``TsArgMax`` = days-since-max, ``RegNeut`` = per-date OLS residual with
intercept, weighted-dot ``Slope``, rolling MAD), then compares against
the pool-side ``Bianchen.csv`` the presets actually read:

  * value Pearson on the shared non-NaN cells
  * mean cross-sectional Spearman over sampled dates (what a screen ranks on)
  * median abs percentile-rank gap

Verdict per leg: OK / WARN / FAIL; the record lands beside this script
as ``leg_verification.json`` (the fast ``test_bianchen_preset_legs.py``
ratchets the presets against that record).

Standalone by design — the panel load costs minutes, so pytest never
collects it (no ``test_`` prefix).  Run:

  /path/to/python verify_factor_legs.py            # verify + refresh record
  QF_BIANCHEN_POOL_DIR=... verify_factor_legs.py   # non-default pool

Exits non-zero on any FAIL.  Zero-LLM, read-only (writes only the json).
"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
AGENT_REPO = REPO.parent / "qf_agent"
POOL_DIR = Path(os.environ.get("QF_BIANCHEN_POOL_DIR")
                or REPO.parent / "qf_factor_pool" / "screen" / "bianchen")
PRESET_DIR = REPO / "qf_screen" / "presets" / "bianchen"
RECORD = HERE / "leg_verification.json"

sys.path.insert(0, str(AGENT_REPO))
from qf_agent.agent.action.distill_formulate import parse_dsl  # noqa: E402


def preset_legs() -> list:
    """Every factor_Bianchen__<column> the hand-designed presets rank on."""
    legs = []
    for f in sorted(PRESET_DIR.glob("bianchen_*.yaml")):
        if f.stem.startswith("bianchen_distilled"):   # auto-generated
            continue
        legs += re.findall(r"factor_Bianchen__(\w+)",
                           f.read_text(encoding="utf-8"))
    return sorted(set(legs))


def main() -> int:
    pool_csv = POOL_DIR / "Bianchen.csv"
    registry = POOL_DIR / "formulas.json"
    if not pool_csv.is_file() or not registry.is_file():
        print(f"SKIP: pool family not found at {POOL_DIR}")
        return 0
    legs = preset_legs()
    reg = json.loads(registry.read_text(encoding="utf-8"))
    by_col = {r["column"]: r for r in reg.get("factors") or []}
    formulas = {l: by_col[l].get("formula") or "" for l in legs
                if l in by_col}
    missing = [l for l in legs if l not in by_col]
    if missing:
        print(f"FAIL: preset legs absent from the registry: {missing}")
        return 1

    os.environ.setdefault(
        "QF_MINE_PIT_SCHEDULE_FILE",
        "/home/data/quant_free_data/html/factor/alpha/universe/"
        "pit_cn_xq_top500_Q.csv")
    print("loading panel (lxg, PIT) ...", flush=True)
    from qf_factor.factory.calc_common import load_universe
    from qf_mine.gen.common.data import load_panel
    from qf_mine.gen.common.evaluate import field_panels

    symbols = load_universe("cn", None, None, label="verify-legs")
    data, _fwd = load_panel("cn", symbols, "2018-01-01", None, "lxg", 20,
                            basic_provider="lxg")
    panels = field_panels(data, market="cn")
    print(f"panel: {len(data)} symbols; verifying {len(formulas)} legs",
          flush=True)

    # ------------------------------------------- the independent evaluator
    def ev(node, P):
        kind = node[0]
        if kind == "field":
            return P[node[1]].astype(float)
        if kind == "num":
            return float(node[1])
        name = node[1]
        args = [ev(a, P) for a in node[2]]
        if name == "Rank":
            return args[0].rank(axis=1, pct=True)
        if name == "Neg":
            return -args[0]
        if name == "Abs":
            return args[0].abs()
        if name == "Add":
            return args[0] + args[1]
        if name == "Sub":
            return args[0] - args[1]
        if name == "Mul":
            return args[0] * args[1]
        if name == "Div":
            return args[0] / args[1]
        if name == "RegNeut":
            return _regneut(args[0], args[1])
        if name == "Corr":
            n = int(float(node[2][2][1]))
            return args[0].rolling(n, min_periods=n).corr(args[1])
        x, n = args[0], int(float(node[2][1][1]))
        if name == "Ref":
            return x.shift(n)
        if name == "Delta":
            return x.diff(n)
        if name == "Mean":
            return x.rolling(n, min_periods=n).mean()
        if name == "Sum":
            return x.rolling(n, min_periods=n).sum()
        if name == "Std":
            return x.rolling(n, min_periods=n).std()
        if name == "Max":
            return x.rolling(n, min_periods=n).max()
        if name == "Min":
            return x.rolling(n, min_periods=n).min()
        if name == "Med":
            return x.rolling(n, min_periods=n).median()
        if name == "Skew":
            return x.rolling(n, min_periods=n).skew()
        if name == "TsRank":
            return x.rolling(n, min_periods=n).rank(pct=True)
        if name == "TsArgMax":
            return x.rolling(n, min_periods=n).apply(
                lambda v: float(np.argmax(v[::-1])), raw=True)
        if name == "Mad":
            return x.rolling(n, min_periods=n).apply(
                lambda v: float(np.median(np.abs(v - np.median(v)))),
                raw=True)
        if name == "Slope":
            i = np.arange(n, dtype=float)
            w = (i - i.mean()) / ((i - i.mean()) ** 2).sum()
            return x.rolling(n, min_periods=n).apply(
                lambda v: float(v @ w), raw=True)
        raise ValueError(f"unimplemented op {name}")

    def _regneut(a, b):
        av = a.to_numpy(dtype=float)
        bv = b.to_numpy(dtype=float)
        out = np.full_like(av, np.nan)
        for i in range(av.shape[0]):
            m = np.isfinite(av[i]) & np.isfinite(bv[i])
            if m.sum() < 5 or bv[i, m].std() == 0:
                continue
            X = np.c_[np.ones(int(m.sum())), bv[i, m]]
            beta, *_ = np.linalg.lstsq(X, av[i, m], rcond=None)
            out[i, m] = av[i, m] - X @ beta
        return pd.DataFrame(out, index=a.index, columns=a.columns)

    # ------------------------------------------------------------ compare
    print("reading pool csv ...", flush=True)
    long_df = pd.read_csv(pool_csv, usecols=["symbol", "date"] + list(formulas),
                          dtype={"symbol": str})
    long_df["date"] = pd.to_datetime(long_df["date"])

    results = []
    for leg, formula in formulas.items():
        node, err = parse_dsl(formula)
        if node is None:
            results.append({"leg": leg, "verdict": "FAIL",
                            "note": f"parse: {err}", "cells": 0,
                            "pearson": 0.0, "spearman": 0.0, "rank_gap": 1.0})
            continue
        mine = ev(node, panels).replace([np.inf, -np.inf], np.nan)
        theirs = long_df.pivot(index="date", columns="symbol", values=leg)
        common_cols = mine.columns.intersection(theirs.columns)
        common_idx = mine.index.intersection(theirs.index)
        m = mine.loc[common_idx, common_cols]
        t = theirs.reindex(index=common_idx, columns=common_cols)
        both = np.isfinite(m.to_numpy()) & np.isfinite(t.to_numpy())
        n_cells = int(both.sum())
        if n_cells < 500:
            results.append({"leg": leg, "verdict": "FAIL",
                            "note": f"only {n_cells} shared cells",
                            "cells": n_cells, "pearson": 0.0,
                            "spearman": 0.0, "rank_gap": 1.0})
            continue
        mv = m.to_numpy()[both]
        tv = t.to_numpy()[both]
        pear = float(np.corrcoef(mv, tv)[0, 1]) if mv.std() > 0 else 0.0
        sample = common_idx[::max(1, len(common_idx) // 40)][-40:]
        spearmans, rank_gaps = [], []
        for d in sample:
            a = m.loc[d].rank(pct=True)
            b = t.loc[d].rank(pct=True)
            ok = np.isfinite(a) & np.isfinite(b)
            if ok.sum() >= 30:
                spearmans.append(float(np.corrcoef(a[ok], b[ok])[0, 1]))
                rank_gaps.append(float((a[ok] - b[ok]).abs().median()))
        spear = float(np.mean(spearmans)) if spearmans else 0.0
        gap = float(np.median(rank_gaps)) if rank_gaps else 1.0
        verdict = ("OK" if (spear > 0.995 and pear > 0.99 and gap < 0.02)
                   else "WARN" if (spear > 0.95 and gap < 0.10) else "FAIL")
        results.append({"leg": leg, "verdict": verdict, "note": "",
                        "cells": n_cells, "pearson": round(pear, 5),
                        "spearman": round(spear, 5),
                        "rank_gap": round(gap, 5)})
        print(f"{leg:20s} {verdict}  cells={n_cells:7d} pear={pear:.5f} "
              f"spear={spear:.5f} rankgap={gap:.4f}", flush=True)

    n_bad = sum(1 for r in results if r["verdict"] == "FAIL")
    n_warn = sum(1 for r in results if r["verdict"] == "WARN")
    print(f"\nVERDICT: {len(results)} legs -> "
          f"{len(results) - n_bad - n_warn} OK, {n_warn} WARN, {n_bad} FAIL")
    RECORD.write_text(json.dumps(results, indent=1), encoding="utf-8")
    print(f"record refreshed: {RECORD}")
    return 1 if n_bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
