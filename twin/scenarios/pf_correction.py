"""Stateless advisory power-factor correction what-if over replicated twin history."""

from __future__ import annotations

import math
from datetime import datetime, timezone
from typing import Any, Mapping, Sequence

from sqlalchemy import text
from sqlalchemy.engine import Engine

from registry.resolve import ASSET_CODE_TO_SOURCE, is_in_scope_asset, resolve_asset_code


def _to_iso_utc(value: Any) -> str:
    if isinstance(value, datetime):
        dt = value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)
        return dt.isoformat()
    return str(value)


def compute_pf_correction(
    rows: Sequence[Mapping[str, Any]],
    *,
    asset_code: str,
    target_pf: float,
    start: datetime | None = None,
    end: datetime | None = None,
) -> dict[str, Any]:
    """Compute stateless capacitive PF correction over replicated telemetry rows.

    ``power_factor_pct`` in ``twin_state_history`` is stored in percent
    (``-100..+100``). Positive intervals in ``(0, 100]`` use
    ``PF_before = power_factor_pct / 100.0``. Intervals with ``NULL``,
    ``<= 0`` (leading/negative PF or zero), ``> 100``, or ``real_power_kw < 0``
    are excluded and returned in ``excluded_intervals`` without imputation.
    """
    if not (0.0 < target_pf <= 1.0):
        raise ValueError("target_pf must satisfy 0 < target_pf <= 1.0.")

    phi_target = math.acos(target_pf)
    tan_target = math.tan(phi_target)

    series: list[dict[str, Any]] = []
    excluded: list[dict[str, Any]] = []
    kva_before_vals: list[float] = []
    kva_after_vals: list[float] = []
    q_cap_vals: list[float] = []

    for row in rows:
        ts_iso = _to_iso_utc(row["time"])
        p_raw = row.get("real_power_kw")
        pf_raw = row.get("power_factor_pct")

        if p_raw is None or pf_raw is None:
            excluded.append({"time": ts_iso, "reason": "null_metric"})
            continue

        p_kw = float(p_raw)
        pf_pct = float(pf_raw)
        if not (math.isfinite(p_kw) and math.isfinite(pf_pct)):
            excluded.append({"time": ts_iso, "reason": "non_finite_metric"})
            continue
        if p_kw < 0.0:
            excluded.append({"time": ts_iso, "reason": "negative_real_power"})
            continue
        if pf_pct <= 0.0:
            excluded.append({"time": ts_iso, "reason": "non_positive_or_leading_pf"})
            continue
        if pf_pct > 100.0:
            excluded.append({"time": ts_iso, "reason": "pf_gt_100_pct"})
            continue

        pf_before = pf_pct / 100.0
        s_before = p_kw / pf_before
        s_after = p_kw / target_pf
        tan_before = math.tan(math.acos(pf_before))
        q_cap_raw = p_kw * (tan_before - tan_target)
        q_cap = max(0.0, q_cap_raw)

        kva_before_vals.append(s_before)
        kva_after_vals.append(s_after)
        q_cap_vals.append(q_cap)
        series.append(
            {
                "time": ts_iso,
                "real_power_kw": round(p_kw, 4),
                "pf_before": round(pf_before, 4),
                "target_pf": round(target_pf, 4),
                "apparent_power_before_kva": round(s_before, 4),
                "apparent_power_after_kva": round(s_after, 4),
                "required_kvar": round(q_cap, 4),
            }
        )

    peak_before = round(max(kva_before_vals), 4) if kva_before_vals else None
    peak_after = round(max(kva_after_vals), 4) if kva_after_vals else None
    peak_kvar = round(max(q_cap_vals), 4) if q_cap_vals else None
    mean_kvar = round(sum(q_cap_vals) / len(q_cap_vals), 4) if q_cap_vals else None

    return {
        "advisory": True,
        "persisted": False,
        "asset_code": asset_code,
        "target_pf": round(target_pf, 4),
        "start": _to_iso_utc(start) if start is not None else None,
        "end": _to_iso_utc(end) if end is not None else None,
        "summary": {
            "total_intervals": len(rows),
            "included_intervals": len(series),
            "excluded_intervals": len(excluded),
            "peak_kva_before": peak_before,
            "peak_kva_after": peak_after,
            "peak_kva_reduction": (
                round(peak_before - peak_after, 4)
                if peak_before is not None and peak_after is not None
                else None
            ),
            "peak_required_kvar": peak_kvar,
            "mean_required_kvar": mean_kvar,
        },
        "series": series,
        "excluded": excluded,
    }


def fetch_history_for_pf_correction(
    engine: Engine,
    asset_code: str,
    start: datetime,
    end: datetime,
) -> tuple[str, list[dict[str, Any]]]:
    """Fetch replicated ``twin_state_history`` rows for an in-scope asset."""
    canonical = resolve_asset_code(asset_code)
    if not is_in_scope_asset(canonical):
        raise LookupError(f"Asset '{asset_code}' is not in scope.")
    source_name = ASSET_CODE_TO_SOURCE[canonical]

    start_utc = start.replace(tzinfo=timezone.utc) if start.tzinfo is None else start.astimezone(timezone.utc)
    end_utc = end.replace(tzinfo=timezone.utc) if end.tzinfo is None else end.astimezone(timezone.utc)

    with engine.connect() as conn:
        rows = conn.execute(
            text(
                """
                SELECT t.time, t.real_power_kw, t.power_factor_pct
                FROM twin_state_history t
                JOIN measurement_sources ms
                  ON ms.measurement_source_id = t.measurement_source_id
                WHERE ms.source_name = :sname
                  AND t.time >= :start_ts
                  AND t.time <= :end_ts
                ORDER BY t.time ASC
                """
            ),
            {"sname": source_name, "start_ts": start_utc, "end_ts": end_utc},
        ).mappings().all()
    return canonical, [dict(r) for r in rows]
