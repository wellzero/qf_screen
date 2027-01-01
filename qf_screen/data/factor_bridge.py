"""Precomputed qf_factor / qf_mine factor CSV bridge.

The qf_factor calc scripts store one CSV per symbol under
``<QUANT_DATA_DIR>/<market>/equity/<DIR>/<provider>/<Family>.csv`` (and,
for some families, directly at ``<DIR>/<Family>.csv``), with ``symbol`` +
``date`` leading columns and one column per factor:
``lxg/Alpha101.csv`` by default; ``xq/finance_Q_factor.csv``,
``xtq/Autodsl.csv`` ... only when ``QF_SCREEN_FACTOR_PROVIDERS`` names them.

This bridge turns any ``(<family>, <column>)`` pair into a screenable WIDE
``date x symbol`` feature, on first mention, through the same
fingerprinted disk cache the alt features use:

* in the DSL: ``rank(factor("Alpha101", "alpha001"))`` or
  ``factor_Alpha101__alpha001 > 0.1``;
* POOL SOURCE first: when the consolidated family csv exists under
  ``$QF_SCREEN_POOL_FACTORS`` (default: the ``qf_pool/screen``
  sibling of this checkout) as ``screen/<family_dir>/<Family>.csv`` --
  one long ``symbol,date,<cols>`` file per family, the layout
  ``qf_agent``'s distill lanes write -- the bridge reads THAT (one
  source of truth the lane rewrites atomically) and never touches the
  per-symbol trees for the family;
* search order per symbol: the ``QF_SCREEN_FACTOR_PROVIDERS`` directories
  first (default ``lxg,ak`` -- the screener is an lxg + akshare product
  and reads no other provider tree unless you opt in), the legacy bare
  ``<DIR>/<family>.csv`` LAST -- it only fills the gaps (see
  :func:`_find_factor_file`);
* values are POINT-IN-TIME steps: the factor file's own dates reindexed
  onto the panel calendar with forward-fill — a quarterly factor holds
  until its next row, exactly like the statement features;
* coverage honesty: a symbol without the file (or the column) is NaN and
  fails a filter conservatively, like every other feature here.
"""
from __future__ import annotations

import hashlib
import logging
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import List, Optional, Tuple

import numpy as np
import pandas as pd

from ._io import ColumnSpec, read_bytes, read_csv_typed

logger = logging.getLogger(__name__)

#: provider directories searched (first hit wins per symbol).  The
#: screener reads ONLY the lxg and akshare trees (``lxg`` first), so the
#: bridge does too by default; a factor family that some other provider
#: directory carries (``xq`` / Xueqiu, ``xtq`` ...) is opt-in:
#: ``QF_SCREEN_FACTOR_PROVIDERS=xq,lxg``.
DEFAULT_PROVIDERS: Tuple[str, ...] = ("lxg", "ak")

#: a family that reaches less than this share of the loaded symbols under
#: the configured providers is reported (it usually lives in a provider
#: directory the screener does not read by default)
_THIN_COVERAGE = 0.05


def providers() -> Tuple[str, ...]:
    raw = os.environ.get("QF_SCREEN_FACTOR_PROVIDERS")
    if not raw:
        return DEFAULT_PROVIDERS
    return tuple(p.strip() for p in raw.split(",") if p.strip()) or DEFAULT_PROVIDERS


# ------------------------------------------------------------- pool source
#: env var naming the consolidated pool root (the ``.../screen`` dir
#: holding one ``<family_dir>/<Family>.csv`` long file per family --
#: what qf_agent's distill lanes write and what its screen_research
#: lane pins to the machine's pool root).  Unset -> the
#: ``qf_pool/screen`` sibling of this checkout, when present.
_POOL_ENV = "QF_SCREEN_POOL_FACTORS"


def pool_screen_root() -> Optional[Path]:
    """The consolidated-family pool root, or None when absent."""
    raw = (os.environ.get(_POOL_ENV) or "").strip()
    if raw:
        p = Path(raw)
        return p if p.is_dir() else None
    sibling = Path(__file__).resolve().parents[3] / "qf_pool" / "screen"
    return sibling if sibling.is_dir() else None


def pool_family_file(family: str) -> Optional[Path]:
    """``<pool>/screen/<family_dir>/<Family>.csv`` for this family.

    The family DIR may be named anything (the distill registry uses the
    lowercase ``family_dir``), the FILE is exactly ``<Family>.csv`` —
    first hit in sorted dir order, deterministic."""
    root = pool_screen_root()
    if root is None:
        return None
    try:
        entries = sorted(p for p in root.iterdir() if p.is_dir())
    except OSError:
        return None
    for d in entries:
        cand = d / f"{family}.csv"
        if cand.is_file():
            return cand
    return None


def _load_pool_long(path: Path, column: str,
                    symbols) -> List[Tuple[str, Optional[pd.Series]]]:
    """The consolidated long csv -> ``[(symbol, Series)]`` pairs, the
    same shape :func:`_load_factor_column` returns per-symbol file (the
    pool build below feeds them through the identical assembly)."""
    df = pd.read_csv(path, usecols=["symbol", "date", column])
    df = df[df["symbol"].isin(set(symbols))]
    df["date"] = pd.to_datetime(
        df["date"], errors="coerce", format="mixed").dt.normalize()
    df = df.dropna(subset=["date"]).drop_duplicates(
        ["symbol", "date"], keep="last")
    out: List[Tuple[str, Optional[pd.Series]]] = []
    for sym, grp in df.groupby("symbol", sort=False):
        s = (grp.set_index("date")[column].astype(float).sort_index())
        out.append((sym, s if len(s) else None))
    return out


