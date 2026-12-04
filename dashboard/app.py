"""ENTWINE Digital Twin — Judge-Ready Explainable Dashboard.

This dashboard is designed to present the full ENTWINE intelligence pipeline
to a technical audience. It answers three core questions:
  WHAT  was detected? — Alert summary + deviation KPI cards
  HOW   was it found? — Step-by-step methodology explainer
  PROOF — show the data: interactive Plotly charts + comparison table
"""

from __future__ import annotations

import json
import os
import re
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Final, TypedDict
from uuid import uuid4

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

# Ensure local API and Ollama requests are not routed through system proxies.
for _proxy_var in ("NO_PROXY", "no_proxy"):
    _proxy_hosts = [
        host.strip()
        for host in os.environ.get(_proxy_var, "").split(",")
        if host.strip()
    ]
    for _local_host in ("127.0.0.1", "localhost"):
        if _local_host not in _proxy_hosts:
            _proxy_hosts.append(_local_host)
    os.environ[_proxy_var] = ",".join(_proxy_hosts)

import gradio as gr
import httpx
import plotly.graph_objects as go
from plotly.subplots import make_subplots

from dashboard.twin_view import (
    build_twin_tab_contents,
    refresh_twin_history_panel,
    refresh_twin_overview,
    start_live_twin_ui,
    stop_live_twin_ui,
)
from interrogation.ollama_chat import (
    OLLAMA_MODEL,
    OllamaChatError,
    answer_question,
    check_ollama_status,
    fetch_twin_api_context,
)
from validation.sim_pipeline import run_full_sim_pipeline
from validation.live_meter_simulation import (
    build_validation_figure,
    format_validation_report,
    run_live_validation,
    simulate_live_meter,
    validation_table,
)

# ── Constants ─────────────────────────────────────────────────────────────────

API_BASE: Final[str] = "http://127.0.0.1:8000"
METER: Final[str] = "PH-A-MAIN"
TWIN_ANALYSIS_ASSET: Final[str] = "PH-01-A"
REQUEST_TIMEOUT: Final[float] = 10.0

# Counterfactual tensor column names (from models/grcf_explainer.py FEATURE_COLUMNS)
FEATURE_NAMES: Final[tuple[str, ...]] = (
    "Real Power (kW)",
    "Is Gap",
    "Is Holiday",
    "Is Weekend",
    "Is Work Hour",
    "Apparent Power (kVA)",
    "Current Avg (A)",
    "Frequency (Hz)",
    "Power Factor (%)",
    "Voltage L-L Avg (V)",
)

FEATURE_UNITS: Final[dict[str, str]] = {
    "Real Power (kW)": "kW",
    "Apparent Power (kVA)": "kVA",
    "Current Avg (A)": "A",
    "Frequency (Hz)": "Hz",
    "Power Factor (%)": "%",
    "Voltage L-L Avg (V)": "V",
    "Is Gap": "",
    "Is Holiday": "",
    "Is Weekend": "",
    "Is Work Hour": "",
}

# Colour palette
NAVY: Final[str] = "#1e2761"
DEEP: Final[str] = "#141b4d"
AMBER: Final[str] = "#f4a300"
RED: Final[str] = "#d64545"
GREEN: Final[str] = "#1f9d6b"
TEAL: Final[str] = "#0e8e8e"
SLATE: Final[str] = "#5b6584"
BG: Final[str] = "#f5f7fb"

# ── Data types ────────────────────────────────────────────────────────────────

class AnomalyPayload(TypedDict, total=False):
    time: str
    peak_time: str | None
    anomaly_id: int
    asset_code: str
    detector_type: str
    counterfactual_data: list[list[float]]
    natural_language_explanation: str | None

class WindowPoint(TypedDict, total=False):
    time: str
    real_power_kw: float | None
    power_factor_pct: float | None
    current_avg_a: float | None
    voltage_ln_avg_v: float | None
    frequency_hz: float | None
    apparent_power_kva: float | None


class MonthlyPoint(TypedDict, total=False):
    """Shape of a monthly telemetry summary returned by FastAPI."""

    month: str
    average_real_power_kw: float | None
    average_power_factor_pct: float | None


@dataclass
class DashboardState:
    event: AnomalyPayload | None = None
    window: list[WindowPoint] = field(default_factory=list)
    monthly: list[MonthlyPoint] = field(default_factory=list)
    error: str | None = None

    @property
    def anomaly_time(self) -> str:
        if self.event:
            return self.event.get("peak_time") or self.event.get("time", "Unknown")
        return "Unknown"

    @property
    def tensor(self) -> list[list[float]]:
        if not self.event:
            return []
        raw = self.event.get("counterfactual_data")
        if isinstance(raw, dict):
            values = raw.get("values")
            return values if isinstance(values, list) else []
        if isinstance(raw, list):
            return raw
        return []

    def tensor_value(self, feature_name: str, default_idx: int) -> float | None:
        """Return step-0 value for ``feature_name`` across v1 list and v2 dict payloads."""
        rows = self.tensor
        if not rows or not isinstance(rows[0], (list, tuple)):
            return None
        step0 = rows[0]
        raw = self.event.get("counterfactual_data") if self.event else None
        if isinstance(raw, dict) and isinstance(raw.get("features"), list):
            try:
                idx = raw["features"].index(feature_name)
                return float(step0[idx]) if idx < len(step0) else None
            except ValueError:
                return None
        return float(step0[default_idx]) if default_idx < len(step0) else None

    @property
    def explanation(self) -> str:
        if self.event:
            return self.event.get("natural_language_explanation") or ""
        return ""


# ── Data fetching ─────────────────────────────────────────────────────────────

def fetch_state() -> DashboardState:
    """Fetch anomaly event + telemetry window from FastAPI."""
    try:
        with httpx.Client(timeout=REQUEST_TIMEOUT) as client:
            anomaly_resp = client.get(f"{API_BASE}/api/v1/anomalies/{METER}")
            anomaly_resp.raise_for_status()
            anomalies = anomaly_resp.json()
            if not anomalies:
                return DashboardState(error="No anomaly events found for PH-A-MAIN.")

            window_resp = client.get(
                f"{API_BASE}/api/v1/telemetry/{METER}/anomaly-window",
                params={"hours_before": 24, "hours_after": 24},
            )
            window_data: list[WindowPoint] = []
            if window_resp.status_code == 200:
                window_data = window_resp.json()
            monthly_resp = client.get(
                f"{API_BASE}/api/v1/telemetry/{METER}/monthly",
                params={"months": 24},
            )
            monthly_data: list[MonthlyPoint] = []
            if monthly_resp.status_code == 200:
                monthly_data = monthly_resp.json()

        return DashboardState(
            event=anomalies[0], window=window_data, monthly=monthly_data
        )

    except (httpx.HTTPError, ValueError, TypeError, json.JSONDecodeError) as exc:
        return DashboardState(error=f"Backend request failed: {type(exc).__name__}: {exc}")


def fetch_twin_analysis_state() -> DashboardState:
    """Fetch anomaly-window, monthly, and counterfactual data from the twin v2 API."""
    try:
        with httpx.Client(timeout=REQUEST_TIMEOUT) as client:
            anomalies_response = client.get(
                f"{API_BASE}/api/v2/twin/anomalies",
                params={"asset_code": TWIN_ANALYSIS_ASSET, "limit": 50},
            )
            anomalies_response.raise_for_status()
            anomalies = anomalies_response.json()
            if not isinstance(anomalies, list):
                raise ValueError("Twin anomaly response must be a list.")

            event: AnomalyPayload | None = None
            if anomalies:
                selected = next(
                    (row for row in anomalies if row.get("explanation_status") == "done"),
                    anomalies[0],
                )
                anomaly_id = selected.get("anomaly_id")
                if anomaly_id is None:
                    raise ValueError("Twin anomaly is missing anomaly_id.")
                detail_response = client.get(
                    f"{API_BASE}/api/v2/twin/anomalies/{int(anomaly_id)}"
                )
                detail_response.raise_for_status()
                detail = detail_response.json()
                if not isinstance(detail, dict):
                    raise ValueError("Twin anomaly detail must be an object.")
                event = detail
                anchor_raw = event.get("peak_time") or event.get("time")
            else:
                twin_state_response = client.get(
                    f"{API_BASE}/api/v2/twin/state/{TWIN_ANALYSIS_ASSET}"
                )
                twin_state_response.raise_for_status()
                twin_state = twin_state_response.json()
                if not isinstance(twin_state, dict):
                    raise ValueError("Twin state response must be an object.")
                anchor_raw = twin_state.get("as_of_time")

            if not isinstance(anchor_raw, str):
                raise ValueError("Twin anomaly/state is missing its timestamp.")
            anchor = datetime.fromisoformat(anchor_raw.replace("Z", "+00:00"))
            if anchor.tzinfo is None:
                anchor = anchor.replace(tzinfo=timezone.utc)
            else:
                anchor = anchor.astimezone(timezone.utc)

            history_response = client.get(
                f"{API_BASE}/api/v2/twin/history/{TWIN_ANALYSIS_ASSET}",
                params={
                    "start": (anchor - timedelta(hours=24)).isoformat(),
                    "end": (anchor + timedelta(hours=24)).isoformat(),
                    "limit": 500,
                },
            )
            history_response.raise_for_status()
            history = history_response.json()
            monthly_response = client.get(
                f"{API_BASE}/api/v2/twin/monthly/{TWIN_ANALYSIS_ASSET}",
                params={"months": 24},
            )
            monthly_response.raise_for_status()
            monthly = monthly_response.json()

        if not isinstance(history, dict) or not isinstance(history.get("items"), list):
            raise ValueError("Twin history response must contain an items list.")
        if not isinstance(monthly, list):
            raise ValueError("Twin monthly response must be a list.")
        return DashboardState(
            event=event,
            window=history["items"],
            monthly=monthly,
        )
    except (httpx.HTTPError, ValueError, TypeError, json.JSONDecodeError) as exc:
        return DashboardState(
            error=f"Twin analysis request failed: {type(exc).__name__}: {exc}"
        )


def fetch_simulator_status() -> dict:
    """Fetch the simulator status, including its latest in-memory reading."""
    with httpx.Client(timeout=REQUEST_TIMEOUT) as client:
        response = client.get(f"{API_BASE}/api/v1/simulator/status")
        response.raise_for_status()
    data = response.json()
    if not isinstance(data, dict):
        raise ValueError("Simulator status response must be an object.")
    return data


