"""Unit tests for quality and physics checks (including NULL-skip and immutability)."""

from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from twin.sync.checks import (
    check_current_avg,
    check_energy_counter,
    check_gap,
    check_pf_consistency,
    check_phase_imbalance,
    check_phase_power_sum,
    check_physical_range,
    check_s_from_vi,
    check_s_ge_p,
    evaluate_row_checks,
)


def _base_row() -> dict[str, Decimal | None]:
    return {
        "real_power_kw": Decimal("100.0000"),
        "real_power_a_kw": Decimal("33.3333"),
        "real_power_b_kw": Decimal("33.3333"),
        "real_power_c_kw": Decimal("33.3334"),
        "apparent_power_kva": Decimal("125.0000"),
        "current_avg_a": Decimal("180.4220"),
        "current_a_a": Decimal("180.0000"),
        "current_b_a": Decimal("180.4220"),
        "current_c_a": Decimal("180.8440"),
        "voltage_ll_avg_v": Decimal("400.0000"),
        "voltage_ln_avg_v": Decimal("230.9401"),
        "frequency_hz": Decimal("50.0000"),
        "power_factor_pct": Decimal("80.0000"),
        "real_energy_kwh": Decimal("1000.0000"),
    }


def test_checks_never_modify_row_and_skip_nulls() -> None:
    t0 = datetime(2025, 1, 1, 0, 0, tzinfo=timezone.utc)
    row = _base_row()
    snap = deepcopy(row)
    results, flag = evaluate_row_checks(t0, row, enable_apparent_power_checks=True)
    assert row == snap
    assert flag == "ok"
    assert all(r.status in ("ok", "skipped") for r in results)

    null_row = {k: None for k in row}
    res_null, flag_null = evaluate_row_checks(t0, null_row, enable_apparent_power_checks=True)
    assert flag_null == "ok"
    assert all(r.status == "skipped" for r in res_null)


def test_individual_checks_detect_violations() -> None:
    t0 = datetime(2025, 1, 1, 0, 0, tzinfo=timezone.utc)
    t1_gap = t0 + timedelta(minutes=90)
    assert check_gap(t0, None).status == "skipped"
    assert check_gap(t0 + timedelta(minutes=15), t0).status == "ok"
    assert check_gap(t0 + timedelta(minutes=30), t0).status == "warn"
    assert check_gap(t1_gap, t0).status == "fail"

    bad_phys = _base_row()
    bad_phys["power_factor_pct"] = Decimal("105.0000")
    assert check_physical_range(bad_phys).status == "fail"

    bad_sp = _base_row()
    bad_sp["apparent_power_kva"] = Decimal("90.0000")
    assert check_s_ge_p(bad_sp).status == "fail"

    bad_pf = _base_row()
    bad_pf["power_factor_pct"] = Decimal("99.0000")  # |P|/S = 0.80 vs 0.99
    assert check_pf_consistency(bad_pf).status == "fail"

    bad_pp = _base_row()
    bad_pp["real_power_a_kw"] = Decimal("300.0000")
    assert check_phase_power_sum(bad_pp).status == "fail"

    bad_i = _base_row()
    bad_i["current_avg_a"] = Decimal("50.0000")
    assert check_current_avg(bad_i).status == "fail"

    bad_svi = _base_row()
    bad_svi["apparent_power_kva"] = Decimal("500.0000")
    assert check_s_from_vi(bad_svi).status == "fail"

    bad_imb = _base_row()
    bad_imb["current_a_a"] = Decimal("10.0000")
    bad_imb["current_b_a"] = Decimal("500.0000")
    bad_imb["current_c_a"] = Decimal("10.0000")
    assert check_phase_imbalance(bad_imb).status == "fail"

    prev_e = _base_row()
    curr_e = _base_row()
    curr_e["real_energy_kwh"] = Decimal("990.0000")
    assert check_energy_counter(t0 + timedelta(minutes=15), curr_e, t0, prev_e).status == "fail"
