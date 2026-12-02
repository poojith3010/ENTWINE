"""Offline trainer for per-asset CAFA and GrCF digital twin models.

Trains strictly on the chronologically earliest 80% split of each in-scope
curated source in ``interval_telemetry``, evaluates CAFA holdout MAE on the
remaining 20% out-of-sample tail without leakage, persists artifacts under
``artifacts/models/<asset_code>/<version>/``, and registers them in
``model_registry``.
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from typing import Any, Final

import numpy as np
import pandas as pd
from dotenv import load_dotenv
from sqlalchemy import text
from sqlalchemy.engine import Engine

from models.cafa_detector import (
    CONTAMINATION,
    ELECTRICAL_FEATURES,
    LAGS,
    ROLLING_WINDOWS,
    SEED as CAFA_SEED,
    TEMPORAL_FEATURES,
    fit_cafa,
    save_cafa_model,
    score_cafa,
)
from models.grcf_explainer import (
    CF_ITER,
    CF_LR,
    DIFF_STEPS,
    EPOCHS_DIFF,
    FEATURE_COLUMNS as GRCF_DEFAULT_FEATURES,
    MAX_TRAIN_SEQS,
    SEED as GRCF_SEED,
    SEQ_LEN,
    fit_grcf,
    save_grcf_model,
)
from models.registry import (
    ARTIFACTS_ROOT,
    current_git_commit,
    register_model_record,
    relative_artifact_path,
    sha256_file,
)
from models.twin_data_connector import get_asset_telemetry_df, get_database_engine
from registry.resolve import IN_SCOPE_SOURCES
from twin.config import BASELINE_TRAIN_FRAC, MODEL_LOOKBACK_ROWS

LOGGER: Final[logging.Logger] = logging.getLogger("models.train_all")
CAFA_VERSION: Final[str] = os.getenv("TWIN_CAFA_VERSION", "cafa-v1")
GRCF_VERSION: Final[str] = os.getenv("TWIN_GRCF_VERSION", "grcf-v1")


def _select_cafa_features(train_df: pd.DataFrame) -> list[str]:
    """Select CAFA context features available in ``train_df`` without fabrication."""
    available_elec: list[str] = []
    for col in ELECTRICAL_FEATURES:
        if col == "phase_imbalance":
            phase_cols = ("real_power_a_kw", "real_power_b_kw", "real_power_c_kw")
            if all(
                c in train_df.columns and int(train_df[c].notna().sum()) > 0
                for c in phase_cols
            ):
                available_elec.append(col)
        elif col in train_df.columns and int(train_df[col].notna().sum()) > 0:
            available_elec.append(col)

    lag_cols = [f"power_lag_{lag}" for lag in LAGS]
    return [*TEMPORAL_FEATURES, *available_elec, *lag_cols, *ROLLING_WINDOWS.keys()]


def _select_grcf_features(train_df: pd.DataFrame) -> tuple[list[str], list[str]]:
    """Select GrCF features present in ``train_df``, returning ``(kept, dropped)``."""
    derived = {"is_gap", "is_holiday", "is_weekend", "is_workhour"}
    kept: list[str] = []
    dropped: list[str] = []
    for col in GRCF_DEFAULT_FEATURES:
        if col in derived:
            kept.append(col)
        elif col in train_df.columns and int(train_df[col].notna().sum()) > 0:
            kept.append(col)
        else:
            dropped.append(col)
    return kept, dropped


def _lookup_source_ids(engine: Engine) -> dict[str, int]:
    """Return mapping of ``source_name -> measurement_source_id``."""
    with engine.connect() as conn:
        rows = conn.execute(
            text("SELECT source_name, measurement_source_id FROM measurement_sources")
        ).all()
    return {str(name): int(ms_id) for name, ms_id in rows}


def train_asset(
    engine: Engine,
    source_name: str,
    asset_code: str,
    ms_id: int,
    *,
    cafa_version: str = CAFA_VERSION,
    grcf_version: str = GRCF_VERSION,
    train_frac: float = BASELINE_TRAIN_FRAC,
    git_commit: str | None = None,
) -> dict[str, Any]:
    """Train and register CAFA and GrCF models for a single in-scope asset."""
    df = get_asset_telemetry_df(asset_code, engine=engine)
    if df.empty:
        raise ValueError(f"No telemetry loaded for {asset_code} ({source_name}).")

    split_idx = int(len(df) * train_frac)
    if split_idx < 100 or split_idx >= len(df):
        raise ValueError(
            f"Insufficient split rows for {asset_code}: total={len(df)}, split={split_idx}."
        )

    train_df = df.iloc[:split_idx].copy()
    holdout_df = df.iloc[split_idx:].copy()
    train_start = pd.Timestamp(train_df.index[0]).to_pydatetime()
    train_end = pd.Timestamp(train_df.index[-1]).to_pydatetime()

    non_null_train = int(train_df["real_power_kw"].notna().sum())
    non_null_holdout = int(holdout_df["real_power_kw"].notna().sum())
    caveats: list[str] = []
    if non_null_train < 0.20 * len(train_df):
        caveats.append(
            f"sparse_intermittent_operation: {non_null_train}/{len(train_df)} train rows non-null"
        )

    # 1. CAFA
    cafa_features = _select_cafa_features(train_df)
    cafa_model = fit_cafa(
        train_df,
        feature_columns=cafa_features,
        train_frac=0.8,
        fit_detector_on_full=False,
        version=cafa_version,
    )

    # Out-of-sample holdout scoring using strictly causal tail lookback for lags
    lookback = train_df.iloc[-MODEL_LOOKBACK_ROWS:]
    eval_context = pd.concat([lookback, holdout_df])
    eval_scored = score_cafa(cafa_model, eval_context)
    oos_scored = eval_scored[eval_scored.index >= holdout_df.index[0]]
    oos_mae = (
        float(oos_scored["abs_residual_kw"].mean())
        if not oos_scored.empty
        else float("nan")
    )
    oos_flagged = int(oos_scored["cafa_if_flag"].sum()) if not oos_scored.empty else 0

    cafa_path = ARTIFACTS_ROOT / asset_code / cafa_version / "cafa.pkl"
    save_cafa_model(cafa_model, cafa_path)
    cafa_sha = sha256_file(cafa_path)

    cafa_metrics: dict[str, Any] = {
        "train_rows_total": len(train_df),
        "train_non_null_rows": non_null_train,
        "train_engineered_rows": cafa_model.train_rows,
        "internal_val_mae_kw": round(float(cafa_model.holdout_mae_kw), 6),
        "oos_rows_scored": int(len(oos_scored)),
        "oos_non_null_rows": non_null_holdout,
        "oos_mae_kw": None if not np.isfinite(oos_mae) else round(oos_mae, 6),
        "oos_flagged": oos_flagged,
        "oos_flag_rate": (
            round(oos_flagged / len(oos_scored), 6) if len(oos_scored) > 0 else None
        ),
        "caveats": caveats,
    }
    cafa_id = register_model_record(
        engine,
        measurement_source_id=ms_id,
        model_kind="cafa",
        version=cafa_version,
        train_start=train_start,
        train_end=train_end,
        feature_list=cafa_model.feature_columns,
        hyperparams={
            "train_frac": train_frac,
            "contamination": CONTAMINATION,
            "seed": CAFA_SEED,
            "n_estimators_xgb": 700,
            "n_estimators_if": 200,
        },
        metrics=cafa_metrics,
        artifact_path=relative_artifact_path(cafa_path),
        artifact_sha256=cafa_sha,
        git_commit=git_commit,
    )

    # 2. GrCF (train normal-manifold denoiser using strictly non-flagged train rows)
    train_scored = score_cafa(cafa_model, train_df)
    flagged_times = set(train_scored.index[train_scored["cafa_if_flag"] == 1])
    grcf_features, dropped_grcf = _select_grcf_features(train_df)
    if dropped_grcf:
        caveats.append(f"excluded_all_null_features: {dropped_grcf}")

    normal_mask = (
        ~train_df.loc[:, [c for c in grcf_features if c in train_df.columns]]
        .isna()
        .any(axis=1)
        .to_numpy(dtype=bool)
    ) & (~train_df.index.isin(flagged_times))

    try:
        grcf_model = fit_grcf(
            train_df,
            normal_mask=normal_mask,
            feature_columns=grcf_features,
            fill_missing_columns=False,
            version=grcf_version,
        )
    except ValueError as exc:
        LOGGER.warning(
            "%s | GrCF skipped (%s). Keeping CAFA id=%d active.",
            asset_code,
            exc,
            cafa_id,
        )
        return {
            "asset_code": asset_code,
            "cafa_model_id": cafa_id,
            "grcf_model_id": None,
            "oos_mae_kw": cafa_metrics["oos_mae_kw"],
            "oos_flagged": oos_flagged,
            "grcf_sequences": 0,
            "dropped_grcf_features": dropped_grcf,
            "grcf_skip_reason": str(exc),
        }
    grcf_path = ARTIFACTS_ROOT / asset_code / grcf_version / "grcf.pkl"
    save_grcf_model(grcf_model, grcf_path)
    grcf_sha = sha256_file(grcf_path)

    grcf_metrics: dict[str, Any] = {
        "train_sequences": grcf_model.train_sequences,
        "seq_len": SEQ_LEN,
        "dropped_features": dropped_grcf,
        "causal_edges": int(grcf_model.causal_matrix.sum()),
        "caveats": caveats,
    }
    grcf_id = register_model_record(
        engine,
        measurement_source_id=ms_id,
        model_kind="grcf",
        version=grcf_version,
        train_start=train_start,
        train_end=train_end,
        feature_list=grcf_model.feature_columns,
        hyperparams={
            "train_frac": train_frac,
            "seq_len": SEQ_LEN,
            "diff_steps": DIFF_STEPS,
            "epochs_diff": EPOCHS_DIFF,
            "max_train_seqs": MAX_TRAIN_SEQS,
            "cf_iter": CF_ITER,
            "cf_lr": CF_LR,
            "seed": GRCF_SEED,
        },
        metrics=grcf_metrics,
        artifact_path=relative_artifact_path(grcf_path),
        artifact_sha256=grcf_sha,
        git_commit=git_commit,
    )

    LOGGER.info(
        "%s | CAFA id=%d oos_mae=%.3f kW oos_flags=%d/%d | GrCF id=%d seqs=%d dropped=%s",
        asset_code,
        cafa_id,
        oos_mae if np.isfinite(oos_mae) else float("nan"),
        oos_flagged,
        len(oos_scored),
        grcf_id,
        grcf_model.train_sequences,
        dropped_grcf,
    )
    return {
        "asset_code": asset_code,
        "cafa_model_id": cafa_id,
        "grcf_model_id": grcf_id,
        "oos_mae_kw": cafa_metrics["oos_mae_kw"],
        "oos_flagged": oos_flagged,
        "grcf_sequences": grcf_model.train_sequences,
        "dropped_grcf_features": dropped_grcf,
    }


def train_all_assets(
    *,
    cafa_version: str = CAFA_VERSION,
    grcf_version: str = GRCF_VERSION,
    assets: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Train and register CAFA and GrCF models for all 9 (or filtered) sources."""
    load_dotenv(".env")
    engine = get_database_engine()
    try:
        source_ids = _lookup_source_ids(engine)
        git_commit = current_git_commit()
        results: list[dict[str, Any]] = []
        for source_name, asset_code, _ in IN_SCOPE_SOURCES:
            if assets and asset_code not in assets:
                continue
            ms_id = source_ids.get(source_name)
            if ms_id is None:
                raise KeyError(f"measurement_sources missing {source_name}")
            results.append(
                train_asset(
                    engine,
                    source_name,
                    asset_code,
                    ms_id,
                    cafa_version=cafa_version,
                    grcf_version=grcf_version,
                    git_commit=git_commit,
                )
            )
        return results
    finally:
        engine.dispose()


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for training all in-scope CAFA + GrCF asset models."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    )
    parser = argparse.ArgumentParser(description="Train cached per-asset CAFA & GrCF models.")
    parser.add_argument("--cafa-version", default=CAFA_VERSION)
    parser.add_argument("--grcf-version", default=GRCF_VERSION)
    parser.add_argument(
        "--asset",
        action="append",
        dest="assets",
        help="Optional asset code filter (repeatable).",
    )
    args = parser.parse_args(argv)
    train_all_assets(
        cafa_version=args.cafa_version,
        grcf_version=args.grcf_version,
        assets=args.assets,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