def format_simulator_status(data: dict) -> str:
    """Format simulator lifecycle counters for the dashboard."""
    latest = data.get("latest_reading")
    if not isinstance(latest, dict):
        latest = {}
    return (
        f"**Simulator:** `{data.get('status', 'unknown')}`  |  "
        f"**Meter:** `{data.get('meter_code', 'PH-A-MAIN')}`  |  "
        f"**Generated:** `{data.get('generated', 0)}`  |  "
        f"**Injected abnormal:** `{data.get('injected_anomalies', 0)}`  |  "
        f"**Latest:** `{latest.get('time', 'none')}`"
    )


def simulator_status_text() -> str:
    """Fetch and format simulator lifecycle counters for the dashboard."""
    try:
        return format_simulator_status(fetch_simulator_status())
    except (httpx.HTTPError, ValueError, TypeError, json.JSONDecodeError) as exc:
        return f"**Simulator unavailable:** `{type(exc).__name__}`"


def start_simulator_dashboard() -> str:
    """Start the default accelerated simulator demonstration."""
    try:
        with httpx.Client(timeout=REQUEST_TIMEOUT) as client:
            response = client.post(
                f"{API_BASE}/api/v1/simulator/start",
                json={
                    "simulation_id": f"validation-ph-a-{uuid4().hex[:12]}",
                    "duration_minutes": 15,
                    "interval_seconds": 1.0,
                    "abnormal_start_minute": 5,
                    "abnormal_duration_minutes": 4,
                    "random_seed": 20261030,
                },
            )
            response.raise_for_status()
        return simulator_status_text()
    except (httpx.HTTPError, ValueError, TypeError, json.JSONDecodeError) as exc:
        return f"**Simulator start failed:** `{type(exc).__name__}`"


def stop_simulator_dashboard() -> str:
    """Stop the simulator while retaining persisted synthetic readings."""
    try:
        with httpx.Client(timeout=REQUEST_TIMEOUT) as client:
            response = client.post(f"{API_BASE}/api/v1/simulator/stop")
            response.raise_for_status()
        return simulator_status_text()
    except (httpx.HTTPError, ValueError, TypeError, json.JSONDecodeError) as exc:
        return f"**Simulator stop failed:** `{type(exc).__name__}`"


# ── Parsing helpers ────────────────────────────────────────────────────────────

def _parse_deviations(explanation: str) -> list[dict]:
    """Extract feature deviation dicts from the GridReason alert string."""
    deviations = []
    # Match patterns like: real_power_kw +14.4271 (+1442714953422.55%)
    pattern = r"(\w+)\s+([+-]?[\d.]+)\s+\(([+-]?[\d.]+)%\)"
    for match in re.finditer(pattern, explanation):
        name, abs_val, pct_val = match.group(1), float(match.group(2)), float(match.group(3))
        deviations.append({
            "name": name,
            "abs_val": abs_val,
            "pct_val": pct_val,
        })
    return deviations


def _friendly_name(col: str) -> str:
    mapping = {
        "real_power_kw": "Real Power (kW)",
        "power_factor_pct": "Power Factor (%)",
        "current_avg_a": "Current Avg (A)",
        "voltage_ln_avg_v": "Voltage L-N Avg (V)",
        "frequency_hz": "Frequency (Hz)",
        "apparent_power_kva": "Apparent Power (kVA)",
        "is_gap": "Signal Gap",
        "is_holiday": "Holiday Flag",
        "is_weekend": "Weekend Flag",
        "is_workhour": "Work-Hour Flag",
    }
    return mapping.get(col, col.replace("_", " ").title())


def _fmt_pct(val: float) -> str:
    """Format a percentage deviation without absurd scientific notation."""
    if abs(val) > 9999:
        return f"{'&#43;' if val > 0 else '&minus;'}&infin;% (near-zero baseline)"
    sign = "&#43;" if val > 0 else ""
    return f"{sign}{val:.1f}%"


def _hourly_average(
    window: list[WindowPoint], value_key: str
) -> tuple[list[str], list[float]]:
    """Aggregate live telemetry values into UTC hourly averages."""
    buckets: dict[str, list[float]] = {}
    for point in window:
        timestamp = point.get("time")
        value = point.get(value_key)  # type: ignore[literal-required]
        if timestamp and value is not None:
            hour = timestamp[:13] + ":00:00Z"
            buckets.setdefault(hour, []).append(float(value))
    times = sorted(buckets)
    return times, [sum(buckets[time]) / len(buckets[time]) for time in times]


# ── Chart builders ─────────────────────────────────────────────────────────────

CHART_LAYOUT = dict(
    paper_bgcolor="white",
    plot_bgcolor="#f8faff",
    font=dict(family="Inter, sans-serif", color=NAVY, size=12),
    margin=dict(l=60, r=30, t=60, b=50),
    legend=dict(orientation="h", yanchor="bottom", y=1.02, xanchor="right", x=1),
    hovermode="x unified",
)


def build_power_chart(state: DashboardState) -> go.Figure:
    """Build the Real Power (kW) time-series with anomaly marker."""
    fig = go.Figure()

    if not state.window:
        fig.update_layout(
            title="Real Power (kW) — No telemetry data",
            annotations=[dict(text="No telemetry data available", x=0.5, y=0.5,
                              xref="paper", yref="paper", showarrow=False,
                              font=dict(size=16, color=SLATE))],
            **CHART_LAYOUT,
        )
        return fig

    times, powers = _hourly_average(state.window, "real_power_kw")

    # ── Historical line ────────────────────────────────────────────────────────
    fig.add_trace(go.Scatter(
        x=times, y=powers, mode="lines",
        name="Observed power",
        line=dict(color=NAVY, width=2),
        fill="tozeroy",
        fillcolor="rgba(30,39,97,0.06)",
        hovertemplate="<b>%{x}</b><br>Real Power: %{y:.2f} kW<extra></extra>",
    ))

    # ── Counterfactual overlay (what GrCF says it should have been) ────────────
    cf_power = state.tensor_value("real_power_kw", 0)
    if cf_power is not None and state.anomaly_time != "Unknown":
        try:
            datetime.fromisoformat(state.anomaly_time.replace("Z", "+00:00"))

            fig.add_trace(go.Scatter(
                x=[state.anomaly_time],
                y=[cf_power],
                mode="markers",
                name=f"GrCF expected ({cf_power:.1f} kW)",
                marker=dict(color=GREEN, size=14, symbol="diamond",
                            line=dict(color="white", width=2)),
                hovertemplate=(
                    "<b>GrCF Counterfactual</b><br>"
                    "Expected: %{y:.2f} kW<br>"
                    "(What the twin predicts normal operation looks like)<extra></extra>"
                ),
            ))

            # Draw expected value line
            fig.add_hline(
                y=cf_power,
                line_dash="dash",
                line_color=GREEN,
                line_width=1.5,
                annotation_text=f"Expected: {cf_power:.1f} kW",
                annotation_font_color=GREEN,
            )
        except (ValueError, IndexError):
            pass

    # ── Anomaly marker ─────────────────────────────────────────────────────────
    if state.anomaly_time != "Unknown":
        # Find the observed value at anomaly time
        anomaly_power = None
        for p in state.window:
            if state.anomaly_time[:16] in (p.get("time", ""))[:16]:
                anomaly_power = p.get("real_power_kw")
                break

        fig.add_vline(
            x=state.anomaly_time,
            line_dash="dot",
            line_color=RED,
            line_width=2.5,
            annotation_text="&#9650; ANOMALY DETECTED",
            annotation_font_color=RED,
            annotation_font_size=12,
        )

        if anomaly_power is not None:
            fig.add_trace(go.Scatter(
                x=[state.anomaly_time],
                y=[anomaly_power],
                mode="markers",
                name=f"Anomaly observed ({anomaly_power:.1f} kW)",
                marker=dict(color=RED, size=16, symbol="circle",
                            line=dict(color="white", width=2)),
                hovertemplate=(
                    "<b>&#9888; Anomaly Detected</b><br>"
                    "Observed: %{y:.2f} kW<br>"
                    "Time: %{x}<extra></extra>"
                ),
            ))

    fig.update_layout(
        **{
            **CHART_LAYOUT,
            "title": dict(
            text="Twin Real Power (kW) — 48h Anomaly Window",
            font=dict(size=15),
            x=0.5,
            y=0.99,
            xanchor="center",
            yanchor="top",
            ),
            "xaxis": dict(title="Time (UTC)", showgrid=True, gridcolor="#e8ecf5"),
            "yaxis": dict(
                title="Real Power (kW)",
                showgrid=True,
                gridcolor="#e8ecf5",
                rangemode="tozero",
            ),
            "margin": {**CHART_LAYOUT["margin"], "t": 110},
            "legend": {
                **CHART_LAYOUT["legend"],
                "orientation": "h",
                "x": 0.5,
                "xanchor": "center",
                "y": 1.04,
                "yanchor": "bottom",
            },
        }
    )
    return fig


def build_monthly_power_chart(state: DashboardState) -> go.Figure:
    """Build a monthly average real-power chart from live telemetry."""
    fig = go.Figure()
    if not state.monthly:
        fig.update_layout(
            title="Monthly Twin Real Power (kW) — No telemetry data",
            annotations=[dict(text="No monthly telemetry data available", x=0.5, y=0.5,
                              xref="paper", yref="paper", showarrow=False,
                              font=dict(size=16, color=SLATE))],
            **CHART_LAYOUT,
        )
        return fig

    monthly = [
        point for point in state.monthly
        if point.get("average_real_power_kw") is not None
        or point.get("average_power_factor_pct") is not None
    ]
    months = [point.get("month", "") for point in monthly]
    power = [point.get("average_real_power_kw") for point in monthly]
    pf = [point.get("average_power_factor_pct") for point in monthly]
    fig.add_trace(go.Bar(
        x=months,
        y=power,
        name="Monthly Average Real Power",
        marker_color=NAVY,
        opacity=0.9,
        hovertemplate="<b>%{x}</b><br>Average: %{y:.2f} kW<extra></extra>",
    ))
    fig.add_trace(go.Scatter(
        x=months,
        y=pf,
        name="Monthly Average Power Factor",
        mode="lines+markers",
        line=dict(color=TEAL, width=2),
        yaxis="y2",
        hovertemplate="<b>%{x}</b><br>Power factor: %{y:.2f}%<extra></extra>",
    ))
    fig.update_layout(
        title=dict(text="Monthly Twin Telemetry Profile", font=dict(size=15)),
        xaxis=dict(title="Month (UTC)", showgrid=False),
        yaxis=dict(title="Average Real Power (kW)", showgrid=True, gridcolor="#e8ecf5"),
        yaxis2=dict(title="Average Power Factor (%)", overlaying="y", side="right", range=[0, 105]),
        **CHART_LAYOUT,
    )
    return fig


