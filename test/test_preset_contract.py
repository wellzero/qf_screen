"""Preset-resolution contract: any valid preset — built-in, user YAML,
override, or direct path — resolves through ONE boundary into a record
(requested id, kind, path, spec name, YAML sha256, safe slug) that
downstream runners persist and compare by identity.

Also covers the generic preset SHAPE matrix at the persist layer: no rank
block, capped top-N, user symbol sets, and the strict-ST clone being an
explicit no-op when the preset already runs the band detector.
"""
from __future__ import annotations

import json

import pandas as pd
import pytest

from qf_screen.data import CNDataStore
from qf_screen.engine import ScreenEngine, ScreenSpec, UniverseSpec
from qf_screen.presets import (
    PresetError, preset_path, resolve_preset, safe_preset_slug)

pytestmark = pytest.mark.unit

USER_PRESET = """
name: {name}
description: user fixture for the preset contract
universe:
  boards: [all]
  exclude_st: {exclude_st}
filters:
  - {{name: value, expr: "pe_ttm > 0 and pe_ttm < 30"}}
"""


def _write_user_preset(directory, name: str, *, exclude_st: bool = True):
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{name}.yaml"
    path.write_text(USER_PRESET.format(name=name, exclude_st=exclude_st),
                    encoding="utf-8")
    return path


# ------------------------------------------------------------ resolution
def test_resolve_built_in_non_bianchen():
    record = resolve_preset("momentum_trend")
    assert record["requested"] == "momentum_trend"
    assert record["kind"] == "built-in"
    assert record["spec_name"] == "momentum_trend"
    assert record["slug"] == "momentum_trend"
    assert len(str(record["sha256"])) == 64
    assert str(record["path"]).endswith("momentum_trend.yaml")
    # the resolved path is exactly what preset_path resolves
    assert str(record["path"]) == str(preset_path("momentum_trend").resolve())


def test_resolve_user_override_and_path_agree(tmp_path):
    user_dir = tmp_path / "presets"
    direct = _write_user_preset(user_dir, "my_user_screen")
    import os
    old = os.environ.get("QF_SCREEN_PRESETS_DIR")
    os.environ["QF_SCREEN_PRESETS_DIR"] = str(user_dir)
    try:
        by_name = resolve_preset("my_user_screen")
        assert by_name["kind"] == "user"
        # the same file by direct path resolves identically (same sha)
        by_path = resolve_preset(str(direct))
        assert by_path["kind"] == "path"
        assert by_path["sha256"] == by_name["sha256"]
        assert by_path["spec_name"] == by_name["spec_name"]

        # a user file named like a built-in REPLACES it: kind "override",
        # fingerprinted as the USER's file (its own sha, not the built-in's)
        import hashlib
        override_file = _write_user_preset(user_dir, "momentum_trend")
        over = resolve_preset("momentum_trend")
        assert over["kind"] == "override"
        assert over["sha256"] == hashlib.sha256(
            override_file.read_bytes()).hexdigest()
        assert over["sha256"] != hashlib.sha256(
            preset_path("value_dividend").read_bytes()).hexdigest()
    finally:
        if old is None:
            del os.environ["QF_SCREEN_PRESETS_DIR"]
        else:
            os.environ["QF_SCREEN_PRESETS_DIR"] = old


def test_resolve_unknown_and_invalid_fail_closed(tmp_path):
    with pytest.raises(PresetError, match="not found"):
        resolve_preset("no_such_preset_anywhere")
    bad = tmp_path / "broken.yaml"
    bad.write_text(
        "name: broken\nfilters:\n  - {name: x, expr: close_raw > 0}\n"
        "unknown_key: 1\n", encoding="utf-8")
    with pytest.raises(PresetError, match="unknown key"):
        resolve_preset(str(bad))


def test_safe_slug_sanitizes_and_rejects():
    assert safe_preset_slug("simple_name-1.yaml") == "simple_name-1.yaml"
    assert safe_preset_slug("my screen") == "my_screen"
    assert safe_preset_slug("a/b\\c..d") == "a_b_c..d"
    assert safe_preset_slug("x" * 100) == "x" * 64
    for bad in ("", " ", ".", "..", "///", "***"):
        with pytest.raises(PresetError, match="no safe output slug"):
            safe_preset_slug(bad)


