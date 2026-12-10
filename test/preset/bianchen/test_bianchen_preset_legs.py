"""The bianchen preset family's structural invariants (hermetic).

Pins, against the records the standalone verifiers in this directory
refresh (``leg_verification.json`` — the independent recomputation of
every leg; ``kind_clusters.json`` — the one-representative-per-factor-
kind election):

* every ``factor_Bianchen__<column>`` leg the hand-designed presets
  reference was recomputation-verified OK;
* no WARN/FAIL leg is ever referenced;
* every same-kind duplicate (absorbed at election) stays OUT of the
  presets — one representative per factor kind, never both;
* every representative is used exactly once across the family (the
  completeness contract the family was designed under).

Skips cleanly when the bianchen preset dir or the records are absent
(a checkout without the uncommitted presets / records).
"""
from __future__ import annotations

import json
import re
from collections import Counter
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
PRESET_DIR = REPO / "qf_screen" / "presets" / "bianchen"
VERIFICATION = HERE / "leg_verification.json"
CLUSTERS = HERE / "kind_clusters.json"

pytestmark = pytest.mark.unit

HAND_PRESETS = [
    "bianchen_value_anchor", "bianchen_quality_compounder",
    "bianchen_staged_dip", "bianchen_contrarian_washout",
    "bianchen_neglect_quiet", "bianchen_smallcap_doublelow",
    "bianchen_momentum_trend", "bianchen_tailwind_rotation",
]


def _requires_records():
    if not PRESET_DIR.is_dir():
        pytest.skip("bianchen preset dir absent")
    for name in HAND_PRESETS:
        if not (PRESET_DIR / f"{name}.yaml").is_file():
            pytest.skip(f"{name}.yaml absent")
    if not VERIFICATION.is_file() or not CLUSTERS.is_file():
        pytest.skip("verification records absent — run the verifiers")


def _legs_per_preset():
    return {name: sorted(set(re.findall(
        r"factor_Bianchen__(\w+)",
        (PRESET_DIR / f"{name}.yaml").read_text(encoding="utf-8"))))
        for name in HAND_PRESETS}


def test_every_leg_is_recomputation_verified_ok():
    _requires_records()
    verdicts = {r["leg"]: r["verdict"]
                for r in json.loads(VERIFICATION.read_text(encoding="utf-8"))}
    referenced = sorted(set().union(*_legs_per_preset().values()))
    unverified = [l for l in referenced if verdicts.get(l) != "OK"]
    assert not unverified, (
        f"preset legs without an OK recomputation record (run "
        f"verify_factor_legs.py after the next distill refresh, or drop "
        f"the leg): {unverified}")


def test_no_same_kind_duplicate_blended():
    _requires_records()
    clusters = json.loads(CLUSTERS.read_text(encoding="utf-8"))
    absorbed = set(sum(clusters["absorbed"].values(), []))
    referenced = sorted(set().union(*_legs_per_preset().values()))
    leaked = [l for l in referenced if l in absorbed]
    assert not leaked, (
        f"same-kind duplicates referenced as legs (their representative "
        f"already carries the signal — see kind_clusters.json): {leaked}")


def test_every_representative_used_exactly_once():
    _requires_records()
    clusters = json.loads(CLUSTERS.read_text(encoding="utf-8"))
    reps = set(clusters["representatives"])
    per_preset = _legs_per_preset()
    counts = Counter(l for legs in per_preset.values() for l in legs)
    missing = sorted(reps - set(counts))
    twice = sorted(l for l, n in counts.items() if n > 1)
    assert not missing, (
        f"kind representatives unused by any preset (complete the family "
        f"or re-run the election): {missing}")
    assert not twice, f"representatives blended in more than one preset: {twice}"