def build_pf_chart(state: DashboardState) -> go.Figure:
    """Build the Power Factor (%) time-series with anomaly marker."""
    fig = go.Figure()

    if not state.window:
        fig.update_layout(title="Power Factor (%) — No data", **CHART_LAYOUT)
        return fig

    times, pf_vals = _hourly_average(state.window, "power_factor_pct")

    fig.add_trace(go.Scatter(
        x=times, y=pf_vals, mode="lines",
        name="Twin Power Factor (%)",
        line=dict(color=TEAL, width=2),
        hovertemplate="<b>%{x}</b><br>Power Factor: %{y:.1f}%<extra></extra>",
    ))

    # Healthy PF zone shading (80-100%)
    fig.add_hrect(y0=80, y1=100, fillcolor="rgba(31,157,107,0.06)",
                  line_width=0, annotation_text="Healthy PF Zone (80-100%)",
                  annotation_position="top left",
                  annotation_font=dict(color=GREEN, size=10))

    # Counterfactual expected PF
    cf_pf = state.tensor_value("power_factor_pct", 8)
    if cf_pf is not None:
        fig.add_hline(y=cf_pf, line_dash="dash", line_color=GREEN, line_width=1.5,
                      annotation_text=f"Expected: {cf_pf:.1f}%",
                      annotation_font_color=GREEN)

    if state.anomaly_time != "Unknown":
        fig.add_vline(x=state.anomaly_time, line_dash="dot",
                      line_color=RED, line_width=2.5,
                      annotation_text="&#9650; ANOMALY",
                      annotation_font_color=RED)

    fig.update_layout(
        title=dict(text="Twin Power Factor (%) — 48-Hour Window Around Anomaly", font=dict(size=15)),
        xaxis=dict(title="Time (UTC)", showgrid=True, gridcolor="#e8ecf5"),
        yaxis=dict(title="Power Factor (%)", showgrid=True, gridcolor="#e8ecf5"),
        **CHART_LAYOUT,
    )
    return fig


def build_comparison_chart(state: DashboardState) -> go.Figure:
    """Bar chart comparing observed snapshot vs counterfactual at anomaly time."""
    fig = go.Figure()

    if not state.tensor or not state.window:
        fig.update_layout(title="Twin Observed vs Counterfactual — No data", **CHART_LAYOUT)
        return fig

    tensor = state.tensor
    cf_step = tensor[0]  # First step of counterfactual = anomaly moment

    # Find observed values at anomaly time from telemetry window
    observed_map: dict[str, float | None] = {}
    for p in state.window:
        if state.anomaly_time[:16] in (p.get("time", ""))[:16]:
            observed_map = {
                "Real Power (kW)": p.get("real_power_kw"),
                "Power Factor (%)": p.get("power_factor_pct"),
                "Current Avg (A)": p.get("current_avg_a"),
                "Frequency (Hz)": p.get("frequency_hz"),
                "Apparent Power (kVA)": p.get("apparent_power_kva"),
            }
            break

    # Map counterfactual to same labels
    cf_map = {
        "Real Power (kW)": state.tensor_value("real_power_kw", 0),
        "Apparent Power (kVA)": state.tensor_value("apparent_power_kva", 5),
        "Current Avg (A)": state.tensor_value("current_avg_a", 6),
        "Frequency (Hz)": state.tensor_value("frequency_hz", 7),
        "Power Factor (%)": state.tensor_value("power_factor_pct", 8),
    }

    labels = [l for l, v in cf_map.items() if l in observed_map and v is not None]
    obs_vals = [observed_map.get(l, 0) or 0 for l in labels]
    cf_vals = [cf_map.get(l, 0) or 0 for l in labels]

    fig.add_trace(go.Bar(
        name="Observed (Anomalous)",
        x=labels, y=obs_vals,
        marker_color=RED,
        opacity=0.85,
        hovertemplate="<b>Observed</b><br>%{x}: %{y:.3f}<extra></extra>",
    ))
    fig.add_trace(go.Bar(
        name="GrCF Counterfactual (Expected Normal)",
        x=labels, y=cf_vals,
        marker_color=GREEN,
        opacity=0.85,
        hovertemplate="<b>Counterfactual</b><br>%{x}: %{y:.3f}<extra></extra>",
    ))

    fig.update_layout(
        barmode="group",
        title=dict(text="Twin Observed vs GrCF Counterfactual — Anomaly Snapshot", font=dict(size=15)),
        xaxis=dict(title="Parameter"),
        yaxis=dict(title="Value"),
        **CHART_LAYOUT,
    )
    return fig


# ── HTML builders ─────────────────────────────────────────────────────────────

def build_kpi_strip(state: DashboardState) -> str:
    if state.error:
        return f"""
        <div class="kpi-strip">
            <div class="kpi-card kpi-bad"><div class="kpi-value">OFFLINE</div><div class="kpi-label">Backend connection failed</div></div>
        </div>"""

    ts = state.anomaly_time.replace("T", " ").replace("Z", " UTC")[:19] + " UTC"
    return f"""
    <div class="kpi-strip">
        <div class="kpi-card kpi-live"><div class="kpi-value">&#9679; LIVE</div><div class="kpi-label">FastAPI connected</div></div>
        <div class="kpi-card"><div class="kpi-value">CAFA</div><div class="kpi-label">XGBoost + Isolation Forest</div></div>
        <div class="kpi-card"><div class="kpi-value">GrCF</div><div class="kpi-label">DDPM-LSTM Counterfactual</div></div>
        <div class="kpi-card"><div class="kpi-value">{len(state.tensor)} &times; {len(state.tensor[0]) if state.tensor else 0}</div><div class="kpi-label">Counterfactual tensor</div></div>
        <div class="kpi-card kpi-alert"><div class="kpi-value">&#9888; ANOMALY</div><div class="kpi-label">{ts}</div></div>
    </div>"""


def build_alert_panel(state: DashboardState) -> str:
    if state.error:
        return f"""
        <div class="section-card offline-card">
            <h2>&#9888; Backend Offline</h2>
            <p>Start FastAPI: <code>uvicorn api.main:app --host 127.0.0.1 --port 8000</code></p>
            <p class="muted">{state.error}</p>
        </div>"""

    deviations = _parse_deviations(state.explanation)
    ts = state.anomaly_time.replace("T", " ").replace("Z", " UTC")

    # Build deviation cards
    dev_html = ""
    for d in deviations:
        sign_class = "dev-pos" if d["abs_val"] > 0 else "dev-neg"
        sign_sym = "&#43;" if d["abs_val"] > 0 else ""
        pct_str = _fmt_pct(d["pct_val"])
        dev_html += f"""
        <div class="dev-card {sign_class}">
            <div class="dev-feature">{_friendly_name(d['name'])}</div>
            <div class="dev-value">{sign_sym}{d['abs_val']:.3f}</div>
            <div class="dev-pct">{pct_str}</div>
        </div>"""

    return f"""
    <div class="section-card alert-card">
        <div class="section-badge badge-red">&#9888; ACTIVE ANOMALY DETECTED</div>
        <h2>What Was Detected?</h2>
        <div class="meta-row">
            <span class="meta-chip">&#128337; {ts}</span>
            <span class="meta-chip">&#128204; Meter: PH-A-MAIN</span>
            <span class="meta-chip">&#129302; Detector: CAFA-GrCF</span>
        </div>
        <div class="explanation-box">
            <p>{state.explanation or "No GridReason explanation available."}</p>
        </div>
        <h3>Feature Deviations</h3>
        <p class="muted">Difference between <strong>observed reading</strong> and GrCF-predicted <strong>normal baseline</strong>:</p>
        <div class="dev-strip">{dev_html}</div>
    </div>"""


def build_methodology_panel() -> str:
    return """
    <div class="section-card">
        <div class="section-badge badge-blue">ENTWINE INTELLIGENCE PIPELINE</div>
        <h2>How Was The Anomaly Detected?</h2>
        <p class="muted">The ENTWINE system runs a 4-stage pipeline that detects, explains, and translates energy anomalies in real time:</p>
        <div class="pipeline">

            <div class="pipe-step">
                <div class="pipe-num">01</div>
                <div class="pipe-body">
                    <div class="pipe-title">Historical Telemetry Ingestion</div>
                    <div class="pipe-desc">502,920 rows of 15-minute interval energy readings (Real Power, Current, Voltage, Power Factor, Frequency) from the A Block main meter (PH-A-MAIN) are loaded into TimescaleDB. All timestamps are UTC-normalised.</div>
                    <div class="pipe-tech">15-min intervals &middot; 365 days &middot; TimescaleDB hypertable</div>
                </div>
            </div>

            <div class="pipe-arrow">&#8595;</div>

            <div class="pipe-step">
                <div class="pipe-num pipe-num-amber">02</div>
                <div class="pipe-body">
                    <div class="pipe-title">CAFA — Contextual Anomaly Feature Analysis</div>
                    <div class="pipe-desc">
                        An <strong>XGBoost Regressor</strong> is trained on temporal and lag features (hour, weekday, 15-min lag, 1-hour rolling mean) to predict the <em>expected Real Power</em> for each timestamp. The residual (Actual &minus; Predicted) is then scored by an <strong>Isolation Forest</strong>, which partitions the feature space using random trees. Points that are isolated quickly (short average path length) are flagged as anomalous.
                    </div>
                    <div class="pipe-tech">XGBoost Regressor &middot; Isolation Forest &middot; 1,078 anomaly windows identified</div>
                </div>
            </div>

            <div class="pipe-arrow">&#8595;</div>

            <div class="pipe-step">
                <div class="pipe-num pipe-num-green">03</div>
                <div class="pipe-body">
                    <div class="pipe-title">GrCF — Granger Causal Counterfactual</div>
                    <div class="pipe-desc">
                        For the highest-score anomaly, GrCF generates a <strong>counterfactual trajectory</strong> — what 16 consecutive 15-minute readings would look like if the system had been operating normally. It uses a <strong>DDPM-warm-started LSTM</strong> optimiser guided by three penalty terms:
                        <ul>
                            <li><strong>Reconstruction loss</strong> — stay close to the normal distribution of the mentor denoiser</li>
                            <li><strong>Physics penalty</strong> — enforce S = V &times; I (apparent power identity)</li>
                            <li><strong>Causal penalty</strong> — preserve Granger causal relationships between Real Power, Current, Frequency, Power Factor, and Voltage</li>
                        </ul>
                        Output: a (16 &times; 10) tensor — 16 time steps, 10 causal feature values per step.
                    </div>
                    <div class="pipe-tech">DDPM &middot; LSTM &middot; Granger causality graph &middot; Physics constraints</div>
                </div>
            </div>

            <div class="pipe-arrow">&#8595;</div>

            <div class="pipe-step">
                <div class="pipe-num pipe-num-teal">04</div>
                <div class="pipe-body">
                    <div class="pipe-title">GridReason — Natural Language Translation</div>
                    <div class="pipe-desc">
                        GridReason computes the <strong>feature-level delta</strong> between the observed anomalous reading and step 0 of the GrCF counterfactual. The deltas are ranked by absolute magnitude and translated into a deterministic operator alert using a rule-based template: <em>"observed deviation: feature_name &plusmn;abs_value (pct_change%); requires operator review."</em>
                    </div>
                    <div class="pipe-tech">Rule-based delta translation &middot; No LLM hallucination risk</div>
                </div>
            </div>

        </div>
    </div>"""


