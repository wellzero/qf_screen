"""On-universe factor search: which factors work INSIDE each screen?

Two-stage research tool (2026-12-10, generalized past bianchen the same
day: it sweeps EVERY preset the loader knows).  Stage 1 rebuilds each
preset's causal membership schedule (``ScreenEngine.schedule`` with
``apply_top_n=False`` — the all-passers pool, forward-filled between
rebalance dates).  Stage 2 sweeps every candidate factor the two factor
repos currently hold on disk — the pool's bianchen family (consolidated
long csv) and the mined/factory per-symbol families
(``<SYM>/{lxg,xq}/<Family>.csv``) — and measures, per preset x factor
x horizon:

  IC_universe  mean daily cross-sectional Spearman vs forward returns,
               computed ONLY on that preset's members that day
  IC_all       the same factor unmasked (all loaded symbols)
  delta        IC_universe - IC_all — the edge that CONCENTRATES in the
               screened universe (the discovery signal)
  t-stat       on-universe IC mean / SE

For each preset's top findings it also reports max |corr| vs that
preset's own factor legs (any factor_<Family>__<column> it already
blends — the no-double-counting guard).  A preset's own legs are
excluded from its discoveries.

Standalone (heavy: store + schedules + matrices, ~10-20 min); not
pytest-collected.  Run:

  python factor_search.py [--start 2025-01-01] [--end 2026-10-01]
                          [--freq M] [--horizons 5,10,20]
                          [--presets name ...]        # default: EVERY preset
                          [--max-cols-per-family 60]

Writes factor_search_report.md + factor_search_report.json beside this
script and prints the top tables.  Read-only otherwise.
"""
from __future__ import annotations

import argparse
import json
import os
import re
from pathlib import Path

import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
POOL_DIR = Path(os.environ.get("QF_BIANCHEN_POOL_DIR")
                or REPO.parent / "qf_factor_pool" / "screen" / "bianchen")
EQUITY_ROOT = Path(os.environ.get("QF_EQUITY_ROOT")
                   or "/home/data/quant_free_data/cn/equity")

#: per-symbol csv file stems that are FACTOR families (raw data out)
FACTOR_FILE_STEMS = re.compile(
    r"^(Aicode|Autodsl|Brute|Surr|Mcts|AmountBar|Alpha101|Alpha158|"
    r"Alpha191|Alpha360|Value|Volatility|Risk|Sentiment|Event|Flow|"
    r"Regime|Tdxgs|Technical|Finml|Factorlab|Broker|Alternative)"
    r"\w*\.csv$", re.I)

MIN_MEMBERS = 30      # a masked cross-section needs at least this many
MIN_DATES = 40        # ...on at least this many dates, else no verdict


# ----------------------------------------------------------------- stage 1
def build_schedules(engine, names, start, end, freq, calendar):
    """preset -> daily bool membership matrix over the panel calendar."""
    from qf_screen.engine import ScreenSpec
    out = {}
    for name in names:
        try:
            spec = ScreenSpec.from_yaml(name)
            sched, _ = engine.schedule(spec, start=start, end=end,
                                       freq=freq, apply_top_n=False)
        except Exception as exc:  # a preset the engine cannot schedule
            print(f"  schedule {name}: UNSCHEDULABLE ({type(exc).__name__}:"
                  f" {str(exc)[:80]})", flush=True)
            continue
        if sched is None or not len(sched):
            print(f"  schedule {name}: EMPTY", flush=True)
            continue
        sched = sched.copy()
        sched["date"] = pd.to_datetime(sched["date"])
        dates = sorted(sched["date"].unique())
        mat = pd.DataFrame(False, index=calendar, columns=engine.panel.symbols)
        dailies = calendar[(calendar >= dates[0]) & (calendar <= dates[-1])]
        for i, d in enumerate(dates):
            nxt = dates[i + 1] if i + 1 < len(dates) \
                else calendar[-1] + pd.Timedelta(days=1)
            members = sched.loc[sched["date"] == d, "symbol"].tolist()
            rows = dailies[(dailies >= d) & (dailies < nxt)]
            if len(rows) and members:
                mat.loc[rows, [m for m in members if m in mat.columns]] = True
        out[name] = mat
        print(f"  schedule {name}: {len(dates)} rebalances, "
              f"{int(mat.to_numpy().sum())} member-days", flush=True)
    return out


