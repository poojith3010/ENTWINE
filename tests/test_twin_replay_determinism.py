"""Tests for R6 determinism and idempotency of twin replay."""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import text

from models.twin_data_connector import get_database_engine
from twin.adapters.replay import ReplayAdapter
from twin.parity import compute_source_content_hashes
from twin.sync.loop import run_sync


def test_replay_is_idempotent_and_deterministic() -> None:
    adapter = ReplayAdapter()
    h_before = compute_source_content_hashes()

    # Re-run a slice over existing replicated data; must not duplicate or mutate hashes
    res = run_sync(
        adapter=adapter,
        start=datetime(2025, 6, 1, 0, 0, tzinfo=timezone.utc),
        end=datetime(2025, 6, 1, 6, 0, tzinfo=timezone.utc),
        speed_factor=0.0,
    )
    assert res.status == "done"

    h_after = compute_source_content_hashes()
    assert h_before == h_after

    # Re-run full replay to ensure latest twin_state matches final dataset end too
    res_end = run_sync(
        adapter=adapter,
        start=datetime(2025, 12, 24, 0, 0, tzinfo=timezone.utc),
        end=None,
        speed_factor=0.0,
    )
    assert res_end.status == "done"
    assert compute_source_content_hashes() == h_before

    engine = get_database_engine()
    try:
        with engine.connect() as conn:
            n_state = conn.execute(text("SELECT COUNT(*) FROM twin_state")).scalar()
            assert n_state == 9
    finally:
        engine.dispose()
