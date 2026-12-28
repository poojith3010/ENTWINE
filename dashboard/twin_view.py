"""Gradio 'Twin' tab view for live Powerhouse 1 SLD, workbench, balance, audit, and PF what-if."""

from __future__ import annotations

import os
from datetime import date, datetime, timedelta
from typing import Any, Final
from zoneinfo import ZoneInfo

import gradio as gr
import httpx
import networkx as nx
import pandas as pd
import plotly.graph_objects as go

from registry.resolve import IN_SCOPE_ASSET_CODES

API_BASE: Final[str] = os.getenv("ENTWINE_API_BASE", "http://127.0.0.1:8000")
TIMEOUT_S: Final[float] = 10.0
FORECAST_TIMEOUT_S: Final[float] = 35.0

_STATUS_COLOR: Final[dict[str, str]] = {
    "ok": "#1f9d6b",
    "warn": "#d97706",
    "fail": "#d64545",
    "gap": "#d64545",
    "anomaly": "#7c3aed",
    "source_ended": "#6b7280",
    "no_data": "#6b7280",
}

_SLD_POS_HINT: Final[dict[str, tuple[float, float]]] = {
    "PH-01-MAIN-VCB": (3.0, 2.0),
    "PH-01-A": (0.0, 1.0),
    "PH-01-B": (1.0, 1.0),
    "PH-01-C": (2.0, 1.0),
    "PH-01-D": (3.0, 1.0),
    "PH-01-E": (4.0, 1.0),
    "PH-01-LTG": (5.0, 1.0),
    "PH-01-B-UPS": (1.0, 0.0),
    "PH-01-DG1": (6.2, 2.0),
}


def _api_get(path: str, params: dict[str, Any] | None = None) -> Any:
    url = f"{API_BASE}{path}"
    req_timeout = FORECAST_TIMEOUT_S if "/forecast/" in path else TIMEOUT_S
    with httpx.Client(timeout=req_timeout, trust_env=False) as client:
        resp = client.get(url, params=params)
        resp.raise_for_status()
        return resp.json()


def _api_post(path: str, json_body: dict[str, Any] | None = None) -> Any:
    url = f"{API_BASE}{path}"
    with httpx.Client(timeout=TIMEOUT_S, trust_env=False) as client:
        resp = client.post(url, json=json_body or {})
        resp.raise_for_status()
        return resp.json()


def _node_status(node: dict[str, Any]) -> str:
    if node.get("anomaly_active"):
        return "anomaly"
    sstat = str(node.get("source_status") or "no_data")
    if sstat in ("source_ended", "no_data"):
        return sstat
    dq = str(node.get("data_quality_flag") or "ok")
    return dq if dq in _STATUS_COLOR else "ok"


def build_sld_figure(topology: dict[str, Any]) -> go.Figure:
    """Build Powerhouse 1 Single-Line Diagram via NetworkX + Plotly.

    - Confirmed edges solid; unconfirmed edges dashed.
    - Nodes coloured strictly by status (never by % of unconfirmed rating).
    """
    nodes = topology.get("nodes") or []
    edges = topology.get("edges") or []

    graph = nx.DiGraph()
    node_map: dict[str, dict[str, Any]] = {}
    for n in nodes:
        code = str(n.get("asset_code") or "")
        node_map[code] = n
        graph.add_node(code)
    for e in edges:
        src = str(e.get("parent_asset_code") or "")
        dst = str(e.get("child_asset_code") or "")
        if src and dst:
            graph.add_edge(src, dst, confirmed=bool(e.get("confirmed")))

    # Use fixed electrical hierarchy positions for nodes present, falling back to spring_layout
    if graph.nodes and all(code in _SLD_POS_HINT for code in graph.nodes):
        pos = {code: _SLD_POS_HINT[code] for code in graph.nodes}
    elif graph.nodes:
        pos = nx.spring_layout(graph, seed=42)
    else:
        pos = {}

    fig = go.Figure()
    for confirmed_flag, dash_style, label_prefix in (
        (True, "solid", "Confirmed Edge"),
        (False, "dash", "Unconfirmed Edge (strong_inference)"),
    ):
        ex: list[float | None] = []
        ey: list[float | None] = []
        for e in edges:
            if bool(e.get("confirmed")) != confirmed_flag:
                continue
            p_code = str(e.get("parent_asset_code") or "")
            c_code = str(e.get("child_asset_code") or "")
            if p_code in pos and c_code in pos:
                x0, y0 = pos[p_code]
                x1, y1 = pos[c_code]
                ex.extend([x0, x1, None])
                ey.extend([y0, y1, None])
        if ex:
            fig.add_trace(
                go.Scatter(
                    x=ex,
                    y=ey,
                    mode="lines",
                    line={"width": 2, "color": "#475569", "dash": dash_style},
                    name=label_prefix,
                    hoverinfo="none",
                )
            )

    if pos:
        nx_vals, ny_vals, n_text, n_hover, n_colors = [], [], [], [], []
        for code, (px, py) in pos.items():
            n = node_map.get(code, {})
            status_key = _node_status(n)
            p_kw = n.get("real_power_kw")
            pf = n.get("power_factor_pct")
            p_str = f"{float(p_kw):.1f} kW" if p_kw is not None else "NULL kW"
            pf_str = f"{float(pf):.1f}%" if pf is not None else "NULL%"
            short = code.replace("PH-01-", "")
            nx_vals.append(px)
            ny_vals.append(py)
            n_colors.append(_STATUS_COLOR.get(status_key, "#6b7280"))
            n_text.append(f"<b>{short}</b><br>{p_str}<br>PF {pf_str}")
            n_hover.append(
                f"{code} ({n.get('asset_kind', '?')})<br>"
                f"Status: {status_key} | Power: {p_str} | PF: {pf_str}<br>"
                f"As of: {n.get('as_of_time') or '—'}"
            )

        fig.add_trace(
            go.Scatter(
                x=nx_vals,
                y=ny_vals,
                mode="markers+text",
                marker={"size": 34, "color": n_colors, "line": {"width": 2, "color": "#0f172a"}},
                text=n_text,
                textposition="bottom center",
                hovertext=n_hover,
                hoverinfo="text",
                name="Assets (status colour only)",
            )
        )

    fig.update_layout(
        title="Powerhouse 1 — Live Single-Line Diagram (SLD)",
        height=440,
        margin={"l": 20, "r": 20, "t": 45, "b": 30},
        xaxis={"visible": False, "range": [-0.8, 7.0]},
        yaxis={"visible": False, "range": [-0.6, 2.6]},
        plot_bgcolor="#f8fafc",
        legend={"orientation": "h", "y": 1.02},
    )
    return fig


