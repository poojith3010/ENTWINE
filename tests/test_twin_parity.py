"""Integration test for the R1-R7 replication contract."""

from __future__ import annotations

from twin.parity import verify_parity


def test_replication_contract_r1_to_r7(tmp_path) -> None:
    report = verify_parity(
        output_path=tmp_path / "REPLICATION_REPORT.md",
        spot_sample_size=100,
        seed=42,
        run_r7_raw_spot_check=True,
    )
    assert report.r5_scope_parity is True
    assert report.twin_state_count == 9
    assert report.out_of_scope_history_count == 0
    assert len(report.rows) == 9
    assert report.all_passed is True
