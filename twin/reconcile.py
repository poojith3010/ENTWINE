"""Phase 1 telemetry and feeder reconciliation report generator.

Reports without forcing closure:
  (a) Daily kWh from ``interval_telemetry`` (counter delta & power integration)
      versus ``daily_energy_reports`` per source and day.
  (b) Sum of downstream load blocks versus ``POWERHOUSE_1.MAIN_VCB`` real power.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
from sqlalchemy import text
from sqlalchemy.engine import Engine

from models.twin_data_connector import get_database_engine

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
_DEFAULT_REPORT = _PROJECT_ROOT / "docs" / "twin" / "RECONCILIATION_PHASE1.md"

_BLOCK_SOURCES = (
    "POWERHOUSE_1.A_BLOCK",
    "POWERHOUSE_1.B_BLOCK",
    "POWERHOUSE_1.C_BLOCK",
    "POWERHOUSE_1.D_BLOCK",
    "POWERHOUSE_1.E_BLOCK",
    "POWERHOUSE_1.LIGHTING",
)


@dataclass(frozen=True)
class ReconciliationResult:
    """Structured reconciliation summary."""

    daily_summary: pd.DataFrame
    block_vs_vcb_summary: dict[str, float | int]
    report_path: Path | None = None


def run_reconciliation(
    engine: Engine | None = None,
    output_path: Path | None = _DEFAULT_REPORT,
) -> ReconciliationResult:
    """Run both reconciliation checks and optionally write a Markdown report."""
    owned_engine = engine is None
    active_engine = engine or get_database_engine()

    try:
        with active_engine.connect() as conn:
            # (a) Daily kWh from interval_telemetry vs daily_energy_reports
            #     We align interval_telemetry to IST calendar day (matching the
            #     DAILY ENERGY REPORT workbooks). Also compute next-day-first
            #     minus current-day-first counter difference where available.
            daily_df = pd.read_sql_query(
                text(
                    """
                    WITH daily_it AS (
                        SELECT
                            it.measurement_source_id,
                            it.source_name,
                            (it.ts AT TIME ZONE 'Asia/Kolkata')::date AS ist_date,
                            COUNT(*) AS intervals,
                            MIN(it.real_energy_kwh) AS min_kwh,
                            MAX(it.real_energy_kwh) AS max_kwh,
                            (MAX(it.real_energy_kwh) - MIN(it.real_energy_kwh)) AS span_kwh,
                            (SUM(it.real_power_kw) * 0.25) AS integrated_kwh
                        FROM interval_telemetry it
                        GROUP BY it.measurement_source_id, it.source_name,
                                 (it.ts AT TIME ZONE 'Asia/Kolkata')::date
                    ),
                    daily_it_next AS (
                        SELECT
                            *,
                            LEAD(min_kwh) OVER (
                                PARTITION BY measurement_source_id
                                ORDER BY ist_date
                            ) - min_kwh AS next_day_delta_kwh
                        FROM daily_it
                    )
                    SELECT
                        der.source_name,
                        der.report_date,
                        der.real_energy_kwh AS report_kwh,
                        d.intervals,
                        d.span_kwh AS interval_span_kwh,
                        d.next_day_delta_kwh AS counter_delta_kwh,
                        d.integrated_kwh AS power_integrated_kwh,
                        (der.real_energy_kwh - d.next_day_delta_kwh) AS diff_report_minus_counter_kwh,
                        (der.real_energy_kwh - d.integrated_kwh) AS diff_report_minus_integrated_kwh
                    FROM daily_energy_reports der
                    LEFT JOIN daily_it_next d
                      ON d.measurement_source_id = der.measurement_source_id
                     AND d.ist_date = der.report_date
                    ORDER BY der.source_name, der.report_date
                    """
                ),
                conn,
            )

            # (b) Sum of blocks vs MAIN_VCB
            vcb_df = pd.read_sql_query(
                text(
                    """
                    SELECT
                        ts,
                        MAX(CASE WHEN source_name = 'POWERHOUSE_1.MAIN_VCB' THEN real_power_kw END) AS main_vcb_kw,
                        SUM(CASE WHEN source_name = ANY(:blocks) THEN real_power_kw END) AS blocks_sum_kw,
                        COUNT(CASE WHEN source_name = ANY(:blocks) AND real_power_kw IS NOT NULL THEN 1 END) AS blocks_present,
                        MAX(CASE WHEN source_name = 'POWERHOUSE_1.B_BLOCK_UPS' THEN real_power_kw END) AS b_ups_kw
                    FROM interval_telemetry
                    WHERE source_name = 'POWERHOUSE_1.MAIN_VCB'
                       OR source_name = ANY(:blocks)
                       OR source_name = 'POWERHOUSE_1.B_BLOCK_UPS'
                    GROUP BY ts
                    HAVING MAX(CASE WHEN source_name = 'POWERHOUSE_1.MAIN_VCB' THEN real_power_kw END) IS NOT NULL
                    ORDER BY ts
                    """
                ),
                conn,
                params={"blocks": list(_BLOCK_SOURCES)},
            )
    finally:
        if owned_engine:
            active_engine.dispose()

    for col in (
        "report_kwh",
        "interval_span_kwh",
        "counter_delta_kwh",
        "power_integrated_kwh",
        "diff_report_minus_counter_kwh",
        "diff_report_minus_integrated_kwh",
    ):
        if col in daily_df.columns:
            daily_df[col] = pd.to_numeric(daily_df[col], errors="coerce")

    for col in ("main_vcb_kw", "blocks_sum_kw", "b_ups_kw"):
        if col in vcb_df.columns:
            vcb_df[col] = pd.to_numeric(vcb_df[col], errors="coerce")

    vcb_df["residual_excl_ups_kw"] = vcb_df["main_vcb_kw"] - vcb_df["blocks_sum_kw"]
    vcb_df["residual_incl_ups_kw"] = vcb_df["main_vcb_kw"] - (
        vcb_df["blocks_sum_kw"] + vcb_df["b_ups_kw"].fillna(0.0)
    )
    full_blocks = vcb_df[vcb_df["blocks_present"] == len(_BLOCK_SOURCES)]

    block_summary: dict[str, float | int] = {
        "timestamps_with_main_vcb": int(len(vcb_df)),
        "timestamps_all_6_blocks_present": int(len(full_blocks)),
        "mean_main_vcb_kw": float(full_blocks["main_vcb_kw"].mean()) if not full_blocks.empty else 0.0,
        "mean_blocks_sum_kw": float(full_blocks["blocks_sum_kw"].mean()) if not full_blocks.empty else 0.0,
        "mean_residual_excl_ups_kw": float(full_blocks["residual_excl_ups_kw"].mean()) if not full_blocks.empty else 0.0,
        "median_residual_excl_ups_kw": float(full_blocks["residual_excl_ups_kw"].median()) if not full_blocks.empty else 0.0,
        "mean_residual_incl_ups_kw": float(full_blocks["residual_incl_ups_kw"].mean()) if not full_blocks.empty else 0.0,
        "min_residual_excl_ups_kw": float(full_blocks["residual_excl_ups_kw"].min()) if not full_blocks.empty else 0.0,
        "max_residual_excl_ups_kw": float(full_blocks["residual_excl_ups_kw"].max()) if not full_blocks.empty else 0.0,
    }

    if output_path is not None:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        lines = [
            "# ENTWINE Phase 1 — Telemetry & Feeder Reconciliation Report",
            "",
            f"_Generated: {datetime.now(timezone.utc).isoformat()}_",
            "",
            "All discrepancies are reported transparently and never forced to zero.",
            "",
            "## (a) Daily kWh: `interval_telemetry` vs `daily_energy_reports`",
            "",
            "| Source Name | Report Days | Matched Counter Days | Mean Report (kWh) | Mean Counter Delta (kWh) | Mean Integrated P*0.25h (kWh) | Mean Abs Diff vs Counter (kWh) | Mean Abs Diff vs Integrated (kWh) |",
            "|---|---:|---:|---:|---:|---:|---:|---:|",
        ]
        for sname, grp in daily_df.groupby("source_name"):
            matched_cnt = int(grp["counter_delta_kwh"].notna().sum())
            mean_rep = grp["report_kwh"].mean()
            mean_ctr = grp["counter_delta_kwh"].mean()
            mean_int = grp["power_integrated_kwh"].mean()
            mad_ctr = grp["diff_report_minus_counter_kwh"].abs().mean()
            mad_int = grp["diff_report_minus_integrated_kwh"].abs().mean()
            lines.append(
                f"| `{sname}` | {len(grp)} | {matched_cnt} | "
                f"{mean_rep:.2f} | {mean_ctr:.2f} | {mean_int:.2f} | "
                f"{mad_ctr:.4f} | {mad_int:.2f} |"
            )

        lines.extend(
            [
                "",
                "## (b) Sum of Blocks vs `POWERHOUSE_1.MAIN_VCB`",
                "",
                f"- Timestamps with `MAIN_VCB` non-null: **{block_summary['timestamps_with_main_vcb']}**",
                f"- Timestamps with all 6 blocks (`A, B, C, D, E, LTG`) present: **{block_summary['timestamps_all_6_blocks_present']}**",
                f"- Mean `MAIN_VCB` real power: **{block_summary['mean_main_vcb_kw']:.3f} kW**",
                f"- Mean sum of 6 blocks (`excl. B_BLOCK_UPS`): **{block_summary['mean_blocks_sum_kw']:.3f} kW**",
                f"- Mean unexplained residual (`MAIN_VCB - 6 blocks`): **{block_summary['mean_residual_excl_ups_kw']:.3f} kW** (median **{block_summary['median_residual_excl_ups_kw']:.3f} kW**, range `{block_summary['min_residual_excl_ups_kw']:.3f}` to `{block_summary['max_residual_excl_ups_kw']:.3f}` kW)",
                f"- Mean residual (`MAIN_VCB - (6 blocks + B_BLOCK_UPS)`): **{block_summary['mean_residual_incl_ups_kw']:.3f} kW**",
                "",
            ]
        )
        output_path.write_text("\n".join(lines), encoding="utf-8")

    return ReconciliationResult(
        daily_summary=daily_df,
        block_vs_vcb_summary=block_summary,
        report_path=output_path,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Run Phase 1 telemetry reconciliation.")
    parser.add_argument(
        "--output",
        type=Path,
        default=_DEFAULT_REPORT,
        help="Path to write Markdown reconciliation report.",
    )
    args = parser.parse_args()
    res = run_reconciliation(output_path=args.output)
    print("Daily rows reconciled:", len(res.daily_summary))
    print("Block vs MAIN_VCB summary:", res.block_vs_vcb_summary)
    print("Report written to:", res.report_path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