def refresh_twin_overview() -> tuple[go.Figure, pd.DataFrame, str, go.Figure, pd.DataFrame]:
    """Fetch topology, twin_state, sync status, energy balance, and CAFA audit."""
    empty_fig = go.Figure()
    try:
        topo = _api_get("/api/v2/twin/topology")
        sld_fig = build_sld_figure(topo)
        states = _api_get("/api/v2/twin/state")
        state_cols = [
            "asset_code", "asset_kind", "source_status", "data_quality_flag",
            "real_power_kw", "power_factor_pct", "expected_real_power_kw",
            "residual_kw", "as_of_time", "staleness_sec",
        ]
        state_df = pd.DataFrame(states)
        state_df = state_df[[c for c in state_cols if c in state_df.columns]]
    except Exception as exc:
        return empty_fig, pd.DataFrame([{"error": str(exc)}]), f"API error: {exc}", empty_fig, pd.DataFrame()

    try:
        sync_st = _api_get("/api/v2/twin/sync/status")
        sync_txt = (
            f"**Sync status:** `{sync_st.get('status')}` | "
            f"**run_id:** `{sync_st.get('sync_run_id')}` | "
            f"**mode:** `{sync_st.get('source_mode')}`"
        )
    except Exception as exc:
        sync_txt = f"Sync status unavailable: {exc}"

    try:
        eb = _api_get("/api/v2/twin/energy-balance", params={"limit": 300})
        eb_df = pd.DataFrame(eb)
        bal_fig = go.Figure()
        if not eb_df.empty:
            for hyp, sub in eb_df.groupby("hypothesis"):
                sub_s = sub.sort_values("time")
                bal_fig.add_trace(
                    go.Scatter(
                        x=sub_s["time"], y=sub_s["residual_kw"],
                        mode="lines", name=f"residual ({hyp})",
                    )
                )
            sub0 = eb_df[eb_df["hypothesis"] == eb_df["hypothesis"].iloc[0]].sort_values("time")
            bal_fig.add_trace(
                go.Scatter(
                    x=sub0["time"], y=sub0["main_vcb_kw"],
                    mode="lines", name="MAIN_VCB (kW)", line={"dash": "dot"},
                )
            )
        bal_fig.update_layout(title="Powerhouse 1 Energy Balance Residual (Both Unconfirmed Hypotheses)", height=320)
    except Exception:
        bal_fig = empty_fig

    try:
        audit = _api_get("/api/v2/twin/audit/cafa")
        audit_rows = []
        for r in audit:
            fm = r.get("fault_metrics") or {}
            audit_rows.append(
                {
                    "asset_code": r.get("asset_code"),
                    "stratum": r.get("stratum"),
                    "status": r.get("status"),
                    "separability_ratio": r.get("rho"),
                    "applicable": r.get("applicable"),
                    "recall_disparity": r.get("recall_disparity"),
                    "f1": fm.get("f1"),
                    "recall": fm.get("recall"),
                    "fpr": fm.get("fpr"),
                    "oos_mae_kw": fm.get("oos_mae_kw"),
                    "n_samples": r.get("n_samples"),
                }
            )
        audit_df = pd.DataFrame(audit_rows)
    except Exception:
        audit_df = pd.DataFrame()

    return sld_fig, state_df, sync_txt, bal_fig, audit_df