def build_comparison_table(state: DashboardState) -> str:
    """HTML table: observed snapshot at anomaly vs GrCF counterfactual."""
    if not state.tensor or not state.window:
        return "<div class='section-card'><p class='muted'>No comparison data available.</p></div>"

    tensor = state.tensor
    cf_step = tensor[0]

    # Find observed values
    observed_map: dict[str, str] = {}
    for p in state.window:
        if state.anomaly_time[:16] in (p.get("time", ""))[:16]:
            observed_map = {
                "Real Power (kW)":     f"{p.get('real_power_kw', 0):.3f}" if p.get('real_power_kw') is not None else "—",
                "Apparent Power (kVA)":f"{p.get('apparent_power_kva', 0):.3f}" if p.get('apparent_power_kva') is not None else "—",
                "Current Avg (A)":     f"{p.get('current_avg_a', 0):.3f}" if p.get('current_avg_a') is not None else "—",
                "Frequency (Hz)":      f"{p.get('frequency_hz', 0):.3f}" if p.get('frequency_hz') is not None else "—",
                "Power Factor (%)":    f"{p.get('power_factor_pct', 0):.3f}" if p.get('power_factor_pct') is not None else "—",
            }
            break

    cf_vals = {
        label: val
        for label, val in (
            ("Real Power (kW)", state.tensor_value("real_power_kw", 0)),
            ("Apparent Power (kVA)", state.tensor_value("apparent_power_kva", 5)),
            ("Current Avg (A)", state.tensor_value("current_avg_a", 6)),
            ("Frequency (Hz)", state.tensor_value("frequency_hz", 7)),
            ("Power Factor (%)", state.tensor_value("power_factor_pct", 8)),
        )
        if val is not None
    }

    rows_html = ""
    for label, cf_val in cf_vals.items():
        obs_str = observed_map.get(label, "—")
        cf_str = f"{cf_val:.3f}"
        unit = FEATURE_UNITS.get(label, "")

        # Compute delta
        try:
            obs_num = float(obs_str)
            delta = obs_num - cf_val
            delta_class = "delta-pos" if delta > 0 else "delta-neg"
            delta_str = f"{'&#43;' if delta > 0 else ''}{delta:.3f} {unit}"
        except (ValueError, TypeError):
            delta_class = ""
            delta_str = "—"

        rows_html += f"""
        <tr>
            <td class="tbl-label">{label}</td>
            <td class="tbl-obs">{obs_str} <span class="unit">{unit}</span></td>
            <td class="tbl-cf">{cf_str} <span class="unit">{unit}</span></td>
            <td class="tbl-delta {delta_class}">{delta_str}</td>
        </tr>"""

    return f"""
    <div class="section-card">
        <div class="section-badge badge-green">GrCF COUNTERFACTUAL</div>
        <h2>What Should It Have Been?</h2>
        <p class="muted">Comparison of the <strong>observed anomalous reading</strong> vs the <strong>GrCF-generated counterfactual</strong> (what normal operation would have looked like at <code>{state.anomaly_time}</code>):</p>
        <div class="table-wrap">
            <table class="compare-table">
                <thead>
                    <tr>
                        <th>Parameter</th>
                        <th class="tbl-obs-h">&#9888; Observed (Anomalous)</th>
                        <th class="tbl-cf-h">&#10003; Counterfactual (Expected Normal)</th>
                        <th>Delta</th>
                    </tr>
                </thead>
                <tbody>{rows_html}</tbody>
            </table>
        </div>
        <p class="muted" style="margin-top:12px;">The counterfactual was generated by the GrCF DDPM-LSTM model constrained by physics penalties (S = V &times; I) and Granger causal relationships. A <strong>positive delta</strong> means the actual reading was higher than normal; <strong>negative</strong> means lower.</p>
    </div>"""


def build_tensor_viewer(state: DashboardState) -> list:
    """Return the counterfactual tensor as a 2D list for gr.DataFrame."""
    if not state.tensor:
        return []
    return [[round(v, 4) for v in step] for step in state.tensor]


# ── CSS ────────────────────────────────────────────────────────────────────────

CSS: Final[str] = """
:root {
    --navy:#172554; --deep:#101b3d; --slate:#64748b; --bg:#f3f6fb;
    --panel:#fff; --border:#e2e8f0; --amber:#f59e0b; --green:#059669;
    --teal:#0f8790; --red:#dc4c4c; --alt:#f1f5f9;
}
* { box-sizing:border-box; }
body, .gradio-container { font-family:Inter,ui-sans-serif,system-ui,-apple-system,'Segoe UI',sans-serif !important; background:var(--bg) !important; }
.gradio-container { max-width:1500px !important; padding:20px 28px 64px !important; margin:0 auto !important; }

/* Hero */
.hero { background:linear-gradient(115deg,#101b3d 0%,#1e3a65 65%,#0f8790 140%);
    margin:0 0 22px; padding:28px 34px; border:1px solid rgba(255,255,255,.1);
    border-bottom:3px solid var(--amber); border-radius:18px; box-shadow:0 16px 38px rgba(16,27,61,.16); }
.hero-inner { display:flex; align-items:center; justify-content:space-between; flex-wrap:wrap; gap:12px; }
.hero-badge { color:var(--amber) !important; border:1px solid rgba(244,163,0,.4);
    background:rgba(244,163,0,.1); padding:5px 11px; border-radius:999px;
    font-family:monospace; font-size:10px; font-weight:700; letter-spacing:1px; }
.hero h1 { color:#fff !important; margin:12px 0 6px; font-size:clamp(25px,3vw,36px); font-weight:800; letter-spacing:-.7px; }
.hero p { color:#c7d2e8 !important; margin:0; font-size:13px; }

/* KPI strip */
.kpi-strip { display:flex; gap:14px; flex-wrap:wrap; margin-bottom:18px; }
.kpi-card { background:var(--panel); border:1px solid var(--border); border-radius:14px;
    padding:16px 18px; min-width:145px; flex:1; box-shadow:0 4px 14px rgba(15,23,42,.035); }
.kpi-value { font-size:20px; font-weight:800; color:var(--navy) !important; font-family:monospace; }
.kpi-label { font-size:10px; color:var(--slate) !important; margin-top:4px; }
.kpi-live .kpi-value { color:var(--green) !important; }
.kpi-alert .kpi-value { color:var(--red) !important; }
.kpi-bad .kpi-value { color:var(--red) !important; }

/* Section cards */
.section-card { background:var(--panel); border:1px solid var(--border);
    border-radius:14px; padding:22px 24px; margin-bottom:16px;
    box-shadow:0 4px 18px rgba(15,23,42,.045); }
.section-card h2 { color:var(--navy) !important; font-size:20px; font-weight:700;
    margin:8px 0 10px; }
.section-card h3 { color:var(--navy) !important; font-size:15px; font-weight:600; margin:18px 0 8px; }
.alert-card { border-top:4px solid var(--red) !important; }
.offline-card { border-top:4px solid var(--slate) !important; }

/* Badges */
.section-badge { display:inline-block; font-size:10px; font-weight:700; letter-spacing:1.2px;
    padding:5px 10px; border-radius:999px; margin-bottom:4px; }
.badge-red { background:rgba(214,69,69,.12); color:var(--red) !important; }
.badge-blue { background:rgba(30,39,97,.1); color:var(--navy) !important; }
.badge-green { background:rgba(31,157,107,.12); color:var(--green) !important; }

/* Meta chips */
.meta-row { display:flex; gap:8px; flex-wrap:wrap; margin-bottom:16px; }
.meta-chip { background:var(--alt); border:1px solid var(--border); border-radius:20px;
    padding:4px 12px; font-size:12px; color:var(--slate) !important; }

/* Explanation box */
.explanation-box { background:#fef9f0; border:1px solid #f4d08a; border-left:4px solid var(--amber);
    border-radius:6px; padding:14px 16px; margin-bottom:20px; }
.explanation-box p { margin:0; color:var(--navy) !important; font-size:13px; line-height:1.7; }

/* Deviation cards */
.dev-strip { display:flex; gap:10px; flex-wrap:wrap; }
.dev-card { border-radius:8px; padding:12px 16px; min-width:150px; border:1px solid var(--border); }
.dev-pos { background:#fff5f5; border-color:#f0a0a0; }
.dev-neg { background:#f0fff8; border-color:#80d4ad; }
.dev-feature { font-size:11px; color:var(--slate) !important; font-weight:600; margin-bottom:4px; }
.dev-value { font-size:22px; font-weight:800; font-family:monospace; color:var(--navy) !important; }
.dev-pos .dev-value { color:var(--red) !important; }
.dev-neg .dev-value { color:var(--green) !important; }
.dev-pct { font-size:11px; margin-top:2px; }
.dev-pos .dev-pct { color:var(--red) !important; }
.dev-neg .dev-pct { color:var(--green) !important; }

/* Pipeline */
.pipeline { display:flex; flex-direction:column; gap:0; }
.pipe-step { display:flex; gap:18px; align-items:flex-start; background:var(--alt);
    border:1px solid var(--border); border-radius:10px; padding:18px 20px; }
.pipe-arrow { text-align:center; font-size:22px; color:var(--slate); padding:6px 0; }
.pipe-num { font-size:28px; font-weight:900; color:var(--navy) !important;
    font-family:monospace; min-width:44px; opacity:.35; padding-top:2px; }
.pipe-num-amber { color:var(--amber) !important; opacity:1; }
.pipe-num-green { color:var(--green) !important; opacity:1; }
.pipe-num-teal { color:var(--teal) !important; opacity:1; }
.pipe-title { font-size:14px; font-weight:700; color:var(--navy) !important; margin-bottom:8px; }
.pipe-desc { font-size:12.5px; color:#1e2761 !important; line-height:1.75; }
.pipe-desc strong { color:var(--teal) !important; font-weight:800; }
.pipe-desc em { color:#9a6500 !important; font-style:normal; font-weight:700; }
.pipe-desc li strong { color:var(--green) !important; }
.pipe-desc ul { margin:8px 0 0 16px; padding:0; }
.pipe-desc li { margin-bottom:4px; }
.pipe-tech { margin-top:10px; font-size:10px; font-weight:700; letter-spacing:.8px;
    color:var(--teal) !important; background:var(--teal-soft); border:1px solid rgba(14,142,142,.3);
    border-radius:3px; padding:3px 8px; display:inline-block; }
.pipe-body { flex:1; }

/* Comparison table */
.table-wrap { overflow-x:auto; }
.compare-table { width:100%; border-collapse:collapse; font-size:13px; }
.compare-table thead th { background:var(--deep); color:#fff !important; padding:10px 14px;
    text-align:left; font-size:12px; font-weight:600; }
.tbl-obs-h { background:#d64545 !important; }
.tbl-cf-h { background:#1f9d6b !important; }
.compare-table tbody tr:nth-child(even) { background:var(--alt); }
.compare-table tbody td { padding:10px 14px; border-bottom:1px solid var(--border);
    color:var(--navy) !important; }
.tbl-label { font-weight:600; }
.tbl-obs { color:var(--red) !important; font-family:monospace; }
.tbl-cf { color:var(--green) !important; font-family:monospace; }
.tbl-delta { font-family:monospace; font-weight:700; }
.delta-pos { color:var(--red) !important; }
.delta-neg { color:var(--green) !important; }
.unit { font-size:11px; color:var(--slate) !important; margin-left:2px; }

/* Misc */
.muted { color:var(--slate) !important; font-size:13px; line-height:1.6; }
.simulation-report {
    background:#ffffff !important;
    border:1px solid var(--border);
    border-left:4px solid var(--amber);
    border-radius:8px;
    padding:18px 22px !important;
    margin:12px 0 18px !important;
    color:var(--navy) !important;
    font-size:14px !important;
    line-height:1.65 !important;
}
.simulation-report h2,
.simulation-report h3,
.simulation-report strong { color:var(--navy) !important; }
.simulation-report p,
.simulation-report li { color:var(--navy) !important; }
.gradio-container code { background:var(--alt) !important; border:1px solid var(--border) !important;
    border-radius:3px; padding:1px 5px; font-family:monospace; color:var(--navy) !important; }
.refresh-btn { background:var(--navy) !important; color:#fff !important;
    font-weight:700 !important; border:none !important; border-radius:8px !important;
    padding:10px 24px !important; font-size:14px !important; }
.refresh-btn:hover { background:var(--teal) !important; }
.primary-action { background:var(--teal) !important; }
.secondary-action { background:#fff !important; color:var(--navy) !important;
    border:1px solid var(--border) !important; font-weight:650 !important; border-radius:9px !important; }
.section-heading { margin:18px 0 10px; color:var(--navy) !important; }
.dashboard-tabs [role="tab"] {
    background:#172554 !important;
    color:#f8fafc !important;
    border:1px solid #334155 !important;
    border-bottom:0 !important;
    border-radius:9px 9px 0 0 !important;
    font-weight:700 !important;
    opacity:1 !important;
}
.dashboard-tabs [role="tab"]:hover {
    background:#1e3a65 !important;
    color:#fff !important;
}
.dashboard-tabs [role="tab"][aria-selected="true"] {
    background:#0f172a !important;
    color:#fff !important;
    border-color:#0f8790 !important;
    box-shadow:inset 0 -3px 0 #f59e0b !important;
}
.dashboard-tabs [role="tab"]:focus-visible {
    outline:3px solid #f59e0b !important;
    outline-offset:2px !important;
}
.chat-panel { background:#fff; border:1px solid var(--border); border-radius:14px;
    padding:18px; box-shadow:0 4px 18px rgba(15,23,42,.045); }
.chat-panel .message { border-radius:12px !important; }
.status-pill { display:inline-block; background:rgba(5,150,105,.12); color:#047857 !important;
    padding:6px 11px; border-radius:999px; font-size:11px; font-weight:700; }
.gradio-container .tabs { gap:8px; }
.gradio-container .tab-nav button { border-radius:9px 9px 0 0 !important; font-weight:700 !important; }
.gradio-container .plot-container { background:#fff; border:1px solid var(--border); border-radius:14px; padding:8px; }
.gradio-container .block, .gradio-container .form { border-color:transparent !important; }
footer { display:none !important; }
.gradio-container label, .label-wrap span { color:var(--slate) !important; }
@media (max-width:760px) {
    .gradio-container { padding:12px 12px 44px !important; }
    .hero { padding:22px 20px; border-radius:13px; }
    .section-card { padding:17px 18px; }
    .kpi-card { min-width:calc(50% - 8px); }
}
"""