# ----------------------------------------------------------------- stage 2
def candidate_matrices(symbols, max_cols):
    """family -> {factor column: date x symbol DataFrame}."""
    cands: dict = {}

    pool_csv = POOL_DIR / "Bianchen.csv"
    if pool_csv.is_file():
        reg = json.loads((POOL_DIR / "formulas.json").read_text(
            encoding="utf-8"))
        computed = [r["column"] for r in reg.get("factors") or []
                    if r.get("status") == "computed"]
        long_df = pd.read_csv(pool_csv, usecols=["symbol", "date"] + computed,
                              dtype={"symbol": str})
        long_df["date"] = pd.to_datetime(long_df["date"])
        cands["Bianchen"] = {
            c: long_df.pivot(index="date", columns="symbol", values=c)
            for c in computed}
        print(f"  pool: Bianchen {len(computed)} columns", flush=True)

    fam_files: dict = {}
    for sym in symbols:
        for prov in ("lxg", "xq"):
            d = EQUITY_ROOT / sym / prov
            if not d.is_dir():
                continue
            for p in d.glob("*.csv"):
                if FACTOR_FILE_STEMS.match(p.name):
                    fam_files.setdefault(p.stem, []).append(p)

    for fam, files in sorted(fam_files.items()):
        # pass 1 — pick the family's factor columns from headers (capped)
        chosen: list = []
        for p in files[:20]:
            try:
                head = pd.read_csv(p, nrows=0)
            except (OSError, ValueError):
                continue
            for c in head.columns:
                if c not in ("date", "symbol") and c not in chosen:
                    chosen.append(c)
            if len(chosen) >= max_cols:
                break
        chosen = chosen[:max_cols]
        if not chosen:
            continue
        # pass 2 — EVERY symbol file accumulates into those columns
        # (the first cut gated symbols by the column cap and left each
        # matrix with a single symbol — every IC floor failed, zero
        # mined rows in the 2026-12-10 first report)
        per_col: dict = {c: {} for c in chosen}
        n_syms = 0
        for p in files:
            try:
                head = pd.read_csv(p, nrows=0)
                avail = [c for c in chosen if c in head.columns]
                if not avail:
                    continue
                df = pd.read_csv(p, usecols=["date"] + avail)
            except (OSError, ValueError):
                continue
            df["date"] = pd.to_datetime(df["date"])
            sym = p.parents[1].name
            for c in avail:
                s = df.set_index("date")[c]
                s = s[~s.index.duplicated(keep="last")].sort_index()
                per_col[c][sym] = pd.to_numeric(s, errors="coerce")
            n_syms += 1
        cands[fam] = {c: pd.DataFrame(sv) for c, sv in per_col.items()}
        print(f"  per-symbol: {fam} {len(chosen)} columns x "
              f"{n_syms} symbols", flush=True)
    return cands


# ----------------------------------------------------------------- metrics
def daily_spearman(factor: pd.DataFrame, fwd: pd.DataFrame,
                   mask: pd.DataFrame = None) -> pd.Series:
    idx = factor.index.intersection(fwd.index)
    f = factor.loc[idx].rank(axis=1)
    r = fwd.reindex(index=idx, columns=factor.columns).rank(axis=1)
    floor = MIN_MEMBERS if mask is not None else 100
    if mask is not None:
        m = mask.reindex(index=idx, columns=factor.columns).fillna(False)
        f = f.where(m)
        r = r.where(m)
    fv = f.to_numpy(dtype=float)
    rv = r.to_numpy(dtype=float)
    ok = np.isfinite(fv) & np.isfinite(rv)
    fm = np.where(ok, fv, np.nan)
    rm = np.where(ok, rv, np.nan)
    with np.errstate(invalid="ignore"):
        fmu = np.nanmean(fm, axis=1)
        rmu = np.nanmean(rm, axis=1)
        cov = np.nanmean((fm - fmu[:, None]) * (rm - rmu[:, None]), axis=1)
        fsd = np.nanstd(fm, axis=1)
        rsd = np.nanstd(rm, axis=1)
        ic = cov / (fsd * rsd)
    n = ok.sum(axis=1)
    ic = pd.Series(ic, index=idx)
    ic[n < floor] = np.nan
    return ic


def ic_stats(ic: pd.Series):
    ic = ic.dropna()
    if len(ic) < MIN_DATES:
        return None
    mean, sd = float(ic.mean()), float(ic.std(ddof=1))
    return {"ic": round(mean, 4),
            "t": round(mean / sd * np.sqrt(len(ic)), 2) if sd > 0 else 0.0,
            "n_days": int(len(ic))}


def max_corr_vs_legs(cand: pd.DataFrame, leg_mats: list) -> float:
    best = 0.0
    for other in leg_mats:
        idx = cand.index.intersection(other.index)[-60::5]
        if not len(idx):
            continue
        a = cand.loc[idx].rank(axis=1)
        b = other.reindex(index=idx, columns=cand.columns).rank(axis=1)
        va, vb = a.to_numpy().ravel(), b.to_numpy().ravel()
        m = np.isfinite(va) & np.isfinite(vb)
        if m.sum() < 500:
            continue
        sd = va[m].std() * vb[m].std()
        if sd > 0:
            best = max(best, abs(float(np.corrcoef(va[m], vb[m])[0, 1])))
    return round(best, 3)