def refresh_twin_history_panel(
    asset_code: str = "PH-01-MAIN-VCB",
) -> tuple[str, go.Figure]:
    """Return a recent replay-history power chart and its source timestamp."""
    fig = go.Figure()
    try:
        state = _api_get(f"/api/v2/twin/state/{asset_code}")
        as_of_raw = state.get("as_of_time")
        if not isinstance(as_of_raw, str):
            raise ValueError(f"Twin state for {asset_code} has no as_of_time.")
        as_of = datetime.fromisoformat(as_of_raw.replace("Z", "+00:00"))
        history = _api_get(
            f"/api/v2/twin/history/{asset_code}",
            params={
                "start": (as_of - timedelta(hours=24)).isoformat(),
                "end": as_of.isoformat(),
                "limit": 500,
            },
        )
        readings = [
            row for row in history.get("items", [])
            if row.get("time") and row.get("real_power_kw") is not None
        ]
        if readings:
            fig.add_trace(
                go.Scatter(
                    x=[row["time"] for row in readings],
                    y=[row["real_power_kw"] for row in readings],
                    mode="lines+markers",
                    name=f"{asset_code} replayed real power",
                    line={"color": "#1e2761", "width": 2},
                )
            )
        else:
            fig.add_annotation(
                text=f"No real-power readings for {asset_code} in this 24-hour twin window.",
                x=0.5,
                y=0.5,
                xref="paper",
                yref="paper",
                showarrow=False,
            )
        mode = str(state.get("source_mode", "unknown"))
        fig.update_layout(
            title=(
                f"Digital-twin live stream — {asset_code} (24 hours)"
                if mode == "live"
                else f"Digital-twin replay — {asset_code} (24 hours)"
            ),
            xaxis_title="Twin source time (UTC)",
            yaxis_title="Real power (kW)",
            height=320,
        )
        latest_power = state.get("real_power_kw")
        power_text = f"{float(latest_power):.2f} kW" if latest_power is not None else "not reported"
        status = (
            f"**Twin {mode}:** `{asset_code}` | **Mode:** `{mode}` | "
            f"**State as of:** `{as_of_raw}` | **Latest power:** `{power_text}` | "
            f"**24h readings:** `{len(readings)}`"
        )
        return status, fig
    except (httpx.HTTPError, ValueError, TypeError, KeyError) as exc:
        fig.update_layout(
            title="Digital-twin replay unavailable",
            annotations=[
                dict(
                    text=str(exc),
                    x=0.5,
                    y=0.5,
                    xref="paper",
                    yref="paper",
                    showarrow=False,
                )
            ],
        )
        return f"**Twin replay unavailable:** `{exc}`", fig


def refresh_twin_forecast(
    asset_code: str = "PH-01-MAIN-VCB",
    target_date: str | None = None,
    timezone_name: str = "Asia/Kolkata",
) -> tuple[str, go.Figure]:
    """Render a requested calendar-day forecast without changing twin state."""
    fig = go.Figure()
    try:
        requested_date = date.fromisoformat(target_date.strip()) if (target_date and target_date.strip()) else (
            datetime.now(ZoneInfo(timezone_name)).date() + timedelta(days=1)
        )
        try:
            payload = _api_get(
                f"/api/v2/twin/forecast/{asset_code}",
                params={
                    "target_date": requested_date.isoformat(),
                    "timezone": timezone_name,
                },
            )
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 422:
                raise
            st = _api_get(f"/api/v2/twin/state/{asset_code}")
            as_of_raw = st.get("as_of_time") if isinstance(st, dict) else None
            payload = None
            if isinstance(as_of_raw, str):
                as_of_local = datetime.fromisoformat(
                    as_of_raw.replace("Z", "+00:00")
                ).astimezone(ZoneInfo(timezone_name))
                requested_date = as_of_local.date() + timedelta(days=1)
                try:
                    payload = _api_get(
                        f"/api/v2/twin/forecast/{asset_code}",
                        params={
                            "target_date": requested_date.isoformat(),
                            "timezone": timezone_name,
                        },
                    )
                except httpx.HTTPStatusError as retry_exc:
                    if retry_exc.response.status_code != 422:
                        raise
            if payload is None:
                payload = _api_get(f"/api/v2/twin/forecast/{asset_code}")
        if not isinstance(payload, dict) or not isinstance(payload.get("forecast"), list):
            raise ValueError("Twin forecast response must contain a forecast list.")
        points = payload["forecast"]
        if not points:
            raise ValueError("Twin forecast returned no points.")
        if not all(
            isinstance(point, dict)
            and point.get("time")
            and point.get("predicted_real_power_kw") is not None
            for point in points
        ):
            raise ValueError("Twin forecast contains incomplete points.")

        times = [point["time"] for point in points]
        predictions = [float(point["predicted_real_power_kw"]) for point in points]
        lower = [point.get("lower_80_kw") for point in points]
        upper = [point.get("upper_80_kw") for point in points]
        if all(value is not None for value in lower + upper):
            fig.add_trace(
                go.Scatter(
                    x=times,
                    y=[float(value) for value in lower],
                    mode="lines",
                    line={"width": 0},
                    showlegend=False,
                    hoverinfo="skip",
                    name="Lower 80% interval",
                )
            )
            fig.add_trace(
                go.Scatter(
                    x=times,
                    y=[float(value) for value in upper],
                    mode="lines",
                    line={"width": 0},
                    fill="tonexty",
                    fillcolor="rgba(37, 99, 235, 0.16)",
                    name="80% validation interval",
                    hovertemplate="Upper bound: %{y:.1f} kW<extra></extra>",
                )
            )
        fig.add_trace(
            go.Scatter(
                x=times,
                y=predictions,
                mode="lines+markers",
                name="Forecast real power",
                line={"color": "#2563eb", "width": 2},
                hovertemplate="%{x}<br>Forecast: %{y:.1f} kW<extra></extra>",
            )
        )
        target_day_label = payload.get("target_date") or (
            f"next {payload.get('horizon_hours', 24)}h"
        )
        fig.update_layout(
            title=f"Full-history real-power forecast — {asset_code} ({target_day_label})",
            xaxis_title=f"Forecast valid time ({timezone_name})",
            yaxis_title="Real power (kW)",
            height=320,
        )

        validation = payload.get("validation")
        if not isinstance(validation, dict):
            raise ValueError("Twin forecast response is missing validation metrics.")
        if validation.get("points"):
            days_val = validation.get("backtest_days") or validation.get("days")
            daily_mae = validation.get("daily_energy_mae_kwh")
            daily_mae_part = (
                f" | **Daily energy MAE:** `{daily_mae} kWh`"
                if daily_mae is not None
                else ""
            )
            status_val = validation.get("status") or validation.get("method")
            validation_text = (
                f"**Matching-horizon backtest:** `{days_val}` days / "
                f"`{validation.get('points')}` intervals | **MAE:** `{validation.get('mae_kw')} kW` "
                f"| **Baseline MAE:** `{validation.get('baseline_mae_kw')} kW`"
                f"{daily_mae_part}"
                f" | **Status:** `{status_val}`"
            )
        else:
            validation_text = (
                "**Matching-horizon backtest:** no matching holdout dates in available history; "
                "accuracy at this lead time is unverified."
            )
        if payload.get("target_date") is not None:
            status_text = (
                f"**Model:** `{payload.get('model_name')}` | **Requested date:** "
                f"`{payload.get('target_date')}` ({payload.get('timezone')}) | "
                f"**Lead:** `{payload.get('lead_days')} days` | "
                f"**Source cutoff:** `{payload.get('source_as_of')}` | "
                f"**History:** `{payload.get('data_start')}` to `{payload.get('data_end')}` "
                f"(`{payload.get('training_points')}` readings)\n\n"
                f"**Predicted daily energy:** `{payload.get('daily_energy_kwh')} kWh`"
            )
        else:
            status_text = (
                f"**Model:** `{payload.get('model_name')}` | **Horizon:** "
                f"`{payload.get('horizon_hours', 24)}h` | "
                f"**Source cutoff:** `{payload.get('source_as_of')}` "
                f"(`{payload.get('training_points')}` readings)"
            )
        lower_daily = payload.get("daily_energy_lower_80_kwh")
        upper_daily = payload.get("daily_energy_upper_80_kwh")
        if lower_daily is not None and upper_daily is not None:
            status_text += f" (validation interval: `{lower_daily}`–`{upper_daily}` kWh)"
        status_text += f"\n\n{validation_text}"
        if payload.get("stale_input"):
            status_text += (
                f"\n\n> **Stale input:** twin data ends at `{payload.get('data_end')}`. "
                "This date forecast is based on historical calendar analogs, not current conditions; "
                "do not treat it as a reliable operational forecast."
            )
        else:
            status_text += (
                "\n\n> Experimental advisory forecast from the full available twin history; "
                "predictions are not written into twin state."
            )
        return status_text, fig
    except (httpx.HTTPError, ValueError, TypeError, KeyError) as exc:
        fig.update_layout(
            title="Twin forecast unavailable",
            annotations=[
                dict(
                    text=str(exc),
                    x=0.5,
                    y=0.5,
                    xref="paper",
                    yref="paper",
                    showarrow=False,
                )
            ],
        )
        return f"**Twin forecast unavailable:** `{exc}`", fig


