"""Persist a replayable monthly PIT screen run directory.

Writes ``universe.csv`` (long ``date,symbol``, including the previous
completed monthly seed snapshot), ``calendar.csv`` (every monthly rebalance
including zero-member dates), ``seed.csv``, ``universe_wide.csv`` (wide bool
table so an empty snapshot resets eligibility downstream), ``funnel.csv``
and ``manifest.json`` (preset YAML SHA-256 + effective spec + warnings).
"""
from __future__ import annotations

import hashlib
import json
import logging
from pathlib import Path
from typing import Any, Dict, Optional

import pandas as pd

from qf_screen.data import CNDataStore
from qf_screen.engine import ScreenEngine, ScreenSpec
from qf_screen.presets import preset_path
from qf_screen.schedule import preset_spec_dict

logger = logging.getLogger(__name__)


def _sha256_file(path: Path, chunk: int = 1 << 20) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            block = fh.read(chunk)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


def _pool_input_provenance(spec: ScreenSpec) -> list:
    """Record consolidated pool artifacts the preset's factors resolve to."""
    from qf_screen.data.factor_bridge import pool_family_file
    from qf_screen.rules import DslError, expr_names

    exprs = [str(f.get("expr", "")) for f in spec.filters] + \
            [str(r.get("expr", "")) for r in spec.rank]
    families = set()
    for expr in exprs:
        try:
            names = expr_names(expr)
        except DslError:
            continue
        for feat in names:
            if feat.startswith("factor_") and "__" in feat:
                families.add(feat[len("factor_"):].split("__", 1)[0])
    out = []
    for family in sorted(families):
        path = pool_family_file(family)
        if path is None:
            continue
        stat = path.stat()
        generated = None
        registry = path.parent / "formulas.json"
        if registry.is_file():
            try:
                generated = json.loads(
                    registry.read_text(encoding="utf-8")).get("generated")
            except (OSError, ValueError):
                pass
        out.append({
            "family": family,
            "path": str(path),
            "sha256": _sha256_file(path),
            "mtime": pd.Timestamp(stat.st_mtime, unit="s").isoformat(),
            "registry_generated": generated,
        })
    return out


def persist_screen_run(
    preset: str,
    out_dir,
    *,
    start: str,
    end: str,
    freq: str = "M",
    apply_top_n: bool = False,
    seed_previous: bool = True,
    warmup_days: int = 500,
    data_dir: Optional[str] = None,
    max_workers: int = 1,
    use_cache: bool = True,
    store: Optional[CNDataStore] = None,
) -> Dict[str, Any]:
    """Build (or reuse ``store``) and persist the causal PIT screen schedule."""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    yaml_path = preset_path(preset)
    yaml_sha = _sha256_file(yaml_path)
    spec = ScreenSpec.from_yaml(preset)
    if store is None:
        store = CNDataStore(
            data_dir=data_dir,
            start=str(pd.Timestamp(start) - pd.Timedelta(days=warmup_days)),
            end=end,
            max_workers=max_workers,
            use_cache=use_cache,
        )
    engine = ScreenEngine(store)
    schedule, funnel, detail = engine.schedule(
        spec, start=start, end=end, freq=freq, apply_top_n=apply_top_n,
        completed_only=True, seed_previous=seed_previous, return_detail=True)

    pool_inputs = _pool_input_provenance(spec)
    for item in pool_inputs:
        gen = item.get("registry_generated") or item["mtime"]
        detail.warnings.append(
            f"pool factor {item['family']} ({item['path']}) generated {gen}: "
            "historical values are a retrospective backfill over the current "
            "panel, not frozen factor vintages")
    if seed_previous and detail.seed_date is None:
        detail.warnings.append(
            f"no completed {freq} period-end before {start} available for seed")

    universe_path = out / "universe.csv"
    schedule.assign(date=schedule["date"].dt.strftime("%Y-%m-%d")) \
        .to_csv(universe_path, index=False)
    cal_path = out / "calendar.csv"
    detail.rebalances.assign(
        date=detail.rebalances["date"].dt.strftime("%Y-%m-%d"),
        decision_date=detail.rebalances["decision_date"].dt.strftime("%Y-%m-%d"),
    ).to_csv(cal_path, index=False)
    funnel.to_csv(out / "funnel.csv", index=False)

    seed_path = out / "seed.csv"
    if detail.seed_date is not None:
        seed_df = schedule[schedule["date"] == detail.seed_date]
        seed_df.assign(date=seed_df["date"].dt.strftime("%Y-%m-%d")) \
            .to_csv(seed_path, index=False)
    else:
        pd.DataFrame(columns=["date", "symbol"]).to_csv(seed_path, index=False)

    # Wide bool table: an explicit all-False row on an empty rebalance resets
    # asof membership downstream instead of carrying the prior basket forward.
    from qf_factor.framework.selection.pit_tables import pit_universe_wide
    wide = pit_universe_wide(schedule)
    if detail.seed_date is not None and wide.empty:
        wide = pd.DataFrame(False, index=[detail.seed_date],
                            columns=pd.Index([], name="symbol"))
    wide.index.name = "date"
    wide_path = out / "universe_wide.csv"
    wide.to_csv(wide_path)

    manifest = {
        "preset": spec.name,
        "preset_yaml": str(yaml_path),
        "preset_yaml_sha256": yaml_sha,
        "effective_spec": preset_spec_dict(spec),
        "window": {"start": str(pd.Timestamp(start).date()),
                   "end": str(pd.Timestamp(end).date())},
        "freq": freq,
        "apply_top_n": apply_top_n,
        "seed_previous": seed_previous,
        "schedule_detail": detail.to_manifest(),
        "pool_inputs": pool_inputs,
        "store": {
            "last_session": str(pd.Timestamp(store.last_session).date()),
            "decision_date": str(pd.Timestamp(store.decision_date).date()),
            "n_symbols": len(engine.panel.symbols),
        },
        "artifacts": {
            "universe": universe_path.name,
            "calendar": cal_path.name,
            "seed": seed_path.name,
            "universe_wide": wide_path.name,
            "funnel": "funnel.csv",
        },
    }
    manifest_path = out / "manifest.json"
    manifest_path.write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False, default=str) + "\n",
        encoding="utf-8")
    logger.info("persisted %s screen: %d rebalances (%s seed), %d rows -> %s",
                spec.name, len(detail.rebalances),
                manifest["schedule_detail"]["seed_date"], len(schedule), out)
    return {"out_dir": str(out), "manifest_path": str(manifest_path),
            "manifest": manifest, "schedule": schedule, "detail": detail}
