"""Tests for the Phase 5 Gradio Twin tab and live NetworkX+Plotly SLD builder."""

from __future__ import annotations

import gradio as gr
import pandas as pd
import plotly.graph_objects as go

from dashboard.app import (
    DashboardState,
    build_dashboard,
    fetch_twin_analysis_state,
    refresh_twin_analysis_graphs,
)
from dashboard.twin_view import (
    build_sld_figure,
    episode_id_from_selection,
    refresh_twin_forecast,
    refresh_twin_history_panel,
)


def test_build_sld_figure_dashed_unconfirmed_edges_and_nine_nodes() -> None:
    nodes = [
        {"asset_code": c, "asset_kind": "equipment" if "VCB" in c or "DG1" in c else "meter",
         "source_status": "source_ended" if "DG1" in c else "active",
         "data_quality_flag": "ok", "real_power_kw": 50.0, "power_factor_pct": 92.0}
        for c in (
            "PH-01-MAIN-VCB", "PH-01-A", "PH-01-B", "PH-01-B-UPS",
            "PH-01-C", "PH-01-D", "PH-01-E", "PH-01-LTG", "PH-01-DG1",
        )
    ]
    edges = [
        {"parent_asset_code": "PH-01-MAIN-VCB", "child_asset_code": "PH-01-A", "confirmed": False},
        {"parent_asset_code": "PH-01-B", "child_asset_code": "PH-01-B-UPS", "confirmed": False},
    ]
    fig = build_sld_figure({"nodes": nodes, "edges": edges})
    assert isinstance(fig, go.Figure)
    dashes = [tr.line.dash for tr in fig.data if getattr(tr, "mode", "") == "lines"]
    assert "dash" in dashes
    asset_trace = [tr for tr in fig.data if getattr(tr, "mode", "") == "markers+text"][0]
    assert len(asset_trace.x) == 9


def test_dashboard_mounts_twin_tab_cleanly() -> None:
    app_blocks = build_dashboard()
    assert isinstance(app_blocks, gr.Blocks)
    config = app_blocks.get_config_file()
    components = config["components"]
    twin_state = next(
        component for component in components
        if component["type"] == "dataframe"
        and component["props"].get("label") == "Digital-twin state by asset"
    )
    simulator_chart = next(
        component for component in components
        if component["props"].get("label") == "Simulator — synthetic PH-A-MAIN readings"
    )
    twin_chart = next(
        component for component in components
        if component["props"].get("label") == "Digital twin — PH-01-MAIN-VCB replay"
    )
    assert any(
        twin_state["id"] in dependency["outputs"]
        for dependency in config["dependencies"]
    )
    assert any(
        simulator_chart["id"] in dependency["outputs"]
        and twin_chart["id"] in dependency["outputs"]
        for dependency in config["dependencies"]
    )
    assert any(
        any(target[1] == "tick" for target in dependency["targets"])
        and simulator_chart["id"] in dependency["outputs"]
        and twin_chart["id"] in dependency["outputs"]
        for dependency in config["dependencies"]
    )
    episode_id = next(
        component for component in components
        if component["type"] == "number"
        and component["props"].get("label") == "Episode anomaly_id"
    )
    episodes = next(
        component for component in components
        if component["type"] == "dataframe"
        and component["props"].get("label") == "Anomaly Episodes"
    )
    assert episode_id["props"].get("value") is None
    assert any(
        dependency["targets"] == [(episodes["id"], "select")]
        and dependency["outputs"] == [episode_id["id"]]
        for dependency in config["dependencies"]
    )
    twin_graph_labels = {
        "Twin PH-01-A real power",
        "Twin PH-01-A power factor",
        "Twin observed vs counterfactual",
        "Twin monthly energy trend",
    }
    twin_graph_ids = {
        component["id"]
        for component in components
        if component["props"].get("label") in twin_graph_labels
    }
    assert len(twin_graph_ids) == 4
    assert any(
        twin_graph_ids <= set(dependency["outputs"])
        for dependency in config["dependencies"]
    )
    forecast_chart = next(
        component for component in components
        if component["props"].get("label") == "Experimental twin real-power forecast"
    )
    assert any(
        forecast_chart["id"] in dependency["outputs"]
        for dependency in config["dependencies"]
    )


