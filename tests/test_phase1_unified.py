"""Phase 1 integration tests: unified reader, asset edges, caggs, baseline, reconcile."""

from __future__ import annotations

import pytest
from sqlalchemy import text

from models.twin_data_connector import get_asset_telemetry_df, get_building_state_df, get_database_engine
from twin.baseline import derive_baselines
from twin.reconcile import run_reconciliation

EXPECTED_COUNTS = {
    "PH-01-A": 33620,
    "PH-01-B": 33528,
    "PH-01-B-UPS": 33530,
    "PH-01-C": 33529,
    "PH-01-D": 33529,
    "PH-01-E": 33529,
    "PH-01-LTG": 33528,
    "PH-01-MAIN-VCB": 32584,
    "PH-01-DG1": 14610,
}


def test_unified_reader_all_nine_sources() -> None:
    engine = get_database_engine()
    try:
        for code, expected_n in EXPECTED_COUNTS.items():
            df = get_asset_telemetry_df(code, engine=engine)
            assert len(df) == expected_n, f"{code}: expected {expected_n}, got {len(df)}"
            assert str(df.index.tz) == "UTC"
            assert df.index.is_monotonic_increasing

        # Legacy alias resolves to PH-01-A
        df_legacy = get_building_state_df("PH-A-MAIN", engine=engine)
        assert len(df_legacy) == EXPECTED_COUNTS["PH-01-A"]

        # Out-of-scope / quarantined return empty
        assert get_asset_telemetry_df("PH-01-MAIN", engine=engine).empty
        assert get_asset_telemetry_df("TBD", engine=engine).empty
    finally:
        engine.dispose()


def test_compat_view_and_asset_edges() -> None:
    engine = get_database_engine()
    try:
        with engine.connect() as conn:
            compat_n = conn.execute(
                text("SELECT COUNT(*) FROM v_state_telemetry_compat")
            ).scalar()
            assert compat_n > 0

            edges = conn.execute(
                text(
                    """
                    SELECT p.source_name, c.source_name, e.edge_type, e.confirmed
                    FROM twin_asset_edges e
                    JOIN measurement_sources p ON p.measurement_source_id = e.parent_measurement_source_id
                    JOIN measurement_sources c ON c.measurement_source_id = e.child_measurement_source_id
                    """
                )
            ).fetchall()
            assert len(edges) == 7
            sources_in_edges = {r[0] for r in edges} | {r[1] for r in edges}
            assert "POWERHOUSE_1.FROM_POWERHOUSE_2" not in sources_in_edges
            assert "POWERHOUSE_1.TO_POWERHOUSE_2" not in sources_in_edges
            assert "POWERHOUSE_1.POWERHOUSE_1_INCOMER" not in sources_in_edges
            assert all(r[3] is False for r in edges)

            cagg_1h = conn.execute(text("SELECT COUNT(*) FROM cagg_telemetry_1h")).scalar()
            cagg_1d = conn.execute(text("SELECT COUNT(*) FROM cagg_telemetry_1d")).scalar()
            assert cagg_1h > 0
            assert cagg_1d > 0
    finally:
        engine.dispose()


def test_baseline_derivation_idempotent_and_dg1_excluded() -> None:
    engine = get_database_engine()
    try:
        derive_baselines(engine=engine)
        with engine.connect() as conn:
            count_1 = conn.execute(text("SELECT COUNT(*) FROM baseline_parameters")).scalar()
            dg1_count = conn.execute(
                text(
                    """
                    SELECT COUNT(*) FROM baseline_parameters bp
                    JOIN measurement_sources ms ON ms.measurement_source_id = bp.measurement_source_id
                    WHERE ms.source_name = 'POWERHOUSE_1.DG_1'
                    """
                )
            ).scalar()
        assert count_1 == 8 * (168 * 3 + 3)  # 8 non-DG_1 sources
        assert dg1_count == 0

        derive_baselines(engine=engine)
        with engine.connect() as conn:
            count_2 = conn.execute(text("SELECT COUNT(*) FROM baseline_parameters")).scalar()
        assert count_2 == count_1
    finally:
        engine.dispose()


def test_reconciliation_script(tmp_path) -> None:
    engine = get_database_engine()
    try:
        out_md = tmp_path / "recon.md"
        res = run_reconciliation(engine=engine, output_path=out_md)
        assert not res.daily_summary.empty
        assert res.block_vs_vcb_summary["timestamps_with_main_vcb"] == 31284
        assert out_md.exists()
    finally:
        engine.dispose()
