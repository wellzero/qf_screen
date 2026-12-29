"""Persist a replayable monthly PIT screen run directory.

Writes ``universe.csv`` (long ``date,symbol``, including the previous
completed monthly seed snapshot), ``calendar.csv`` (every monthly rebalance
including zero-member dates), ``seed.csv``, ``universe_wide.csv`` (wide bool
table so an empty snapshot resets eligibility downstream), ``funnel.csv``
and ``manifest.json`` (preset YAML SHA-256 + effective spec + warnings).
Every generated artifact carries its SHA-256 and row count in the manifest
so a downstream loader can fail closed on any later modification, and the
universe ST policy actually used is recorded explicitly (the preset's own
retrospective name-snapshot exclusion, or the strict causal price-band
detector variant).
"""
from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import replace
from pathlib import Path
from typing import Any, Dict, Optional

import pandas as pd

from qf_screen.data import CNDataStore
from qf_screen.engine import ScreenEngine, ScreenSpec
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
    all_passers_mode: str = "filter_only",
    seed_previous: bool = True,
    warmup_days: int = 500,
    data_dir: Optional[str] = None,
    max_workers: int = 1,
    use_cache: bool = True,
    store: Optional[CNDataStore] = None,
    st_policy: str = "preset",
    preset_record: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Build (or reuse ``store``) and persist the causal PIT screen schedule.

    ``preset_record`` pins the resolution: pass a record from
    :func:`qf_screen.presets.resolve_preset` (as the runner does from its
    CLI preflight) and it is VERIFIED against the file on disk
    (:func:`qf_screen.presets.verify_preset_record`) and used directly —
    the raw preset string is never re-resolved mid-run.  Without it the
    preset is resolved here, once.

    ``st_policy`` selects the ST/*ST universe treatment:

    * ``"preset"`` — the preset's own ``universe.exclude_st`` (a CURRENT
      company-list snapshot applied across history: retrospective, and
      recorded as such in the manifest);
    * ``"strict_causal"`` — a research clone with ``exclude_st=False`` and
      ``st_band=True``: historical ST names are excluded only from their
      band-detected dates onward, by the qf_factor price-band state machine.
      Membership of the two variants is never merged downstream.
    """
    if st_policy not in ("preset", "strict_causal"):
        raise ValueError("st_policy must be 'preset' or 'strict_causal'")
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    from qf_screen.presets import resolve_preset, verify_preset_record
    if preset_record is not None:
        preset_record = verify_preset_record(preset_record)
    else:
        preset_record = resolve_preset(preset)
    yaml_path = Path(str(preset_record["path"]))
    yaml_sha = str(preset_record["sha256"])
    spec = ScreenSpec.from_yaml(str(yaml_path))
    # a persisted screen is a RESEARCH artifact: capped export of a
    # rankless preset would truncate raw symbol order (the store's
    # order), not a deterministic cap policy — fail closed before any
    # expensive store build.  (The interactive engine's run()/validate()
    # keep their documented rankless "top N passers" semantics.)
    if apply_top_n and not spec.rank and (spec.top_n or spec.max_per_industry):
        raise ValueError(
            f"preset {spec.name!r} has no rank block: capped export "
            "(apply_top_n with top_n/max_per_industry) is not meaningful "
            "without one — truncation would follow raw symbol order, not a "
            "deterministic cap policy")
    # a causal ST clone is a no-op when the preset already runs the band
    # detector without the name-snapshot exclusion — say so, never imply a
    # second variant where the semantics did not change
    clone_effect = "not_requested"
    if st_policy == "strict_causal":
        clone_effect = ("no_op"
                        if (not spec.universe.exclude_st
                            and spec.universe.st_band) else "changed")
        spec = replace(spec, universe=replace(
            spec.universe, exclude_st=False, st_band=True))
    if store is None:
        store = CNDataStore(
            data_dir=data_dir,
            start=str(pd.Timestamp(start) - pd.Timedelta(days=warmup_days)),
            end=end,
            max_workers=max_workers,
            use_cache=use_cache,
        )
    if all_passers_mode not in ("filter_only", "rankable"):
        raise ValueError("all_passers_mode must be 'filter_only' or 'rankable'")
    engine = ScreenEngine(store)
    schedule, funnel, detail = engine.schedule(
        spec, start=start, end=end, freq=freq, apply_top_n=apply_top_n,
        universe_mode=(None if apply_top_n else all_passers_mode),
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
    # pd.to_datetime first: a preset whose filters pass NOTHING (e.g. a
    # board the store does not price) yields an empty schedule/rebalances
    # frame, whose date columns are object dtype — .dt.strftime on them
    # raises AttributeError and masks the data verdict with a crash.
    schedule.assign(date=pd.to_datetime(schedule["date"]).dt.strftime("%Y-%m-%d")) \
        .to_csv(universe_path, index=False)
    cal_path = out / "calendar.csv"
    detail.rebalances.assign(
        date=pd.to_datetime(detail.rebalances["date"]).dt.strftime("%Y-%m-%d"),
        decision_date=pd.to_datetime(
            detail.rebalances["decision_date"]).dt.strftime("%Y-%m-%d"),
    ).to_csv(cal_path, index=False)
    funnel.to_csv(out / "funnel.csv", index=False)

    seed_path = out / "seed.csv"
    if detail.seed_date is not None:
        seed_df = schedule[schedule["date"] == detail.seed_date]
        # same empty-frame guard: a zero-member seed snapshot selects no rows
        seed_df.assign(
            date=pd.to_datetime(seed_df["date"]).dt.strftime("%Y-%m-%d")) \
            .to_csv(seed_path, index=False)
    else:
        pd.DataFrame(columns=["date", "symbol"]).to_csv(seed_path, index=False)

    # Wide bool table: reindex onto the FULL rebalance calendar so an
    # intermediate empty month survives as an explicit all-False row and
    # resets asof membership downstream instead of carrying the prior basket.
    from qf_factor.framework.selection.pit_tables import pit_universe_wide
    cal_dates = pd.DatetimeIndex(detail.rebalances["date"])
    wide = pit_universe_wide(schedule).reindex(
        cal_dates, fill_value=False).astype(bool)
    if not wide.index.equals(cal_dates):
        raise AssertionError("wide screen index does not match rebalance calendar")
    wide.index.name = "date"
    wide_path = out / "universe_wide.csv"
    wide.to_csv(wide_path)

    # exact preset composite scores at each screen snapshot (frozen until the
    # next rebalance) for the frozen-screen-rank baseline
    scores_path = out / "member_scores.csv"
    detail.member_scores.assign(
        date=pd.to_datetime(detail.member_scores["date"]).dt.strftime("%Y-%m-%d")
    ).to_csv(scores_path, index=False)

    screen_semantics = "capped" if apply_top_n else all_passers_mode
    if all_passers_mode == "filter_only" and not apply_top_n and spec.rank:
        detail.warnings.append(
            "filter_only all-passers: membership includes filter passers even "
            "when the preset rank score is NaN (factor-independent pool)")
    detail.warnings.append(
        "current preset YAML and static store metadata applied across history: "
        "the screen definition itself is a retrospective snapshot")

    def _artifact(path: Path, rows: Optional[int] = None) -> Dict[str, Any]:
        record: Dict[str, Any] = {"file": path.name,
                                  "sha256": _sha256_file(path)}
        if rows is not None:
            record["rows"] = int(rows)
        return record

    universe_policy = {
        "st_mode": ("strict_causal_band_detector" if spec.universe.st_band
                    else "retrospective_snapshot"),
        "requested_st_policy": st_policy,
        "clone_effect": clone_effect,
        "exclude_st": bool(spec.universe.exclude_st),
        "st_band": bool(spec.universe.st_band),
        "note": ("historical ST exclusion via the qf_factor main-board "
                 "price-band state machine, from each name's first blocked "
                 "date onward" if spec.universe.st_band else
                 "today's company-list ST snapshot applied across the whole "
                 "history (forward-only flag; NOT point-in-time)"),
    }

    manifest = {
        "preset": spec.name,
        "preset_record": preset_record,
        "preset_yaml": str(yaml_path),
        "preset_yaml_sha256": yaml_sha,
        "effective_spec": preset_spec_dict(spec),
        "universe_policy": universe_policy,
        "window": {"start": str(pd.Timestamp(start).date()),
                   "end": str(pd.Timestamp(end).date())},
        "freq": freq,
        "apply_top_n": apply_top_n,
        "screen_semantics": screen_semantics,
        "seed_previous": seed_previous,
        "schedule_detail": detail.to_manifest(),
        "pool_inputs": pool_inputs,
        "store": {
            "last_session": str(pd.Timestamp(store.last_session).date()),
            "decision_date": str(pd.Timestamp(store.decision_date).date()),
            "n_symbols": len(engine.panel.symbols),
        },
        "artifacts": {
            "universe": _artifact(universe_path, len(schedule)),
            "calendar": _artifact(cal_path, len(detail.rebalances)),
            "seed": _artifact(
                seed_path,
                int((schedule["date"] == detail.seed_date).sum())
                if detail.seed_date is not None else 0),
            "universe_wide": _artifact(wide_path, len(wide)),
            "member_scores": _artifact(scores_path, len(detail.member_scores)),
            "funnel": _artifact(out / "funnel.csv", len(funnel)),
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