def load_asset_workbench(asset_code: str, start_iso: str, end_iso: str) -> tuple[go.Figure, pd.DataFrame, pd.DataFrame, str]:
    """Load replicated history vs p50 expected, checks, and episodes for an asset."""
    empty_fig = go.Figure()
    try:
        hist = _api_get(
            f"/api/v2/twin/history/{asset_code}",
            params={"start": start_iso, "end": end_iso, "limit": 500},
        )
        items = hist.get("items") or []
        hdf = pd.DataFrame(items)
        fig = go.Figure()
        if not hdf.empty:
            fig.add_trace(go.Scatter(x=hdf["time"], y=hdf["real_power_kw"], name="Observed Power (kW)"))
            if "expected_real_power_kw" in hdf.columns:
                fig.add_trace(
                    go.Scatter(
                        x=hdf["time"], y=hdf["expected_real_power_kw"],
                        name="Expected p50 (kW)", line={"dash": "dash"},
                    )
                )
        fig.update_layout(title=f"{asset_code} — Observed vs Expected Power", height=320)

        chks = _api_get(
            "/api/v2/twin/checks",
            params={"asset_code": asset_code, "start": start_iso, "end": end_iso, "limit": 100},
        )
        ep = _api_get(
            "/api/v2/twin/anomalies",
            params={"asset_code": asset_code, "limit": 50},
        )
        ep_df = pd.DataFrame(ep)
        top_msg = "Select an anomaly row to populate its ID, then click **Inspect Episode** or **Queue GrCF Explanation**."
        return fig, pd.DataFrame(chks), ep_df, top_msg
    except Exception as exc:
        return empty_fig, pd.DataFrame(), pd.DataFrame(), f"Workbench error: {exc}"


def episode_id_from_selection(episodes: pd.DataFrame, event: gr.SelectData) -> int | None:
    """Return the anomaly ID for the selected episode-table row."""
    if episodes.empty or "anomaly_id" not in episodes.columns:
        return None
    row_index = event.index[0] if isinstance(event.index, tuple) else event.index
    if row_index < 0 or row_index >= len(episodes):
        return None
    anomaly_id = episodes.iloc[row_index]["anomaly_id"]
    if pd.isna(anomaly_id):
        return None
    return int(anomaly_id)


