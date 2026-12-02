"""System-level energy balance computations for Powerhouse 1.

Because the physical electrical relationship of ``B_BLOCK_UPS`` to ``B_BLOCK``
and of ``DG_1`` is unconfirmed, both feeder-sum hypotheses are computed and stored
separately without forcing closure.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Mapping

HYPOTHESIS_EXCL_UPS = "blocks_plus_ltg_excl_ups"
HYPOTHESIS_INCL_UPS = "blocks_plus_ltg_incl_ups"

MAIN_VCB_SOURCE = "POWERHOUSE_1.MAIN_VCB"
BASE_BLOCK_SOURCES: tuple[str, ...] = (
    "POWERHOUSE_1.A_BLOCK",
    "POWERHOUSE_1.B_BLOCK",
    "POWERHOUSE_1.C_BLOCK",
    "POWERHOUSE_1.D_BLOCK",
    "POWERHOUSE_1.E_BLOCK",
    "POWERHOUSE_1.LIGHTING",
)
UPS_SOURCE = "POWERHOUSE_1.B_BLOCK_UPS"


@dataclass(frozen=True)
class EnergyBalanceRecord:
    """One hypothesis evaluation at one timestamp."""

    time: datetime
    hypothesis: str
    main_vcb_kw: float | None
    children_kw: float | None
    residual_kw: float | None
    residual_pct: float | None
    children_present: int
    children_expected: int


def _to_float(val: Any) -> float | None:
    if val is None:
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def compute_energy_balance_for_tick(
    ts: datetime,
    rows_by_source_name: Mapping[str, Mapping[str, Any]],
) -> list[EnergyBalanceRecord]:
    """Compute both energy balance hypotheses for one tick.

    Returns an empty list if neither ``MAIN_VCB`` nor any block child has a
    non-null ``real_power_kw`` reading at ``ts``.
    """
    main_row = rows_by_source_name.get(MAIN_VCB_SOURCE)
    main_kw = _to_float(main_row.get("real_power_kw")) if main_row else None

    base_vals: list[float] = []
    for sname in BASE_BLOCK_SOURCES:
        r = rows_by_source_name.get(sname)
        v = _to_float(r.get("real_power_kw")) if r else None
        if v is not None:
            base_vals.append(v)

    ups_row = rows_by_source_name.get(UPS_SOURCE)
    ups_kw = _to_float(ups_row.get("real_power_kw")) if ups_row else None

    if main_kw is None and not base_vals and ups_kw is None:
        return []

    records: list[EnergyBalanceRecord] = []

    # Hypothesis 1: 6 blocks + lighting (excluding B_BLOCK_UPS to avoid double counting)
    sum_excl = sum(base_vals) if base_vals else None
    res_excl = (main_kw - sum_excl) if (main_kw is not None and sum_excl is not None) else None
    pct_excl = (
        (res_excl / main_kw * 100.0)
        if (res_excl is not None and main_kw is not None and abs(main_kw) > 1e-9)
        else None
    )
    records.append(
        EnergyBalanceRecord(
            time=ts,
            hypothesis=HYPOTHESIS_EXCL_UPS,
            main_vcb_kw=main_kw,
            children_kw=sum_excl,
            residual_kw=res_excl,
            residual_pct=pct_excl,
            children_present=len(base_vals),
            children_expected=len(BASE_BLOCK_SOURCES),
        )
    )

    # Hypothesis 2: 6 blocks + lighting + B_BLOCK_UPS
    incl_vals = list(base_vals)
    if ups_kw is not None:
        incl_vals.append(ups_kw)
    sum_incl = sum(incl_vals) if incl_vals else None
    res_incl = (main_kw - sum_incl) if (main_kw is not None and sum_incl is not None) else None
    pct_incl = (
        (res_incl / main_kw * 100.0)
        if (res_incl is not None and main_kw is not None and abs(main_kw) > 1e-9)
        else None
    )
    records.append(
        EnergyBalanceRecord(
            time=ts,
            hypothesis=HYPOTHESIS_INCL_UPS,
            main_vcb_kw=main_kw,
            children_kw=sum_incl,
            residual_kw=res_incl,
            residual_pct=pct_incl,
            children_present=len(incl_vals),
            children_expected=len(BASE_BLOCK_SOURCES) + 1,
        )
    )

    return records
