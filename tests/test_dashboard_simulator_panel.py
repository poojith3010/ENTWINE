"""Tests for the dashboard's live simulated-telemetry chart."""

from unittest.mock import patch

from dashboard import app as dashboard_app


def test_live_telemetry_chart_plots_readings_in_time_order() -> None:
    readings = [
        {
            "time": "2026-10-30T00:01:00Z",
            "real_power_kw": 120.0,
            "power_factor_pct": 90.0,
            "known_anomaly": True,
        },
        {
            "time": "2026-10-30T00:00:00Z",
            "real_power_kw": 110.0,
            "power_factor_pct": 91.0,
            "known_anomaly": False,
        },
    ]
    with (
        patch.object(
            dashboard_app,
            "fetch_simulator_status",
            return_value={
                "status": "running",
                "simulation_id": "dashboard-demo-123",
                "latest_reading": None,
            },
        ),
        patch.object(
            dashboard_app,
            "fetch_latest_simulated_readings",
            return_value=readings,
        ) as readings_fetch,
    ):
        _, figure = dashboard_app.build_live_telemetry_panel()

    readings_fetch.assert_called_once_with(
        limit=60, simulation_id="dashboard-demo-123"
    )
    assert list(figure.data[0].x) == [
        "2026-10-30T00:00:00Z",
        "2026-10-30T00:01:00Z",
    ]
    assert list(figure.data[0].y) == [110.0, 120.0]


def test_live_telemetry_chart_uses_latest_status_reading_when_history_is_empty() -> None:
    latest = {
        "time": "2026-10-30T00:00:00Z",
        "real_power_kw": 110.0,
        "power_factor_pct": 91.0,
        "known_anomaly": False,
    }
    with (
        patch.object(
            dashboard_app,
            "fetch_simulator_status",
            return_value={
                "status": "running",
                "simulation_id": "dashboard-demo-123",
                "latest_reading": latest,
            },
        ),
        patch.object(dashboard_app, "fetch_latest_simulated_readings", return_value=[]),
    ):
        _, figure = dashboard_app.build_live_telemetry_panel()

    assert "Latest In-Memory" in figure.layout.title.text
    assert list(figure.data[0].x) == [latest["time"]]
    assert list(figure.data[0].y) == [latest["real_power_kw"]]


def test_chat_callback_appends_user_and_grounded_answer() -> None:
    history = [{"role": "user", "content": "What is ENTWINE?"}]
    with (
        patch.object(dashboard_app, "build_chat_live_context", return_value='{"status":"running"}'),
        patch.object(dashboard_app, "answer_question", return_value="A campus energy digital twin.") as answer,
    ):
        cleared_input, updated_history = dashboard_app.respond_to_dashboard_chat(
            "Explain the project", history
        )

    answer.assert_called_once_with(
        question="Explain the project",
        history=history,
        live_context='{"status":"running"}',
    )
    assert cleared_input == ""
    assert updated_history[-2:] == [
        {"role": "user", "content": "Explain the project"},
        {"role": "assistant", "content": "A campus energy digital twin."},
    ]