def inspect_episode(anomaly_id: int | float | None, trigger_explain: bool = False) -> tuple[go.Figure, str]:
    """Load episode observed-vs-counterfactual overlay and GridReason alert (optionally queue GrCF)."""
    empty_fig = go.Figure()
    if anomaly_id is None:
        return empty_fig, "Enter a valid numeric anomaly_id."
    aid = int(anomaly_id)
    try:
        if trigger_explain:
            _api_post(f"/api/v2/twin/anomalies/{aid}/explain")
        detail = _api_get(f"/api/v2/twin/anomalies/{aid}")
        obs = (detail.get("observed_window") or {}).get("values")
        cf_raw = detail.get("counterfactual_data")
        cf = cf_raw.get("values") if isinstance(cf_raw, dict) else cf_raw

        fig = go.Figure()
        if obs:
            fig.add_trace(go.Scatter(y=[row[0] for row in obs], name="Observed real_power_kw"))
        if cf:
            fig.add_trace(
                go.Scatter(
                    y=[row[0] for row in cf],
                    name="GrCF Counterfactual real_power_kw",
                    line={"dash": "dash"},
                )
            )
        fig.update_layout(title=f"Episode #{aid} ({detail.get('asset_code')}) — Observed vs Counterfactual", height=280)

        events = detail.get("linked_operational_events") or []
        ev_text = ", ".join(str(e.get("alarm_name") or e.get("event_type") or e.get("event_class")) for e in events) or "None"
        md = (
            f"**Status:** `{detail.get('explanation_status')}` | **Severity:** `{detail.get('severity')}` | "
            f"**Peak Residual:** `{detail.get('peak_residual_kw')}` kW\n\n"
            f"**GridReason Alert:** {detail.get('natural_language_explanation') or 'Pending async GrCF worker'}\n\n"
            f"**Linked Operational Events:** {ev_text}"
        )
        return fig, md
    except Exception as exc:
        return empty_fig, f"Episode lookup failed: {exc}"


def run_pf_whatif_ui(asset_code: str, start_iso: str, end_iso: str, target_pf: float) -> tuple[str, go.Figure]:
    """Call stateless PF correction endpoint and render advisory result."""
    try:
        res = _api_post(
            "/api/v2/twin/whatif/pf-correction",
            {
                "asset_code": asset_code,
                "start": start_iso,
                "end": end_iso,
                "target_pf": float(target_pf),
            },
        )
        s = res.get("summary") or {}
        md = (
            f"**Advisory Only (`advisory={res.get('advisory')}`, `persisted={res.get('persisted')}`)**\n\n"
            f"- Intervals included: `{s.get('included_intervals')}` / `{s.get('total_intervals')}` "
            f"(excluded NULL/non-lagging: `{s.get('excluded_intervals')}`)\n"
            f"- Peak kVA: `{s.get('peak_kva_before')}` → `{s.get('peak_kva_after')}` kVA\n"
            f"- Required compensation: peak `{s.get('peak_required_kvar')}` kvar | mean `{s.get('mean_required_kvar')}` kvar"
        )
        sdf = pd.DataFrame(res.get("series") or [])
        fig = go.Figure()
        if not sdf.empty:
            fig.add_trace(go.Scatter(x=sdf["time"], y=sdf["apparent_power_before_kva"], name="kVA Before"))
            fig.add_trace(go.Scatter(x=sdf["time"], y=sdf["apparent_power_after_kva"], name=f"kVA After (PF={target_pf:.2f})"))
        fig.update_layout(title=f"PF Correction What-If ({asset_code}, Advisory Only)", height=280)
        return md, fig
    except Exception as exc:
        return f"PF what-if error: {exc}", go.Figure()


def start_replay_ui(start_iso: str, end_iso: str, speed: float) -> str:
    try:
        res = _api_post("/api/v2/twin/sync/start", {"start": start_iso, "end": end_iso, "speed": float(speed)})
        return f"Started replay: `sync_run_id={res.get('sync_run_id')}` (speed={res.get('speed')}x)"
    except Exception as exc:
        return f"Start replay error: {exc}"


def stop_replay_ui() -> str:
    try:
        res = _api_post("/api/v2/twin/sync/stop")
        return f"Stop signal sent: `{res}`"
    except Exception as exc:
        return f"Stop replay error: {exc}"


def start_live_twin_ui(interval_sec: float = 5.0) -> str:
    try:
        res = _api_post(
            "/api/v2/twin/live/start",
            {"interval_sec": max(0.5, float(interval_sec or 5.0)), "max_ticks": 0},
        )
        return (
            f"**Live Twin Active:** `sync_run_id={res.get('sync_run_id')}` "
            f"| interval=`{res.get('interval_sec')}s` | mode=`live`"
        )
    except httpx.HTTPStatusError as exc:
        detail = ""
        try:
            detail = str(exc.response.json().get("detail") or "")
        except Exception:
            detail = str(exc)
        if exc.response.status_code == 409:
            try:
                st = _api_get("/api/v2/twin/live/status")
                if st.get("status") == "running":
                    return (
                        f"**Live Twin Already Running:** ticks_ingested=`{st.get('ticks_ingested', 0)}` "
                        f"| last_tick=`{st.get('last_tick_time') or 'starting'}`"
                    )
            except Exception:
                pass
            return f"**Start blocked (409):** {detail}"
        return f"Start live twin error ({exc.response.status_code}): {detail}"
    except Exception as exc:
        return f"Start live twin error: {exc}"