# ── Main refresh function ─────────────────────────────────────────────────────

def refresh_all() -> tuple[str, str, str, go.Figure, go.Figure, go.Figure, go.Figure, str, list[list[float]]]:
    """Fetch all data and return values for every dashboard component."""
    state = fetch_state()
    return (
        build_kpi_strip(state),
        build_alert_panel(state),
        build_methodology_panel(),
        build_power_chart(state),
        build_pf_chart(state),
        build_comparison_chart(state),
        build_monthly_power_chart(state),
        build_comparison_table(state),
        build_tensor_viewer(state),
    )


def refresh_dashboard() -> tuple[str, str, str, go.Figure, go.Figure, go.Figure, go.Figure, str, list[list[float]]]:
    """Compatibility alias for callers that refresh the dashboard directly."""
    return refresh_all()


def refresh_legacy_panels() -> tuple[str, str, str, str, list[list[float]]]:
    """Refresh the explicitly labelled legacy PH-A-MAIN diagnostics."""
    state = fetch_state()
    return (
        build_kpi_strip(state),
        build_alert_panel(state),
        build_methodology_panel(),
        build_comparison_table(state),
        build_tensor_viewer(state),
    )


def refresh_twin_analysis_graphs() -> tuple[str, go.Figure, go.Figure, go.Figure, go.Figure]:
    """Refresh the four historical/model charts from digital-twin API data."""
    state = fetch_twin_analysis_state()
    if state.error:
        status = f"**Twin graph data unavailable:** `{state.error}`"
    else:
        anomaly_id = state.event.get("anomaly_id") if state.event else None
        anomaly_text = f"anomaly `{anomaly_id}`" if anomaly_id is not None else "no anomaly in window"
        status = (
            f"**Source:** twin history for `{TWIN_ANALYSIS_ASSET}` | "
            f"**Window rows:** `{len(state.window)}` | **Monthly buckets:** `{len(state.monthly)}` | "
            f"**Context:** {anomaly_text}"
        )
    return (
        status,
        build_power_chart(state),
        build_pf_chart(state),
        build_comparison_chart(state),
        build_monthly_power_chart(state),
    )


def run_simulation_for_dashboard() -> tuple[str, go.Figure, list[list[str | float]]]:
    """Run the isolated live-meter validation for the dashboard."""
    telemetry, simulation = simulate_live_meter()
    result = run_live_validation(telemetry, simulation)
    return (
        format_validation_report(result),
        build_validation_figure(result),
        validation_table(result),
    )


# ── Dashboard layout ──────────────────────────────────────────────────────────



# ── Simulation pipeline data fetching ─────────────────────────────────────────

def fetch_sim_pipeline_result() -> dict:
    """Call the simulation pipeline endpoint and return the parsed JSON."""
    try:
        with httpx.Client(timeout=180.0) as client:
            response = client.post(f"{API_BASE}/api/v1/simulator/pipeline")
            response.raise_for_status()
            return response.json()
    except (httpx.HTTPError, ValueError, TypeError, json.JSONDecodeError) as exc:
        return {"pipeline_status": "error", "error": str(exc)}


def fetch_latest_simulated_readings(
    limit: int = 30, simulation_id: str | None = None
) -> list[dict]:
    """Return the latest simulated readings from the API."""
    params: dict[str, int | str] = {"limit": limit}
    if simulation_id is not None:
        params["simulation_id"] = simulation_id
    try:
        with httpx.Client(timeout=REQUEST_TIMEOUT) as client:
            response = client.get(
                f"{API_BASE}/api/v1/simulator/readings",
                params=params,
            )
            response.raise_for_status()
            return response.json()
    except (httpx.HTTPError, ValueError, TypeError, json.JSONDecodeError):
        return []


def build_chat_live_context(question: str = "") -> str:
    """Collect a grounded snapshot from Powerhouse Twin v2 APIs and simulator/legacy endpoints."""
    twin_payload, api_sources = fetch_twin_api_context(question=question, api_base=API_BASE)
    context: dict[str, object] = dict(twin_payload)

    if "simulator_sandbox" not in context:
        try:
            status = fetch_simulator_status()
            context["simulator_sandbox"] = {
                key: status.get(key)
                for key in (
                    "status",
                    "meter_code",
                    "simulation_id",
                    "generated",
                    "persisted",
                    "failed",
                    "injected_anomalies",
                )
            }
            context["latest_simulated_reading"] = status.get("latest_reading")
            if "/api/v1/simulator/status" not in api_sources:
                api_sources.append("/api/v1/simulator/status")
        except (httpx.HTTPError, ValueError, TypeError, json.JSONDecodeError) as exc:
            context["simulator_error"] = f"{type(exc).__name__}: {exc}"

    state = fetch_state()
    if state.event:
        context["legacy_anomaly_event"] = {
            "time": state.event.get("time"),
            "detector_type": state.event.get("detector_type"),
            "explanation": state.explanation,
        }
        if f"/api/v1/anomalies/{METER}" not in api_sources:
            api_sources.append(f"/api/v1/anomalies/{METER}")
    elif state.error:
        context["legacy_data_status"] = state.error

    banner = " ".join(f"[api: {uri}]" for uri in api_sources)
    body = json.dumps(context, ensure_ascii=True, default=str)
    return f"{banner}\n{body}".strip() if banner else body


def respond_to_dashboard_chat(
    message: str, history: list[dict[str, str]] | None
) -> tuple[str, list[dict[str, str]]]:
    """Append a locally generated, context-grounded answer to chat history."""
    conversation = list(history or [])
    if not message.strip():
        return "", conversation

    try:
        response = answer_question(
            question=message,
            history=list(conversation),
            live_context=build_chat_live_context(message),
        )
    except (OllamaChatError, ValueError) as exc:
        response = f"**Assistant unavailable:** {exc}"

    conversation.extend(
        [
            {"role": "user", "content": message},
            {"role": "assistant", "content": response},
        ]
    )
    return "", conversation


def dashboard_ollama_status() -> str:
    """Convert Ollama readiness checks into an operator-visible status."""
    try:
        return check_ollama_status()
    except OllamaChatError as exc:
        return f"**Not ready:** {exc}"


# ── Live telemetry panel ───────────────────────────────────────────────────────