def test_output_slug_is_collision_safe(tmp_path):
    """Two valid presets whose spec names normalize to the SAME slug
    (truncation, or characters sanitization erases) get DIFFERENT output
    slugs: the sanitized slug plus 8 hex of the YAML sha256."""
    from qf_screen.presets import preset_output_slug

    long_a = "x" * 100 + "a"
    long_b = "x" * 100 + "b"
    slug_a = safe_preset_slug(long_a)
    slug_b = safe_preset_slug(long_b)
    assert slug_a == slug_b == "x" * 64          # the collision itself
    out_a = preset_output_slug(slug_a, "aa" * 32)
    out_b = preset_output_slug(slug_b, "bb" * 32)
    assert out_a != out_b
    assert out_a == "x" * 55 + "-aaaaaaaa"
    assert len(out_a) <= 64
    # sanitized-character collisions separate the same way
    assert safe_preset_slug("my screen") == safe_preset_slug("my:screen")
    assert preset_output_slug("my_screen", "11" * 32) \
        != preset_output_slug("my_screen", "22" * 32)
    # and the resolved record carries it, deterministically per content
    user_dir = tmp_path / "presets"
    file_a = _write_user_preset(user_dir, long_a)
    _write_user_preset(user_dir, long_b)
    import os
    old = os.environ.get("QF_SCREEN_PRESETS_DIR")
    os.environ["QF_SCREEN_PRESETS_DIR"] = str(user_dir)
    try:
        rec_a = resolve_preset(long_a)
        rec_path = resolve_preset(str(file_a))   # same file, by path
        rec_b = resolve_preset(long_b)
        assert rec_a["slug"] == rec_b["slug"]            # raw slugs collide
        assert rec_a["output_slug"] != rec_b["output_slug"]
        assert rec_a["output_slug"] == rec_path["output_slug"]
        assert rec_a["output_slug"].endswith("-" + rec_a["sha256"][:8])
        # editing the preset moves the default output dir (content identity)
        file_a.write_text(file_a.read_text(encoding="utf-8") + "# edited\n",
                          encoding="utf-8")
        assert resolve_preset(long_a)["output_slug"] != rec_a["output_slug"]
    finally:
        if old is None:
            del os.environ["QF_SCREEN_PRESETS_DIR"]
        else:
            os.environ["QF_SCREEN_PRESETS_DIR"] = old


def test_resolve_record_carries_rank_flag(tmp_path):
    user_dir = tmp_path / "presets"
    _write_user_preset(user_dir, "contract_flag_norank")
    (user_dir / "contract_flag_ranked.yaml").write_text(
        USER_PRESET.format(name="contract_flag_ranked", exclude_st=True)
        + "rank:\n  - {expr: \"pct_rank(pe_ttm)\", weight: 1.0}\n",
        encoding="utf-8")
    import os
    old = os.environ.get("QF_SCREEN_PRESETS_DIR")
    os.environ["QF_SCREEN_PRESETS_DIR"] = str(user_dir)
    try:
        assert resolve_preset("contract_flag_norank")["has_rank"] is False
        assert resolve_preset("contract_flag_ranked")["has_rank"] is True
    finally:
        if old is None:
            del os.environ["QF_SCREEN_PRESETS_DIR"]
        else:
            os.environ["QF_SCREEN_PRESETS_DIR"] = old


def test_rankless_capping_shape_loads_and_is_flagged(tmp_path):
    """A rankless preset with cap knobs is a VALID file (the interactive
    engine's documented 'top N passers' semantics); the resolution record
    flags it, and the rejection lives downstream — capped PERSIST export
    and the qf_factor runner/CLI — not at load."""
    from qf_screen.presets import read_preset

    shape = tmp_path / "cap_norank.yaml"
    shape.write_text("name: cap_norank\nuniverse:\n  boards: [all]\n"
                     "filters:\n  - {name: v, expr: pe_ttm > 0}\ntop_n: 5\n",
                     encoding="utf-8")
    doc = read_preset(shape)                 # loads fine
    assert doc["top_n"] == 5
    record = resolve_preset(str(shape))
    assert record["has_rank"] is False       # ...and the record says so


def test_verify_preset_record_detects_drift(tmp_path):
    from qf_screen.presets import verify_preset_record

    user_dir = tmp_path / "presets"
    path = _write_user_preset(user_dir, "contract_drift")
    record = resolve_preset(str(path))
    assert verify_preset_record(record) is record      # unchanged verifies
    path.write_text(path.read_text(encoding="utf-8") + "# drift\n",
                    encoding="utf-8")
    with pytest.raises(PresetError, match="changed since it was resolved"):
        verify_preset_record(record)
    path.unlink()
    with pytest.raises(PresetError, match="no longer exists"):
        verify_preset_record(record)
    with pytest.raises(PresetError, match="no pinned path"):
        verify_preset_record({"requested": "x"})