def _find_factor_file(root: Path, dirs: Tuple[str, ...], family: str,
                      wanted: Tuple[str, ...]) -> Optional[Path]:
    """First existing factor CSV for a symbol.

    Provider files (``xq``, ``lxg``, ``xtq`` ... in the configured order)
    win; the BARE ``<DIR>/<family>.csv`` is the legacy no-provider layout
    (often years stale — e.g. ``finance_Q_factor.csv`` at the dir level
    ends 2025-03 with percent-scaled values while ``xq/`` carries 2026-04
    fractions) and only fills the gaps.  Same precedence as
    :mod:`qf_factor.framework.evaluation.loader` applies.
    """
    for name in dirs:
        for provider in wanted:
            path = root / name / provider / f"{family}.csv"
            if path.exists():
                return path
    for name in dirs:
        bare = root / name / f"{family}.csv"
        if bare.exists():
            return bare
    return None


def _family_elsewhere(root: Path, dirs, family: str, wanted: Tuple[str, ...]) -> str:
    """A hint for the all-NaN warning: which OTHER provider directory
    carries this family (sampled over the first few hundred symbols)."""
    for _symbol, names in list(dirs.items())[:400]:
        for name in names:
            try:
                providers = os.listdir(root / name)
            except OSError:
                continue
            found = sorted(p for p in providers if p not in wanted
                           and (root / name / p / f"{family}.csv").exists())
            if found:
                return (f"; {family}.csv also sits under {', '.join(found)} -- opt in "
                        "with QF_SCREEN_FACTOR_PROVIDERS="
                        f"{','.join(found)},{','.join(wanted)}")
    return ""


def _load_factor_column(item):
    """One symbol's (date, value) arrays from a factor CSV (or None)."""
    symbol, path, column = item
    specs = (ColumnSpec("date", "date"), ColumnSpec(column, "float"))
    arrays = read_csv_typed(read_bytes(path, tail_rows=None), specs)
    if "date" not in arrays or column not in arrays:
        return symbol, None
    dates = arrays["date"]
    values = np.asarray(arrays[column], dtype=float)
    ok = ~pd.isna(dates)
    if not ok.any():
        return symbol, None
    dates, values = dates[ok], values[ok]
    series = pd.Series(values, index=pd.DatetimeIndex(pd.to_datetime(dates)))
    series = series[series.index.notna()].groupby(level=0).last().sort_index()
    return symbol, (series if len(series) else None)


def factor_feature_table(panel, family: str, column: str) -> pd.DataFrame:
    """Wide ``date x symbol`` table of one precomputed factor column.

    Built once per (family, column) and cached to parquet under
    ``qf_screen_cache/``; the fingerprint covers the census (count + max
    mtime) of every source file the table reads plus the calendar bounds,
    so a re-run of the qf_factor calc scripts invalidates it.
    """
    from qf_screen.data.table_cache import cached_wide_table, fingerprint

    store = panel.store
    calendar, symbols = panel.calendar, panel.symbols
    root = store.lxg.root                      # == equity root for all providers
    wanted = providers()
    dirs = store.universe.dirs
    # the consolidated pool file, when this family has one, is the ONLY
    # source read -- one source of truth the distill lanes rewrite
    pool_file = pool_family_file(family)
    if pool_file is not None:
        items, files, hint = [], [pool_file], ""
        logger.info("factor bridge: %s.%s -> pool source %s", family,
                    column, pool_file)
    else:
        paths: List[Optional[Path]] = [
            _find_factor_file(root, dirs.get(s, ()), family, wanted)
            for s in symbols]
        items = [(s, p, column) for s, p in zip(symbols, paths)
                 if p is not None]
        files = [p for p in paths if p is not None]
        hint = _family_elsewhere(root, dirs, family, wanted)
        if not files:
            logger.warning(
                "factor bridge: no symbol carries %s.csv under the providers "
                "%s and no pool source -- feature factor_%s__%s is all-NaN%s",
                family, ",".join(wanted), family, column, hint)
        elif len(files) < _THIN_COVERAGE * len(symbols):
            logger.warning(
                "factor bridge: %s.csv serves only %d of %d symbols under the "
                "providers %s -- feature factor_%s__%s is NaN for everyone "
                "else%s", family, len(files), len(symbols),
                ",".join(wanted), family, column, hint)
    fp = fingerprint(files, extra=f"{column}:{len(calendar)}:{calendar[0].date()}:"
                                  f"{calendar[-1].date()}:{','.join(wanted)}:"
                                  f"{'pool' if pool_file is not None else 'tree'}:"
                                  + hashlib.sha1("|".join(symbols).encode())
                                  .hexdigest()[:10])

    def build() -> pd.DataFrame:
        values = np.full((len(calendar), len(symbols)), np.nan)
        where = {s: i for i, s in enumerate(symbols)}
        if pool_file is not None:
            loaded = _load_pool_long(pool_file, column, symbols)
        else:
            with ThreadPoolExecutor(max_workers=16) as ex:
                loaded = list(ex.map(_load_factor_column, items))
        for symbol, series in loaded:
            if series is None or symbol not in where:
                continue
            series = series[series.index <= calendar[-1]]
            if series.empty:
                continue
            values[:, where[symbol]] = series.reindex(
                calendar, method="ffill").to_numpy(dtype=float)
        covered = int(np.isfinite(values).any(axis=0).sum())
        if items or pool_file is not None:
            logger.info("factor bridge: %s.%s -> %d/%d symbols", family, column,
                        covered, len(symbols))
        return pd.DataFrame(values, index=calendar, columns=symbols)

    return cached_wide_table(store.table_cache_dir,
                             f"factor_{family}__{column}", fp, build,
                             use_cache=store.use_cache)