# ----------------------------------------------------------------- driver
def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--start", default="2025-01-01")
    ap.add_argument("--end", default="2026-10-01")
    ap.add_argument("--freq", default="M", choices=("W", "M", "Q"))
    ap.add_argument("--horizons", default="5,10,20")
    ap.add_argument("--presets", nargs="+", default=None,
                    help="default: every preset the loader knows")
    ap.add_argument("--max-cols-per-family", type=int, default=60)
    opt = ap.parse_args(argv)
    horizons = [int(h) for h in opt.horizons.split(",")]
    from qf_screen.presets import list_presets
    preset_names = opt.presets or list(list_presets())

    os.environ.setdefault("QF_SCREEN_FACTOR_PROVIDERS", "xq,lxg")
    print("building store + panel (warmup before window) ...", flush=True)
    from qf_screen.data import CNDataStore
    from qf_screen.engine import ScreenEngine
    from qf_screen.presets import load_preset

    store = CNDataStore(start=str(pd.Timestamp(opt.start)
                                  - pd.Timedelta(days=500)))
    engine = ScreenEngine(store)
    calendar = engine.panel.calendar
    print(f"store: {len(engine.panel.symbols)} symbols, "
          f"{calendar[0].date()}..{calendar[-1].date()}", flush=True)

    print("stage 1 — membership schedules ...", flush=True)
    schedules = build_schedules(engine, preset_names, opt.start, opt.end,
                                opt.freq, calendar)

    print("stage 2 — candidate census ...", flush=True)
    cands = candidate_matrices(list(engine.panel.symbols),
                               opt.max_cols_per_family)

    close = store.wide("close")
    fwd = {h: close.shift(-h) / close - 1.0 for h in horizons}

    print("evaluating ...", flush=True)
    report = {}
    for pname in preset_names:
        mask = schedules.get(pname)
        if mask is None:
            continue
        doc = load_preset(pname)
        leg_pairs = set()
        for entry in doc.get("rank") or []:
            leg_pairs |= set(re.findall(r"factor_([A-Za-z0-9_]+?)__(\w+)",
                                        str(entry.get("expr", ""))))
        for f in doc.get("filters") or []:
            leg_pairs |= set(re.findall(r"factor_([A-Za-z0-9_]+?)__(\w+)",
                                        str(f.get("expr", ""))))
        leg_mats = [cands.get(fam, {}).get(col) for fam, col in leg_pairs]
        leg_mats = [m for m in leg_mats if m is not None]
        rows = []
        for fam, cols in cands.items():
            for col, mat in cols.items():
                if (fam, col) in leg_pairs:
                    continue  # a preset's own legs are not discoveries
                for h in horizons:
                    u = ic_stats(daily_spearman(mat, fwd[h], mask))
                    if u is None:
                        continue
                    a = ic_stats(daily_spearman(mat, fwd[h]))
                    if a is None:
                        continue
                    rows.append({"family": fam, "column": col,
                                 "horizon": h, "ic_universe": u["ic"],
                                 "t_universe": u["t"], "ic_all": a["ic"],
                                 "delta": round(u["ic"] - a["ic"], 4),
                                 "n_days": u["n_days"]})
        rows.sort(key=lambda r: (-r["delta"], -abs(r["ic_universe"])))
        for r in rows[:10]:
            r["max_corr_vs_legs"] = max_corr_vs_legs(
                cands[r["family"]][r["column"]], leg_mats)
        report[pname] = rows
        print(f"  {pname}: {len(rows)} evaluable factor-horizons", flush=True)

    md = ["# on-universe factor search", "",
          f"schedules {opt.start}..{opt.end} freq={opt.freq}; horizons "
          f"{horizons}; delta = IC_on_universe - IC_all_A; corr/legs = "
          f"max |corr| vs the preset's own rank legs (double-count guard)",
          ""]
    for pname, rows in report.items():
        md += [f"## {pname}", "",
               "| family | column | h | IC_u | t_u | IC_all | delta |"
               " corr/legs |", "|---|---|---|---|---|---|---|---|"]
        for r in rows[:10]:
            md.append(f"| {r['family']} | {r['column'][:28]} |"
                      f" {r['horizon']} | {r['ic_universe']:+.4f} |"
                      f" {r['t_universe']} | {r['ic_all']:+.4f} |"
                      f" {r['delta']:+.4f} |"
                      f" {r.get('max_corr_vs_legs', '-')} |")
        md.append("")
    (HERE / "factor_search_report.md").write_text("\n".join(md),
                                                  encoding="utf-8")
    (HERE / "factor_search_report.json").write_text(
        json.dumps(report, indent=1), encoding="utf-8")
    print(f"\nwrote {HERE / 'factor_search_report.md'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