# ------------------------------------------------- persist-layer contract
@pytest.fixture(scope="module")
def engine(store_dir):
    return ScreenEngine(CNDataStore(store_dir, warmup_rows=320))


def test_persist_records_requested_kind_and_slug(engine, tmp_path, monkeypatch):
    from qf_screen.screen_run import persist_screen_run

    user_dir = tmp_path / "presets"
    _write_user_preset(user_dir, "contract_user_screen")
    monkeypatch.setenv("QF_SCREEN_PRESETS_DIR", str(user_dir))
    manifest = persist_screen_run(
        "contract_user_screen", tmp_path / "run",
        start="2026-03-01", end="2026-06-30", freq="M",
        store=engine.store)["manifest"]
    record = manifest["preset_record"]
    assert record["requested"] == "contract_user_screen"
    assert record["kind"] == "user"
    assert record["spec_name"] == "contract_user_screen"
    assert record["slug"] == "contract_user_screen"
    assert record["sha256"] == manifest["preset_yaml_sha256"]
    # an overridden built-in is fingerprinted as the USER's file
    import hashlib
    override_file = _write_user_preset(user_dir, "momentum_trend")
    over = persist_screen_run(
        "momentum_trend", tmp_path / "over",
        start="2026-03-01", end="2026-06-30", freq="M",
        store=engine.store)["manifest"]
    assert over["preset_record"]["kind"] == "override"
    assert over["preset_record"]["sha256"] == hashlib.sha256(
        override_file.read_bytes()).hexdigest()


def test_persist_no_rank_preset_empty_member_scores(engine, tmp_path, monkeypatch):
    """A filter-only preset with NO rank block is a valid run: membership is
    all filter passers, member_scores.csv is legitimately EMPTY."""
    from qf_screen.screen_run import persist_screen_run

    user_dir = tmp_path / "presets"
    _write_user_preset(user_dir, "contract_norank")
    monkeypatch.setenv("QF_SCREEN_PRESETS_DIR", str(user_dir))
    out = tmp_path / "norank"
    manifest = persist_screen_run(
        "contract_norank", out, start="2026-01-01", end="2026-06-30",
        freq="M", store=engine.store)["manifest"]
    scores = pd.read_csv(out / "member_scores.csv")
    assert scores.empty or "score" not in scores.columns
    assert not manifest["effective_spec"]["rank"]
    wide = pd.read_csv(out / "universe_wide.csv", index_col=0).astype(bool)
    assert wide.to_numpy().sum() > 0        # passers still selected


def test_persist_capped_top_n_and_user_symbols(engine, tmp_path, monkeypatch):
    from qf_screen.screen_run import persist_screen_run

    user_dir = tmp_path / "presets"
    user_dir.mkdir(parents=True, exist_ok=True)
    (user_dir / "contract_capped.yaml").write_text(
        "name: contract_capped\n"
        "universe:\n"
        "  boards: [all]\n"
        "  symbols: [SH600001, SZ000002, SH600003, BJ430004]\n"
        "filters:\n"
        "  - {name: value, expr: \"pe_ttm > 0\"}\n"
        "rank:\n"
        "  - {expr: \"pct_rank(pe_ttm)\", weight: 1.0}\n"
        "top_n: 2\n", encoding="utf-8")
    monkeypatch.setenv("QF_SCREEN_PRESETS_DIR", str(user_dir))
    out = tmp_path / "capped"
    persist_screen_run("contract_capped", out, start="2026-01-01",
                       end="2026-06-30", freq="M", apply_top_n=True,
                       store=engine.store)
    wide = pd.read_csv(out / "universe_wide.csv", index_col=0).astype(bool)
    assert wide.to_numpy().sum() > 0
    assert (wide.sum(axis=1) <= 2).all()            # capped at top_n=2
    # a user symbol restriction cannot leak foreign names in
    assert set(wide.columns) <= {"SH600001", "SZ000002", "SH600003", "BJ430004"}
    # multi-rank member scores exist and are finite
    scores = pd.read_csv(out / "member_scores.csv")
    assert scores["score"].notna().any()


