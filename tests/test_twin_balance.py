"""Unit tests for system-level energy balance hypotheses and missing-source handling."""

from __future__ import annotations

from datetime import datetime, timezone

from twin.balance import (
    BASE_BLOCK_SOURCES,
    HYPOTHESIS_EXCL_UPS,
    HYPOTHESIS_INCL_UPS,
    MAIN_VCB_SOURCE,
    UPS_SOURCE,
    compute_energy_balance_for_tick,
)


def test_balance_both_hypotheses_and_missing_sources() -> None:
    ts = datetime(2025, 2, 1, 12, 0, tzinfo=timezone.utc)
    rows = {MAIN_VCB_SOURCE: {"real_power_kw": 500.0}}
    for s in BASE_BLOCK_SOURCES:
        rows[s] = {"real_power_kw": 20.0}
    rows[UPS_SOURCE] = {"real_power_kw": 10.0}

    out = {r.hypothesis: r for r in compute_energy_balance_for_tick(ts, rows)}
    assert set(out.keys()) == {HYPOTHESIS_EXCL_UPS, HYPOTHESIS_INCL_UPS}

    excl = out[HYPOTHESIS_EXCL_UPS]
    assert excl.children_expected == 6
    assert excl.children_present == 6
    assert excl.children_kw == 120.0
    assert excl.residual_kw == 380.0

    incl = out[HYPOTHESIS_INCL_UPS]
    assert incl.children_expected == 7
    assert incl.children_present == 7
    assert incl.children_kw == 130.0
    assert incl.residual_kw == 370.0

    # Partial sources (missing MAIN_VCB and 2 blocks)
    partial = {
        BASE_BLOCK_SOURCES[0]: {"real_power_kw": 15.0},
        BASE_BLOCK_SOURCES[1]: {"real_power_kw": 25.0},
    }
    out_p = {r.hypothesis: r for r in compute_energy_balance_for_tick(ts, partial)}
    assert out_p[HYPOTHESIS_EXCL_UPS].main_vcb_kw is None
    assert out_p[HYPOTHESIS_EXCL_UPS].residual_kw is None
    assert out_p[HYPOTHESIS_EXCL_UPS].children_present == 2
    assert out_p[HYPOTHESIS_EXCL_UPS].children_kw == 40.0