def build_live_telemetry_panel() -> tuple[str, "go.Figure"]:
    """Build the live telemetry status text and energy-trend chart."""
    try:
        status_data = fetch_simulator_status()
        status_text = format_simulator_status(status_data)
    except (httpx.HTTPError, ValueError, TypeError, json.JSONDecodeError) as exc:
        status_data = {}
        status_text = f"**Simulator unavailable:** `{type(exc).__name__}`"

    simulation_id = status_data.get("simulation_id")
    if not isinstance(simulation_id, str) or not simulation_id:
        simulation_id = None
    readings = fetch_latest_simulated_readings(
        limit=60, simulation_id=simulation_id
    )
    using_latest_reading = False
    latest_reading = status_data.get("latest_reading")
    if (
        not readings
        and isinstance(latest_reading, dict)
        and latest_reading.get("time")
    ):
        readings = [latest_reading]
        using_latest_reading = True

    fig = go.Figure()
    if not readings:
        fig.update_layout(
            title="Live Simulated Telemetry — No readings yet",
            annotations=[dict(text="Start the simulator to generate readings.",
                               x=0.5, y=0.5, xref="paper", yref="paper",
                               showarrow=False, font=dict(size=14, color=SLATE))],
            **CHART_LAYOUT,
        )
        return status_text, fig

    # The API returns newest-first; plot chronologically so the line advances in time.
    readings = list(reversed(readings))
    times = [r.get("time") for r in readings if r.get("time")]
    powers = [r.get("real_power_kw") for r in readings]
    pfs = [r.get("power_factor_pct") for r in readings]
    anomaly_marker = [bool(r.get("known_anomaly", False)) for r in readings]

    fig.add_trace(go.Scatter(
        x=times, y=powers, mode="lines+markers",
        name="Live Real Power (kW)",
        line=dict(color=NAVY, width=2),
        marker=dict(color=[RED if a else NAVY for a in anomaly_marker], size=5),
        hovertemplate="<b>%{x}</b><br>Power: %{y:.2f} kW<extra></extra>",
    ))
    fig.add_trace(go.Scatter(
        x=times, y=pfs,
        name="Power Factor (%)",
        yaxis="y2",
        line=dict(color=TEAL, width=1.5, dash="dot"),
        marker=dict(size=5),
        mode="lines+markers",
        hovertemplate="<b>%{x}</b><br>PF: %{y:.1f}%<extra></extra>",
    ))
    # Mark known-anomaly intervals
    for i, (t, is_anom) in enumerate(zip(times, anomaly_marker)):
        if is_anom:
            fig.add_vline(x=t, line_color=RED, line_width=1, opacity=0.3)

    fig.update_layout(
        title=(
            "Latest In-Memory Simulated Reading (persisted history unavailable)"
            if using_latest_reading
            else "Live Simulated Meter — One-Minute Readings (Ground-Truth Anomaly in Red)"
        ),
        xaxis=dict(title="Time (UTC)", showgrid=True, gridcolor="#e8ecf5"),
        yaxis=dict(title="Real Power (kW)", showgrid=True),
        yaxis2=dict(title="Power Factor (%)", overlaying="y", side="right", range=[0, 110]),
        **CHART_LAYOUT,
    )
    return status_text, fig


def refresh_integrated_live_panels() -> tuple[str, "go.Figure", str, "go.Figure"]:
    """Refresh simulator and digital-twin charts as separate, labelled streams."""
    simulator_status, simulator_fig = build_live_telemetry_panel()
    twin_status, twin_fig = refresh_twin_history_panel()
    return simulator_status, simulator_fig, twin_status, twin_fig


# ── Model predictions panel ────────────────────────────────────────────────────

def build_model_predictions_panel(pipeline: dict) -> str:
    """Build the model-predictions HTML panel from pipeline API response."""
    cafa = pipeline.get("cafa") or {}
    grcf = pipeline.get("grcf") or {}
    audit = pipeline.get("audit") or {}
    adapter = pipeline.get("adapter_status", "unknown")
    n_15 = pipeline.get("adapter_n_15min_rows", 0)
    warnings_html = ""
    for w in pipeline.get("adapter_warnings", []):
        warnings_html += f'<li class="muted">&#9888; {w}</li>'

    cafa_status = cafa.get("status", "unknown")
    flagged = cafa.get("anomalies_flagged", 0)
    mae = cafa.get("mae_kw", 0)
    records = cafa.get("records_processed", 0)
    cafa_err = cafa.get("error") or ""
    status_color = GREEN if cafa_status == "ok" else AMBER if cafa_status == "no_anomalies" else RED
    grcf_status = grcf.get("status", "unknown")
    grcf_time = grcf.get("anomaly_time") or "—"
    gt_count = audit.get("n_known_anomaly", 0)

    return f"""
    <div class="section-card">
        <div class="section-badge badge-blue">MODEL PREDICTIONS</div>
        <h2>CAFA Detection on Simulated Data</h2>
        <p class="muted">
            Ground-truth labels (<code>known_anomaly</code>) are kept <strong>separate</strong>
            from all model inputs. The model predictions below are independent of the injected event.
        </p>
        <div class="kpi-strip">
            <div class="kpi-card"><div class="kpi-value" style="color:{status_color}">{cafa_status.upper()}</div><div class="kpi-label">CAFA Status</div></div>
            <div class="kpi-card"><div class="kpi-value">{records:,}</div><div class="kpi-label">Records (15-min)</div></div>
            <div class="kpi-card"><div class="kpi-value" style="color:{RED if flagged>0 else GREEN}">{flagged}</div><div class="kpi-label">Anomalies Flagged</div></div>
            <div class="kpi-card"><div class="kpi-value">{mae:.3f}</div><div class="kpi-label">XGBoost MAE (kW)</div></div>
            <div class="kpi-card"><div class="kpi-value">{gt_count}</div><div class="kpi-label">Known-Anomaly Intervals</div></div>
        </div>
        <p class="muted">Adapter: <code>{adapter}</code> | 15-min rows: <code>{n_15}</code></p>
        {('<ul>' + warnings_html + '</ul>') if warnings_html else ''}
        {f'<p class="muted" style="color:{RED}">Error: {cafa_err}</p>' if cafa_err else ''}
        <p class="muted">
            GrCF explanation target: <code>{grcf_time}</code> (status: <code>{grcf_status}</code>)
        </p>
        <p class="muted" style="font-style:italic;">
            &#9888; CAFA is re-trained on the simulated data at each pipeline run.
            Results reflect this synthetic session only.
        </p>
    </div>"""


# ── GrCF explanations panel ───────────────────────────────────────────────────

def build_grcf_panel(pipeline: dict) -> str:
    """Build the GrCF explanation HTML panel from pipeline API response."""
    grcf = pipeline.get("grcf") or {}
    status = grcf.get("status", "unknown")
    anomaly_time = grcf.get("anomaly_time") or "—"
    shape = grcf.get("counterfactual_shape") or []
    changes = grcf.get("feature_changes") or []
    error = grcf.get("error") or ""
    elapsed = grcf.get("elapsed_s", 0)

    if status != "ok":
        return f"""
        <div class="section-card">
            <div class="section-badge badge-green">GrCF COUNTERFACTUAL</div>
            <h2>GrCF Explanation</h2>
            <p class="muted">Status: <code>{status}</code>{(" — " + error) if error else ""}</p>
        </div>"""

    rows_html = ""
    for fc in sorted(changes, key=lambda x: abs(x.get("delta", 0)), reverse=True):
        feat = fc.get("feature", "?")
        delta = fc.get("delta", 0)
        sign = "&#43;" if delta >= 0 else ""
        cls = "delta-pos" if delta > 0 else "delta-neg"
        rows_html += f"""
        <tr>
            <td class="tbl-label">{feat}</td>
            <td class="tbl-delta {cls}">{sign}{delta:.4f}</td>
        </tr>"""

    shape_str = f"{shape[0]} &times; {shape[1]}" if len(shape) == 2 else "—"
    return f"""
    <div class="section-card">
        <div class="section-badge badge-green">GrCF COUNTERFACTUAL</div>
        <h2>What Should It Have Been? (Simulated)</h2>
        <p class="muted">
            GrCF generated a counterfactual for the window at <code>{anomaly_time}</code>.
            Tensor shape: <code>{shape_str}</code> (steps &times; features).
            Generation time: <code>{elapsed:.1f}s</code>.
        </p>
        <p class="muted">
            Columns below show the delta <em>(counterfactual &minus; observed)</em>
            for each GrCF feature. This is a model-generated alternative trajectory,
            not a confirmed physical diagnosis.
        </p>
        <div class="table-wrap">
            <table class="compare-table">
                <thead><tr><th>Feature</th><th>CF &minus; Observed</th></tr></thead>
                <tbody>{rows_html}</tbody>
            </table>
        </div>
    </div>"""


# ── CAFA audit panel ──────────────────────────────────────────────────────────

def build_cafa_audit_panel(pipeline: dict) -> str:
    """Build the CAFA audit HTML panel from pipeline API response."""
    audit = pipeline.get("audit") or {}
    status = audit.get("status", "unknown")
    n_eval = audit.get("n_evaluated", 0)
    tp = audit.get("n_true_positive", 0)
    fp = audit.get("n_false_positive", 0)
    fn = audit.get("n_false_negative", 0)
    tn = audit.get("n_true_negative", 0)
    recall = audit.get("recall")
    precision = audit.get("precision")
    f1 = audit.get("f1")
    n_pos = audit.get("n_known_anomaly", 0)
    n_flagged = audit.get("n_cafa_flagged", 0)
    warnings = audit.get("warnings") or []
    note = audit.get("note") or ""

    badge_cls = "badge-green" if status == "ok" else "badge-red" if status == "insufficient_data" else "badge-blue"
    warn_html = "".join(f'<li class="muted">&#9888; {w}</li>' for w in warnings)

    def fmt_metric(v):
        if v is None:
            return "N/A"
        return f"{v:.2%}"

    return f"""
    <div class="section-card">
        <div class="section-badge {badge_cls}">CAFA AUDIT ({status.upper()})</div>
        <h2>Model vs Ground-Truth Alignment</h2>
        <p class="muted">
            CAFA predictions are aligned with <code>known_anomaly</code> ground-truth labels.
            Labels are from the simulated event injection — not from model outputs.
        </p>
        <div class="kpi-strip">
            <div class="kpi-card"><div class="kpi-value">{n_eval:,}</div><div class="kpi-label">Evaluated Observations</div></div>
            <div class="kpi-card"><div class="kpi-value">{n_pos}</div><div class="kpi-label">Known-Anomaly Intervals</div></div>
            <div class="kpi-card"><div class="kpi-value" style="color:{GREEN}">{n_flagged}</div><div class="kpi-label">CAFA Flagged</div></div>
            <div class="kpi-card"><div class="kpi-value" style="color:{GREEN}">{tp}</div><div class="kpi-label">True Positives</div></div>
            <div class="kpi-card"><div class="kpi-value" style="color:{RED}">{fp}</div><div class="kpi-label">False Positives</div></div>
            <div class="kpi-card"><div class="kpi-value" style="color:{AMBER}">{fn}</div><div class="kpi-label">False Negatives</div></div>
        </div>
        <div class="kpi-strip">
            <div class="kpi-card"><div class="kpi-value">{fmt_metric(recall)}</div><div class="kpi-label">Recall</div></div>
            <div class="kpi-card"><div class="kpi-value">{fmt_metric(precision)}</div><div class="kpi-label">Precision</div></div>
            <div class="kpi-card"><div class="kpi-value">{fmt_metric(f1)}</div><div class="kpi-label">F1 Score</div></div>
        </div>
        {('<ul>' + warn_html + '</ul>') if warn_html else ''}
        {f'<p class="muted" style="font-style:italic;">{note}</p>' if note else ''}
    </div>"""


