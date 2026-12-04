"""Turnkey readiness check, idempotent bootstrap, and unified launcher for ENTWINE Digital Twin."""

from __future__ import annotations

import argparse
import json
import logging
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Final

from twin.live import check_twin_readiness

LOGGER: Final[logging.Logger] = logging.getLogger("twin.ready")
PROJECT_ROOT: Final[Path] = Path(__file__).resolve().parent.parent


def ensure_twin_ready(*, bootstrap: bool = False) -> dict[str, Any]:
    """Check readiness and optionally run idempotent migrations/bootstrap."""
    report = check_twin_readiness()
    if not report["database_connected"]:
        return report

    if bootstrap and report["blockers"]:
        if len(report["migrations_applied"]) < 5:
            LOGGER.info("Applying pending SQL migrations...")
            from ingestion.migrate import run_migrations
            run_migrations()

        report = check_twin_readiness()
        if report["baseline_params"] == 0 and report["in_scope_sources"] >= 9:
            LOGGER.info("Deriving baseline_parameters for in-scope sources...")
            from twin.baseline import derive_baselines
            derive_baselines()

        report = check_twin_readiness()
        if report["cafa_models_active"] < 9 and report["in_scope_sources"] >= 9:
            LOGGER.info("Training per-asset CAFA + GrCF models...")
            from models.train_all import train_all_assets
            train_all_assets()

        report = check_twin_readiness()
        if report["twin_state_rows"] < 9 and report["in_scope_sources"] >= 9:
            LOGGER.info("Bootstrapping twin_state via ReplayAdapter...")
            from twin.adapters.replay import ReplayAdapter
            from twin.sync.loop import run_sync
            run_sync(adapter=ReplayAdapter(), speed_factor=0.0)

        report = check_twin_readiness()

    return report


def serve_digital_twin(*, start_live_feed: bool = False) -> int:
    """Start FastAPI backend, async GrCF/GridReason worker, and Gradio dashboard."""
    env = {**os.environ, "PYTHONUTF8": "1"}
    python = sys.executable

    LOGGER.info("Starting FastAPI Digital Twin API on http://127.0.0.1:8000 ...")
    api_proc = subprocess.Popen(
        [python, "-m", "uvicorn", "api.main:app", "--host", "127.0.0.1", "--port", "8000"],
        cwd=str(PROJECT_ROOT),
        env=env,
    )
    time.sleep(2.5)

    LOGGER.info("Starting async GrCF + GridReason job worker ...")
    jobs_proc = subprocess.Popen(
        [python, "-m", "twin.worker", "jobs"],
        cwd=str(PROJECT_ROOT),
        env=env,
    )

    live_proc: subprocess.Popen[bytes] | None = None
    if start_live_feed:
        LOGGER.info("Starting continuous live twin telemetry feed ...")
        live_proc = subprocess.Popen(
            [python, "-m", "twin.worker", "live", "--interval-sec", "10.0"],
            cwd=str(PROJECT_ROOT),
            env=env,
        )

    LOGGER.info("Starting ENTWINE Digital Twin Dashboard on http://127.0.0.1:7860 ...")
    dash_proc = subprocess.Popen(
        [python, "dashboard/app.py"],
        cwd=str(PROJECT_ROOT),
        env=env,
    )

    print(
        "\n============================================================\n"
        "  ENTWINE Powerhouse 1 Digital Twin — Ready\n"
        "============================================================\n"
        "  Dashboard   : http://127.0.0.1:7860\n"
        "  API Docs    : http://127.0.0.1:8000/docs\n"
        "  Twin State  : http://127.0.0.1:8000/api/v2/twin/state\n"
        "  Readiness   : http://127.0.0.1:8000/api/v2/twin/readiness\n"
        "============================================================\n"
        "Press Ctrl+C to stop all services."
    )

    try:
        return api_proc.wait()
    except KeyboardInterrupt:
        LOGGER.info("Shutting down Digital Twin services...")
        for proc in (dash_proc, live_proc, jobs_proc, api_proc):
            if proc is not None and proc.poll() is None:
                proc.terminate()
        return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="ENTWINE Digital Twin Readiness & Launcher")
    parser.add_argument("--check", action="store_true", help="Print JSON readiness report and exit")
    parser.add_argument("--bootstrap", action="store_true", help="Run missing migrations/baselines/models/replay")
    parser.add_argument("--serve", action="store_true", help="Launch API, job worker, and Gradio dashboard")
    parser.add_argument("--live", action="store_true", help="With --serve, also start live telemetry feed")
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    )

    report = ensure_twin_ready(bootstrap=args.bootstrap)
    print(json.dumps(report, indent=2, default=str))

    if args.serve:
        if not report["database_connected"]:
            LOGGER.error("Cannot launch services without TimescaleDB/PostgreSQL running.")
            return 1
        return serve_digital_twin(start_live_feed=args.live)

    if args.check:
        return 0 if report["status"] == "ready" else 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