def test_episode_row_selection_returns_current_anomaly_id() -> None:
    episodes = pd.DataFrame([{"anomaly_id": 1}, {"anomaly_id": 42}])
    selected = gr.SelectData(None, {"index": (1, 0), "value": 42, "selected": True})
    empty_selection = gr.SelectData(None, {"index": (3, 0), "value": None, "selected": True})

    assert episode_id_from_selection(episodes, selected) == 42
    assert episode_id_from_selection(episodes, empty_selection) is None


def test_twin_history_panel_uses_replay_window(monkeypatch) -> None:
    calls = []

    def fake_api_get(path, params=None):
        calls.append((path, params))
        if path == "/api/v2/twin/state/PH-01-MAIN-VCB":
            return {
                "source_mode": "replay",
                "as_of_time": "2026-01-31T11:00:00+00:00",
                "real_power_kw": 12.5,
            }
        return {
            "items": [
                {"time": "2026-01-31T10:45:00+00:00", "real_power_kw": 11.0},
                {"time": "2026-01-31T11:00:00+00:00", "real_power_kw": 12.5},
            ]
        }

    monkeypatch.setattr("dashboard.twin_view._api_get", fake_api_get)
    status, fig = refresh_twin_history_panel()

    assert len(calls) == 2
    assert calls[1][1]["end"] == "2026-01-31T11:00:00+00:00"
    assert list(fig.data[0].y) == [11.0, 12.5]
    assert "Mode:** `replay`" in status


def test_twin_forecast_panel_shows_daily_energy_and_stale_warning(monkeypatch) -> None:
    calls = []

    def fake_api_get(path, params=None):
        calls.append((path, params))
        return {
            "model_name": "full_history_calendar_analog",
            "target_date": "2026-03-10",
            "timezone": "Asia/Kolkata",
            "lead_days": 69,
            "source_as_of": "2025-12-31T18:30:00+00:00",
            "data_end": "2025-12-31T18:30:00+00:00",
            "data_age_hours": 8100.0,
            "stale_input": True,
            "daily_energy_kwh": 12345.6,
            "daily_energy_lower_80_kwh": 11000.0,
            "daily_energy_upper_80_kwh": 13600.0,
            "validation": {
                "mae_kw": 70.9,
                "baseline_mae_kw": 83.2,
                "improvement_pct": 14.8,
                "points": 2659,
                "backtest_days": 27,
                "daily_energy_mae_kwh": 900.0,
                "status": "validated",
            },
            "forecast": [
                {
                    "time": "2026-03-09T18:30:00+00:00",
                    "local_time": "2026-03-10T00:00:00+05:30",
                    "predicted_real_power_kw": 380.0,
                    "lower_80_kw": 300.0,
                    "upper_80_kw": 420.0,
                },
                {
                    "time": "2026-03-09T18:45:00+00:00",
                    "local_time": "2026-03-10T00:15:00+05:30",
                    "predicted_real_power_kw": 390.0,
                    "lower_80_kw": 310.0,
                    "upper_80_kw": 430.0,
                },
            ],
        }

    monkeypatch.setattr(
        "dashboard.twin_view._api_get",
        fake_api_get,
    )

    status, fig = refresh_twin_forecast("PH-01-MAIN-VCB", "2026-03-10")

    assert "stale input" in status.lower()
    assert "not treat it as a reliable operational forecast" in status
    assert "12345.6 kWh" in status
    assert calls[0][1] == {
        "target_date": "2026-03-10",
        "timezone": "Asia/Kolkata",
    }
    assert len(fig.data) == 3
    assert list(fig.data[-1].y) == [380.0, 390.0]
    assert fig.data[1].fill == "tonexty"


