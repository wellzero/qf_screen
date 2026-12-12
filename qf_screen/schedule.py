"""Causal rebalance calendars and schedule metadata for PIT screen exports.

The long ``date,symbol`` CSV remains the interchange format with
``qf_factor``; this module supplies the pieces a flat CSV cannot carry:
the complete rebalance calendar (including zero-member dates), the
previous completed period's seed snapshot, and an explicit record of
inputs that are not verifiably point-in-time.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import List, Optional, Sequence

import pandas as pd


@dataclass
class ScheduleDetail:
    """Per-rebalance diagnostics and provenance alongside the long schedule."""

    rebalances: pd.DataFrame
    seed_date: Optional[pd.Timestamp] = None
    warnings: List[str] = field(default_factory=list)
    pool_inputs: List[dict] = field(default_factory=list)
    universe_mode: str = "capped"
    member_scores: pd.DataFrame = field(default_factory=pd.DataFrame)

    def to_manifest(self) -> dict:
        return {
            "universe_mode": self.universe_mode,
            "seed_date": (self.seed_date.strftime("%Y-%m-%d")
                          if self.seed_date is not None else None),
            "n_rebalances": int(len(self.rebalances)),
            "n_empty_rebalances": int(self.rebalances["is_empty"].sum())
            if not self.rebalances.empty else 0,
            "warnings": list(self.warnings),
            "pool_inputs": list(self.pool_inputs),
        }


def completed_period_end_positions(
    calendar: pd.DatetimeIndex,
    positions: Sequence[int],
    freq: str,
    decision_date: Optional[pd.Timestamp] = None,
) -> List[int]:
    """Keep only period-end sessions whose calendar period has completed.

    A period is complete when a later session in ``calendar`` already
    belongs to the next period.  For the final period in the store — where
    no later session exists yet — the period counts as complete only when
    its last session IS ``decision_date`` (not a truncated/in-flight tail)
    AND the next weekday falls in a later period (e.g. Friday before a
    month-start Monday, or month-end itself).  A mid-month cutoff such as
    2026-06-15 is therefore never mistaken for June's month-end.
    """
    cal = pd.DatetimeIndex(calendar).normalize()
    if str(freq).upper() in ("D", "1D"):
        # legacy every-session screen method: every session is a snapshot
        return [int(pos) for pos in positions if 0 <= int(pos) < len(cal)]
    periods = cal.to_period(freq)
    last_by_period: dict = {}
    for pos in positions:
        if 0 <= pos < len(cal):
            last_by_period[periods[pos]] = pos

    decision = pd.Timestamp(decision_date).normalize() \
        if decision_date is not None else None
    out: List[int] = []
    for period, pos in sorted(last_by_period.items()):
        day = cal[pos]
        if pos + 1 < len(cal):
            if periods[pos + 1] != period:
                out.append(pos)
            continue
        if decision is not None and day == decision \
                and (day + pd.offsets.BDay(1)).to_period(freq) != period:
            out.append(pos)
    return out


def preset_spec_dict(spec) -> dict:
    """JSON-safe effective ScreenSpec snapshot (after CLI/preset overrides)."""
    uni = spec.universe
    return {
        "name": spec.name,
        "filters": list(spec.filters),
        "rank": list(spec.rank),
        "top_n": spec.top_n,
        "max_per_industry": spec.max_per_industry,
        "universe": {
            "boards": list(uni.boards),
            "symbols": list(uni.symbols) if uni.symbols is not None else None,
            "exclude_st": uni.exclude_st,
            "min_listed_days": uni.min_listed_days,
            "st_band": uni.st_band,
        },
        "source": spec.source,
    }
