"""The built-in preset library itself: structure, compilation, hygiene.

Every preset under ``qf_screen/presets/<family>/`` must load through the
real loader, validate against the schema, compile every filter as a
boolean DSL expression and every rank leg as a numeric one, carry the
required hygiene block, and be documented -- hermetically, no store
needed.  The catalog is pinned so a stray file cannot ship silently, and
so is the layout: similar screens share a family folder.
"""
from __future__ import annotations

import pytest
import yaml

from qf_screen.engine import ScreenSpec
from qf_screen.presets import (
    PRESET_DIR, REQUIRED_HYGIENE, built_in_presets, load_preset, preset_path,
)

#: the shipped catalog by family folder -- each preset is the file
#: ``presets/<family>/<name>.yaml``: 5 originals + 45 new (PLAN_presets.md)
#: + 4 undervalued+tailwind presets (2026-11-27)
FAMILIES = {
    "value_income": {
        # originals
        "value_dividend",
        "deep_value_pb", "fcf_cash_cow", "magic_formula", "high_dividend_yield",
        "dividend_growth_quality", "low_ps_sales_value", "low_pcf_cash_value",
        # the levered names the screens above keep out, at the same
        # cheap-and-paying bars
        "financial_blue_chips",
    },
    "quality_strength": {
        # originals
        "quality_growth",
        "high_roe_compounders", "net_cash_fortress", "high_margin_moat",
        "cash_earnings_quality", "quality_at_reasonable_price",
    },
    "growth_garp": {
        "garp_peg", "hyper_growth_revenue", "earnings_acceleration",
        "growth_momentum", "value_turnaround_growth",
    },
    "technical_momentum": {
        # originals
        "momentum_trend", "low_vol_defensive",
        "breakout_52w_high", "long_term_momentum_12m", "short_term_momentum_3m",
        "steady_uptrend_low_vol", "volume_expansion_trend",
        "low_turnover_neglected", "volatility_compression",
    },
    "mean_reversion": {
        "uptrend_pullback", "short_term_reversal_quality", "deep_oversold_value",
        "quiet_pullback_low_vol",
    },
    "size_board": {
        "small_cap_value", "small_cap_quality_momentum", "mid_cap_core_growth",
        "large_cap_blue_chip", "chinext_growth_leaders", "star_tech_leaders",
        "bj_emerging_leaders",
    },
    "alt_smart_money": {
        # originals
        "smart_money_ashare",
        "chip_concentration", "analyst_consensus_buy", "margin_momentum_ashare",
        "clean_governance_insider", "institutional_block_value",
    },
    "multifactor": {
        "industry_neutral_value", "industry_neutral_momentum",
        "all_weather_multifactor", "value_momentum_combo",
    },
    # undervalued + tailwind (value with a catalyst, added 2026-11-27)
    "undervalue_tailwind": {
        "undervalued_tailwind", "davis_double_play", "left_side_accumulation",
        "capital_inflection_value",
    },
    # the distilled bianchen doctrine screens (2026-12)
    "bianchen": {
        "bianchen_base_breakout", "bianchen_contrarian_washout",
        "bianchen_distilled_contrarian", "bianchen_distilled_core",
        "bianchen_distilled_liquidity", "bianchen_four_winners",
        "bianchen_growth_to_value", "bianchen_mined_valgrav",
        "bianchen_momentum_trend", "bianchen_neglect_quiet",
        "bianchen_quality_compounder", "bianchen_smallcap_doublelow",
        "bianchen_staged_dip", "bianchen_tailwind_rotation",
        "bianchen_valuation_gravity", "bianchen_value_anchor",
    },
}
CATALOG = {name for names in FAMILIES.values() for name in names}


def test_the_catalog_is_exactly_the_named_presets():
    assert set(built_in_presets()) == CATALOG
    assert len(CATALOG) == 70


def test_similar_screens_share_a_family_folder():
    """The layout: every built-in sits one directory deep in the family the
    catalog names -- ``value_income/value_dividend.yaml``, not a loose
    ``value_dividend.yaml`` next to ``__init__.py``.  The folder only groups
    similar screens (a preset is named by its file stem and ``preset_path``
    resolves the name), so this pin is what keeps the catalog from drifting back
    into one flat pile."""
    for family, names in FAMILIES.items():
        assert names, family
        folder = PRESET_DIR / family
        assert folder.is_dir(), family
        for name in names:
            assert preset_path(name) == folder / f"{name}.yaml", name
    # ... and nothing ships loose at the top level
    assert not [path.name for path in PRESET_DIR.glob("*.yaml")], \
        "a preset outside a family folder"


@pytest.mark.parametrize("name", sorted(CATALOG))
def test_every_preset_loads_validates_and_compiles(name):
    path = preset_path(name)
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))

    # the name is the file stem, and the file is documented
    assert doc["name"] == name
    assert len(str(doc.get("description", "")).strip()) >= 60, \
        "every shipped preset carries a real description"

    spec = ScreenSpec.from_yaml(name)        # schema + boolean filters compile
    assert spec.name == name
    ranker = spec.ranker()                   # every rank leg compiles numeric
    assert ranker is not None, "every shipped preset ranks its passers"
    assert len(ranker.rankers) >= 1

    # the required hygiene block leads the funnel, in order
    loaded = load_preset(name)
    hygiene_exprs = [expr.replace(" ", "")
                     for _n, expr in REQUIRED_HYGIENE]
    head = [str(f["expr"]).replace(" ", "") for f in loaded["filters"][:3]]
    assert head == hygiene_exprs

    # the knobs are sane
    assert spec.top_n is None or (isinstance(spec.top_n, int) and spec.top_n >= 0)
    assert spec.max_per_industry is None or spec.max_per_industry >= 1
    boards = spec.universe.boards
    assert boards and all(isinstance(b, str) for b in boards)


def test_the_two_data_limited_presets_say_so_in_their_description():
    """smart_money_ashare (dead northbound disclosure) and
    bj_emerging_leaders (no BJ prices in the default merge) ship anyway --
    their descriptions must keep explaining why their membership can be
    tiny, so a 0-member run reads as data honesty, not a bug."""
    for name, needle in (("smart_money_ashare", "northbound"),
                         ("bj_emerging_leaders", "ONE Beijing name")):
        text = load_preset(name)["description"]
        assert needle in text, name


def test_inspect_survives_a_failed_boards_rule(store):
    """A name that FAILS a preset's board restriction reaches the failed-
    rule card, whose "what the rule read" leg used to parse the
    BoardFilter's DESCRIPTION as a DSL expression -- and 'boards: bj' does
    not parse.  Surfaced when the 50-preset library added a Beijing-only
    preset: inspecting any main-board name through every preset crashed."""
    from qf_screen.engine import ScreenEngine

    engine = ScreenEngine(store)
    card = engine.inspect("SH600001", presets=["bj_emerging_leaders"])
    entry = card.presets[0]
    assert entry["preset"] == "bj_emerging_leaders" and not entry["member"]
    boards = [f for f in entry["failed"] if f["rule"] == "boards"]
    assert boards and boards[0]["features"] == {}   # quoted nothing, crashed not
