"""``qf-screen cache``: what the caches hold, how fresh they are, how to
pre-warm them after a data pull, and how to prune them.  Everything here
is safe to run at any time — the caches only ever cost speed.
"""
from __future__ import annotations

import json
import logging
import re
import time
from typing import Dict, List, Optional, Sequence

from qf_screen.data.table_cache import (
    cache_dir_for, cache_inventory, cache_summary, live_cache_dir, window_summary,
)

logger = logging.getLogger(__name__)

#: a merged-store cache directory name:
#: ``store_tail<rows>_<symbol key>_v<version>`` or
#: ``store_hist<start>-<end>_<symbol key>_v<version>``
_STORE_DIR = re.compile(
    r"^store_(?:tail(\d+)|hist(\d{4}-\d\d-\d\d)-(\d{4}-\d\d-\d\d|open))_([0-9a-f]+)_v(\d+)$")


def default_fingerprint(data_dir, market: str = "cn") -> tuple:
    """``(fingerprint, symbol key)`` the DEFAULT universe gives the daily
    store cache — what ``cache status`` compares the cached fingerprint
    with.  Costs the universe census (itself cached) plus one ``stat`` per
    source file; it loads no tables."""
    from qf_screen.data import build_universe
    from qf_screen.data.merged_store import CNDataStore, source_fingerprint

    universe = build_universe(data_dir, market)
    symbols = list(universe.symbols)
    return (source_fingerprint(universe.root, symbols, universe.dir_names,
                               CNDataStore._CACHE_SOURCES),
            CNDataStore.symbols_key(symbols))


def cache_status(data_dir, market: str = "cn", check_fresh: bool = True) -> Dict[str, object]:
    """The inventory of both cache directories, rolled up per kind and per
    store window (the derived tables), plus one row per merged-store cache
    with what it covers.

    ``fresh`` on a merged-store row (the daily window or a validation
    one) is ``True`` / ``False`` when its fingerprint can be compared with
    the default universe's (same symbol list) and ``None`` when the cache
    was built for another symbol set or the check is off.
    """
    inventory = cache_inventory(data_dir, market)
    fingerprint = symbol_key = None
    if check_fresh:
        fingerprint, symbol_key = default_fingerprint(data_dir, market)
    stores: List[Dict[str, object]] = []
    for entry in inventory:
        if entry["kind"] not in ("store", "history"):
            continue
        name = str(entry["name"])
        row: Dict[str, object] = {
            "name": name, "kind": entry["kind"], "bytes": entry["bytes"],
            "mtime": entry["mtime"], "age_days": entry["age_days"], "fresh": None}
        match = _STORE_DIR.match(name)
        if match:
            row["mode"] = (f"tail({match.group(1)} rows)" if match.group(1)
                           else f"history {match.group(2)}..{match.group(3)}")
        try:
            meta = json.loads((cache_dir_for(data_dir, market) / name / "meta.json")
                              .read_text(encoding="utf-8"))
        except (OSError, ValueError):
            meta = {}
        calendar = meta.get("calendar") or []
        row.update({
            "symbols": len(meta.get("symbols") or []),
            "sessions": len(calendar),
            "window": f"{calendar[0]}..{calendar[-1]}" if calendar else None,
            "fingerprint": meta.get("fingerprint")})
        if entry["kind"] in ("store", "history") and match and fingerprint is not None:
            if match.group(4) == symbol_key:
                row["fresh"] = meta.get("fingerprint") == fingerprint
            else:
                row["note"] = "built for a custom symbol set (not comparable)"
        stores.append(row)
    return {
        "cache_dir": str(cache_dir_for(data_dir, market)),
        "live_cache_dir": str(live_cache_dir(data_dir, market)),
        "entries": len(inventory),
        "bytes": sum(int(entry["bytes"]) for entry in inventory),
        "kinds": cache_summary(inventory),
        "windows": window_summary(inventory),
        "stores": stores,
        "source_fingerprint": fingerprint,
    }


