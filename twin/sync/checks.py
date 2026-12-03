"""Quality and physics consistency checks for the ENTWINE twin sync loop.

Every check:
  - reads values without mutating the telemetry dictionary;
  - emits ``status='skipped'`` when any required input is ``None`` / ``NaN``;
  - emits ``'ok'``, ``'warn'``, or ``'fail'`` against thresholds in ``twin.config``.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Mapping

from twin.config import (
    CURRENT_AVG_FAIL_ABS_A,
    CURRENT_AVG_FAIL_REL,
    CURRENT_AVG_WARN_ABS_A,
    CURRENT_AVG_WARN_REL,
    ENABLE_APPARENT_POWER_CHECKS,
    ENERGY_COUNTER_ROLLBACK_TOL_KWH,
    ENERGY_STEP_WARN_ABS_KWH,
    ENERGY_STEP_WARN_REL,
    GAP_FAIL_SEC,
    INTERVAL_TOLERANCE_SEC,
    NOMINAL_INTERVAL_SEC,
    PF_CONSISTENCY_FAIL_TOL,
    PF_CONSISTENCY_WARN_TOL,
    PHASE_IMBALANCE_FAIL,
    PHASE_IMBALANCE_MIN_MEAN_A,
    PHASE_IMBALANCE_WARN,
    PHASE_POWER_SUM_FAIL_ABS_KW,
    PHASE_POWER_SUM_FAIL_REL,
    PHASE_POWER_SUM_WARN_ABS_KW,
    PHASE_POWER_SUM_WARN_REL,
    S_FROM_VI_FAIL_REL,
    S_FROM_VI_WARN_REL,
    S_GE_P_TOL_KVA,
)


@dataclass(frozen=True)
class CheckResult:
    """Result of evaluating one quality or physics check on one source interval."""

    check_name: str
    status: str  # 'ok' | 'warn' | 'fail' | 'skipped'
    observed: float | None = None
    threshold: float | None = None
    detail: str | None = None


def _f(row: Mapping[str, Any], key: str) -> float | None:
    """Convert numeric/Decimal value to finite float, or None if missing/NaN."""
    val = row.get(key)
    if val is None:
        return None
    try:
        out = float(val)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def check_gap(
    ts: datetime,
    prev_ts: datetime | None,
) -> CheckResult:
    """Check whether time since previous source observation matches nominal 15 min."""
    if prev_ts is None:
        return CheckResult(check_name="gap", status="skipped", detail="first observation")
    dt_sec = (ts - prev_ts).total_seconds()
    if abs(dt_sec - NOMINAL_INTERVAL_SEC) <= INTERVAL_TOLERANCE_SEC:
        return CheckResult(
            check_name="gap",
            status="ok",
            observed=dt_sec,
            threshold=float(NOMINAL_INTERVAL_SEC),
        )
    status = "fail" if dt_sec > GAP_FAIL_SEC else "warn"
    threshold = GAP_FAIL_SEC if status == "fail" else float(NOMINAL_INTERVAL_SEC)
    return CheckResult(
        check_name="gap",
        status=status,
        observed=dt_sec,
        threshold=threshold,
        detail=f"interval={dt_sec:.0f}s (nominal {NOMINAL_INTERVAL_SEC}s)",
    )


def check_physical_range(row: Mapping[str, Any]) -> CheckResult:
    """Flag physically impossible magnitudes and live-load zero-frequency/voltage glitches."""
    s = _f(row, "apparent_power_kva")
    pf = _f(row, "power_factor_pct")
    freq = _f(row, "frequency_hz")
    v_ll = _f(row, "voltage_ll_avg_v")
    v_ln = _f(row, "voltage_ln_avg_v")
    p = _f(row, "real_power_kw")
    i_avg = _f(row, "current_avg_a")

    if all(v is None for v in (s, pf, freq, v_ll, v_ln)):
        return CheckResult(check_name="physical_range", status="skipped", detail="all inputs NULL")

    if s is not None and s < 0:
        return CheckResult("physical_range", "fail", s, 0.0, f"negative apparent_power_kva={s}")
    if pf is not None and abs(pf) > 100.0:
        return CheckResult("physical_range", "fail", pf, 100.0, f"|power_factor_pct|={abs(pf)} > 100")
    if freq is not None and freq < 0:
        return CheckResult("physical_range", "fail", freq, 0.0, f"negative frequency_hz={freq}")
    if v_ll is not None and v_ll < 0:
        return CheckResult("physical_range", "fail", v_ll, 0.0, f"negative voltage_ll_avg_v={v_ll}")
    if v_ln is not None and v_ln < 0:
        return CheckResult("physical_range", "fail", v_ln, 0.0, f"negative voltage_ln_avg_v={v_ln}")

    live_load = (p is not None and abs(p) > 0.1) or (i_avg is not None and i_avg > 0.1)
    if freq is not None and freq == 0.0 and (live_load or (v_ll is not None and v_ll > 10.0)):
        return CheckResult("physical_range", "warn", freq, 0.0, "frequency_hz=0 while energized")
    if v_ll is not None and v_ll == 0.0 and (i_avg is not None and i_avg > 0.5):
        return CheckResult("physical_range", "warn", v_ll, 0.0, "voltage_ll_avg_v=0 while current>0.5A")

    return CheckResult("physical_range", "ok")


def check_s_ge_p(row: Mapping[str, Any]) -> CheckResult:
    """Verify apparent_power_kva >= |real_power_kw| within tolerance."""
    s = _f(row, "apparent_power_kva")
    p = _f(row, "real_power_kw")
    if s is None or p is None:
        return CheckResult("s_ge_p", "skipped", detail="missing apparent_power_kva or real_power_kw")
    excess = abs(p) - s
    if excess > S_GE_P_TOL_KVA:
        return CheckResult(
            "s_ge_p",
            "fail",
            observed=excess,
            threshold=S_GE_P_TOL_KVA,
            detail=f"|P|={abs(p):.3f} > S={s:.3f} by {excess:.3f} kVA",
        )
    return CheckResult("s_ge_p", "ok", observed=excess, threshold=S_GE_P_TOL_KVA)


def check_pf_consistency(row: Mapping[str, Any]) -> CheckResult:
    """Verify |P|/S matches |power_factor_pct|/100."""
    s = _f(row, "apparent_power_kva")
    p = _f(row, "real_power_kw")
    pf = _f(row, "power_factor_pct")
    if s is None or p is None or pf is None or s <= 0.1:
        return CheckResult("pf_consistency", "skipped", detail="missing inputs or S <= 0.1")
    diff = abs((abs(p) / s) - (abs(pf) / 100.0))
    if diff > PF_CONSISTENCY_FAIL_TOL:
        return CheckResult("pf_consistency", "fail", diff, PF_CONSISTENCY_FAIL_TOL, f"|P|/S vs |PF| diff={diff:.4f}")
    if diff > PF_CONSISTENCY_WARN_TOL:
        return CheckResult("pf_consistency", "warn", diff, PF_CONSISTENCY_WARN_TOL, f"|P|/S vs |PF| diff={diff:.4f}")
    return CheckResult("pf_consistency", "ok", diff, PF_CONSISTENCY_WARN_TOL)


def check_phase_power_sum(row: Mapping[str, Any]) -> CheckResult:
    """Verify Pa + Pb + Pc approximates total real_power_kw."""
    p = _f(row, "real_power_kw")
    pa = _f(row, "real_power_a_kw")
    pb = _f(row, "real_power_b_kw")
    pc = _f(row, "real_power_c_kw")
    if p is None or pa is None or pb is None or pc is None:
        return CheckResult("phase_power_sum", "skipped", detail="missing phase or total power")
    abs_diff = abs((pa + pb + pc) - p)
    rel_diff = abs_diff / max(abs(p), 1.0)
    if abs_diff > PHASE_POWER_SUM_FAIL_ABS_KW and rel_diff > PHASE_POWER_SUM_FAIL_REL:
        return CheckResult(
            "phase_power_sum",
            "fail",
            abs_diff,
            PHASE_POWER_SUM_FAIL_ABS_KW,
            f"|Pa+Pb+Pc-P|={abs_diff:.2f} kW (rel={rel_diff:.2f})",
        )
    if abs_diff > PHASE_POWER_SUM_WARN_ABS_KW and rel_diff > PHASE_POWER_SUM_WARN_REL:
        return CheckResult(
            "phase_power_sum",
            "warn",
            abs_diff,
            PHASE_POWER_SUM_WARN_ABS_KW,
            f"|Pa+Pb+Pc-P|={abs_diff:.2f} kW (rel={rel_diff:.2f})",
        )
    return CheckResult("phase_power_sum", "ok", abs_diff, PHASE_POWER_SUM_WARN_ABS_KW)


def check_current_avg(row: Mapping[str, Any]) -> CheckResult:
    """Verify current_avg_a matches mean(current_a_a, current_b_a, current_c_a)."""
    i_avg = _f(row, "current_avg_a")
    ia = _f(row, "current_a_a")
    ib = _f(row, "current_b_a")
    ic = _f(row, "current_c_a")
    if i_avg is None or ia is None or ib is None or ic is None:
        return CheckResult("current_avg", "skipped", detail="missing phase or avg current")
    mean_i = (ia + ib + ic) / 3.0
    abs_diff = abs(i_avg - mean_i)
    rel_diff = abs_diff / max(abs(mean_i), 1.0)
    if abs_diff > CURRENT_AVG_FAIL_ABS_A and rel_diff > CURRENT_AVG_FAIL_REL:
        return CheckResult(
            "current_avg",
            "fail",
            abs_diff,
            CURRENT_AVG_FAIL_ABS_A,
            f"|Iavg-mean|={abs_diff:.3f} A (rel={rel_diff:.3f})",
        )
    if abs_diff > CURRENT_AVG_WARN_ABS_A and rel_diff > CURRENT_AVG_WARN_REL:
        return CheckResult(
            "current_avg",
            "warn",
            abs_diff,
            CURRENT_AVG_WARN_ABS_A,
            f"|Iavg-mean|={abs_diff:.3f} A (rel={rel_diff:.3f})",
        )
    return CheckResult("current_avg", "ok", abs_diff, CURRENT_AVG_WARN_ABS_A)


def check_s_from_vi(row: Mapping[str, Any]) -> CheckResult:
    """Verify S ≈ sqrt(3) * V_LL * I_avg / 1000."""
    s = _f(row, "apparent_power_kva")
    v_ll = _f(row, "voltage_ll_avg_v")
    i_avg = _f(row, "current_avg_a")
    if s is None or v_ll is None or i_avg is None or s <= 0.1:
        return CheckResult("s_from_vi", "skipped", detail="missing inputs or S <= 0.1")
    s_vi = math.sqrt(3.0) * v_ll * i_avg / 1000.0
    rel_diff = abs(s - s_vi) / max(s, 1.0)
    if rel_diff > S_FROM_VI_FAIL_REL:
        return CheckResult("s_from_vi", "fail", rel_diff, S_FROM_VI_FAIL_REL, f"S={s:.2f} vs VI={s_vi:.2f}")
    if rel_diff > S_FROM_VI_WARN_REL:
        return CheckResult("s_from_vi", "warn", rel_diff, S_FROM_VI_WARN_REL, f"S={s:.2f} vs VI={s_vi:.2f}")
    return CheckResult("s_from_vi", "ok", rel_diff, S_FROM_VI_WARN_REL)


def check_phase_imbalance(row: Mapping[str, Any]) -> CheckResult:
    """Compute max(|I_ph - I_mean|) / I_mean when I_mean > threshold."""
    ia = _f(row, "current_a_a")
    ib = _f(row, "current_b_a")
    ic = _f(row, "current_c_a")
    if ia is None or ib is None or ic is None:
        return CheckResult("phase_imbalance", "skipped", detail="missing phase currents")
    i_mean = (ia + ib + ic) / 3.0
    if i_mean <= PHASE_IMBALANCE_MIN_MEAN_A:
        return CheckResult("phase_imbalance", "skipped", detail=f"I_mean={i_mean:.3f} <= {PHASE_IMBALANCE_MIN_MEAN_A}")
    imb = max(abs(ia - i_mean), abs(ib - i_mean), abs(ic - i_mean)) / i_mean
    if imb > PHASE_IMBALANCE_FAIL:
        return CheckResult("phase_imbalance", "fail", imb, PHASE_IMBALANCE_FAIL, f"imbalance={imb:.3f}")
    if imb > PHASE_IMBALANCE_WARN:
        return CheckResult("phase_imbalance", "warn", imb, PHASE_IMBALANCE_WARN, f"imbalance={imb:.3f}")
    return CheckResult("phase_imbalance", "ok", imb, PHASE_IMBALANCE_WARN)


def check_energy_counter(
    ts: datetime,
    row: Mapping[str, Any],
    prev_ts: datetime | None,
    prev_row: Mapping[str, Any] | None,
) -> CheckResult:
    """Verify real_energy_kwh is monotonic non-decreasing and consistent with P_avg * 0.25h."""
    if prev_ts is None or prev_row is None:
        return CheckResult("energy_counter", "skipped", detail="first observation")
    e_curr = _f(row, "real_energy_kwh")
    e_prev = _f(prev_row, "real_energy_kwh")
    if e_curr is None or e_prev is None:
        return CheckResult("energy_counter", "skipped", detail="missing real_energy_kwh")

    de = e_curr - e_prev
    if de < -ENERGY_COUNTER_ROLLBACK_TOL_KWH:
        return CheckResult(
            "energy_counter",
            "fail",
            observed=de,
            threshold=-ENERGY_COUNTER_ROLLBACK_TOL_KWH,
            detail=f"counter rollback dE={de:.4f} kWh",
        )

    dt_sec = (ts - prev_ts).total_seconds()
    if abs(dt_sec - NOMINAL_INTERVAL_SEC) <= INTERVAL_TOLERANCE_SEC:
        p_curr = _f(row, "real_power_kw")
        p_prev = _f(prev_row, "real_power_kw")
        if p_curr is not None and p_prev is not None:
            expected_de = 0.5 * (p_curr + p_prev) * (dt_sec / 3600.0)
            err = abs(de - expected_de)
            tol = max(ENERGY_STEP_WARN_ABS_KWH, ENERGY_STEP_WARN_REL * max(abs(expected_de), 1.0))
            if err > tol:
                return CheckResult(
                    "energy_counter",
                    "warn",
                    observed=err,
                    threshold=tol,
                    detail=f"dE={de:.3f} kWh vs P_avg*dt={expected_de:.3f} kWh",
                )
            return CheckResult("energy_counter", "ok", observed=err, threshold=tol)

    return CheckResult("energy_counter", "ok", observed=de)


def evaluate_row_checks(
    ts: datetime,
    row: Mapping[str, Any],
    prev_ts: datetime | None = None,
    prev_row: Mapping[str, Any] | None = None,
    enable_apparent_power_checks: bool = ENABLE_APPARENT_POWER_CHECKS,
) -> tuple[list[CheckResult], str]:
    """Run all configured checks on one observation without mutating ``row``.

    Returns ``(results, data_quality_flag)`` where ``data_quality_flag`` is one
    of ``'ok'``, ``'warn'``, ``'fail'``, or ``'gap'``.
    """
    results: list[CheckResult] = [
        check_gap(ts, prev_ts),
        check_physical_range(row),
        check_phase_power_sum(row),
        check_current_avg(row),
        check_phase_imbalance(row),
        check_energy_counter(ts, row, prev_ts, prev_row),
    ]
    if enable_apparent_power_checks:
        results.extend(
            [
                check_s_ge_p(row),
                check_pf_consistency(row),
                check_s_from_vi(row),
            ]
        )

    gap_res = results[0]
    has_fail = any(r.status == "fail" for r in results)
    has_warn = any(r.status == "warn" for r in results)
    if has_fail:
        flag = "gap" if gap_res.status == "fail" and not any(r.status == "fail" for r in results[1:]) else "fail"
    elif gap_res.status == "warn":
        flag = "gap"
    elif has_warn:
        flag = "warn"
    else:
        flag = "ok"

    return results, flag