def stop_live_twin_ui() -> str:
    try:
        res = _api_post("/api/v2/twin/live/stop")
        return (
            f"**Live Twin Stopped:** ticks_ingested=`{res.get('ticks_ingested', 0)}` "
            f"| episodes=`{res.get('episodes_detected', 0)}`"
        )
    except Exception as exc:
        return f"Stop live twin error: {exc}"


def process_grcf_jobs_ui() -> str:
    try:
        with httpx.Client(timeout=60.0, trust_env=False) as client:
            resp = client.post(f"{API_BASE}/api/v2/twin/jobs/process", params={"max_jobs": 5})
            resp.raise_for_status()
            res = resp.json()
        return (
            f"**GrCF Job Worker:** processed=`{res.get('processed', 0)}` "
            f"| done=`{res.get('done', 0)}` | failed=`{res.get('failed', 0)}`"
        )
    except Exception as exc:
        return f"GrCF job processing error: {exc}"


def triage_anomaly_ui(anomaly_id: int | float | None, new_status: str) -> str:
    if anomaly_id is None:
        return "Select an anomaly episode first."
    aid = int(anomaly_id)
    try:
        url = f"{API_BASE}/api/v2/twin/anomalies/{aid}/status"
        with httpx.Client(timeout=TIMEOUT_S, trust_env=False) as client:
            resp = client.patch(url, json={"status": new_status})
            resp.raise_for_status()
            res = resp.json()
        return f"**Episode #{aid} updated:** status=`{res.get('status')}` ({res.get('asset_code')})"
    except Exception as exc:
        return f"Triage update failed: {exc}"


def refresh_operational_monitoring_ui() -> tuple[str, pd.DataFrame]:
    """Fetch operational SLA, quality flags, job backlog, and connector status."""
    try:
        mon = _api_get("/api/v2/twin/monitoring")
        conn = mon.get("connector") or {}
        alerts = mon.get("alerts") or []
        alert_str = " | ".join(str(a) for a in alerts) if alerts else "None"
        summary_md = (
            f"**Overall Health:** `{mon.get('overall_health', 'unknown')}` | "
            f"**Assets Active:** `{mon.get('assets_active', 0)}/{mon.get('assets_total', 0)}` | "
            f"**Stale (>1h):** `{mon.get('assets_stale', 0)}` | "
            f"**Recent Checks (warn/fail):** `{mon.get('recent_checks_warn', 0)}/{mon.get('recent_checks_fail', 0)}`\n\n"
            f"**Jobs (queued/done/failed):** `{mon.get('jobs_queued', 0)}/{mon.get('jobs_done', 0)}/{mon.get('jobs_failed', 0)}` | "
            f"**Anomalies (new/ack/res):** `{mon.get('anomalies_new', 0)}/{mon.get('anomalies_acknowledged', 0)}/{mon.get('anomalies_resolved', 0)}`\n\n"
            f"**SCADA Connector:** `{conn.get('status', 'stopped')}` ({conn.get('connector_type', 'none')}) | "
            f"**Alerts:** {alert_str}"
        )
        per_asset = pd.DataFrame(mon.get("per_asset_health") or [])
        return summary_md, per_asset
    except Exception as exc:
        return f"**Monitoring unavailable:** `{exc}`", pd.DataFrame()


def start_connector_ui(connector_type: str, target_val: str, poll_sec: float) -> str:
    cfg: dict[str, Any] = {}
    if connector_type == "csv_drop":
        cfg = {"drop_dir": target_val.strip() or "data/live_drop", "default_tz": "IST"}
    elif connector_type == "http_poll":
        cfg = {"url": target_val.strip(), "default_tz": "UTC"}
    elif connector_type == "modbus_tcp":
        host_port = (target_val or "127.0.0.1:502").split(":")
        cfg = {"host": host_port[0], "port": int(host_port[1]) if len(host_port) > 1 else 502, "registers": []}
    try:
        res = _api_post(
            "/api/v2/twin/connector/start",
            {"connector_type": connector_type, "poll_interval_sec": max(1.0, float(poll_sec or 15.0)), "config": cfg},
        )
        return f"**Connector started:** `{res.get('connector_type')}` -> `{res.get('target')}`"
    except Exception as exc:
        return f"Connector start error: {exc}"


def stop_connector_ui() -> str:
    try:
        res = _api_post("/api/v2/twin/connector/stop")
        return f"**Connector stopped:** ticks_ingested=`{res.get('ticks_ingested', 0)}`"
    except Exception as exc:
        return f"Connector stop error: {exc}"


def _load_workbench_and_preview(
    asset_code: str, start_iso: str, end_iso: str
) -> tuple[go.Figure, pd.DataFrame, pd.DataFrame, int | None, go.Figure, str]:
    """Load workbench data and auto-preview the newest anomaly episode."""
    wb_fig, chk_df, ep_df, ep_msg = load_asset_workbench(asset_code, start_iso, end_iso)
    if not ep_df.empty and "anomaly_id" in ep_df.columns and not pd.isna(ep_df.iloc[0]["anomaly_id"]):
        first_aid = int(ep_df.iloc[0]["anomaly_id"])
        ep_fig, ep_detail_md = inspect_episode(first_aid, False)
        return wb_fig, chk_df, ep_df, first_aid, ep_fig, ep_detail_md
    return wb_fig, chk_df, ep_df, None, go.Figure(), ep_msg