def cache_warm(data_dir=None, market: str = "cn", presets: Optional[Sequence[str]] = None,
               symbols: Optional[Sequence[str]] = None, max_workers: int = 8,
               start=None, end=None, freq: Optional[str] = None) -> Dict[str, object]:
    """Build every cache a preset's daily run (or its schedule over
    ``start`` .. ``end``) needs, so the first real run of the day is warm:
    the universe census, the merged store tables, the derived tables and
    the price features each screen touches.  Returns what was warmed and
    how long each step took."""
    from qf_screen.data import CNDataStore
    from qf_screen.engine import ScreenEngine, ScreenSpec
    from qf_screen.presets import list_presets

    timings: Dict[str, float] = {}
    began = time.perf_counter()
    store = CNDataStore(data_dir=data_dir, market=market, symbols=symbols, start=start,
                        end=end, max_workers=max_workers)
    timings["store"] = time.perf_counter() - began
    engine = ScreenEngine(store)
    warmed: Dict[str, Dict[str, object]] = {}
    for name in list(presets) if presets else list_presets():
        clock = time.perf_counter()
        spec = ScreenSpec.from_yaml(name)
        if start is None:
            result = engine.run(spec)
            row: Dict[str, object] = {"members": len(result.members),
                                      "asof": str(result.asof.date())}
        else:
            schedule, _funnel = engine.schedule(spec, start=start, end=end, freq=freq)
            row = {"rows": len(schedule),
                   "dates": int(schedule["date"].nunique()) if len(schedule) else 0}
        row["seconds"] = time.perf_counter() - clock
        warmed[name] = row
    timings["presets"] = sum(float(item["seconds"]) for item in warmed.values())
    timings["total"] = time.perf_counter() - began
    return {"store": f"{len(store.provenance)} symbols, {len(store.calendar)} sessions "
                     f"{store.calendar[0].date()}..{store.calendar[-1].date()}",
            "window": store.window_key,
            "cache_dir": str(cache_dir_for(store.data_dir, store.market)),
            "presets": warmed, "seconds": timings}


def warm_store_cache(data_dir, start, end, *, market: str = "cn",
                     warmup_days: int = 500, max_workers: int = 8
                     ) -> Dict[str, object]:
    """Cohort-loop preflight: build (or confirm) the merged-store cache
    for EXACTLY the window the screened loop's screen stage loads —
    ``persist_screen_run`` subtracts ``warmup_days`` from the run's train
    start — then PROVE a second reader hits the cache.

    Serialized per cache key by an ``flock`` so concurrent warmers (or a
    future multi-worker cohort) never double-build: the first builds,
    the rest wait and read.  Returns a receipt::

        {"outcome": "fresh_hit" | "rebuilt" | "unstable",
         "first_load_s", "verify_load_s", "fingerprint", "window_key",
         "symbols", "sessions", "span", "cache_dir"}

    ``fresh_hit``  the cache already matched the source census;
    ``rebuilt``    this call merged from source and published the cache
                   (the atomic tmp-then-meta design makes a crash a miss,
                   never a success-shaped fallback);
    ``unstable``   the verification read MISSED after the build — the
                   source census moved underneath the warm (a concurrent
                   data write).  Callers must treat this as failure, not
                   fall back to per-cell rebuilds.
    """
    import fcntl

    import pandas as pd

    from qf_screen.data import CNDataStore, build_universe

    warm_start = str(pd.Timestamp(start) - pd.Timedelta(days=warmup_days))
    lock_dir = cache_dir_for(data_dir, market)
    lock_dir.mkdir(parents=True, exist_ok=True)
    with open(lock_dir / ".warm-pin.lock", "a+b") as pin_lock:
        # serialize the CENSUS too: a universe that changes while this
        # warmer waits on the lock must not yield a receipt describing
        # one symbol set while the cache was keyed on another — both the
        # universe resolution and the store builds happen INSIDE the
        # critical section, on the world as it is after the wait
        fcntl.flock(pin_lock.fileno(), fcntl.LOCK_EX)
        universe = build_universe(data_dir, market)
        symbols = list(universe.symbols)
        key = (f"hist{pd.Timestamp(warm_start).date()}-"
               f"{pd.Timestamp(end).date()}_"
               f"{CNDataStore.symbols_key(symbols)}")
        lock_path = lock_dir / f"store_{key}.warm.lock"
        with open(lock_path, "a+b") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            t0 = time.perf_counter()
            # the LOCKED universe object is pinned INTO both readers: a
            # bare symbol list would let each store re-resolve company
            # metadata / dir aliases on its own, and a change between
            # the two reads could key them differently
            store = CNDataStore(data_dir=data_dir, market=market,
                                symbols=symbols, universe=universe,
                                start=warm_start, end=end,
                                max_workers=max_workers)
            first_load_s = time.perf_counter() - t0
            outcome = "fresh_hit" if store.cache_hit else "rebuilt"
            t1 = time.perf_counter()
            again = CNDataStore(data_dir=data_dir, market=market,
                                symbols=symbols, universe=universe,
                                start=warm_start, end=end,
                                max_workers=max_workers)
            verify_load_s = time.perf_counter() - t1
            if not again.cache_hit:
                outcome = "unstable"
            return {
                "outcome": outcome,
                "first_load_s": round(first_load_s, 3),
                "verify_load_s": round(verify_load_s, 3),
                "fingerprint": store.fingerprint,
                "window_key": key,
                "symbols": len(symbols),
                "sessions": len(store.calendar),
                "span": f"{store.calendar[0].date()}"
                        f"..{store.calendar[-1].date()}",
                "cache_dir": str(lock_dir),
            }


