"""Tests for cached per-asset CAFA + GrCF models, zero-fit scoring, and twin_jobs."""

from __future__ import annotations

import time
import uuid

import numpy as np
import pandas as pd
import pytest
from sqlalchemy import text

from models import cafa_detector, grcf_explainer
from models.cafa_detector import score_cafa
from models.grcf_explainer import explain_with_model, fit_grcf, load_grcf_model, save_grcf_model
from models.registry import list_registered_models, load_active_cafa_models, load_active_grcf_model
from models.twin_data_connector import get_asset_telemetry_df, get_database_engine
from registry.resolve import IN_SCOPE_ASSET_CODES
from twin.jobs import run_job_once


def test_model_registry_has_all_in_scope_cafa_and_grcf(tmp_path) -> None:
    engine = get_database_engine()
    try:
        rows = list_registered_models(engine, active_only=True)
        cafa_assets = {r["asset_code"] for r in rows if r["model_kind"] == "cafa"}
        grcf_assets = {r["asset_code"] for r in rows if r["model_kind"] == "grcf"}
        assert cafa_assets == set(IN_SCOPE_ASSET_CODES)
        # All continuous assets have GrCF; MAIN_VCB excludes apparent_power_kva cleanly
        for code in IN_SCOPE_ASSET_CODES:
            if code != "PH-01-DG1":
                assert code in grcf_assets

        vcb_entry = [
            r for r in rows if r["asset_code"] == "PH-01-MAIN-VCB" and r["model_kind"] == "grcf"
        ][0]
        assert "apparent_power_kva" not in vcb_entry["feature_list"]

        cafa_models = load_active_cafa_models(engine)
        assert len(cafa_models) == 9
    finally:
        engine.dispose()


def test_cached_cafa_scoring_uses_zero_training_calls_and_is_fast(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _forbid_fit(*args, **kwargs):
        raise AssertionError("fit_cafa must NEVER be called during scoring!")

    monkeypatch.setattr(cafa_detector, "fit_cafa", _forbid_fit)

    engine = get_database_engine()
    try:
        cafa_models = load_active_cafa_models(engine)
        ms_id, asset_code, _, model = next(
            (ms, ac, ver, m)
            for ms, (mid, ac, ver, m) in cafa_models.items()
            if ac == "PH-01-A"
        )
        df = get_asset_telemetry_df(asset_code, engine=engine).iloc[-700:]
        t0 = time.monotonic()
        scored = score_cafa(model, df)
        elapsed_s = time.monotonic() - t0
        assert not scored.empty
        assert elapsed_s < 1.0, f"Single-window cached scoring took {elapsed_s:.3f}s"
    finally:
        engine.dispose()


def test_grcf_fit_predict_roundtrip_and_cached_explain(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    idx = pd.date_range("2025-01-01", periods=80, freq="15min", tz="UTC")
    rng = np.random.default_rng(7)
    df = pd.DataFrame(
        {
            "real_power_kw": 20.0 + rng.normal(0, 0.5, size=len(idx)),
            "apparent_power_kva": 21.0 + rng.normal(0, 0.5, size=len(idx)),
            "current_avg_a": 30.0 + rng.normal(0, 1.0, size=len(idx)),
            "frequency_hz": 50.0 + rng.normal(0, 0.02, size=len(idx)),
            "power_factor_pct": 95.0 + rng.normal(0, 0.3, size=len(idx)),
            "voltage_ll_avg_v": 415.0 + rng.normal(0, 1.5, size=len(idx)),
        },
        index=idx,
    )
    model = fit_grcf(df.iloc[:60], feature_columns=list(grcf_explainer.FEATURE_COLUMNS))
    art = tmp_path / "grcf.pkl"
    save_grcf_model(model, art)
    loaded = load_grcf_model(art)

    def _forbid_grcf_fit(*args, **kwargs):
        raise AssertionError("fit_grcf must NEVER be called during explain_with_model!")

    monkeypatch.setattr(grcf_explainer, "fit_grcf", _forbid_grcf_fit)
    cf = explain_with_model(loaded, df.iloc[60:76])
    assert cf.shape == (16, len(grcf_explainer.FEATURE_COLUMNS))
    assert np.all(np.isfinite(cf))