# ── Pipeline refresh ──────────────────────────────────────────────────────────

def refresh_pipeline_panels() -> tuple[str, str, str]:
    """Fetch pipeline results and rebuild the three new panels."""
    pipeline = fetch_sim_pipeline_result()
    return (
        build_model_predictions_panel(pipeline),
        build_grcf_panel(pipeline),
        build_cafa_audit_panel(pipeline),
    )

def build_twin_operations_header() -> tuple[str, str]:
    """Build dynamic hero status pill and Powerhouse 1 operational KPI strip."""
    try:
        with httpx.Client(timeout=REQUEST_TIMEOUT, trust_env=False) as client:
            r_resp = client.get(f"{API_BASE}/api/v2/twin/readiness")
            r_resp.raise_for_status()
            readiness = r_resp.json()
            s_resp = client.get(f"{API_BASE}/api/v2/twin/state")
            states = s_resp.json() if s_resp.status_code == 200 else []
    except (httpx.HTTPError, ValueError, TypeError, json.JSONDecodeError) as exc:
        pill = (
            "<div style='text-align:right'>"
            "<div class='status-pill' style='background:rgba(214,69,69,.18);color:#fecaca !important;'>BACKEND OFFLINE</div>"
            "<div style='color:#c7d2e8;font-size:12px;margin-top:10px;'>Start API &amp; TimescaleDB</div>"
            "</div>"
        )
        strip = (
            "<div class='kpi-strip'>"
            f"<div class='kpi-card kpi-bad'><div class='kpi-value'>OFFLINE</div>"
            f"<div class='kpi-label'>FastAPI/DB unavailable ({type(exc).__name__})</div></div>"
            "</div>"
        )
        return pill, strip

    mode = str(readiness.get("source_mode") or "uninitialized").upper()
    live_running = readiness.get("live_feed_status") == "running"
    mode_label = "LIVE (STREAMING)" if live_running else mode
    pill_style = (
        "background:rgba(16,185,129,.22);color:#6ee7b7 !important;"
        if mode == "LIVE" or live_running
        else "background:rgba(5,150,105,.12);color:#047857 !important;"
    )
    if readiness.get("status") != "ready":
        pill_style = "background:rgba(245,158,11,.22);color:#fde68a !important;"

    pill = (
        "<div style='text-align:right'>"
        f"<div class='status-pill' style='{pill_style}'>SOURCE MODE &middot; {mode_label}</div>"
        f"<div style='color:#c7d2e8;font-size:12px;margin-top:10px;'>Twin status: {readiness.get('status', 'unknown')}</div>"
        "</div>"
    )

    main_vcb = next(
        (s for s in states if isinstance(s, dict) and s.get("asset_code") == "PH-01-MAIN-VCB"),
        {},
    )
    main_kw = main_vcb.get("real_power_kw")
    main_kw_str = f"{float(main_kw):.1f} kW" if main_kw is not None else "—"
    active_count = sum(
        1 for s in states if isinstance(s, dict) and s.get("source_status") == "active"
    )
    cafa_n = readiness.get("cafa_models_active", 0)
    grcf_n = readiness.get("grcf_models_active", 0)
    open_anom = readiness.get("open_anomalies", 0)
    queued = readiness.get("queued_grcf_jobs", 0)
    blockers = readiness.get("blockers") or []
    blocker_note = (
        f"<p class='muted' style='color:{AMBER};margin-top:6px;'>&#9888; Setup needed: {'; '.join(str(b) for b in blockers)}</p>"
        if blockers
        else ""
    )

    strip = f"""
    <div class="kpi-strip">
        <div class="kpi-card kpi-live"><div class="kpi-value">{main_kw_str}</div><div class="kpi-label">Main VCB Load (PH-01-MAIN-VCB)</div></div>
        <div class="kpi-card"><div class="kpi-value">{active_count} / {readiness.get('twin_state_rows', len(states))}</div><div class="kpi-label">Active Twin Assets</div></div>
        <div class="kpi-card"><div class="kpi-value">{mode_label}</div><div class="kpi-label">Digital Twin Mode</div></div>
        <div class="kpi-card"><div class="kpi-value">{cafa_n} / {grcf_n}</div><div class="kpi-label">CAFA / GrCF Models</div></div>
        <div class="kpi-card {'kpi-alert' if open_anom else ''}"><div class="kpi-value">{open_anom}</div><div class="kpi-label">Open Episodes (Queued jobs: {queued})</div></div>
    </div>{blocker_note}"""
    return pill, strip


