"""Tests for the Phase 5 Gradio Twin tab and live NetworkX+Plotly SLD builder."""

from __future__ import annotations

import gradio as gr
import plotly.graph_objects as go

from dashboard.app import build_dashboard
from dashboard.twin_view import build_sld_figure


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
