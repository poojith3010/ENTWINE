"""Real telemetry connectors bridging external SCADA/meters into the live twin.

Provides three non-synthetic ingestion connectors that read actual external
telemetry sources and feed ``LiveTwinIngestor.ingest_tick`` without modifying
curated historical ``interval_telemetry`` or ``simulated_telemetry``:

1. ``CsvDropConnector``: watches a local drop directory for incoming meter CSV
   or JSON logger files, normalizes IST/UTC timestamps, deduplicates by file
   SHA-256, and ingests chronological ticks.
2. ``HttpPollerConnector``: polls a configured REST/BMS JSON telemetry endpoint
   and maps fields into the 17 canonical metric columns.
3. ``ModbusTcpConnector``: polls Modbus-TCP holding/input registers directly
   over TCP using a register-map configuration (no external dependency needed).

All connectors follow strict honesty rules: connection/parse errors are logged
and surfaced in status without ever fabricating measurements.
"""

from __future__ import annotations

import csv
import hashlib
import json
import logging
import shutil
import socket
import struct
import threading
import time as time_mod
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Final, Mapping

import httpx
import pytz

from ingestion.config import get_dsn
from models.twin_data_connector import INTERVAL_METRIC_COLUMNS
from registry.resolve import is_in_scope_asset, resolve_asset_code
from twin.live import LiveTwinIngestor

LOGGER: Final[logging.Logger] = logging.getLogger("twin.adapters.scada")
_IST = pytz.timezone("Asia/Kolkata")


