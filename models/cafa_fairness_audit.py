"""CAFA fairness audit, separability ratio, and internal injected-fault benchmark.

Implements:
1. ``compute_separability_ratio`` matching ``cafa-kct-powerhouse.ipynb`` Cell 01
   (L284-289) & Cell 02 (L310-315): ``std(r_anomaly) / std(r_normal)``.
2. ``compute_fairness_metrics`` (TPR/FPR/F1, group recall disparity, and Pearson
   chi-squared flag-rate test per ``cafa-kct-powerhouse.ipynb`` Cell 01 L403-439).
3. ``run_injected_fault_benchmark`` over the chronologically last 20% holdout of
   in-scope sources in memory (never mutating DB tables), skipping ``PH-01-DG1``
   due to sparse intermittent operation.
4. Stratified real-data out-of-sample summary (status ``stratified_summary_only``)
   without deriving synthetic rules on unlabelled Powerhouse 1 data.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Final

import numpy as np
import pandas as pd
import pytz
from dotenv import load_dotenv
from scipy.stats import chi2_contingency
from sqlalchemy import text
from sqlalchemy.engine import Engine

from models.cafa_detector import CafaModel, score_cafa
from models.registry import load_active_cafa_models
from models.twin_data_connector import get_asset_telemetry_df, get_database_engine
from twin.config import (
    BASELINE_TRAIN_FRAC,
    BENCHMARK_FAULT_MAGNITUDES,
    BENCHMARK_SEED,
    MODEL_LOOKBACK_ROWS,
)

LOGGER: Final[logging.Logger] = logging.getLogger("models.cafa_fairness_audit")
_IST: Final[Any] = pytz.timezone("Asia/Kolkata")

BENCHMARK_DISCLAIMER: Final[str] = (
    "Internal injected-fault validation on KCT Powerhouse 1 data. "
    "Not comparable to the POC's F1 = 0.9524. Injected faults are easier "
    "than real faults; results are likely optimistic and depend on chosen magnitudes."
)
STRATIFIED_REAL_DETAIL: Final[str] = (
    "Stratified out-of-sample CAFA summary on unlabelled KCT Powerhouse 1 data; "
    "real telemetry has no ground-truth labels so separability_ratio is evaluated only "
    "in injected_fault_benchmark."
)
DG1_SKIP_DETAIL: Final[str] = (
    "PH-01-DG1 skipped from injected_fault_benchmark due to sparse intermittent operation "
    "(~2.6% non-null intervals with long multi-week gaps)."
)


@dataclass(frozen=True)
class FairnessSummary:
    """Classification, group disparity, chi-square, and separability metrics."""

    precision: float
    recall: float
    f1: float
    fpr: float
    support_pos: int
    n_samples: int
    group_recalls: dict[str, float]
    group_fprs: dict[str, float]
    recall_disparity: float | None
    chi2: float | None
    chi2_p_value: float | None
    separability_ratio: float | None
    applicable: bool | None


def compute_separability_ratio(
    residuals: Sequence[float] | np.ndarray,
    anomaly_mask: Sequence[bool] | Sequence[int] | np.ndarray,
) -> float | None:
    """Compute residual separability ``anomaly sigma / normal sigma``.

    Formula from ``cafa-kct-powerhouse.ipynb`` Cell 01 (L284-289) and Cell 02
    (L310-315): ``r_a.std() / r_n.std()`` over ground-truth ``anomaly == 1`` vs
    ``anomaly == 0`` residuals (sample std ``ddof=1`` matching ``pandas.Series.std``).
    Returns ``None`` if fewer than 2 samples exist in either class or normal
    residual std is zero.
    """
    res = np.asarray(residuals, dtype=float)
    mask = np.asarray(anomaly_mask, dtype=bool)
    if res.shape != mask.shape or res.ndim != 1:
        raise ValueError("residuals and anomaly_mask must have identical 1D shapes.")

    finite = np.isfinite(res)
    r_anom = res[mask & finite]
    r_norm = res[(~mask) & finite]
    if len(r_anom) < 2 or len(r_norm) < 2:
        return None
    norm_std = float(np.std(r_norm, ddof=1))
    if norm_std <= 1e-12:
        return None
    return float(np.std(r_anom, ddof=1) / norm_std)


def compute_fairness_metrics(
    y_true: Sequence[int] | np.ndarray,
    y_pred: Sequence[int] | np.ndarray,
    groups: Sequence[str] | np.ndarray | None = None,
    *,
    residuals: Sequence[float] | np.ndarray | None = None,
    separability_ratio: float | None = None,
) -> FairnessSummary:
    """Compute detection F1/FPR, per-group recall/FPR, chi-square, and separability gate."""
    yt = np.asarray(y_true, dtype=int)
    yp = np.asarray(y_pred, dtype=int)
    if yt.shape != yp.shape or yt.ndim != 1 or len(yt) == 0:
        raise ValueError("y_true and y_pred must be non-empty 1D arrays of equal length.")

    tp = int(np.sum((yt == 1) & (yp == 1)))
    fp = int(np.sum((yt == 0) & (yp == 1)))
    fn = int(np.sum((yt == 1) & (yp == 0)))
    tn = int(np.sum((yt == 0) & (yp == 0)))
    precision = float(tp / (tp + fp)) if (tp + fp) > 0 else 0.0
    recall = float(tp / (tp + fn)) if (tp + fn) > 0 else 0.0
    f1 = (
        float(2.0 * precision * recall / (precision + recall))
        if (precision + recall) > 0
        else 0.0
    )
    fpr = float(fp / (fp + tn)) if (fp + tn) > 0 else 0.0

    group_recalls: dict[str, float] = {}
    group_fprs: dict[str, float] = {}
    recall_disparity: float | None = None
    chi2_val: float | None = None
    chi2_p: float | None = None

    if groups is not None:
        grp_arr = np.asarray(groups, dtype=object)
        if len(grp_arr) != len(yt):
            raise ValueError("groups must match length of y_true.")
        contingency_rows: list[list[int]] = []
        for label in sorted({str(g) for g in grp_arr}):
            gmask = grp_arr == label
            pos = (yt == 1) & gmask
            neg = (yt == 0) & gmask
            if int(np.sum(pos)) > 0:
                group_recalls[label] = float(np.sum(pos & (yp == 1)) / np.sum(pos))
            if int(np.sum(neg)) > 0:
                group_fprs[label] = float(np.sum(neg & (yp == 1)) / np.sum(neg))
            n_flagged = int(np.sum(gmask & (yp == 1)))
            n_total = int(np.sum(gmask))
            contingency_rows.append([n_flagged, n_total - n_flagged])

        if len(group_recalls) >= 2:
            vals = list(group_recalls.values())
            recall_disparity = float(max(vals) - min(vals))
        if len(contingency_rows) >= 2:
            table = np.asarray(contingency_rows, dtype=int)
            if np.all(table.sum(axis=1) > 0) and np.all(table.sum(axis=0) > 0):
                chi2_stat, p_val, _, _ = chi2_contingency(table)
                chi2_val = float(chi2_stat)
                chi2_p = float(p_val)

    resolved_sep = (
        compute_separability_ratio(residuals, yt == 1)
        if separability_ratio is None and residuals is not None
        else separability_ratio
    )
    applicable = bool(resolved_sep > 1.0) if resolved_sep is not None else None
    return FairnessSummary(
        precision=precision,
        recall=recall,
        f1=f1,
        fpr=fpr,
        support_pos=int(np.sum(yt == 1)),
        n_samples=int(len(yt)),
        group_recalls=group_recalls,
        group_fprs=group_fprs,
        recall_disparity=recall_disparity,
        chi2=chi2_val,
        chi2_p_value=chi2_p,
        separability_ratio=resolved_sep,
        applicable=applicable,
    )


def inject_faults_into_holdout(
    holdout_df: pd.DataFrame,
    *,
    fault_type: str,
    magnitude: float,
    seed: int = BENCHMARK_SEED,
    n_blocks: int = 5,
    block_len: int = 8,
) -> tuple[pd.DataFrame, np.ndarray]:
    """Return an in-memory mutated copy of ``holdout_df`` and disjoint bool mask.

    Never modifies ``holdout_df`` in place and never embeds the mask into
    dataframe columns. Non-injected intervals stay bit-for-bit identical.
    """
    mutated = holdout_df.copy(deep=True)
    valid_pos = np.flatnonzero(mutated["real_power_kw"].notna().to_numpy(dtype=bool))
    mask = np.zeros(len(mutated), dtype=bool)
    if len(valid_pos) < n_blocks * block_len:
        block_len = max(2, min(block_len, max(2, len(valid_pos) // 6)))
        n_blocks = max(1, min(n_blocks, len(valid_pos) // (2 * block_len)))
    if n_blocks == 0 or len(valid_pos) < block_len:
        return mutated, mask

    rng = np.random.default_rng(seed)
    usable_max = len(valid_pos) - block_len
    if usable_max <= 0:
        return mutated, mask
    step = max(block_len + 2, usable_max // max(1, n_blocks))
    chosen_starts: list[int] = []
    pos = min(16, usable_max // 2)
    for _ in range(n_blocks):
        if pos > usable_max:
            break
        chosen_starts.append(pos)
        pos += step

    for start_v in chosen_starts:
        idxs = valid_pos[start_v : start_v + block_len]
        mask[idxs] = True

    if not np.any(mask):
        return mutated, mask

    col_idx = {c: mutated.columns.get_loc(c) for c in mutated.columns}
    if fault_type == "power_zscore":
        for c in (
            "real_power_kw",
            "real_power_a_kw",
            "real_power_b_kw",
            "real_power_c_kw",
            "current_avg_a",
            "current_a_a",
            "current_b_a",
            "current_c_a",
            "apparent_power_kva",
        ):
            if c in col_idx:
                vals = mutated.iloc[mask, col_idx[c]].to_numpy(dtype=float)
                mutated.iloc[mask, col_idx[c]] = vals * float(magnitude)
    elif fault_type == "freq_deviation":
        if "frequency_hz" in col_idx:
            signs = rng.choice([-1.0, 1.0], size=int(np.sum(mask)))
            vals = mutated.iloc[mask, col_idx["frequency_hz"]].to_numpy(dtype=float)
            mutated.iloc[mask, col_idx["frequency_hz"]] = vals + signs * float(magnitude)
    elif fault_type == "poor_pf":
        factor = float(magnitude)
        if not (0.0 < factor <= 1.0):
            raise ValueError(f"poor_pf magnitude factor must be in (0, 1], got {factor}")
        if "power_factor_pct" in col_idx:
            pf_vals = mutated.iloc[mask, col_idx["power_factor_pct"]].to_numpy(dtype=float)
            new_pf = np.where(
                np.abs(pf_vals) > 1e-6,
                np.sign(pf_vals) * np.clip(np.abs(pf_vals) * factor, 5.0, 99.0),
                50.0 * factor,
            )
            mutated.iloc[mask, col_idx["power_factor_pct"]] = new_pf
        inv = 1.0 / factor
        for c in ("current_avg_a", "current_a_a", "current_b_a", "current_c_a", "apparent_power_kva"):
            if c in col_idx:
                vals = mutated.iloc[mask, col_idx[c]].to_numpy(dtype=float)
                mutated.iloc[mask, col_idx[c]] = vals * inv
    else:
        raise ValueError(f"Unknown fault_type: {fault_type}")

    return mutated, mask


def evaluate_injected_fault_slice(
    model: CafaModel,
    train_tail_df: pd.DataFrame,
    holdout_df: pd.DataFrame,
    *,
    asset_code: str,
    fault_magnitudes: dict[str, tuple[float, ...]] | None = None,
    seed: int = BENCHMARK_SEED,
    n_blocks: int = 5,
    block_len: int = 8,
) -> list[dict[str, Any]]:
    """Run in-memory injected-fault evaluation using a cached ``CafaModel``."""
    mags = fault_magnitudes or BENCHMARK_FAULT_MAGNITUDES
    rows_out: list[dict[str, Any]] = []
    baseline_non_null = set(holdout_df.index[holdout_df["real_power_kw"].notna()])
    holdout_start = holdout_df.index[0]

    for fault_idx, (fault_type, levels) in enumerate(mags.items()):
        for mag_idx, mag in enumerate(levels):
            inj_df, mask = inject_faults_into_holdout(
                holdout_df,
                fault_type=fault_type,
                magnitude=float(mag),
                seed=seed + fault_idx * 100 + mag_idx,
                n_blocks=n_blocks,
                block_len=block_len,
            )
            mask_series = pd.Series(mask, index=inj_df.index)
            context_df = pd.concat([train_tail_df, inj_df])
            scored = score_cafa(model, context_df)
            oos = scored.loc[scored.index >= holdout_start]
            if oos.empty:
                continue

            yt = mask_series.reindex(oos.index, fill_value=False).to_numpy(dtype=int)
            yp = oos["cafa_if_flag"].to_numpy(dtype=int)
            residuals = oos["residual_kw"].to_numpy(dtype=float)
            summary = compute_fairness_metrics(yt, yp, residuals=residuals)

            rows_out.append(
                {
                    "asset_code": asset_code,
                    "fault_type": fault_type,
                    "magnitude": float(mag),
                    "stratum": f"{fault_type}:{mag}",
                    "n_samples": summary.n_samples,
                    "n_injected_scored": summary.support_pos,
                    "n_untouched_non_null": len(baseline_non_null) - summary.support_pos,
                    "precision": round(summary.precision, 4),
                    "recall": round(summary.recall, 4),
                    "f1": round(summary.f1, 4),
                    "fpr": round(summary.fpr, 4),
                    "separability_ratio": (
                        round(summary.separability_ratio, 4)
                        if summary.separability_ratio is not None
                        else None
                    ),
                    "applicable": summary.applicable,
                }
            )

    n_levels = min((len(v) for v in mags.values()), default=0)
    for tier_idx in range(n_levels):
        tier_rows = [
            r for r in rows_out
            if mags[r["fault_type"]][tier_idx] == r["magnitude"]
        ]
        if len(tier_rows) >= 2:
            recs = [r["recall"] for r in tier_rows]
            disp = round(max(recs) - min(recs), 4)
            for r in tier_rows:
                r["recall_disparity"] = disp
    return rows_out


def _stratify_holdout(
    scored_oos: pd.DataFrame,
    train_non_null_power: pd.Series,
) -> dict[str, pd.DataFrame]:
    """Split out-of-sample scored rows into IST workhour and load-tercile strata."""
    strata: dict[str, pd.DataFrame] = {"overall": scored_oos}
    if scored_oos.empty:
        return strata

    ist_idx = scored_oos.index.tz_convert(_IST)
    workhour_mask = (ist_idx.weekday < 5) & (ist_idx.hour >= 8) & (ist_idx.hour < 18)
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
    """Run stratified OOS summaries + in-memory injected-fault benchmark across assets."""
    owned_engine = engine is None
    active_engine = engine or get_database_engine()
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

            train_tail = train_df.iloc[-MODEL_LOOKBACK_ROWS:]
            eval_df = pd.concat([train_tail, holdout_df])
            scored = score_cafa(model, eval_df)
            oos = scored.loc[scored.index >= holdout_df.index[0]]
            train_power = pd.to_numeric(train_df["real_power_kw"], errors="coerce").dropna()

            # 1. Stratified real-data summaries (unlabelled)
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
                        "status": "stratified_summary_only",
                        "detail": STRATIFIED_REAL_DETAIL,
                    }
                )

            # 2. Injected-fault benchmark (skip PH-01-DG1 explicitly)
            if asset_code == "PH-01-DG1":
                records.append(
                    {
                        "measurement_source_id": ms_id,
                        "asset_code": asset_code,
                        "stratum": "injected_fault_benchmark:skipped",
                        "rho": None,
                        "applicable": None,
                        "fault_metrics": {"skipped": True, "reason": "intermittent_operation"},
                        "recall_disparity": None,
                        "n_samples": int(len(oos)),
                        "status": "skipped_intermittent",
                        "detail": f"{DG1_SKIP_DETAIL} {BENCHMARK_DISCLAIMER}",
                    }
                )
                continue

            bench_rows = evaluate_injected_fault_slice(
                model,
                train_tail,
                holdout_df,
                asset_code=asset_code,
            )
            for b in bench_rows:
                records.append(
                    {
                        "measurement_source_id": ms_id,
                        "asset_code": asset_code,
                        "stratum": b["stratum"],
                        "rho": b["separability_ratio"],
                        "applicable": b["applicable"],
                        "fault_metrics": {
                            "fault_type": b["fault_type"],
                            "magnitude": b["magnitude"],
                            "precision": b["precision"],
                            "recall": b["recall"],
                            "f1": b["f1"],
                            "fpr": b["fpr"],
                            "n_injected": b["n_injected_scored"],
                            "n_untouched": b["n_untouched_non_null"],
                        },
                        "recall_disparity": b.get("recall_disparity"),
                        "n_samples": b["n_samples"],
                        "status": "injected_fault_benchmark",
                        "detail": BENCHMARK_DISCLAIMER,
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
        LOGGER.info("Persisted %d CAFA audit & benchmark rows.", len(records))
        return records
    finally:
        if owned_engine:
            active_engine.dispose()


def main() -> int:
    """CLI entrypoint for CAFA stratified audit and injected-fault benchmark."""
    load_dotenv(".env")
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    )
    audit_real_assets()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
