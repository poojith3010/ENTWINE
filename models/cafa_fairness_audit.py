"""CAFA fairness & separability audit scaffold for ENTWINE Phase 3.

Implements:
1. Synthetic fairness & gate metrics (``compute_fairness_metrics``) for unit tests
   given explicit ground-truth labels and a caller-supplied ``rho`` value.
2. Real-data out-of-sample stratified telemetry evaluation (``audit_real_assets``)
   across assets, IST workhours vs off-hours, and training-derived load terciles,
   while marking the ``rho > 1`` separability gate and ``Fault A/Fault B``
   evaluation as ``status = 'blocked_missing_spec'`` per Section 11 #1 & #2
   until those unconfirmed definitions are supplied.
"""

from __future__ import annotations

import json
import logging
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Final

import numpy as np
import pandas as pd
import pytz
from dotenv import load_dotenv
from sqlalchemy import text
from sqlalchemy.engine import Engine

from models.cafa_detector import score_cafa
from models.registry import load_active_cafa_models
from models.twin_data_connector import get_asset_telemetry_df, get_database_engine
from twin.config import BASELINE_TRAIN_FRAC, MODEL_LOOKBACK_ROWS

LOGGER: Final[logging.Logger] = logging.getLogger("models.cafa_fairness_audit")
_IST: Final[Any] = pytz.timezone("Asia/Kolkata")
BLOCKED_AUDIT_DETAIL: Final[str] = (
    "Blocked per Section 11 #1 & #2: mathematical definition of separability metric "
    "rho > 1, Fault A/Fault B taxonomy, and labeled ground-truth benchmark dataset are "
    "not specified in the repository."
)


@dataclass(frozen=True)
class FairnessSummary:
    """Computed classification and group-recall disparity metrics."""

    precision: float
    recall: float
    f1: float
    support_pos: int
    n_samples: int
    group_recalls: dict[str, float]
    recall_disparity: float | None
    rho: float | None
    applicable: bool | None


def compute_fairness_metrics(
    y_true: Sequence[int] | np.ndarray,
    y_pred: Sequence[int] | np.ndarray,
    groups: Sequence[str] | np.ndarray | None = None,
    *,
    rho: float | None = None,
) -> FairnessSummary:
    """Compute precision/recall/F1, per-group recall, and ``rho > 1`` applicability."""
    yt = np.asarray(y_true, dtype=int)
    yp = np.asarray(y_pred, dtype=int)
    if yt.shape != yp.shape or yt.ndim != 1 or len(yt) == 0:
        raise ValueError("y_true and y_pred must be non-empty 1D arrays of equal length.")

    tp = int(np.sum((yt == 1) & (yp == 1)))
    fp = int(np.sum((yt == 0) & (yp == 1)))
    fn = int(np.sum((yt == 1) & (yp == 0)))
    precision = float(tp / (tp + fp)) if (tp + fp) > 0 else 0.0
    recall = float(tp / (tp + fn)) if (tp + fn) > 0 else 0.0
    f1 = (
        float(2.0 * precision * recall / (precision + recall))
        if (precision + recall) > 0
        else 0.0
    )

    group_recalls: dict[str, float] = {}
    recall_disparity: float | None = None
    if groups is not None:
        grp_arr = np.asarray(groups, dtype=object)
        if len(grp_arr) != len(yt):
            raise ValueError("groups must match length of y_true.")
        for label in sorted({str(g) for g in grp_arr}):
            mask = (grp_arr == label) & (yt == 1)
            pos_count = int(np.sum(mask))
            if pos_count > 0:
                group_recalls[label] = float(np.sum((grp_arr == label) & (yt == 1) & (yp == 1)) / pos_count)
        if len(group_recalls) >= 2:
            vals = list(group_recalls.values())
            recall_disparity = float(max(vals) - min(vals))

    applicable = bool(rho > 1.0) if rho is not None else None
    return FairnessSummary(
        precision=precision,
        recall=recall,
        f1=f1,
        support_pos=int(np.sum(yt == 1)),
        n_samples=int(len(yt)),
        group_recalls=group_recalls,
        recall_disparity=recall_disparity,
        rho=rho,
        applicable=applicable,
    )


