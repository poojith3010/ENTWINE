"""CLI worker for ENTWINE digital twin replay and background jobs."""

from __future__ import annotations

import argparse
import logging
import uuid
from datetime import datetime, timezone

from twin.adapters.replay import ReplayAdapter
from twin.adapters.scada import ScadaConnectorRunner
from twin.jobs import process_jobs
from twin.live import LiveTwinFeed
from twin.sync.loop import run_sync


def _parse_dt(raw: str | None) -> datetime | None:
    if raw is None or not raw.strip():
        return None
    dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def main() -> int:
    parser = argparse.ArgumentParser(description="ENTWINE Digital Twin Worker CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    p_replay = sub.add_parser("replay", help="Replay curated interval_telemetry into twin_state")
    p_replay.add_argument("--start", type=str, default=None, help="ISO-8601 UTC start")
    p_replay.add_argument("--end", type=str, default=None, help="ISO-8601 UTC end")
    p_replay.add_argument("--speed", type=float, default=0.0, help="0 = max speed; >0 = multiplier")
    p_replay.add_argument("--sync-run-id", type=str, default=None, help="Optional UUID for API runs")
    p_replay.add_argument("--batch-size", type=int, default=96, help="Ticks per DB transaction at speed=0")

    p_jobs = sub.add_parser("jobs", help="Run async twin_jobs polling worker")
    p_jobs.add_argument("--once", action="store_true", help="Process queued jobs once and exit")
    p_jobs.add_argument("--max-jobs", type=int, default=None, help="Maximum jobs to process")

    p_live = sub.add_parser("live", help="Run continuous live twin feed into twin_state")
    p_live.add_argument("--interval-sec", type=float, default=5.0, help="Seconds between live ticks")
    p_live.add_argument("--max-ticks", type=int, default=0, help="0 = run until interrupted")
    p_live.add_argument("--seed", type=int, default=20261203, help="Random seed")

    p_conn = sub.add_parser("connector", help="Run real SCADA/HTTP/CSV connector into twin_state")
    p_conn.add_argument("--config", type=str, required=True, help="Path to connector JSON config")
    p_conn.add_argument("--once", action="store_true", help="Poll once and exit")

    args = parser.parse_args()
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    )

    if args.command == "replay":
        adapter = ReplayAdapter()
        run_uuid = uuid.UUID(args.sync_run_id) if args.sync_run_id else None
        res = run_sync(
            adapter=adapter,
            start=_parse_dt(args.start),
            end=_parse_dt(args.end),
            speed_factor=args.speed,
            sync_run_id=run_uuid,
            batch_size=args.batch_size,
        )
        print(
            f"Replay {res.status}: sync_run_id={res.sync_run_id} "
            f"ticks={res.ticks_processed} rows={res.rows_replicated} "
            f"checks_flagged={res.checks_flagged} balance_rows={res.balance_rows} "
            f"elapsed={res.elapsed_sec:.2f}s"
        )
        return 0

    if args.command == "jobs":
        outcomes = process_jobs(once=args.once, max_jobs=args.max_jobs)
        done = sum(1 for o in outcomes if o["status"] == "done")
        failed = sum(1 for o in outcomes if o["status"] == "failed")
        print(f"Jobs processed={len(outcomes)} done={done} failed={failed}")
        return 0 if failed == 0 else 1

    if args.command == "live":
        feed = LiveTwinFeed(
            interval_sec=args.interval_sec,
            max_ticks=args.max_ticks,
            seed=args.seed,
        )
        feed.start()
        try:
            while feed.status.status == "running":
                import time as _time
                _time.sleep(0.5)
        except KeyboardInterrupt:
            feed.stop()
        st = feed.status
        print(
            f"Live feed {st.status}: sync_run_id={st.sync_run_id} "
            f"ticks={st.ticks_ingested} episodes={st.episodes_detected} "
            f"jobs_queued={st.grcf_jobs_queued}"
        )
        return 0 if st.error is None else 1

    if args.command == "connector":
        import json
        from pathlib import Path
        cfg_payload = json.loads(Path(args.config).read_text(encoding="utf-8"))
        runner = ScadaConnectorRunner(
            connector_type=str(cfg_payload["connector_type"]),
            config=cfg_payload.get("config") or {},
            poll_interval_sec=float(cfg_payload.get("poll_interval_sec", 15.0)),
        )
        if args.once:
            res = runner.poll_once()
            print(json.dumps(res, indent=2))
            return 0 if not res.get("errors") else 1
        runner.start()
        try:
            while runner.status.status == "running":
                import time as _time
                _time.sleep(0.5)
        except KeyboardInterrupt:
            runner.stop()
        st = runner.status
        print(
            f"Connector {st.status} ({st.connector_type}): "
            f"polls={st.polls_completed} ticks={st.ticks_ingested} error={st.last_error}"
        )
        return 0 if st.last_error is None else 1

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
