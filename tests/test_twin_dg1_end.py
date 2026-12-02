"""Tests for DG_1 source_ended lifecycle when replay passes 2025-12-24 09:45 UTC."""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import text

from models.twin_data_connector import get_database_engine
from twin.adapters.replay import ReplayAdapter
from twin.sync.loop import run_sync


def test_dg1_marks_source_ended_without_fault_flags() -> None:
    adapter = ReplayAdapter()
    res = run_sync(
        adapter=adapter,
        start=datetime(2025, 12, 24, 9, 0, tzinfo=timezone.utc),
        end=datetime(2025, 12, 24, 11, 0, tzinfo=timezone.utc),
        speed_factor=0.0,
    )
    assert res.status == "done"

    engine = get_database_engine()
    try:
        with engine.connect() as conn:
            row = conn.execute(
                text(
                    """
                    SELECT ts.as_of_time, ts.source_status, ts.data_quality_flag,
                           ts.expected_real_power_kw, ts.residual_kw
                    FROM twin_state ts
                    JOIN measurement_sources ms
                      ON ms.measurement_source_id = ts.measurement_source_id
                    WHERE ms.source_name = 'POWERHOUSE_1.DG_1'
                    """
                )
            ).fetchone()
        assert row is not None
        as_of, src_status, qflag, exp_kw, res_kw = row
        assert as_of == datetime(2025, 12, 24, 9, 45, tzinfo=timezone.utc)
        assert src_status == "source_ended"
        assert qflag in ("ok", "warn", "gap")  # not forced to fail for ending
        assert exp_kw is None
        assert res_kw is None
    finally:
        # Restore twin_state to dataset end so R4 latest-state parity holds in any test order
        run_sync(
            adapter=adapter,
            start=datetime(2025, 12, 24, 10, 0, tzinfo=timezone.utc),
            end=None,
            speed_factor=0.0,
        )
        engine.dispose()