def build_dashboard() -> gr.Blocks:
    """Construct the product-style ENTWINE operator dashboard."""
    state = fetch_state()
    init_kpis = build_kpi_strip(state)
    init_alert = build_alert_panel(state)
    init_method = build_methodology_panel()
    init_table = build_comparison_table(state)
    init_tensor = build_tensor_viewer(state)

    with gr.Blocks(title="ENTWINE Digital Twin: Powerhouse 1") as dashboard:
        with gr.Row(elem_classes=["hero"]):
            with gr.Column(scale=3):
                gr.HTML("""
                <div>
                    <div class="hero-badge">ENERGY DIGITAL TWIN &middot; KCT POWERHOUSE 1</div>
                    <h1>Powerhouse 1 Operations</h1>
                    <p>Live telemetry ingestion, physics checks, cached CAFA/GrCF intelligence, forecasting, and operator AI.</p>
                </div>""")
            with gr.Column(scale=1):
                hero_mode_pill = gr.HTML(
                    "<div style='text-align:right'>"
                    "<div class='status-pill'>CHECKING TWIN MODE&hellip;</div>"
                    "<div style='color:#c7d2e8;font-size:12px;margin-top:10px;'>Live operations workspace</div>"
                    "</div>"
                )

        with gr.Row():
            refresh_btn = gr.Button(
                "Refresh dashboard",
                elem_classes=["refresh-btn", "primary-action"],
            )
            backend_status = gr.Markdown("Checking backend…", elem_classes=["muted"])

        with gr.Tabs(elem_classes=["dashboard-tabs"]):
            with gr.Tab("Overview"):
                overview_twin_kpis = gr.HTML(
                    "<div class='kpi-strip'><div class='kpi-card'><div class='kpi-value'>Loading&hellip;</div>"
                    "<div class='kpi-label'>Powerhouse 1 Digital Twin State</div></div></div>"
                )
                gr.HTML("""
                <div class="section-card">
                    <div class="section-badge badge-blue">POWERHOUSE 1 DIGITAL TWIN &amp; VALIDATION STREAMS</div>
                    <h2>Integrated live operations</h2>
                    <p class="muted">Operate the 9-asset Powerhouse 1 Digital Twin in <strong>live</strong> mode (writing telemetry, physics checks, energy balance, and CAFA/GrCF events into <code>twin_state</code>) alongside the isolated PH-A-MAIN 1-minute validation sandbox.</p>
                </div>""")
                with gr.Row():
                    overview_live_start_btn = gr.Button(
                        "Start live twin",
                        elem_classes=["refresh-btn", "primary-action"],
                    )
                    overview_live_stop_btn = gr.Button(
                        "Stop live twin",
                        elem_classes=["secondary-action"],
                    )
                    start_simulator_btn = gr.Button(
                        "Start simulator",
                        elem_classes=["secondary-action"],
                    )
                    stop_simulator_btn = gr.Button(
                        "Stop simulator",
                        elem_classes=["secondary-action"],
                    )
                    refresh_streams_btn = gr.Button("Refresh both streams")
                with gr.Row():
                    simulator_status = gr.Markdown(
                        "Loading simulator readings…",
                        elem_classes=["simulation-report"],
                    )
                    twin_history_status = gr.Markdown(
                        "Loading twin replay readings…",
                        elem_classes=["simulation-report"],
                    )
                with gr.Row():
                    live_telem_chart = gr.Plot(label="Simulator — synthetic PH-A-MAIN readings")
                    twin_history_chart = gr.Plot(label="Digital twin — PH-01-MAIN-VCB replay")
                gr.Markdown(
                    "These are independent sources with different timestamps and asset scope. "
                    "Use the twin replay controls in the Powerhouse Digital Twin tab to advance twin state.",
                    elem_classes=["muted"],
                )
                live_refresh_timer = gr.Timer(value=2.5, active=True)

                gr.Markdown("### Powerhouse 1 digital-twin snapshot", elem_classes=["section-heading"])
                twin_status = gr.Markdown("Loading digital-twin state…", elem_classes=["simulation-report"])
                overview_sld = gr.Plot(label="Powerhouse 1 single-line diagram")
                overview_state = gr.Dataframe(label="Digital-twin state by asset")
                with gr.Accordion("Energy balance and CAFA audit", open=False):
                    with gr.Row():
                        overview_balance = gr.Plot(label="Digital-twin energy balance")
                        overview_audit = gr.Dataframe(label="CAFA audit results")

            with gr.Tab("Analysis & validation"):
                with gr.Accordion("Twin PH-01-A history and model comparison", open=True):
                    gr.Markdown(
                        "These four graphs use replayed PH-01-A history and the twin's CAFA/GrCF anomaly record. "
                        "The monthly window is anchored to the latest twin-history timestamp.",
                        elem_classes=["muted"],
                    )
                    twin_graph_status = gr.Markdown("Loading twin history…", elem_classes=["simulation-report"])
                    with gr.Row():
                        power_chart = gr.Plot(label="Twin PH-01-A real power")
                        pf_chart = gr.Plot(label="Twin PH-01-A power factor")
                    with gr.Row():
                        comp_chart = gr.Plot(label="Twin observed vs counterfactual")
                        monthly_chart = gr.Plot(label="Twin monthly energy trend")

                with gr.Accordion("Legacy PH-A-MAIN diagnostics", open=False):
                    gr.Markdown(
                        "The KPI, methodology, and explanation content below uses the legacy PH-A-MAIN API. "
                        "It is separate from the twin-backed graphs above.",
                        elem_classes=["muted"],
                    )
                    kpis = gr.HTML(value=init_kpis)
                    method_html = gr.HTML(value=init_method)
                    table_html = gr.HTML(value=init_table)
                    with gr.Accordion("Raw legacy GrCF counterfactual tensor (16 × 10)", open=False):
                        gr.Markdown(
                            "Rows are 15-minute time steps; columns are the ten causal features "
                            "used by the legacy A-Block model analysis.",
                            elem_classes=["muted"],
                        )
                        tensor_df = gr.DataFrame(
                            value=init_tensor,
                            headers=list(FEATURE_NAMES),
                            label="Legacy counterfactual tensor",
                            interactive=False,
                        )
                    alert_html = gr.HTML(value=init_alert)

                gr.HTML("""
                <div class="section-card">
                    <div class="section-badge badge-amber">MODEL VALIDATION</div>
                    <h2>Live-meter validation experiment</h2>
                    <p class="muted">Run the isolated 15-minute synthetic event through CAFA and GrCF. This does not modify historical telemetry.</p>
                </div>""")
                simulate_btn = gr.Button(
                    "Run validation",
                    elem_classes=["refresh-btn", "primary-action"],
                )
                simulation_report = gr.Markdown(
                    "Run the experiment to view its report and graph.",
                    elem_classes=["simulation-report"],
                )
                simulation_chart = gr.Plot(label="Validation results")
                simulation_table = gr.Dataframe(
                    headers=["Feature", "Observed injected event", "GrCF alternative"],
                    datatype=["str", "number", "number"],
                    interactive=False,
                    label="Observed vs counterfactual",
                )

                gr.HTML("""
                <div class="section-card">
                    <div class="section-badge badge-blue">INTEGRATION PIPELINE</div>
                    <h2>Run full analysis</h2>
                    <p class="muted">Adapter resampling → CAFA → GrCF → GridReason → audit. The fallback simulation can take 30–120 seconds.</p>
                </div>""")
                run_pipeline_btn = gr.Button(
                    "Run full simulation pipeline",
                    elem_classes=["refresh-btn"],
                )
                pipeline_status_md = gr.Markdown(
                    "Run the pipeline to populate model results.",
                    elem_classes=["simulation-report"],
                )
                predictions_html = gr.HTML(
                    value="<div class='section-card'><p class='muted'>Pipeline not yet run.</p></div>"
                )
                grcf_panel_html = gr.HTML(
                    value="<div class='section-card'><p class='muted'>GrCF panel will appear after a pipeline run.</p></div>"
                )
                audit_panel_html = gr.HTML(
                    value="<div class='section-card'><p class='muted'>Audit panel will appear after a pipeline run.</p></div>"
                )

            with gr.Tab("ENTWINE Assistant"):
                gr.HTML("""
                <div class="section-card">
                    <div class="section-badge badge-green">LOCAL AI ASSISTANT</div>
                    <h2>Ask about the project or current meter data</h2>
                    <p class="muted">Answers use local project-document retrieval plus a fresh dashboard/API snapshot. Simulator ground truth is kept distinct from historical measurements and model outputs.</p>
                </div>""")
                chat_status = gr.Markdown(
                    f"Configured local model: `{OLLAMA_MODEL}`. Check that Ollama is running and the model is installed.",
                    elem_classes=["simulation-report"],
                )
                with gr.Row():
                    ollama_check_btn = gr.Button(
                        "Check local model",
                        elem_classes=["secondary-action"],
                    )
                    clear_chat_btn = gr.Button(
                        "Clear conversation",
                        elem_classes=["secondary-action"],
                    )
                with gr.Column(elem_classes=["chat-panel"]):
                    chat_history = gr.Chatbot(
                        value=[],
                        height=480,
                        label="ENTWINE Assistant",
                        placeholder="Ask about telemetry, anomalies, simulator counters, CAFA, or GrCF.",
                    )
                    with gr.Row():
                        chat_input = gr.Textbox(
                            label="",
                            placeholder="Ask a question about ENTWINE…",
                            lines=2,
                            max_lines=5,
                            scale=8,
                        )
                        chat_send_btn = gr.Button(
                            "Send",
                            variant="primary",
                            scale=1,
                            elem_classes=["refresh-btn", "primary-action"],
                        )

            with gr.Tab("Powerhouse Digital Twin"):
                build_twin_tab_contents(dashboard)

        legacy_outputs = [
            kpis,
            alert_html,
            method_html,
            table_html,
            tensor_df,
        ]
        dashboard.load(fn=refresh_legacy_panels, inputs=[], outputs=legacy_outputs)
        refresh_btn.click(fn=refresh_legacy_panels, inputs=[], outputs=legacy_outputs)
        twin_graph_outputs = [
            twin_graph_status,
            power_chart,
            pf_chart,
            comp_chart,
            monthly_chart,
        ]
        dashboard.load(
            fn=refresh_twin_analysis_graphs,
            inputs=[],
            outputs=twin_graph_outputs,
        )
        refresh_btn.click(
            fn=refresh_twin_analysis_graphs,
            inputs=[],
            outputs=twin_graph_outputs,
        )
        twin_overview_outputs = [
            overview_sld,
            overview_state,
            twin_status,
            overview_balance,
            overview_audit,
        ]
        dashboard.load(fn=refresh_twin_overview, inputs=[], outputs=twin_overview_outputs)
        refresh_btn.click(fn=refresh_twin_overview, inputs=[], outputs=twin_overview_outputs)
        dashboard.load(fn=dashboard_ollama_status, inputs=[], outputs=[chat_status])
        integrated_stream_outputs = [
            simulator_status,
            live_telem_chart,
            twin_history_status,
            twin_history_chart,
        ]
        dashboard.load(
            fn=refresh_integrated_live_panels,
            inputs=[],
            outputs=integrated_stream_outputs,
        )
        refresh_btn.click(
            fn=refresh_integrated_live_panels,
            inputs=[],
            outputs=integrated_stream_outputs,
        )
        refresh_streams_btn.click(
            fn=refresh_integrated_live_panels,
            inputs=[],
            outputs=integrated_stream_outputs,
        )
        live_refresh_timer.tick(
            fn=refresh_integrated_live_panels,
            inputs=[],
            outputs=integrated_stream_outputs,
        )

        def _refresh_backend_status() -> str:
            try:
                with httpx.Client(timeout=REQUEST_TIMEOUT) as client:
                    response = client.get(f"{API_BASE}/health")
                    response.raise_for_status()
                return "**Backend:** Online"
            except httpx.HTTPError:
                return "**Backend:** Unavailable — check the FastAPI service."

        dashboard.load(fn=_refresh_backend_status, inputs=[], outputs=[backend_status])
        refresh_btn.click(fn=_refresh_backend_status, inputs=[], outputs=[backend_status])
        header_outputs = [hero_mode_pill, overview_twin_kpis]
        dashboard.load(fn=build_twin_operations_header, inputs=[], outputs=header_outputs)
        refresh_btn.click(fn=build_twin_operations_header, inputs=[], outputs=header_outputs)
        live_refresh_timer.tick(fn=build_twin_operations_header, inputs=[], outputs=header_outputs)

        def _start_live_twin_overview():
            msg = start_live_twin_ui(5.0)
            pill, strip = build_twin_operations_header()
            sim_status, sim_fig, twin_hist_st, twin_hist_fig = refresh_integrated_live_panels()
            return pill, strip, sim_status, sim_fig, f"{msg}\n\n{twin_hist_st}", twin_hist_fig

        def _stop_live_twin_overview():
            msg = stop_live_twin_ui()
            pill, strip = build_twin_operations_header()
            sim_status, sim_fig, twin_hist_st, twin_hist_fig = refresh_integrated_live_panels()
            return pill, strip, sim_status, sim_fig, f"{msg}\n\n{twin_hist_st}", twin_hist_fig

        overview_live_outputs = [hero_mode_pill, overview_twin_kpis, *integrated_stream_outputs]
        overview_live_start_btn.click(fn=_start_live_twin_overview, inputs=[], outputs=overview_live_outputs)
        overview_live_stop_btn.click(fn=_stop_live_twin_overview, inputs=[], outputs=overview_live_outputs)

        def _run_pipeline_and_refresh():
            pipeline = fetch_sim_pipeline_result()
            return (
                pipeline.get("summary", "Pipeline complete."),
                build_model_predictions_panel(pipeline),
                build_grcf_panel(pipeline),
                build_cafa_audit_panel(pipeline),
            )

        def _start_simulator_and_refresh() -> tuple[str, "go.Figure", str, "go.Figure"]:
            start_status = start_simulator_dashboard()
            sim_status, sim_figure, twin_status, twin_figure = refresh_integrated_live_panels()
            return f"{start_status}\n\n{sim_status}", sim_figure, twin_status, twin_figure

        def _stop_simulator_and_refresh() -> tuple[str, "go.Figure", str, "go.Figure"]:
            stop_status = stop_simulator_dashboard()
            sim_status, sim_figure, twin_status, twin_figure = refresh_integrated_live_panels()
            return f"{stop_status}\n\n{sim_status}", sim_figure, twin_status, twin_figure

        run_pipeline_btn.click(
            fn=_run_pipeline_and_refresh,
            inputs=[],
            outputs=[pipeline_status_md, predictions_html, grcf_panel_html, audit_panel_html],
        )
        simulate_btn.click(
            fn=run_simulation_for_dashboard,
            inputs=[],
            outputs=[simulation_report, simulation_chart, simulation_table],
        )
        start_simulator_btn.click(
            fn=_start_simulator_and_refresh,
            inputs=[],
            outputs=integrated_stream_outputs,
        )
        stop_simulator_btn.click(
            fn=_stop_simulator_and_refresh,
            inputs=[],
            outputs=integrated_stream_outputs,
        )
        ollama_check_btn.click(
            fn=dashboard_ollama_status,
            inputs=[],
            outputs=[chat_status],
        )
        chat_send_btn.click(
            fn=respond_to_dashboard_chat,
            inputs=[chat_input, chat_history],
            outputs=[chat_input, chat_history],
        )
        chat_input.submit(
            fn=respond_to_dashboard_chat,
            inputs=[chat_input, chat_history],
            outputs=[chat_input, chat_history],
        )
        clear_chat_btn.click(
            fn=lambda: [],
            inputs=[],
            outputs=[chat_history],
        )

    return dashboard


if __name__ == "__main__":
    build_dashboard().launch(
        server_name="127.0.0.1",
        server_port=7860,
        css=CSS,
        theme=gr.themes.Monochrome(
            primary_hue="blue",
            secondary_hue="teal",
            neutral_hue="slate",
        ),
    )