def test_persist_honors_pinned_record(engine, tmp_path, monkeypatch):
    """A record resolved at preflight flows through the screen export
    unchanged: with ``preset_record=`` given, the raw preset string is
    never re-resolved (a registry change mid-run cannot swap the screen)."""
    from qf_screen.screen_run import persist_screen_run

    user_dir = tmp_path / "presets"
    _write_user_preset(user_dir, "contract_pinned")
    monkeypatch.setenv("QF_SCREEN_PRESETS_DIR", str(user_dir))
    record = resolve_preset("contract_pinned")

    def _boom(name):        # any re-resolution mid-run fails the test
        raise AssertionError(f"preset {name!r} was re-resolved mid-run")

    import qf_screen.presets as presets_mod
    monkeypatch.setattr(presets_mod, "resolve_preset", _boom)
    manifest = persist_screen_run(
        "contract_pinned", tmp_path / "pinned", start="2026-03-01",
        end="2026-06-30", freq="M", store=engine.store,
        preset_record=record)["manifest"]
    assert manifest["preset_record"] == record
    # a drifted pinned record is rejected, not silently rebuilt
    drifted = dict(record, sha256="ff" * 32)
    with pytest.raises(Exception, match="no longer valid|changed since"):
        persist_screen_run(
            "contract_pinned", tmp_path / "drifted", start="2026-03-01",
            end="2026-06-30", freq="M", store=engine.store,
            preset_record=drifted)


def test_persist_rejects_rankless_capped_export(engine, tmp_path, monkeypatch):
    """The persisted screen (a research artifact) refuses capped export of
    a rankless preset with cap knobs — raw-order truncation is not a cap
    policy.  Uncapped all-passers export of the same preset stays legal,
    and the interactive engine (run/validate/compare) keeps its
    documented rankless top-N-passers semantics."""
    from qf_screen.screen_run import persist_screen_run

    user_dir = tmp_path / "presets"
    user_dir.mkdir(parents=True, exist_ok=True)
    (user_dir / "contract_capnorank.yaml").write_text(
        "name: contract_capnorank\nuniverse:\n  boards: [all]\nfilters:\n"
        "  - {name: v, expr: pe_ttm > 0}\ntop_n: 3\n", encoding="utf-8")
    monkeypatch.setenv("QF_SCREEN_PRESETS_DIR", str(user_dir))
    with pytest.raises(ValueError, match="no rank block"):
        persist_screen_run(
            "contract_capnorank", tmp_path / "rejected", start="2026-03-01",
            end="2026-06-30", freq="M", apply_top_n=True, store=engine.store)
    # all-passers export of the same rankless preset is a valid run
    persist_screen_run(
        "contract_capnorank", tmp_path / "passers", start="2026-03-01",
        end="2026-06-30", freq="M", apply_top_n=False,
        all_passers_mode="filter_only", store=engine.store)
    assert (tmp_path / "passers" / "manifest.json").is_file()


def test_strict_st_clone_noop_vs_changed(engine, tmp_path, monkeypatch):
    """universe_policy says whether a causal ST clone changed semantics or
    was a no-op: a preset already on the band detector without the
    name-snapshot exclusion clones to itself."""
    from qf_screen.screen_run import persist_screen_run

    user_dir = tmp_path / "presets"
    user_dir.mkdir(parents=True, exist_ok=True)
    (user_dir / "contract_band.yaml").write_text(
        USER_PRESET.format(name="contract_band", exclude_st=False).replace(
            "exclude_st: False", "exclude_st: False\n  st_band: True"),
        encoding="utf-8")
    monkeypatch.setenv("QF_SCREEN_PRESETS_DIR", str(user_dir))
    no_op = persist_screen_run(
        "contract_band", tmp_path / "noop", start="2026-03-01",
        end="2026-06-30", freq="M", store=engine.store,
        st_policy="strict_causal")["manifest"]
    assert no_op["universe_policy"]["clone_effect"] == "no_op"
    assert no_op["universe_policy"]["st_mode"] == "strict_causal_band_detector"

    _write_user_preset(user_dir, "contract_snapshot")
    changed = persist_screen_run(
        "contract_snapshot", tmp_path / "changed", start="2026-03-01",
        end="2026-06-30", freq="M", store=engine.store,
        st_policy="strict_causal")["manifest"]
    assert changed["universe_policy"]["clone_effect"] == "changed"
    plain = persist_screen_run(
        "contract_snapshot", tmp_path / "plain", start="2026-03-01",
        end="2026-06-30", freq="M",
        store=engine.store)["manifest"]
    assert plain["universe_policy"]["clone_effect"] == "not_requested"
    assert plain["universe_policy"]["st_mode"] == "retrospective_snapshot"