def _stratify_holdout(
    scored_oos: pd.DataFrame,
    train_non_null_power: pd.Series,
) -> dict[str, pd.DataFrame]:
    """Split out-of-sample scored rows into IST workhour and load-tercile strata."""
    strata: dict[str, pd.DataFrame] = {"overall": scored_oos}
    if scored_oos.empty:
        return strata

    ist_idx = scored_oos.index.tz_convert(_IST)
    workhour_mask = (
        (ist_idx.weekday < 5) & (ist_idx.hour >= 8) & (ist_idx.hour < 18)
    )
    strata["workhours_ist"] = scored_oos.loc[workhour_mask]
    strata["off_hours_ist"] = scored_oos.loc[~workhour_mask]

    if len(train_non_null_power) >= 30:
        q33 = float(train_non_null_power.quantile(1.0 / 3.0))
        q67 = float(train_non_null_power.quantile(2.0 / 3.0))
        power = scored_oos["real_power_kw"]
        strata["load_tercile_low"] = scored_oos.loc[power <= q33]
        strata["load_tercile_mid"] = scored_oos.loc[(power > q33) & (power <= q67)]
        strata["load_tercile_high"] = scored_oos.loc[power > q67]

    return strata


def audit_real_assets(engine: Engine | None = None) -> list[dict[str, Any]]:
    """Run stratified out-of-sample CAFA metrics across all active asset models.

    Writes idempotently to ``cafa_audit_results`` (replaces prior audit batch
    for the evaluated assets) with explicit ``status = 'blocked_missing_spec'``
    since ``rho > 1`` and curated ``Fault A / Fault B`` definitions are pending.
    """
    owned_engine = engine is None
    active_engine = engine or get_database_engine()
    rows_written: list[dict[str, Any]] = []
    try:
        cafa_models = load_active_cafa_models(active_engine)
        if not cafa_models:
            LOGGER.warning("No active CAFA models found; nothing to audit.")
            return []

        records: list[dict[str, Any]] = []
        for ms_id, (_, asset_code, version, model) in sorted(cafa_models.items()):
            df = get_asset_telemetry_df(asset_code, engine=active_engine)
            split_idx = int(len(df) * BASELINE_TRAIN_FRAC)
            train_df = df.iloc[:split_idx]
            holdout_df = df.iloc[split_idx:]
            if holdout_df.empty:
                continue

            eval_df = pd.concat([train_df.iloc[-MODEL_LOOKBACK_ROWS:], holdout_df])
            scored = score_cafa(model, eval_df)
            oos = scored.loc[scored.index >= holdout_df.index[0]]
            train_power = pd.to_numeric(train_df["real_power_kw"], errors="coerce").dropna()

            for stratum_name, sub in _stratify_holdout(oos, train_power).items():
                n_samples = int(len(sub))
                if n_samples == 0:
                    metrics_json: dict[str, Any] = {
                        "model_version": version,
                        "oos_mae_kw": None,
                        "mean_residual_kw": None,
                        "flagged_count": 0,
                        "flag_rate": None,
                    }
                else:
                    flagged = int(sub["cafa_if_flag"].sum())
                    metrics_json = {
                        "model_version": version,
                        "oos_mae_kw": round(float(sub["abs_residual_kw"].mean()), 6),
                        "mean_residual_kw": round(float(sub["residual_kw"].mean()), 6),
                        "flagged_count": flagged,
                        "flag_rate": round(flagged / n_samples, 6),
                    }
                records.append(
                    {
                        "measurement_source_id": ms_id,
                        "asset_code": asset_code,
                        "stratum": stratum_name,
                        "rho": None,
                        "applicable": None,
                        "fault_metrics": metrics_json,
                        "recall_disparity": None,
                        "n_samples": n_samples,
                        "status": "blocked_missing_spec",
                        "detail": BLOCKED_AUDIT_DETAIL,
                    }
                )

        with active_engine.begin() as conn:
            conn.execute(text("DELETE FROM cafa_audit_results"))
            for rec in records:
                conn.execute(
                    text(
                        """
                        INSERT INTO cafa_audit_results (
                            measurement_source_id, asset_code, stratum,
                            rho, applicable, fault_metrics, recall_disparity,
                            n_samples, status, detail
                        ) VALUES (
                            :ms_id, :asset_code, :stratum,
                            :rho, :applicable, CAST(:fault_metrics AS jsonb),
                            :recall_disparity, :n_samples, :status, :detail
                        )
                        """
                    ),
                    {
                        "ms_id": rec["measurement_source_id"],
                        "asset_code": rec["asset_code"],
                        "stratum": rec["stratum"],
                        "rho": rec["rho"],
                        "applicable": rec["applicable"],
                        "fault_metrics": json.dumps(rec["fault_metrics"]),
                        "recall_disparity": rec["recall_disparity"],
                        "n_samples": rec["n_samples"],
                        "status": rec["status"],
                        "detail": rec["detail"],
                    },
                )
        rows_written = records
        LOGGER.info("Persisted %d stratified CAFA audit rows (status=blocked_missing_spec).", len(rows_written))
        return rows_written
    finally:
        if owned_engine:
            active_engine.dispose()


def main() -> int:
    """CLI entrypoint for running stratified CAFA real-data audit."""
    load_dotenv(".env")
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    )
    audit_real_assets()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