def _parse_timestamp(raw: Any, default_tz: str = "UTC") -> datetime:
    """Parse ISO-8601 or common logger timestamp strings into UTC."""
    if isinstance(raw, datetime):
        dt = raw
    elif isinstance(raw, (int, float)):
        return datetime.fromtimestamp(float(raw), tz=timezone.utc)
    elif isinstance(raw, str):
        cleaned = raw.strip()
        if not cleaned:
            raise ValueError("Empty timestamp value.")
        if cleaned.endswith("Z"):
            cleaned = cleaned[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(cleaned)
        except ValueError:
            for fmt in ("%Y-%m-%d %H:%M:%S", "%d-%m-%Y %H:%M:%S", "%Y/%m/%d %H:%M:%S"):
                try:
                    dt = datetime.strptime(cleaned, fmt)
                    break
                except ValueError:
                    continue
            else:
                raise ValueError(f"Unrecognized timestamp format: {raw!r}")
    else:
        raise ValueError(f"Unsupported timestamp type: {type(raw).__name__}")

    if dt.tzinfo is None:
        tz = _IST if default_tz.upper() in ("IST", "ASIA/KOLKATA") else timezone.utc
        if hasattr(tz, "localize"):
            dt = tz.localize(dt)
        else:
            dt = dt.replace(tzinfo=tz)
    return dt.astimezone(timezone.utc)


def _safe_float(val: Any) -> float | None:
    if val is None or val == "" or isinstance(val, bool):
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    import math
    return num if math.isfinite(num) else None


def map_external_metrics(
    row: Mapping[str, Any],
    field_map: Mapping[str, str] | None = None,
) -> dict[str, float | None]:
    """Map an external row/dict into canonical metric names safely."""
    reverse_map = {str(src): str(dst) for src, dst in (field_map or {}).items()}
    out: dict[str, float | None] = {}
    for k, v in row.items():
        canonical_col = reverse_map.get(str(k), str(k))
        if canonical_col in INTERVAL_METRIC_COLUMNS:
            out[canonical_col] = _safe_float(v)
    return out


@dataclass(frozen=True)
class ModbusRegisterSpec:
    """One Modbus register mapping for an in-scope Powerhouse 1 asset."""

    asset_code: str
    metric: str
    address: int
    function_code: int = 3  # 3 = holding, 4 = input
    data_type: str = "float32_be"  # 'uint16' | 'int16' | 'float32_be' | 'float32_le'
    scale: float = 1.0
    unit_id: int = 1


def decode_modbus_registers(registers: list[int], data_type: str, scale: float) -> float:
    """Decode 1 or 2 16-bit Modbus registers into a scaled engineering float."""
    if data_type == "uint16":
        if not registers:
            raise ValueError("Missing uint16 register")
        return float(registers[0]) * scale
    if data_type == "int16":
        if not registers:
            raise ValueError("Missing int16 register")
        raw = struct.unpack(">h", struct.pack(">H", registers[0] & 0xFFFF))[0]
        return float(raw) * scale
    if data_type == "float32_be":
        if len(registers) < 2:
            raise ValueError("Need 2 registers for float32_be")
        raw_bytes = struct.pack(">HH", registers[0] & 0xFFFF, registers[1] & 0xFFFF)
        return float(struct.unpack(">f", raw_bytes)[0]) * scale
    if data_type == "float32_le":
        if len(registers) < 2:
            raise ValueError("Need 2 registers for float32_le")
        raw_bytes = struct.pack(">HH", registers[1] & 0xFFFF, registers[0] & 0xFFFF)
        return float(struct.unpack(">f", raw_bytes)[0]) * scale
    raise ValueError(f"Unsupported Modbus data_type: {data_type}")


def read_modbus_tcp_registers(
    host: str,
    port: int,
    unit_id: int,
    function_code: int,
    address: int,
    count: int,
    *,
    timeout_sec: float = 3.0,
    transaction_id: int = 1,
) -> list[int]:
    """Minimal RFC-compliant Modbus-TCP register reader over standard sockets."""
    if function_code not in (3, 4):
        raise ValueError(f"Unsupported Modbus function code: {function_code}")
    pdu = struct.pack(">BHH", function_code, address, count)
    mbap = struct.pack(">HHHB", transaction_id & 0xFFFF, 0, len(pdu) + 1, unit_id & 0xFF)
    frame = mbap + pdu

    with socket.create_connection((host, port), timeout=timeout_sec) as sock:
        sock.settimeout(timeout_sec)
        sock.sendall(frame)
        header = sock.recv(7)
        if len(header) < 7:
            raise ConnectionError("Incomplete Modbus-TCP MBAP response header.")
        _, _, length, _ = struct.unpack(">HHHB", header)
        body = b""
        remaining = max(0, length - 1)
        while len(body) < remaining:
            chunk = sock.recv(remaining - len(body))
            if not chunk:
                break
            body += chunk

    if len(body) < 2:
        raise ConnectionError("Incomplete Modbus-TCP PDU response.")
    resp_fc = body[0]
    if resp_fc & 0x80:
        exc_code = body[1] if len(body) > 1 else -1
        raise ValueError(f"Modbus exception fc=0x{resp_fc:02x} code={exc_code}")
    byte_count = body[1]
    reg_bytes = body[2 : 2 + byte_count]
    if len(reg_bytes) < count * 2:
        raise ConnectionError("Truncated Modbus register payload.")
    return [
        struct.unpack(">H", reg_bytes[i * 2 : i * 2 + 2])[0]
        for i in range(count)
    ]


class CsvDropConnector:
    """Ingests real meter CSV/JSON files dropped into a configured folder."""

    def __init__(
        self,
        drop_dir: str | Path,
        *,
        archive_dir: str | Path | None = None,
        default_tz: str = "UTC",
        field_map: Mapping[str, str] | None = None,
        ingestor: LiveTwinIngestor | None = None,
        dsn: str | None = None,
    ) -> None:
        self.drop_dir = Path(drop_dir)
        self.archive_dir = Path(archive_dir) if archive_dir else self.drop_dir / "processed"
        self.default_tz = default_tz
        self.field_map = dict(field_map or {})
        self._ingestor = ingestor or LiveTwinIngestor(dsn=dsn or get_dsn(), enable_scoring=True)
        self._seen_sha256: set[str] = set()

    def _file_sha256(self, path: Path) -> str:
        digest = hashlib.sha256()
        with path.open("rb") as fh:
            for chunk in iter(lambda: fh.read(65536), b""):
                digest.update(chunk)
        return digest.hexdigest()

    def _parse_rows(self, path: Path) -> list[dict[str, Any]]:
        suffix = path.suffix.lower()
        if suffix == ".json":
            payload = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(payload, dict) and isinstance(payload.get("rows"), list):
                return [dict(r) for r in payload["rows"]]
            if isinstance(payload, list):
                return [dict(r) for r in payload]
            raise ValueError(f"Unsupported JSON drop structure in {path.name}")
        if suffix == ".csv":
            with path.open("r", encoding="utf-8-sig", newline="") as fh:
                return [dict(r) for r in csv.DictReader(fh)]
        raise ValueError(f"Unsupported telemetry drop file extension: {path.suffix}")

    def poll_once(self) -> dict[str, Any]:
        """Scan ``drop_dir`` once and ingest all unseen valid CSV/JSON files."""
        if not self.drop_dir.exists():
            return {"files_processed": 0, "ticks_ingested": 0, "errors": []}

        files = sorted(
            p
            for p in self.drop_dir.iterdir()
            if p.is_file() and p.suffix.lower() in (".csv", ".json")
        )
        files_processed = 0
        ticks_ingested = 0
        errors: list[str] = []

        for file_path in files:
            sha = self._file_sha256(file_path)
            if sha in self._seen_sha256:
                continue
            try:
                rows = self._parse_rows(file_path)
                by_ts: dict[datetime, dict[str, dict[str, float | None]]] = {}
                for row in rows:
                    raw_asset = str(
                        row.get("asset_code")
                        or row.get("meter_code")
                        or row.get("source_name")
                        or ""
                    ).strip()
                    if not raw_asset or not is_in_scope_asset(raw_asset):
                        continue
                    canonical_asset = resolve_asset_code(raw_asset)
                    raw_ts = row.get("time") or row.get("timestamp") or row.get("ts")
                    ts = _parse_timestamp(raw_ts, default_tz=self.default_tz)
                    metrics = map_external_metrics(row, self.field_map)
                    if metrics:
                        by_ts.setdefault(ts, {})[canonical_asset] = metrics

                for ts in sorted(by_ts):
                    self._ingestor.ingest_tick(ts, by_ts[ts])
                    ticks_ingested += 1

                self._seen_sha256.add(sha)
                files_processed += 1
                self.archive_dir.mkdir(parents=True, exist_ok=True)
                shutil.move(str(file_path), str(self.archive_dir / file_path.name))
            except Exception as exc:  # noqa: BLE001
                LOGGER.exception("Failed processing drop file %s", file_path)
                errors.append(f"{file_path.name}: {exc}")

        return {
            "files_processed": files_processed,
            "ticks_ingested": ticks_ingested,
            "errors": errors,
        }


class HttpPollerConnector:
    """Polls an external HTTP/REST telemetry JSON endpoint into ``LiveTwinIngestor``."""

    def __init__(
        self,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        field_map: Mapping[str, str] | None = None,
        default_tz: str = "UTC",
        timeout_sec: float = 5.0,
        ingestor: LiveTwinIngestor | None = None,
        dsn: str | None = None,
    ) -> None:
        self.url = url
        self.headers = dict(headers or {})
        self.field_map = dict(field_map or {})
        self.default_tz = default_tz
        self.timeout_sec = float(timeout_sec)
        self._ingestor = ingestor or LiveTwinIngestor(dsn=dsn or get_dsn(), enable_scoring=True)

    def poll_once(self) -> dict[str, Any]:
        """Fetch one JSON payload from ``self.url`` and ingest valid asset readings.

        Expected JSON formats:
        - ``{"timestamp": "...", "readings": {"PH-01-A": {"real_power_kw": ...}, ...}}``
        - OR a list of flat records ``[{"asset_code": "PH-01-A", "time": "...", ...}]``
        """
        with httpx.Client(timeout=self.timeout_sec, trust_env=False) as client:
            resp = client.get(self.url, headers=self.headers)
            resp.raise_for_status()
            payload = resp.json()

        ticks_ingested = 0
        if isinstance(payload, dict) and isinstance(payload.get("readings"), Mapping):
            ts = _parse_timestamp(
                payload.get("timestamp") or datetime.now(timezone.utc),
                default_tz=self.default_tz,
            )
            readings: dict[str, dict[str, float | None]] = {}
            for asset_key, raw_metrics in payload["readings"].items():
                if not is_in_scope_asset(str(asset_key)) or not isinstance(raw_metrics, Mapping):
                    continue
                canonical = resolve_asset_code(str(asset_key))
                mapped = map_external_metrics(raw_metrics, self.field_map)
                if mapped:
                    readings[canonical] = mapped
            if readings:
                self._ingestor.ingest_tick(ts, readings)
                ticks_ingested += 1
        elif isinstance(payload, list):
            by_ts: dict[datetime, dict[str, dict[str, float | None]]] = {}
            for item in payload:
                if not isinstance(item, Mapping):
                    continue
                asset_key = str(
                    item.get("asset_code") or item.get("meter_code") or item.get("source_name") or ""
                ).strip()
                if not asset_key or not is_in_scope_asset(asset_key):
                    continue
                ts = _parse_timestamp(
                    item.get("time") or item.get("timestamp") or datetime.now(timezone.utc),
                    default_tz=self.default_tz,
                )
                mapped = map_external_metrics(item, self.field_map)
                if mapped:
                    by_ts.setdefault(ts, {})[resolve_asset_code(asset_key)] = mapped
            for ts in sorted(by_ts):
                self._ingestor.ingest_tick(ts, by_ts[ts])
                ticks_ingested += 1
        else:
            raise ValueError("HTTP telemetry payload must be a readings object or record list.")

        return {"ticks_ingested": ticks_ingested, "errors": []}


class ModbusTcpConnector:
    """Polls configured Modbus-TCP registers into ``LiveTwinIngestor``."""

    def __init__(
        self,
        host: str,
        port: int = 502,
        registers: list[ModbusRegisterSpec] | None = None,
        *,
        timeout_sec: float = 3.0,
        ingestor: LiveTwinIngestor | None = None,
        dsn: str | None = None,
    ) -> None:
        self.host = host
        self.port = int(port)
        self.registers = list(registers or [])
        self.timeout_sec = float(timeout_sec)
        self._ingestor = ingestor or LiveTwinIngestor(dsn=dsn or get_dsn(), enable_scoring=True)
        self._tx_id = 0

    def poll_once(self) -> dict[str, Any]:
        """Read all configured Modbus registers and ingest a single UTC tick."""
        if not self.registers:
            raise ValueError("No Modbus registers configured.")
        readings: dict[str, dict[str, float | None]] = {}
        errors: list[str] = []

        for spec in self.registers:
            if not is_in_scope_asset(spec.asset_code):
                continue
            if spec.metric not in INTERVAL_METRIC_COLUMNS:
                continue
            canonical = resolve_asset_code(spec.asset_code)
            reg_count = 2 if spec.data_type.startswith("float32") else 1
            self._tx_id += 1
            try:
                regs = read_modbus_tcp_registers(
                    self.host,
                    self.port,
                    spec.unit_id,
                    spec.function_code,
                    spec.address,
                    reg_count,
                    timeout_sec=self.timeout_sec,
                    transaction_id=self._tx_id,
                )
                val = decode_modbus_registers(regs, spec.data_type, spec.scale)
                readings.setdefault(canonical, {})[spec.metric] = val
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{canonical}.{spec.metric}@{spec.address}: {exc}")

        ticks_ingested = 0
        if readings:
            self._ingestor.ingest_tick(datetime.now(timezone.utc), readings)
            ticks_ingested = 1
        return {"ticks_ingested": ticks_ingested, "errors": errors}


@dataclass
class ConnectorStatus:
    """Observable lifecycle status for the real telemetry connector runner."""

    status: str = "stopped"
    connector_type: str = "none"
    target: str = ""
    poll_interval_sec: float = 15.0
    polls_completed: int = 0
    ticks_ingested: int = 0
    last_poll_time: str | None = None
    last_error: str | None = None


class ScadaConnectorRunner:
    """Background polling runner for ``csv_drop``, ``http_poll``, or ``modbus_tcp``."""

    def __init__(
        self,
        connector_type: str,
        config: Mapping[str, Any],
        *,
        poll_interval_sec: float = 15.0,
        dsn: str | None = None,
    ) -> None:
        self.connector_type = connector_type
        self.config = dict(config)
        self.poll_interval_sec = max(0.5, float(poll_interval_sec))
        self._dsn = dsn or get_dsn()
        self._ingestor = LiveTwinIngestor(dsn=self._dsn, enable_scoring=True)
        self._connector = self._build_connector()
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        target = str(
            config.get("drop_dir")
            or config.get("url")
            or (f"{config.get('host', '')}:{config.get('port', 502)}" if config.get("host") else "")
        )
        self._status = ConnectorStatus(
            status="stopped",
            connector_type=connector_type,
            target=target,
            poll_interval_sec=self.poll_interval_sec,
        )

    def _build_connector(self) -> Any:
        if self.connector_type == "csv_drop":
            drop_dir = self.config.get("drop_dir")
            if not drop_dir:
                raise ValueError("csv_drop connector requires 'drop_dir'.")
            return CsvDropConnector(
                drop_dir=str(drop_dir),
                archive_dir=self.config.get("archive_dir"),
                default_tz=str(self.config.get("default_tz", "UTC")),
                field_map=self.config.get("field_map") or {},
                ingestor=self._ingestor,
            )
        if self.connector_type == "http_poll":
            url = self.config.get("url")
            if not url:
                raise ValueError("http_poll connector requires 'url'.")
            return HttpPollerConnector(
                url=str(url),
                headers=self.config.get("headers") or {},
                field_map=self.config.get("field_map") or {},
                default_tz=str(self.config.get("default_tz", "UTC")),
                timeout_sec=float(self.config.get("timeout_sec", 5.0)),
                ingestor=self._ingestor,
            )
        if self.connector_type == "modbus_tcp":
            host = self.config.get("host")
            if not host:
                raise ValueError("modbus_tcp connector requires 'host'.")
            raw_regs = self.config.get("registers") or []
            specs = [ModbusRegisterSpec(**dict(r)) for r in raw_regs]
            return ModbusTcpConnector(
                host=str(host),
                port=int(self.config.get("port", 502)),
                registers=specs,
                timeout_sec=float(self.config.get("timeout_sec", 3.0)),
                ingestor=self._ingestor,
            )
        raise ValueError(f"Unsupported connector_type: {self.connector_type!r}")

    @property
    def status(self) -> ConnectorStatus:
        with self._lock:
            return ConnectorStatus(**self._status.__dict__)

    def poll_once(self) -> dict[str, Any]:
        """Run one synchronous poll cycle and update status counters."""
        try:
            outcome = self._connector.poll_once()
            errs = outcome.get("errors") or []
            with self._lock:
                self._status.polls_completed += 1
                self._status.ticks_ingested += int(outcome.get("ticks_ingested", 0))
                self._status.last_poll_time = datetime.now(timezone.utc).isoformat()
                self._status.last_error = "; ".join(str(e) for e in errs) if errs else None
            return outcome
        except Exception as exc:  # noqa: BLE001
            LOGGER.exception("SCADA connector poll failed: %s", exc)
            with self._lock:
                self._status.polls_completed += 1
                self._status.last_poll_time = datetime.now(timezone.utc).isoformat()
                self._status.last_error = str(exc)
            return {"ticks_ingested": 0, "errors": [str(exc)]}

    def start(self) -> bool:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return False
            self._stop_event.clear()
            self._status.status = "running"
            self._thread = threading.Thread(
                target=self._run,
                name=f"entwine-scada-{self.connector_type}",
                daemon=True,
            )
            self._thread.start()
            return True

    def stop(self) -> bool:
        with self._lock:
            thread = self._thread
            if thread is None or not thread.is_alive():
                self._status.status = "stopped"
                return False
            self._stop_event.set()
        thread.join(timeout=max(3.0, self.poll_interval_sec + 1.0))
        self._ingestor.close()
        with self._lock:
            self._status.status = "stopped"
        return True

    def _run(self) -> None:
        while not self._stop_event.is_set():
            self.poll_once()
            if self._stop_event.wait(self.poll_interval_sec):
                break
        self._ingestor.close()
        with self._lock:
            self._status.status = "stopped"