def main(argv: Optional[Sequence[str]] = None) -> int:
    """``python -m qf_screen.cache_ops warm-store --data-dir D --start S
    --end E`` — print the warm receipt as JSON.  Exit 0 on fresh_hit /
    rebuilt, 4 on unstable (fail-closed for the loop driver)."""
    import argparse

    parser = argparse.ArgumentParser(prog="qf_screen.cache_ops")
    sub = parser.add_subparsers(dest="cmd", required=True)
    warm = sub.add_parser(
        "warm-store", help="build+verify the merged-store cache for one window")
    warm.add_argument("--data-dir", required=True)
    warm.add_argument("--start", required=True,
                      help="the run's train start (warmup is subtracted here)")
    warm.add_argument("--end", required=True, help="the run's holdout end")
    warm.add_argument("--market", default="cn")
    warm.add_argument("--warmup-days", type=int, default=500,
                      help="must match persist_screen_run's warmup (500)")
    warm.add_argument("--max-workers", type=int, default=8)
    args = parser.parse_args(argv)
    if args.cmd == "warm-store":
        try:
            receipt = warm_store_cache(
                args.data_dir, args.start, args.end, market=args.market,
                warmup_days=args.warmup_days, max_workers=args.max_workers)
        except Exception as exc:  # noqa: BLE001 — the receipt IS the failure
            print(json.dumps({"outcome": "failed",
                              "detail": f"{type(exc).__name__}: {exc}"}))
            return 4
        print(json.dumps(receipt))
        return 0 if receipt["outcome"] in ("fresh_hit", "rebuilt") else 4
    parser.error(f"unknown command {args.cmd!r}")
    return 2


if __name__ == "__main__":  # pragma: no cover - CLI entry
    raise SystemExit(main())


def cache_prune(data_dir, market: str = "cn", kinds: Optional[Sequence[str]] = None,
                stale: bool = False, older_than: Optional[float] = None,
                max_gb: Optional[float] = None, dry_run: bool = False) -> Dict[str, object]:
    """Plan a pruning (and run it unless ``dry_run``): what
    :func:`qf_screen.data.table_cache.cache_gc_plan` picks, then what
    :func:`~qf_screen.data.table_cache.cache_remove` took.

    ``stale`` needs the default universe's current source census to judge
    the merged-store caches with; when it cannot be had (no store at
    ``data_dir``) the plan goes ahead without judging them and says so.
    """
    from qf_screen.data.table_cache import cache_gc_plan, cache_remove, cache_dir_for

    current = None
    if stale:
        try:
            current = default_fingerprint(data_dir, market)
        except Exception as exc:                          # noqa: BLE001 - judge what we can
            logger.warning("cache prune: no current source census (%s) -- merged-store "
                           "caches are not judged", exc)
    plan = cache_gc_plan(data_dir, market, kinds, stale=stale, older_than=older_than,
                         max_gb=max_gb, current=current)
    removed = freed = 0
    if not dry_run and plan["remove"]:
        removed, freed = cache_remove(data_dir, market,
                                      [(row["kind"], row["name"]) for row in plan["remove"]])
    return {**plan, "removed": removed, "freed": freed,
            "cache_dir": str(cache_dir_for(data_dir, market))}


__all__ = ["cache_prune", "cache_status", "cache_warm", "default_fingerprint"]