def build_twin_tab_contents(blocks: gr.Blocks | None = None) -> None:
    """Populate the Gradio 'Twin' tab inside an active ``gr.Tab`` context."""
    gr.Markdown(
        "## Powerhouse 1 Digital Twin (Live & Replay Operations)\n"
        "_Nine in-scope sources monitored with real-time checks, hour-of-week baselines, "
        "energy balance, cached CAFA detection, and async GrCF/GridReason explanations. "
        "Edges remain dashed until physically verified; node colours show status only._"
    )
    with gr.Row():
        live_interval = gr.Number(label="Live Tick Interval (sec)", value=5.0)
        btn_live_start = gr.Button("Start Live Twin", variant="primary")
        btn_live_stop = gr.Button("Stop Live Twin")
        btn_process_jobs = gr.Button("Process Queued GrCF Jobs")
        btn_refresh = gr.Button("Refresh Twin")

    with gr.Accordion("Historical Replay Controls (Deterministic Verification)", open=False):
        with gr.Row():
            replay_start = gr.Textbox(label="Replay Start (UTC)", value="2025-12-30T00:00:00Z")
            replay_end = gr.Textbox(label="Replay End (UTC)", value="2026-01-31T11:00:00Z")
            replay_speed = gr.Number(label="Speed (0=max, e.g. 5000)", value=5000.0)
            btn_start = gr.Button("Start Replay")
            btn_stop = gr.Button("Stop Replay")

    sync_status_md = gr.Markdown("Click **Start Live Twin**, **Refresh Twin**, or **Start Replay**.")
    sld_plot = gr.Plot(label="Single-Line Diagram")
    state_table = gr.Dataframe(label="Live Twin State (9 In-Scope Sources)")

    with gr.Accordion("Real-power forecast (experimental)", open=True):
        gr.Markdown(
            "Uses the complete available twin history to build a weekly and annual calendar-analog "
            "profile for a requested local date (up to 365 days after the latest reading). "
            "Reports predicted daily energy and a matching-horizon backtest when history permits. "
            "It is separate from simulator data and never writes predictions into twin state."
        )
        with gr.Row():
            forecast_asset = gr.Dropdown(
                choices=list(IN_SCOPE_ASSET_CODES),
                value="PH-01-MAIN-VCB",
                label="Forecast asset",
            )
            default_forecast_date = (
                datetime.now(ZoneInfo("Asia/Kolkata")).date() + timedelta(days=1)
            ).isoformat()
            forecast_date = gr.Textbox(
                value=default_forecast_date,
                label="Target date (Asia/Kolkata, YYYY-MM-DD)",
            )
            forecast_btn = gr.Button("Generate forecast")
        forecast_status = gr.Markdown("Generate a forecast to see its source cutoff and backtest metrics.")
        forecast_plot = gr.Plot(label="Experimental twin real-power forecast")

    with gr.Accordion("Asset Workbench (Expected Band, Checks, GrCF/GridReason)", open=True):
        with gr.Row():
            wb_asset = gr.Dropdown(choices=list(IN_SCOPE_ASSET_CODES), value="PH-01-A", label="Asset Code")
            wb_start = gr.Textbox(value="2025-10-01T00:00:00Z", label="Window Start (UTC)")
            wb_end = gr.Textbox(value="2025-10-15T00:00:00Z", label="Window End (UTC)")
            btn_wb = gr.Button("Load Asset Workbench")
        wb_plot = gr.Plot(label="Actual vs Expected Baseline")
        with gr.Row():
            wb_checks = gr.Dataframe(label="Quality / Physics Checks")
            wb_episodes = gr.Dataframe(label="Anomaly Episodes")
        with gr.Row():
            ep_id_input = gr.Number(label="Episode anomaly_id", value=None, precision=0)
            btn_ep_view = gr.Button("Inspect Episode")
            btn_ep_explain = gr.Button("Queue GrCF Explanation")
            btn_ep_ack = gr.Button("Acknowledge")
            btn_ep_resolve = gr.Button("Resolve")
        ep_md = gr.Markdown("Load the workbench, then select an episode row to populate its ID.")
        ep_plot = gr.Plot(label="Observed vs GrCF Counterfactual")

    with gr.Accordion("Energy Balance (MAIN_VCB vs Blocks)", open=False):
        eb_plot = gr.Plot(label="System Energy Balance Hypotheses")

    with gr.Accordion("Advisory PF Correction What-If (Stateless)", open=False):
        with gr.Row():
            pf_asset = gr.Dropdown(choices=list(IN_SCOPE_ASSET_CODES), value="PH-01-A", label="Asset")
            pf_start = gr.Textbox(value="2025-05-01T00:00:00Z", label="Start (UTC)")
            pf_end = gr.Textbox(value="2025-05-02T00:00:00Z", label="End (UTC)")
            pf_target = gr.Slider(minimum=0.70, maximum=1.00, step=0.01, value=0.95, label="Target PF")
            btn_pf = gr.Button("Run PF What-If")
        pf_md = gr.Markdown("Advisory capacitor sizing calculation.")
        pf_plot = gr.Plot(label="Apparent Power Before vs After (kVA)")

    with gr.Accordion("CAFA Stratified Audit & Injected-Fault Benchmark", open=False):
        gr.Markdown(
            "> **Note:** Internal injected-fault validation on KCT Powerhouse 1 data. "
            "Not comparable to the POC's F1 = 0.9524. Injected faults are easier than real faults; "
            "results are likely optimistic and depend on chosen magnitudes."
        )
        audit_table = gr.Dataframe(label="cafa_audit_results")

    with gr.Accordion("Operational Monitoring & Real Telemetry Connector", open=False):
        with gr.Row():
            conn_type = gr.Dropdown(
                choices=["csv_drop", "http_poll", "modbus_tcp"],
                value="csv_drop",
                label="Connector Type",
            )
            conn_target = gr.Textbox(
                value="data/live_drop",
                label="Drop Folder / Endpoint URL / Host:Port",
            )
            conn_poll = gr.Number(value=15.0, label="Poll Interval (sec)")
            btn_conn_start = gr.Button("Start Connector")
            btn_conn_stop = gr.Button("Stop Connector")
            btn_mon_refresh = gr.Button("Refresh Monitoring")
        mon_status_md = gr.Markdown("Click **Refresh Monitoring** to inspect asset SLAs, check rates, and connector status.")
        mon_table = gr.Dataframe(label="Operational Asset Health")

    btn_refresh.click(
        fn=refresh_twin_overview,
        inputs=[],
        outputs=[sld_plot, state_table, sync_status_md, eb_plot, audit_table],
    )
    btn_refresh.click(
        fn=refresh_twin_forecast,
        inputs=[forecast_asset, forecast_date],
        outputs=[forecast_status, forecast_plot],
    )
    forecast_btn.click(
        fn=refresh_twin_forecast,
        inputs=[forecast_asset, forecast_date],
        outputs=[forecast_status, forecast_plot],
    )
    btn_start.click(fn=start_replay_ui, inputs=[replay_start, replay_end, replay_speed], outputs=[sync_status_md])
    btn_stop.click(fn=stop_replay_ui, inputs=[], outputs=[sync_status_md])
    btn_live_start.click(fn=start_live_twin_ui, inputs=[live_interval], outputs=[sync_status_md])
    btn_live_stop.click(fn=stop_live_twin_ui, inputs=[], outputs=[sync_status_md])
    btn_process_jobs.click(fn=process_grcf_jobs_ui, inputs=[], outputs=[sync_status_md])
    btn_wb.click(
        fn=_load_workbench_and_preview,
        inputs=[wb_asset, wb_start, wb_end],
        outputs=[wb_plot, wb_checks, wb_episodes, ep_id_input, ep_plot, ep_md],
    )
    wb_episodes.select(
        fn=episode_id_from_selection,
        inputs=[wb_episodes],
        outputs=[ep_id_input],
    )
    btn_ep_view.click(fn=lambda aid: inspect_episode(aid, False), inputs=[ep_id_input], outputs=[ep_plot, ep_md])
    btn_ep_explain.click(fn=lambda aid: inspect_episode(aid, True), inputs=[ep_id_input], outputs=[ep_plot, ep_md])
    btn_ep_ack.click(fn=lambda aid: triage_anomaly_ui(aid, "acknowledged"), inputs=[ep_id_input], outputs=[ep_md])
    btn_ep_resolve.click(fn=lambda aid: triage_anomaly_ui(aid, "resolved"), inputs=[ep_id_input], outputs=[ep_md])
    btn_pf.click(fn=run_pf_whatif_ui, inputs=[pf_asset, pf_start, pf_end, pf_target], outputs=[pf_md, pf_plot])
    btn_mon_refresh.click(fn=refresh_operational_monitoring_ui, inputs=[], outputs=[mon_status_md, mon_table])
    btn_conn_start.click(fn=start_connector_ui, inputs=[conn_type, conn_target, conn_poll], outputs=[mon_status_md])
    btn_conn_stop.click(fn=stop_connector_ui, inputs=[], outputs=[mon_status_md])
    target_blocks = blocks or gr.context.Context.root_block
    if target_blocks is not None:
        target_blocks.load(
            fn=refresh_operational_monitoring_ui,
            inputs=[],
            outputs=[mon_status_md, mon_table],
        )
        target_blocks.load(
            fn=refresh_twin_overview,
            inputs=[],
            outputs=[sld_plot, state_table, sync_status_md, eb_plot, audit_table],
        )
        target_blocks.load(
            fn=refresh_twin_forecast,
            inputs=[forecast_asset, forecast_date],
            outputs=[forecast_status, forecast_plot],
        )
        target_blocks.load(
            fn=_load_workbench_and_preview,
            inputs=[wb_asset, wb_start, wb_end],
            outputs=[wb_plot, wb_checks, wb_episodes, ep_id_input, ep_plot, ep_md],
        )
        target_blocks.load(
            fn=run_pf_whatif_ui,
            inputs=[pf_asset, pf_start, pf_end, pf_target],
            outputs=[pf_md, pf_plot],
        )
    live_timer = gr.Timer(value=2.5)
    live_timer.tick(
        fn=refresh_twin_overview,
        inputs=[],
        outputs=[sld_plot, state_table, sync_status_md, eb_plot, audit_table],
    )