def test_twin_analysis_fetch_uses_v2_anomaly_history_and_monthly(monkeypatch) -> None:
    class Response:
        def __init__(self, value):
            self.value = value

        def raise_for_status(self) -> None:
            return None

        def json(self):
            return self.value

    class Client:
        def __init__(self):
            self.calls = []

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def get(self, url, params=None):
            path = url.split("http://127.0.0.1:8000", 1)[-1]
            self.calls.append((path, params))
            if path == "/api/v2/twin/anomalies":
                return Response([{"anomaly_id": 7}])
            if path == "/api/v2/twin/anomalies/7":
                return Response(
                    {
                        "anomaly_id": 7,
                        "asset_code": "PH-01-A",
                        "time": "2025-01-02T08:45:00+00:00",
                        "peak_time": "2025-01-02T08:45:00+00:00",
                        "counterfactual_data": [[20.0] * 10],
                    }
                )
            if path == "/api/v2/twin/history/PH-01-A":
                return Response(
                    {
                        "items": [
                            {
                                "time": "2025-01-02T08:45:00+00:00",
                                "real_power_kw": 15.0,
                                "power_factor_pct": 80.0,
                            }
                        ]
                    }
                )
            return Response(
                [
                    {
                        "month": "2025-01-01T00:00:00+00:00",
                        "average_real_power_kw": 12.5,
                        "average_power_factor_pct": 90.0,
                    }
                ]
            )

    client = Client()
    monkeypatch.setattr("dashboard.app.httpx.Client", lambda **_kwargs: client)

    state = fetch_twin_analysis_state()

    assert state.error is None
    assert state.event is not None
    assert state.event["anomaly_id"] == 7
    assert len(state.window) == 1
    assert state.monthly[0]["average_real_power_kw"] == 12.5
    assert [path for path, _ in client.calls] == [
        "/api/v2/twin/anomalies",
        "/api/v2/twin/anomalies/7",
        "/api/v2/twin/history/PH-01-A",
        "/api/v2/twin/monthly/PH-01-A",
    ]


def test_twin_analysis_charts_render_from_twin_data(monkeypatch) -> None:
    state = DashboardState(
        event={
            "anomaly_id": 7,
            "time": "2025-01-02T08:45:00+00:00",
            "counterfactual_data": [[20.0, 0, 0, 0, 0, 22.0, 10.0, 50.0, 90.0, 400.0]],
        },
        window=[
            {
                "time": "2025-01-02T08:45:00+00:00",
                "real_power_kw": 15.0,
                "power_factor_pct": 80.0,
                "current_avg_a": 9.0,
                "frequency_hz": 50.0,
                "apparent_power_kva": 18.0,
            }
        ],
        monthly=[
            {
                "month": "2025-01-01T00:00:00+00:00",
                "average_real_power_kw": 12.5,
                "average_power_factor_pct": 90.0,
            }
        ],
    )
    monkeypatch.setattr("dashboard.app.fetch_twin_analysis_state", lambda: state)

    status, power, power_factor, comparison, monthly = refresh_twin_analysis_graphs()

    assert "twin history" in status.lower()
    assert list(power.data[0].y) == [15.0]
    assert list(power_factor.data[0].y) == [80.0]
    assert list(comparison.data[0].y) == [15.0, 18.0, 9.0, 50.0, 80.0]
    assert list(monthly.data[0].y) == [12.5]
    assert power.layout.legend.orientation == "h"
    assert power.layout.legend.x == 0.5
    assert power.layout.margin.t == 110
    assert power.layout.title.y == 0.99
    assert [trace.name for trace in power.data] == [
        "Observed power",
        "GrCF expected (20.0 kW)",
        "Anomaly observed (15.0 kW)",
    ]
